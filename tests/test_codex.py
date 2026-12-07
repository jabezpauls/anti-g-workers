"""The Codex engine: argv, event parsing, quota, and whole runs against tests/fake_codex."""
from __future__ import annotations

import json
import pathlib
import sys
import threading
import time

import pytest

from agw import codex, live
from agw.cli import main

from conftest import FAKE_CODEX

FAKE = [sys.executable, str(FAKE_CODEX)]


def events(tmp_path: pathlib.Path, *items: dict, stderr: str = "") -> tuple[str, str]:
    ev, err = tmp_path / "e.ndjson", tmp_path / "err.txt"
    ev.write_text("".join(json.dumps(i) + "\n" for i in items), encoding="utf-8")
    err.write_text(stderr, encoding="utf-8")
    return str(ev), str(err)


def test_argv_sandbox_follows_the_mode_and_resume_takes_the_thread_id() -> None:
    edit = codex.build_argv(["codex"], schema_path="s.json", edit=True)
    assert edit[:3] == ["codex", "exec", "--json"] and edit[-1] == "-"
    assert 'sandbox_mode="workspace-write"' in edit and 'approval_policy="never"' in edit
    assert "sandbox_workspace_write.network_access=false" in edit and "-m" not in edit
    assert not any(a.startswith("--dangerously") for a in edit)
    read = codex.build_argv(["codex"], schema_path="s.json", edit=False, model="m", effort="low", resume="t1")
    assert read[1:3] == ["exec", "resume"] and read[-2:] == ["t1", "-"]
    assert 'sandbox_mode="read-only"' in read and 'model_reasoning_effort="low"' in read and "m" in read
    assert "--sandbox" not in read             # `exec resume` rejects it


def test_schema_is_closed_and_requires_every_property() -> None:
    assert codex.SCHEMA["additionalProperties"] is False
    assert sorted(codex.SCHEMA["required"]) == sorted(codex.SCHEMA["properties"])


def test_parse_success(tmp_path) -> None:
    report = {"status": "done", "summary": "s", "findings": "", "files_changed": [], "blocked_actions": [],
              "concerns": []}
    paths = events(
        tmp_path, {"type": "thread.started", "thread_id": "abc"},
        {"type": "item.completed", "item": {"id": "item_1", "type": "command_execution",
                                            "command": "/usr/bin/bash -lc 'pytest -q'", "exit_code": 1}},
        {"type": "item.completed", "item": {"id": "item_2", "type": "file_change", "status": "completed",
                                            "changes": [{"path": "/w/a.py", "kind": "add"}]}},
        {"type": "item.completed", "item": {"id": "item_3", "type": "agent_message", "text": json.dumps(report)}},
        {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}})
    out = codex.parse_stream(*paths, 0)
    assert (out.kind, out.conversation_id, out.structured) == ("ok", "abc", report)
    assert [(c.name, c.exit_code) for c in out.tool_calls] == [("run_command", 1), ("write_file", None)]
    assert out.tool_calls[0].params["CommandLine"] == "pytest -q"
    assert out.usage["total_tokens"] == 15


@pytest.mark.parametrize("message,kind", [
    ("You've hit your usage limit. Try again later.", "quota"),
    ("401 Unauthorized", "auth"),
    ("The 'x' model is not supported when using Codex with a ChatGPT account.", "model"),
    ("something odd", "error"),
])
def test_parse_failures(tmp_path, message, kind) -> None:
    paths = events(tmp_path, {"type": "turn.failed", "error": {"message": message}})
    out = codex.parse_stream(*paths, 1)
    assert (out.kind, out.error) == (kind, message)


def test_parse_without_a_finished_turn_is_not_success(tmp_path) -> None:
    paths = events(tmp_path, {"type": "turn.started"}, stderr="boom\n")
    assert codex.parse_stream(*paths, 0).kind == "error"
    assert codex.parse_stream(*paths, -9, hard_killed=True).kind == "timeout"
    assert codex.parse_stream(*paths, -15, cancelled=True).kind == "interrupted"


def test_read_usage_from_the_app_server() -> None:
    usage = codex.read_usage(FAKE, timeout=10)
    assert [(r["window"], r["pct"]) for r in usage.rows] == [("five_hour", 90), ("weekly", 80)]
    assert codex.read_usage(["/nonexistent/codex"]).error.startswith("cannot run")


def test_watch_formats_codex_events() -> None:
    fmt = live.Formatter()
    item = {"id": "item_1", "type": "command_execution", "command": "/usr/bin/bash -lc ls", "exit_code": None}
    assert fmt.feed({"type": "item.started", "item": item}) == ["run_command\t$ ls"]
    assert fmt.feed({"type": "item.completed", "item": {**item, "exit_code": 0}}) == ["result\texit 0"]
    assert fmt.feed({"type": "turn.completed"}) == ["turn\tSUCCESS"]


# ---- whole runs ------------------------------------------------------------------------------------------------

EDIT = {"id": "fix", "mode": "edit", "engine": "codex", "goal": "change app.py", "accept": ["test -f app.py"]}


def run(agw_env, monkeypatch, capsys, *tasks, args=(), **scenario) -> tuple[int, str]:
    (agw_env.root / "codex-scenario.json").write_text(json.dumps(scenario), encoding="utf-8")
    spec = agw_env.root / "tasks.json"
    spec.write_text(json.dumps({"version": 1, "tasks": list(tasks)}), encoding="utf-8")
    monkeypatch.chdir(agw_env.repo)
    code = main(["run", str(spec), *args])
    captured = capsys.readouterr()
    return code, captured.out + captured.err


def calls(agw_env) -> list[dict]:
    log = agw_env.root / "fake-codex.log.jsonl"
    return [json.loads(ln) for ln in log.read_text().splitlines()] if log.exists() else []


def test_codex_edit_task_runs_sandboxed_and_reports(agw_env, monkeypatch, capsys) -> None:
    code, out = run(agw_env, monkeypatch, capsys, EDIT, writes={"app.py": "x = 1\n"})
    assert code == 0, out
    assert "[ok] fix edit" in out and "on codex" in out and "codex 2k in" in out and "gemini" not in out
    assert not agw_env.calls()                       # agy was never started
    call = calls(agw_env)[0]
    assert 'sandbox_mode="workspace-write"' in call["argv"] and "# Worker brief" in call["prompt"]
    assert call["tmpdir"] == call["cwd"] + ".tmp" and not pathlib.Path(call["tmpdir"]).exists()


def test_engine_flag_moves_every_task_to_codex(agw_env, monkeypatch, capsys) -> None:
    code, out = run(agw_env, monkeypatch, capsys, {"id": "look", "goal": "what is in app.py"},
                    args=("--engine", "codex", "--model", "gpt-x"))
    assert code == 0, out
    assert "gpt-x" in calls(agw_env)[0]["argv"] and not agw_env.calls()


def test_codex_quota_stops_codex_tasks_but_not_gemini_ones(agw_env, monkeypatch, capsys) -> None:
    agw_env.write_config(codex_path=FAKE, max_parallel=1)
    code, out = run(agw_env, monkeypatch, capsys, {**EDIT, "id": "one"}, {**EDIT, "id": "two"},
                    {"id": "gem", "goal": "look"}, error="You've hit your usage limit.")
    assert code == 1
    assert "not started: quota exhausted" in out and "[ok] gem read" in out


def test_redirect_resumes_the_codex_thread(agw_env, monkeypatch, capsys) -> None:
    runs = agw_env.repo / ".git" / "agw" / "runs"

    def say() -> None:
        deadline = time.time() + 30
        while time.time() < deadline:
            found = list(runs.glob("*/fix/events.ndjson"))
            if found and "turn.started" in found[0].read_text():
                live.send_control(found[0].parent, "steer", "use tabs")
                return
            time.sleep(0.05)

    thread = threading.Thread(target=say)
    thread.start()
    result = run(agw_env, monkeypatch, capsys, EDIT, writes={"app.py": "x = 2\n"}, sleep_first=60)
    thread.join()
    code, out = result
    assert code == 0 and "STEERED" in out, out
    second = calls(agw_env)[1]
    assert second["argv"][1] == "resume" and "thread-1" in second["argv"] and "use tabs" in second["prompt"]


def test_unknown_engine_is_a_usage_error(agw_env, monkeypatch, capsys) -> None:
    code, out = run(agw_env, monkeypatch, capsys, {"id": "a", "goal": "g", "engine": "claude"})
    assert code == 2 and 'must be "agy" or "codex"' in out


def _deny_sockets(*_args, **_kwargs):
    raise PermissionError(1, "Operation not permitted")


def test_run_refuses_to_start_inside_the_codex_sandbox(agw_env, monkeypatch, capsys) -> None:
    monkeypatch.setenv("CODEX_SANDBOX_NETWORK_DISABLED", "1")
    monkeypatch.setattr("agw.cli.socket.socket", _deny_sockets)
    code, out = run(agw_env, monkeypatch, capsys, EDIT)
    assert code == 3 and "outside the sandbox" in out and not calls(agw_env)
    assert main(["doctor"]) == 3 and "FAIL sandbox: " in capsys.readouterr().out


def test_run_works_when_codex_escalated_but_left_the_variable_set(agw_env, monkeypatch, capsys) -> None:
    monkeypatch.setenv("CODEX_SANDBOX_NETWORK_DISABLED", "1")
    code, out = run(agw_env, monkeypatch, capsys, EDIT, writes={"app.py": "x = 1\n"})
    assert code == 0, out


def test_tier_reaches_the_codex_command_line(agw_env, monkeypatch, capsys) -> None:
    code, out = run(agw_env, monkeypatch, capsys, {"id": "look", "engine": "codex", "tier": "heavy", "goal": "g"})
    assert code == 0, out
    argv = calls(agw_env)[0]["argv"]
    assert "gpt-6.2-sol" in argv and 'model_reasoning_effort="high"' in argv
    assert "on codex gpt-6.2-sol/high, heavy" in out
