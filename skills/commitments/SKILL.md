---
name: commitments
description: "Record the owner's deferred asks (\"when it's live, share it with them\", \"once merged, tell me\", \"after she replies, send the doc\") as Commitments rows, and keep them until done. Use on any owner message that asks for something to happen later, and every loop pass to fire due rows."
user-invocable: true
---

# commitments

An owner's ask that waits on something (a merge, a deploy, a time, someone's reply, any check)
is a commitment. Record it in the same turn, from the task that carried it:

```bash
python3 skills/commitments/scripts/commitments.py add --asked-by <owner id> \
  --quote "<his exact words>" --link <message permalink> --holder <agent id that will do it> \
  --trigger <spec> --do "<the action>" --from <task id> [--deadline <ISO with offset>] \
  [--summary "<one line the agents room may read>"]
```

It prints the id (`cm-xxxxxxxx`). Triggers are structured specs, never words to interpret:

| spec | fires when |
| --- | --- |
| `pr:OWNER/REPO#N:merged` | the PR is merged (`gh pr view`) |
| `pr:OWNER/REPO#N:deployed[:WORKFLOW]` | merged, and a run of WORKFLOW (default: a workflow whose name has "deploy") on the merge commit concluded success |
| `time:<ISO with offset>` | that time has passed |
| `reply:<room>/<@person>` | that person posted in the room after the row was made |
| `reply:<room>/<$event>` | a message replying in or threaded on that event came after it |
| `check:file_exists <workspace-relative path>` | that file exists under the workspace |

`check:` takes only this registered read-only predicate, with a validated argument; anything else is
refused at `add`. No trigger runs a shell command. Network checks (a URL's status) wait for a
destination policy, so none is registered.

## Every loop pass

The proactive loop runs this in its step 2. Pool workers have no per-pass loop of their own (they
are task-driven); the core's pass covers every row this host recorded, whoever holds it.

```bash
python3 skills/commitments/scripts/commitments.py due
```

It checks each open trigger, marks fired rows due, mentions each due row's holder once in the
commitments room, tells the owner once (`scripts/ask-owner.py`) about a row past its deadline,
each send claimed first under the cache lock so overlapping passes send once, and a pass that died
mid-send is never repeated (closed as uncertain after 15 minutes and reported),
files rows held while the room was unreachable, and prints each due row as
`id<TAB>holder<TAB>action`. A due row you hold: do the action, then

```bash
python3 skills/commitments/scripts/commitments.py done <id>
python3 skills/commitments/scripts/commitments.py drop <id> --reason "<why>"   # the owner called it off
python3 skills/commitments/scripts/commitments.py list [--holder <agent id>] [--all]
```

## Where the rows live

`<workspace>/state/commitments.json` is the local cache and its only writer is
`scripts/commitments_store.py` (locked, staged and renamed whole). Each change is also filed as a
row of the "Commitments" database in the owner's agents room: the room the installed
pending-questions store uses, through its room client. While that room is unreachable the change is
held in the cache and `due` files it later. Rows are evaluated by the host that recorded them.

A row keeps its source's audience. The room gets the quote, link, action and trigger only when the
ask was made in that room, read only from the `--from` task file's own headers (`source_room_id`,
else `channel_id`); no flag can set it, and an unresolvable origin is private. From anywhere else, such
as the owner's DM, the room row carries only the id, holder, trigger kind, status, deadline and the
`--summary` you wrote to be shared; without `--summary` it stays local. Holder and owner messages
for such a row use the summary too.

## The intake gate

The skill declares a `result_gate` (`scripts/commitments_gate.py`). `src/result_publish.py` refuses
(exit 4) a result for an owner's message (a `task-*` result whose task is `access_tier: owner` or
has none, not cron, not a card click or event playbook) unless its `commitment: <id>` lines name
exactly the rows recorded `--from` that task, or it says `commitment: none` and the task recorded none. It reads no
intent from the words: you judge whether the message defers anything, and the gate only checks
that the judgement was written. The marker lines are removed before the body is delivered. Remove
the skill and results publish as before.
