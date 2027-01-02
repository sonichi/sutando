# Agent glance: the event, and the answer's way back

A glance shows one agent at a time on a phone: **what it is working on, in its own words**, **the last
lines of its terminal, raw**, and **the question it is asking**, which the owner can answer with one tap.
It is an option on top of the agent's own terminal, never a replacement: the full terminal stays one tap away.

This page is the contract between the computer, the relay and the screen. The computer side for Claude Code is
[`skills/agent-glance`](../skills/agent-glance/SKILL.md). The relay and the screen do not exist yet.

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
| `why` | For `stopped`: `you`, `other` or `error:<type>`. For `offline`: `ended`. With no state: `old_version` or `no_hooks` |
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
- **Off the computer: nothing today.** When the relay is added, only the agent's owner may read events or answer. An agent, a room's
  members and other people's agents may not. Answering is the owner's tap: an agent must not approve its own
  request, and the local command refuses to run inside one.

## Over the relay (not built)

No new connection: the terminal view already dials out, over TLS, to the relay the agent uses. The same socket carries, computer to relay,
`{"type":"glance","event":{…}}` on change (at most one a second, `lines` included), and relay to computer,
`{"type":"glance_answer","request","question","picks"}`, answered by `{"type":"glance_result","request","result"}`.

The backend would have to: accept these frames; pass them only to the owner's signed-in screens, checked per frame; check that an answer is
the owner's; keep the latest event in memory at most, never in a database, log or push text; and tell the screen when the
computer is away. TLS protects the way to and from the relay; the relay itself can read the content, as it can the terminal view's.

## Other agents

Codex fits the same event through its app-server or its hooks. Which of them can return a decision has not been checked.
