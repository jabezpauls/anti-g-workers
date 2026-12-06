---
name: watch
description: Show what the running Gemini workers are doing right now and how to watch, redirect or stop them. Only runs when invoked as /ag-workers:watch.
disable-model-invocation: true
argument-hint: "[run] [task]"
allowed-tools: Bash(agw ps *) Bash(agw ps) Bash(agw watch *) Bash(agw say *) Bash(agw stop *)
---

# Watch the workers (agw)

1. Run `agw ps --all`. If nothing is running it shows the newest run; say so.
2. Print, for each worker: task id, state, idle time and what it is doing now.
3. If $ARGUMENTS names a run and task, also run `agw watch <run> <task> --once` and summarise the last 15 lines.
4. Remind the user of the controls, using the real run id from step 1:
   - `agw dash` (separate terminal): live feed per worker, `s` to redirect, `x` to stop.
   - `agw say <run> <task> "<new instruction>"`: interrupt that worker and resume it with the message.
   - `agw stop <run> <task>`: stop one worker.
Only run `agw say` or `agw stop` when the user explicitly asks to redirect or stop a worker, and pass their words as the message.
