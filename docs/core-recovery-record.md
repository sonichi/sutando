# Core recovery record (`core_recovery.v1`)

What the owner's phone, web client or another computer needs to show the core's real state and
offer the fix that applies, without access to the Mac. Code: `src/core_recovery_state.py`; tests:
`tests/core-recovery-state.test.py`; wire fixtures: `contracts/core_recovery.v1/`.

## Who writes it

`src/core_recovery_state.py` is the only writer of `<workspace>/state/core-recovery.json`. The
core's monitor (`src/core-input-watch.py`) calls `update()` on every tick; a worker seat's monitor
does not write it. `derive()` is pure and folds records other modules already keep:

| Input | Owner |
|---|---|
| `state/core-supervisor.json` | the monitor (`core-input-watch.py`) |
| `state/core-limit-hold.json` | `core_limit_hold.py` |
| `state/supervisor-status.json` | the desktop's backend supervisor |
| `state/quota-state.json` | the credential proxy |
| the pane's abnormal text | `cli_wedge.frame_abnormal` |
| `state/session-starts.log` | the core launchers (launches on this host in the last 10 minutes) |

The file is written atomically (`workspace_default.write_status`), at once on a change and every
60 s while unchanged, so its age says whether the monitor still runs. A reader treats a record
older than 5 minutes, larger than 4 KiB or outside the schema as absent.

## The record

```json
{"v": 1, "incident": "inc_1026786a", "state": "paused_limit", "since": 1763730000,
 "reset_at": 1763737200, "runtime": "claude", "model": "opus", "account": "acct_3f9a2b",
 "waiting_tasks": 2, "restarts_10m": 0,
 "actions": ["retry_now", "switch_model", "switch_runtime", "restart_core"],
 "switch_models": ["sonnet", "haiku"], "switch_runtimes": ["codex"]}
```

| `state` | When |
|---|---|
| `running` / `idle` | the monitor reads a turn in flight / the idle prompt (or a gate it answers itself) |
| `paused_limit` | a usage-limit screen or refusal, or a relaunch hold in force |
| `out_of_credits` | the same, when the refusal names an exhausted balance (pane text, the wedge banner, or a recent proxy rejection) |
| `signed_out` | logged out, or sitting at the sign-in prompt |
| `blocked_prompt` | any other prompt that needs a person |
| `crash_loop` | the core is down after 4 launches in 10 minutes, or the backend supervisor spent a service's recovery budget |
| `starting` | the core is down and will be revived |
| `disconnected` | the core is up but the relay gateway cannot reach s.space (a network problem; no action is offered, because restarting the core cannot fix it) |
| `unknown` | nothing reliable to read (hung, unobserved, no monitor record) |

`offline` is never written: the server derives it from missing heartbeats.

### `reason`

`reason` says which prompt blocks the core. It is optional and has one value:

| `reason` | When |
|---|---|
| `session-account` | the monitor reads Claude Code's "This session belongs to another account" screen |

A record with a `reason` needs the owner: a reader that knows the field must not show it as
working, whatever it does with `state`. `state` is unchanged (`blocked_prompt`, or
`paused_limit` / `out_of_credits` while a limit is also in force), because a server drops a whole
record whose `state` it does not know. A reader that does not know `reason` ignores it, so on an
older server this screen reads as any other blocked prompt. `reason` is taken from the current
screen on every tick and never carried over, so the first record after the screen goes has none;
`since` and `incident` still follow `state`, not `reason`. A Codex core never carries it. A
worker seat or an extra agent lane sends no recovery record, so this does not cover them.

The writer and the reader both drop a `reason` on any other `state`, or on a Codex record, and
keep the rest of the record.

### `stop_id`

`stop_id` names the limit or sign-out whose card is still open in the owner's DM: `stop_` + 16 hex,
minted by the notice (`src/core_quota_notice.py`) and only copied here. It does not follow `state`.
It is in every record, `running` and `idle` included, from the moment the card is sent until the
recovery is confirmed, so a core that reads healthy with a `stop_id` is not yet known to be back.
A later stop has another id, even one for the same cause in the same second; the id is random, so two
agents never share one, and it says nothing of when or why. It is absent before the card is sent, and for a stop that was told
without one. A card that was sent and got no answer may be there or not, so its stop is named too. When the notice's record cannot be read, the last id reported is kept; with none to
keep, no record is written. An older server ignores the field.

`original_event_id` is the event id of the message that carries that stop's first card. It stands beside
`stop_id`, for as long, and never without it. It is left out when it is not known (the send's answer was
lost, or the card was posted by a version that did not keep it).

### Whose stop it is

| Field | Shape | Meaning |
|---|---|---|
| `stop_account` | `sacc_` + 12 hex | the account that stopped |
| `stop_model` | `opus`, `sonnet`, `haiku`, `fable` | the model whose own limit it is; never for a limit on every model or a sign-out |
| `account_now` | `sacc_` + 12 hex | the account in use now, with or without a stop |
| `other_stops` | at most 4 of `{stop_id, stop_account, stop_model}`, newest first | the stops of other accounts or models still open beside `stop_id`, which names the newest |
| `other_stops_cut` | a whole number, 1 or more | how many more stops are open than `other_stops` names; left out when it names them all |
| `recovered_stops` | at most 20 stop ids, newest first | the stops proven over in the last 24 hours, with or without an open stop; left out when there are none |

The card carries the same `stop_account` and `stop_model` beside its `stop_id` (`space.ag2.hitl`,
`subject`). Both are set when the stop starts and stay as they are until it ends. Each field is left out
when it is not known, and none of the stop's fields stands without `stop_id`.

A `sacc_` id is an HMAC of the account's local digest under a random secret of this workspace
(`src/stop_account.py`, `state/recovery/account-key`). It is the same across restarts, retries and
renewed tokens, and another for another account, runtime or agent; ids of two agents are never compared.
`account` (`acct_` + 6 hex) is a plain hash prefix and names the relaunch hold's account: do not use it
to match a stop.

What closes a stop, for the engine and for a reader:

- The core is confirmed working on the account and the model that stopped. A stop that names a model
  needs that model to be in use. A limit that names no model (every Codex limit, and a Claude "usage
  limit") needs the model it was met on; that model is kept by the engine and not sent.
- A limit that names no model, met on another model while a stop of the account is open, may be that stop's
  or another: no second card is sent, and the stop stays open, under the same id and marks, until every model
  it was met on is confirmed working. `recovered_stops` lists it only then. The whole account's limit covers
  every model and still ends on any.
- A limit read again that cannot be shown to be the open stop's closes nothing and names nothing. The engine
  logs it and keeps it with the stop (`doubts` in `state/core-quota-card.json`, not sent): the account could
  not be read, the model could not be read, the stop's own first model is not known, or the text may be left
  over on the screen. In the last case the stop still waits for that model to work.
- A reset time closes nothing, whether it has passed or not. It is only a reason to look again.
- An account or a model that cannot be read now closes no stop.
- A stop whose account could not be read when it started has no proof of its end, and neither has a limit
  that names no model and was met on a model that could not be read. Such a stop stays open, with its
  card, and is never listed as recovered.
- A card and its stop end together: whenever the engine closes a card, that stop is in `recovered_stops`.
- A stop made by an older engine is held to the same. It closes, and is listed, only where its record kept
  the account and says which models the limit was on (every model, or the one that works now). Where the
  record says less, or only its card is left, it stays open with its card.
- A closing edit an older engine noted and could not send is sent only when that engine also listed the
  stop as recovered. Otherwise it is held, and the stop is open again and named as such. Its account is
  not in that note, so `stop_account` is left out and nothing closes it.
- A stop whose card was sent and got no answer is open like any other, also when the card never arrived.
  It ends when its own account is proven working. Nothing else ends it; a "Dismiss" is not built.
- A sign-out closes once the account that was signed out is confirmed working, or runs into a limit. Another
  account's sign-in leaves it open.

`recovered_stops` is the only place that says a stop is over. Each id is repeated for 24 hours after its
recovery, also across a restart of the engine, and never while that stop is still open, named or not. A
stop past the newest 20 is not listed any more. The next stop of the same account has a new id.

A stop that is named nowhere is unknown, never over: close nothing for being absent. A changed `stop_id`
says nothing of the earlier stop either. The engine itself keeps every open stop.

- `since` stands while the state does and the last record is fresh (at most 5 minutes old);
  `incident` is always derived from the state and `since` (a limit pause: from its hold), never
  copied from a stored record, so a pause stays one incident across monitor restarts.
- Every identifier has one shape, enforced on write and on read: `incident` is `inc_` + 8 hex, `stop_id` is `stop_` + 16 hex,
  `stop_account` and `account_now` are `sacc_` + 12 hex,
  `account` is `acct_` + 6 hex, `model` is one of `opus`, `sonnet`, `haiku`, `fable`, `default`.
  A value of any other shape is dropped, not cut. Numbers are finite, non-negative and at most
  2^53; anything else (NaN, infinities, booleans) is dropped.
- A field the inputs cannot supply is left out, never defaulted (`reset_at` only when the provider
  gave one).
- `actions` come from a fixed set (`retry_now`, `switch_model`, `switch_runtime`, `restart_core`,
  `escape_prompt`, `refresh_options`), filtered to what the core's runtime can carry out (below).
  `switch_models` are keys of the runtime's own model list (with `model_labels`, its words), the
  one in use and the capped one left out; `switch_runtimes` the other runtimes whose CLI is on
  this host; `menu` the on-screen menu's choices.
- No prompt text, path, token, model output or account identity: `account` is a 6-hex prefix of
  the hold's account digest.

## Runtimes

`runtime` is `claude` or `codex`: the session's own stamp, else the launcher's
`state/core-runtime.json`. The states are the same for both; the inputs and actions differ.

| | Claude Code | Codex |
|---|---|---|
| running, idle, signed out, blocked prompt, crash loop, starting | monitor states | the same monitor states (shared pane classifier, Codex picker rows) |
| paused at a limit | limit screen, refused turn, or relaunch hold | the limit banner under the last answer (`codex_tail`) while the prompt is idle |
| out of credits | credit text on the pane or in the proxy record | credit text on the pane |
| `reset_at`, `account`, `model` | from the hold and the launch identity | not read (no Codex hold or identity record yet) |
| actions | all five | `switch_runtime`, `restart_core`, `escape_prompt` |

An unknown runtime gets `restart_core` and `escape_prompt` only.

A blocked prompt that is Claude Code's "This session belongs to another account" screen (gate
`session-account`) is never offered `escape_prompt`: Escape on that screen exits the CLI. The
executor also refuses `escape_prompt`, and a worker's Retry now sends no Escape, while that screen
shows. Its card's buttons, `continue_account`, `continue_account_always` and `leave_account`, are card-only
verbs (`CARD_ONLY_ACTIONS`), never published in the record.

## On the heartbeat

The gateway bridge sends the record as `health.recovery` with the `core_recovery.v1`
capability, on the core's lanes only; the wire rules are in
[the gateway protocol](remote-gateway-protocol.md).

## The shared vocabulary

`parse_action_id(action_id, runtime)` is the allowlist for the owner's click (`action.json`:
`retry_now`, `restart_core`, `escape_prompt`, `switch_model:<alias>`, `switch_runtime:<runtime>`,
`switch_account:<id>`); the id is matched whole, and an id the runtime cannot carry out, an argument
not in the host's own list (aliases, runtimes, stored accounts), or any unknown id parses to None.
`switch_account` is in `STEP_UP_ACTIONS`: never offered in the record, and confirmed by the owner
before it runs.
`RECEIPT_OUTCOMES` (`done`, `refused`, `stale`, `failed`) is the receipt's (`receipt.json`).
The grammar itself lives in `src/hitl/recovery.py` (vendored into ag2-sparrow, since the bridge's
reply handler parses the click); `parse_action_id` adds the runtime's and the host's lists to it.

## The buttons and who runs them

A blocked core's or worker seat's card (`hitl.tui_gate`, built by `core-input-watch.py`) carries
the recovery actions for its state, picked by `recovery_actions.card_controls`:

| Card | Buttons |
|---|---|
| Limit, refused turn (core) | Switch to <model> for each row of the runtime's own model list but the one in use and the capped one, Switch runtime, Retry now, Refresh options, Restart core |
| Limit, refused turn (worker seat) | Retry now, Refresh options; no model switch (below) |
| Limit menu (`/rate-limit-options`) | every choice the menu shows, in its own words, but a purchase or a model switch (keystrokes), Refresh options; the core also gets Restart core |
| Paused by the relaunch hold | Retry now, Switch to <model>, Switch runtime, Refresh options |
| Other blocked prompt (core) | Refresh options, Restart core |
| "This session belongs to another account" (core or worker seat) | Continue, and don't ask again (the same verified answer the monitor gives, for exactly the account and organisation the card names, `delivery.session_account_gate`, choosing the screen's "don't ask again" row where it is drawn and the account has no organisation, else the copy row, whose screen names the organisation; the owner's consent for that pair is kept for every session on this computer), Continue this once (the copy row), Leave it (nothing pressed); never Escape, which exits the CLI on that screen |
| Crash loop (`core_crash_loop`) | the core: Restart core; a stopped service: none (only an app restart clears it) |

No card offers a purchase or an account change: a step-up id (`buy_credits`, `add_account`,
`switch_account`) is offered only once its confirmed flow exists (`recovery_actions.STEP_UP_READY`,
empty today), and the card copy names only the buttons it carries. `Open terminal` stays last, as
the client-local action.

**The runtime's own options.** The model buttons are the rows of the runtime's own model picker
(`src/runtime_models.py`): Claude Code's `/model` menu or Codex's model list, read whenever it is
on the core's pane, recorded in `state/runtime-models.<runtime>.json`, and labelled as the runtime
labels them with the model and version each runs ("Sonnet 5 (1M context)", "Haiku 4.5"). The card
also names every row, marking the one in use and the one that hit its limit. The executor accepts
`switch_model:<key>` only for a row of that same list and sends the model that row runs through
`scripts/switch-model.sh`, so the button, the switch and the receipt name one model. No list read
yet means no model button; the card says to tap Refresh options. Refresh options (owner-initiated)
closes the card; the next tick reads the pane again and posts a new card (a usage-limit card is
rewritten in place instead, see "One message per limit episode" below), and on a core idle at a
limit refusal it types `/model` once, reads the picker on the next tick and dismisses it with
Escape (nothing chosen, no card for that picker). The monitor never types into the pane to read
options unless the owner asked. A menu choice is delivered by the keystroke driver into that same
menu: if the screen changed since the tap, nothing is typed. The record publishes the same lists:
`switch_models` (keys), `model_labels` and `menu` (the runtime's words, at most 8, never a
purchase).

A Claude pool worker's limit card offers the same rows, less the model that worker runs. A tap
switches it in place with `scripts/switch-model.sh <model> --confirm --target worker --shared-folder`,
as its own model card does: the core starts on its own pick, so its model does not change. The CLI
takes no `/model` under its limit menu, so a worker's menu is dismissed first with one Escape (never
on the session-account screen), and the switch runs only once the menu is gone. A wait-for-the-reset
banner still up after the switch gets one Escape too, and `continue` follows once the worker is idle, unless it was already
working again when the tap ran. With no list read yet, the card points to Change on the Model row in its
profile (`hitl.recovery.SEAT_MODEL_SWITCH`), as the text notice and its reply do. Codex rows are shown
but not switchable yet.

A tap goes through the HITL reply handler (owner only, the card's own room, revision and guard)
to `state/recovery/actions/<hitl_id>.json`. The monitor watching that card's session runs it
(`src/recovery_actions.py`): once, within 10 minutes, only an id the card offered and the
runtime carries out, with fixed argv, never what a subprocess printed. It writes the receipt to
`state/recovery/receipts/<hitl_id>.json`, one line to `state/recovery/audit.jsonl` (who, what,
session, outcome) and edits the card in place. A tap on `add_account` or `switch_account` (from
a card posted before they were withheld) is refused until the confirmed, re-authenticated sign-in
flow exists; a worker seat's card never runs `switch_model`, `restart_core` or `switch_runtime`.

A tap from anyone but the owner runs nothing, leaves the card as it was and posts nothing in the
room. On a card this store holds, tapped in the room the card was posted in (its requirement's
`room`, else its projection's), it adds one `state/recovery/audit.jsonl` line, `outcome: refused`
and `reason: not_owner`, with the `hitl_id`, the `action_id` (only an id the card offered, else
empty), the tapper's mxid as `sender` and that `room`. That line is written once per card and
tapper, so repeated taps add nothing. A tap from any other room, or on a card with no known room,
is not recorded; nor is a typed label from a non-owner, which is a message, not a tap. Every audit
writer (the bridge and the recovery executor, in either copy of `hitl/recovery.py`) reads, dedupes,
appends and trims under one lock on `state/recovery/audit.lock` (`file_lock.locked_file`: `flock`
on POSIX, `msvcrt` on Windows), so concurrent writers neither lose nor duplicate a line. A failed
trim keeps the appended line and is only logged. The audit feeds neither the card, the heartbeat nor `core_recovery.v1`: it is the local
record the owner or Sutando reads on the host.

**One card per incident.** After an action the card stays open with its outcome ("Switched the
core to Opus 5.5; checking that it is working again."). It closes, with "It is working again."
and "✓ Done.", only once the session is seen unblocked. Still blocked a minute after a done
action, the same card says so once. A later tick that still sees the block finds that card and
posts no other, and no action asks again until the state changes. While the monitor raises
cards, a paused seat or live core gets no text notice too: the card is the incident's one
surface. A relaunch-hold card whose retry time moves is edited in place.

**A sign-in to another account while the core waits on its limit.** Claude Code picks up a sign-in
another session made in the same folder on its next request, unless the folder holds a stored
sign-in file (`.credentials.json`, only checked for, never opened). A core parked at its limit sends
no request of its own (the change stops its automatic continue), so its monitor types one `continue`
into its pane through the one guarded sender (`scripts/tmux-send-line.sh --refuse-if-pending
--require-stopped`, which re-reads the pane under its send lock and types the line and Enter only into
an empty composer that still waits on the limit or shows the stopped line): only when the pane
waits on the limit alone at an empty composer (`pane_gate.limit_holds`) or shows the CLI's "Automatic
continue stopped · your login changed or ended" line at one (`pane_gate.stopped_by_sign_in`), the
folder's sign-in has switched, and no continue was sent for that switch yet
(`core_limit_hold.claim_account_continue`, `state/core-account-continue.json`, claimed before the
send and given back when the send fails). Each change of a folder's sign-in is one switch (`core_limit_hold.observe_switch`: `state/core-signin-switches.json`, a number per folder, bumped by every monitor tick and pool pass that reads the folder's account differing from the last one seen; a folder first seen on another account than the session launched on counts as switched). The core is judged by the switch, never by its launch record, which an in-place switch does not change, so a switch back to the launch account (A→B→A) and a repeat (A→B→A→B) each count. A stopped session is owed one `continue` per switch: on the CLI's stopped-continue line always, on the wait banner alone only within `SWITCH_FRESH_S` (30 minutes) of the switch. After typing the line the sender reads the pane once more and presses
Enter only onto exactly that line on a pane that still waits on the limit or shows the stopped line
(else exit 9, "typed, not sent"). Before it types and before each Enter it asks one question of one fresh screen
(`pane_gate.may_key`): the composer holds exactly what it must, the pane still waits, the cursor is in the box, and only
rows Claude Code is known to draw stand below it (`pane_gate.unknown_below`: status and mode line, helper list, a limit it waits out; exit 11
before typing, naming the first other row), so a dialog nobody has seen yet is never answered. Any failure after the line was typed is exit 125. When typing the
line itself may have gone or not (exit 125; exit 1 of the fenced write is that nothing went), the sender re-reads the composer (bounded) and backspaces what is
there only if the composer was empty before, now holds nothing but a prefix of the line, and is still
in focus (the same pane, out of copy mode, no dialog or picker below the prompt, whatever its clocks and counters
say, the cursor where it was read, re-checked by tmux as the keys go); otherwise the draft is left, and a mode is never left for it. The exit is unchanged. A line
that stands there later is taken out only while it is there whole: a beginning of it is a person's. The claim and its settling
run under one lock, so overlapping monitors claim a switch once and tell the owner once, and a claim
is made only for the folder's latest recorded switch, checked under the switch record's lock. Only an exit the
sender gives before typing anything (2 to 8, and 11) gives the claim back (`pane_gate.send_verdict`); every
other outcome, an undocumented exit included, keeps its claim as `unknown`, is typed once more at most (20 seconds
later, while the core still stands there at an empty composer), and
tells the owner once in the DM that it couldn't confirm the core received `continue` and to send
the core a message if it still shows its limit. Only a confirmed send is reported as answered.
The limit menu takes no typed line, so a core on it is left to its usage-limit card. The core is never restarted for it. With a
stored sign-in file nothing is typed: the core's own switch path applies. A passive monitor
(`--no-auto-answer`) and a worker seat's monitor never type it (the worker pool sends a seat its own).

**One message per limit episode.** A usage-limit card (the monitor's card for a session at a
limit screen, core or worker seat) is one message for as long as the limit stands on the pane. A
tap that does not end the episode never closes it: Refresh options, a refused or failed action, a
tap that went stale or was interrupted, a block still there a minute after a done action, and a
menu choice whose menu changed all put the same card back to `pending` as a new revision
(`recovery_actions.ask_again`), with the tap's outcome as its last line. The next tick rewrites
its text and buttons from the screen (`recovery_actions.reread_card`), so the owner's message is
edited and no second message is posted. A tap on an earlier revision is stale, as before.

A kept card takes the same button more than once, so the executor acts on the tap, not only on
the card. The reply handler records the revision the accepted tap answered
(`HumanRequirement.accepted_revision`) and the hand-off carries it as `expected_revision`. A
hand-off runs only when its revision is the one the card accepted. A hand-off of any other tap
(one made before the card last asked again, or one that is not the tap the card is running) is
never run and never changes the card or its receipt; it adds one `stale` audit line.

**Words typed with a tap.** The monitor reads the button only, so words the owner types with a tap
on a card about a session (`<label>: <words>`, or the client's `answer`) go on to the core as his
message, after the same owner, tier and room checks, naming the card, the button and the session
(`hitl.replies.owed_words`, `last_words`). The button runs as usual. On the core's own card the
message waits in the task queue the core reads when it is back, like any message sent meanwhile. The
card keeps the ids of the taps whose words it took (`words_from`), so a tap served again neither
presses the button nor asks a second time; only a hand-off the bridge stopped before writing is
written again, and the monitor runs one tap once. If the card had changed, the words still arrive and say
that the button did nothing.

A receipt names its own tap: beside `action_id` it carries the optional field `tap_revision`, the
card revision the tap answered, written in the receipt's one atomic file (left out when the
hand-off named no revision). The receipt an earlier tap left therefore never makes a newer tap look
answered, and a monitor that stopped right after saving a receipt finds, on restart, a receipt
that says whose it is: the action is not run again, the receipt is not replaced by a failure, and
the card takes the receipt's outcome ("This was done before I was interrupted." when a done
receipt has no sentence). A receipt with no `tap_revision` is read as before, as its card's
receipt, unless the card asked again after it was written. A card that records no accepted
revision (a reply handler still on older code) is held to the same rule by the revision it last
asked again at: a hand-off made before that is never run.

An action that finishes in a detached child (Restart core, Switch runtime, Retry now on a live
core, a worker's restart, and a worker's Escape while its restart is still owed) is only started
when its receipt is saved. That receipt is `done` with the optional object `pending`: what the
executor still has to check (the detached action's key, the hold to put back, the fallback owed).
The card shows no result while `pending` stands: one rule (`recovery_actions._pending`) decides it
for the receipt on disk and for the card, so the two never disagree. Once the child's result is seen, the receipt is
rewritten without `pending`: unchanged when it succeeded, `failed` with its sentence when it did
not, and the same card says which. A monitor that stopped after saving a pending receipt takes
the check back up from the receipt on restart ("This was started before I was interrupted;
checking that it is working again."), never runs the action again and never shows it as done
before the child answers.

When the limit leaves the pane the card
closes as any other does, with its one "Cleared" notice. Cards that are not usage-limit cards
(an unread prompt, the relaunch-hold card) still close after a tap that did not take and are
replaced by a fresh card.

Retry now on a live core or worker seat lifts its hold only for the restart and puts it back
(`core_limit_hold.reinstate`) when the restart fails, so the card says it is still paused. The
owner's bare "retry now" records the restart's dispatch before the detached child starts; the
child lifts the hold, runs the restart, records the outcome on the action and puts the hold back
on failure. A dispatch whose child never said it started within 60 seconds is reported once, and
the hold stays in force.

A held worker whose session is still alive is woken in place first: Retry now lifts its hold,
presses Escape and sends `continue` once the composer is idle, keeping its turn and context. Only
if the seat is still blocked `VERIFY_S` (60 s) later does the monitor fall back to the restart
below, and the same card says "Still blocked; restarting this worker." The receipt's `recovery.path`
and the audit line's `path` record which way it went: `esc`, `restart` (the session did not take
the key) or `restart-fallback`.

A worker's restart is its pool's `--retry-cmd` (`pool_manage.py retry`): the verb hands the restart to a detached child in its own session and returns, since the take-down
closes the input watcher's own session; the child never leaves the seat paused and tells the
owner when the restart did not happen. The card says "checking" until the seat is seen working;
after an action that did not report done, it says "The block has cleared.", never "It is working
again."

The bridge logs `heartbeat carried core_recovery.v1: state=<state> incident=<id>` once per change
of the record the broker accepted, so a live run can see the record leave the Mac.

## Contract fixtures

`contracts/core_recovery.v1/{heartbeat,heartbeat.codex,heartbeat.session_account,heartbeat.stop_open,action,receipt}.json` are literal bodies, copied
byte-identical into the backend and the clients. `receipt.json` is the receipt as first
contracted and stays byte-identical; a reader must still accept it. `receipt.tap.json` is the
shape written today (the same body plus `tap_revision`), and `receipt.pending.json` is a started
detached action (plus `pending`). Both fields are optional, and a reader that does not know them
must ignore them. The engine copy is the source of truth; the tests
assert the writer produces each heartbeat fixture's `health.recovery` block, the HITL wire parses
`action.json`, and `receipt.json` uses the shared vocabulary.

Show the record as it would be written now: `python3 src/core_recovery_state.py show`.
