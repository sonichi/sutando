---
name: late-date-check
description: "One question before a late date goes out, off until a computer turns it on (LATE_DATE_CHECK=on). When an agent is about to tell its owner any time more than two hours from now, or to write to others that work is due then and name nothing it waits for, it is asked once: start it now, ask for it now, or keep the date. Sent again, changed or not, the text goes out. Runs inside the senders; use it directly only to read the week's counts (`late_date_gate.py report`)."
user-invocable: false
---

# late-date-check

Work that only an agent has to do takes minutes, yet agents often date it a day out. Then everybody
waits for the date. `skills/commitments` already asks for a reason when such a date is recorded; this
skill asks the same when one is written in a message.

## What it does

- **In a text for the owner it looks for** any time more than `LATE_DATE_MINUTES` (120) ahead,
  whatever the verb and whether or not a reason is named: a reason doesn't show that anybody asked for
  it sooner. These are results only the owner reads (his own DM's tasks, and proactive results that
  name no other room) and room messages to his DM. When that can't be told, the text counts as not his.
- **In any other text it looks for** "by", "due" or "no later than" with such a time, and stays silent
  when the same or the next sentence names what the work waits for, or the sentence has a word that
  reports history ("merged", "was", "promised").
- **In both it leaves out** quotes, code and links.
- **It asks once.** The first send is turned back with the question. The next send to the same place
  goes out, changed or not. Nothing is rewritten.
- **Any fault of its own lets the text go out.** A question is asked only after it is on record.

## Where it runs

- **Results:** as a `result_gate` (skills/MANIFEST.md), for task and proactive results. The question
  comes as the gate's refusal (exit 4); publish again.
- **Messages sent straight into a room** through the room tools (`room.message.send`): as a
  PreToolUse hook. Claude Code only; not tried with Codex.
- **Messages to the owner's DM from the command line** (`room_ops.py say` and `mention`): as a
  `message_gate` (skills/MANIFEST.md). Nothing is sent and the exit is 4; run the same command again. A
  text asked about here isn't asked about again through the room tools, or the other way round.
- **Any other sender** can call `late_date_gate.py ask --where <room or thread> < body`.

A script that publishes results by itself can't answer a question. Machine notices already pass
`--machine-notice`, which skips every gate; `room_ops.py` has the same flag. Look for others before turning this on.

## Turning it on

In the checkout's `.env` or the environment:

- `LATE_DATE_CHECK=on`
- `LATE_DATE_CHECK_ONLY=<instance id>,core` to try it on some agents first (commas, no spaces); empty means all.

While the switch is off the hook isn't registered, so it costs nothing. Hooks are registered when the
core launches: results are checked as soon as the line is in `.env`, room messages from the next launch.
Once on, for any tool call that isn't a room message the hook ends before Python starts.

To turn it off, remove the line. That works at once. A hook registered earlier then stays silent.

## After a week

`python3 skills/late-date-check/scripts/late_date_gate.py report --days 7` prints, per agent, how
often it asked and what became of each text: `changed`, `unchanged`, `still dated`, or `not sent
again`. The log holds the sentence it asked about, so it stays on this computer, in
`<workspace>/state/late-date-check/`.

## Limits

It reads English only. It can't tell whether "waits for" is true, and it doesn't see work nobody dated.

In texts for the owner:

- It finds a time, it doesn't understand the sentence. A weekday is read as the next one, so "on Monday
  it failed" is asked about.
- A weekday that is today's name means today, unless "next" stands before it. A clock with no day
  means today, so "at 9 AM" written in the afternoon counts as past.
- It doesn't read "in three days", "next week", "January 2nd", "2 p.m.", "17:00" or "2027-01-05".
- `late_date_gate.py ask` doesn't know who reads the text, so it uses the narrower rule.
