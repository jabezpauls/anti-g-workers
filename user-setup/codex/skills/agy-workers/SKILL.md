---
name: agy-workers
description: Hand coding or research tasks to Gemini (agy) or Codex workers through agw, so they can be watched live, redirected mid-run, and routed by quota. Use whenever the user mentions agy, antigravity, gemini agents or workers, codex agents or workers, cheap workers, "delegate this", or wants parallel background agents for routine work, and ALWAYS before running `agy` yourself for a task.
---

# agy-workers (Codex)

Gemini workers do the bulk work; you plan, verify and integrate. The tool is `agw` (the user's fork of ag-workers, `lebiraja/anti-g-workers`, installed from `~/Projects/ag-workers/anti-g-workers`).

## Two rules
1. Never run `agy -p ...` or `agy` directly to do a task. Always `agw run`. A raw `agy` process is invisible to `agw ps/watch/dash`, cannot be redirected, skips quota routing, and gets no worktree isolation or result checks.
2. Run every `agw` command **outside your sandbox**: request escalated permissions for it and say why ("agw needs network and the desktop keyring"). Inside the sandbox the workers cannot reach Google or OpenAI, and agw refuses to start. If the user declines, stop and say so; do not work around it.

## Procedure
1. Read `~/Projects/ag-workers/anti-g-workers/skills/delegate/SKILL.md` and follow it from its step 1 (preflight, what to delegate, writing tasks, verifying, applying, cleaning). It is the source of truth. It was written for Claude Code, so translate:
   - "Bash with `run_in_background`" → start `agw run` as a long-running command and keep its session; check on it instead of blocking, and never kill it just because it is quiet.
   - "Monitor tool" → run `agw ps` now and then.
   - `$ARGUMENTS` → what the user asked for. `${CLAUDE_PLUGIN_ROOT}` → `~/Projects/ag-workers/anti-g-workers`.
2. Before the run: `agw doctor` once per session, and `agw accounts` to see quotas. If `agw` is not found, use `~/.local/bin/agw`.
3. The repo must be a git repo with commits. Commit first, or set `"snapshot_dirty": true` in the tasks file (tracked files only).
4. After starting, tell the user, with the real run id from `agw ps`:
   - type `agw` to open the app and watch it (or `cd <repo> && agw dash` in a terminal); do not open it yourself
   - `agw say <run> <task> "<what to do differently>"` to redirect one worker, `agw stop <run> <task>` to stop one
5. A task marked `STEERED` was redirected: read its diff before trusting it.

## Which worker, which model
The user's words pick the engine: "codex agents" → `"engine": "codex"`; "gemini" / "agy" / "antigravity agents" → `"engine": "agy"`; neither → leave it out. Give every task a `tier` (`light`, `standard`, `heavy`, `max`) by how much thinking it needs; agw turns that into the model and effort. The delegate guide has the rubric.
Codex workers spend the same ChatGPT quota you run on: check `agw accounts` before starting many.

## What not to delegate
Auth, crypto or keys, payments, tenancy, secrets, database migrations, data deletion, deploys, anything ambiguous, and tiny edits a brief would cost more to write than to do.

## Project specifics
- Docker apps: workers' worktrees have no `.env`, `node_modules` or `.venv`. Put `setup` and `accept` in the repo's `.agw.toml` and check `agw config`.
- Never commit worker output unless the user asks. Apply with `agw apply`, run the tests, then `agw clean <run>`.
- Never read, copy or move Google, OpenAI or any other credentials or tokens.
