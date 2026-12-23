---
name: owner-ask-gate
description: "Result gate, off until OWNER_ASK_GATE=on: a result for the owner's DM must carry one `owner-ask:` line (none, card <id>, link, none-possible <reason>), so the owner is asked by a card or one link, never to type, forward or switch apps. Runs inside result_publish.py; nothing to invoke."
user-invocable: false
---

# owner-ask-gate

An agent's message to its owner should not hand the owner work: a line to type, a file to forward,
another app or room to go to, a "tell me when done", or several asks at once. Anything needed from
the owner arrives as a one-tap question card, recommendation first, or as one link, and the agent
detects completion itself. This skill declares a `result_gate` (skills/MANIFEST.md);
`src/result_publish.py` runs `check(path, text)` before it publishes a task's result.

## Design

Declarative. Whether a body asks the owner for manual work is a language judgment, the repo has no
model-judge helper for result gates, and prose matching is not an acceptable stand-in. So the gate
reads no prose: the author declares the answer on one line, and the gate checks the line exists.

## Off by default

The skill ships with every checkout, so the gate is off until a computer turns it on: set
`OWNER_ASK_GATE=on` in the checkout's `.env` or the environment. While it is off nothing is refused,
and a valid `owner-ask:` line is still removed from the delivered body, so agents can start writing it
first. Turn it on once that computer's agents write the line.

## What is refused

With the gate on: exit 4, nothing published, when the task is the owner's (`access_tier` owner or absent, attested
header `channel_kind: dm`, not cron, card click or playbook), the body does not lead with a skip
marker (`[no-send]`, `[REPLIED]`, `[deduped:]`), and it has not exactly one valid line:

- `owner-ask: none` nothing is asked of the owner (a report, answer or explanation)
- `owner-ask: card <question_id>` a question card was posted (`room.question.ask`)
- `owner-ask: link` one link, nothing to type; the agent detects completion itself
- `owner-ask: none-possible <reason>` neither works; the reason is logged, not refused

A proactive result (`proactive-*.txt`) that an agent publishes through `src/result_publish.py` is gated
the same way when it is addressed to the owner: no `.to-<channel>` tag, not `proactive-about-<task>`,
and no `[channel:]` or `[thread:]` line. The manifest asks for these with `"result_gate_results":
["task", "proactive"]`; a gate that does not list `proactive` never sees one. A script that publishes a
machine-written notice through the CLI passes `--machine-notice`, which skips proactive gates; scripts
that write the file directly never reach a gate.

A malformed or repeated `owner-ask:` line is refused. Valid lines are removed from every task's
published body, gated or not. Room replies to other people and agents are never gated.

## Config

Manifest `config`: `OWNER_ASK_GATE` (`off`; `on` enables; environment or `.env` wins) and `OWNER_ASK_ACCEPTED` (the accepted
kinds). Install with `bash skills/install.sh`; the engine finds the declaration on the next publish.

## Limits

Not covered: a message to the owner in a shared room, and a proactive result that names a destination,
a task or a thread. The gate checks that the author decided, not that the decision is true. A missing
task file or unreadable header publishes unchanged.
