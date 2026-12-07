"""Which engine, model and effort a task gets."""
from __future__ import annotations

import pytest

from agw.config import ConfigError, load_config
from agw.models import EFFORTS, ENGINES, TIERS, Config, Task, TaskSet
from agw.routing import DEFAULT_TIERS, Route, RoutingError, check_routes, render_tiers, resolve, split_spec
from agw.tasks import TaskFileError, parse_taskset


def task(**kw) -> Task:
    return Task(id="t", goal="g", **kw)


def test_every_engine_defines_every_tier_with_valid_efforts() -> None:
    for engine in ENGINES:
        assert tuple(DEFAULT_TIERS[engine]) == TIERS
        for spec in DEFAULT_TIERS[engine].values():
            assert split_spec(spec)[1] in ("", *EFFORTS)


def test_no_tier_keeps_the_configured_defaults() -> None:
    assert resolve(task(), Config()) == Route("agy", "gemini-4-hydrogen-high", "high")
    assert resolve(task(engine="codex"), Config()) == Route("codex", "", "")


@pytest.mark.parametrize("engine,tier,model,effort", [
    ("agy", "light", "gemini-4-hydrogen-low", "low"),
    ("agy", "max", "gemini-4-hydrogen-xhigh", "xhigh"),
    ("codex", "light", "gpt-6-luna", "low"),
    ("codex", "max", "gpt-6.2-astra", "high"),
])
def test_tier_picks_model_and_effort(engine, tier, model, effort) -> None:
    assert resolve(task(engine=engine, tier=tier), Config()) == Route(engine, model, effort, tier)


def test_explicit_model_and_effort_beat_the_tier() -> None:
    route = resolve(task(engine="codex", tier="light", model="m", effort="xhigh"), Config())
    assert (route.model, route.effort) == ("m", "xhigh")
    assert resolve(task(tier="light", effort="high"), Config()).model == "gemini-4-hydrogen-high"


def test_model_override_applies_only_to_the_default_engine() -> None:
    assert resolve(task(tier="heavy"), Config(), "over").model == "over"
    assert resolve(task(engine="codex", tier="heavy"), Config(), "over").model == "gpt-6.2-sol"
    assert resolve(task(), Config(engine="codex"), "over").model == "over"


def test_impossible_efforts_are_reported_before_the_run() -> None:
    with pytest.raises(RoutingError, match="does not exist for agy"):
        resolve(task(effort="ultra"), Config())
    errors = check_routes(TaskSet(tasks=[task(model="custom", effort="low")]), Config())
    assert errors == ['tasks[0]: cannot set an effort on agy model "custom": its id has no effort suffix']


def test_task_file_validates_tier_and_effort() -> None:
    with pytest.raises(TaskFileError) as exc:
        parse_taskset({"tasks": [{"id": "a", "goal": "g", "tier": "huge", "effort": 3}]})
    assert len(exc.value.errors) == 2


def test_config_overrides_single_tiers(tmp_path, monkeypatch) -> None:
    path = tmp_path / "config.toml"
    path.write_text('[tiers.codex]\nheavy = "gpt-new@max"\n', encoding="utf-8")
    monkeypatch.setenv("AGW_CONFIG", str(path))
    project = tmp_path / "proj"
    project.mkdir()
    (project / ".agw.toml").write_text('[tiers.agy]\nlight = "g-medium"\n', encoding="utf-8")
    config = load_config(str(project))
    assert resolve(task(engine="codex", tier="heavy"), config) == Route("codex", "gpt-new", "max", "heavy")
    assert resolve(task(tier="light"), config).model == "g-medium"
    assert resolve(task(engine="codex", tier="light"), config).model == "gpt-6-luna"
    assert "gpt-new / max" in render_tiers(config)


@pytest.mark.parametrize("toml", [
    '[tiers.claude]\nlight = "x"\n', '[tiers.agy]\nhuge = "x"\n', '[tiers.agy]\nlight = "x@low"\n',
    '[tiers.codex]\nlight = "x@turbo"\n', 'codex_effort = "turbo"\n',
])
def test_config_rejects_bad_tiers(tmp_path, monkeypatch, toml) -> None:
    path = tmp_path / "config.toml"
    path.write_text(toml, encoding="utf-8")
    monkeypatch.setenv("AGW_CONFIG", str(path))
    with pytest.raises(ConfigError):
        load_config(None)
