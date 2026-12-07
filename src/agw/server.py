"""The app's local HTTP server (standard library only).

It can start agents and apply patches, so it treats every request as hostile until proven otherwise:
- listens on 127.0.0.1 only, and rejects any other Host header (DNS rebinding);
- every /api call except the handshake needs the secret token in a custom header, which a foreign web page can
  neither read nor send (no cookies, so there is nothing to ride on);
- the launcher puts a single-use ticket in the window URL, never the token (argv is visible in `ps`);
- ids are looked up in known projects, runs and tasks, never turned into paths as given;
- worker output is data: the page renders it as text only, under a strict Content-Security-Policy.
"""
from __future__ import annotations

import hashlib
import hmac
import http.server
import json
import os
import pathlib
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
from typing import Any

from agw import __version__, codex, dashboard, live, registry, routing
from agw.accounts import Account, Router
from agw.config import ConfigError, load_config
from agw.gitops import GitError, RepoInfo, apply_patch, repo_info
from agw.models import ENGINES, MODES, TIERS

HOST = "127.0.0.1"
DEFAULT_PORT = 7777
MAX_BODY = 64 * 1024
USAGE_TTL = 60
TICKET_TTL = 60
WEB = pathlib.Path(__file__).resolve().parent / "web"
BIN = pathlib.Path(__file__).resolve().parents[2] / "bin" / "agw"
STATIC = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
          "/style.css": ("style.css", "text/css"), "/icon.svg": ("icon.svg", "image/svg+xml")}
_RUN_RE = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{4}")
_TASK_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
CSP = "default-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"


def proof(token: str, nonce: str) -> str:
    """Lets the launcher check that whatever answers on the port really knows the token, without sending it."""
    return hmac.new(token.encode(), nonce.encode(), hashlib.sha256).hexdigest()


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class Usage:
    """Quota readings are slow (agy takes seconds), so they refresh in the background and are served from memory."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.data: dict[str, Any] = {"accounts": [], "fetched": 0.0, "refreshing": False, "error": ""}

    def get(self, fresh: bool = False) -> dict[str, Any]:
        with self.lock:
            stale = time.time() - self.data["fetched"] > USAGE_TTL
            if (fresh or stale) and not self.data["refreshing"]:
                self.data["refreshing"] = True
                threading.Thread(target=self._refresh, args=(fresh,), daemon=True).start()
            return dict(self.data)

    def _refresh(self, fresh: bool) -> None:
        accounts, error = [], ""
        try:
            accounts = read_accounts(fresh)
        except Exception as exc:  # noqa: BLE001 - shown in the UI instead of killing the thread
            error = f"{type(exc).__name__}: {exc}"
        with self.lock:
            self.data = {"accounts": accounts, "fetched": time.time(), "refreshing": False, "error": error}


def _windows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    found = {r["window"]: {"window": r["window"], "left": r["pct"], "reset": r["reset"]} for r in rows}
    return [found[name] for name in ("five_hour", "weekly") if name in found]


def read_accounts(fresh: bool = False) -> list[dict[str, Any]]:
    """Every login's remaining quota: the Google accounts (or the one normal login) and Codex."""
    config = load_config(None)
    pool = [Account(name, home) for name, home in config.accounts.items()] or [Account("main")]
    router = Router(pool, config.agy_path, floor=config.quota_floor, ttl=config.usage_ttl_seconds)
    statuses = router.statuses(config.model, fresh=fresh)
    chosen = router.choose(statuses, config.model)
    out = []
    for status in statuses:
        rows = [r for r in status.usage.rows
                if str(r["group"]).lower().startswith(config.model.split("-")[0])]
        out.append({"engine": "agy", "name": status.account.name, "windows": _windows(rows or status.usage.rows),
                    "signed_in": status.usage.signed_in, "note": status.note or status.usage.error,
                    "next": bool(chosen and chosen[0].name == status.account.name)})
    if codex.check_available(config.codex_path)[0]:
        usage = codex.read_usage(config.codex_path)
        out.append({"engine": "codex", "name": "codex", "windows": _windows(usage.rows),
                    "signed_in": usage.signed_in, "note": usage.error, "next": False})
    return out


class App:
    def __init__(self, token: str, port: int) -> None:
        self.token = token
        self.port = port
        self.usage = Usage()
        self.tickets: dict[str, float] = {}
        self.lock = threading.Lock()

    # ---- helpers -----------------------------------------------------------------------------------------------
    def new_ticket(self) -> str:
        ticket = secrets.token_urlsafe(24)
        with self.lock:
            now = time.time()
            self.tickets = {k: v for k, v in self.tickets.items() if v > now} | {ticket: now + TICKET_TTL}
        return ticket

    def redeem(self, ticket: str) -> str:
        with self.lock:
            expires = self.tickets.pop(ticket, 0.0)
        if expires < time.time():
            raise ApiError(403, "this link was already used or has expired; run `agw` again")
        return self.token

    @staticmethod
    def repo(key: object) -> RepoInfo:
        repo = dashboard.open_repo(str(key))
        if repo is None:
            raise ApiError(404, "unknown project")
        return repo

    @staticmethod
    def run_dir(repo: RepoInfo, run_id: object) -> pathlib.Path:
        from agw import runner

        path = runner.runs_root(repo) / str(run_id)
        if not _RUN_RE.fullmatch(str(run_id)) or not path.is_dir():
            raise ApiError(404, "unknown run")
        return path

    def task_dir(self, body: dict[str, Any]) -> tuple[RepoInfo, pathlib.Path, str]:
        repo = self.repo(body.get("repo"))
        run_dir = self.run_dir(repo, body.get("run"))
        task = str(body.get("task"))
        if not _TASK_RE.fullmatch(task) or not (run_dir / task).is_dir():
            raise ApiError(404, "unknown agent")
        return repo, run_dir, task

    def running_task(self, body: dict[str, Any]) -> pathlib.Path:
        from agw import runner

        _repo, run_dir, task = self.task_dir(body)
        alive = runner.is_run_alive(registry.read_json(run_dir / "run.json", {}))
        if not alive or (run_dir / task / "result.json").is_file():
            raise ApiError(409, "this agent has already finished")
        return run_dir / task

    # ---- reads -------------------------------------------------------------------------------------------------
    def state(self, _query: dict[str, str]) -> Any:
        return dashboard.sessions()

    def task(self, query: dict[str, str]) -> Any:
        repo = self.repo(query.get("repo"))
        run, task = query.get("run", ""), query.get("task", "")
        if not _RUN_RE.fullmatch(run) or not _TASK_RE.fullmatch(task):
            raise ApiError(404, "unknown agent")
        from agw import runner

        run_dir = runner.runs_root(repo) / run
        if (run_dir / task).is_dir():
            return dashboard.detail(run_dir, task)
        found = dashboard.history_detail(str(query.get("repo")), run, task)
        if found is not None:
            return found
        raise ApiError(404, "unknown agent")

    def quota(self, query: dict[str, str]) -> Any:
        return self.usage.get(fresh=query.get("fresh") == "1")

    def tiers(self, _query: dict[str, str]) -> Any:
        config = load_config(None)
        return {"tiers": routing.tier_table(config), "engine": config.engine}

    # ---- actions -----------------------------------------------------------------------------------------------
    def say(self, body: dict[str, Any]) -> Any:
        message = str(body.get("message", "")).strip()
        if not message:
            raise ApiError(400, "write what the agent should do differently")
        live.send_control(self.running_task(body), "steer", message)
        return {"ok": "sent: the agent is interrupted and resumes with your message"}

    def stop(self, body: dict[str, Any]) -> Any:
        live.send_control(self.running_task(body), "stop")
        return {"ok": "stop sent"}

    def apply(self, body: dict[str, Any]) -> Any:
        repo, run_dir, task = self.task_dir(body)
        owner = dashboard.owner_of(registry.read_json(run_dir / "run.json", {}), [repo.main_root])
        if os.path.realpath(owner or "/") != os.path.realpath(repo.main_root):
            raise ApiError(409, "this run belongs to another worktree; apply it from there with `agw apply`")
        patch = run_dir / task / "diff.patch"
        if not patch.is_file() or not (run_dir / task / "result.json").is_file():
            raise ApiError(409, "there is no finished patch to apply")
        with self.lock:                                       # two clicks must not apply twice
            if (run_dir / task / "applied").is_file():
                raise ApiError(409, "already applied")
            how, stderr = apply_patch(repo.main_root, str(patch))
            if how not in ("applied", "applied-3way"):
                raise ApiError(409, f"conflict, check `git status`: {stderr.strip()[:600]}")
            (run_dir / task / "applied").touch()
        return {"ok": "applied to the working tree, not committed"}

    def clean(self, body: dict[str, Any]) -> Any:
        from agw import runner

        repo = self.repo(body.get("repo"))
        run_dir = self.run_dir(repo, body.get("run"))
        if runner.is_run_alive(registry.read_json(run_dir / "run.json", {})):
            raise ApiError(409, "this run is still going; stop its agents first")
        return {"ok": runner.clean(repo, load_config(repo.main_root), run_dir.name)}

    def add_project(self, body: dict[str, Any]) -> Any:
        path = os.path.expanduser(str(body.get("path", "")).strip())
        if not os.path.isabs(path) or not os.path.isdir(path):
            raise ApiError(400, "give the full path of a folder")
        try:
            root = repo_info(path).main_root
        except (GitError, OSError):
            raise ApiError(400, "that folder is not a git repository") from None
        return {"id": registry.register_repo(root)}

    def start(self, body: dict[str, Any]) -> Any:
        """Start one agent. Only the fields below reach the task file: no commands can be passed in from the page
        (the project's own configured setup and acceptance commands still apply, as on the command line)."""
        repo = self.repo(body.get("repo"))
        goal = str(body.get("goal", "")).strip()
        title = str(body.get("title", "")).strip()[:80]
        engine, tier, mode = body.get("engine"), body.get("tier"), body.get("mode")
        if not goal:
            raise ApiError(400, "describe what the agent should do")
        if engine not in ENGINES or tier not in TIERS or mode not in MODES:
            raise ApiError(400, "pick an engine, a tier and a mode")
        slug = re.sub(r"[^a-z0-9]+", "-", (title or goal).lower()).strip("-")[:32].strip("-") or "task"
        task = {"id": slug, "title": title or goal[:80], "goal": goal, "engine": engine, "tier": tier, "mode": mode}
        spec = {"version": 1, "snapshot_dirty": bool(body.get("include_changes")), "tasks": [task]}
        stamp = f"{int(time.time())}-{secrets.token_hex(3)}"
        folder = registry.private_dir(registry.state_dir() / "app-runs")
        registry.write_private(folder / f"{stamp}.json", spec)
        env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID")}
        env[registry.ORIGIN_VAR] = "app"
        log = folder / f"{stamp}.log"
        with open(log, "wb") as out:
            proc = subprocess.Popen([sys.executable, str(BIN), "run", str(folder / f"{stamp}.json")],
                                    cwd=repo.main_root, env=env, stdin=subprocess.DEVNULL, stdout=out,
                                    stderr=subprocess.STDOUT, start_new_session=True)
        try:                                                  # a refused run fails within moments: say why
            if proc.wait(timeout=2.5) not in (0, 1):
                raise ApiError(400, log.read_text(encoding="utf-8", errors="replace").strip()[-600:])
        except subprocess.TimeoutExpired:
            threading.Thread(target=proc.wait, daemon=True).start()
        return {"ok": f"agent started: {slug}"}


GET = {"/api/state": App.state, "/api/task": App.task, "/api/usage": App.quota, "/api/tiers": App.tiers}
POST = {"/api/say": App.say, "/api/stop": App.stop, "/api/apply": App.apply, "/api/clean": App.clean,
        "/api/projects": App.add_project, "/api/run": App.start}


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "agw"
    sys_version = ""
    app: App

    def log_message(self, *_args: object) -> None:          # polling would fill the log
        pass

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, data: Any) -> None:
        self._send(status, dashboard.dumps(data), "application/json")

    def _local(self) -> bool:
        return self.headers.get("Host") in (f"127.0.0.1:{self.app.port}", f"localhost:{self.app.port}")

    def _authorized(self) -> bool:
        return hmac.compare_digest((self.headers.get("X-AGW-Token") or "").encode(), self.app.token.encode())

    def _dispatch(self, call: Any) -> None:
        try:
            self._json(200, call())
        except ApiError as exc:
            self._json(exc.status, {"error": str(exc)})
        except (ConfigError, ValueError, KeyError) as exc:
            self._json(400, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001 - one bad request must not stop the server
            sys.stderr.write(f"agw ui: {self.path.split('?')[0]}: {type(exc).__name__}: {exc}\n")
            self._json(500, {"error": f"{type(exc).__name__}: {exc}"})

    def do_GET(self) -> None:  # noqa: N802 - http.server's naming
        if not self._local():
            return self._json(403, {"error": "bad host"})
        url = urllib.parse.urlsplit(self.path)
        query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        if url.path in STATIC:
            name, content_type = STATIC[url.path]
            return self._send(200, (WEB / name).read_bytes(), content_type)
        if url.path == "/api/ping":
            return self._json(200, {"app": "agw", "version": __version__,
                                    "proof": proof(self.app.token, query.get("nonce", ""))})
        if not self._authorized():
            return self._json(401, {"error": "not signed in; open the app with `agw`"})
        handler = GET.get(url.path)
        if handler is None:
            return self._json(404, {"error": "not found"})
        self._dispatch(lambda: handler(self.app, query))

    def do_POST(self) -> None:  # noqa: N802
        origin = self.headers.get("Origin")
        if not self._local() or (origin and origin not in (f"http://127.0.0.1:{self.app.port}",
                                                          f"http://localhost:{self.app.port}")):
            return self._json(403, {"error": "bad origin"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if not 0 <= length <= MAX_BODY or self.headers.get_content_type() != "application/json":
            return self._json(400, {"error": "expected a small JSON body"})
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return self._json(400, {"error": "expected a JSON object"})
        path = urllib.parse.urlsplit(self.path).path
        if path == "/api/redeem":
            return self._dispatch(lambda: {"token": self.app.redeem(str(body.get("ticket", "")))})
        if not self._authorized():
            return self._json(401, {"error": "not signed in; open the app with `agw`"})
        if path == "/api/ticket":
            return self._json(200, {"ticket": self.app.new_ticket()})
        if path == "/api/shutdown":
            self._json(200, {"ok": "stopping"})
            return threading.Thread(target=self.server.shutdown, daemon=True).start()
        handler = POST.get(path)
        if handler is None:
            return self._json(404, {"error": "not found"})
        self._dispatch(lambda: handler(self.app, body))


def make_server(token: str, port: int) -> http.server.ThreadingHTTPServer:
    app = App(token, port)
    handler = type("BoundHandler", (Handler,), {"app": app})
    server = http.server.ThreadingHTTPServer((HOST, port), handler)
    server.daemon_threads = True
    app.port = server.server_address[1]                     # port 0 in tests
    return server
