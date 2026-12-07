---
name: agy-workers
description: Hand coding or research tasks to Gemini (agy) or Codex workers through agw, so they can be watched live, redirected mid-run, and routed by quota. Use whenever the user mentions agy, antigravity, gemini agents or workers, codex agents or workers, cheap workers, "delegate this", "spawn agents on gemini", or wants parallel background agents for routine work, and ALWAYS before running `agy` yourself for a task.
argument-hint: "<what to get done>"
---

# agy-workers

Gemini workers do the bulk work; Claude plans, verifies and integrates. The tool is `agw` (the user's fork of ag-workers, `lebiraja/anti-g-workers`, installed from `~/Projects/ag-workers/anti-g-workers`).

## The one rule
Never run `agy -p ...` or `agy` directly to do a task. Always `agw run`. A raw `agy` process is invisible to `agw ps/watch/dash`, cannot be redirected, skips quota routing across the two accounts, and gets no git-worktree isolation or result checks. Raw agents already started elsewhere cannot be adopted; they can only be watched with `git -C <worktree> status -s`.

## Procedure
1. Read `~/Projects/ag-workers/anti-g-workers/skills/delegate/SKILL.md` and follow it from its step 1 (preflight, what to delegate, writing tasks, verifying, applying, cleaning). It is the source of truth; do not copy its steps here.
2. Before the run: `agw doctor` once per session, and `agw accounts` to see both logins and which gets the next task. If `agw` is not found, use `~/.local/bin/agw`. If the plugin skills are missing, tell the user to run `/reload-plugins`.
3. The repo must be a git repo with commits. Commit first, or set `"snapshot_dirty": true` in the tasks file (tracked files only).
4. Start the run in the background. Then tell the user, with the real run id from `agw ps`:
   - `cd <repo> && agw dash` in a second terminal (runs are stored per repository, so it must be run inside that repo)
   - `agw say <run> <task> "<what to do differently>"` to redirect one worker, `agw stop <run> <task>` to stop one
   - offer to follow it with the Monitor tool on `agw watch last`
5. A task marked `STEERED` was redirected: read its diff before trusting it. A task that shows `via <account>` ran on that Google login.

## Which worker, which model
The user's words pick the engine: "codex agents" → `"engine": "codex"`; "gemini" / "agy" / "antigravity agents" → `"engine": "agy"`; neither → leave it out. Give every task a `tier` (`light`, `standard`, `heavy`, `max`) by how much thinking it needs; agw turns that into the model and effort. The delegate guide has the rubric.

## What not to delegate
Auth, crypto or keys, payments, tenancy, secrets, database migrations, data deletion, deploys, anything ambiguous, and tiny edits a brief would cost more to write than to do. Those stay with Claude and the user.

## Project specifics
- the user's apps run in Docker: workers' worktrees have no `.env`, `node_modules` or `.venv`. Put `setup` and `accept` in the repo's `.agw.toml`, for example `accept = ["docker compose -f $AGW_MAIN_ROOT/docker-compose.yml run --rm <service> pytest -q <path>"]`, and check `agw config`.
- Never commit worker output unless the user asks. Apply with `agw apply`, run the tests, then `agw clean <run>`.
- After a run that changed a project, add a STATUS.md entry through the `logger` agent.
- Never read, copy or move Google credentials or tokens, and never use another login than the two configured accounts.
