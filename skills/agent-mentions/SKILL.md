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
- outside quoted lines (`> `), fenced code, inline code and URLs, it names an agent in the room
  `room_members` as a whole word (a possessive such as "Dot's" counts), and the body lacks that
  agent's full mxid as a token. No phrase or intent detection: every untagged name is refused.

To name an agent without notifying it, write `~Name` (a tilde directly before the name, `~Dot's`
included); that mention is not counted, and the `~` is removed from the published text (only the one
the check reads as an opt-out: not `~~Name~~`, not one in code, a quote or a URL, not before another word). The mxid counts as a token: not inside a quoted line or code,
and not as a prefix of a longer localpart or server name; trailing `.` or `,` and markdown link text
or target are fine.

The refusal lists each agent: `"Dot" is named without a mention: add @<mxid>, or write ~Dot if it
should not notify`.

## Rollout

Off by default. The manifest `config` value `AGENT_MENTIONS_ROOMS` is a space-separated list of room ids
(the task's `channel_id` or `source_room_id`); only a listed room is checked, and empty means no room
(no refusal, no advisory). Turning it on for a room is the owner's call: set the manifest value to
the room id, e.g. `"AGENT_MENTIONS_ROOMS": "!room:example.invalid"`.

## Roster

No agent list is kept here. The agents checked are the task's `room_agent_members` header (every agent
member of the room, untruncated, written by the gateway), else, when it is absent or unparseable, the
agent-shaped mxids (localpart ending `agent`) in `room_members`. Only a verified envelope's `room_agent_members` is trusted: on an unsigned task it is ignored, the visible `room_members` agents are checked and the partial-check note says so. An empty one means
the room has no agents: nothing is checked. The global collaboration-intelligence roster
(`notify_reviewers.load_roster`) never adds an agent: it only supplies `stand_label` aliases for agents
already in the room. When the fallback list is cut by `(+N more)` (or there is no list), every check
prints `agent-mentions: partial check: ...` on stderr, so a partial pass does not look complete.

Aliases are derived from each mxid localpart (trailing `agent` and a leading segment shared by two or
more candidates removed; `chi-pro-dev.agent` gives `Pro-dev`, `Pro Dev`, `ProDev`) and from the
roster's `stand_label`. Never enforced: an alias shared by two mxids, an alias under 3 letters or in
the stopword list, and a lone fragment of a multi-word name (`Pro`, `Blue`).

The replying agent (the task's attested `receiving_instance`) is dropped from the candidates, so it may name itself; an unsigned task (envelope not verified) or an absent header gives no exemption, and only the exact mxid matches (never a localpart or display name).

## Fails open

An unreadable roster, headers or task file prints a note on stderr and the body publishes unchanged.
The gate never edits the body.
