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
- outside quoted lines (`> `), fenced code, inline code and URLs, it names an agent in the task's
  `room_members` as a whole word (a possessive such as "Dot's" counts), and the body lacks that
  agent's full mxid as a token. No phrase or intent detection: every untagged name is refused.

To name an agent without notifying it, write `~Name` (a tilde directly before the name, `~Dot's`
included); that mention is not counted. The mxid counts as a token: not inside a quoted line or code,
and not as a prefix of a longer localpart or server name; trailing `.` or `,` and markdown link text
or target are fine. A roster-only agent (the `room_members` list cut by `(+N more)` or absent) is
advisory only: a stderr note, and the result publishes.

The refusal lists each agent: `"Dot" is named without a mention: add @<mxid>, or write ~Dot if it
should not notify`.

## Rollout

Off by default. The manifest `config` value `AGENT_MENTIONS_ROOMS` is a space-separated list of room ids
(the task's `channel_id` or `source_room_id`); only a listed room is checked, and empty means no room
(no refusal, no advisory). Turning it on for a room is the owner's call: set the manifest value to
the room id, e.g. `"AGENT_MENTIONS_ROOMS": "!room:example.invalid"`.

## Roster

No agent list is kept here. Candidates are the agent-shaped mxids (localpart ending `agent`) in the
task's `room_members` header, plus the stands in the collaboration-intelligence roster
(`notify_reviewers.load_roster`). When `room_members` is complete (no `(+N more)`), roster stands
that are not in it are dropped: mentioning an agent outside the room notifies nobody.

Aliases are derived from each mxid localpart (trailing `agent` and a leading segment shared by two or
more candidates removed; `chi-pro-dev.agent` gives `Pro-dev`, `Pro Dev`, `ProDev`) and from the
roster's `stand_label`. Never enforced: an alias shared by two mxids, an alias under 3 letters or in
the stopword list, and a lone fragment of a multi-word name (`Pro`, `Blue`).

The replying agent (the task's attested `receiving_instance`) is dropped from the candidates, so it may name itself; an unsigned task (envelope not verified) or an absent header gives no exemption, and only the exact mxid matches (never a localpart or display name).

## Fails open

An unreadable roster, headers or task file prints a note on stderr and the body publishes unchanged.
The gate never edits the body.
