"""Account routing: parsing `agy usage`, the pick rule, exhausted memory, config, and the runner's quota failover."""
from __future__ import annotations

import pathlib
import threading
import time

from agw import accounts as acc
from agw import runner
from agw.models import TaskSet
from conftest import AgwEnv

from test_runner import read_task, setup

USAGE = ("Gemini Models\tWeekly Limit Remaining\t{w}%\t2026-12-13T16:46:54Z\n"
         "Gemini Models\tFive Hour Limit Remaining\t{f}%\t2026-12-06T21:46:54Z\n")
NOW = 1_796_000_000.0


def make_usage(five: int, weekly: int, weekly_reset: float = NOW + 86400 * 5) -> acc.Usage:
    return acc.Usage(rows=[
        {"group": "Gemini Models", "window": "weekly", "pct": weekly, "reset": weekly_reset},
        {"group": "Gemini Models", "window": "five_hour", "pct": five, "reset": NOW + 3600}], fetched=NOW)


def router(tmp_path: pathlib.Path, readings: dict[str, acc.Usage], floor: int = 5) -> acc.Router:
    accounts = [acc.Account(n, f"/h/{n}" if i else "") for i, n in enumerate(readings)]

    def fetch(argv: list[str]) -> acc.Usage:
        name = next((a.name for a in accounts if a.agy_argv(["agy"]) == argv[:-0 or None] or
                     (a.home and a.home in " ".join(argv))), accounts[0].name)
        return readings[name]
    return acc.Router(accounts, ["agy"], floor=floor, ttl=60, state_path=tmp_path / "state.json", fetch=fetch,
                      now=lambda: NOW)


def test_parse_usage_reads_both_windows() -> None:
    u = acc.parse_usage(USAGE.format(w=100, f=99))
    assert u.signed_in and {(r["window"], r["pct"]) for r in u.rows} == {("weekly", 100), ("five_hour", 99)}
    assert u.headroom("gemini-4-hydrogen-high")[0] == 99 and u.headroom("gemini-4-hydrogen-high")[2] == "five_hour"


def test_parse_usage_detects_signed_out_and_garbage() -> None:
    assert not acc.parse_usage("Error: Please sign in to view account usage.").signed_in
    assert acc.parse_usage("nothing useful").error


def test_model_group_matching_falls_back_to_all_rows() -> None:
    rows = make_usage(40, 90).rows + [{"group": "Claude Models", "window": "five_hour", "pct": 5, "reset": None}]
    assert [r["group"] for r in acc.rows_for_model(rows, "gemini-4-hydrogen-low")] == ["Gemini Models"] * 2
    assert len(acc.rows_for_model(rows, "unknown-x")) == 3


def test_pick_prefers_the_account_with_more_headroom(tmp_path) -> None:
    r = router(tmp_path, {"main": make_usage(20, 80), "b": make_usage(90, 90)})
    assert r.pick("gemini-4-hydrogen-high")[0].name == "b"


def test_close_accounts_tie_goes_to_the_sooner_weekly_reset(tmp_path) -> None:
    r = router(tmp_path, {"main": make_usage(80, 80, NOW + 86400 * 6), "b": make_usage(75, 75, NOW + 86400)})
    assert r.pick("gemini-4-hydrogen-high")[0].name == "b"


def test_account_below_the_floor_is_skipped(tmp_path) -> None:
    r = router(tmp_path, {"main": make_usage(3, 90), "b": make_usage(40, 40)})
    assert r.pick("gemini-4-hydrogen-high")[0].name == "b"


def test_weekly_window_can_be_the_binding_one(tmp_path) -> None:
    r = router(tmp_path, {"main": make_usage(90, 2), "b": make_usage(30, 30)})
    assert r.pick("gemini-4-hydrogen-high")[0].name == "b"


def test_all_below_floor_still_uses_the_best_one(tmp_path) -> None:
    r = router(tmp_path, {"main": make_usage(2, 2), "b": make_usage(4, 4)})
    account, why = r.pick("gemini-4-hydrogen-high")
    assert account.name == "b" and "below the floor" in why


def test_signed_out_account_is_never_picked(tmp_path) -> None:
    r = router(tmp_path, {"main": acc.Usage(signed_in=False, error="sign in"), "b": make_usage(10, 10)})
    assert r.pick("gemini-4-hydrogen-high")[0].name == "b"
    assert router(tmp_path, {"main": acc.Usage(signed_in=False)}).pick("gemini-4-hydrogen-high") is None


def test_exhausted_mark_persists_and_expires(tmp_path) -> None:
    r = router(tmp_path, {"main": make_usage(0, 50), "b": make_usage(50, 50)})
    until = r.mark_exhausted("main", "gemini-4-hydrogen-high")
    assert until == NOW + 3600                                   # the five-hour window reset binds
    again = router(tmp_path, {"main": make_usage(90, 90), "b": make_usage(10, 10)})
    assert again.pick("gemini-4-hydrogen-high")[0].name == "b"   # main is remembered as exhausted
    again.clear_exhausted("main")
    again.prefetch(fresh=True)                       # the cached 0% reading from before would otherwise still count
    assert again.pick("gemini-4-hydrogen-high")[0].name == "main"


def test_exclude_and_none_left(tmp_path) -> None:
    r = router(tmp_path, {"main": make_usage(50, 50), "b": make_usage(50, 50)})
    assert r.pick("gemini-4-hydrogen-high", exclude={"main"})[0].name == "b"
    assert r.pick("gemini-4-hydrogen-high", exclude={"main", "b"}) is None


def test_isolated_account_argv_wraps_agy() -> None:
    assert acc.Account("main").agy_argv(["agy"]) == ["agy"]
    argv = acc.Account("b", "/h/b").agy_argv(["agy"])
    assert argv[0].endswith("agw-isolate") and argv[1:] == ["/h/b", "agy"]


# ---- config -----------------------------------------------------------------------------------------------------

def test_accounts_config_is_loaded_and_validated(agw_env: AgwEnv, tmp_path) -> None:
    from agw.config import ConfigError, load_config
    agw_env.config_path.write_text(agw_env.config_path.read_text(encoding="utf-8") +
                                   '[accounts.main]\n[accounts.b]\nhome = "~/.agy-accounts/b"\n', encoding="utf-8")
    cfg = load_config(str(agw_env.repo), None)
    assert list(cfg.accounts) == ["main", "b"] and cfg.accounts["main"] == ""
    assert cfg.accounts["b"].endswith("/.agy-accounts/b") and cfg.accounts["b"].startswith("/")
    agw_env.config_path.write_text(agw_env.config_path.read_text(encoding="utf-8") + '[accounts.c]\nbad = 1\n',
                                   encoding="utf-8")
    try:
        load_config(str(agw_env.repo), None)
        raise AssertionError("expected ConfigError")
    except ConfigError as exc:
        assert "only a `home` key" in str(exc)


# ---- runner failover --------------------------------------------------------------------------------------------

QUOTA = {"exit_code": 1, "result_status": "ERROR", "error": "RESOURCE_EXHAUSTED: quota exceeded",
         "structured_output": None, "stderr": 'AGY_ERROR: {"status":"RESOURCE_EXHAUSTED"}\n'}


def _two_accounts(env: AgwEnv, monkeypatch, tmp_path: pathlib.Path):
    """Two accounts; `agy usage` answers from a table and the isolate wrapper becomes a pass-through."""
    env.config_path.write_text(env.config_path.read_text(encoding="utf-8") +
                               '[accounts.main]\n[accounts.b]\nhome = "' + str(tmp_path / "b") + '"\n',
                               encoding="utf-8")
    monkeypatch.setenv("AGW_STATE_DIR", str(tmp_path / "state"))
    readings = {"main": make_usage(50, 50), "b": make_usage(40, 40)}

    def fake_fetch(argv: list[str]) -> acc.Usage:
        return readings["b" if any(str(tmp_path / "b") == a for a in argv) else "main"]
    orig = acc.Router.__init__

    def init(self, *a, **kw):
        kw["fetch"], kw["now"] = fake_fetch, time.time
        orig(self, *a, **kw)
    monkeypatch.setattr(acc.Router, "__init__", init)
    passthrough = tmp_path / "isolate.sh"
    passthrough.write_text('#!/usr/bin/env bash\nshift\nexec "$@"\n', encoding="utf-8")
    passthrough.chmod(0o755)
    monkeypatch.setattr(acc, "ISOLATE_BIN", str(passthrough))
    return readings


def test_quota_on_one_account_moves_the_task_to_the_other(agw_env: AgwEnv, monkeypatch, tmp_path) -> None:
    from agw.config import load_config
    repo, _ = setup(agw_env)                              # writes the base config
    _two_accounts(agw_env, monkeypatch, tmp_path)         # then adds the accounts to it
    agw_env.set_scenarios(tasks={"r1": [QUOTA, {}]})
    config = load_config(repo.main_root, None)
    result = runner.execute_run(TaskSet(tasks=[read_task()]), config, repo, retry_delay=0)
    task = result.tasks[0]
    assert task.status == "ok" and task.account == "b"   # main (50%) was tried first, ran dry, b took over
    assert len(agw_env.calls()) == 2
    task_dir = runner.runs_root(repo) / result.run_id / "r1"
    assert "out of quota" in (task_dir / "account.log").read_text(encoding="utf-8")
    assert (task_dir / "events.q1.ndjson").exists()
    assert router_state(tmp_path)                         # main is remembered as exhausted for next time


def router_state(tmp_path: pathlib.Path) -> str:
    path = tmp_path / "state" / "accounts.json"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def test_usage_is_cached_on_disk_and_fetched_in_parallel(tmp_path) -> None:
    calls: list[float] = []

    def slow(argv: list[str]) -> acc.Usage:
        calls.append(time.time())
        time.sleep(0.4)
        return make_usage(50, 50)
    accounts = [acc.Account("main"), acc.Account("b", "/h/b")]
    state = tmp_path / "s.json"
    kw = dict(floor=5, ttl=60, state_path=state, fetch=slow, now=time.time)
    t0 = time.time()
    acc.Router(accounts, ["agy"], **kw).statuses("gemini-4-hydrogen-high")
    assert time.time() - t0 < 0.7                    # two 0.4s reads ran at the same time, not 0.8s in a row
    assert len(calls) == 2
    acc.Router(accounts, ["agy"], **kw).statuses("gemini-4-hydrogen-high")      # a new process: served from disk
    assert len(calls) == 2


def test_concurrent_picks_share_one_fetch_per_account(tmp_path) -> None:
    calls: list[int] = []

    def slow(argv: list[str]) -> acc.Usage:
        calls.append(1)
        time.sleep(0.3)
        return make_usage(50, 50)
    r = acc.Router([acc.Account("main")], ["agy"], floor=5, ttl=60, state_path=tmp_path / "s.json", fetch=slow,
                   now=time.time)
    threads = [threading.Thread(target=lambda: r.pick("gemini-4-hydrogen-high")) for _ in range(5)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(calls) == 1
