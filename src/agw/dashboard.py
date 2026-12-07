"""Read-only views for the app: sessions -> runs -> agents, and one agent's detail. Built from the files a run
already writes, plus the history records kept for cleaned runs.
"""
from __future__ import annotations

import json
import os
import pathlib
from typing import Any

from agw import live, registry
from agw.gitops import GitError, RepoInfo, repo_info

FEED_LINES = 400
HISTORY_FEED_LINES = 150
TEXT_CAP = 200_000
HISTORY_TEXT_CAP = 40_000
RUNS_PER_REPO = 40


def _json(path: pathlib.Path) -> dict[str, Any]:
    return registry.read_json(path, {})


def _text(path: pathlib.Path, cap: int) -> str:
    """The last `cap` characters of a file ("" when it cannot be read)."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - cap))
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _mtime(path: pathlib.Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def open_repo(key: str) -> RepoInfo | None:
    """The registered project with this id, if it is still a git repository."""
    root = registry.repos().get(key)
    if not root:
        return None
    try:
        return repo_info(root)
    except (GitError, OSError):
        return None


def _tokens(usage: Any) -> tuple[int, int]:
    if not isinstance(usage, dict):
        return 0, 0
    def number(name: str) -> int:
        value = usage.get(name)
        return value if isinstance(value, int) else 0
    return number("input_tokens"), number("output_tokens") + number("thinking_tokens")


def agent_view(run_dir: pathlib.Path, row: dict[str, Any], spec: dict[str, Any],
               route: dict[str, Any]) -> dict[str, Any]:
    """One agent card: `row` is live.task_states', `spec` the task as written, `route` what it was given."""
    task_dir = run_dir / row["id"]
    result = _json(task_dir / "result.json")
    meta = _json(task_dir / "meta.json")
    files = live.event_files(task_dir)
    tokens_in, tokens_out = _tokens(result.get("usage"))
    diff = result.get("diff") if isinstance(result.get("diff"), dict) else {}
    return {
        "id": row["id"], "title": row["title"] or "", "mode": row["mode"], "state": row["state"],
        "goal": str(spec.get("goal", "")), "last": row["last"],
        "last_at": _mtime(pathlib.Path(files[-1])) if files else 0.0,
        "engine": result.get("engine") or route.get("engine") or "agy",
        "model": result.get("model") or route.get("model") or "",
        "effort": result.get("effort") or route.get("effort") or "",
        "tier": result.get("tier") or route.get("tier") or "",
        "account": result.get("account") or meta.get("account") or "",
        "started_at": meta.get("started_at") or 0.0,
        "duration": result.get("duration_seconds") or 0.0,
        "reason": str(result.get("reason", "")),
        "flags": [str(f.get("code", "")) for f in result.get("flags", []) if isinstance(f, dict)],
        "tokens_in": tokens_in, "tokens_out": tokens_out,
        "added": diff.get("insertions", 0), "removed": diff.get("deletions", 0),
        "files": len(diff.get("files", [])),
        "has_patch": (task_dir / "diff.patch").is_file() and row["mode"] == "edit",
        "applied": (task_dir / "applied").is_file(),
    }


def run_view(run_dir: pathlib.Path, is_alive: bool) -> dict[str, Any]:
    info = _json(run_dir / "run.json")
    specs = {t.get("id"): t for t in _json(run_dir / "tasks.json").get("tasks", []) if isinstance(t, dict)}
    routes = info.get("routes") if isinstance(info.get("routes"), dict) else {}
    agents = [agent_view(run_dir, row, specs.get(row["id"], {}), routes.get(row["id"], {}))
              for row in live.task_states(run_dir, is_alive)]
    status = "running" if is_alive else str(info.get("status", "unknown"))
    return {
        "run_id": run_dir.name, "status": "abandoned" if status == "running" and not is_alive else status,
        "started": str(info.get("started", "")), "duration": info.get("duration_seconds") or 0.0,
        "origin": info.get("origin") if isinstance(info.get("origin"), dict) else {},
        "flags": [f"{f.get('code', '')}: {f.get('detail', '')}" for f in info.get("flags", [])
                  if isinstance(f, dict)],
        "archived": False, "agents": agents,
    }


def detail(run_dir: pathlib.Path, task_id: str, feed_lines: int = FEED_LINES, cap: int = TEXT_CAP) -> dict[str, Any]:
    """Everything about one agent: live feed, report, checks, flags, patch, brief and logs."""
    task_dir = run_dir / task_id
    result = _json(task_dir / "result.json")
    feed = [dict(zip(("tag", "text"), line.split("\t", 1) + [""])) for line in live.task_feed(task_dir)[-feed_lines:]]
    return {
        "feed": feed,
        "report": result.get("report") if isinstance(result.get("report"), dict) else None,
        "accept": result.get("accept", []),
        "flags": result.get("flags", []),
        "diff": _text(task_dir / "diff.patch", cap),
        "brief": _text(task_dir / "brief.md", cap),
        "log": "".join(f"== {name} ==\n{body}\n" for name, body in (
            (n, _text(task_dir / n, cap // 4)) for n in
            ("setup.log", "accept.log", "account.log", "steer.log", "agy.stderr.txt", "internal-error.txt"))
            if body.strip()),
    }


def archive_record(run_dir: pathlib.Path) -> dict[str, Any]:
    """A bounded copy of a run, kept after its files are removed."""
    view = run_view(run_dir, False)
    view["archived"] = True
    for agent in view["agents"]:
        agent["has_patch"] = False
        agent["detail"] = detail(run_dir, agent["id"], HISTORY_FEED_LINES, HISTORY_TEXT_CAP)
    return view


def repo_runs(key: str, repo: RepoInfo) -> list[dict[str, Any]]:
    from agw import runner                          # late: runner imports this module to archive runs

    names = runner._run_names(repo)[:RUNS_PER_REPO]
    runs = []
    for name in names:
        run_dir = runner.runs_root(repo) / name
        runs.append(run_view(run_dir, runner.is_run_alive(_json(run_dir / "run.json"))))
    seen = set(names)
    for record in registry.history(key)[-RUNS_PER_REPO:]:
        if record.get("run_id") not in seen:
            runs.append(record)
    return runs


def sessions() -> dict[str, Any]:
    """Every known project's runs, grouped by the planner session that started them."""
    groups: dict[str, dict[str, Any]] = {}
    projects = []
    for key, root in registry.repos().items():
        repo = open_repo(key)
        if repo is None:
            continue
        name = os.path.basename(repo.main_root) or repo.main_root
        projects.append({"id": key, "name": name, "path": repo.main_root})
        for run in repo_runs(key, repo):
            run["repo"], run["repo_name"], run["repo_path"] = key, name, repo.main_root
            planner = run["origin"].get("planner") or "terminal"
            session = run["origin"].get("session") or ""
            group_id = f"{planner}:{session or key}"
            group = groups.setdefault(group_id, {"id": group_id, "planner": planner, "session": session, "runs": []})
            group["runs"].append(run)
    for group in groups.values():
        group["runs"].sort(key=lambda r: r["run_id"], reverse=True)
        agents = [a for r in group["runs"] for a in r["agents"]]
        newest = group["runs"][0]
        group["projects"] = sorted({r["repo_name"] for r in group["runs"]})
        group["title"] = next((a["title"] for r in reversed(group["runs"]) for a in r["agents"] if a["title"]),
                              "") or group["projects"][0]
        group["updated"] = newest["started"]
        group["running"] = sum(1 for a in agents if a["state"] in ("running", "pending"))
        group["agents"] = len(agents)
    ordered = sorted(groups.values(), key=lambda g: (g["running"] > 0, g["updated"]), reverse=True)
    return {"sessions": ordered, "projects": list(reversed(projects))}


def history_detail(key: str, run_id: str, task_id: str) -> dict[str, Any] | None:
    record = registry.read_json(registry.history_dir(key) / f"{run_id}.json", {})
    for agent in record.get("agents", []):
        if agent.get("id") == task_id and isinstance(agent.get("detail"), dict):
            return agent["detail"]
    return None


def dumps(data: Any) -> bytes:
    return json.dumps(data, ensure_ascii=False).encode("utf-8", errors="replace")
