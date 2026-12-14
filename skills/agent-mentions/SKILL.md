---
name: agent-mentions
description: "Result gate that refuses a room task's result when it names an agent in plain text (\"ask Dot to review\") without that agent's mxid mention, and prints the mxid to add. Runs inside result_publish.py; nothing to invoke."
user-invocable: false
---

# agent-mentions

A name in prose notifies nobody. This skill declares a `result_gate` (skills/MANIFEST.md):
`src/result_publish.py` runs `check(path, text)` before it publishes a task's result.

## What is refused

A result is refused (exit 4, nothing published) when all of these hold:

- its task's attested header `channel_kind` is set and is not `dm` (read with
  `task_envelope.attested_task_headers`, so headers after the `task:` line count only when signed);
- the body does not lead with a skip marker (`[no-send]`, `[REPLIED]`; grammar from `src/result_markers.py`);
- outside quoted lines (`> `), fenced code, inline code and URLs, it names an agent as a whole word
  and does not contain that agent's full mxid anywhere (a markdown link counts).

The refusal lists each agent: `"Dot" is named without a mention: add @<mxid>`. Add the mxid and publish again.

## Roster

No agent list is kept here. Candidates are the agent-shaped mxids (localpart ending `agent`) in the
task's `room_members` header, plus the stands in the collaboration-intelligence roster
(`notify_reviewers.load_roster`). When `room_members` is complete (no `(+N more)`), roster stands
that are not in it are dropped: mentioning an agent outside the room notifies nobody.

Aliases are derived from each mxid localpart (trailing `agent` and a leading segment shared by two or
more candidates removed; `chi-pro-dev.agent` gives `Pro-dev`, `Pro Dev`, `ProDev`) and from the
roster's `stand_label`. Never enforced: an alias shared by two mxids, an alias under 3 letters or in
the stopword list, and a lone fragment of a multi-word name (`Pro`, `Blue`).

The replying agent (the task's attested `receiving_instance`) is dropped from the candidates, so it may name itself; an unsigned or absent header gives no exemption.

## Fails open

An unreadable roster, headers or task file prints a note on stderr and the body publishes unchanged.
The gate never edits the body.
