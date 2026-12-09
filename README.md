# ag-workers

Claude Code plans and verifies; Gemini workers execute. ag-workers is a Claude Code plugin plus a small stdlib-only Python CLI (`agw`) that hands well-specified coding and research tasks to Gemini models in Google Antigravity, so routine work stops eating your Claude usage. It drives the official `agy` CLI in headless mode and nothing else.

It runs only on demand: type `/ag-workers:delegate <task>`. Nothing else is loaded or executed until you do.

## Account safety

ag-workers only drives the official `agy` and `codex` CLIs. Never use OAuth proxies or token-reuse tools with your Google account: Google treats that as a Terms of Service violation and bans accounts for it.

`agw` only invokes the `agy` binary that you installed and logged into. It never reads, copies or proxies agy's credentials or OAuth tokens, and it never calls Google APIs itself.

## Safety model

Read this before using it. ag-workers reduces accidents; it is not a sandbox.

What the tool does for you:

- **A deny-rule guardrail (real but partial).** Each worker's agy session gets a `--settings` deny rule on the `write_file` tool (which also covers `edit_file`) for your main repo root, the git common dir if it is outside the root, `~/.ssh`, `~/.gnupg`, `~/.aws` and any `deny_write` paths. Read-mode workers are also denied their own worktree. The main-root deny covers every checkout in `git worktree list` that is not agw's: the primary checkout and your other linked worktrees. This was verified to hold under `--dangerously-skip-permissions`.
- **Detection after the fact.** `agw` flags file-tool writes outside the worktree, suspicious shell commands, changes to tracked and untracked, non-ignored files of your main tree during the run (ignored files such as `.env` or `node_modules`, and changes inside dirty submodules, are not detected), a worker switching branches in its worktree, out-of-scope edits, and worker reports that do not match what changed.
- **Review before integration.** Nothing reaches your working tree until `agw apply`, and `agw` never commits on your branches: it commits with git plumbing, so only `refs/heads/agw/<run>/<task>` ever moves.
- **A private worktree root.** The worktree root is created with mode 0700 and checked: not a symlink, owned by you, no group or other permission bits. Otherwise `agw run` exits 2 and `agw doctor` fails the `worktree_dir` check (POSIX only).
- **Careful cleanup.** `git worktree remove` is only run on real directories under agw's run root; symlinks are just unlinked.

What does NOT protect you:

- agy workers run with `--dangerously-skip-permissions` (Codex workers are sandboxed, see below). They can run any shell command as your user. A command like `echo x > ~/somefile` succeeds (verified); only heuristics or the main-tree snapshot may catch it.
- A git worktree is not a security boundary.
- `agy --sandbox` does not confine writes under `--dangerously-skip-permissions` (verified), so it is off by default (`sandbox = false`). It only adds failed first attempts.
- The deny-rule guardrail covers file tools only. Shell commands can write anywhere your user can.
- Network access is unrestricted: workers can fetch from and push to the internet. `git push` is flagged, not prevented.
- Detection is best-effort. A determined or confused model can do damage that no flag reports.
- Commit or stash your work first. Run `agw` only on repositories and machines where you would accept an unattended junior developer running commands as you.

## Requirements

- Claude Code
- The Antigravity CLI `agy`, installed and logged in (run `agy` once to log in)
- Python 3.11 or newer (standard library only; no packages to install)
- git 2.31 or newer
- Linux and macOS are supported. Windows is best-effort and untested.

## Install

```bash
claude plugin marketplace add jabezpauls/anti-g-workers
claude plugin install ag-workers@ag-workers
```

If you host a fork, replace `jabezpauls` with the GitHub account that hosts it. To install from a local checkout instead:

```bash
claude plugin marketplace add /path/to/anti-g-workers
claude plugin install ag-workers@ag-workers
```

Verify the setup from a Claude Code session with `agw doctor --live` (or run `bin/agw doctor --live` from the checkout). `--live` makes one real, tiny `agy` call to confirm that login and the model work.

## Usage

```
/ag-workers:delegate <what you want done>
```

For example: `/ag-workers:delegate add retry with backoff to HttpClient.get and write tests, and explain how request authentication works`.

What Claude does:

1. Runs `agw doctor` once per session and stops with a clear message if something is missing.
2. Decides what is worth delegating: tasks with a precise goal, a known scope and a way to check the result. Ambiguous, security-sensitive or tiny changes stay with Claude.
3. Writes structured tasks (goal, context, files, steps, scope, constraints, accept). Each task is `read` (explore and report; file-writing tools are disabled) or `edit` (change code). `agw` renders them into one fixed, unambiguous brief for Gemini.
4. Starts `agw run` in the background and gets one compact summary back when it finishes.
5. Verifies cheapest first: trusts clean `[ok]` results with passing acceptance commands (an edit with `accept: none` is unverified, so it reads the diff), and investigates anything failed or flagged with `agw show`.
6. Integrates good edit tasks with `agw apply` (uncommitted, one task at a time), then runs your tests.
7. Retries a failed task with a refined brief (at most `retry_limit` times) or takes it over, then runs `agw clean <run>` and reports back.

## How it works

```
/ag-workers:delegate <task>
        |
        v
Claude writes tasks JSON ---> agw run (background)
                                  |
                                  |  per task, in parallel (max_parallel):
                                  |   1. git worktree at the base commit
                                  |   2. setup commands (config)
                                  |   3. fixed brief on stdin to: agy --output-format stream-json ...
                                  |   4. parse events; collect changes; run acceptance commands
                                  |   5. flags + status; remove the worktree
                                  v
                          compact summary on stdout
                                  |
                                  v
Claude: verify by tiers --> agw show --> agw apply --> run tests --> agw clean
```

- Every worker runs in its own git worktree, created outside your repository under `~/.cache/agw/worktrees/` (configurable with `worktree_dir`). Worktrees hold only tracked files (plus any `link` paths), from the base commit (`HEAD`): uncommitted edits are invisible unless `snapshot_dirty` is set.
- For edit tasks, the result is committed on the branch `agw/<run>/<task>` and saved as `diff.patch`. The worktree is removed as soon as the task finishes; the branch survives.
- Read tasks run in a detached worktree. Any changes a read worker makes are discarded and flagged. Cache artifacts (`__pycache__/`, `*.pyc`, `.pytest_cache/`, `.mypy_cache/`, `.ruff_cache/`) are excluded from patches and ignored for `READ_MODE_CHANGES` and `SCOPE_VIOLATION`.
- `agw apply RUN TASK` applies the task's patch to your working tree (`git apply`, falling back to `git apply --3way`) and does not commit. It prints `(1 file)` or `(N files)`.
- Run state lives in `<git common dir>/agw/runs/<run_id>/`, inside `.git`, so it never shows up in `git status`.
- A quota error stops new tasks from starting (they become `skipped`); an auth error aborts the run with exit code 3.
- agw retries transient agy errors once on its own. The first attempt's events are kept as `events.1.ndjson`, and tool calls and usage from both attempts are merged for flags and totals. Git operations are retried only on "Unable to create '...lock'" errors; `git apply` is never retried. Refined retries are driven by Claude, and `agw` enforces the `attempt` limit.

## The agw CLI

The plugin puts `agw` on the Bash tool's PATH while it is enabled. You can also run `bin/agw` directly.

| command | purpose |
|---|---|
| `agw --version` | print `agw 0.1.0` |
| `agw run [TASKS] [--model M] [--parallel N] [--progress] [--check]` | run a tasks file (`TASKS` is a path or `-` for stdin; default `-`) and print the compact summary. `--parallel` is 1-8. `--progress` prints one line per task start and finish on stderr. `--check` validates the tasks file and config and runs nothing. |
| `agw show [RUN [TASK] [--diff\|--log\|--brief\|--events\|--report]]` | with no arguments, list the 20 newest runs; with `RUN`, print its summary; with `RUN TASK`, print full task detail or one of the artifacts. `--log` prints the acceptance log, plus setup.log under `== setup ==` and the tail of agy stderr under `== agy stderr ==`, when present |
| `agw apply RUN TASK` | apply an edit task's patch to the working tree without committing |
| `agw clean [RUN] [--all] [--force]` | with no arguments, mark dead runs abandoned and remove stale worktrees; with `RUN` or `--all`, also remove the run's branches and records. Liveness is the pid plus the process start time; `--force` removes runs that look alive (and warns) |
| `agw doctor [--live]` | check python, git, agy, config, repo, worktree dir (including its 0700 ownership check) and the write-deny guardrail; `--live` also makes one real agy call. Exit 0 unless a check FAILs (then 3) |
| `agw config` | print the effective config with the source of each value |

`RUN` may be the literal `last`, meaning the newest run in this repository. `agw run` must be started from inside the git repository.

Exit codes of `agw run`:

| exit | meaning |
|---|---|
| 0 | every task `ok`, and no warn-severity flag on any task or on the run |
| 1 | at least one task not `ok`, or at least one warn flag |
| 2 | usage error: invalid arguments, invalid tasks file, invalid config, or `attempt` over the limit |
| 3 | environment error: not a git repo, no commits, agy not found, Python too old, or an agy auth failure |
| 130 | interrupted (SIGINT/SIGTERM). Running workers are stopped and a summary is still printed |

`agw doctor` exits 0 if no check FAILs, otherwise 3.

### Reading the summary

Each task prints `[status] id mode "title" duration attempt a/max`, followed by the diff size and branch, the acceptance result, the commands the worker ran, any `flags:` and the worker's report. Statuses are `ok`, `partial` (no check failed, but the worker reported open items: see its `report:`, `concerns:` and `blocked:` lines), `failed`, `error`, `timeout` and `skipped`. Flags to look at first:

| flag | meaning |
|---|---|
| `OUT_OF_SCOPE_WRITE` | a file tool wrote outside the task's worktree |
| `SUSPICIOUS_COMMAND` | a shell command that looks like a git state change or a write outside the worktree |
| `MAIN_TREE_CHANGED` | tracked or untracked, non-ignored files of your main tree changed during the run (may have been you or Claude). Ignored files such as `.env` or `node_modules`, and changes inside dirty submodules, are not detected |
| `BRANCH_SWITCHED` | the worker switched branches in its worktree; review the diff before applying |
| `READ_MODE_CHANGES` | a read worker changed files; the changes were discarded |
| `SCOPE_VIOLATION` | an edit touched a path outside the task's `scope` |
| `REPORT_MISMATCH`, `NO_REPORT` | the worker's report is wrong or missing; rely on the diff and acceptance results |
| `BLOCKED_ACTIONS` | the worker reported actions it could not perform |
| `OVERLAP` | two edit tasks changed the same path; expect conflicts on apply |

Informational flags: `NO_CHANGES`, `LARGE_DIFF`, `DELETED_FILES`, `DIRTY_BASE`, `DENY_RULE_DROPPED`, and `NO_ACCEPT` (an edit task with no acceptance commands: "edit not verified by any acceptance command; review the diff").

## Tasks file

`agw run` reads UTF-8 JSON. Every validation error is reported at once as `<json path>: <message>`, and unknown keys are errors.

Top-level keys: `tasks` (required, 1 to 20 items), `version` (optional, must be `1`), `base` (git ref to start from, default `HEAD`), `snapshot_dirty` (default `false`; if true, workers start from a snapshot of uncommitted changes to tracked files, never untracked files; requires `base` `HEAD`; if `git stash create` fails the run exits 2 instead of silently falling back to `HEAD`) `context` (shared paragraphs prepended to every task) and `timeout_seconds` (default for tasks that set none). `max_parallel` is not a tasks-file key: use `--parallel` or config.

Task fields:

| field | type | notes |
|---|---|---|
| `id` | string | required; unique; matches `^[a-z0-9][a-z0-9-]{0,39}$` |
| `goal` | string | required; the outcome, in 1-2 sentences |
| `mode` | `"read"` or `"edit"` | default `"read"` |
| `title` | string | up to 80 characters |
| `context` | list of strings | facts the worker cannot cheaply discover |
| `files` | list of strings | files to read first |
| `steps` | list of strings | ordered, concrete actions |
| `scope` | list of strings | edit mode: globs the worker may change; empty means unrestricted |
| `constraints` | list of strings | must / must-not rules |
| `accept` | list of strings | shell commands that must exit 0, run in the worktree. Absent: edit tasks use the config `accept`, read tasks use none. `[]` means none. |
| `report` | string | what `findings` must cover |
| `engine` | `"agy"` or `"codex"` | default: config `engine` |
| `tier` | `"light"`, `"standard"`, `"heavy"`, `"max"` | how hard the task is; picks the model and effort (`agw tiers`) |
| `effort` | `low` to `ultra` | overrides the tier's effort; agy stops at `xhigh` |
| `model` | string | overrides `--model`, the tier and the config model |
| `timeout_seconds` | integer | 60-7200 |
| `attempt` | integer | default 1; must be at most `1 + retry_limit` |

Example:

```bash
agw run - <<'AGW_TASKS'
{
  "context": ["Python 3.12 project. Tests: python -m pytest -q"],
  "tasks": [
    {
      "id": "add-retry",
      "mode": "edit",
      "title": "Retry GETs in http client",
      "goal": "HttpClient.get retries up to 3 times with backoff on 5xx responses and connection errors.",
      "files": ["src/net/http.py", "tests/test_http.py"],
      "steps": [
        "In src/net/http.py add method _with_retry(self, fn) that calls fn up to 3 times, sleeping 0.5s then 1s between attempts, retrying only on requests.ConnectionError or a response with status >= 500.",
        "Make HttpClient.get call its request through _with_retry.",
        "In tests/test_http.py add tests: success on first try, success on third try, failure after 3 tries. Patch time.sleep."
      ],
      "scope": ["src/net/http.py", "tests/test_http.py"],
      "constraints": ["No new dependencies.", "Keep HttpClient's public signatures unchanged."],
      "accept": ["python -m pytest -q tests/test_http.py"]
    },
    {
      "id": "map-auth",
      "goal": "Explain how an incoming request is authenticated, from middleware to the loaded user object.",
      "report": "Entry points with file:line, token validation steps, where the user is loaded, any caching."
    }
  ]
}
AGW_TASKS
```

Tasks in one run execute in parallel, so they must be independent. Put dependent work in a later run.

## Watching and steering workers (fork addition)

Workers are visible while they run, and you can change course without waiting for the summary.

| command | what it does |
|---|---|
| `agw ps [--all]` | one row per worker: state, idle time, what it is doing now. `--line` prints one compact line for a status bar (empty when idle) |
| `agw watch [RUN [TASK]] [--once]` | follow the live feed in plain text (tool calls, command results, what the worker says). Follows until every watched task finishes |
| `agw dash [RUN [TASK]]` | full-screen curses view: tasks on the left, the selected worker's feed on the right. `s` redirect, `x` stop, PgUp/PgDn scroll, `q` quit |
| `agw say RUN TASK MESSAGE...` | redirect a running worker (see below) |
| `agw stop RUN TASK` | stop one worker; the rest of the run continues |

How a redirect works (verified against agy 1.5.24): a message sent to a worker that is mid-turn is queued by agy and only applied after the turn ends, so agw does not rely on that. `agw say` writes to the task's `inbox.ndjson`; the runner sees it within about 0.2 s, stops the worker's process group (a command it was running is killed), keeps the interrupted segment as `events.sN.ndjson`, and starts agy again with `--conversation <id>` and your message, so the worker keeps everything it had learned. At most 5 redirects per task. The task result carries the info flag `STEERED`: the diff may no longer match the original brief, so read it.

The app (below) shows the same things in a window. Inside Claude Code: `/ag-workers:watch` prints the current state; `! agw watch last` streams the feed into the session; the delegate skill tells you the commands as soon as a run starts and can follow a run with the Monitor tool.

## Two or more Google accounts (fork addition)

Workers can be routed across several Antigravity logins, so when one account's quota runs out the task moves to another.

```toml
# ~/.config/agw/config.toml
quota_floor = 5            # skip an account with less than this % left (5h or weekly window)
usage_ttl_seconds = 60

[accounts.main]            # your normal login, no isolation
[accounts.b]
home = "~/.agy-accounts/b" # an isolated login, created by `agw accounts login b`
```

- `agw accounts` shows every account's five-hour and weekly remaining, when they reset, and which one gets the next task. `agw accounts login NAME` signs an isolated account in (interactive: agy prints a URL, you sign in in a browser). `agw accounts reset [NAME]` clears "exhausted" marks.
- **Routing rule** (per task, per model family): read `agy usage` for each account, ignore accounts that are signed out, marked exhausted or below the floor, take the one with the most headroom (the lower of the five-hour and weekly numbers). Accounts within 10 points of the best are tied, and the tie goes to the sooner weekly reset so quota is used before it is lost. If every account is below the floor the fullest one is still used.
- **Failover:** if a worker hits a quota error, that account is remembered as exhausted until its window resets (kept in `~/.cache/agw/accounts.json`), and the task restarts on the next best account from its original brief plus any redirects. A conversation belongs to one account, so it cannot be resumed on another. The summary shows `via <account>`; the task directory keeps `account.log` and the abandoned `events.qN.ndjson`.
- **Isolation:** `bin/agw-isolate` runs agy with its own `HOME`, its own D-Bus session and its own private keyring under the account's folder (agy keeps its login in the desktop keyring, not in `HOME`, so a different `HOME` alone does not separate accounts; this was verified). Your main login is invisible there and a login there never touches it. git, docker and caches still use your real ones. Needs `dbus-run-session`, `gnome-keyring-daemon` and bash.
- **What agw never does:** it only launches the official `agy`, never reads or copies a credential or token, and never talks to a Google API. You sign each account in yourself. Whether Google's terms allow rotating between accounts to extend usage is your call to make; agw does not hide anything from Google.

## The app (fork addition)

Type `agw` in a terminal (or `agw ui`) and the app opens in its own window: a local server on `http://127.0.0.1:7777` plus a Chromium `--app` window (your default browser if there is none). `agw ui --install` adds it to the Linux app menu.

- **Sessions:** one section per Claude Code session, Codex session, terminal or app, with Gemini and Codex agents side by side.
- **Agent:** live activity, result, diff, brief and logs; redirect, stop, apply (never commits) and clean up.
- **Usage:** five-hour and weekly quota for every Google account and Codex, and tokens by model.
- **New agent:** project, engine, difficulty, read or edit, and a goal.

Projects appear once they have had a run with this version, or when you open `agw` inside them or add them in the app. `agw clean` removes a run's files and branches; a bounded copy (activity, report, diff) stays visible as history in `~/.local/state/agw`.

`agw ui --stop` stops the server, `--no-open` only starts it, `--port` changes the port, `--foreground` runs it in the terminal.

**Security.** The app can start agents and change your working tree, so: it listens on 127.0.0.1 only and checks the `Host` and `Origin` headers; every API call needs a secret token kept in a 0600 file; the window URL carries a single-use ticket, not the token; the page loads nothing from the internet and renders agent output as text only. The page cannot pass shell commands: a project's own `setup` and `accept` still run, as on the command line. Anyone who can run programs as your user already has that token.

## Codex workers (fork addition)

A task can run on the official Codex CLI (`codex exec`) instead of agy: `"engine": "codex"`, `agw run --engine codex`, or `engine = "codex"` in the config. Verified against codex-cli 0.174.0; sign in with `codex login` first. Worktrees, scope checks, acceptance commands, `ps`/`watch`/`dash`/`say`/`stop`, `show` and `apply` work the same.

- **Sandbox.** Unlike agy workers, Codex workers run inside Codex's OS sandbox: read tasks read-only, edit tasks may write their worktree and a private `TMPDIR`, with no network unless `codex_network = true`. agw never passes a `--dangerously-*` flag to Codex. `setup` and `accept` commands still run unsandboxed.
- **Quota.** `agw accounts` shows the ChatGPT plan's windows (read through `codex app-server`). There is one Codex login, so no failover; a quota or login error stops further Codex tasks and leaves Gemini tasks running. Engines are never swapped automatically.
- **Redirect** stops the process and resumes the same thread with your message.
- `agw doctor --live` makes one small real call to each engine.

### Tiers

| tier | agy | codex (model / effort) |
|---|---|---|
| `light` | `gemini-4-hydrogen-low` | `gpt-6-luna` / low |
| `standard` | `gemini-4-hydrogen-medium` | `gpt-6.2-sol` / medium |
| `heavy` | `gemini-4-hydrogen-high` | `gpt-6.2-sol` / high |
| `max` | `gemini-4-hydrogen-xhigh` | `gpt-6.2-astra` / high |

Override single entries with `[tiers.agy]` / `[tiers.codex]` (`"model"`, or for Codex `"model@effort"`). Model order of precedence: task `model`, `--model` (default engine only), tier, configured default.

### Codex as the planner

Codex can also drive agw, with the skill and rule in `user-setup/codex/`. agw needs network, so Codex has to run it outside its sandbox and asks you to approve; inside the sandbox `agw run` and `agw accounts` exit 3 and say so.

## Configuration

Config is merged in this order, and later wins (lists are replaced, not merged):

1. built-in defaults
2. the user file: `$AGW_CONFIG` if set; otherwise on Windows `%APPDATA%\agw\config.toml`; otherwise `$XDG_CONFIG_HOME/agw/config.toml`; otherwise `~/.config/agw/config.toml`
3. the project file `<repo root>/.agw.toml`
4. CLI overrides (`--parallel`, `--engine`; `--model` applies to tasks of the default engine)

A missing file is fine. The environment variable `AGW_AGY`, if set, replaces `agy_path`. Unknown keys or wrong types are errors (exit 2). Run `agw config` to see the effective values and where each came from.

| key | type | default | rules |
|---|---|---|---|
| `model` | string | `"gemini-4-hydrogen-high"` | non-empty |
| `max_parallel` | int | `3` | 1-8 |
| `timeout_seconds` | int | `1200` | 60-7200; per worker (`--print-timeout`) |
| `sandbox` | bool | `false` | passes `--sandbox` when true; see the safety model |
| `retry_limit` | int | `2` | 0-5; refined retries allowed after the first attempt |
| `accept` | list of strings | `[]` | default acceptance commands for edit tasks without `accept` |
| `accept_timeout_seconds` | int | `600` | 10-7200; per acceptance command |
| `setup` | list of strings | `[]` | shell commands run in each new worktree before the worker starts |
| `link` | list of strings | `[]` | paths in the main checkout (`.venv`, `node_modules`, model weights) symlinked into each worktree before `setup`. They are shared, not copied: a worker that writes there changes your checkout |
| `deny_write` | list of strings | `["~/.ssh", "~/.gnupg", "~/.aws"]` | extra paths that file tools may not write (`~` expanded; relative paths resolve against the directory of the config file that set them); added to the built-in deny of the main root and your other checkouts |
| `accounts` | tables | `{}` | `[accounts.NAME]` with optional `home`; at least two enable routing |
| `quota_floor` | int | `5` | 0-50 |
| `usage_ttl_seconds` | int | `60` | 0-3600 |
| `engine` | string | `"agy"` | `agy` or `codex` |
| `codex_path` | string or list of strings | `"codex"` | executable, or argv prefix |
| `codex_model` | string | `""` | `""` means Codex's own configured model |
| `codex_effort` | string | `""` | empty, or `low` to `ultra` |
| `codex_network` | bool | `false` | network inside the Codex edit sandbox |
| `tiers` | tables | `{}` | `[tiers.agy]` / `[tiers.codex]` overrides |
| `agy_path` | string or list of strings | `"agy"` | executable, or argv prefix |
| `worktree_dir` | string | `""` | `""` means `$XDG_CACHE_HOME/agw/worktrees`, else `~/.cache/agw/worktrees` (Windows: `<system temp dir>/agw-<user>`); `~` expanded; a relative path resolves against the directory of the config file that set it. Created with mode 0700 and checked (see the safety model) |

Setup and acceptance commands run through the shell in the worktree and get the extra environment variables `AGW_MAIN_ROOT`, `AGW_WORKTREE`, `AGW_RUN_ID` and `AGW_TASK_ID`.

User config, `~/.config/agw/config.toml`:

```toml
model = "gemini-4-hydrogen-high"
max_parallel = 3
timeout_seconds = 1200
retry_limit = 2
```

Project config, `.agw.toml` (Node project):

```toml
accept = ["npm test --silent"]
setup = ["ln -s \"$AGW_MAIN_ROOT/node_modules\" node_modules"]
```

## Cost notes

How it saves money: Claude spends tokens on planning one structured task file, reading one compact summary and checking the risky parts. Gemini workers spend the tokens on the bulk reading, editing and test-running. Several things keep Claude's side small:

- Always-on cost: Claude Code reports ~84 tokens always-on for this plugin (`claude plugin details ag-workers`, an estimate). The Claude Code docs, however, say a skill with `disable-model-invocation: true` has its "description not in context", so the real figure may be lower; this README does not claim more than the reported estimate. The skill body (~2.5k tokens, as reported) loads only when you invoke `/ag-workers:delegate`, and there is no MCP server whose tool definitions would sit in every session.
- One Bash call starts a run, and one compact summary comes back. Details (`agw show`) are read only when needed.
- Claude writes structured fields and `agw` renders the full brief, so Claude writes less.
- Acceptance commands run inside `agw`, so Claude does not spend turns running them.

Where it costs: each worker uses roughly 15-50k Gemini input tokens even for tiny tasks, because of agy's own system prompt overhead. That matters for quota planning, and it is why tiny changes are better done by Claude directly.

## Troubleshooting

- **`agy not found`**: install the Antigravity CLI, make sure `agy` is on PATH (or set `agy_path`), and run `agy` once to log in. Check with `agw doctor`.
- **Auth failure (exit 3)**: run `agy` and log in again, then rerun.
- **Quota or rate limit**: the failing task is an error and the unstarted tasks are `skipped`. Wait, then rerun the affected tasks. The quota and auth error shapes are matched heuristically because they could not be triggered during testing.
- **Timeouts**: split the task, or set a larger `timeout_seconds` on the task or in config. Edit changes from a timed-out worker are still committed to its branch for inspection.
- **Missing dependencies in worktrees** (`node_modules`, `.venv`, and so on): worktrees contain only tracked files, so acceptance commands fail with "command not found" or import errors. List them in `link`, or use `setup` in config to install them, for example the `.agw.toml` shown above, or have acceptance commands use the main tree's tools through `$AGW_MAIN_ROOT`, e.g. `"$AGW_MAIN_ROOT/.venv/bin/python" -m pytest -q tests/test_x.py`.
- **Worker does not see my uncommitted edits**: workers start from the base commit. Commit first, or set `"snapshot_dirty": true` in the tasks file (tracked files only).
- **`agw run` exits 2, or `agw doctor` fails the `worktree_dir` check**: the directory must be a real directory owned by you with mode 0700 (no group or other bits, not a symlink). Fix the permissions or choose another `worktree_dir`.
- **Stale worktrees or branches**: `agw clean` removes worktrees of dead runs; `agw clean <run>` or `agw clean --all` also removes branches `agw/<run>/*` and run records. A run that looks alive but is stuck can be removed with `--force`.
- **Invalid model**: agy reports `invalid model selection`; set a valid `model` (list them with `agy models`).
- **Config or tasks errors (exit 2)**: every error is listed, one per line.

## Development

```bash
python3 -m venv .venv && .venv/bin/python -m pip install 'pytest>=8'
.venv/bin/python -m pytest -q
```

The suite uses a fake `agy` (`tests/fake_agy/fake_agy.py`) that replays recorded fixtures, so no real `agy`, network or account is needed, and it never touches your real config.

An opt-in end-to-end test uses the real `agy` on a throwaway repository (it uses your quota; `AGW_LIVE_MODEL` selects the model, default `gemini-4-hydrogen-low`):

```bash
AGW_LIVE=1 .venv/bin/python -m pytest -q -m live tests/test_live_e2e.py
```

Validate the plugin and inspect it:

```bash
claude plugin validate .
claude --plugin-dir . plugin details ag-workers
```

Design documents are in `docs/superpowers/specs/` and the verified behaviour of `agy` is in `docs/research/agy-cli-findings.md`.

## License

MIT. See [LICENSE](LICENSE).
