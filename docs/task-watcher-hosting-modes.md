# Task watcher hosting modes: session watcher, standby, supervisor

One inbox (`<workspace>/tasks/` for the core; `<workspace>/deliveries/<id>/` for a pool worker) is
meant to have **exactly one announcer** in steady state. Two things can host that announcer, and the
watcher itself refuses to double an inbox at its own startup (`inbox-holders`, below), so no
launcher or instruction has to get the check right. The remaining exception is that a handoff can
produce two notifications for one pending task; it is named under "Known issues and gaps" with the
issue that closes it. This page is the design as it stands on `main` after #4477, #4585 and #4602;
the behaviour is pinned by the tests named at the end.

On native Windows, a shell watcher PID cannot establish Windows process identity.
The Task Watcher badge reports `unknown` and a bound room stays reserved.
Interactive pane typing declines a lease for the same reason. The journal clears a lock only
when its native writer is confirmed dead. A busy file or uncertain owner makes it wait.

## The hosting modes

| mode | who runs the watcher | how tasks reach the agent | when it is used |
|---|---|---|---|
| **session watcher, Mod-hosted** (default on Claude seats) | the task-watch Mod inside the agent's Claude session runs `watch-tasks-stream.sh --role session --inbox <inbox>` and restarts it ([below](#the-session-watcher-hosted-by-the-task-watch-mod-claude-seats)) | the Mod submits each `TASK_FILE: <name>` line (with its `QUEUE:` line) to the session as a message | whenever the launcher installed the Mod and `watcher_rearm.py mod-ready` prints `yes` |
| **session watcher, `Monitor`** (fallback) | the agent's own CLI session, through the `Monitor` tool: `bash src/watch-tasks-stream.sh --role session --inbox <inbox>` | the tool delivers each `TASK_FILE: <name>` line straight into the session | a Claude seat without the Mod, or whose Mod refused, never loaded or gave up (`mod-ready` prints `no`) |
| **standby** (external) | `task-notifier-supervisor.sh`, running in the tmux session `<core>-watcher`, starts `task-notifier.sh`, which runs the same watcher script untagged as its child | the notifier types one instruction line into the core's tmux pane: `Sutando task ready: <file>. Read <tasks>/<file>, follow CLAUDE.md, complete the task, and write the result to <results>/<file>.` | whenever no session watcher covers the inbox: before `/startup` finishes, after a session watcher dies, when the core cannot run `Monitor` |

The watcher script decides everything about a task (routing through the task-event handler, priority,
dedupe, holds); the notifier only executes what the watcher announces (#4561). So the modes differ
in how an announcement reaches the agent, never in what is announced.

## The tag, and why it matters

A session watcher is started **tagged**: `--role session --inbox <inbox>`. The tag is how every other
party sees it:

- `src/watcher_identity.py role-present session --inbox <inbox> [--ready <state dir>]` answers
  `yes` / `no` / `unknown` for that inbox from one `ps` snapshot. With `--ready`, a process counts only
  once the sentinel under `<state dir>` names its pid.
- `src/watcher_identity.py standby-present --inbox <inbox>` answers the same for any watcher on the
  inbox that is **not** session-role: the external standby, or an untagged one.

An **untagged** watcher (the positional form `watch-tasks-stream.sh <inbox>`, which is how the standby's
notifier and, today, a pool worker's watcher run) is invisible to `role-present`. That is by design for
the standby, and it is the known gap for anything else: see "Known gaps".

The sentinel is `<workspace>/state/watch-tasks-stream-<agent id>[+<instance id>].pid`
(`util_paths.watcher_sentinel_path`): one file per instance on a pool host, holding the pid of the
watcher that stamped it.

## Readiness: the session watcher proves it can deliver before the standby leaves

A watcher process that exists is not yet a watcher that delivers: `fswatch` has to be running and
routing events to it. So the session watcher, before it stamps its sentinel, writes a probe file
`.ready-<pid>-<n>` into its inbox and waits for that file's event to come back through `fswatch`;
only after the round-trip does it stamp `<pid>` into the sentinel. `role-present --ready` is therefore
the question "is a session watcher on this inbox able to deliver right now?", and it is the question
the supervisor asks.

Events that arrive during the probe window are buffered and replayed **before** the startup sweep, in
`fswatch` order, so a task never sees a handler config that was published after it (#4585).

## The supervisor's contract (`task-notifier-supervisor.sh`)

The script is `src/agent/codex/cli/task-notifier-supervisor.sh`; despite the directory it is
runtime-agnostic (parameterised by `SUTANDO_NOTIFIER_SCRIPT`), and the Claude launcher pairs it
with the Claude notifier. Started by the launcher (`start-cli.sh`) for the core's inbox, in tmux
session `<core>-watcher`; the supervisor, the notifier and the standby watcher all live in that
session, so nothing that runs inside the core session may kill it (#4585 removed the one kill that
did).

1. **Standby.** Poll `role-present session --inbox <inbox> --ready <state>` every `ROLE_POLL` (5 s).
2. **Arm.** After `GRACE_PERIOD` (45 s) of continuous `no`, start the notifier, which starts the
   untagged standby watcher. The inbox is now announced through the pane.
3. **Stand down.** The moment the verdict is `yes` (a session watcher has proved readiness), stop the
   notifier and its watcher. The session watcher does not kill anything itself; it waits up to
   `SUTANDO_STANDBY_STOP_TIMEOUT` (15 s; 45 s on Windows) for the standby to be gone, then runs its startup sweep.
4. **Re-arm.** If the verdict returns to `no` for `GRACE_PERIOD` again (the session watcher died, the
   `Monitor` expired), arm again. The supervisor is the recovery owner; its pid does not change
   across handoffs.

Measured on the Pro host on 2026-09-22 (the #4585 witness, live core, no restart): standby armed at
50 s; handoff to the session watcher 18 s after it started; a task answered 12 s later with the
notifier typing nothing; after the session watcher was killed, the standby was re-armed in 51 s under
the same supervisor pid; the second handoff took 12 s.

## The session watcher hosted by the task-watch Mod (Claude seats)

A task can be announced twice: the standby has typed it into the session, and the session's own
watcher, which starts a moment later, finds no result yet. So when a session was already told about a
task and it is still open (its phase in the activity record is `RUNNING`), the watcher prints
one more line below `TASK_FILE:`, in either hosting mode: `NOTE: you may already be working on this
task. If you are, go on and do not start it a second time. If not, do it now.` The same line comes
when a watcher is started again, or after a restart of the core, and it is just as true there. A pool
worker's tasks don't get it: the router marks them before the worker hears of them. The Mod keeps the
line with its task when it names the task in the middle of a turn.

A `Monitor` ends at its 30-minute timeout and the session has to re-arm it. On a Claude seat the
same session watcher can instead be run by a Claude Code Mod, `src/agent/claude/task-watch-mod/`:

- At `session.start` it asks `watcher_rearm.py watch-argv` for the command (the same inbox the Stop
  hook checks; a worker's `SUTANDO_WATCHER_CMD`), asks `watcher_identity.py role-present session
  --inbox <inbox>`, and spawns the unchanged `watch-tasks-stream.sh <inbox> --role session --inbox
  <inbox>` only on `no` or `unknown`. The script keeps priority order, the queue count, the standby
  hand-off and its own holder check.
- Each `TASK_FILE: <name>` line, with the `NOTE:` line (below) and the `QUEUE:` line that follow it, is submitted with
  `$.prompt.submit`, so the session gets the text a `Monitor` notification carries. Nothing else is
  ever submitted: only a plain file name (or an absolute path ending in one) passes, the Mod never
  reads a task file's body, and the session still reads the task's headers (`access_tier`, sender,
  HMAC) from the file itself. While a turn runs, announcements wait and arrive together when it ends.
- **The human owner's tasks also reach a running turn, after its next tool call.** For a main-loop
  `tool.call` (never a subagent's), `src/task_watch_owner.py` reads each held task through
  `task_envelope.attested_task_headers` (headers below `task:` count only in a signed gateway task) and
  answers `owner` only for `access_tier: owner` from a person's channel (`ag2space`, `discord`,
  `telegram`, `slack`, `voice`, `phone`, `chat`) whose sender is not an agent and that is not the
  bridge's own event (`interaction_type: system_event`: the end-of-call task a voice session or a
  phone call leaves). One bridge event also answers `owner`: an s.space schedule's run
  (`source: ag2space`, `event_type: schedule.fired`) at `access_tier: owner` whose `user_id` is a person
  or the receiving agent itself (`receiving_instance`, the account a schedule the agent created runs
  as), so the owner's own scheduled job is not held for the turn's end; cron, health-check,
  API, connector and other machine tasks keep the turn-end submit. Those still `pending` by
  `task_disposition.py` are named in one line attached to that tool's result as `context`
  (`delivered mid-turn via tool result: <names>` in the trail) and leave the buffer. When the turn
  ends they are checked again: one answered, claimed or archived in the turn drops out, one still
  pending (deferred) is announced once more. Both checks run from the watcher's own loop as a task
  is announced during a turn, never inside the hook: the hook only reads their answers, so it never
  holds a tool result and has nothing to lose when the person presses Esc. An interrupted tool call,
  a standing Stop, a resend in wait, a task not yet checked, and the task the turn was submitted for
  are not named; each such pass writes one `mid-turn: nothing named (...)` trail line.
  Delivery waits for the tool call in flight, so a long command or subagent run delays it.
- **A task already handled is not announced.** Right before each submit (a first send, a resend, and
  what a turn or a standing Stop held) the Mod asks `src/task_disposition.py` about every task in
  the message, at most four at a time, 10 s each. Only `pending` is announced; `answered`,
  `archived`, `claimed` and `missing` are taken out and named in the trail (`not announced: <name>
  is <word>`). A task that arrives mid-turn is usually handed to the model by the Stop hook and
  answered before the turn ends, and announcing it again cost a turn. When tasks are taken out, the
  `QUEUE:` lines of the ones left are written again: each gets the number of other tasks left in that
  message, and none at 0. With nothing left there is no submit, and the waiting status line is
  cleared. The Mod never decides this itself: a check that fails, times out or prints anything else
  keeps its task, which is announced as before (`task_disposition gave no answer for <name>;
  announced anyway`), and after a whole round of failures the rest are not asked.
- A submit that throws, or that has not settled within 30 s, keeps its announcement: it goes back to
  the front and is sent again (after 5 s for a throw; after 5 s doubling to 5 min for a timeout).
  One submit is in flight at a time and nothing waits on it: the Mod keeps reading the watcher, and a
  completed turn is not held. A timed-out submit that settles during the wait is not sent again; one
  that settles later delivers its announcement twice, the price of never losing one.
  Submits are only issued while no main turn runs, and the 30 s count only idle time: a submit
  overtaken by a main turn is waiting for the session to be idle, not stuck. A subagent's
  `turn.start` / `turn.complete` (they carry `agentId`) never change what the Mod takes as idle.
- A submit that resolves is not yet a delivery: after an interrupt Claude Code answers a submit and
  starts no turn. The announcement is dropped only once a main `turn.start` follows whose text holds
  it (or is empty). If the engine refuses the prompt (`{ drop }`), or no main turn starts within 15 s,
  it is sent again, waiting 5 s doubling to 60 s, for as long as it takes. A main turn with other
  text (the person typed first) confirms nothing: the announcement is sent once more, and a second
  such turn is taken as delivery. A turn that starts after a resend went out delivers twice.
- **A core interrupted at its terminal waits for the person by design; the wait is shown.** After
  Esc or Ctrl+C Claude Code refuses plugin input until the person sends input (a Stop stands), and a
  submit answers `{ drop }`. The Mod then submits nothing and resends nothing: announcements are held
  in order, the status line under the prompt reads `N tasks waiting — type anything to resume`, and
  one toast is shown per wait. The person's next input ends the hold (a `prompt.submit` whose
  `origin.kind` is `composer`, `bridge` or `sdk`), and what was held is submitted once, in order,
  when that turn ends. A turn the engine injects (`scheduled-trigger`, such as a session cron's
  `/proactive-loop`, `task-notification` or `plugin`) does not clear the engine's Stop, so it never
  lifts the hold. Any other main turn, or one with no origin, may try the held tasks once per hold;
  refused for the Stop again, the hold stays until the person's input, so a recurring cron cannot
  make it resubmit and re-hold on every fire. A line the person had queued before they stopped the
  turn runs next, but the engine does not count it as input after the Stop: at the next refusal the
  Mod types the held announcement for them, as it does for a line typed during a turn. A Stop with
  nothing queued is held as above. A hold that keeps tasks waiting for more than 5 minutes
  (`SUTANDO_TASK_WATCH_HOLD_NOTICE_S` sets another number of seconds) writes one owner message,
  `results/proactive-<ms>.txt` through `result_publish.py`, saying messages are held and that typing
  anything into the core terminal releases them; nothing more is sent for that hold, and nothing
  once it ends. The notice is sent at most once per hold per Mod process; a plugin reload or
  restart can send it again. The same status line is shown while submits resolve but start no turn (those are
  still resent). `session.stop` is heard through the group `session.*` and counts from
  `STOP_EVENT_VERSION` on: an engine without the event refuses a Mod that names it, wherever it does so.
- **A turn that ended by itself is no Stop.** The engine can refuse input with the same words after a turn it
  ended on an error. Where the last turn ended as `error` and no Stop stands, the Mod types the
  held announcement once, through the shared sender; nothing more is typed until a turn has answered again.
  If that does not help, or the turn was `aborted` with no Stop heard, the owner's notice says that the turn was
  cut off and that nobody was seen pressing Esc or Stop. On an older engine, and after a reload until a turn
  of the person's or an accepted submit shows that no earlier Stop stands, every such refusal counts as a person's
  Stop, as before. The trail records how the last turn ended and whether a Stop was heard.
- **A Stop of our own is no person's.** `stop_interrupt.py` (agent-activity) presses Escape for a cancelled
  task and then types the next announcement itself, which ends the engine's Stop as a person's input does,
  so the hold above is over in seconds. If that line can't be typed, the hold stays, and the owner is told
  that the session stopped a cancelled task itself and what is in the way. The Mod knows by a mark for this
  pane and tmux server, written within 10 seconds of the end of a turn the engine calls `aborted`; one mark
  is used up by one stopped turn.
- **A session in which no message starts anything tells its owner.** A failed start is a submit the engine
  refuses, one it takes with no turn after it, one that stays open while the session is idle, and a turn
  started by our message that ends with neither a tool call nor an answer, unless the person stopped it. When starts fail for 10 minutes (at least 5
  refusals, or 2 of the others) the Mod writes one owner message, the same way as for a hold: which
  session, how many messages still wait and since when, and what helps; after 3 hours a second and last
  one. What a dead turn took is sent again after 1 and 8 minutes, then every half hour, and after 8 tries every
  3 hours, each message by its own count and alone in its submit, so one passing server fault heals itself; at a
  usage limit once that has lifted. A turn that works brings it back at once, unless the message died more than
  twice while other work went well; after 5 deaths in such a session the owner hears of that message once. One
  answered in words only is sent again three times the same way, then the owner is told. Time behind a running turn, and time the computer sleeps, is not counted. Only a main-loop tool
  call ends the run as working; the owner then hears that it runs again. When none of its messages waits any more the run ends without a word. A Stop
  (above) and a usage limit are not counted: they have notices of their own. The input monitor's
  `state/core-supervisor*.json` tells the account question, a limit and a running turn, and counts only
  while that monitor runs. A plugin reload or restart starts over.
- **A turn cut off in the middle of its work.** When a turn on our message ends as an error after its first tool
  call (a usage limit, a server fault), Claude Code runs no Stop hook, so in an idle session nothing would bring
  the message back. The Mod sends it again after 1 minute, then 8, 30 and 180 minutes, each time after the check
  that its task is still open. The same goes for a message named in the middle of such a turn. Every copy of a
  message that a turn was cut off on, by an error or by the person's Stop, says so until its task is closed: look at what is done, do nothing
  twice, and if all is done only write the result. Which tasks these are is kept in `state/half-done/`, one small record per task
  without its text (`src/half_done.py`), from the moment a tool call names its file or shows its text, so not for one that was only announced: so a session that is started anew, or another one that gets the
  task, says it too, and so does the Stop hook. At a usage limit it waits until that is gone from the screen, at most 3 hours, and uses up no try. After the
  fourth try the owner is told once, and it is not sent again by the clock; it stays open, so the Stop hook hands it over after the next turn that ends well.
- **A task that a background agent works on is not sent.** Before every submit, whatever brings it about, `task_disposition.py --held` says
  `held` while the task has a live delegation marker (`task_delegation.agent_may_be_at_work`) from this session's own process: an older one is a dead agent's. The Mod
  asks each minute, and sends the task with the warning once the marker is over and there is no result. An unreadable marker holds
  for half an hour; when nothing answers at all, a task that may be half done waits ten minutes.
- The engine keeps every open submit and lets it in later, even for a task that is finished by then. After
  one is given up with no turn since, the next copy goes only once a turn has run, or after two hours.
- The Mod keeps a delivery trail in `<workspace>/logs/task-watch-mod.log`: each watcher start and
  end, each announcement and stderr line the watcher printed, and each submit's start and outcome
  (`ok`, `failed`, `timeout`, settled late). The watcher itself appends one line per start to
  `<workspace>/logs/watch-tasks-stream.log`. Neither file is rotated.
- An exit 0 is a hand-off (the inbox is held, or the watcher was told to stop): the Mod polls
  `role-present` every 30 s and starts again once no session watcher holds the inbox. Any other early
  exit restarts after 5 s, doubling to 5 min; after 8 in a row it stops and logs, and the Stop hook's
  unwatched-inbox gate then asks the session for a `Monitor` watcher. Exit 64 (bad arguments) is not
  retried.
- The session's end (not `/clear`, not a resume) kills the one child the Mod spawned, nothing else.
- The launcher sets `SUTANDO_TASK_WATCH_MOD=1` in the session only when it installed the Mod, and
  sets it empty otherwise. `CLAUDE.md`, `/startup` and `/schedule-crons` skip their `Monitor` step
  only when `watcher_rearm.py mod-ready` prints `yes`: the marker is `1` AND a ready session watcher
  holds the inbox (waiting up to 30 s for the Mod's to come up). A Mod that refused (old engine),
  never loaded or gave up therefore leaves `no`, and the session starts the `Monitor` as before. The
  compaction/resume hint and the Stop hook fire on an unwatched inbox whatever the marker; under the
  marker they say the Mod restarts the watcher and ask for a `Monitor` only if `mod-ready` prints `no`.
  The launcher gates the version on the same absolute `claude` path the session runs (the one the tmux
  pane's `PATH` resolves). Claude seats without the Mod keep the `Monitor` path unchanged; Codex seats
  have no `Monitor` and are fed by the supervisor's task notifier.

The switch is per launcher, and both launchers install the Mod by default. `SUTANDO_TASK_WATCH_MOD_CORE=0`
in the core launcher's environment keeps the core on the `Monitor`; `SUTANDO_TASK_WATCH_MOD_WORKER=0`
in the environment of a worker spawn opts that worker out. Either way the launcher installs
the Mod only when `claude --version` is at least `MIN_CLAUDE_VERSION` in
`src/agent/claude/task-watch-mod/hooks/version.ts`; below it, it logs one line and the session keeps
the `Monitor`. The Mod checks the same floor itself.
A core whose Claude quits within a few seconds of starting is started once more with no plugins at all;
that session's marker is empty, so it is on the `Monitor` until the next start, which tries the plugins
again. The reason is on the launcher's stderr and in `<workspace>/logs/restart-attempts.log`.
The worker default covers Claude workers only: `launch-worker-session.sh` hands a Codex worker to
`launch-codex-worker-session.sh` before `add_task_watch_mod`, so a Codex worker keeps the supervisor's task notifier.

### The standby on a Mod seat is alert-only

A Claude seat whose launcher installed the Mod still gets the supervisor, started with
`SUTANDO_STANDBY_MODE=alert` (the core launcher from its own Mod decision; `worker-watcher-supervisor.sh`
from the worker session's `SUTANDO_TASK_WATCH_MOD=1`, so the pool remedy's re-ensure agrees). In that
mode the supervisor never starts the notifier: no task and no nudge is typed into the pane. It polls
`role-present --ready` as before; once no ready session watcher has held the inbox for
`SUTANDO_NOTIFIER_ALERT_GRACE` (300 s), it writes an `ALERT` line to `logs/claude-task-notifier.log`
and alerts the owner: a `results/proactive-standby-unwatched-*.txt` (the owner's DM) and the opt-in macOS
notification, the same pair a channel bridge's wrapper uses for its notices. A supervisor sends that
alert once for each outage it observes: there is no timed reminder (`SUTANDO_NOTIFIER_ALERT_REPEAT` defaults to 0; a positive value
opts into a reminder every that many seconds). Both settings take whole seconds, the grace 1 to 86400 and
the repeat 0 to 86400; any other value is ignored with one log line and the default used. A DM that was
certainly not published (`src/result_publish.py` exits 1 or 2, which by its contract means nothing was
written, or the seat's workspace has no `results/`) is retried on the next poll, then backed off (doubling
to every 300 s). Every other outcome counts as sent and is never retried: 0; 3, renamed but the directory
sync unconfirmed; and any other exit, a kill included, which is logged as an unknown outcome. A retry
there could duplicate the DM, so the rare publisher killed before its rename costs that one alert instead.
A retry therefore never duplicates a DM. The macOS notification fires once for each outage a supervisor
observes, on its first attempt, never on a retry. The outage lives only in the supervisor's memory, so a
supervisor restarted mid-outage observes it afresh: if the outage outlasts the new supervisor's grace, it
sends one more alert and notification. That is accepted. Each alert names
the seat, judged from the inbox by `src/seat_inbox.py` ("the core" for `<workspace>/tasks`, "worker" and the
first 8 characters of its id for a rostered worker's `deliveries/<id>` or own tasks folder), and how long it has
been unwatched ("under a minute" below 60 s); it never carries the inbox path or the tmux session name, which only the local log
line keeps. An inbox that is no registered seat (a scratch or test inbox) gets the local `ALERT` line only:
the owner is never paged for it. A ready watcher ends the outage with one log line and nothing sent to the owner. The 300 s covers a seat's boot
and restarts: a seat's Mod watcher has been seen ready 51 s after the session started (before
the launcher trusted the `--add-dir` folder), and a worker relaunched several times took about 2.5 min.
The Mod's own restart back-off (5 s doubling) passes 300 s only after six early exits in a row. A Codex seat,
or a Claude seat whose Mod was refused or turned off, keeps the typing standby above. Every launcher sets the
mode explicitly and folds it into the supervisor's identity. The Claude core launcher and the worker-pool ensure
also pass `SUTANDO_NOTIFIER_ALERT_GRACE` / `SUTANDO_NOTIFIER_ALERT_REPEAT` always (empty means the supervisor's
default) and fold them into that identity, so a value left in the tmux server's global environment never reaches
a supervisor. The Codex core pins `type`, whose standby never reads the alert settings, so its launcher passes
neither and leaves them out of its identity. A host
whose worker-pool remedy timer was installed while it saved these settings (an earlier release) keeps them
in the timer's job: the sweep passes them to each worker's supervisor ensure, so GRACE and REPEAT stay in
force there as owner settings, validated like any other value, and the pile-up setting saved beside them is
read by nothing. Any reinstall of the timer writes its job without them: an explicit
`python3 skills/worker-pool/scripts/pool_remedy_timer.py install --workspace <workspace> --repo <repo>`, which is
how to clear them, or a spawn that reinstalls it because the Stop setting changed. The health check's
`claude-task-notifier` row on a Mod core is `ok` only while a ready session watcher holds the core's
inbox; its warning says how many tasks are waiting, with no path.

### How to check it on a worker, or turn it off

1. Confirm the installed Claude Code passes: `bash scripts/task-watch-mod-witness.sh`. It loads the
   Mod into a headless `claude -p --input-format stream-json` session on a temp workspace, drops one
   task whose body carries instructions, and checks that the gate sees a ready session watcher, that a
   turn starts with exactly `TASK_FILE: <name>`, and that the session's end stops the watcher. Run it
   again after every Claude Code upgrade, and before raising `MIN_CLAUDE_VERSION`.
2. Spawn a worker as usual (`python3 skills/worker-pool/scripts/spawn_worker.py --workspace <ws>`);
   it gets the Mod when its Claude Code is at or above the floor. The core is untouched.
3. Check the worker: `python3 src/watcher_identity.py role-present session --inbox <ws>/deliveries/<id>
   --ready <ws>/state` answers `yes`, the watcher's parent is the worker's `claude` process (not a
   `Monitor` shell), and a test task to that worker starts a turn from "The task-watch plugin".
4. To go back to the `Monitor`, spawn the worker again with `SUTANDO_TASK_WATCH_MOD_WORKER=0` in the
   spawner's environment.

## What each party may do

- The **session** (the agent) starts its session watcher at boot and re-arms it when the loop finds
  the inbox unwatched. It never stops a standby, never stops the supervisor's session, and never
  starts a watcher on an inbox that already has one (`role-present` `yes`, or `standby-present` `yes`).
- The **supervisor** arms and stands down the standby, and only the standby.
- The **launcher** starts the supervisor; `--restart` recycles the core session and the supervisor
  session together.
- **Nothing** runs a host-wide `pkill` of watchers: on a pool host each instance owns one watcher on
  its own inbox, and the core's tools scope every question to its own inbox.

## Known issues and gaps (with their issues)

- **Two notifications per handoff, at most.** A core-bound task pending during a handoff can be
  announced by the standby's notifier and by the session watcher's sweep. Accepted as a known issue by
  the owner; the announce-once marker keyed to the core session (PR-B) is deferred.
- **The watcher's own startup check (#4602).** Before it touches anything, `watch-tasks-stream.sh`
  asks `watcher_identity.py inbox-holders --inbox <inbox>` for every watcher-shaped process naming its
  inbox, tagged or not, ready or not. A start over a holder exits 0 as covered: one `WATCHER_HELD:`
  line on stdout (inbox, holder pid, role, start time, whether anything reads its output, and the
  `--force-restart` command that replaces it) so a Monitor-hosted caller sees it as an event, plus the
  stderr line. The one exception is a session watcher over a supervisor's standby, which proceeds
  (the supervisor stands the standby down once it proves ready); an untagged holder is nobody's
  standby and counts as covered. An unobservable `ps` refuses to start. Only
  `--force-restart` replaces the holder (TERM, then KILL, then its fswatch child), and only on the
  owner's word. An untagged start is refused (exit 64) before the sentinel or anything else is
  touched: no `--role`, no `--inbox`, a role other than `session`/`standby`, or an `--inbox` naming a
  different directory than the operand. The supervisor's standby watcher is started `--role standby`. `restart.sh` no longer pattern-kills watchers.
- **A session watcher dies with the core that owns it.** A SIGKILLed core runs no Stop hook, so its
  watcher used to stay up, holding the inbox, until its next write failed. At start a `--role session`
  watcher records its nearest `claude`/`codex` ancestor (pid + start time); the Monitor's shell wrapper
  in between survives the kill, so the direct parent is not used. Every 3 s it checks that ancestor,
  and once it is gone, a zombie, or a reused pid, the watcher TERMs itself through the normal cleanup
  (claims settled, sentinel released, fswatch stopped), logging the exit to stderr and to
  `<workspace>/logs/watch-tasks-stream.log` (stderr's only reader was that core). A revived core's
  start then finds no holder.
  With no such ancestor the watcher never self-exits. Standby watchers are not checked.
- **Workers' inboxes have the same supervisor.** `skills/worker-pool/scripts/launch-worker-session.sh`
  starts one `task-notifier-supervisor.sh` per worker beside the worker's session (in `<worker
  session>-watcher`, parameterised with the worker's inbox, pane, identity and the pool beat), and
  `pool_remedy.py` re-ensures it each tick for every worker whose session answers alive. An inbox
  already held by a standby-kind watcher no supervisor started (a legacy untagged one) gets no
  supervisor until that watcher is replaced: its standby would only yield to the holder, on a loop.
  The stand-down is readiness-gated here as for the core: a worker's session watcher counts as the
  holder from the moment it execs, but the standby stays armed until that watcher has proved it can
  deliver, so the startup-scan window (#4588: a scan that grows with the inbox's backlog) is covered
  by the standby rather than deaf. What the standby announces reaches the worker's pane only once the
  notifier accepts a resolver-backed (absolute-path) announcement for a delivery inbox (#4635); until
  then a supervised worker inbox is heard only by its own session watcher.
- **`Monitor` expiry.** `Monitor` has no `persistent` option: it caps `timeout_ms` at 30 minutes and
  ends the watcher at each expiry unless the session re-arms it, with the supervisor's standby
  covering the gap after 45 s. The Mod-hosted watcher has no such expiry. Measured on a bundled
  non-git install (engine `3ab5e26da`, 2026-09-21) and on the Pro host's core the same day: #4524.
- **An early exit, and `exit code 144`.** A notice that the session watcher exited before
  its `timeout_ms` is the same instruction as the expiry notice: re-arm first, investigate second;
  the inbox is unwatched until the supervisor's 45 s grace re-arms the standby. On macOS Claude Code
  reports a background command that died of SIGTERM as `exit code 144` (128 + 16 reads as SIGURG, but
  SIGURG's default is discard and the watcher ignores it). Before this fix the 144 was the `Monitor`'s
  own wrapper shell, killed by the watcher's `kill -TERM 0` in `cleanup()`, so every exit reached the
  session as "144, no stderr"; `cleanup()` now signals the process group only when the watcher leads
  it. The watcher also relaunches a dead fswatch (backoff 1-16 s, `SUTANDO_FSWATCH_RESTART_MAX`) and
  exits 1, saying so, only when fswatch will not stay up.
- **A live fswatch that reports nothing** (a stalled fseventsd, 2026-10-17: pointers landed in every
  seat inbox for hours and none was announced) is covered by the catch-up pass: every
  `SUTANDO_WATCHER_CATCHUP_SECONDS` (30 s; empty, non-numeric or 0 reads as 30), whether or not events
  arrived meanwhile, the watcher lists the inbox for entries whose ctime (so a pointer renamed into the
  inbox with an old mtime counts) falls after the previous pass and before the last second,
  and feeds each one through the same dispatch as an fswatch event. Each entry is examined by one pass,
  so an inbox full of answered pointers costs the startup sweep once and the catch-up passes nothing.
  Already-dispatched and already-answered entries are refused by the same dedupe the event path uses.
  A dead fswatch is the relaunch budget's case, above, not this one.
- **Watchers started before the tag was required** (`SUTANDO_WATCHER_CMD <inbox>` on hosts whose
  worker boot skill predated the tagged form) keep running and read as `untagged` holders until
  their session restarts; a new untagged start is refused. The rule (owner, 2026-09-22): every start
  carries an explicit `--role` (`session` or `standby`) and `--inbox`, and the watcher enforces it.

## Interrupted handlers and the next watcher (#4825)

A watcher stopped while its task-event handler is in flight decides nothing at shutdown: it
logs the claim it leaves and exits. Every watcher, before its startup sweep and again before
each dispatch, retires claims whose owner is gone (`reconcile_dead_claims`: the pid must be
alive, not a zombie, and carry the start time the claim recorded, read under `LC_ALL=C`; an
unreadable `ps` keeps the claim and says so). The router's replay follows the delivery already
committed for the task, under one per-task lock, and repairs a missing attribution; it refuses
when two recipients hold the task or the record and the fact disagree. The transitions a kill
can land in are exposed as `SUTANDO_WATCHER_TRANSITION_HOOK` (see the script header), which is
how `tests/watch-tasks-stream-shutdown-leaves-inflight-claim.test.py` interrupts each one.

## Tests that pin this

- `tests/watch-tasks-stream-role-session-kills-standby.test.sh`: the handoff contract with the real
  supervisor and notifier (arm after grace, stand down on readiness, re-arm after a kill).
- `tests/watch-tasks-stream-readiness-window-decision-instant.test.py`,
  `tests/watch-tasks-stream-readiness-window-unreadable-config.test.py`,
  `tests/watch-tasks-stream-readiness-window-held-task-recovery.test.py` (split from one combined
  file in #4627, sharing `tests/fixtures/readiness_window_helpers.py`, so no single file sets the
  CI floor): the readiness window, buffered replay before the sweep, holds and admissions.
- `tests/watcher-identity.test.py`: the verdicts, their inbox scoping and the ready gate.
- `tests/start-cli-claude-task-notifier.test.py`: the launcher starts the supervisor for the core,
  alert-only when it installed the Mod.
- `tests/task-notifier-supervisor-alert-only.test.sh`: the alert-only standby types nothing, alerts once
  per outage it observes, after the grace and with no path, retries only a DM that was not published
  (macOS notified once), adds one alert after a restart mid-outage, validates its settings and ignores the
  retired pile-up setting, reminds only when opted in, and stands down silently. Its tmux part prints
  SKIP where tmux is missing. `tests/skills/worker-pool/pool-remedy-timer-old-alert-settings.test.py`:
  a timer an earlier install left with alert settings keeps GRACE and REPEAT in force, the pile-up
  setting reaches no supervisor, nothing migrates them, and an explicit reinstall removes them.
  `scripts/mutation-check-standby-alert.sh` re-runs these against named mutants and fails if any
  survives.
- `tests/task-notifier-supervisor-alert-decision.test.py`: with no tmux, the real supervisor in alert
  mode alerts and never starts the typing notifier; an unregistered inbox is logged and never
  pages the owner; without the mode the notifier starts.
- `tests/seat-inbox.test.py`: which inboxes are a registered seat, and the label each gets.
- `src/agent/claude/task-watch-mod/tests/task-watch.test.ts` (`claude plugin test`, in CI): the Mod's
  spawn, announcement, restart, hand-off and session-end rules, that a task body is never submitted,
  that a submit which never settles is timed out and sent again, and that a session cron's turn
  neither lifts a standing Stop nor goes without one owner notice once the hold runs long.
- `tests/task-watch-mod-launch.test.sh`: the launchers' defaults and opt-outs, version floor and session marker.
- `scripts/task-watch-mod-witness.sh` (local, needs a logged-in `claude`): the Mod in a real headless session.
