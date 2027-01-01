---
name: late-date-check
description: "One question before a late date goes out, off until a computer turns it on (LATE_DATE_CHECK=on). When an agent is about to write that work is due more than two hours from now and names nothing it waits for, it is asked once: start it now, ask for it now, or say what it waits for. Sent again, changed or not, the text goes out. Runs inside the senders; use it directly only to read the week's counts (`late_date_gate.py report`)."
user-invocable: false
---

# late-date-check

Work that only an agent has to do takes minutes, yet agents often date it a day out. Then everybody
waits for the date. `skills/commitments` already asks for a reason when such a date is recorded; this
skill asks the same when one is written in a message.

## What it does

- **It looks for** "by", "due" or "no later than" with a time more than `LATE_DATE_MINUTES` (120)
  ahead. Quotes, code and links are left out.
- **It stays silent** when the same or the next sentence names what the work waits for, or when the
  sentence reports a date that is already history.
- **It asks once.** The first send is turned back with the question. The next send to the same place
  goes out, changed or not. Nothing is rewritten.
- **Any fault of its own lets the text go out.** A question is asked only after it is on record.

## Where it runs

- **Results:** as a `result_gate` (skills/MANIFEST.md), for task and proactive results. The question
  comes as the gate's refusal (exit 4); publish again.
- **Messages sent straight into a room** through the room tools (`room.message.send`): as a
  PreToolUse hook. Claude Code only; not tried with Codex.
- **Any other sender** can call `late_date_gate.py ask --where <room or thread> < body`.

A script that publishes results by itself can't answer a question. Machine notices already pass
`--machine-notice`, which skips every gate. Look for others before turning this on.

## Turning it on

In the checkout's `.env` or the environment:

- `LATE_DATE_CHECK=on`
- `LATE_DATE_CHECK_ONLY=<instance id> core` to try it on some agents first; empty means all.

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

It reads English only. It can't tell whether "waits for" is true. It doesn't see a date written in
other words ("on Thursday"), or work that nobody dated.
