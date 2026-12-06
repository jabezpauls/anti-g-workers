# Personal setup (fork)

Everything outside this repo that makes agw work the way the fork's owner uses it.

## Install, once
```bash
claude plugin marketplace add /path/to/this/checkout
claude plugin install ag-workers@ag-workers
ln -sf /path/to/this/checkout/bin/agw ~/.local/bin/agw            # so `agw` works in any shell, not only Claude's
mkdir -p ~/.claude/skills && cp -r user-setup/skills/agy-workers ~/.claude/skills/
mkdir -p ~/.config/agw && cp user-setup/config.example.toml ~/.config/agw/config.toml
cat user-setup/CLAUDE.md.snippet >> ~/.claude/CLAUDE.md           # then edit the paths if needed
agw accounts login b                                              # second Google account, interactive
agw doctor --live
```
Then run `/reload-plugins` in any Claude Code session that was already open.

## Files
| file | what it is |
|---|---|
| `skills/agy-workers/SKILL.md` | user-level skill: auto-loads when delegating to agy; forbids raw `agy -p`, points at the plugin's delegate skill |
| `CLAUDE.md.snippet` | the matching rule for the global CLAUDE.md |
| `config.example.toml` | model, parallelism, quota floor and the two accounts |

## Commands
Run these inside the repository the work is in; runs are stored per repository.

| command | what it does |
|---|---|
| `/ag-workers:delegate <task>` | start a run (or just say "delegate this to agy") |
| `/ag-workers:watch` | show what workers are doing now |
| `agw dash` | full-screen view; up/down select, `s` redirect, `x` stop, `q` quit |
| `agw watch [run] [task]` | plain live feed (`--once` prints history) |
| `agw ps [--line]` | one row per worker; `--line` for a status bar |
| `agw say <run> <task> "..."` | interrupt a worker and resume it with your message |
| `agw stop <run> <task>` | stop one worker |
| `agw accounts [--fresh]` | quota of both logins and which gets the next task |
| `agw accounts login b` | sign the second account in |
| `agw show last [task] [--diff\|--log\|--events]` | results |
| `agw apply last <task>` | apply an edit task's patch (never commits) |
| `agw clean last` | remove a finished run's branches and records |
| `agw doctor [--live]` | check the setup |

A worker started with a plain `agy -p ...` is invisible to all of this; always start work with `agw run`.
