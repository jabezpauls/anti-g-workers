"""Decide which engine, model and reasoning effort run a task. Pure: no I/O.

The planner (Claude or Codex) states intent: `engine` from what the user asked for, `tier` from how hard the task
is. Model names live here and in the `tiers` config table, not in prompts, so a new model is a one-line change.

Precedence, for tasks of either engine:
  model:  task.model > `--model` (default engine only) > the tier's model > the configured default
  effort: task.effort > the tier's effort > the configured default
agy has no separate effort switch: the effort is the model id's suffix, so `effort` rewrites that suffix.
"""
from __future__ import annotations

import dataclasses

from agw.models import EFFORTS, ENGINES, TIERS, Config, Task, TaskSet

AGY_EFFORTS = ("low", "medium", "high", "xhigh")

# "model" for agy, "model@effort" for codex.
DEFAULT_TIERS: dict[str, dict[str, str]] = {
    "agy": {
        "light": "gemini-4-hydrogen-low",
        "standard": "gemini-4-hydrogen-medium",
        "heavy": "gemini-4-hydrogen-high",
        "max": "gemini-4-hydrogen-xhigh",
    },
    "codex": {
        "light": "gpt-6-luna@low",
        "standard": "gpt-6.2-sol@medium",
        "heavy": "gpt-6.2-sol@high",
        "max": "gpt-6.2-astra@high",
    },
}


class RoutingError(ValueError):
    """The task asks for a model or effort its engine cannot provide."""


@dataclasses.dataclass(frozen=True)
class Route:
    engine: str
    model: str                 # "" = the engine's own default (codex only)
    effort: str = ""           # "" = the engine's own default
    tier: str = ""

    def label(self) -> str:
        """Short text for progress lines and the summary, e.g. `codex gpt-6.2-sol/high, heavy`."""
        text = self.model or "default model"
        if self.engine == "codex":
            text = f"codex {text}" + (f"/{self.effort}" if self.effort else "")
        return f"{text}, {self.tier}" if self.tier else text


def tier_table(config: Config) -> dict[str, dict[str, str]]:
    """The built-in tiers with the user's `[tiers.<engine>]` entries laid over them."""
    return {engine: {**DEFAULT_TIERS[engine], **config.tiers.get(engine, {})} for engine in ENGINES}


def split_spec(spec: str) -> tuple[str, str]:
    """`model@effort` -> (model, effort); the effort part is optional."""
    model, _, effort = spec.partition("@")
    return model, effort


def _agy_effort(model: str) -> str:
    suffix = model.rpartition("-")[2]
    return suffix if suffix in AGY_EFFORTS else ""


def resolve(task: Task, config: Config, model_override: str | None = None) -> Route:
    """The route for one task. Raises RoutingError when the request cannot be honoured."""
    engine = task.engine or config.engine
    tier = task.tier or ""
    tier_model, tier_effort = split_spec(tier_table(config)[engine][tier]) if tier else ("", "")
    override = model_override if engine == config.engine else None
    configured = config.codex_model if engine == "codex" else config.model
    model = task.model or override or tier_model or configured

    if engine == "codex":
        effort = task.effort or tier_effort or config.codex_effort
        return Route(engine, model, effort, tier)

    if task.effort:
        if task.effort not in AGY_EFFORTS:
            raise RoutingError(f'effort "{task.effort}" does not exist for agy (use {", ".join(AGY_EFFORTS)})')
        current = _agy_effort(model)
        if not current:
            raise RoutingError(f'cannot set an effort on agy model "{model}": its id has no effort suffix')
        model = model[: -len(current)] + task.effort
    return Route(engine, model, _agy_effort(model), tier)


def check_routes(taskset: TaskSet, config: Config, model_override: str | None = None) -> list[str]:
    """Every routing problem in a task set, so a run is refused before any worker starts."""
    errors = []
    for index, task in enumerate(taskset.tasks):
        try:
            resolve(task, config, model_override)
        except RoutingError as exc:
            errors.append(f"tasks[{index}]: {exc}")
    return errors


def render_tiers(config: Config) -> str:
    """The effective tier table, for `agw tiers`."""
    table = tier_table(config)
    rows = [f"{'tier':<10} {'agy (Gemini)':<28} codex"]
    for tier in TIERS:
        model, effort = split_spec(table["codex"][tier])
        rows.append(f"{tier:<10} {split_spec(table['agy'][tier])[0]:<28} {model}{f' / {effort}' if effort else ''}")
    default = config.codex_model or "codex's own default"
    rows.append(f"no tier    {config.model:<28} {default}{f' / {config.codex_effort}' if config.codex_effort else ''}")
    rows.append(f"default engine: {config.engine}; efforts: {', '.join(EFFORTS)} (agy: {', '.join(AGY_EFFORTS)})")
    return "\n".join(rows) + "\n"
