"""Live view and control: inbox, event formatting, task states, the watch follower and the end-to-end steer."""
from __future__ import annotations

import shutil
import json
import os
import pathlib
import sys
import threading
import time

from agw import agy, live, runner
from agw.models import Task, TaskSet
from conftest import FIXTURES, AgwEnv

from test_runner import read_task, setup


# ---- inbox ------------------------------------------------------------------------------------------------------

def test_inbox_returns_steer_then_nothing(tmp_path: pathlib.Path) -> None:
    inbox = live.Inbox(tmp_path)
    assert inbox.poll() is None
    live.send_control(tmp_path, "steer", "use sqlite instead")
    assert inbox.poll() == ("steer", "use sqlite instead")
    assert inbox.poll() is None


def test_inbox_joins_several_steers_and_stop_wins(tmp_path: pathlib.Path) -> None:
    inbox = live.Inbox(tmp_path)
    live.send_control(tmp_path, "steer", "one")
    live.send_control(tmp_path, "steer", "two")
    assert inbox.poll() == ("steer", "one\n\ntwo")
    live.send_control(tmp_path, "steer", "three")
    live.send_control(tmp_path, "stop")
    assert inbox.poll() == ("stop", "")


def test_inbox_waits_for_a_complete_line(tmp_path: pathlib.Path) -> None:
    inbox = live.Inbox(tmp_path)
    with open(tmp_path / live.INBOX_NAME, "w", encoding="utf-8") as fh:
        fh.write('{"kind": "steer", "text": "par')
    assert inbox.poll() is None
    with open(tmp_path / live.INBOX_NAME, "a", encoding="utf-8") as fh:
        fh.write('tial"}\n')
    assert inbox.poll() == ("steer", "partial")


def test_inbox_ignores_blank_garbage_and_empty_steers(tmp_path: pathlib.Path) -> None:
    (tmp_path / live.INBOX_NAME).write_text('not json\n{"kind":"steer","text":"  "}\n[1]\n', encoding="utf-8")
    assert live.Inbox(tmp_path).poll() is None


# ---- formatting -------------------------------------------------------------------------------------------------

def _events(name: str) -> list[dict]:
    return [json.loads(line) for line in (FIXTURES / name).read_text(encoding="utf-8").splitlines() if line.strip()]


def test_formatter_shows_tool_calls_and_results() -> None:
    fmt = live.Formatter()
    lines: list[str] = []
    for evt in _events("write-and-run.ndjson"):
        lines.extend(fmt.feed(evt))
    tags = [ln.split("\t")[0] for ln in lines]
    assert tags[0] == "start"
    assert "write_file" in tags and "run_command" in tags
    assert any(ln.startswith("run_command\t$ ") for ln in lines)
    assert any(ln.startswith("result\texit ") for ln in lines)
    assert tags[-1] == "turn"


def test_formatter_announces_each_tool_step_once() -> None:
    fmt = live.Formatter()
    active = {"event": "step_update", "step_update": {"step_index": 3, "state": "ACTIVE", "step_type": "tool",
              "tool_name": "write_file", "tool_info": {"parameters": {"Path": "/x/a.py"}}}}
    done = json.loads(json.dumps(active))
    done["step_update"]["state"] = "DONE"
    assert fmt.feed(active) == ["write_file\t/x/a.py"]
    assert fmt.feed(done) == []


def test_formatter_joins_streamed_text_into_one_line() -> None:
    fmt = live.Formatter()
    for i, piece in enumerate(["Reading ", "the file"]):
        assert fmt.feed({"event": "step_update", "step_update": {
            "step_index": 7, "state": "ACTIVE", "step_type": "agent_response", "text_delta": piece}}) == []
    out = fmt.feed({"event": "step_update", "step_update": {"step_index": 7, "state": "DONE",
                                                            "step_type": "agent_response"}})
    assert out == ["says\tReading the file"]


def test_formatter_shows_steer_marker_and_failed_exit() -> None:
    fmt = live.Formatter()
    assert fmt.feed({"event": live.STEER_MARKER, "text": "stop, use X"}) == ["steer\tyou: stop, use X"]
    fmt.feed({"event": "step_update", "step_update": {"step_index": 1, "state": "ACTIVE", "step_type": "tool",
              "tool_name": "run_command", "tool_info": {"parameters": {"CommandLine": "pytest"}}}})
    out = fmt.feed({"event": "step_update", "step_update": {"step_index": 1, "state": "DONE", "step_type": "tool",
                    "tool_name": "run_command", "tool_info": {"parameters": {"CommandLine": "pytest"},
                    "output": "Command exited with code 1.\n\nCommand output:\n1 failed"}}})
    assert out == ["result\texit 1 - 1 failed"]


# ---- states and follower ----------------------------------------------------------------------------------------

def _make_run(tmp_path: pathlib.Path) -> pathlib.Path:
    run = tmp_path / "run"
    (run / "a").mkdir(parents=True)
    (run / "b").mkdir()
    (run / "tasks.json").write_text(json.dumps({"tasks": [
        {"id": "a", "mode": "edit", "title": "A"}, {"id": "b", "mode": "read"}, {"id": "c", "mode": "read"}]}),
        encoding="utf-8")
    (run / "a" / "result.json").write_text(json.dumps({"status": "ok"}), encoding="utf-8")
    (run / "b" / "events.ndjson").write_text(
        json.dumps({"event": "step_update", "step_update": {"step_index": 1, "state": "ACTIVE", "step_type": "tool",
                    "tool_name": "grep_search", "tool_info": {"parameters": {"Query": "retry"}}}}) + "\n",
        encoding="utf-8")
    return run


def test_task_states_cover_done_running_pending(tmp_path: pathlib.Path) -> None:
    rows = {r["id"]: r for r in live.task_states(_make_run(tmp_path), run_alive=True)}
    assert rows["a"]["state"] == "ok"
    assert rows["b"]["state"] == "running" and rows["b"]["last"] == "grep_search retry"
    assert rows["c"]["state"] == "pending"


def test_task_states_of_a_dead_run_are_abandoned(tmp_path: pathlib.Path) -> None:
    rows = {r["id"]: r for r in live.task_states(_make_run(tmp_path), run_alive=False)}
    assert rows["a"]["state"] == "ok" and rows["b"]["state"] == "abandoned" and rows["c"]["state"] == "abandoned"


def test_status_line_is_empty_when_idle_and_names_the_running_task(tmp_path: pathlib.Path) -> None:
    run = _make_run(tmp_path)
    assert live.status_line(live.task_states(run, run_alive=True)) == "agw: 1 running, 1 done | b: grep_search retry"
    assert live.status_line([{"id": "a", "state": "ok", "last": ""}]) == ""


def test_follower_yields_only_new_lines_and_survives_a_rename(tmp_path: pathlib.Path) -> None:
    task = tmp_path / "t"
    task.mkdir()
    ev = task / "events.ndjson"
    first = {"event": "init", "init": {"model": "m"}}
    ev.write_text(json.dumps(first) + "\n", encoding="utf-8")
    follower = live.Follower(task)
    assert follower.poll() == ["start\tmodel m"]
    assert follower.poll() == []
    os.replace(ev, task / "events.s1.ndjson")            # a steer archives the segment ...
    ev.write_text(json.dumps({"event": "init", "init": {"model": "n"}}) + "\n", encoding="utf-8")
    assert follower.poll() == ["start\tmodel n"]         # ... and the old content is not repeated


# ---- run_agy poll hook ------------------------------------------------------------------------------------------

def test_run_agy_steer_stops_the_process_without_cancelling(tmp_path: pathlib.Path) -> None:
    sleeper = [sys.executable, "-c", "import time; time.sleep(60)"]
    answers = iter([None, None, ("steer", "do it differently")])
    steered: list[str] = []
    t0 = time.monotonic()
    code, hard, cancelled = agy.run_agy(
        sleeper, "", str(tmp_path), str(tmp_path / "e"), str(tmp_path / "s"), 120, threading.Event(),
        poll=lambda: next(answers, None), steered=steered)
    assert steered == ["do it differently"] and not hard and not cancelled
    assert time.monotonic() - t0 < 15


def test_run_agy_stop_counts_as_cancelled(tmp_path: pathlib.Path) -> None:
    sleeper = [sys.executable, "-c", "import time; time.sleep(60)"]
    code, hard, cancelled = agy.run_agy(
        sleeper, "", str(tmp_path), str(tmp_path / "e"), str(tmp_path / "s"), 120, threading.Event(),
        poll=lambda: ("stop", ""), steered=[])
    assert cancelled and not hard


# ---- end to end -------------------------------------------------------------------------------------------------

def test_steer_interrupts_then_resumes_the_conversation(agw_env: AgwEnv) -> None:
    agw_env.set_scenarios(tasks={"r1": [{"sleep": 60}, {}]})
    repo, config = setup(agw_env)
    ts = TaskSet(tasks=[read_task()])
    holder: dict = {}

    def run() -> None:
        holder["result"] = runner.execute_run(ts, config, repo, retry_delay=0)

    thread = threading.Thread(target=run)
    thread.start()
    events: pathlib.Path | None = None
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and events is None:
        for found in runner.runs_root(repo).glob("*/r1/events.ndjson"):
            if found.stat().st_size > 0:
                events = found
        time.sleep(0.1)
    assert events is not None, "worker never started"
    live.send_control(events.parent, "steer", "use sqlite instead")
    thread.join(timeout=60)
    assert not thread.is_alive()

    result = holder["result"]
    task = result.tasks[0]
    assert task.status == "ok"
    assert "STEERED" in [f.code for f in task.flags]
    calls = agw_env.calls()
    assert len(calls) == 2
    assert "--conversation" in calls[1]["argv"]
    assert "use sqlite instead" in calls[1]["stdin"]
    task_dir = events.parent
    assert STEER_LINE in (task_dir / "events.s1.ndjson").read_text(encoding="utf-8")
    assert "use sqlite instead" in (task_dir / "steer.log").read_text(encoding="utf-8")


STEER_LINE = '"event": "agw_steer"'


# ---- CLI --------------------------------------------------------------------------------------------------------

def test_cli_ps_reports_idle_repo(agw_env: AgwEnv, capsys) -> None:
    from agw import cli
    assert cli.main(["ps"]) == 0
    assert capsys.readouterr().out == "no workers running\n"
    assert cli.main(["ps", "--line"]) == 0
    assert capsys.readouterr().out == ""


def test_cli_say_and_stop_refuse_a_finished_task(agw_env: AgwEnv, capsys) -> None:
    from agw import cli
    repo, config = setup(agw_env)
    result = runner.execute_run(TaskSet(tasks=[read_task()]), config, repo, retry_delay=0)
    assert cli.main(["say", result.run_id, "r1", "do", "better"]) == 2
    assert "already finished" in capsys.readouterr().err
    assert cli.main(["stop", result.run_id, "r1"]) == 2


def test_cli_say_rejects_an_empty_message(agw_env: AgwEnv, capsys) -> None:
    from agw import cli
    repo, config = setup(agw_env)
    result = runner.execute_run(TaskSet(tasks=[read_task()]), config, repo, retry_delay=0)
    assert cli.main(["say", result.run_id, "r1", "   "]) == 2


def test_cli_watch_once_prints_the_history_of_a_finished_run(agw_env: AgwEnv, capsys) -> None:
    from agw import cli
    repo, config = setup(agw_env)
    runner.execute_run(TaskSet(tasks=[read_task()]), config, repo, retry_delay=0)
    capsys.readouterr()
    assert cli.main(["watch", "last", "--once"]) == 0
    out = capsys.readouterr().out
    assert "start" in out and "turn" in out


def test_cli_ps_has_a_header_elapsed_time_and_works_outside_a_repo(agw_env: AgwEnv, capsys, monkeypatch) -> None:
    from agw import cli
    repo, config = setup(agw_env)
    result = runner.execute_run(TaskSet(tasks=[read_task()]), config, repo, retry_delay=0)
    capsys.readouterr()
    for where in (agw_env.repo, agw_env.outside):
        monkeypatch.chdir(where)
        assert cli.main(["ps", "--all"]) == 0
        header, row = capsys.readouterr().out.splitlines()
        assert header.split() == ["RUN", "TASK", "STATE", "ELAPSED", "IDLE", "LAST"]
        assert row.split()[:3] == [result.run_id, "r1", "ok"] and row.split()[3].endswith("s")


def test_cli_run_check_and_pending_task(agw_env: AgwEnv, capsys) -> None:
    from agw import cli
    repo, config = setup(agw_env)
    path = agw_env.root / "tasks.json"
    path.write_text('{"tasks":[{"id":"r1","goal":"g"}]}', encoding="utf-8")
    assert cli.main(["run", str(path), "--check"]) == 0
    assert "nothing was run" in capsys.readouterr().out and agw_env.calls() == []
    result = runner.execute_run(TaskSet(tasks=[read_task()]), config, repo, retry_delay=0)
    shutil.rmtree(runner.runs_root(repo) / result.run_id / "r1")
    capsys.readouterr()
    assert cli.main(["show", result.run_id, "r1"]) == 2
    assert "has not started" in capsys.readouterr().err
