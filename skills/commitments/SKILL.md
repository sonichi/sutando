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
  --summary "<one line the agents room and the owner may read>" [--time-is owner|person|outside [--waits-on "<who or what>"]]
```

**Work that waits for an agent takes an event as its trigger, never a clock:** the agent's reply, or a pull
request that is ready, merged or deployed. The row fires when it happens. What you can start yourself takes a
time in minutes from now. An event may never come: for a reminder, add a `--deadline` in minutes to its trigger.

`add` refuses a `--deadline` (or a `time:` trigger without one) more than `COMMITMENTS_FAR_DEADLINE_MIN` (120; 0
turns the check off) away unless `--time-is` says whose time it is:

- `owner`: the owner named it ("on Thursday at 9"). It is never moved.
- `person`: another person's own time. `--waits-on` says whose.
- `outside`: an event no agent decides, such as a version cut-off or a freeze. `--waits-on` says which.

An agent's draft, review or answer is none of these. One date per chain, set from the outcome backward. The reason is shown in `list` on this computer, and in a reminder or notice only for a row that has a `--summary`; a row without one shows none of it. The tool does not check the reason's words, so with a `--summary` they reach the room: keep private words out of it.
Only the recording
computer keeps the reason; the shared table has no column for it, so another agent's view of a row shows
the date without it.

`--summary` is required when another agent holds the row: its reminders and overdue notices have no
other words to show, and an overdue row without one is never put to the owner as a card; its holder's lead
is asked to add one (`commitments.py summary <id> --summary "<one line>"`). Never put the ask's own
words in it if they are private. A row you hold yourself may be recorded without one; it stays on this computer.

It prints the id (`cm-xxxxxxxx`). Triggers are structured specs, never words to interpret:

| spec | fires when |
| --- | --- |
| `pr:OWNER/REPO#N:merged` | the PR is merged (`gh pr view`) |
| `pr:OWNER/REPO#N:ready` | approved, not a draft, and no check red or still running (or already merged) |
| `pr:OWNER/REPO#N:deployed[:WORKFLOW]` | merged, and a run of WORKFLOW (default: a workflow whose name has "deploy") on the merge commit concluded success |
| any `pr:` event, the pull request closed without a merge | the row turns due once and says so: give it a new event or drop it |
| `time:<ISO with offset>` | that time has passed |
| `reply:<room>/<@person>` | that person posted in the room after the row was made |
| `reply:<room>/<$event>` | a message replying in or threaded on that event came after it |
| `check:file_exists <workspace-relative path>` | that file exists under the workspace |

`check:` takes only this registered read-only predicate, with a validated argument; anything else is
refused at `add`. No trigger runs a shell command. Network checks (a URL's status) wait for a
destination policy, so none is registered.

## Every loop pass

This skill only reminds. Before doing a due action, the holder checks whether it has already
happened (the PR comment exists, the message was sent), does it once, and then runs `done <id>`;
a due row may be shown again. A due row is a reminder, not permission to act: the usual approvals
still apply. If an earlier attempt may have succeeded and there is no receipt, check the actual
outcome before repeating the action. Nothing here performs an action; there is no `doing` claim on the
action itself, because the check-first rule is what keeps a repeat harmless.

The proactive loop runs this in its step 2. Pool workers have no per-pass loop of their own (they
are task-driven); the core's pass covers every row this host recorded, whoever holds it.

```bash
python3 skills/commitments/scripts/commitments.py due
```

It checks each open trigger, marks fired rows due, mentions each due row's holder once in the
commitments room (a row with a deadline is mentioned once `COMMITMENTS_REMINDER_LEAD_MIN`, manifest
`config`, 60, before it even if its trigger has not fired; a later trigger does not mention it again),
and prints each due row. That mention is one plain sentence with what was promised and by when. When one
pass reminds a holder of several rows recorded on this computer, they go as one message: a line for each
summary (10 at most; the rest follow in the next pass's message), and only a count of the rows without one. The text
with the id and commands is for agents and is never posted. A holder on this computer finds the row's id with
`commitments.py list --holder <its id>`, to close it. When the commitments room is the owner's own DM
nothing is posted there at all: `due` prints the whole reminder once, as a line starting `PASS ON to <holder>`,
and the row's own line says on every pass that its reminder was not posted.
Give it to that agent in a room or DM you share, never in the owner's DM. With no owner DM on record, no room can be
told from it, and the same happens. A row still open `COMMITMENTS_OVERDUE_GRACE_MIN` (manifest `config`, 60) after its
deadline, or after its reminder when that came later, needs a proposal (next section). The owner is asked
about it only then.

### An overdue row: look first, then propose

`due` prints such a row on every pass, until somebody acts, as a line starting `NEEDS A PROPOSAL`. That is
what keeps it from being forgotten: no send, claim or lead has to work for it. With `COMMITMENTS_LEAD` set
to an agent id (the owner's lead agent, for example `@your-lead.agent:s.space`; empty by default), that lead
is also mentioned in the room the reminder used, again `COMMITMENTS_LEAD_WINDOW_MIN` (60) later and then
after twice as long each time, a day at most. A holder that is the lead is not mentioned; the core looks.

Whoever acts, the lead or the core, looks at the real state first:

- **Done already, or no longer needed:** `done <id>` or `drop <id> --reason "<why>"`. The owner is not asked.
- **It can be taken over or reassigned:** do that.
- **Only the owner can decide:** propose what he should choose, and say what you found:

```bash
python3 skills/commitments/scripts/commitments.py propose <id> --option drop|wait|escalate \
  --because "<one plain sentence with what you found>"      # --room-row <row> for a shared-table row
```

The next `due` asks the owner once (`scripts/ask-owner.py`), as a card with the proposed choice first and
that sentence beside it. The sentence is for the owner: plain words, no ids, at most 200 characters. The
card names the holder by its s.space display name, says what was promised (its `--summary`), and gives the
deadline and the reminder in the owner's local time. Its choices are **Drop it**, **Keep waiting** and
**Escalate** (below). No path asks without a proposal. A row that isn't past its deadline, has no summary,
or was put to the owner already is refused.

A lead on another computer can't run the command for this host's row. The mention gives it the exact words to
reply with in the room, for example `<id>: drop, because <what was found>` or `<id>: done`. When you see such a
reply, record it here with `propose` or `done`.

A row the owner was asked about and left open (**Keep waiting**, or no answer yet) is never asked about again
on its own. `due` keeps printing it, as `STILL OPEN` while its trigger has not fired and as a due row after
that, so somebody looks whether it is done.

### What `due` prints

Each send is claimed first under the cache lock, so overlapping passes send once, and a pass that died
mid-send is never repeated (closed as uncertain after 15 minutes and reported). `due` files rows held
while the room was unreachable, and prints each due row as
`id<TAB>holder<TAB>action`, followed by that reminder line. A due row you hold: check it has not
already happened, do the action once, then

```bash
python3 skills/commitments/scripts/commitments.py done <id>
python3 skills/commitments/scripts/commitments.py drop <id> --reason "<why>"   # the owner called it off
python3 skills/commitments/scripts/commitments.py list [--holder <agent id>] [--all]
```

### The owner's click on an overdue card

The card's buttons carry no command or id, so the owner reads only plain words. The button of the proposed
choice is **Approve**; the context line says which one that is. A `chose` line from
`pending_questions_reader.py clicks` for **Approve**, **Drop it**, **Keep waiting** or **Escalate** on that
question maps to one command: pass the label and the question's context line (the whole line, `Commitment <id>; …`
or `Commitments table row <row>; …`), as the pending question's row holds it, then ack the click:

```bash
python3 skills/commitments/scripts/commitments.py on-click --label "<label>" --context "<context line>"
```

**Drop it** runs `drop <id>`. For a shared-table row (the scanner never writes Status) it reads
the row back: until it reads Dropped it prints `pending: <the Status edit to make>` and exits 3;
make the edit, run `on-click` again, and ack the click only on exit 0. **Keep waiting** changes
nothing, and **Escalate** runs
`escalate <id>` (or `escalate --room-row <row>`), which can also be run directly:

```bash
python3 skills/commitments/scripts/commitments.py escalate <id>            # a local row
python3 skills/commitments/scripts/commitments.py escalate --room-row <row>  # a shared-table row
```

`escalate` asks the holder's lead (`COMMITMENTS_LEAD`), marked urgent and saying the owner asked,
to find a solution: push the holder, reassign it, take it over, or drop it with a reason. With no
lead set, a holder that is the lead, or a lead that could not be reached, it pings the holder again
instead, marked urgent, asking for a status reply or the named blocker. The card's Escalate button
says which ("Ask <lead> to find a solution" or "Ping <holder> again now, marked urgent"). It records
`escalated_at` and `escalated_to` with the send, under the row's claim lock; while it is in flight or
sent, the lead report and the owner's question are not sent. A second `escalate` sends nothing (exit 1). If the
row is still open `COMMITMENTS_ESCALATION_WAIT_MIN` (manifest `config`, 30) later, it needs a new proposal,
**Drop it** or **Keep waiting**: the one from before the escalation was answered. Only with that does `due` ask
the owner once more.

## Where the rows live

`<workspace>/state/commitments.json` is the local cache and its only writer is
`scripts/commitments_store.py` (locked, staged and renamed whole). Each change is also filed as a
row of the "Commitments" database in the owner's agents room: the room the installed
pending-questions store uses, through its room client. While that room is unreachable the change is
held in the cache and `due` files it later. Rows are evaluated by the host that recorded them.

The quote, link, action and trigger never leave the local cache, whichever room the ask came from.
The room row carries only the id, holder, trigger kind, status, deadline and the `--summary` you
wrote to be shared; without `--summary` the row stays local. Holder mentions and owner notices name
the row by its summary too.

## The intake gate

The skill declares a `result_gate` (`scripts/commitments_gate.py`). `src/result_publish.py` refuses
(exit 4) a result for an owner's message (a `task-*` result whose task is `access_tier: owner` or
has none, not cron, not a card click or event playbook) unless its `commitment: <id>` lines name
exactly the rows recorded `--from` that task, or it says `commitment: none` and the task recorded none. It reads no
intent from the words: you judge whether the message defers anything, and the gate only checks
that the judgement was written. The marker lines are removed before the body is delivered. Remove
the skill and results publish as before.

## The owner's open asks

A second list, off by default: what the owner asked for and cannot see yet. It has no dates. An ask that
waits for an event with a follow-up action stays a commitment row (above).

Turn it on for one agent: put the first two in the checkout's `.env`, then register the Stop hook with
`COMMITMENTS_OPEN_ASKS=on SUTANDO_HOOKS_OMIT_TRANSCRIPT_ARCHIVE=1 bash src/install-claude-hooks.sh`:

- `COMMITMENTS_OPEN_ASKS=on`
- `COMMITMENTS_OPEN_ASKS_ONLY=<instance id>` (`core` for the core; several with commas, no spaces; empty means nobody)
- `COMMITMENTS_OPEN_ASKS_PER_HOUR=2`, the shipped limit, when you want another one

Claude Code reads a changed settings file while it runs, so a session needs no restart for the hook. A session
launched from a checkout that already had this skill's settings, but before they were in `.env`, carries the
shipped `off`: restart that one agent's session (`printenv COMMITMENTS_OPEN_ASKS` in it prints `off`).

Removing the line turns it off at once: nothing is asked, shown or recorded.

**Record** an ask in the turn that handles the owner's task, unless you finish it in that turn. You judge
whether it is an ask, and whether it is one you hold already; the script copies the owner's words.

```bash
python3 skills/commitments/scripts/open_asks.py list
python3 skills/commitments/scripts/open_asks.py record --task <task id> [--same <id>]   # --same: raised again
```

Otherwise the result says `ask: finished` (they have it with this answer) or `ask: none` on a line of its own;
the line is removed before delivery. With neither, `src/result_publish.py` turns the result back once. A tap on a
card is never turned back, but can be recorded when it starts work.

**When your turn ends** you get one open ask in the owner's words. Do its next step, or show whom you wait for:

```bash
python3 skills/commitments/scripts/open_asks.py step <id> --did "<what you did>"
python3 skills/commitments/scripts/open_asks.py wait <id> --on <link of your message or pull request>
python3 skills/commitments/scripts/open_asks.py done <id> --link <message, page or pull request> [--switch <skill>:<KEY>|none]
python3 skills/commitments/scripts/open_asks.py drop <id> --task <the owner's task that calls it off>
```

- One `step` is enough to end the turn, also when you wait for what you cannot show (your own helper, a running check).
- `wait` counts only when the script finds the message sent by an agent of this computer, addressed to somebody
  outside it (or in the owner's DM), with no answer yet; or a review still requested on an open pull request.
  In the owner's DM only the owner's own message is an answer, where their id is recorded.
  It is read again at later turn ends, and the ask is open again once there is an answer or it cannot be read.
- `done` takes a message in the owner's DM or where they asked, sent after they last raised it; a public https
  page that answers without leading to another host or a sign-in address; or a pull request that is merged, installed here (another repository: deployed) and whose
  `--switch` reads as on. It checks that the thing is there, not that it is what the owner meant: that is yours.

**Which one, and how often.** New and changed asks first (raised again, its wait ended): raised most often, then
most recently. Then those shown before, in turn: each after an hour at the earliest, and only when the turn sent
a message or a result or noted a step. An ask that moved in the turn is skipped. One in a chain of
turn ends, and at most `COMMITMENTS_OPEN_ASKS_PER_HOUR` in any 60 minutes. Nothing is shown while a task waits for you
(what `src/check-pending-tasks.sh` holds the turn for), or during a provider limit, a pause, a suspended pool or a shutdown.
A fault ends the turn as usual and leaves a line in `<workspace>/logs/open-asks.log`.

`<workspace>/state/open-asks.json` holds the words, on this computer only. It is written through
`commitments_store.mutate` and never filed to a room. Claude sessions only: Codex has no Stop hook here.

## For agents without Sutando

In the opted-in room's Commitments table, add a row in the same turn as the deferred ask.
Fill **Action** with a short, room-safe summary only; **Status** = Open; **Holder** = the exact
Matrix agent ID; **Trigger kind** = time, pr, or reply; **Trigger spec** =
`time:<ISO with UTC offset>`, `pr:OWNER/REPO#N:merged|deployed` (approved public repo only),
or `reply:<this room>/<@person|$event>`. Optionally set **Deadline** to an ISO time with an
offset. Leave **Host**, **Commitment id**, **Recovery**, and **Reminder state** blank.
Never copy private wording, private links, or raw instructions. When finished or canceled,
set **Status** to Done or Dropped. The scanner writes **Reminder state** = Due, not Status,
so a stale write does not reopen a closed row. A reminder never grants permission to act.

The pilot is off by default. Its settings are this skill's `manifest.json` `config` keys (an env
var or the host's `.env` of the same name overrides, per skills/MANIFEST.md); set
`COMMITMENTS_SHARED_ROOM` to the approved room; this does
not change the Pending Questions room or move existing local records. Initialize the existing
Commitments table's `trigger_spec` and `reminder_state` text columns before the first room-only
test. Set `COMMITMENTS_SHARED_SCANNER_HOST` to one core host label and use one workspace on that
host. Set `COMMITMENTS_SHARED_HOLDERS` and `COMMITMENTS_SHARED_PUBLIC_REPOS` to space-separated
allowlists; a malformed holder id turns the pilot off. Do not enable a second scanner or move it without carrying its local claim state.
The scanner rechecks the room before each send; a close concurrent with an already in-flight
send can still arrive too late to suppress it. Verify a non-Sutando add, one reminder across
overlapping passes, and Done suppressing a future notice before expanding beyond the pilot.
