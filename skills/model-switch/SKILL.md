---
name: model-switch
description: "Change the core's model without the CLI: send /model to the live core's pane through the shared sender, wait for the CLI to accept it (answering its confirm dialog only under --confirm), record only once accepted; persistence is the CLI's own. A pool worker's session is switched only while it runs in a Claude folder of its own, and recorded per worker."
user-invocable: true
---

# model-switch

`scripts/switch-model.sh <model> [--dry-run] [--confirm] [--accept-timeout S] [--target core|worker]` — `<model>` is one of the
CLI's aliases (`default|opus|sonnet|haiku|fable`) or a `claude-*` id, either with an optional `[1m]`
tag (`default` takes none);
anything else is refused before any write (exit 2).

Order, under one lock per brain (`<workspace>/state/.model-switch.lock`, held across preflight, send,
observation and record so overlapping switches linearize): (1) preflight through the shared sender
(`scripts/tmux-send-line.sh --dry-run --refuse-if-pending`) — refuse on an unresolved runtime (exit 4) or
when the core's input box carries text (exit 5) or a question or a menu is open on its screen (exit 19), nothing written; exit 3 when no live pane exists;
(2) count the `Set model to` lines already on screen (`scripts/pane-observe.sh --count`), so a stale
acceptance from an earlier switch cannot pass as this one; (3) `/model <model>` + Enter through the
shared sender; (4) **wait for the CLI to accept**: a NEW `Set model to` line is the switch. A `[1m]` switch the CLI answers without naming the context size (Claude Code 2.1.322: "Set model to Sonnet 5.5 and saved as your default for new sessions") counts only when that line is new and the runtime's `settings.json` was saved after the send and names exactly that model (`pane-observe.sh --settings`); a line stating another size never counts. A warm
core (cached conversation) first shows *"Yes, switch / No, go back"*; with `--confirm` — pass it on
an owner instruction, the flag is the authorization — the helper answers Enter once and waits again;
without it the dialog is cancelled (Escape) and the script exits 6 with nothing recorded. Either key goes only while that
question, about that model, stands on a screen read right before it (`scripts/switch_question.py`); once it is gone nothing is pressed. No
acceptance within `--accept-timeout` (default 20 s) is exit 8, nothing recorded. (5) Only then record
`<workspace>/state/model-switch.json` `{model, previous, previous_source, accepted, confirmed, ts, by,
settings_read}` — `previous` from the runtime's `settings.json`, else the last record (the CLI does not
persist every `/model` pick, so the file can lag the live session), else null.
**The script never writes `settings.json`: Claude Code's own `/model` persists the choice there**
(measured 2026-09-04: the key changed hours into a session with no repo writer). Measured the same
day on a live core: the send alone exited 0 while the CLI sat at the confirm dialog and the model had
not changed — which is why the send is treated as initiation and the record follows acceptance.

**`--offline` (core down).** With no core process for the session there is no CLI to take `/model`,
so `--offline` writes `model` into the runtime's `settings.json` (other keys kept) and records
`model-switch.json` with `accepted: false`; the core starts on it at its next launch. It is refused
(exit 9) while a `claude` process named for the session runs (the launcher's own test, from
`src/agent/claude/cli/session-launch.sh`; the tmux server, whose argv also names the session, is not
a core), and never overwrites a settings file it cannot read (exit 1). The launcher's provider-limit
hold uses it for the owner's "switch to <model>" reply.

**Held for a provider limit (no flag needed).** When no core process runs and
`src/core_limit_hold.py held` reports a hold in force, a plain switch (the desktop's Model picker)
takes the `--offline` write, releases the switch lock, and starts the core through
`src/agent/start-cli.sh` (`--launcher` overrides it), whose limit gate lets a launch on another
model family through. Exit 0: the core is starting on the new model; exit 10: the model is set but
the launcher did not start the core (its reason and log path on stderr). Without a hold, a down core
is never started from here.

**A picker left on screen.** Right before the send the script writes an attribution record through
`src/self_opened_gate.py` (`<workspace>/state/self-opened-gate.<session>.json`) and clears it once the
CLI accepted or the script cancelled its own dialog. On exit 8 the record stays, its claim window
closed a few seconds after the exit (a `/model` the owner opens after that is never attributed to the
script): if the send left a picker up (e.g. *"Enter to set as default · s to use this session only ·
Esc to cancel"*), the core supervisor (`src/core-input-watch.py`) presses Escape once after it has sat
unchanged for `MODEL_SWITCH_PICKER_DISMISS_AFTER_S` (manifest default 300; env, then
`--picker-dismiss-after`, override; 0 = never). A picker first seen outside the record's claim window, one someone is moving
through, a picker with no record (a human opened it) and any usage/spend gate are never touched; until
then the owner's chat card can still answer it.

Defaults come from the runtime descriptor (`sutando-config.sh runtime`: `brain`, `socket`,
`session`); `--brain/--socket/--session/--descriptor-file` and `SUTANDO_TMUX_*` are explicit
overrides.

Python comes from `sutando-config.sh python-bin`, never bare `python3`. The core-side entry
`scripts/switch-model.sh` only execs this script. An owner message like "switch model to opus" is
handled by running it; the dashboard's Quota tile shows the model the proxy then sees.

## A pool worker's session

Claude Code's `/model` saves the pick as the default of the Claude folder the session **runs in**
(this CLI offers only "Yes, switch / No": there is no "this session only"). A pool worker normally
runs in the core's folder, so a switch typed into its pane would change the core's default and every
other worker's. So the script first tells whose session it targets (`scripts/worker_target.py`):

- **The core's** (any session that is not a worker's): everything above, unchanged.
- **A worker's** (`sutando-worker-<worker id>`, from `--session` or the session's own
  `SUTANDO_TMUX_SESSION`): switched only while its running session uses a Claude folder of its own
  (`skills/worker-pool/scripts/worker_claude_folder.py`, `<core folder>-workers/<worker id>`). What
  is checked is the pane the send reaches, not a name: the one pane that session has on the selected
  tmux socket (several panes, or no such session there: refused), its process and any `claude` child
  of it. A same-named session on another tmux server never counts. Each of those processes must
  carry that session's name and one `CLAUDE_CONFIG_DIR`, read from the running process, not from
  disk. That folder must be the worker's own slot: a real directory, in a real `<core folder>-workers`
  directory, with a `settings.json` of its own. A slot (or the directory holding the slots) that is a
  link is refused wherever it points, another worker's folder and the core's included. The core's
  folder, any other folder, no Claude process in the pane or an environment that cannot be read is
  **exit 15**: nothing sent, nothing recorded; the message says to give the worker its own folder
  (`worker_claude_folder.py ensure <core folder> <worker id>`) and restart it. A folder made while
  the worker runs is not in use until that restart.
- **The pane must stay the one that was checked.** The check is repeated right before the send,
  before the confirming Enter and before the record; a different pane process or folder is exit 15
  with nothing recorded. The send, the confirming Enter and the cancelling Escape are also bound to
  the checked pane pid in tmux itself (`--expected-pid`, through `scripts/tmux-send-line.sh` and
  `src/tmux-pane-keys.sh`), so keys never reach a pane replaced after the last check (exit 7 on the
  send, 8 on the Enter or Escape).
- **What is read comes from that pane too.** The baseline count, the acceptance line and the confirm
  dialog are captured by the checked pane's id (`pane-observe.sh --pane <id> --expected-pid <pid>`),
  never by session name, and only while that pane's process is still the checked one (its pid is
  read before and after each capture in one tmux command list). Text on any other pane, or on the
  pane after its process was replaced, never counts: a lost or replaced pane is exit 15, nothing
  recorded.
- **Not told apart** is **exit 14**, never a switch of the core: a worker session naming no worker
  id; a session and a `SUTANDO_WORKER_ID` that name different workers (pass `--session` to name the
  one meant); a worker's session (`SUTANDO_WORKER_ID` set) whose target resolved to the core's;
  `--target` contradicting the session. `--target core` from a worker's session switches the core on
  purpose.

A worker's switch runs the same preflight, send, acceptance and confirm steps, with its own lock,
and records `<workspace>/state/workers/<worker id>/model-switch.json` (the core's fields plus
`worker`; `previous` and `settings_read` are the worker's own `settings.json`). It then keeps the
worker's launch pick in step (`skills/worker-pool/scripts/worker_model.py set`; `default` drops the
pick), so the next start does not undo the switch. It never writes `<workspace>/state/model-switch.json`,
the model card's state or the core's `settings.json`. `--offline` is the core's (a worker: exit 2),
and a down worker is never started from here. A picker a worker's switch leaves on screen is not
dismissed by the core supervisor, which watches the core's pane only.

**`--shared-folder`: a worker in the core's folder, switched in place.** With this flag a worker whose
running session is in the core's Claude folder (`worker_target.py shared`, the same pane, process and
environment checks) is switched too, without a restart, under the core's switch lock as well as its own.
The CLI saves the pick as that folder's default; nothing of ours writes that file. Every session starts
on an explicit model instead: the core on its own pick (`src/core_model_pick.py`, `<workspace>/state/core-model`,
written by every core switch, `[1m]` and `default` kept exactly; passed as `--model` by
`src/agent/claude/cli/start-cli.sh`), a worker on its launch pick, and a worker with none on the core's
(recorded as its pick at that launch). Before the first such worker switch the folder's default as it was is
kept as the core's pick when the core has none. What remains: a plain `claude` started by hand in that
folder starts on the last pick of any session.

`--dry-run` prints the session kind (`core`, `worker (<id>)` or `unidentified`), the record path and
whether the switch would be refused (with the exit code), and exits 0 without sending.

## A Codex core

The runtime is resolved first (fail closed, exit 4), and on `codex` the name must be a Codex model
slug (`src/codex_core_model.py check`: letters, digits, `.`, `_`, `-`; a Claude alias or `claude-*` id
is exit 2). **Core and worker models are separate**: the pick is never written to the shared
`CODEX_HOME`'s `config.toml`, which the pool's Codex workers read. It is recorded core-only in
`<workspace>/state/model-switch.json` with `runtime: "codex"` (`{model, previous, previous_source,
runtime, accepted, applied, ts, by}`; a record without `runtime` is a Claude core's and is never read
as a Codex model). Nothing is typed into a pane. Under the same lock:

- the core is an app-server seat (a live `codex-seat` window): `applied: next-turn`, `status: pending`,
  **exit 12**: saved, not switched. Say it as pending ("I'll try X on my next task"), never as switched.
  The task that tries it is on it from its start: the seat then sets `running` in the record, and
  `python3 src/codex_core_model.py in-use --state-dir <workspace>/state` (what the model card reads)
  names the pick for as long as that task runs. Asked which model you are on during that task, answer
  with `in-use`, not with `working`: "I'm on X for this task; it is confirmed when the task completes".
  The seat (`src/agent/codex/app-server/seat.py`, core seat only) always launches on `working`, the
  last model Codex took. Before a turn it reads Codex's own `model/list`: a pick that is not in a
  complete, well-formed list is `rejected` without being sent (a partial list is no verdict). No pick
  is tried until the model to go back to is known (the launch model, or Codex's named default). Otherwise it passes the pick on that `turn/start`, and a completed
  turn makes it `accepted`. Either verdict reaches the owner as a proactive notice. Nothing else
  rejects a pick: an error answer, a failed turn, a timeout or an unreadable list is no verdict, the
  turn reruns on the model before it (Codex's default named explicitly when the seat had none), and
  the pick stays pending, tried at most twice per seat. After the second try it is `unconfirmed` (not
  a refusal): the core stays on `working`, the owner is told once, and picking it again retries. An explicit `SUTANDO_CORE_MODEL` launch
  outranks a pick saved before it (`SUTANDO_CORE_MODEL_REV`).
- the core is a Codex TUI: `applied: next-start`, `accepted: false`, **exit 11** — saved, the running
  TUI keeps its model until its next start (owner-gated `bash src/agent/codex/cli/start-cli.sh
  --restart`).
- no core runs: `applied: next-start`, `status: pending`, **exit 13**: saved, applies at the next core
  start. Say it as saved, not switched.

`src/agent/codex/cli/start-cli.sh` launches the core with `-m` from the record whenever this launch
sets no `SUTANDO_CORE_MODEL` (an explicit one wins). The pool's worker launcher reads none of it.

## The model card (`scripts/model_card.py`)

When the owner asks in their DM which model the core is on, or asks to change it without naming one,
post the menu: `python3 skills/model-switch/scripts/model_card.py post --room <the DM's room id>
[--reply-to <their message's event id>]` (`--print` shows it without posting). Its buttons are this
skill's `MODEL_SWITCH_CHOICES` (`manifest.json`, the list the menu-bar app offers), in that order and
under those titles (a Codex core: `MODEL_SWITCH_CODEX_CHOICES` when set, else the models Codex
itself lists in its home's `models_cache.json`, hidden ones left out, by Codex's priority); each carries a slug of its id (`sonnet-1m`), unique on the card, and the exact ids
the card was built with are kept by its event id (`<workspace>/state/model-card-choices.json`). A tap
is resolved through its own card's ids (`sonnet[1m]`), so it never changes the context size the list
names, and it acts only while the list still has that id or `MODEL_SWITCH_CHOICES_BEFORE` names it as an earlier
choice (then it switches to exactly that id). A choice with a version in its id says it in its title, as `Opus 5.6`
(`claude-opus-5-6`) does because `opus` gives 5.5 before Claude Code 2.1.354; a title without a version (`Sonnet`,
`Haiku`, `Fable`) is the CLI's alias and follows it. An entry whose id is not a model name (one
starting with `-`, say) or whose title is too long for a button is left out. The card names the model in
use: the one the core's session reports, else its configured one (`src/core_session_model.py`); the
record in `<workspace>/state/model-switch.json` names it only while it agrees. It is matched to the
list by exact id (an id the list lacks is named as it runs and no button is marked); when nothing
says it reads "the default model". A
card shows up to six models as buttons; a longer list (up to 60) is a row per family ("GPT-6 Sol"),
its levels ("High", "Low") the row's taps, the family in use tagged "In use", so every model is one tap. With no readable list the menu is not posted (`{"status": "failed", "why": …}`: say
the `why`). It goes only to the owner's checked DM. `status` prints the same reading as JSON.

Posting the menu as your own ask of the owner (they did not ask for it)? Add `--asks`: it waits on
them (`pending`) for a day, its buttons act as long, and it is closed under its own id once they press.

A tap is matched by the core's one command (CLAUDE.md, "Card clicks"); when it prints `run:
skills/model-switch/scripts/model_card.py reply`, run that with `--task-file <task file>`:

- `{"status": "started", "event_id": …}`: the switch was started detached (`switch-model.sh <id>
  --confirm --accept-timeout 180`; the CLI takes `/model` once this turn ends) and a card already says
  "Switching the core to X; it takes effect after this turn. I'll confirm here once it has switched.".
  Write `[no-send]` and end the turn. Without `event_id` the card could not be posted: send `say`.
- `{"status": "superseded"}`: a newer tap was accepted while this one waited; nothing was started and
  the card shows the newer one. There is no `say`: write `[no-send]` and end the turn.
- `{"status": "failed", "say": …}`: the switch could not be started; the card already says so.
- `{"status": "say", "say": …}`: the tapped model is the one in use ("I'm already using X. Nothing
  changed."); say that line.
- `{"status": "refused", "why": "That choice is no longer on my list. Ask me for the model card
  again."}`: the list changed since the card was posted, or the card's ids were not kept; nothing was
  started. Say the `why`.
- `forged_or_stale_click`, `owner_words`, `other_card`, `not_a_card`, `refused`, `failed`: as in
  `skills/agent-cards/SKILL.md`.

Each tap is one attempt with its own id (`attempt` in the output): the "switching" card is posted
before the switch is started, so the outcome can only follow it. The detached line runs the switch
through `model_card.py turn --attempt <id> -- <the switch>`: switches run one at a time, and only the
newest accepted attempt's switch runs, so two quick taps end on the model tapped last (an attempt the
record no longer names is not run, and `settle` then posts nothing for it). It always ends in
`model_card.py settle --room <DM> --model <model id> --attempt <id> --rc <the switch's exit code>`, which
saves the outcome in `<workspace>/state/model-card-outcome.json` and then posts it in the same DM: "Switched to X ✓" on exit 0, a
pending card ("Saved, not switched yet: I'll try X on my next task") on exit 12 (the seat's own notice
follows once Codex has taken or refused it), else "I
could not switch to X. I'm still using Y." and one short reason for the exit code (5 unsent text in the
input box, 8 not accepted in time, 3 the core is not running, and so on; an unknown code is "the switch
did not finish"). A post that fails is tried again a few times inside the detached step; an outcome
still untold is posted by the next `post` or `reply` before its own work (`delivered` in their
output). An outcome is told once, and no retry runs the switch again. `reply` records an attempt
before its "switching" card; an untold outcome with a newer attempt after it is marked `superseded`
in the record and never posted, so only the newest attempt's outcome stands for the card. The menu has its own card id: a newer menu retires an older one's
buttons, while the "switching" answer and the outcome (another id) leave the menu acting, since its
buttons stay on the owner's screen. Output of the detached line: `<workspace>/logs/model-card.log`.

One card, updated in place: the "switching" answer is an edit of the tapped menu's own event
(`room.message.edit`, so the event then shows "Model: Switching the core to X…" in place of the
card), and the outcome edits that same event again. A tap adds no message. Only where the edit cannot
be made (a tap with no card event, or the edit refused) are the "switching" answer and the outcome
posted as cards of their own, as above.

### A pool worker's own card

In the owner's checked DM with a pool worker, `/model` gets that worker's card: the worker's watcher
answers it in code (`src/switch_card_intercept.py --worker`, which also runs a tap on it, so a worker
that is busy or at its limit still answers), posted as the worker's own agent, card id
`worker-model-switch`, buttons `card:model:worker:<slug>`. Its model in use is the worker's: its last
accepted switch when newer than its run's launch, else its launch model. A tap runs
`switch-model.sh <model> --confirm --session <the worker's session> --target worker --shared-folder`
detached, then `settle --worker <id>`. Its records are under `<workspace>/state/workers/<id>/`.

## Automatic switch on a usage limit (`MODEL_SWITCH_AUTO_ON_LIMIT`, off by default)

When on (`on`/`off`; a host `.env` value overrides the manifest), a core or worker that stands at a usage
limit is switched once to the next model its runtime offers that is neither in use nor limited
(`src/limit_auto_switch.py`, run by the session's monitor; the capped model and the choice are fixed on the
limit screen and kept across its Escape, and the switch waits for that session to be idle at its composer), and the owner gets one line saying so and how to
switch back. At most one automatic switch per session per five hours (`state/limit-auto-switch.json`): a
fallback that is limited too, or a switch that fails, gets the usual limit card. A limit menu on screen
gets one Escape first. An account switch's own unsent `continue` (recorded, never seen taken, at most six hours
old) is taken out of the input box first, on this path and on a tapped or typed switch; any other text refuses
the switch as before. `switch-model.sh --auto-on-limit-setting` prints the setting. A limit that is one
model's own, while another model is offered, never moves the shared sign-in to another account
(`model_only`), whether this setting is on or off.

**An explicit off.** `off` in the host's `.env` also stops the monitor's answers to Claude Code's own Fable offers (the
refusal that says "switch models with /model", and its "Switch to … and continue" row): the limit card follows
instead. While nobody has set it, those are answered as before.

**Which model.** Never one that can cost extra. The monitor types `/model` once into the empty input box, reads Claude
Code's own menu and closes it with Escape; nothing is chosen in it. A model counts as free only when its whole row, with the
indented lines under it, is word for word one known to be free (`_FREE_WORDS` in `src/runtime_models.py`, read off 2.1.353
and 2.1.358). One line of the menu that is not recognized, wherever it stands, and nothing counts as free. Of those it takes the first in the order of the model card's choices (`switch-model.sh --choices`): the
exact version if listed, else the version of that family the menu lists. In a low window the list scrolls: it is read
once round with Down, one look per key, and put together by its numbers (`src/model_menu.py`); only Down and Escape are ever
pressed there, and Claude Code must say afterwards that it kept the model. A gap, a number with two texts or a changed
window makes it unclear. A row for a model picked by its id, also the bare one ("claude-opus-5-6 ✔ Custom model"), is known only in the exact
form seen, and never free by itself. While the menu is read it is marked as Sutando's own (`src/self_opened_gate.py`), so nobody is asked about it. A
menu that cannot be read (a window under about 80 columns leaves the words out), or one with no free model left: nothing is changed and the owner is told that the
session waits. When Claude Code words a row anew, its fixture and words are added; until then the switch waits for the
owner. A model Claude Code says this account cannot use (exit 16) is skipped for the window and the next free one tried.
A switch that is refused five times, for example because of unsent text in the input box, is told to the owner once per
limit, since no card follows once the menu has taken the refusal off the screen.
Right after a change of the account the limit on screen may be the old account's: for two minutes after the change, or after
the "continue" sent for it, nothing is switched, asked or said. Then it goes on only when that continue went out or the
session made requests since, else half an hour after the change. A change in the middle of a switch ends it without a word.
A changed sign-in that nobody has recorded counts from when it was first seen, also across a restart of the monitor; several
of them in a row keep it quiet for ten minutes at most.
The account card and a worker's "has stood still" card come once the two minutes are over, and say when the limit may still
be the previous account's. All of it is counted by the monitor's own running time, so a clock that is set changes nothing.
The switch itself is made only for the account it was decided on (`switch-model.sh --expect-account`, exit 18: the sign-in
changed before the key, and none went); one that changes right after the key is named in the message.
Claude Code's own Fable refusal ("switch models with /model") goes the same way, unless the owner said off.

The monitor reads the setting and the choices from the host's `.env`, then the manifest, never from its own environment:
the launcher copied those in when the session started, so a later change would not show. Asked by hand,
`switch-model.sh --auto-on-limit-setting`, `--auto-on-limit-owner` and `--choices` read the `.env` first too, and say on
stderr when the session holds an older copy. Before the menu is opened and
before the switch the setting is asked again and the session's model compared: turned off, or another model picked
meanwhile, ends it. A switch refused before anything was typed
(exits 3, 5, 14, and 17 with `--tell-unsent`) is tried again up to five times, 30 seconds apart, and does not use up
the window; any other failure does. The limit card says what was tried. When the monitor is restarted in the middle of a
switch, the refusal is off the screen and no card follows: the next monitor tells the owner once that the session waits,
while nobody went on there, and switches nothing. `python3 src/limit_auto_switch.py read-menu --session <tmux session> --workspace <workspace>` reads the menu
of an idle session the same way, prints every row and what counts as free, and chooses nothing. `python3 src/limit_auto_switch.py status`
reads, and only reads, what a limit would do now for each session.
