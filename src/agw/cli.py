"""Command line interface: argparse, the subcommands, exit codes and signal handling."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import pathlib
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import traceback
from collections.abc import Callable, Iterator
from typing import NoReturn

from agw import __version__, runner
from agw.agy import check_available, live_check, parse_stream
from agw.config import (PROJECT_CONFIG_NAME, ConfigError, default_worktree_dir, load_config, render_config,
                        user_config_path, worktree_dir_problem)
from agw import codex, live, registry
from agw.routing import check_routes, render_tiers
from agw.accounts import ISOLATE_BIN, Account, Router
from agw.gitops import GitError, RepoInfo, apply_patch, repo_info
from agw.models import (EXIT_ENV, EXIT_INTERRUPTED, EXIT_OK, EXIT_TASKS_FAILED, EXIT_USAGE, Config, task_result_from_dict,
                        to_jsonable)
from agw.summary import fmt_duration, render_events, render_runs_list, render_summary, render_task_detail
from agw.tasks import TaskFileError, check_attempts, load_taskset
from agw.verify import path_within

MIN_GIT = (2, 31)
MIN_PYTHON = (3, 11)
_TASK_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*")


class CliError(Exception):
    """A failure that ends the command with `agw: error: <message>` on stderr and the given exit code."""

    def __init__(self, message: str, code: int) -> None:
        super().__init__(message)
        self.code = code


# ---- output helpers -----------------------------------------------------------------------------------------------

def _silence_stdout() -> None:
    """After a broken pipe, point stdout at /dev/null so the interpreter does not complain again at exit."""
    try:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    except (OSError, ValueError, AttributeError):
        pass


def _emit(text: str) -> None:
    """Write text to stdout; survives unencodable characters (C locale) and a closed pipe."""
    try:
        try:
            sys.stdout.write(text)
        except UnicodeEncodeError:
            encoding = getattr(sys.stdout, "encoding", None) or "ascii"
            sys.stdout.write(text.encode(encoding, "replace").decode(encoding))
        sys.stdout.flush()
    except BrokenPipeError:
        _silence_stdout()


def _err(text: str) -> None:
    try:
        sys.stderr.write(text + "\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


def _fail(message: str, code: int) -> CliError:
    return CliError(message, code)


# ---- shared steps ---------------------------------------------------------------------------------------------------

def _repo(require_commits: bool = False) -> RepoInfo:
    try:
        cwd = os.getcwd()
    except OSError as exc:
        raise _fail(f"cannot determine the current directory: {exc.strerror or exc}", EXIT_ENV) from exc
    try:
        repo = repo_info(cwd)
    except GitError as exc:
        if exc.returncode == 127:
            raise _fail(f"git is not available: {exc.stderr.strip()}", EXIT_ENV) from exc
        raise _fail("not a git repository; agw needs git (git init && git commit first)", EXIT_ENV) from exc
    if require_commits and not repo.head_sha:
        raise _fail("repository has no commits yet", EXIT_ENV)
    return repo


def _config(repo: RepoInfo | None, overrides: dict[str, object] | None = None) -> Config:
    try:
        return load_config(repo.main_root if repo else None, overrides)
    except ConfigError as exc:
        raise _fail(str(exc), EXIT_USAGE) from exc


def _resolve_run(repo: RepoInfo, run: str) -> str:
    try:
        return runner.resolve_run_id(repo, run)
    except KeyError:
        raise _fail("no runs in this repository" if run == "last" else f"unknown run '{run}'", EXIT_USAGE) from None


def _task_dir(repo: RepoInfo, run_id: str, task: str) -> str:
    run_dir = runner.runs_root(repo) / run_id
    if not _TASK_NAME_RE.fullmatch(task) or not (run_dir / task).is_dir():
        if any(row["id"] == task for row in live.task_states(run_dir, True)):
            raise _fail(f"task '{task}' in run {run_id} has not started", EXIT_USAGE)
        raise _fail(f"unknown task '{task}' in run {run_id}", EXIT_USAGE)
    return str(run_dir / task)


def _task_result(task_dir: str):
    try:
        with open(os.path.join(task_dir, "result.json"), encoding="utf-8") as fh:
            return task_result_from_dict(json.load(fh))
    except (OSError, ValueError, TypeError) as exc:
        raise _fail(f"no usable result.json for task '{os.path.basename(task_dir)}'", EXIT_USAGE) from exc


def _read_text(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return None


@contextlib.contextmanager
def _cancel_on_signals(cancel: threading.Event) -> Iterator[None]:
    """SIGINT/SIGTERM (and SIGHUP, unless ignored as under nohup) set `cancel` instead of killing agw, so the
    workers are stopped and the worktrees removed before exit. Only possible on the main thread."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def handler(_signum: int, _frame: object) -> None:
        cancel.set()

    saved: dict[int, object] = {}
    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            previous = signal.getsignal(sig)
            if name == "SIGHUP" and previous == signal.SIG_IGN:
                continue
            signal.signal(sig, handler)
            saved[sig] = previous
        except (ValueError, OSError):
            continue
    try:
        yield
    finally:
        for sig, previous in saved.items():
            try:
                signal.signal(sig, previous)  # type: ignore[arg-type]
            except (ValueError, OSError, TypeError):
                pass


# ---- run -----------------------------------------------------------------------------------------------------------

def _load_tasks(source: str):
    try:
        if source == "-":
            stream = sys.stdin
            raw = getattr(stream, "buffer", None)
            try:
                text = raw.read().decode("utf-8") if raw is not None else stream.read()
            except UnicodeDecodeError:
                raise TaskFileError(["stdin: not valid UTF-8"]) from None
            return load_taskset("-", io.StringIO(text))
        return load_taskset(source, io.StringIO(""))
    except TaskFileError as exc:
        raise _fail("\n".join(exc.errors), EXIT_USAGE) from exc


_SANDBOXED = ("running inside Codex's sandbox (no network). Run this agw command outside the sandbox: "
              "request escalated permissions for it.")


def _in_codex_sandbox() -> bool:
    """True when Codex's sandbox is actually blocking us. The variable alone does not say so: Codex leaves
    CODEX_SANDBOX_NETWORK_DISABLED set on commands it runs outside the sandbox, so try to open a socket too."""
    if not os.environ.get("CODEX_SANDBOX_NETWORK_DISABLED"):
        return False
    try:
        socket.socket().close()
    except PermissionError:
        return True
    return False


def _refuse_in_codex_sandbox() -> None:
    """Without network every worker would fail one by one, so say why up front."""
    if _in_codex_sandbox():
        raise _fail(_SANDBOXED, EXIT_ENV)


def cmd_run(args: argparse.Namespace) -> int:
    if not args.check:
        _refuse_in_codex_sandbox()
    repo = _repo(require_commits=True)
    config = _config(repo, {"max_parallel": args.parallel, "engine": args.engine})
    if args.model == "":
        raise _fail("--model: must not be empty", EXIT_USAGE)
    taskset = _load_tasks(args.tasks)
    problems = check_attempts(taskset, config.retry_limit) + check_routes(taskset, config, args.model)
    if problems:
        raise _fail("\n".join(problems), EXIT_USAGE)
    if args.check:
        _emit(f"ok: {len(taskset.tasks)} task(s), nothing was run\n")
        return EXIT_OK
    engines = {task.engine or config.engine for task in taskset.tasks}
    checks = [(check_available, config.agy_path, "agy"), (codex.check_available, config.codex_path, "codex")]
    for check, path, engine in checks:
        if engine in engines:
            available, detail = check(path)
            if not available:
                raise _fail(detail, EXIT_ENV)

    cancel = threading.Event()
    try:
        with _cancel_on_signals(cancel):
            result = runner.execute_run(taskset, config, repo, model_override=args.model, cancel=cancel,
                                        progress=sys.stderr if args.progress else None)
    except runner.RunError as exc:
        raise _fail(str(exc), exc.exit_code) from exc
    _emit(render_summary(result))
    return result.exit_code


# ---- show ----------------------------------------------------------------------------------------------------------

MAX_LOG_LINES = 200


def _tail_text(text: str, limit: int = MAX_LOG_LINES) -> str:
    """The last `limit` lines of text, with a marker line when earlier lines were left out."""
    lines = text.splitlines()
    if len(lines) <= limit:
        return text if text.endswith("\n") else text + "\n"
    return f"[... {len(lines) - limit} earlier lines omitted ...]\n" + "\n".join(lines[-limit:]) + "\n"


def _log_view(task_dir: str) -> str:
    """`show --log`: setup log, acceptance log and the tail of agy's stderr, each under its own header."""
    setup = _read_text(os.path.join(task_dir, "setup.log"))
    accept = _read_text(os.path.join(task_dir, "accept.log"))
    stderr = _read_text(os.path.join(task_dir, "agy.stderr.txt"))
    sections: list[tuple[str, str]] = []
    if setup:
        sections.append(("setup", setup))
    if accept:
        sections.append(("acceptance", accept))
    if stderr and stderr.strip():
        sections.append(("agy stderr", stderr))
    if not sections:
        return "(no acceptance log)\n"
    if len(sections) == 1 and sections[0][0] == "acceptance":
        return _tail_text(accept or "")
    return "".join(f"== {title} ==\n{_tail_text(body)}" for title, body in sections)


_SHOW_VIEWS = ("diff", "log", "brief", "events", "report")


def cmd_show(args: argparse.Namespace) -> int:
    view = next((v for v in _SHOW_VIEWS if getattr(args, v)), None)
    repo = _repo()
    if args.run is None:
        if args.task is not None or view:
            raise _fail("a task or view option needs a RUN", EXIT_USAGE)
        _emit(render_runs_list(runner.list_runs(repo)))
        return EXIT_OK
    run_id = _resolve_run(repo, args.run)
    run_dir = runner.runs_root(repo) / run_id
    if args.task is None:
        if view:
            raise _fail(f"--{view} needs a task: agw show {run_id} TASK --{view}", EXIT_USAGE)
        summary = _read_text(str(run_dir / "summary.txt"))
        if summary is None:
            data = runner.load_run(repo, run_id)
            status = str(data.get("status", "unknown"))
            if status == "running" and not runner.is_run_alive(data):
                status = "abandoned"
            summary = f"run {run_id}: {status} (no summary yet)\n"
        _emit(summary)
        return EXIT_OK

    task_dir = _task_dir(repo, run_id, args.task)
    if view is None:
        _emit(render_task_detail(_task_result(task_dir)))
    elif view == "diff":
        _emit(_read_text(os.path.join(task_dir, "diff.patch")) or "(no diff)\n")
    elif view == "log":
        _emit(_log_view(task_dir))
    elif view == "brief":
        _emit(_read_text(os.path.join(task_dir, "brief.md")) or "(no brief)\n")
    elif view == "events":
        outcome = parse_stream(os.path.join(task_dir, "events.ndjson"), os.path.join(task_dir, "agy.stderr.txt"), 0)
        _emit(render_events(outcome.tool_calls))
    else:
        _emit(json.dumps(to_jsonable(_task_result(task_dir).report), indent=2, ensure_ascii=False) + "\n")
    return EXIT_OK


# ---- apply ---------------------------------------------------------------------------------------------------------

def cmd_apply(args: argparse.Namespace) -> int:
    repo = _repo()
    run_id = _resolve_run(repo, args.run)
    task_dir = _task_dir(repo, run_id, args.task)
    result = _task_result(task_dir)
    if result.mode != "edit":
        raise _fail(f"task {args.task} is a read task; there is nothing to apply", EXIT_USAGE)
    patch = os.path.join(task_dir, "diff.patch")
    if not os.path.isfile(patch):
        raise _fail(f"task {args.task} has no diff.patch (it produced no changes); nothing to apply", EXIT_USAGE)
    how, stderr = apply_patch(repo.main_root, patch)
    if how in ("applied", "applied-3way"):
        pathlib.Path(task_dir, "applied").touch()                # so the app can show it is already in the tree
    if how == "applied":
        count = len(result.diff.files) if result.diff else 0
        _emit(f"applied {args.task} ({count} {'file' if count == 1 else 'files'}) to working tree; not committed\n")
        return EXIT_OK
    if how == "applied-3way":
        _emit(f"applied {args.task} with 3-way merge; changes are staged; not committed\n")
        return EXIT_OK
    lines = [f"conflict applying {args.task}:"] + [f"  {line}" for line in stderr.strip().splitlines()]
    lines.append("If git left conflict markers or unmerged paths in the working tree, see `git status` "
                 "and resolve them.")
    _err("\n".join(lines))
    return EXIT_TASKS_FAILED


# ---- clean ---------------------------------------------------------------------------------------------------------

def cmd_clean(args: argparse.Namespace) -> int:
    if args.run is not None and args.all:
        raise _fail("RUN and --all cannot be combined", EXIT_USAGE)
    repo = _repo()
    config = _config(repo)
    try:
        message = runner.clean(repo, config, args.run, args.all, force=args.force)
    except KeyError:
        raise _fail("no runs in this repository" if args.run == "last" else f"unknown run '{args.run}'",
                    EXIT_USAGE) from None
    except ValueError as exc:
        raise _fail(str(exc), EXIT_USAGE) from exc
    _emit(message + "\n")
    return EXIT_OK


# ---- live view and control (ps, watch, dash, say, stop) -----------------------------------------------------------

def _run_alive(repo: RepoInfo, run_id: str) -> bool:
    return runner.is_run_alive(runner.load_run(repo, run_id))


def _live_runs(repo: RepoInfo, include_latest: bool) -> list[str]:
    """Ids of the runs that are running now; with `include_latest`, the newest run when none is."""
    names = runner._run_names(repo)
    alive = [n for n in names if _run_alive(repo, n)]
    return alive or (names[:1] if include_latest else [])


def _ps_repos() -> list[tuple[str, RepoInfo]]:
    """(label, repo) pairs for `ps`: this repository, or outside one every project agw has seen."""
    try:
        return [("", repo_info(os.getcwd()))]
    except (GitError, OSError):
        found: dict[str, tuple[str, RepoInfo]] = {}
        for root in registry.repos().values():
            try:
                repo = repo_info(root)
            except (GitError, OSError):
                continue
            found.setdefault(str(runner.runs_root(repo)), (os.path.basename(root), repo))
        return list(found.values())


def cmd_ps(args: argparse.Namespace) -> int:
    table: list[tuple[str, ...]] = []
    all_rows: list[dict] = []
    for project, repo in _ps_repos():
        for run_id in _live_runs(repo, include_latest=args.all):
            rows = live.task_states(runner.runs_root(repo) / run_id, _run_alive(repo, run_id))
            all_rows.extend(rows)
            for r in rows:
                elapsed = "" if r["elapsed"] is None else fmt_duration(r["elapsed"])
                last = r["last"] if r["state"] == "running" else ""
                table.append((run_id, r["id"], r["state"], elapsed, live.fmt_idle(r["idle"]),
                              f"{project}: {last}" if project else last))
    if args.line:
        _emit(live.status_line(all_rows) + ("\n" if all_rows else ""))
        return EXIT_OK
    if not table:
        _emit("no workers running\n")
        return EXIT_OK
    table.insert(0, ("RUN", "TASK", "STATE", "ELAPSED", "IDLE", "LAST"))
    _emit("".join(f"{run:<20}  {task:<22} {state:<9} {elapsed:>7} {idle:>5}  {last}".rstrip() + "\n"
                  for run, task, state, elapsed, idle, last in table))
    return EXIT_OK


def _pick_run_dir(repo: RepoInfo, run: str | None):
    run_id = _resolve_run(repo, run or "last")
    return run_id, runner.runs_root(repo) / run_id


def cmd_watch(args: argparse.Namespace) -> int:
    repo = _repo()
    run_id, run_dir = _pick_run_dir(repo, args.run)
    rows = live.task_states(run_dir, _run_alive(repo, run_id))
    ids = [r["id"] for r in rows]
    if args.task:
        if args.task not in ids:
            raise _fail(f"unknown task '{args.task}' in run {run_id}", EXIT_USAGE)
        ids = [args.task]
    color = sys.stdout.isatty() and "NO_COLOR" not in os.environ
    followers = {tid: live.Follower(run_dir / tid) for tid in ids}
    width = max((len(t) for t in ids), default=0)

    def show(tid: str, line: str) -> None:
        tag, _, text = line.partition("\t")
        prefix = f"{tid:<{width}} | " if len(ids) > 1 else ""
        _emit(prefix + live.paint(tag, f"{tag:<12} {text}", color) + "\n")

    try:
        while True:
            for tid, follower in followers.items():
                for line in follower.poll():
                    show(tid, line)
            if args.once:
                return EXIT_OK
            states = live.task_states(run_dir, _run_alive(repo, run_id))
            if all(r["state"] not in ("running", "pending") for r in states if r["id"] in ids):
                for tid, follower in followers.items():          # one last read after the final event
                    for line in follower.poll():
                        show(tid, line)
                _emit("-- all watched tasks finished --\n")
                return EXIT_OK
            threading.Event().wait(0.5)
    except KeyboardInterrupt:
        return EXIT_OK


def cmd_dash(args: argparse.Namespace) -> int:
    if not sys.stdout.isatty():
        raise _fail("agw dash needs a terminal; use `agw watch` for plain output", EXIT_USAGE)
    repo = _repo()
    run_id, run_dir = _pick_run_dir(repo, args.run)
    return live.dash(run_dir, lambda: _run_alive(repo, run_id), args.task)


def _control_target(args: argparse.Namespace) -> tuple[str, str]:
    repo = _repo()
    run_id = _resolve_run(repo, args.run)
    task_dir = _task_dir(repo, run_id, args.task)
    if os.path.isfile(os.path.join(task_dir, "result.json")):
        raise _fail(f"task {args.task} has already finished", EXIT_USAGE)
    if not _run_alive(repo, run_id):
        raise _fail(f"run {run_id} is not running", EXIT_USAGE)
    return run_id, task_dir


def cmd_say(args: argparse.Namespace) -> int:
    text = " ".join(args.message).strip()
    if not text:
        raise _fail("empty message", EXIT_USAGE)
    run_id, task_dir = _control_target(args)
    live.send_control(task_dir, "steer", text)
    _emit(f"sent to {args.task} (run {run_id}). The worker is interrupted within a second and resumes its "
          "conversation with your message; a command it was running is killed.\n")
    return EXIT_OK


def cmd_stop(args: argparse.Namespace) -> int:
    run_id, task_dir = _control_target(args)
    live.send_control(task_dir, "stop")
    _emit(f"stop sent to {args.task} (run {run_id}); the other tasks keep running\n")
    return EXIT_OK


# ---- accounts ------------------------------------------------------------------------------------------------------

def _router(config: Config) -> Router:
    if not config.accounts:
        raise _fail("no accounts configured; add [accounts.NAME] sections to your agw config (see README)", EXIT_USAGE)
    accounts = [Account(n, h) for n, h in config.accounts.items()]
    return Router(accounts, config.agy_path, floor=config.quota_floor, ttl=config.usage_ttl_seconds)


def _reset_text(epoch: float | None) -> str:
    if not epoch:
        return "-"
    secs = int(epoch - __import__("time").time())
    if secs <= 0:
        return "now"
    return f"{secs // 86400}d{secs % 86400 // 3600:02d}h" if secs >= 86400 else f"{secs // 3600}h{secs % 3600 // 60:02d}m"


def cmd_accounts(args: argparse.Namespace) -> int:
    _refuse_in_codex_sandbox()
    config = _config(_repo_or_none())
    if args.action == "login":
        if not args.name:
            raise _fail("usage: agw accounts login NAME", EXIT_USAGE)
        if args.name not in config.accounts:
            raise _fail(f"unknown account '{args.name}' (configured: {', '.join(config.accounts) or 'none'})", EXIT_USAGE)
        home = config.accounts[args.name]
        _err(f"Signing in '{args.name}'. agy prints a URL: open it in a browser, sign in with the Google account for "
             f"'{args.name}', and paste the code back. Quit agy afterwards." if home else
             "This is your normal login; run `agy` directly to change it.")
        argv = [ISOLATE_BIN, home, *config.agy_path] if home else list(config.agy_path)
        os.execvp(argv[0], argv)
    router = _router(config)
    if args.action == "reset":
        router.clear_exhausted(args.name)
        _emit("cleared the exhausted marks" + (f" for {args.name}" if args.name else "") + "\n")
        return EXIT_OK
    statuses = router.statuses(config.model, fresh=args.fresh)      # all accounts are read at the same time
    chosen = router.choose(statuses, config.model)
    rows = [f"{'account':<10} {'state':<14} {'5h left':>7} {'weekly':>7}  {'resets (5h / weekly)':<22} next"]
    for st in statuses:
        five = next((r for r in st.usage.rows if r["window"] == "five_hour"
                     and r["group"].lower().startswith(config.model.split("-")[0])), None)
        week = next((r for r in st.usage.rows if r["window"] == "weekly"
                     and r["group"].lower().startswith(config.model.split("-")[0])), None)
        state = ("not signed in" if not st.usage.signed_in else "exhausted" if st.exhausted_until
                 else "low" if st.note.startswith("below") else "ok")
        pct = lambda r: f"{r['pct']}%" if r else "-"       # noqa: E731
        resets = f"{_reset_text(five['reset'] if five else None)} / {_reset_text(week['reset'] if week else None)}"
        mark = "<- next task" if chosen and chosen[0].name == st.account.name else ""
        rows.append(f"{st.account.name:<10} {state:<14} {pct(five):>7} {pct(week):>7}  {resets:<22} {mark}")
        if st.usage.error and st.usage.signed_in:
            rows.append(f"           ! {st.usage.error}")
        if st.exhausted_until:
            rows.append(f"           marked exhausted for ~{_reset_text(st.exhausted_until)}")
    if codex.check_available(config.codex_path)[0]:
        usage = codex.read_usage(config.codex_path)
        five = next((r for r in usage.rows if r["window"] == "five_hour"), None)
        week = next((r for r in usage.rows if r["window"] == "weekly"), None)
        state = "not signed in" if not usage.signed_in else "ok" if usage.rows else "unknown"
        pct = lambda r: f"{r['pct']}%" if r else "-"           # noqa: E731
        resets = f"{_reset_text(five['reset'] if five else None)} / {_reset_text(week['reset'] if week else None)}"
        rows.append(f"{'codex':<10} {state:<14} {pct(five):>7} {pct(week):>7}  {resets:<22} (codex tasks)")
        if usage.error:
            rows.append(f"           ! {usage.error}")
    if chosen:
        rows.append(f"routing: {chosen[0].name} ({chosen[1]}); floor {config.quota_floor}%; model {config.model}")
    else:
        rows.append("routing: no account can take work right now")
    _emit("\n".join(rows) + "\n")
    return EXIT_OK


# ---- config --------------------------------------------------------------------------------------------------------

def _repo_or_none() -> RepoInfo | None:
    try:
        return repo_info(os.getcwd())
    except (GitError, OSError):
        return None


def cmd_ui(args: argparse.Namespace) -> int:
    from agw import app                                      # only the app needs the server modules

    try:
        if args.install:
            _emit(f"added to the app menu: {app.install_launcher()}\n")
        elif args.stop:
            _emit("stopped\n" if app.stop(args.port) else "not running\n")
        elif args.foreground:
            app.serve(args.port)
        else:
            _refuse_in_codex_sandbox()
            app.register_cwd()
            app.start(args.port)
            if args.no_open:
                _emit(f"running on http://127.0.0.1:{args.port} (open it with `agw`)\n")
            else:
                app.open_window(args.port)
                _emit(f"agw app opened (http://127.0.0.1:{args.port}); `agw ui --stop` stops the server\n")
    except app.AppError as exc:
        raise _fail(str(exc), EXIT_ENV) from exc
    return EXIT_OK


def cmd_tiers(_args: argparse.Namespace) -> int:
    _emit(render_tiers(_config(_repo_or_none())))
    return EXIT_OK


def cmd_config(_args: argparse.Namespace) -> int:
    _emit(render_config(_config(_repo_or_none())))
    return EXIT_OK


# ---- doctor --------------------------------------------------------------------------------------------------------

def _doctor_line(level: str, check: str, detail: str) -> str:
    return f"{level:<5}{check}: {detail}"


def _git_version() -> tuple[str, bool]:
    try:
        proc = subprocess.run(["git", "--version"], capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"git not found ({exc})", False
    text = proc.stdout.strip() or proc.stderr.strip()
    match = re.search(r"(\d+)\.(\d+)", text)
    if proc.returncode != 0 or not match:
        return f"cannot determine the git version ({text or 'exit ' + str(proc.returncode)})", False
    version = (int(match.group(1)), int(match.group(2)))
    needed = ".".join(map(str, MIN_GIT))
    return (text, True) if version >= MIN_GIT else (f"{text}; git {needed} or newer is required", False)


def _directory_problem(path: str) -> str:
    """Why `path` cannot serve as a worktree parent directory ("" when it can be used)."""
    if os.path.isdir(path):
        try:
            with tempfile.TemporaryFile(dir=path):
                return ""
        except OSError as exc:
            return f"not writable: {exc.strerror or exc}"
    if os.path.lexists(path):
        return "exists but is not a directory"
    parent = path
    while parent and not os.path.lexists(parent):
        next_parent = os.path.dirname(parent)
        if next_parent == parent:
            break
        parent = next_parent
    if os.path.isdir(parent) and os.access(parent, os.W_OK | os.X_OK):
        return ""
    return f"cannot be created below {parent}"


def cmd_doctor(args: argparse.Namespace) -> int:
    lines: list[str] = []
    failed = False

    def add(level: str, check: str, detail: str) -> None:
        nonlocal failed
        failed = failed or level == "FAIL"
        lines.append(_doctor_line(level, check, detail))

    version = ".".join(map(str, sys.version_info[:3]))
    needed = ".".join(map(str, MIN_PYTHON))
    if sys.version_info >= MIN_PYTHON:
        add("ok", "python", version)
    else:
        add("FAIL", "python", f"{version}; Python {needed} or newer is required")

    detail, good = _git_version()
    add("ok" if good else "FAIL", "git", detail)

    repo = _repo_or_none()
    config: Config | None = None
    config_error = ""
    try:
        config = load_config(repo.main_root if repo else None, None)
    except ConfigError as exc:
        config_error = str(exc)

    if config is not None:
        agy_path = config.agy_path
    else:
        agy_path = [os.environ["AGW_AGY"]] if os.environ.get("AGW_AGY") else ["agy"]
    available, agy_detail = check_available(agy_path)
    if available:
        resolved = [shutil.which(agy_path[0]) or agy_path[0], *agy_path[1:]]
        add("ok", "agy", f"{' '.join(resolved)} ({agy_detail})")
    else:
        add("FAIL", "agy", agy_detail)

    if _in_codex_sandbox():
        add("FAIL", "sandbox", _SANDBOXED)

    codex_path = config.codex_path if config is not None else ["codex"]
    codex_ok, codex_detail = codex.check_available(codex_path)
    wants_codex = config is not None and config.engine == "codex"
    if codex_ok:
        add("ok", "codex", codex_detail)
    elif wants_codex:                       # Codex is optional: say nothing when it is neither there nor wanted
        add("FAIL", "codex", codex_detail)

    if config is not None:
        files = [str(p) for p in (user_config_path(),
                                  (os.path.join(repo.main_root, PROJECT_CONFIG_NAME) if repo else None))
                 if p is not None and os.path.isfile(p)]
        add("ok", "config", ", ".join(files) if files else "no config files; built-in defaults")
    else:
        add("FAIL", "config", config_error)

    if repo is None:
        add("warn", "repo", "not inside a git repository (doctor runs anywhere, but agw run needs one)")
    elif not repo.head_sha:
        add("warn", "repo", f"{repo.main_root}: repository has no commits yet (agw run needs one)")
    else:
        add("ok", "repo", f"{repo.main_root} ({repo.branch or 'detached HEAD'} @ {repo.head_sha[:7]})")

    worktree_dir = config.worktree_dir if config is not None else default_worktree_dir()
    problem = _directory_problem(worktree_dir) or worktree_dir_problem(worktree_dir)
    add("FAIL" if problem else "ok", "worktree_dir", f"{worktree_dir}: {problem}" if problem else worktree_dir)

    if repo is not None and path_within(worktree_dir, repo.main_root):
        add("warn", "deny", f"worktree_dir {worktree_dir} is inside the repository, so the write guardrail "
                            "for the main tree is dropped; move worktree_dir outside the repo")
    else:
        add("ok", "deny", "worktrees are outside the repository; the write guardrail applies")

    if args.live:
        if config is None:
            add("FAIL", "live", "skipped: the config is invalid")
        elif not available:
            add("FAIL", "live", "skipped: agy is not available")
        else:
            kind, live_detail = live_check(config.agy_path, config.model)
            if kind == "ok":
                add("ok", "live", live_detail)
            else:
                add("FAIL", "live", f"{kind}: {live_detail}")

    if args.live and config is not None and codex_ok:
        kind, live_detail = codex.live_check(config.codex_path, config.codex_model)
        add("ok" if kind == "ok" else ("FAIL" if wants_codex else "warn"), "codex live",
            live_detail if kind == "ok" else f"{kind}: {live_detail}")

    if config is not None and config.accounts:
        if len(config.accounts) < 2:
            add("warn", "accounts", "only one account configured; routing needs two")
        present = [Account(n, h) for n, h in config.accounts.items() if not h or os.path.isdir(h)]
        for name, home in config.accounts.items():
            if home and not os.path.isdir(home):
                add("warn", f"account {name}", f"{home} does not exist yet; run: agw accounts login {name}")
        if args.live and present:
            statuses = {st.account.name: st for st in
                        Router(present, config.agy_path, ttl=config.usage_ttl_seconds).statuses(config.model)}
            for acct in present:
                usage = statuses[acct.name].usage
                good = usage.signed_in and bool(usage.rows)
                add("ok" if good else "warn", f"account {acct.name}",
                    "signed in" if good else (usage.error or "not signed in") + f"; run: agw accounts login {acct.name}")
    _emit("\n".join(lines) + "\n")
    return EXIT_ENV if failed else EXIT_OK


# ---- parser and main -------------------------------------------------------------------------------------------------

class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(EXIT_USAGE, f"agw: error: {message}\n")


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="agw", description="Hand well-specified tasks to Gemini workers (agy) in git worktrees, "
                                              "then verify and integrate the results.")
    parser.add_argument("--version", action="version", version=f"agw {__version__}")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    p = sub.add_parser("run", help="run the tasks of a tasks JSON file", description="Run tasks in parallel "
                       "worktrees and print a compact summary.")
    p.add_argument("tasks", nargs="?", default="-", metavar="TASKS", help="tasks JSON file, or - for stdin (default)")
    p.add_argument("--model", help="model for tasks that do not set one (overrides the config)")
    p.add_argument("--parallel", type=int, metavar="N", help="maximum parallel workers, 1-8 (overrides the config)")
    p.add_argument("--engine", choices=("agy", "codex"), help="engine for tasks that do not set one (overrides the config)")
    p.add_argument("--check", action="store_true", help="validate the tasks file and config, then exit")
    p.add_argument("--progress", action="store_true", help="print one line per task start/finish to stderr")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("show", help="list runs, or show a run or a task")
    p.add_argument("run", nargs="?", help="run id, or 'last'")
    p.add_argument("task", nargs="?", help="task id")
    views = p.add_mutually_exclusive_group()
    views.add_argument("--diff", action="store_true", help="print the task's diff.patch")
    views.add_argument("--log", action="store_true", help="print the acceptance log")
    views.add_argument("--brief", action="store_true", help="print the brief the worker received")
    views.add_argument("--events", action="store_true", help="print the condensed tool-call list")
    views.add_argument("--report", action="store_true", help="print the worker report as JSON")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("apply", help="apply an edit task's patch to the working tree (never commits)")
    p.add_argument("run", help="run id, or 'last'")
    p.add_argument("task", help="task id")
    p.set_defaults(func=cmd_apply)

    p = sub.add_parser("clean", help="remove stale worktrees, or a run's branches and records")
    p.add_argument("run", nargs="?", help="run id (or 'last') to remove completely")
    p.add_argument("--all", action="store_true", help="remove every run that is not running")
    p.add_argument("--force", action="store_true",
                   help="with RUN or --all: also remove runs that look alive (warns on stderr)")
    p.set_defaults(func=cmd_clean)

    p = sub.add_parser("ps", help="list running workers and what each is doing now",
                       description="Show the workers of the running run(s) in this repository.")
    p.add_argument("--all", action="store_true", help="when nothing is running, show the newest run instead")
    p.add_argument("--line", action="store_true", help="one compact line for a status bar (empty when idle)")
    p.set_defaults(func=cmd_ps)

    p = sub.add_parser("watch", help="follow what workers are doing, live (plain text)")
    p.add_argument("run", nargs="?", help="run id, or 'last' (default)")
    p.add_argument("task", nargs="?", help="only this task")
    p.add_argument("--once", action="store_true", help="print what happened so far and exit")
    p.set_defaults(func=cmd_watch)

    p = sub.add_parser("dash", help="full-screen dashboard: pick a worker, watch it, redirect or stop it")
    p.add_argument("run", nargs="?", help="run id, or 'last' (default)")
    p.add_argument("task", nargs="?", help="task to select first")
    p.set_defaults(func=cmd_dash)

    p = sub.add_parser("say", help="redirect a running worker: it is interrupted and resumes with your message")
    p.add_argument("run", help="run id, or 'last'")
    p.add_argument("task", help="task id")
    p.add_argument("message", nargs="+", help="what the worker should do differently")
    p.set_defaults(func=cmd_say)

    p = sub.add_parser("stop", help="stop one running worker (the rest of the run continues)")
    p.add_argument("run", help="run id, or 'last'")
    p.add_argument("task", help="task id")
    p.set_defaults(func=cmd_stop)

    p = sub.add_parser("accounts", help="show or manage the Google logins workers are routed across",
                       description="With no action: quota of every account and which one gets the next task. "
                                   "`login NAME` signs an account in (interactive). `reset [NAME]` clears exhausted marks.")
    p.add_argument("action", nargs="?", default="status", choices=("status", "login", "reset"))
    p.add_argument("name", nargs="?", help="account name (login, reset)")
    p.add_argument("--fresh", action="store_true", help="ignore the cached usage (up to usage_ttl_seconds old) and re-read")
    p.set_defaults(func=cmd_accounts)

    p = sub.add_parser("doctor", help="check the environment")
    p.add_argument("--live", action="store_true", help="also make one real, tiny agy call")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("ui", help="open the app (also what plain `agw` does)")
    p.add_argument("--port", type=int, default=7777)
    p.add_argument("--no-open", action="store_true", help="start the server without opening a window")
    p.add_argument("--foreground", action="store_true", help="run the server in this terminal")
    p.add_argument("--stop", action="store_true", help="stop the background server")
    p.add_argument("--install", action="store_true", help="add agw to the desktop app menu (Linux)")
    p.set_defaults(func=cmd_ui)

    p = sub.add_parser("tiers", help="print which model and effort each task tier runs on")
    p.set_defaults(func=cmd_tiers)

    p = sub.add_parser("config", help="print the effective configuration")
    p.set_defaults(func=cmd_config)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run agw. Returns the process exit code (it never calls sys.exit itself)."""
    parser = build_parser()
    if argv is None:
        argv = sys.argv[1:]
    if not argv and sys.stdin.isatty() and sys.stdout.isatty():
        argv = ["ui"]                                        # a person typing `agw` wants the app
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) else (EXIT_OK if code is None else EXIT_USAGE)
    handler: Callable[[argparse.Namespace], int] = args.func
    try:
        return handler(args)
    except CliError as exc:
        for line in str(exc).splitlines() or [""]:
            _err(f"agw: error: {line}")
        return exc.code
    except KeyboardInterrupt:
        _err("agw: interrupted")
        return EXIT_INTERRUPTED
    except Exception as exc:  # noqa: BLE001 - last resort: report, do not dump a bare traceback with exit code 1
        _err(f"agw: error: internal error: {type(exc).__name__}: {exc}")
        _err(traceback.format_exc().rstrip())
        return EXIT_ENV
