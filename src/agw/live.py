"""Live visibility and control of running workers: the control inbox, a readable event feed, task states,
a follower for `agw watch` and a curses dashboard.

Everything here is derived from files agw already writes (events*.ndjson, result.json, tasks.json) plus one new
file per task, `inbox.ndjson`, which `agw say` and `agw stop` append to and the runner polls.
"""
from __future__ import annotations

import json
import os
import pathlib
import textwrap
import time
from collections.abc import Callable
from typing import Any

from agw.codex import item_calls

INBOX_NAME = "inbox.ndjson"
STEER_MARKER = "agw_steer"            # synthetic event appended to an interrupted segment's events file
TAIL_BYTES = 256 * 1024
SAY_CAP = 400

_PARAM_KEYS = ("commandline", "path", "targetfile", "absolutepath", "filepath", "file", "query", "pattern", "url")


# ---------------------------------------------------------------------------------------------
# control inbox (agw say / agw stop  ->  runner)
# ---------------------------------------------------------------------------------------------
def send_control(task_dir: str | os.PathLike[str], kind: str, text: str = "") -> None:
    """Append one control message ('steer' or 'stop') to the task's inbox. O_APPEND keeps concurrent writers whole."""
    line = json.dumps({"ts": time.time(), "kind": kind, "text": text}, ensure_ascii=False) + "\n"
    fd = os.open(os.path.join(task_dir, INBOX_NAME), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)


class Inbox:
    """The runner's side of the inbox: remembers how far it has read and returns new messages."""

    def __init__(self, task_dir: str | os.PathLike[str]) -> None:
        self.path = os.path.join(task_dir, INBOX_NAME)
        self.offset = 0

    def poll(self) -> tuple[str, str] | None:
        """('stop', '') if a stop arrived, else ('steer', all new steer texts joined), else None."""
        try:
            if os.path.getsize(self.path) <= self.offset:
                return None
            with open(self.path, "rb") as fh:
                fh.seek(self.offset)
                data = fh.read()
        except OSError:
            return None
        end = data.rfind(b"\n")
        if end < 0:                         # a partial line: wait for the rest
            return None
        self.offset += end + 1
        steer: list[str] = []
        stop = False
        for raw in data[:end + 1].splitlines():
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            if msg.get("kind") == "stop":
                stop = True
            elif msg.get("kind") == "steer" and isinstance(msg.get("text"), str) and msg["text"].strip():
                steer.append(msg["text"].strip())
        if stop:
            return "stop", ""
        if steer:
            return "steer", "\n\n".join(steer)
        return None


# ---------------------------------------------------------------------------------------------
# turning agy events into readable lines
# ---------------------------------------------------------------------------------------------
def _one_line(text: str, cap: int) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= cap else flat[:cap - 1] + "…"


def _summary(params: Any) -> str:
    if not isinstance(params, dict) or not params:
        return ""
    lowered = {str(k).lower(): v for k, v in params.items()}
    for key in _PARAM_KEYS:
        if isinstance(lowered.get(key), str) and lowered[key]:
            return lowered[key]
    for value in params.values():
        if isinstance(value, str) and value:
            return value
    return ""


def _item_index(item_id: object) -> int:
    digits = "".join(ch for ch in str(item_id) if ch.isdigit())
    return int(digits) if digits else -1


class Formatter:
    """Stateful: turns one worker's event stream into short display lines (`tag<TAB>text`)."""

    def __init__(self) -> None:
        self.said: dict[int, str] = {}
        self.announced: set[int] = set()
        self.names: dict[int, str] = {}

    def _feed_codex(self, evt: dict[str, Any]) -> list[str]:
        """The same display lines from `codex exec --json` events."""
        kind = evt.get("type")
        if kind == "thread.started":
            return ["start\tcodex"]
        if kind == "turn.completed":
            return ["turn\tSUCCESS"]
        if kind == "turn.failed":
            error = evt.get("error")
            message = error.get("message", "") if isinstance(error, dict) else error
            return [f"turn\tERROR - {_one_line(str(message), 160)}"]
        item = evt.get("item")
        if kind not in ("item.started", "item.completed") or not isinstance(item, dict):
            return []
        itype, key, done = item.get("type"), _item_index(item.get("id")), kind == "item.completed"
        if itype == "agent_message" and done:
            return [f"says\t{_one_line(str(item.get('text', '')), SAY_CAP)}"]
        out: list[str] = []
        calls = item_calls(item)
        if calls and key not in self.announced:
            self.announced.add(key)
            for call in calls:
                prefix = "$ " if call.name == "run_command" else ""
                out.append(f"{call.name}\t{prefix}{_one_line(_summary(call.params), 200)}".rstrip())
        if done and itype == "command_execution" and isinstance(item.get("exit_code"), int):
            code = item["exit_code"]
            body = [ln for ln in str(item.get("aggregated_output") or "").splitlines() if ln.strip()]
            out.append(f"result\texit {code}" + (f" - {_one_line(body[-1], 120)}" if code and body else ""))
        return out

    def feed(self, evt: dict[str, Any]) -> list[str]:
        if "event" not in evt and "type" in evt:
            return self._feed_codex(evt)
        kind = evt.get("event")
        if kind == "init":
            init = evt.get("init") if isinstance(evt.get("init"), dict) else {}
            return [f"start\tmodel {init.get('model', '?')}"]
        if kind == STEER_MARKER:
            return [f"steer\tyou: {_one_line(str(evt.get('text', '')), SAY_CAP)}"]
        if kind == "result":
            res = evt.get("result") if isinstance(evt.get("result"), dict) else {}
            status = str(res.get("status", "?"))
            err = _one_line(str(res.get("error", "")), 160)
            dur = res.get("duration_seconds")
            tail = f" {dur:.0f}s" if isinstance(dur, (int, float)) and not isinstance(dur, bool) and dur else ""
            return [f"turn\t{status}{tail}" + (f" - {err}" if err else "")]
        if kind != "step_update" or not isinstance(evt.get("step_update"), dict):
            return []
        su = evt["step_update"]
        idx = su.get("step_index")
        if not isinstance(idx, int) or isinstance(idx, bool):
            return []
        stype, state = su.get("step_type"), su.get("state")
        out: list[str] = []
        if stype == "agent_response":
            delta = su.get("text_delta")
            if isinstance(delta, str):
                self.said[idx] = self.said.get(idx, "") + delta
            if state == "DONE" and self.said.get(idx, "").strip():
                out.append(f"says\t{_one_line(self.said.pop(idx), SAY_CAP)}")
            return out
        if stype != "tool":
            return out
        info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
        name = str(su.get("tool_name") or info.get("name") or self.names.get(idx) or "tool")
        self.names[idx] = name
        detail = _summary(info.get("parameters"))
        if idx not in self.announced:
            self.announced.add(idx)
            prefix = "$ " if name == "run_command" else ""
            out.append(f"{name}\t{prefix}{_one_line(detail, 200)}".rstrip())
        if state == "ERROR" or info.get("error"):
            out.append(f"error\t{name}: {_one_line(str(info.get('error') or 'tool error'), 160)}")
        elif state == "DONE" and name == "run_command" and isinstance(info.get("output"), str):
            output = info["output"]
            code = ""
            marker = "Command exited with code "
            if marker in output:
                code = output.split(marker, 1)[1].split(".", 1)[0].strip()
            body = [ln for ln in output.splitlines() if ln.strip() and not ln.startswith(("Command exited", "Command output"))]
            shown = f"exit {code}" if code else "done"
            if code not in ("", "0") and body:
                shown += f" - {_one_line(body[-1], 120)}"
            out.append(f"result\t{shown}")
        return out


def event_files(task_dir: str | os.PathLike[str]) -> list[str]:
    """Event files of a task in time order: kept earlier segments (retries, steers) first, the live one last."""
    base = pathlib.Path(task_dir)
    try:
        names = [p.name for p in base.iterdir() if p.name.startswith("events") and p.name.endswith(".ndjson")]
    except OSError:
        return []
    older = sorted((n for n in names if n != "events.ndjson"), key=lambda n: _mtime(base / n))
    return [str(base / n) for n in older] + ([str(base / "events.ndjson")] if "events.ndjson" in names else [])


def _mtime(path: str | os.PathLike[str]) -> float:
    try:
        return os.stat(path).st_mtime
    except OSError:
        return 0.0


def _read_events(path: str, offset: int = 0, tail: bool = False) -> tuple[list[dict[str, Any]], int]:
    """Complete JSON events from `offset`; with `tail`, only the last TAIL_BYTES. Returns (events, new offset)."""
    try:
        size = os.path.getsize(path)
        start = max(offset, size - TAIL_BYTES) if tail else offset
        with open(path, "rb") as fh:
            fh.seek(start)
            data = fh.read()
    except OSError:
        return [], offset
    end = data.rfind(b"\n")
    if end < 0:
        return [], offset
    events: list[dict[str, Any]] = []
    chunk = data[:end + 1].splitlines()
    if tail and start > 0 and chunk:
        chunk = chunk[1:]                   # the first line may be cut in half
    for raw in chunk:
        try:
            evt = json.loads(raw)
        except ValueError:
            continue
        if isinstance(evt, dict):
            events.append(evt)
    return events, start + end + 1


def task_feed(task_dir: str | os.PathLike[str]) -> list[str]:
    """Every display line so far for a task (all event files), oldest first."""
    lines: list[str] = []
    for path in event_files(task_dir):
        fmt = Formatter()
        events, _ = _read_events(path, 0, tail=True)
        for evt in events:
            lines.extend(fmt.feed(evt))
    return lines


class Follower:
    """Incrementally yields new display lines of one task. Files are tracked by inode, so a segment that agw
    renames (retry, steer) is not shown twice."""

    def __init__(self, task_dir: str | os.PathLike[str]) -> None:
        self.task_dir = str(task_dir)
        self.files: dict[int, list[Any]] = {}      # inode -> [offset, Formatter]

    def poll(self) -> list[str]:
        out: list[str] = []
        for path in event_files(self.task_dir):
            try:
                ino = os.stat(path).st_ino
            except OSError:
                continue
            state = self.files.setdefault(ino, [0, Formatter()])
            try:
                if os.path.getsize(path) < state[0]:
                    state[0], state[1] = 0, Formatter()
            except OSError:
                continue
            events, state[0] = _read_events(path, state[0])
            for evt in events:
                out.extend(state[1].feed(evt))
        return out


# ---------------------------------------------------------------------------------------------
# task states (agw ps, dashboard)
# ---------------------------------------------------------------------------------------------
def _read_json(path: str | os.PathLike[str]) -> dict[str, Any] | None:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def task_states(run_dir: str | os.PathLike[str], run_alive: bool) -> list[dict[str, Any]]:
    """One dict per task: id, mode, title, state (pending|running|abandoned|ok|partial|failed|error|timeout|skipped),
    last (the latest thing the worker did), idle (seconds since its last event) and elapsed (seconds of work)."""
    base = pathlib.Path(run_dir)
    tasks = (_read_json(base / "tasks.json") or {}).get("tasks", [])
    rows: list[dict[str, Any]] = []
    for item in tasks:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        tid = item["id"]
        tdir = base / tid
        result = _read_json(tdir / "result.json")
        files = event_files(tdir)
        if result is not None:
            state = str(result.get("status", "error"))
        elif files or tdir.is_dir():
            state = "running" if run_alive else "abandoned"
        else:
            state = "pending" if run_alive else "abandoned"
        last, idle, elapsed = "", None, None
        if result is not None:
            elapsed = result.get("duration_seconds")
        elif state == "running":
            began = (_read_json(tdir / "meta.json") or {}).get("started_at")
            elapsed = max(0.0, time.time() - began) if isinstance(began, (int, float)) else None
        if state == "running" and files:
            fmt = Formatter()
            events, _ = _read_events(files[-1], 0, tail=True)
            lines: list[str] = []
            for evt in events:
                lines.extend(fmt.feed(evt))
            if lines:
                last = lines[-1].replace("\t", " ")
            idle = max(0.0, time.time() - _mtime(files[-1]))
        elif state == "running":
            last = "setting up"
        rows.append({"id": tid, "mode": item.get("mode", "read"), "title": item.get("title", ""),
                     "state": state, "last": last, "idle": idle,
                     "elapsed": elapsed})
    return rows


def fmt_idle(seconds: float | None) -> str:
    if seconds is None:
        return ""
    s = int(seconds)
    return f"{s}s" if s < 90 else f"{s // 60}m"


def status_line(rows: list[dict[str, Any]]) -> str:
    """One compact line for a status bar; empty when nothing is running."""
    running = [r for r in rows if r["state"] == "running"]
    if not running:
        return ""
    done = sum(1 for r in rows if r["state"] not in ("running", "pending"))
    head = f"agw: {len(running)} running" + (f", {done} done" if done else "")
    return f"{head} | {running[0]['id']}: {_one_line(running[0]['last'], 60)}" if running[0]["last"] else head


# ---------------------------------------------------------------------------------------------
# colours for the plain-text watch
# ---------------------------------------------------------------------------------------------
_COLOURS = {"says": "36", "steer": "35;1", "error": "31;1", "turn": "32", "start": "90", "result": "90",
            "run_command": "33"}


def paint(tag: str, text: str, enabled: bool) -> str:
    code = _COLOURS.get(tag)
    return f"\033[{code}m{text}\033[0m" if enabled and code else text


# ---------------------------------------------------------------------------------------------
# curses dashboard
# ---------------------------------------------------------------------------------------------
def dash(run_dir: str | os.PathLike[str], is_alive: Callable[[], bool], start_task: str | None = None) -> int:
    """Full-screen view: tasks on the left, the selected worker's live feed on the right.
    Keys: up/down select, s say (redirect the worker), x stop it, PgUp/PgDn scroll, g follow, q quit."""
    import curses

    base = pathlib.Path(run_dir)

    def loop(scr: Any) -> int:
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        scr.timeout(400)
        sel, scroll, mode, buf, note = 0, 0, "nav", "", ""
        first = True
        while True:
            rows = task_states(base, is_alive())
            if first and start_task:
                sel = next((i for i, r in enumerate(rows) if r["id"] == start_task), 0)
            first = False
            sel = max(0, min(sel, len(rows) - 1)) if rows else 0
            cur = rows[sel] if rows else None
            feed = task_feed(base / cur["id"]) if cur else []
            h, w = scr.getmaxyx()
            left = max(24, min(40, w // 3))
            right_w = max(10, w - left - 3)
            wrapped: list[str] = []
            for line in feed:
                tag, _, text = line.partition("\t")
                for i, piece in enumerate(textwrap.wrap(text, right_w - 14) or [""]):
                    wrapped.append(f"{tag[:12]:<12}  {piece}" if i == 0 else f"{'':<12}  {piece}")
            body_h = max(1, h - 3)
            scroll = max(0, min(scroll, max(0, len(wrapped) - body_h)))
            view = wrapped[max(0, len(wrapped) - body_h - scroll): len(wrapped) - scroll]

            scr.erase()

            def put(y: int, x: int, text: str, attr: int = 0, width: int | None = None) -> None:
                try:
                    scr.addnstr(y, x, text, width if width is not None else max(0, w - x - 1), attr)
                except curses.error:
                    pass

            put(0, 0, f" agw dash  {base.name}", curses.A_BOLD)
            for i, r in enumerate(rows[:body_h]):
                mark = ">" if i == sel else " "
                put(i + 1, 0, f"{mark} {r['id'][:left - 14]:<{max(1, left - 14)}} {r['state']:<8}",
                    curses.A_REVERSE if i == sel else 0, left)
            for y in range(1, h - 2):
                put(y, left, "|")
            if cur:
                title = f" {cur['id']}  [{cur['mode']}]  {cur['state']}" + (
                    f"  idle {fmt_idle(cur['idle'])}" if cur["idle"] is not None else "")
                put(0, left + 2, title, curses.A_BOLD)
            for i, text in enumerate(view):
                put(i + 1, left + 2, text, 0, right_w)
            if mode == "say":
                put(h - 1, 0, f"say to {cur['id'] if cur else '?'}> {buf}", curses.A_BOLD)
            elif mode == "stop":
                put(h - 1, 0, f"stop {cur['id'] if cur else '?'}? y/n", curses.A_BOLD)
            else:
                put(h - 2, 0, " up/down select  s say  x stop  PgUp/PgDn scroll  g follow  q quit", curses.A_DIM)
                put(h - 1, 0, note, curses.A_BOLD)
            scr.refresh()

            try:
                key = scr.get_wch()
            except curses.error:
                continue
            if mode == "say":
                if key in ("\n", "\r"):
                    if cur and buf.strip():
                        if cur["state"] == "running":
                            send_control(base / cur["id"], "steer", buf.strip())
                            note = f"sent to {cur['id']}: it will be interrupted and resume with your message"
                        else:
                            note = f"{cur['id']} is not running"
                    mode, buf = "nav", ""
                elif key == "\x1b":
                    mode, buf = "nav", ""
                elif key in ("\x7f", "\b", curses.KEY_BACKSPACE):
                    buf = buf[:-1]
                elif isinstance(key, str) and key.isprintable():
                    buf += key
                continue
            if mode == "stop":
                if key in ("y", "Y") and cur and cur["state"] == "running":
                    send_control(base / cur["id"], "stop")
                    note = f"stop sent to {cur['id']}"
                mode = "nav"
                continue
            note = ""
            if key in ("q", "Q"):
                return 0
            if key in (curses.KEY_UP, "k"):
                sel, scroll = sel - 1, 0
            elif key in (curses.KEY_DOWN, "j"):
                sel, scroll = sel + 1, 0
            elif key == curses.KEY_PPAGE:
                scroll += body_h // 2
            elif key == curses.KEY_NPAGE:
                scroll -= body_h // 2
            elif key == "g":
                scroll = 0
            elif key == "s" and cur:
                if cur["state"] == "running":
                    mode = "say"
                else:
                    note = f"{cur['id']} is {cur['state']}: nothing to steer"
            elif key == "x" and cur:
                if cur["state"] == "running":
                    mode = "stop"
                else:
                    note = f"{cur['id']} is {cur['state']}"

    return curses.wrapper(loop)
