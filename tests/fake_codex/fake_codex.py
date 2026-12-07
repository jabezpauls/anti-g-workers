#!/usr/bin/env python3
"""A stand-in for the Codex CLI: `--version`, `exec [resume] --json` and `app-server` (rate limits only).

Behaviour comes from FAKE_CODEX_SCENARIO (a JSON file, optional). Every exec call is appended to FAKE_CODEX_LOG.
"""
import json
import os
import pathlib
import sys
import time

DEFAULT = {"message": None, "writes": {}, "commands": [], "error": "", "exit_code": 0, "sleep_first": 0,
           "used": [10, 20]}


def emit(obj):
    print(json.dumps(obj), flush=True)


def main(argv):
    path = os.environ.get("FAKE_CODEX_SCENARIO", "")
    scenario = dict(DEFAULT)
    if path and os.path.exists(path):
        scenario.update(json.loads(pathlib.Path(path).read_text()))
    if "--version" in argv:
        print("codex-cli 0.174.0")
        return 0
    if argv[:1] == ["app-server"]:
        for line in sys.stdin:
            msg = json.loads(line)
            if msg.get("method") == "initialize":
                emit({"id": msg["id"], "result": {}})
            elif msg.get("method") == "account/rateLimits/read":
                emit({"id": msg["id"], "result": {"rateLimits": {
                    "primary": {"usedPercent": scenario["used"][0], "windowDurationMins": 300, "resetsAt": 4102444800},
                    "secondary": {"usedPercent": scenario["used"][1], "windowDurationMins": 10080,
                                  "resetsAt": 4102444800}}}})
        return 0
    prompt = sys.stdin.read()
    resumed = argv[1:2] == ["resume"]
    log = os.environ.get("FAKE_CODEX_LOG")
    if log:
        with open(log, "a") as fh:
            fh.write(json.dumps({"argv": argv, "prompt": prompt, "cwd": os.getcwd(),
                                 "tmpdir": os.environ.get("TMPDIR", "")}) + "\n")
    emit({"type": "thread.started", "thread_id": "thread-1"})
    emit({"type": "turn.started"})
    if scenario["error"]:
        emit({"type": "error", "message": scenario["error"]})
        emit({"type": "turn.failed", "error": {"message": scenario["error"]}})
        return scenario["exit_code"] or 1
    if scenario["sleep_first"] and not resumed:
        time.sleep(scenario["sleep_first"])
    n = 0
    for command in scenario["commands"]:
        item = {"id": f"item_{n}", "type": "command_execution", "command": f"/usr/bin/bash -lc '{command}'",
                "aggregated_output": "", "exit_code": None, "status": "in_progress"}
        emit({"type": "item.started", "item": item})
        emit({"type": "item.completed", "item": {**item, "exit_code": 0, "status": "completed"}})
        n += 1
    changes = []
    for name, content in scenario["writes"].items():
        target = pathlib.Path.cwd() / name
        changes.append({"path": str(target), "kind": "update" if target.exists() else "add"})
        target.write_text(content)
    if changes:
        emit({"type": "item.completed", "item": {"id": f"item_{n}", "type": "file_change", "changes": changes,
                                                 "status": "completed"}})
        n += 1
    message = scenario["message"] or json.dumps({
        "status": "done", "summary": "did it", "findings": "app.py defines add()",
        "files_changed": sorted(scenario["writes"]), "blocked_actions": [], "concerns": []})
    emit({"type": "item.completed", "item": {"id": f"item_{n}", "type": "agent_message", "text": message}})
    emit({"type": "turn.completed", "usage": {"input_tokens": 2000, "output_tokens": 100}})
    return scenario["exit_code"]


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
