"""What the app needs beyond one repository: which projects have runs, who started a run, and a history of runs
that `agw clean` removed. Everything lives in a private per-user state directory. Best effort: a failure here
never breaks a run.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
from collections.abc import Mapping
from typing import Any

MAX_REPOS = 100
MAX_HISTORY = 200
ORIGIN_VAR = "AGW_ORIGIN"            # set to "app" for runs the UI starts

# (planner, variable holding its session id). Codex first: a Codex started from inside Claude Code inherits
# Claude's variables, and the innermost planner is the one that started the run.
_PLANNERS = (("codex", "CODEX_THREAD_ID"), ("claude", "CLAUDE_CODE_SESSION_ID"))


def state_dir() -> pathlib.Path:
    override = os.environ.get("AGW_STATE_DIR")
    if override:
        return pathlib.Path(override)
    return pathlib.Path(os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")) / "agw"


def private_dir(path: pathlib.Path) -> pathlib.Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def write_private(path: pathlib.Path, data: Any) -> None:
    """Atomically write JSON readable only by this user."""
    private_dir(path.parent)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    os.replace(tmp, path)


def read_json(path: pathlib.Path, default: Any) -> Any:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default
    return data if isinstance(data, type(default)) else default


def origin(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Who is starting this run: {"planner": "claude" | "codex" | "app" | "terminal", "session": id or ""}."""
    env = os.environ if env is None else env
    if env.get(ORIGIN_VAR) == "app":
        return {"planner": "app", "session": ""}
    for planner, variable in _PLANNERS:
        if env.get(variable):
            return {"planner": planner, "session": env[variable]}
    return {"planner": "terminal", "session": ""}


def repo_id(main_root: str) -> str:
    return hashlib.sha256(os.path.realpath(main_root).encode()).hexdigest()[:12]


def _repos_file() -> pathlib.Path:
    return state_dir() / "repos.json"


def repos() -> dict[str, str]:
    """id -> main root of every project agw has seen, most recently used last."""
    return {k: v for k, v in read_json(_repos_file(), {}).items() if isinstance(v, str)}


def register_repo(main_root: str) -> str:
    key = repo_id(main_root)
    try:
        known = repos()
        if list(known)[-1:] != [key]:
            known.pop(key, None)
            known[key] = os.path.realpath(main_root)
            write_private(_repos_file(), dict(list(known.items())[-MAX_REPOS:]))
    except OSError:
        pass
    return key


def history_dir(key: str) -> pathlib.Path:
    return state_dir() / "history" / key


def save_history(key: str, run_id: str, record: dict[str, Any]) -> None:
    try:
        private_dir(state_dir() / "history")
        write_private(history_dir(key) / f"{run_id}.json", record)
        everything = sorted((state_dir() / "history").glob("*/*.json"), key=lambda p: p.name)
        for old in everything[:-MAX_HISTORY]:
            old.unlink()
    except (OSError, TypeError, ValueError):
        pass


_HISTORY_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def history(key: str) -> list[dict[str, Any]]:
    """Cleaned runs without their per-agent detail. Cached: the app asks every few seconds."""
    out = []
    for path in sorted(history_dir(key).glob("*.json")):
        try:
            stamp = path.stat().st_mtime
        except OSError:
            continue
        cached = _HISTORY_CACHE.get(str(path))
        if cached is None or cached[0] != stamp:
            record = read_json(path, {})
            for agent in record.get("agents", []):
                agent.pop("detail", None)
            cached = _HISTORY_CACHE[str(path)] = (stamp, record)
        if cached[1]:
            out.append(dict(cached[1]))
    return out
