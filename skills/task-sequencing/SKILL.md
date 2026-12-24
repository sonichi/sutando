---
name: task-sequencing
description: Plan work with task dependencies, identify runnable tasks from supplied outcomes, and explain failed or waiting prerequisites. Use when a multi-step task needs ordered or parallel stages. It plans work without executing or submitting tasks.
---

# Task sequencing

Use the [plan and outcome contract](../../docs/task-sequencing.md) to describe dependencies.
Then run:

```bash
python3 skills/task-sequencing/scripts/sequence.py plan.json --outcomes outcomes.json
```

Without an outcome file every task is pending. Read `ready` as the current runnable
frontier. Independent ready tasks can be delegated together. After the actual
execution surface confirms new outcomes, supply that updated snapshot and replan.
`blocked[].waiting_for` names direct unfinished prerequisites; `blocked_by` names
failed or cancelled prerequisites, including transitive ones.

Use repeatable `--retry TASK_ID` flags to preview explicitly failed tasks as
pending. Check `retry_requested` against `ready` and `blocked`. After an actual
retry completes, refresh the observed outcomes before planning dependent work.

For selected deliverables, repeat `--target TASK_ID` for each one. Read `ready`
for those targets and their prerequisites.

Keep the existing task execution surface's authority, acceptance and completion
checks. This tool trusts the supplied observations, grants no authority, does not
write a checkpoint, and does not make the live watcher enforce dependencies.
Exit 2 means fix the named plan/input problem before using any task order; stdout
is empty on that path. Never treat a planning result as execution evidence.
