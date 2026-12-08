"""The Codex CLI as a second worker engine: build `codex exec` invocations, parse its JSONL events into the same
outcome agy produces, and read the ChatGPT plan's quota through `codex app-server`.

Unlike agy, Codex workers run inside Codex's own OS sandbox (read-only, or workspace-write without network).
Verified against codex-cli 0.174.0. agw never reads Codex's auth file.
"""
from __future__ import annotations

import json
import os
import re
import select
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from typing import Any

from agw.accounts import Usage
from agw.models import REPORT_SCHEMA, AgyOutcome, ToolCall

# OpenAI's strict structured output wants closed objects; the properties are already all required.
SCHEMA: dict[str, Any] = {**REPORT_SCHEMA, "additionalProperties": False}

_QUOTA_RE = re.compile(r"usage limit|rate.?limit|quota|\b429\b|too many requests|out of credits", re.I)
_AUTH_RE = re.compile(r"not logged in|please (log|sign) in|\b401\b|unauthorized|authentication (failed|required)"
                      r"|token (expired|revoked)", re.I)
_MODEL_RE = re.compile(r"model.{0,60}(not supported|not found|does not exist)|model_not_found", re.I)
_RETRY_RE = re.compile(r"stream disconnected|overloaded|\b50[0234]\b|connection (reset|closed)|timed out", re.I)
_STDERR_TAIL_BYTES = 64 * 1024


def build_argv(codex_path: list[str], *, schema_path: str, edit: bool, model: str = "", effort: str = "",
               network: bool = False, resume: str = "") -> list[str]:
    """argv for one headless worker turn; the brief (or the redirect) goes via stdin.

    Only `-c` overrides are used for the sandbox because `exec resume` does not accept `--sandbox`. /tmp is
    excluded from the writable roots (agw's worktrees live there); the worker's own TMPDIR stays writable.
    """
    argv = [*codex_path, "exec", *(["resume"] if resume else []), "--json",
            "-c", f'sandbox_mode="{"workspace-write" if edit else "read-only"}"',
            "-c", 'approval_policy="never"',
            "-c", "sandbox_workspace_write.exclude_slash_tmp=true",
            "-c", f"sandbox_workspace_write.network_access={'true' if network else 'false'}",
            "--output-schema", schema_path]
    if model:
        argv += ["-m", model]
    if effort:
        argv += ["-c", f'model_reasoning_effort="{effort}"']
    if resume:
        argv.append(resume)
    argv.append("-")
    return argv


def unwrap_command(command: str) -> str:
    """`/usr/bin/bash -lc 'pytest -q'` -> `pytest -q`; anything else is returned unchanged."""
    try:
        parts = shlex.split(command)
    except ValueError:
        return command
    if len(parts) == 3 and parts[1] in ("-lc", "-c") and parts[0].endswith("sh"):
        return parts[2]
    return command


def _step(item_id: object) -> int:
    match = re.search(r"\d+$", str(item_id))
    return int(match.group()) if match else 0


def item_calls(item: dict[str, Any]) -> list[ToolCall]:
    """The tool calls one finished (or still running) item stands for."""
    kind, index = item.get("type"), _step(item.get("id"))
    if kind == "command_execution":
        code = item.get("exit_code")
        return [ToolCall(step_index=index, name="run_command",
                         params={"CommandLine": unwrap_command(str(item.get("command", "")))},
                         output=item.get("aggregated_output") or None,
                         exit_code=code if isinstance(code, int) else None)]
    if kind == "file_change" and item.get("status") != "failed":
        return [ToolCall(step_index=index, name="delete_file" if c.get("kind") == "delete" else "write_file",
                         params={"Path": str(c.get("path", ""))})
                for c in item.get("changes", []) if isinstance(c, dict)]
    if kind == "mcp_tool_call":
        return [ToolCall(step_index=index, name=f"mcp:{item.get('server', '?')}.{item.get('tool', '?')}")]
    if kind == "web_search":
        return [ToolCall(step_index=index, name="search_web", params={"Query": str(item.get("query", ""))})]
    return []


def _tail(path: str) -> str:
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - _STDERR_TAIL_BYTES))
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def parse_stream(events_path: str, stderr_path: str, exit_code: int,
                 hard_killed: bool = False, cancelled: bool = False) -> AgyOutcome:
    """Parse `codex exec --json` output into an outcome. Never raises on bad input."""
    outcome = AgyOutcome(exit_code=exit_code)
    calls: dict[str, list[ToolCall]] = {}
    errors: list[str] = []
    completed = failed = False
    try:
        fh = open(events_path, encoding="utf-8", errors="replace")
    except OSError:
        fh = None
    if fh is not None:
        with fh:
            for raw in fh:
                if not raw.strip():
                    continue
                try:
                    evt = json.loads(raw)
                except ValueError:
                    outcome.bad_lines += 1
                    continue
                if not isinstance(evt, dict):
                    outcome.bad_lines += 1
                    continue
                kind = evt.get("type")
                if kind == "thread.started":
                    outcome.conversation_id = str(evt.get("thread_id", ""))
                elif kind in ("item.started", "item.updated", "item.completed") and isinstance(evt.get("item"), dict):
                    item = evt["item"]
                    if item.get("type") == "agent_message":
                        outcome.response = str(item.get("text", ""))
                    else:
                        found = item_calls(item)
                        if found:
                            calls[str(item.get("id"))] = found
                        elif item.get("type") == "file_change":
                            calls.pop(str(item.get("id")), None)
                elif kind == "turn.completed":
                    completed = True
                    usage = evt.get("usage")
                    if isinstance(usage, dict):
                        outcome.usage = {k: v for k, v in usage.items() if isinstance(v, int)}
                        outcome.usage["total_tokens"] = (outcome.usage.get("input_tokens", 0)
                                                         + outcome.usage.get("output_tokens", 0))
                elif kind == "turn.failed":
                    failed = True
                    error = evt.get("error")
                    errors.append(str(error.get("message", "") if isinstance(error, dict) else error))
                elif kind == "error":
                    errors.append(str(evt.get("message", "")))

    outcome.tool_calls = [call for group in calls.values() for call in group]
    stderr = _tail(stderr_path)
    lines = [ln for ln in stderr.splitlines() if ln.strip()]
    outcome.stderr_tail = "\n".join(lines[-20:])
    try:
        structured = json.loads(outcome.response)
        outcome.structured = structured if isinstance(structured, dict) else None
    except ValueError:
        outcome.structured = None

    if completed and not failed and exit_code == 0:
        outcome.status, outcome.kind = "SUCCESS", "ok"
        return outcome
    outcome.status = "ERROR" if failed else "MISSING"
    outcome.error = next((e for e in reversed(errors) if e), "") or (
        lines[-1].strip() if lines else f"codex exited {exit_code} without finishing")
    text = "\n".join(errors) or stderr
    if hard_killed:
        outcome.kind = "timeout"
    elif cancelled:
        outcome.kind = "interrupted"
    elif _QUOTA_RE.search(text):
        outcome.kind = "quota"
    elif _AUTH_RE.search(text):
        outcome.kind = "auth"
    elif _MODEL_RE.search(text):
        outcome.kind = "model"
    else:
        outcome.kind = "error"
        outcome.retryable = bool(_RETRY_RE.search(text))
    return outcome


def check_available(codex_path: list[str]) -> tuple[bool, str]:
    """(ok, version line or what is wrong)."""
    if not codex_path or not (shutil.which(codex_path[0]) or os.path.isfile(codex_path[0])):
        return False, f"codex not found (codex_path={codex_path!r}). Install the Codex CLI and run 'codex login'."
    try:
        proc = subprocess.run([*codex_path, "--version"], stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, errors="replace", timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"codex --version failed: {exc}"
    if proc.returncode != 0:
        return False, f"codex --version failed: exit {proc.returncode}"
    return True, (proc.stdout.strip().splitlines() or [""])[0]


def live_check(codex_path: list[str], model: str = "", timeout_seconds: int = 120) -> tuple[str, str]:
    """One tiny real turn in an empty directory. (kind, detail); kind 'ok' or the failure kind."""
    argv = [*codex_path, "exec", "--json", "--ephemeral", "--skip-git-repo-check", "-c", 'sandbox_mode="read-only"',
            *(["-m", model] if model else []), "-"]
    with tempfile.TemporaryDirectory(prefix="agw-live-") as tmp:
        events, errors = os.path.join(tmp, "e.jsonl"), os.path.join(tmp, "err.txt")
        try:
            with open(events, "w") as out, open(errors, "w") as err:
                code = subprocess.run(argv, input="Reply with exactly: PONG", text=True, cwd=tmp, stdout=out,
                                      stderr=err, timeout=timeout_seconds).returncode
        except subprocess.TimeoutExpired:
            return "timeout", f"no answer in {timeout_seconds}s"
        except OSError as exc:
            return "error", f"cannot execute codex: {exc}"
        outcome = parse_stream(events, errors, code)
    if outcome.kind == "ok":
        return "ok", f"codex replied{f' (model {model})' if model else ''}"
    return outcome.kind, outcome.error


def usage_from_rate_limits(result: dict[str, Any]) -> Usage:
    """`account/rateLimits/read` result -> the same rows `agy usage` gives."""
    limits = result.get("rateLimits") if isinstance(result, dict) else None
    rows: list[dict[str, Any]] = []
    if isinstance(limits, dict):
        for key in ("primary", "secondary"):
            window = limits.get(key)
            if not isinstance(window, dict) or not isinstance(window.get("usedPercent"), (int, float)):
                continue
            minutes = window.get("windowDurationMins")
            rows.append({"group": "Codex",
                         "window": {300: "five_hour", 10080: "weekly"}.get(minutes, f"{minutes}min"),
                         "pct": max(0, 100 - int(window["usedPercent"])), "reset": window.get("resetsAt")})
    return Usage(rows=rows, error="" if rows else "no rate limit windows reported", fetched=time.time())


def read_usage(codex_path: list[str], timeout: float = 30) -> Usage:
    """Ask a short-lived `codex app-server` for the plan's rate limits. Never raises."""
    try:
        proc = subprocess.Popen([*codex_path, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, start_new_session=os.name == "posix")
    except OSError as exc:
        return Usage(error=f"cannot run codex app-server: {exc}")
    deadline = time.monotonic() + timeout
    buffer = b""

    def send(message: dict[str, Any]) -> None:
        proc.stdin.write((json.dumps(message) + "\n").encode())    # type: ignore[union-attr]
        proc.stdin.flush()                                          # type: ignore[union-attr]

    def reply(request_id: int) -> dict[str, Any] | None:
        nonlocal buffer
        while time.monotonic() < deadline:
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if isinstance(message, dict) and message.get("id") == request_id:
                    return message
            if select.select([proc.stdout], [], [], 0.2)[0]:
                chunk = os.read(proc.stdout.fileno(), 65536)        # type: ignore[union-attr]
                if not chunk:
                    return None
                buffer += chunk
        return None

    try:
        send({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "agw", "version": "1"}}})
        if reply(1) is None:
            return Usage(error="codex app-server did not answer")
        send({"method": "initialized"})
        send({"id": 2, "method": "account/rateLimits/read"})
        answer = reply(2)
    except OSError as exc:
        return Usage(error=f"codex app-server: {exc}")
    finally:
        try:
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except OSError:
            pass
        proc.wait()
    if answer is None:
        return Usage(error="codex app-server gave no rate limits")
    if "error" in answer:
        message = str((answer.get("error") or {}).get("message", "error"))
        return Usage(signed_in=not re.search(r"auth|log ?in", message, re.I), error=message)
    return usage_from_rate_limits(answer.get("result") or {})
