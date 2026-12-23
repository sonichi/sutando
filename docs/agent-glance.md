# Agent glance: the event, and the answer's way back

A glance shows one agent at a time on a phone: **what it is working on, in its own words**, **the last
lines of its terminal, raw**, and **the question it is asking**, which the owner can answer with one tap.
It is an option on top of the agent's own terminal, never a replacement: the full terminal stays one tap away.

This page is the contract between the computer, the relay and the screen. The computer side for Claude Code is
[`skills/agent-glance`](../skills/agent-glance/SKILL.md); [`skills/terminal-view`](../skills/terminal-view/SKILL.md) carries it
to and from the relay. A viewer may also show status without a question.

## Four rules

1. **Facts come from the agent program's own interface** (for Claude Code, its hooks), never from reading the
   screen. The screen is copied as it is. It may only *take back* a question, never state one.
2. **If a question cannot be read whole and exactly, it is not shown.** The raw lines are, with "Open the
   terminal". Nothing is guessed.
3. **Never only "working".** The headline says on what; when there is none, the raw lines speak.
4. **Every tap gets an answer**: received, or why not.

## The event

One per running agent, the same for any kind of agent. A newer `seq` replaces the whole of an older one.

| Field | Meaning |
|---|---|
| `v`, `agent`, `kind`, `seq` | Version 1; a random id; `claude-code` (later `codex`, …); a counter that only goes up |
| `state`, `since` | One of the five below and when it began (Unix seconds); `null` when the hooks do not report |
| `why` | For `stopped`: `you`, `other` or `error:<type>`. For `offline`: `ended` or `unavailable` when eligibility is uncertain. With no state: `old_version` or `no_hooks` |
| `headline` | `text`; `by`: `agent`, or `you` until the agent has spoken (then the text is the owner's request); `clipped` when cut at the end |
| `lines` | The last lines of the terminal, up to 12, plain text. Only the agent's own empty input box is left out |
| `question` | The oldest open question, or `null`. `waiting` counts all of them |
| `answer` | The last answer given from outside: `question`, `labels`, `at`, `state`: `sent` (not confirmed), `applied` or `not_applied`, as [the answer](#the-answer) proves them |

A question has an `id` (random, used once), `asked`, `from` (a subagent's type, else `null`), `answerable`, `why_not`, and:

- `kind: "permission"`: the `tool`, the whole command or input as `detail`, the agent's own `about`, and two choices, `allow` and
  `deny`. The sentence and these two labels are ours: Claude Code's hook gives the request but not its dialog's wording
  or full list, and says so. "No, and stop" is what "No" does in the terminal.
- `kind: "choice"`: the agent's own words. `asks` has one to four parts, each with `text`, `options` (`id`, `label`, `about`) and
  `pick`: `one` or `many`. One part with `pick: one` is one tap; otherwise the parts are picked, then sent together.
- `kind: null`: it asks something we cannot show whole. The screen says "Open the terminal to answer".

A question with more than 4 parts, 16 options in one part, 2,000 characters in one text or 8,000 in all is not shown
(`too_long`): the relay refuses an event over its own bounds whole, so the computer keeps inside them.

The terminal can offer more (a typed answer, "don't ask again"), so a question always keeps the way into it.
`why_not` is `answers_off`, `subagent`, `not_waiting`, `answered`, `too_long`, `hidden_characters` or `not_readable`.

### Working
```json
{"v":1,"agent":"a-3f…","kind":"claude-code","seq":41,"state":"working","since":1797983838,"why":null,
 "headline":{"text":"Running the login tests. 3 of 14 still fail.","by":"agent","clipped":false},
 "lines":["● Bash(npm test -- login)","  ⎿  Tests: 3 failed, 11 passed"],"question":null,"waiting":0,"answer":null}
```
### Needs you
```json
{"v":1,"agent":"a-3f…","kind":"claude-code","seq":42,"state":"needs_you","since":1797983900,"why":null,
 "headline":{"text":"Tests pass. The last check needs the staging database migrated first.","by":"agent","clipped":false},
 "lines":[" Bash command","   npm run db:migrate"," Do you want to proceed?"," ❯ 1. Yes"],"waiting":1,"answer":null,
 "question":{"id":"q-56…","asked":1797983900,"from":null,"kind":"permission","tool":"Bash","detail":"npm run db:migrate",
  "about":"Apply pending migrations","asks":[{"text":"Do you want to allow this?","pick":"one",
  "options":[{"id":"allow","label":"Yes"},{"id":"deny","label":"No, and stop"}]}],"answerable":true,"why_not":null}}
```
### Waiting for you to type (`ready`)
```json
{"v":1,"agent":"a-3f…","kind":"claude-code","seq":47,"state":"ready","since":1797983960,"why":null,
 "headline":{"text":"Fixed the refund tests and opened the pull request.","by":"agent","clipped":false},
 "lines":["● Opened the pull request. 58 tests pass."],"question":null,"waiting":0,
 "answer":{"question":"q-56…","labels":[["Yes"]],"at":1797983902,"state":"applied"}}
```
### Stopped
```json
{"v":1,"agent":"a-3f…","kind":"claude-code","seq":52,"state":"stopped","since":1797984010,"why":"you",
 "headline":{"text":"Checking how sessions expire.","by":"agent","clipped":false},
 "lines":["  ⎿  Interrupted · What should Claude do instead?"],"question":null,"waiting":0,"answer":null}
```
### Offline
The program ended. When the *computer* cannot be reached nobody can send this: the relay says so, and the screen
keeps its last copy, greyed, with its age. An offline agent's `lines` are empty for the same reason.
```json
{"v":1,"agent":"a-3f…","kind":"claude-code","seq":53,"state":"offline","since":1797984100,"why":"ended",
 "headline":{"text":"Checking how sessions expire.","by":"agent","clipped":false},
 "lines":[],"question":null,"waiting":0,"answer":null}
```
### Raw lines only (no hooks, or a release before 2.1.335)
Older releases send no event when a turn is interrupted, so "working" could be false for hours. `state` is `null`.
```json
{"v":1,"agent":"a-9c…","kind":"claude-code","seq":5,"state":null,"since":null,"why":"old_version",
 "headline":null,"lines":["● Reading src/auth/session.ts"],"question":null,"waiting":0,"answer":null}
```

## The answer

`{question, picks}`: the question's id and, per part, the ids picked. Never a key, a label or a position.

1. The computer looks the id up. Ids are random and never reused, so a late tap cannot reach another question, not even
   the same command asked again. The first answer wins; the same answer sent twice counts once.
2. **Claude Code's `PermissionRequest` hook is still running, waiting for this.** It returns the decision through the
   documented interface. The terminal shows its own dialog all the while, and whoever answers first wins. **Not for a subagent:**
   there Claude Code hides the dialog until the hook returns, so its question is shown here and answered in the terminal.
3. `answer.state` is `sent` until one of the agent's own hook events proves more, and it says only what was seen:

   | What was seen | `answer.state` |
   |---|---|
   | The answer is recorded; the hook has not taken it, or took it and no event yet speaks of this question | `sent` |
   | The hook took it, then an event **naming this question's own tool call** shows the result: for "Yes", the call ran; for a choice, `PostToolUse` carries exactly these answers | `applied` |
   | The hook took "No", then `Interrupt` with `permission_denied` came while this was the main agent's only open question | `applied` |
   | The question closed before the hook took the answer, or one of the events above shows the opposite (the call ran after "No", other answers, a denial after "Yes") | `not_applied` |

   An event that does not name the call (another batch, a turn that ended, a choice's result without its answers) closes
   the question and proves nothing, so the state stays `sent` for good. `sent` never means the agent acted on it.
   After "Yes" to a long command the proof comes when the command ends; until then the new raw lines show it running.

| Result | What the owner sees |
|---|---|
| `sent` | "Sent. The agent has not confirmed it." |
| `applied` | "Confirmed: the agent's own report shows your answer took effect." |
| `not_applied` | "Your answer was not used: the question was settled in the terminal first." |
| `gone` | "That question is already closed, so nothing was sent." The current event replaces the question |
| `answered` | "That question already has another answer, so nothing was sent." |
| `terminal`, `invalid` | It can only be answered in the terminal / it was not one of the choices. Nothing was sent |
| `away`, `failed` | The relay's own: the computer is not connected / it could not check who is asking, or could not pass the answer on in time. Nothing was sent, and nothing will be later |
| `no_answer` | The relay's own: it was passed on and no result came back; this can take up to 15 s. It may still count; look at the next event |

**Yes in the terminal sends no event** until that command ends. So while a question waits, the computer asks the shared pane
gate about once a second whether a turn is running with no dialog on screen. Two such looks in a row close the question.

**No typed key for Claude Code.** The hook waits as long as the question does (up to 24 hours), and a key could only be aimed by
reading the screen. An agent program with no such hook may use a key, under the terminal view's typing lease and line lock,
only if its own interface says which key means which option and that the question is still open.

**Stop** (press and hold the headline) is Escape under that same lease: hooks offer no way to end a turn from outside.
It names the `agent` and the `seq` it was pressed on, is refused if the agent is no longer working, and is confirmed by
`stopped` / `you`. It is not built; it needs the terminal view's typing.

## Privacy

- **Off by default, in two steps:** `AGENT_GLANCE_ENABLED` collects and shows; `AGENT_GLANCE_ANSWERS` lets answers in.
- **On the computer:** one file per session, readable by this user only, in `state/agent-glance/` (never synced). It holds the
  headline, open questions and the last answer; the terminal's lines are read on request and not kept. Turning it off deletes the files at
  the next launch. Logs carry an error's type, never its text.
- **Off the computer: only over the terminal view's connection**, when that is on too, and only for the agents in its terminal
  list. Only the agent's owner may read events or answer. An agent, a room's
  members and other people's agents may not. Answering is the owner's tap: an agent must not approve its own
  request, and the local command refuses to run inside one.

## Over the relay

No new connection: the terminal view already dials out, over TLS, to the relay the agent uses. The same socket carries

- computer to relay: `{"type":"glance","event":{…},"terminal":"<list id>"}`, for every agent on connecting, because the relay
  forgets all of them with the connection, then on each change, at most one a second per agent (`lines` count as a change and
  do not raise `seq`);
- relay to computer: `{"type":"glance_answer","request","question","picks"}`;
- computer to relay: `{"type":"glance_result","request","result"}`, within 10 s (the computer's own limit).

`type` comes first, text is not escaped to ASCII, and a glance frame is at most 32,768 characters: a longer one is
refused, and one over 262,144 ends the connection with 1009. `terminal` is the agent's
entry in the terminal list; it is left out when there is no list. It and `agent` are random ids: a tmux pane id, a session
name or a path is never one. An event replaces the last one with the same `agent` or the same `terminal`, so **one
terminal shows one agent**: the one in the pane in front, else the one that reported last.

- **Whose they are.** Only agents in the terminal list are sent: the process that reported must run on the tty of a pane of that
  very session. An answer is taken only for a question of such an agent.
- **An agent program without hooks** sends raw lines with `no_hooks` unless the owner also pinned a live Sparrow session (below). A plain shell sends nothing.
- **An agent that leaves the list**, or whose eligibility cannot be confirmed, is sent once more as `offline`.
  This clears its headline, lines, question, answer and controls. A fresh check after capture must confirm the same
  terminal, session, pane and program before publishing. A failed refresh never authorizes answers from a cached roster.
- **Answers off, or whose question it is cannot be checked in time:** `terminal`, and nothing is given to the agent.
- **An event the relay does not know** (`v`, `state`, a question's `kind`) is refused whole, so a new one ships in the relay first.

The relay passes events only to the owner's signed-in screens, asks afresh who is answering, sends an answer at most once and only for
a question this connection has shown, and keeps the latest event in memory at most. TLS protects the way to and from the relay; the
relay itself can read the content, as it can the terminal view's.

A refresh that fails or takes longer than five seconds withdraws the previously sent frames with
`state: "offline"` and `why: "unavailable"`. A late refresh cannot republish them. The view must remove
content and controls until a fresh authorized snapshot arrives. A reconnect cannot replay an earlier
connection's answers. Only questions actually shown on this connection may be answered. Eligibility is
checked on receipt, and the authorization to hand over that answer is checked again under the record lock.

## Other agents

For a terminal with no Glance hook record, the optional Sparrow binding in
[terminal-view](../skills/terminal-view/SKILL.md#sparrow-status) reports a pinned session's activity.
An explicit permission or input wait produces `state: "needs_you"`, `why: "permission"` or `"question"`,
`waiting: 0`, `question: null` and `answer: null`. The only action supported by that **status** is opening
the indicated terminal. Only a separately authenticated, still-open native request can take an answer.
An active session reports `working`, an idle session `ready`. Polling the same state preserves `since`.
Missing or unverified activity falls back to raw lines, and loss of the terminal itself withdraws everything.
No CLI prompt, native session ID, PID, or project path is added from the inventory.
