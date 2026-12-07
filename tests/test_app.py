"""The app: session grouping, history, the local server's defences and its actions, and the launcher."""
from __future__ import annotations

import json
import socket
import threading
import urllib.error
import urllib.request

import pytest

from agw import app, dashboard, registry, server
from agw.cli import main

from conftest import run_git

TOKEN = "test-token-for-the-suite"
EDIT = {"id": "fix", "mode": "edit", "engine": "codex", "title": "Fix it", "goal": "change app.py",
        "accept": ["test -f app.py"]}
READ = {"id": "look", "title": "Look", "goal": "what is in app.py"}


def test_origin_names_the_planner_and_session() -> None:
    assert registry.origin({}) == {"planner": "terminal", "session": ""}
    assert registry.origin({"CLAUDE_CODE_SESSION_ID": "c1"}) == {"planner": "claude", "session": "c1"}
    both = {"CLAUDE_CODE_SESSION_ID": "c1", "CODEX_THREAD_ID": "x1"}
    assert registry.origin(both) == {"planner": "codex", "session": "x1"}
    assert registry.origin({**both, "AGW_ORIGIN": "app"}) == {"planner": "app", "session": ""}


@pytest.fixture
def ran(agw_env, monkeypatch, capsys):
    """One finished run with a Gemini and a Codex agent, started by a Claude Code session."""
    (agw_env.root / "codex-scenario.json").write_text(json.dumps({"writes": {"app.py": "x = 1\n"}}))
    spec = agw_env.root / "tasks.json"
    spec.write_text(json.dumps({"version": 1, "tasks": [EDIT, READ]}))
    monkeypatch.chdir(agw_env.repo)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "session-abc")
    assert main(["run", str(spec)]) == 0
    capsys.readouterr()
    return agw_env


def test_runs_are_grouped_by_session_with_both_engines(ran) -> None:
    data = dashboard.sessions()
    [session] = data["sessions"]
    assert (session["planner"], session["session"], session["agents"], session["running"]) == (
        "claude", "session-abc", 2, 0)
    agents = {a["id"]: a for a in session["runs"][0]["agents"]}
    assert (agents["fix"]["engine"], agents["look"]["engine"]) == ("codex", "agy")
    assert agents["fix"]["has_patch"] and not agents["look"]["has_patch"] and agents["fix"]["tokens_in"] == 2000
    assert data["projects"][0]["path"] == str(ran.repo)


def test_cleaned_runs_stay_in_history(ran, capsys) -> None:
    assert main(["clean", "last"]) == 0
    [run] = dashboard.sessions()["sessions"][0]["runs"]
    assert run["archived"] and not run["agents"][0]["has_patch"]
    detail = dashboard.history_detail(registry.repo_id(str(ran.repo)), run["run_id"], "fix")
    assert detail["diff"].startswith("diff --git") and detail["feed"]


# ---- the server ----------------------------------------------------------------------------------------------------

@pytest.fixture
def web(agw_env):
    httpd = server.make_server(TOKEN, 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    port = httpd.server_address[1]

    def call(path, body=None, token=TOKEN, headers=None, raw=None):
        data = raw if raw is not None else None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data)
        if token:
            request.add_header("X-AGW-Token", token)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        for name, value in (headers or {}).items():
            request.add_header(name, value)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=30) as response:
                kind = response.headers.get_content_type()
                text = response.read()
                return response.status, json.loads(text) if kind == "application/json" else text, response.headers
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read()), exc.headers

    call.port = port
    yield call
    httpd.shutdown()
    httpd.server_close()


@pytest.mark.parametrize("path,body", [
    ("/api/state", None), ("/api/usage", None), ("/api/tiers", None), ("/api/task?repo=x&run=y&task=z", None),
    ("/api/say", {}), ("/api/stop", {}), ("/api/apply", {}), ("/api/clean", {}), ("/api/run", {}),
    ("/api/projects", {}), ("/api/ticket", {}), ("/api/shutdown", {}),
])
def test_every_api_call_needs_the_token(web, path, body) -> None:
    assert web(path, body, token="")[0] == 401
    assert web(path, body, token="wrong")[0] == 401


def test_foreign_hosts_origins_and_bodies_are_refused(web) -> None:
    assert web("/api/state", headers={"Host": "evil.example"})[0] == 403
    assert web("/api/stop", {}, headers={"Origin": "https://evil.example"})[0] == 403
    assert web("/api/stop", raw=b"a=1", headers={"Content-Type": "application/x-www-form-urlencoded"})[0] == 400
    assert web("/api/stop", raw=b"[1]")[0] == 400
    assert web("/api/stop", raw=b" " * (server.MAX_BODY + 1))[0] == 400


def test_the_page_is_public_but_carries_no_secret(web) -> None:
    status, body, headers = web("/", token="")
    assert status == 200 and b"<title>agw</title>" in body and TOKEN.encode() not in body
    assert "default-src 'self'" in headers["Content-Security-Policy"]
    assert web("/app.js", token="")[0] == 200 and web("/../server.py")[0] == 404


def test_a_ticket_works_once(web) -> None:
    ticket = web("/api/ticket", {})[1]["ticket"]
    assert web("/api/redeem", {"ticket": ticket}, token="")[1] == {"token": TOKEN}
    assert web("/api/redeem", {"ticket": ticket}, token="")[0] == 403


def test_ids_are_never_used_as_paths(web, ran) -> None:
    key = registry.repo_id(str(ran.repo))
    run = dashboard.sessions()["sessions"][0]["runs"][0]["run_id"]
    for query in (f"repo={key}&run=..&task=fix", f"repo={key}&run={run}&task=..",
                  f"repo=../..&run={run}&task=fix"):
        assert web(f"/api/task?{query}")[0] == 404
    assert web("/api/apply", {"repo": key, "run": run, "task": "../.."})[0] == 404


def test_read_apply_and_clean_through_the_api(web, ran) -> None:
    session = web("/api/state")[1]["sessions"][0]
    run = session["runs"][0]
    ref = {"repo": run["repo"], "run": run["run_id"], "task": "fix"}
    detail = web(f"/api/task?repo={ref['repo']}&run={ref['run']}&task=fix")[1]
    assert "+x = 1" in detail["diff"] and detail["report"]["status"] == "done" and detail["feed"]
    assert web("/api/stop", ref)[0] == 409                      # already finished
    assert web("/api/apply", ref)[0] == 200
    assert (ran.repo / "app.py").read_text() == "x = 1\n"
    assert web("/api/apply", ref)[0] == 409                     # not twice
    assert web("/api/clean", {"repo": ref["repo"], "run": ref["run"]})[0] == 200
    assert web("/api/state")[1]["sessions"][0]["runs"][0]["archived"]


def test_starting_an_agent_takes_no_commands_from_the_page(web, agw_env) -> None:
    key = web("/api/projects", {"path": str(agw_env.repo)})[1]["id"]
    assert web("/api/projects", {"path": "relative"})[0] == 400
    assert web("/api/run", {"repo": key, "goal": "g", "engine": "x", "tier": "light", "mode": "read"})[0] == 400
    status, reply, _ = web("/api/run", {"repo": key, "goal": "Look around", "engine": "codex", "tier": "light",
                                        "mode": "read", "accept": ["touch /tmp/nope"], "setup": ["false"]})
    assert status == 200, reply
    [spec] = (registry.state_dir() / "app-runs").glob("*.json")
    task = json.loads(spec.read_text())["tasks"][0]
    assert set(task) == {"id", "title", "goal", "engine", "tier", "mode"} and task["id"] == "look-around"
    for _ in range(100):
        sessions = web("/api/state")[1]["sessions"]
        if sessions and sessions[0]["running"] == 0 and sessions[0]["runs"][0]["status"] == "done":
            break
        threading.Event().wait(0.1)
    assert sessions[0]["planner"] == "app" and sessions[0]["runs"][0]["agents"][0]["state"] == "ok"


# ---- the launcher --------------------------------------------------------------------------------------------------

def test_probe_trusts_only_a_server_that_knows_the_token(web, monkeypatch) -> None:
    monkeypatch.setattr(app, "token", lambda: TOKEN)
    assert app.probe(web.port) == server.__version__
    monkeypatch.setattr(app, "token", lambda: "someone-elses")
    with pytest.raises(app.AppError, match="not your agw"):
        app.probe(web.port)


def test_probe_of_a_free_port_is_empty(agw_env) -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    assert app.probe(port) == ""


def test_token_is_private_and_stable(agw_env) -> None:
    first = app.token()
    assert app.token() == first and len(first) >= 32
    assert (registry.state_dir() / "ui-token.json").stat().st_mode & 0o077 == 0


def test_bare_agw_opens_the_app_only_for_a_person(agw_env, monkeypatch, capsys) -> None:
    opened: list[str] = []
    monkeypatch.setattr(app, "start", lambda port: opened.append(f"start {port}"))
    monkeypatch.setattr(app, "open_window", lambda port: opened.append("window"))
    assert main([]) == 2 and not opened                          # a script or an agent gets the usage error
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True, raising=False)
    assert main([]) == 0 and opened == ["start 7777", "window"]


def test_server_does_not_inherit_planner_sessions_or_tokens() -> None:
    env = {"PATH": "/bin", "CODEX_HOME": "/c", "CLAUDE_CODE_SESSION_ID": "s", "CLAUDE_CODE_MESSAGING_TOKEN": "t",
           "CODEX_THREAD_ID": "x", "CLAUDECODE": "1", "AGW_STATE_DIR": "/s"}
    assert set(app.server_env(env)) == {"PATH", "CODEX_HOME", "AGW_STATE_DIR"}


def test_worktrees_share_runs_but_each_run_is_listed_once_under_its_owner(web, ran) -> None:
    other = ran.root / "second-worktree"
    run_git(["worktree", "add", "-q", "--detach", str(other)], ran.repo)
    other_key = registry.register_repo(str(other))
    data = web("/api/state")[1]
    [session] = data["sessions"]
    [run] = session["runs"]
    assert session["agents"] == 2 and run["repo_path"] == str(ran.repo) and len(data["projects"]) == 2
    ref = {"repo": other_key, "run": run["run_id"], "task": "fix"}
    assert web("/api/apply", ref)[0] == 409 and (other / "app.py").read_text() != "x = 1\n"
    assert web("/api/apply", {**ref, "repo": run["repo"]})[0] == 200
