"""Several Google logins for agy: read each account's quota, route tasks to the one with headroom, and remember
which accounts ran dry.

Safety: agw only ever launches the official `agy`. A second login lives in its own HOME, D-Bus session and private
keyring (bin/agw-isolate), created by the user signing in through agy's own flow. agw never reads, copies or
proxies any credential; it only reads the numbers `agy usage` prints.
"""
from __future__ import annotations

import dataclasses
import datetime
import json
import os
import pathlib
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Callable
from typing import Any

ISOLATE_BIN = str(pathlib.Path(__file__).resolve().parents[2] / "bin" / "agw-isolate")
FALLBACK_EXHAUSTED_SECONDS = 3600
CLOSE_POINTS = 10                    # accounts within this many points of the best are "equally good"
USAGE_TIMEOUT = 60


@dataclasses.dataclass(frozen=True)
class Account:
    name: str
    home: str = ""                   # "" = the normal login of this user, no isolation

    def agy_argv(self, agy_path: list[str]) -> list[str]:
        """The argv prefix that runs agy as this account."""
        return [ISOLATE_BIN, self.home, *agy_path] if self.home else list(agy_path)


@dataclasses.dataclass
class Usage:
    signed_in: bool = True
    error: str = ""
    rows: list[dict[str, Any]] = dataclasses.field(default_factory=list)   # group, window, pct, reset (epoch)
    fetched: float = 0.0

    def headroom(self, model: str) -> tuple[int | None, float | None, str]:
        """(lowest remaining % across the 5h and weekly windows of this model's group, the weekly reset epoch,
        the window that binds). (None, None, "") when nothing is known."""
        rows = rows_for_model(self.rows, model)
        windows = [r for r in rows if r["window"] in ("five_hour", "weekly")] or rows
        if not windows:
            return None, None, ""
        worst = min(windows, key=lambda r: r["pct"])
        weekly = [r["reset"] for r in windows if r["window"] == "weekly" and r["reset"]]
        return worst["pct"], (min(weekly) if weekly else None), worst["window"]

    def reset_of_binding(self, model: str) -> float | None:
        rows = rows_for_model(self.rows, model)
        windows = [r for r in rows if r["window"] in ("five_hour", "weekly")] or rows
        return min(windows, key=lambda r: r["pct"])["reset"] if windows else None


def _epoch(text: str) -> float | None:
    try:
        return datetime.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def parse_usage(text: str) -> Usage:
    """Parse the output of `agy usage`: tab separated `group, label, NN%, reset time` lines."""
    if "sign in" in text.lower():
        return Usage(signed_in=False, error=text.strip().splitlines()[0] if text.strip() else "not signed in")
    rows: list[dict[str, Any]] = []
    for line in text.splitlines():
        parts = [p.strip() for p in line.split("\t")]
        if len(parts) < 3 or not parts[2].endswith("%"):
            continue
        try:
            pct = int(float(parts[2][:-1]))
        except ValueError:
            continue
        label = parts[1].lower()
        window = "five_hour" if "five hour" in label else "weekly" if "weekly" in label else label
        rows.append({"group": parts[0], "window": window, "pct": pct,
                     "reset": _epoch(parts[3]) if len(parts) > 3 else None})
    if not rows:
        return Usage(signed_in=True, error="no usage rows in agy output")
    return Usage(rows=rows)


def rows_for_model(rows: list[dict[str, Any]], model: str) -> list[dict[str, Any]]:
    """The usage rows that apply to `model`: its family's group (gemini-* -> 'Gemini Models'), else every row."""
    family = model.lower().split("-")[0] if model else ""
    matched = [r for r in rows if family and family in str(r["group"]).lower()]
    return matched or rows


def read_usage(agy_argv: list[str], timeout: float = USAGE_TIMEOUT) -> Usage:
    """Run `agy usage` as the given account. Never raises."""
    try:
        proc = subprocess.run([*agy_argv, "usage"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return Usage(signed_in=True, error=f"cannot run agy usage: {exc}", fetched=time.time())
    usage = parse_usage(proc.stdout + ("\n" + proc.stderr if "sign in" in proc.stderr.lower() else ""))
    usage.fetched = time.time()
    if proc.returncode != 0 and usage.signed_in and not usage.rows:
        usage.error = (proc.stderr.strip().splitlines() or [f"agy usage exited {proc.returncode}"])[-1]
    return usage


def default_state_path() -> pathlib.Path:
    override = os.environ.get("AGW_STATE_DIR")
    base = pathlib.Path(override) if override else pathlib.Path(
        os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")) / "agw"
    return base / "accounts.json"


@dataclasses.dataclass
class Status:
    account: Account
    usage: Usage
    exhausted_until: float = 0.0
    eligible: bool = False
    headroom: int | None = None
    binding: str = ""
    note: str = ""


class Router:
    """Chooses an account per task. Thread safe; remembers exhausted accounts across runs in a small JSON file."""

    def __init__(self, accounts: list[Account], agy_path: list[str], floor: int = 5, ttl: int = 60,
                 state_path: pathlib.Path | None = None, fetch: Callable[[list[str]], Usage] | None = None,
                 now: Callable[[], float] = time.time) -> None:
        self.accounts = accounts
        self.agy_path = agy_path
        self.floor = floor
        self.ttl = ttl
        self.state_path = state_path or default_state_path()
        self._fetch = fetch or read_usage
        self._now = now
        self._lock = threading.Lock()
        self._usage: dict[str, Usage] = {}
        self._fetch_locks: dict[str, threading.Lock] = {}

    # ---- persistent state (shared by every agw process: exhausted marks and the usage cache) ---------------------
    def _state(self) -> dict[str, Any]:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write_state(self, state: dict[str, Any]) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_name(f".{self.state_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, self.state_path)
        except OSError:
            pass

    def _load(self) -> dict[str, float]:
        try:
            return {k: float(v) for k, v in self._state().get("exhausted", {}).items()}
        except (ValueError, AttributeError, TypeError):
            return {}

    def exhausted_until(self, name: str) -> float:
        until = self._load().get(name, 0.0)
        return until if until > self._now() else 0.0

    def mark_exhausted(self, name: str, model: str = "") -> float:
        """Record that `name` ran out of quota. Returns when it should be tried again (epoch)."""
        account = next((a for a in self.accounts if a.name == name), None)
        until = 0.0
        if account is not None:
            usage = self._get_usage(account, fresh=True)
            reset = usage.reset_of_binding(model) if usage.rows else None
            if reset and reset > self._now():
                until = reset
        until = until or self._now() + FALLBACK_EXHAUSTED_SECONDS
        with self._lock:
            state = self._state()
            state["exhausted"] = {k: v for k, v in self._load().items() if v > self._now()} | {name: until}
            self._write_state(state)
        return until

    def clear_exhausted(self, name: str | None = None) -> None:
        with self._lock:
            state = self._state()
            state["exhausted"] = {} if name is None else {k: v for k, v in self._load().items() if k != name}
            self._write_state(state)

    # ---- usage: memory cache, then disk cache, then one `agy usage` call per account --------------------------------
    def _cached(self, name: str) -> Usage | None:
        with self._lock:
            mem = self._usage.get(name)
        if mem is not None and self._now() - mem.fetched < self.ttl:
            return mem
        raw = self._state().get("usage", {}).get(name)
        if isinstance(raw, dict):
            try:
                disk = Usage(signed_in=bool(raw["signed_in"]), error=str(raw.get("error", "")),
                             rows=list(raw.get("rows", [])), fetched=float(raw["fetched"]))
            except (KeyError, TypeError, ValueError):
                return None
            if self._now() - disk.fetched < self.ttl:
                with self._lock:
                    self._usage[name] = disk
                return disk
        return None

    def _get_usage(self, account: Account, fresh: bool = False) -> Usage:
        if not fresh and (hit := self._cached(account.name)) is not None:
            return hit
        with self._fetch_locks.setdefault(account.name, threading.Lock()):     # one fetch per account at a time
            if not fresh and (hit := self._cached(account.name)) is not None:   # another thread just did it
                return hit
            usage = self._fetch(account.agy_argv(self.agy_path))
            usage.fetched = self._now()
        with self._lock:
            self._usage[account.name] = usage
            state = self._state()
            if usage.signed_in and not usage.error:                      # never cache failures
                state.setdefault("usage", {})[account.name] = {
                    "fetched": usage.fetched, "signed_in": usage.signed_in, "error": "", "rows": usage.rows}
            else:
                state.get("usage", {}).pop(account.name, None)
            self._write_state(state)
        return usage

    def prefetch(self, fresh: bool = False) -> None:
        """Read every account's usage at the same time: one `agy usage` takes seconds, so doing them one after
        another is what made this slow."""
        if len(self.accounts) < 2:
            for account in self.accounts:
                self._get_usage(account, fresh=fresh)
            return
        with ThreadPoolExecutor(max_workers=len(self.accounts)) as pool:
            list(pool.map(lambda a: self._get_usage(a, fresh=fresh), self.accounts))

    # ---- choosing ----------------------------------------------------------------------------------------------
    def statuses(self, model: str, fresh: bool = False) -> list[Status]:
        self.prefetch(fresh=fresh)
        exhausted = self._load()
        out: list[Status] = []
        for account in self.accounts:
            usage = self._get_usage(account)
            until = exhausted.get(account.name, 0.0)
            until = until if until > self._now() else 0.0
            head, _weekly, binding = usage.headroom(model) if usage.signed_in else (None, None, "")
            st = Status(account, usage, until, headroom=head, binding=binding)
            if not usage.signed_in:
                st.note = "not signed in"
            elif until:
                st.note = "marked exhausted"
            elif head is not None and head < self.floor:
                st.note = f"below {self.floor}% ({binding.replace('_', ' ')})"
            else:
                st.eligible = True
                st.note = "unknown usage" if head is None else ""
            out.append(st)
        return out

    def pick(self, model: str, exclude: set[str] | frozenset[str] = frozenset()) -> tuple[Account, str] | None:
        """(account, why) for the next task, or None when every account is unusable or excluded.

        Rule: among eligible accounts take the one with the most headroom; accounts within CLOSE_POINTS of the
        best are tied, and the tie goes to the sooner weekly reset (use it before it is lost), then config order.
        If every account is below the floor, the best of them is still used rather than refusing to run."""
        return self.choose(self.statuses(model), model, exclude)

    def choose(self, statuses: list[Status], model: str,
               exclude: set[str] | frozenset[str] = frozenset()) -> tuple[Account, str] | None:
        """The pick rule applied to already-read statuses (no further `agy usage` calls)."""
        candidates = [s for s in statuses if s.account.name not in exclude and s.usage.signed_in
                      and not s.exhausted_until]
        if not candidates:
            return None
        pool = [s for s in candidates if s.eligible] or candidates
        known = [s for s in pool if s.headroom is not None]
        if not known:
            return pool[0].account, "usage unknown"
        best = max(s.headroom for s in known)                      # type: ignore[type-var]
        # Close accounts are tied; but when everything is under the floor the fullest one simply wins.
        spread = CLOSE_POINTS if any(s.eligible for s in pool) else 0
        tied = [s for s in known if best - s.headroom <= spread]   # type: ignore[operator]

        def weekly_reset(s: Status) -> float:
            _h, weekly, _b = s.usage.headroom(model)
            return weekly if weekly else float("inf")

        chosen = min(tied, key=lambda s: (weekly_reset(s), self.accounts.index(s.account)))
        why = f"{chosen.headroom}% left" + ("" if len(tied) == 1 else ", earliest weekly reset of close accounts")
        if not any(s.eligible for s in pool):
            why += " (all accounts below the floor)"
        return chosen.account, why
