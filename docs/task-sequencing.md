# Task dependency planning

The optional [`task-sequencing` skill](../skills/task-sequencing/SKILL.md) computes
which tasks can run next from a dependency graph and a supplied outcome snapshot.
It is a read-only planning tool. It does not execute or submit tasks, maintain a
checkpoint, poll another agent, or change the live watcher's priority/FIFO policy.

## Plan and outcomes

Create a version-1 JSON plan, with tasks in the preferred order among independent
tasks. IDs must match `[A-Za-z0-9][A-Za-z0-9_.-]{0,127}` and be unique. Each
`depends_on` list names prerequisites from the same plan; omitted means none.

```json
{
  "version": 1,
  "tasks": [
    {"id": "research"},
    {"id": "draft", "depends_on": ["research"]},
    {"id": "review", "depends_on": ["draft"]}
  ]
}
```

An optional outcomes file maps IDs to `pending`, `running`, `completed`, `failed`
or `cancelled`. Omitted tasks are pending. Only `completed` satisfies a dependency.
For example, `{"research":"completed"}` makes `draft` ready. A task reported
running or completed must have all direct prerequisites reported completed; an
inconsistent snapshot is refused. Cancelled work does not count as successful.

```bash
python3 skills/task-sequencing/scripts/sequence.py plan.json --outcomes outcomes.json
```

Without `--outcomes`, the first frontier is returned. After the execution surface
confirms outcomes, supply a refreshed snapshot and replan. Supplied outcomes are
trusted observations, not verified execution or authorization. Before dispatch,
the agent still applies the execution surface's own acceptance, authority and
completion checks. Changing a plan or snapshot can change the answer; this tool
does not fence concurrent execution or certify that a task was completed.

## Preview failed-task retries

Pass `--retry TASK_ID` once for each failed task you want to reconsider:

```bash
python3 skills/task-sequencing/scripts/sequence.py plan.json --outcomes outcomes.json \
  --retry research --retry draft
```

Each selected ID must be unique and explicitly marked `failed` in the outcomes
file. The planner treats selected tasks as pending for this result and retains
the other supplied states. If both `research` and its dependent `draft` failed,
the preview puts `research` in `ready` and `draft` in `blocked`, waiting for
`research` to complete. Unselected failures and cancellations still block
their dependents.

The preview leaves the input files untouched. After the execution surface
confirms a retry outcome, use the updated observations for the next plan.
Use the same command without retry flags to see the observed failures.

## Plan selected deliverables

Use `--target TASK_ID` when advancing only part of a shared plan. For example,
if the plan also has an independent `file-expenses` task, targeting `review`
keeps the research, draft and review steps together and excludes `file-expenses`.

```bash
python3 skills/task-sequencing/scripts/sequence.py plan.json --outcomes outcomes.json --target review
```

Repeat `--target` to include several deliverables and their transitive
prerequisites. Each shared prerequisite appears once. Every result field,
including `order` and `waves`, describes only the selected tasks and their
prerequisites. Ties still follow plan declaration order. Outcome states and
blockers keep their usual meanings. Omit the option to plan the whole graph.

Each target must name a distinct task in the plan. The entire plan and outcome
snapshot must be valid, including branches outside the selection. Exit 2 with
empty stdout means correct the indicated target or input before replanning.

Combine `--target` and `--retry` to preview retries within the selected work.
Each retry ID must name a selected task or one of its transitive prerequisites.
A retry request outside that set exits 2 with empty stdout.

## Result contract

Stdout is one JSON object with:

- `ready`, `running`, `completed`, `failed`, `cancelled`: task ID lists in plan
  declaration order. `ready` contains pending tasks whose prerequisites completed.
- `blocked`: pending tasks with unfinished prerequisites. Each entry has `id`,
  `waiting_for` (direct unfinished dependencies, in their declared order) and
  `blocked_by` (failed/cancelled ancestors, including transitive ones, in plan order).
  An empty `blocked_by` means the task is waiting, not blocked by terminal failure.
- `order`: a deterministic topological order for the tasks included in the result.
- `waves`: dependency stages for those tasks, ignoring current outcomes;
  declaration order breaks ties inside each stage. These are not dispatch batches
  or a resource/concurrency limit.
- `version`: result contract version, currently `1`.
- `retry_requested`: selected failed task IDs in declaration order. This field
  appears only in retry previews. Find those IDs in `ready` or `blocked`.

Unknown fields, missing required fields, wrong types, duplicate JSON keys or IDs,
repeated/unknown/self dependencies, cycles, unknown outcome IDs/states and
inconsistent running/completed states are rejected before any result is printed.
Unknown, duplicate or nonfailed retry selections are rejected the same way.
The limits are 1,000 tasks, 10,000 dependency edges, and 1 MiB per input file.
Graph ordering is iterative; JSON parser nesting limits depend on the interpreter.
Malformed/unreadable input exits `2`, with a diagnostic on stderr and empty stdout.
A valid plan exits `0`, including when all work is blocked or complete.

The tool reads only the specified files and writes no files or runtime state.
Worst case, an invalid or outdated snapshot prevents useful planning; correct the
named field or obtain fresh outcomes and retry. Removing the optional skill does
not affect core task execution, and there is no state migration or service restart.
