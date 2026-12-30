# Worker pool — design (v1)

**Status:** normative, owner-decided 2026-09-08/09. Still **step 1 of staging #3604**
into PRs against `main` — the *plan* is #3604's; the *code* is not. Implementation
targets `main` directly and **starts with no luggage** (owner, 2026-09-09): nothing
is ported from the rescue line, which is the **reference implementation** — read for
what it learned, never merged, based on, or reconciled first. Carries the
requirements of #3860 and the protocol of #3314. The record behind each
decision is [`worker-pool-design-notes.md`](worker-pool-design-notes.md), which is
not normative: where the two disagree, this file wins.

## What this is for

Today one Sutando is one assistant with one queue. That holds until two lines of
work must be live at once, and until the owner wants "give this to the one handling
support" to mean something.

**A worker is a second named assistant inside the same install** — same owner,
connectors and authorisation; its own inbox, context and name. Three requirements:
**durable identity** (the owner keeps finding the same worker across restarts and
replaced sessions), **human control** (creation, targets, bindings, permissions,
pause and resume are the owner's, and the system carries them out), and
**steering** (correcting or cancelling work already running).

Not a way to go faster — sub-agents already give concurrency, but no name, no
bindings, no permissions, no existence between tasks. Not a second Sutando — that
is a second owner relationship and a second copy of every connector, and it is the
right answer only when a second *identity* is what you want.

## Vocabulary

**core** (the one session every install has), **worker** (a named task executor the
core created), **router** (turns a declared target into a delivery), **Task Bridge**
(the single admission gate), **process supervisor** (`launchd` on macOS), **pool**
(core + router + workers). "Lead" and "follower" are retired.

A worker selects a supported CLI runtime at creation. Claude Code and Codex run in
separate tmux sessions with the same delivery and result protocol. A worker is
not a runtime session: it keeps its id and inbox across runs.

Claude accepts a chosen session ID and can resume that conversation. Codex
assigns its own ID, so Codex workers record `session_id: null` until that ID can
be captured reliably. A dead Codex worker starts a fresh conversation under
the same worker ID and inbox; `--resume` refuses rather than claim continuity it
cannot prove. Pending deliveries remain assigned to that worker.

**A worker has an id, a base label, and an optional display override.** The id is
the worker's identity, opaque, never changed or reused; every path, filename,
roster key and header names it. The base `label` is a mutable routing alias,
never in a path or glob. An exact full ID or `core` selects that recipient;
unique base and display labels resolve to a worker ID where intent is captured.
A human name shared by workers is refused. New broker display names equal to
`core`, any existing worker ID, or shaped like a full 32-hex ID are refused.
Registration refuses a new ID already used as another worker's name. The
optional `display_label` from s.space also changes the name shown to people;
removing it restores the base label. Human status renders the effective name
with the full ID, such as
`kc-reviewer-ryan (274cb60d473744dba54040a9de119877)`.

| field | example | use |
|---|---|---|
| `worker_id` | `7c54b230a8d94ea9b86f52d70134ac68` | routing, directories, binding references, message headers; immutable |
| `label` | `worker-1`, `code reviewer` | base routing alias; renameable |
| `display_label` | `kc-reviewer-ryan` | optional s.space display override; unique names can address the worker |
| `incarnation_id` | minted per session | which run of that worker accepted an attempt |

**The id is `uuid.uuid4().hex`** — 32 lowercase hex, exactly the
`[a-z0-9][a-z0-9-]{0,31}` ceiling. 122 random bits is what makes independent
generation safe without a coordinator; a short suffix is not. Six hex digits is 24
bits, and 1,000 independently minted ids collide with probability **2.9%** — 95% by
10,000. A `worker-` prefix adds readability, not entropy, and the label is where
readability belongs.

**Opaque is not the same as unguessable.** Opacity is a demand on the *reader*: treat
the id as one value, never parse role, order or meaning out of it. Uniqueness and
non-reuse are separate requirements, met by the generator rather than by secrecy.
The id being unguessable is a consequence here, not the goal.

**A counter is rejected for coordination, not memory.** Persisting the highest
allocated value would stop numbers being recycled without remembering every id ever
issued. The defect is allocation across hosts: two machines on a synced workspace
both compute the same next value, and neither is wrong locally.

**Registration is atomic, and a conflict is an error.** Creation registers the id
atomically, so a duplicate is refused loudly at create time. That solves *local*
concurrency only — when a cross-host sync surfaces two workers claiming one id, it
must **fail and report**. Never overwrite, never silently merge: both behaviours
destroy exactly the identity this rule exists to protect.

**Lifecycle, which is what the rule protects:**

- the same worker recovering, restarting, or changing session **keeps its
  `worker_id`** — a restart is not a new worker;
- every new session mints a fresh `incarnation_id`, which is what distinguishes
  attempts by the same worker;
- deleting a worker and creating another **mints a new id**, even when the owner
  reuses the label `worker-1`.

That last rule is the point: a surviving sentinel, `.alive` file, done-flag or
archived header from the deleted worker can never be read as belonging to its
namesake.

### Attaching from a terminal

`create_worker.py` prints a copyable `session` command. If a launcher reports
failure while its session is alive or cannot be checked, the retained-worker
diagnostic prints the same form of command. Both use `spawn_worker.attach_command`:

```sh
'tmux' '-S' '/path/with spaces/worker.sock' 'attach-session' '-t' '=sutando-worker-7c54b230a8d94ea9b86f52d70134ac68'
```

The `-S` server path remains one literal argument, including quotes and shell
metacharacters. The quoted `=session` target requires an exact tmux session name
and also prevents Zsh's leading-`=` expansion; the command works in Bash and Zsh.
If that worker session is absent, it fails instead of attaching to its
`-watcher` session or another session sharing the prefix. Once the exact target
exists again, the same command can attach. It does not create or recover a
session or establish conversation continuity.

This formatting is only for human-readable guidance. JSON server/session
coordinates, worker identities, roster and inboxes, exit statuses, and the
decision to retain or roll back a failed launch keep their existing contracts.

## Task, delivery, attempt

| level | what it is | cardinality |
|---|---|---|
| task | the immutable payload | one |
| delivery | one task, one intended recipient | one per recipient |
| execution attempt | which incarnation accepted it, and its progress | one or more |

```
tasks/task-123.txt                                              the payload: immutable, never copied, never moved until finish
deliveries/7c54b230a8d94ea9b86f52d70134ac68/task-123.txt        a sentinel, 0 bytes — existing IS the assignment
deliveries/7c54b230a8d94ea9b86f52d70134ac68/task-123.accepted   the same sentinel, suffix substituted
tasks/archive/task-123.txt                                      finish (sentinel removed, payload archived)
deliveries/7c54b230a8d94ea9b86f52d70134ac68/archive/task-123.txt  a finished task's sentinel, moved; nothing reads it as owed
```

**A spent task's sentinel moves to `archive/`, and nothing deletes one.** One rule,
`pool_delivery.sentinel_retirable`, says when a sentinel may leave: its task is archived or gone
from everywhere, or answered with its payload out of `tasks/` or this recipient's done flag
written. Until then the bridge still reads it for whose reply it is delivering.
`pool_delivery.archive_finished` is the only mover: it moves such sentinels into the recipient's
`archive/` under the folder lock and re-checks the rule there, so a task re-queued meanwhile keeps
its hold. `task_ids=` narrows it to some tasks; without it (the watcher's startup pass) a missing
task's sentinel stays, because the inbox resolver still judges those. `prune_spent`, the boot
`sweep` and the supervisor's retire name their ids and all go through it. A move that cannot happen (an unusable `archive/`) leaves
the sentinel in the inbox. Every reader lists only the folder's top level, so an archived sentinel
is no hold. `pool_delivery.py archive-finished <worker> --dry-run` prints the counts.
`prune_spent` also removes regular files in `archive/` older than 14 days by mtime (`ARCHIVE_MAX_AGE_DAYS`), fail-open and without following links. The clock counts from delivery: the hard-link move keeps the sentinel's mtime, so the first `prune_spent` pass after this deploys archives the old backlog and prunes everything older than 14 days at once.

**Files under `deliveries/` are sentinels, not tasks.** A sentinel needs no content:
the id is its name, the recipient is its folder, and the worker reads the payload from
`tasks/`. The sentinel's folder is the **one** record of ownership; the payload's
location records nothing, because it does not move until `finish`. Two records, two
different facts — who owns it, what it says — so nothing can disagree.

The router does write one thing into a sentinel it creates or renews: a lease,
`{"delivered_at": <unix time>, "ttl_s": <seconds>}` (`pool_delivery.lease_body`,
`WORKER_POOL_DELIVERY_TTL_S`, default 4 h). It never changes who holds the task; every
reader still keys on the name. It bounds how long the holding worker may answer that
task as a core agent (`connections.task_reply_agent` through `pool_holder.pool_delegation`).
A lapsed, missing or unreadable lease is logged as `pool_delegation_not_current` and still
allowed (`WORKER_POOL_DELIVERY_EXPIRY=warn`). `enforce`, which would refuse it, is not
available: until `pool_delivery.ENFORCE_AVAILABLE` flips, a configured `enforce` reads as
`warn` and logs `pool_delegation_enforce_unavailable`. A refused reply would leave the task
in neither lane, with no hand-back or renewal path (the review gap raised on #6760); the
constant flips only in the change that adds that path.

**Why not move the payload into the folder instead** (the rescue line's shape, and a
draft of this section): a set to N workers then costs N copies of the payload plus a
persisted member list so a crash mid-copy resumes rather than repeats. With sentinels a
set is N small sentinels and one payload, and that machinery does not exist. The price is
two extra residue rows below — a sentinel whose payload was archived, and a payload
archived between noticing the sentinel and reading it — both bounded and cheap.

**Creating the sentinel assigns; renaming it records acceptance.** A worker never
selects its own work, so nothing is *accepted* — the folder already decided the
recipient, and the rename says the assigned recipient took it up. `os.rename` is
atomic and exclusive, so of two live incarnations of one worker exactly one holds the
work. It is the same primitive the rescue line's `acquire_work` uses; only the
directory differs.

**A folder per recipient** is not required for correctness (filtering yields the
same set, and neither layout enforces anything while all workers share one OS
identity). It is chosen so each watcher wakes only for its own work, pending work
is a directory listing, recovery is bounded by one worker, a wrong glob finds an
empty directory, and a permission boundary becomes possible without a migration.

It adds two failure modes, named and handled in the residue table: an **orphan
sentinel** (its payload already archived) and a **vanishing payload** (archived
between reading the sentinel and reading it).

## Request, assignment, acceptance

| state | expressed as | owner |
|---|---|---|
| request | file content: `requested_worker: 7c54b230a8d94ea9b86f52d70134ac68` | producer or bridge |
| assignment | a delivery record in the recipient's folder | the router alone |
| acceptance | that record renamed | that worker alone |

The canonical id never changes; suffixes substitute, never append; consumers key on
the `id:` header.

## Who does what

| role | owns — conceptually | runs in — v1 |
|---|---|---|
| owner | intent and authorisation. Other authorised tiers exist, granted by the owner, never exceeding them | — |
| core | everything it does with no pool. Plus: default target, pool lifecycle, model choice, all spend, compiles the roster, **owns worker recovery** | its own session |
| Task Bridge | admits every new task: attests the submitter, validates authorisation | ahead of the queue |
| router | resolve one task against the roster, write one delivery per declared recipient, report status | the task watcher — **no daemon of its own** |
| worker | accept and execute deliveries in its own folder; submit requests in scope; run crons of its own | its own session |
| recipient's watcher | the receiving half of a worker or the core — part of it, separate from its session | `watch-tasks-stream.sh`, one per recipient |
| process supervisor | starts and restarts the core and every watcher. **Never a worker's session** | `launchd` on macOS |

A row is a boundary, not a process; several share one.

### The nevers

A worker never selects its own work, writes or alters a delivery, or reads another
recipient's folder. The router never infers intent, substitutes a target, or keeps
a process alive. The core never routes once a router exists. The process supervisor
never supervises a worker's session — a restart is not a resume, and deciding what
a stopped worker needs is judgement. An envelope stamp never authorises. A stale
beat never authorises release.

**One invariant is positive: every task worker is associated with a task delivery
mechanism.** Without one it cannot receive work. In Sutando that mechanism is a
watcher; creating a worker creates it, removing one removes it. The core is a
recipient with a watcher like any other, which is why it needs no second intake.

## Admission

**Every new task passes the Task Bridge** — no shortcut for the core, a timer, a
worker or a retry. **Authorisation is resolved, not read off the message:** a stamp
answers whether bytes changed, never whether an actor may act, so every pool command
needs an independently resolved owner capability. Permissions never escalate in
transit.

## Routing

The router's whole input is **the roster and the task**, which makes it testable by
replay. The core compiles the roster from the owner's declarations; the router only
reads it. Compilation has two branches: a declared target, or the core. A missing
roster is a refusal, never a default.

| the task declares | the router does |
|---|---|
| one target, on the roster | writes a sentinel in that worker's folder |
| a target set, all on the roster | one sentinel per member, one payload; selects no subset |
| nothing | the core's folder |
| a target not on the roster | the core's folder — a name never created is not a worker |

**The router asks one question — is every target on the roster? — and never asks
whether a target is up.** A sentinel is a file in a folder; a worker that starts
later finds it. Holding work for a down worker was rejected because a held task
existed only inside one router pass, recorded nowhere. Liveness is the core's
health-check, below, and it is a separate mechanism with its own rules.

The addressed worker is never *substituted by another worker*: unknown names go
to the core, which is a recipient rather than a fallback.

`requested_worker` is honoured when the envelope carries it; the gateway maps the
broker's `target_worker` onto that name at the boundary, so one field reaches the
router. A set is declared by a binding, never by a header. **Bindings hold until
the owner changes them**; nothing is learned or decayed, which is why no affinity
table exists.

## Where the router runs

A role with a contract, not a process count — perhaps fifty lines of deterministic
code, running as a handler in the task watcher. One process, two watches: the
handler observes `tasks/`, the core *as a recipient* observes `deliveries/core/`.

**Two things are called "the core", and only one is the risk.** The watcher is
deterministic code; the session is an LLM that stalls and runs out of quota.
Routing in the watcher survives that. It does not survive the session exiting, and
it is exposed to **backpressure** — a reader that stops draining blocks the writer,
and any sweep sharing that path stops too.

**Reuse, not reinvention.** A separate router would re-watch `tasks/`, which the
core's watcher already does across 700 lines of incident-hardened code. The
coupling is one line, `printf 'TASK_FILE: …' || exit 0`; writing a file instead
removes the need for a live reader, and only then can the supervisor own it.

**But a file wakes nobody.** Two halves are needed: a **supervised watcher** that
persists deliveries without a live session, and a **recipient's watcher** that finds
pending deliveries and notifies its recipient, including after a restart. Its
notices are recoverable from durable state, and **a notice is not proof of
acceptance**.

**The core's intake does not change in the first release** — it keeps today's path: the watcher hands it every task the router's handler declines, exactly as before any pool existed. Reading `deliveries/core/` instead is the switch FLAG-1 below defers, and the cost accepted meanwhile is two intake protocols. "Untouched" must be accepted honestly either way: moving supervision and moving delivery from a pipe to a file *are* changes to the single-core path, so while today's behaviour must be preserved they stay out of its default path.

## Completion

Fixed order: result, then done-flag, then archive. Residue is then unambiguous —
**result with no flag** means completed, never re-run; **an accepted sentinel with no result** means
died mid-work, released to the same worker.

Releasing interrupted work is at-least-once execution: a resumed conversation
can repeat side effects performed before the interruption. A ready answer, live
or archived, prevents release; completion of an earlier side effect alone does not.

`finish` is the single completion path and refuses unless the caller holds the
the acceptance, the first body line echoes `task: <id>`, and the body is non-empty. A refusal
writes nothing. The echo exists because a worker holding two acceptances once wrote each
reply into the other's result file, and an owner's answer reached the wrong room.
Also: per-worker namespaced state, `.tmp-<worker>` staging, no-clobber archive.

## Worker states and recovery

| state | set by | the core does |
|---|---|---|
| `live` | the worker's beat | nothing |
| `recovering` | the core | restart the runtime; deliveries keep arriving meanwhile |
| `abandoned` | the core | release its `.accepted` sentinels back to `.txt` for the same worker |
| `retired` | the owner (`pool_manage.py retire`) | not supervised or advertised; the router treats it as absent and sends its traffic to the core |

The router reads `state` only to treat `retired` as absent from the roster, and delivery
re-checks it under the recipient's folder lock, so retirement fences routing before the hand-off. The other rows
are the health-check's, and whatever marks a worker `abandoned` is the same process that
recovers it. `pool_manage.py` is the owner's command for a worker's lifecycle: `stop`
(the per-worker `paused` marker, then its sessions are killed), `retire`, `enable` and `remove`.
Retiring or removing a worker that owes deliveries is refused unless the owner passes
`--hand-off`: the explicit handoff of the takeover rules below, moving each owed task to the core.

**Stale is not dead.** A beat is an mtime, 30 s, considered stale at 90 s, and a
future-dated beat counts as stale too. A host sleep expires every beat at once. That
is why a release is not authorised by staleness: it keys on `abandoned`.

**A live session with no watcher is the other rung.** The watcher has its own
beat (`state/watchers/<id>.alive`). Under a session that answered alive, a
watcher beat that is stale or absent AND an inbox no session-role watcher holds
(the process table, read only when the beat cannot vouch) is a lost watcher:
the same three-tick sustain and 90 s line issue one `rearm_watcher`, which
ensures the inbox's hosting-mode supervisor, whose standby arms once nobody
serves the inbox; still lost at 3 minutes escalates to the owner like a dead
session. A stale beat whose inbox is held is never a lost watcher: it is a
watcher launched before beat injection, which beats nothing, and re-arming into
a live process is the double-arm the ladder exists to prevent. A session-role
watcher stamps its sentinel and starts its beat before its startup sweep, so
inside the sweep it reads as live and events queue rather than drop; its only
held-and-beatless window is the readiness round-trip, a few seconds the
three-tick sustain absorbs. A watcher on the non-session order sweeps before it
subscribes and is deaf for as long as a stale-sentinel backlog stalls that sweep
(#4588); it is not a session-role holder, so its stale beat counts as a lost
watcher and the rung acts on it after the sustain, which is the right outcome
for a watcher that cannot hear. A holder check that could not be told is not
evidence either way.

**A live session that will not progress is the third rung.** A seat's session can
answer alive while its pane holds a limit menu, a permission dialog, an error it
parked on, or a turn whose frame never changes. Each tick reads that pane with the
core's readers (`pane_gate`, `cli_wedge`) and what the worker owes: the tasks
`task_dispatch owned-by` says were handed to it, less those with a ready result,
live or archived (the contract `check-pending-tasks.sh` uses; sentinels are never
renamed or flagged done on a live pool, so their mere presence is not work). Only a
worker that owes work is wedged; one at its prompt with work queued is the watcher
rung's. A seat at an empty prompt whose footer still lists shells or background agents
running reads as background work, not idle; so does an agent row under a prompt whose footer is
not on screen, unless the composer's top rule shows the rows may be a draft's. Owing work, it is
carded as possibly undelivered once those rows have not moved (clocks aside) for
`BACKGROUND_UNDELIVERED_AFTER_S` (an hour), not the idle seat's 15 minutes: an agent whose tokens
advance is left alone, but a shell that never ends cannot hide an undelivered task. Movement is read
from those rows alone (the footer's counts, the agent rows' tokens and bars), so a transcript, usage
or mode row changing elsewhere on the pane does not restart the hour.
"Frozen" compares the raw frame across ticks, so a static custom pane that
owes work would read as stuck; a running Claude turn's timer keeps it changing.

**A wedged live session is never restarted** (owner decision, 2026-09-24): a fresh
session meets the same network error, rate limit, API error or retry, and loses the
turn in flight. With the same sustain and stale line, once per episode:

- a gate or a limit escalates, as a gate always has, only while the frame stays
  unchanged across ticks with clocks, spinners, status glyphs and bare counts ("1
  monitor still running") normalised away: on a held pane those tick without a turn
  finishing, and a turn that finishes changes more than a number. Bare digits are
  normalised out of the frame id, so two successive finished turns whose text differs
  only by a number ("Delivered item 41", then "Delivered item 42") compare equal in
  the wait rung. On a real pane turns accumulate, so this only bites a pane that
  redraws a single line in place, and it fails toward one extra card on a progressing
  worker, never toward a hidden block. A limit banner the
  CLI leaves painted after a re-login sits under a session that keeps working: a turn
  running above it reads as working, and a frame that moves clears the episode. The
  seat's own input watcher does not page that banner, since it cannot read the
  worker's queue; a refused limit turn, the limit menu or any dialog still pages there;
- abnormal text raises a card that quotes the banner line and names the cause. On a
  seat routed through the credential proxy, a retry, API or network cause offers the
  proxy restart (`launchctl kickstart -k gui/$(id -u)/com.sutando.credential-proxy`,
  what `src/restart.sh` runs); the click reaches the core as a task. The worker's
  session is never the target;
- a frozen turn raises a card offering "Send Escape". Nothing is typed unless the
  owner presses it; the next tick then re-reads the pane and types one Escape only
  if it still shows the frame the card was raised for, and refuses otherwise.

An expired login is the exception to the work-owed and sustain requirements: its
banner asks for a `/login` card immediately, even with an empty inbox. On upgrade,
an acknowledgment saved before wedge kinds existed is rechecked for login only.
An existing `needs-login` cause card remains the same actionable warning when HITL
deduplicates the login request onto it; cleanup closes it after the pane recovers,
not merely because its older card type differs. Other legacy acknowledgments keep
their existing behavior. No login warning restarts or types into a worker session.

**One exception: a sign-in to another account.** A usage limit belongs to the account.
Claude Code (2.1.332) picks up a sign-in another session made in the same folder by
itself, on its next request, unless the folder holds a stored sign-in file
(`.credentials.json`). A session parked at the limit sends no request of its own: the
sign-in change stops its automatic continue ("Automatic continue stopped · your login
changed or ended · send a prompt to continue"), and the next prompt it gets runs on the
new sign-in. So a Claude seat held on a limit when its folder's sign-in switches is sent
one `continue` through the pool's guarded sender (`pane_gate.deliver`, i.e.
`scripts/tmux-send-line.sh --refuse-if-pending --require-stopped`: under its send lock the
pane must still wait on the limit alone or show the CLI's stopped-continue line, at an empty
composer), once per seat and switch (`account-move-continue.<session>.json`,
claimed before the send, so the seat's watcher and the pass below never both type it). Only
exit 0 counts as sent, and only an exit the sender gives before typing anything (2 to 8) is a
refusal; after typing, the sender re-reads the pane and withholds Enter unless the composer holds
exactly the line on a pane still stopped (exit 9), and any later failure is 125. An outcome nobody
confirmed (exit 1, 9, 75, 124, 125, an undocumented exit, or a sender that did not finish) keeps
its claim, and the card says continue may not have gone through while the seat still shows its limit. It is
typed once more, and never a third time, when the seat still stands there at an empty composer 20 seconds later; a
word left in the composer is taken out by the seat's monitor first. The same holds for a confirmed one while the CLI
still shows its stopped-continue line below the last turn: none ran since. The card remembers each seat that
stood at its limit, and the core, and closes only once each was seen at work or at its prompt afterwards: one that is
closed, signed out, back at a shell, or stopped with a person's words in its box keeps it open, and its row says which.
After a day it closes with "I stopped tracking this". Claude Code's usage-limit menu takes no typed
line: within `SWITCH_FRESH_S` of a switch it gets at most one Escape per switch (no option chosen;
the switch is the owner's answer to that limit). The pane is read just before the send, and the
Escape goes through the fenced key sender: the tmux server sends it only while each row of that menu,
its heading and its key hint are still drawn on their screen lines (`#{C/r:…}`; a heading or hint no longer drawn when the fence is built sends none, as does a menu read with neither), no turn-in-flight line is drawn, and the pane's process, cursor and history size are as
read, checked in the same server command as the key, so a screen redrawn in place gets none. Only an exit that means no key was sent (the fence refused, the
sender was busy or could not start) gives the claim back; a sent or uncertain Escape keeps it,
whatever the screen shows next, and no second Escape follows. `continue` is sent, on that pass or a
later one, only once the pane shows the limit at an empty prompt. Outside that window nothing is
typed and the card says to choose an option on its usage-limit card.
Each change of a folder's sign-in is one switch (`core_limit_hold.observe_switch`: `state/core-signin-switches.json`, a number per folder, bumped by every monitor tick and pool pass that reads the folder's account differing from the last one seen; a folder first seen on another account than the session launched on counts as switched). A session is judged by the switch, never by its launch record, which an in-place switch does not change, so a switch back to the launch account (A→B→A) and a repeat (A→B→A→B) each count. A stopped session is owed one `continue` per switch: on the CLI's stopped-continue line always, on the wait banner alone only within `SWITCH_FRESH_S` (30 minutes) of the switch. It is not restarted. Only when the seat's folder
holds a stored sign-in file, which keeps sessions on the old sign-in, is it restarted
into its own session with its owed work kept (below), and its card closes when the
restarted pane is idle. The file is only checked for (`os.path.lexists`); nothing opens,
moves or removes it. Nothing else restarts a wedged live session.

- Each Claude run that starts records the account it launched under, for its seat only
  (`core-launch-account.<session>.json`: a digest of the account and the folder it
  signs in from, the worker's own folder when it has one). It is read before the
  launcher runs and again after; when the two differ, a sign-in landed while the CLI
  loaded, so the record is unknown, never the newer account. The seat's limit hold
  carries that account.
- The seat's input watcher compares it with the folder's sign-in on each pass while
  the seat stands at a limit screen, and starts the command the pool injected,
  `pool_manage.py retry <worker> --parked-only`. The core's own monitor never does.
- With no stored sign-in file in the seat's folder, that command types `continue` as
  above, when the pane still waits on the limit (or shows the CLI's stopped-continue
  line at an idle prompt) and the composer is empty; a refused send is tried again on
  the watcher's next try. The rest of this list is the restart fallback.
- That command re-checks under the pool's lock, right before the kill: the pool is
  not suspended, the owner has not stopped or retired the worker, the hold's
  account still differs from the sign-in, and the pane
  still waits on the limit and nothing else (the wait banner or the CLI's limit
  menu; a running turn or any other dialog is left alone), with no background work
  in its footer (as below; a parked seat's shells and agents are not ended without
  the owner's "Move now"). A seat it skips is not
  touched or announced. Its runs close `crashed`, so a seat whose start then fails
  reads as dead and the death ladder starts it again.
- An account that cannot be read, on either side, restarts nothing. At most
  `SEAT_RESTART_MAX` (3) tries are started per sign-in, 5 then 10 minutes apart;
  after that the card and the owner's "retry now" remain.

Known limits: a seat started before its account was recorded, or by a watcher
started before this command existed, waits for its reset or the owner's tap. A try
the pool skipped is not counted, up to 12 of them, and the next one still waits its
turn. This restart never lifts a pause: it puts back the state it found, under the
lock the owner's stop takes, and a stop that lands before the start leaves the seat
down for the owner to start. A seat idle
under a banner left from a finished turn has no hold and is not restarted: it is not
blocked until a turn is refused. Codex seats are out of scope.

**A second exception: the owner's account switch moves every session on the shared
folder** (owner decision, 2026-11-30). After the core's folder is signed in to another
account, the pool's pass (`pool_account_move.py`, run by every sweep and, for 45 minutes
after a switch the account card made, once a minute) compares each session's launch
record with the folder's sign-in now.

With no stored sign-in file in the core's folder (the usual case), nothing is
restarted: every session there picks up the new sign-in from its next request, within
about 30 seconds of the sign-in. A worker that is stopped at its usage limit is sent
`continue` once per switch, as in the exception above (the same record, so
it is sent once whichever path gets there first). The card says per session "will use
the new account from its next request", "sent continue (was stopped at its limit)", or,
when the send was refused (a draft in its composer), "stopped at
its limit; continue not sent yet", tried again on the next pass. It offers no Move now.
"On the new account ✓" needs evidence: a launch on the new account since the switch. A
session that adopted the sign-in in place keeps its old launch record, so the card never
claims it; there is one card per switch, a card the next switch finds open is withdrawn,
and it closes once nothing is left to send (or after 24 hours) and is not raised again for
that switch (`account-move-adopted.json`); a session that stops later is still sent its one. The core is not restarted either: its
own monitor types it one `continue` when it is stopped at its limit
(`docs/core-recovery-record.md`, "A sign-in to another account while the core waits on
its limit").

With a stored sign-in file there, sessions keep the old sign-in until about five minutes
before its token expires, so the pass falls back to restarting, and the card says why
("A stored sign-in file stops sessions picking up the new account by themselves; they
restart instead."). A worker on the old account is moved with
`pool_manage.py retry <worker> --account-move safe`: the same conversation resumed,
owed work kept. This restarts a live session that is not wedged, deliberately:

- Only a Claude worker whose run launched from the core's folder; never a Codex worker,
  a worker on a folder of its own, one whose launch account was not recorded, or one
  whose account (or the folder's) cannot be read. The core is never restarted here;
  its own switch path restarts it.
- Only at a safe moment, re-read under the pool's lock right before the kill: parked
  at a usage limit (as above) or idle at its prompt, and in both cases with no
  background work, which is what Claude Code's footer counts below the prompt row
  ("2 shells, 1 monitor", "← 2 agents", "1 background task") or a running background
  agent's row. A turn in flight or a dialog waits; the next pass looks again.
- The seat's own task watcher is not background work when it is known to run as a
  Monitor: its launcher set `SUTANDO_TASK_WATCH_MOD` empty in the seat's tmux session
  (so `/startup --worker` starts the watcher with the Monitor tool) and a session-role
  watcher holds its inbox (`pool_supervise.session_watcher_holds`). Then one monitor is
  discounted. When the Mod hosts the watcher, or either reading fails, every monitor
  counts, and a row that cannot tell says "its task watcher may be one of them".
- A worker with background work waits too: a restart ends its shells and agents. The
  card offers "Move now" for it, and only for it (never for a turn or a dialog); that
  is `--account-move now`, the owner's choice to end that work. The pool re-reads the
  pane under its lock: a turn or a dialog now on screen is not ended, and the card
  says Move now was not done. The move is bound to the account digest the card was
  made for (`--account-to`): if the folder holds another account by then, nothing is
  moved and the card says the account changed again. It still needs a live run on the
  old account, not stopped, retired or suspended. A press is never held back by the
  automatic retry spacing; the pool's lock still serializes it.
- The same pause, suspension and lock rules as the parked restart: the pause found is
  put back; a stop that lands first leaves the seat down. Each restart records its
  outcome (`account-move-outcome.<session>.json`); a skipped one (a turn started in
  between, background work appeared) puts the row back to its waiting reason and is not
  a spent try. At most 3 restarts that ran (or never reported) are asked per worker and
  account, 10 minutes apart; after that the card keeps "Move now".
- One HITL card per new account names every session on the folder (both modes): "on the new
  account ✓" only once that session's launch record says so; otherwise waiting (and
  why), restarting, or still on the old account until it restarts. Each change is a
  new revision of that one card, which the projector edits in place. One DM reminder
  after 30 minutes of waiting; the card closes when every session is on the new
  account, or after 24 hours.

Known limits: the footer wording is Claude Code's and can change; a count it no longer
shows reads as no background work, so the move would end that work. A watcher Monitor
that has stopped while the session env still says Monitor is not discounted, because no
watcher holds the inbox; a seat whose Mod was enabled but whose boot still fell back to a
Monitor waits until "Move now". A worker started
before launch accounts were recorded is never moved and the card says so. A core with
no desktop account store can only move onto whatever account the folder is signed in
to now; nothing here stores or copies a sign-in. With a stored sign-in file, until it
has moved the worker's status line names the account it launched on and "restart to use
<new>" (or "previous account · restart to switch"), never the folder's new account. With
none, it reads "next request uses <new>" until two requests have finished since the change,
then names the new account; its usage is filed under the new account only once the folder's
sign-in has read the same for 15 minutes and the session's transcript records a served
reply to a request started after that. The adoption relies on Claude Code's
behaviour read from 2.1.332 and its stopped-continue wording; a later CLI that words it
otherwise reads as an idle prompt, which is sent nothing and picks up the sign-in on its
next task.

A card decision repeats on each tick until the card is actually created, so one
unreadable capture delays it by a tick rather than suppressing it. The clocks are
tick-bound: with the 300 s timer the three-sighting sustain, not the 90 s line,
decides, so a card lands about ten minutes after first sighting, and a pressed
Escape is typed on the tick after the press. The 90 s line binds only for a tick
of 45 s or less.

Only a dead session is respawned (the death rung below). Every live seat also runs
its own `core-input-watch.py`, ensured by the same tick, so a gate reaches the owner
as a card naming the seat within seconds rather than at the ladder's pace.

**A dead worker that still owes work recovers at the first confirming tick.** A
gone session is not something a host sleep explains, so for such a worker the
resume sample after a reboot counts as first detection and the next tick recovers
it; without a resume, the tick after first detection does. A worker that owes
nothing keeps the full sustain.

**Recovery is narrower than a sweep.** A worker reads its own folder at boot, and a
an accepted sentinel with no result releases to that same worker — the only party allowed to take
it. The ordinary case resolves itself with nobody sweeping. What remains for the
core is work belonging to a worker that will not return, which ends in a question to
the owner, and reporting so a long-accepted delivery is visible.

**Recovery policy (owner-settled).** The core's default duty toward a troubled
worker is to bring that worker back; moving its task to another executor is the
owner's decision, never the core's. In order:

1. Every anomaly enters recovery first. The core diagnoses the cause, then takes
   the action that fits it: a crashed session is relaunched through the launcher;
   an exhausted five-hour quota is recovered by waiting for the window to refresh,
   not by relaunching again and again.
2. While recovery or waiting runs, the task keeps its owner, its context and its
   progress. The core does not run it. A failed delivery is deferred under
   `state/pool-route-retry/<task-id>` and re-delivered by the retry pass; the
   core's own pending-task check treats a deferred task as held, not unprocessed.
3. Offline, a timeout, or a recovery that failed are not, by themselves, an
   authorisation to take the task over.
4. When a takeover has to be considered, the core asks the owner with enough to
   decide: why the worker is unavailable, what was tried, when recovery is expected
   or that it is unknown, and which tasks are affected — then whether to keep
   waiting, or which tasks the core may take over or reassign. The owner may wait
   for the sake of continuity; without an explicit answer the task stays where it is.
5. After the owner agrees, the handoff is explicit: results and context are kept,
   and the original worker is told which tasks moved, so neither side runs them
   twice.

Less noise for the owner means the core carries the diagnosis and the recovery;
a change of executor is still the owner's call.

## Supervision

A periodic OS timer — five minutes, not a session cron — samples **work, not
processes**, writes a deduplicated anomaly record, and routes it to a pre-authorised
remedy or to the core for diagnosis.

| signal | evidence | authorises |
|---|---|---|
| process death | beat expired, session gone, not owner-paused, sustained | a pre-authorised restart |
| task stalled | unfinished work whose progress has not advanced | diagnosis only |
| wedged | session alive, work owed, pane on a gate, limit, abnormal text or a frozen turn, sustained | a card only: escalate, name the cause (proxy restart when proxied), or offer Escape; never a restart |

**Sub-agent activity counts as progress**, or the detector escalates the busiest
workers. Owner-paused outranks every signal. Detection and the pre-authorised remedy
are deterministic code, so they work while the core is stalled or out of quota.

## Crons, delegation, peer contact

**A worker may run crons of its own.** It may not register the *host* cron set (×N),
and its cron's output passes admission as a **request** — a timer is a trigger, not
an authority. Open: durability (a schedule in a session dies with it) and pause.

**Delegation is allowed, owner-initiated, non-compounding.** A worker may submit a
request naming another; never a delivery. A→B does not imply B→C; co-binding grants
nothing. Two budgets, depth and volume — depth 3 with fan-out 5 is 125 well-formed
tasks inside any single cap. Enforced at the Task Bridge. Unrelated to sub-agent
delegation inside a worker's own session.

**No worker↔worker channel, but a path — the front door.** A worker submits a
request; the recipient gets an ordinary delivery and cannot tell submitters apart.
One honest limit: two live sessions on a machine can reach each other through the
*runtime's* inter-session messaging. That carries no envelope, no attested submitter
and no record, so it cannot place work — a debugging affordance, not a path.

**The front door's actual command is `pool_ask.py`** (`skills/worker-pool/scripts/pool_ask.py`;
see its skill's "Talking to the other instances" section). Use it to reach another instance (core
or worker) sharing this host. **Unless a worker has its own agent id,** it shares one bot identity
with the core on every chat bridge, so a room post or @-mention from one is indistinguishable,
bridge-side, from the sender's own output: it reaches no one and triggers nothing, however it is
addressed. `pool_ask.py --workspace "$WS" --to <label|id|core> --ask "..."` writes a real task into
the recipient's own inbox instead. **None of this limits agents that have their own id:** two of
them can post in a room and @-mention each other as usual, whether or not they share a host. For a
core-to-worker ask, `pool_ask.py` itself posts there when the hand-off flag is on: see "s.space
hand-off for a worker with its own agent" below.

## Sets

A declared set delivers to **every** member: one delivery each, ids from
`(parent_id, worker_id)`, member list persisted so a restart finishes minting. First
answer cancels nothing; results are kept and grouped under the parent. Stable ids
prevent duplicate tasks, not duplicate effects.

## Phases and staging

**Phase 1 — delivery.** The router exists from the first install; it already has a
branch for "nothing declared, so the core runs it". Creating worker 1 adds a target,
not a component. Bindings, one durable addressee per line of work, at-most-once
completion, results delivered back.

**Phase 2 — recovery and policy.** Supervision, stranded work, sets, and fallback
policy for an unavailable target — data the owner declares, not a router judgement.
There is **no leaderless mode** — a worker does not claim unassigned work, ever.

Two separately reviewable stages: **first** improve the single-core delivery
mechanism alone (reuse the hardened code, add reconciliation, independent
supervision and durable handoff if needed), verified against session exit, watcher
restart, a missed notification and a stalled consumer; **then** add routing on top.
Sequenced this way the pool release changes routing decisions and nothing underneath
them.

## Implementation

Everything below is normative and meant to be built from directly.

### Layout and formats

```
<workspace>/
  tasks/<task-id>.txt                     payload (bridge header format), immutable after admission
  tasks/archive/<task-id>.txt             terminal
  deliveries/<recipient-id>/<task-id>.txt      sentinel, 0 bytes, pending
  deliveries/<recipient-id>/<task-id>.accepted sentinel, 0 bytes, accepted by one incarnation
  results/<task-id>.txt                   reply body
  state/roster.json                       compiled; router reads only
  state/bindings.json                     owner-authored declarations
  state/workers/<id>.alive                worker beat (mtime only)
  state/watchers/<id>.alive               watcher beat (mtime only)
  state/workers/<id>/done/<task-id>.flag  done-flag
```

`<recipient-id>` is `core` or a worker id. Recipient ids match `[a-z0-9][a-z0-9-]{0,31}`;
a label never appears in a path.

**Payload** — written once by the bridge as `tasks/<task-id>.txt`, in the header
format every bridge already uses: `id:`, `priority:`, `requested_worker:` (optional,
always above `task:` so the strict parse sees it), then `task:` **last**, body below.
`source:`/`channel_id:` are stamped by the gateway lanes *after* `task:` today, so
readers take those two leniently. No JSON payload exists; a reader that wants fields
parses the headers with `local_task_protocol`, never by hand.

**Roster** — compiled by the core on any change to workers, bindings, states or scopes:

```json
{"version":41,"compiled_at":"<RFC3339>",
 "workers":{"7c54b230a8d94ea9b86f52d70134ac68":{"label":"support","display_label":"kc-reviewer-ryan","state":"live","model":"…","scopes":["…"]}},
 "bindings":{"!abc:ag2.space":"7c54b230a8d94ea9b86f52d70134ac68","!def:ag2.space":["7c54b230a8d94ea9b86f52d70134ac68","e1f0a94c73bd4a1e8c6f2b5d09a7e341"]}}
```

A sentinel carries only its lease, so an assignment carries no roster `version`; the router reports the version of the pass in its status output only.

**Model.** A Claude worker's `model` (an alias such as `opus` or `sonnet[1m]`, or a
`claude-*` id, per `src/claude_model_name.py`) is written only by
`pool_roster.set_worker_model` (`pool_manage.py set-model`) and kept across
re-registration. Every start of a Claude worker (spawn, resume, recovery, `enable`,
`reseat`) passes `--model`: the row's model, else the pool default
`WORKER_POOL_DEFAULT_MODEL` (worker-pool manifest `config`, `opus`), read from the manifest
only: a worker starts from the core, a shell or the recovery timer, whose envs differ, so an
env value would move its model on recovery.
A Codex worker carries none. The core and its workers share one Claude config dir, and
a worker that passed no `--model` would run on that dir's `settings.json` model, which
any session's `/model` rewrites. `set-model` applies a change by reseating the one
worker on its own conversation, never by sending `/model`: `/model` saves its pick to
that shared `settings.json` even in a session started with `--model`. The reseat makes
its last owes check and kills the seat while holding that worker's deliveries-folder
lock (`pool_delivery.arbitration`), which `pool_router.deliver_one` takes for every
delivery, so no task lands between the check and the kill; `stop` holds it the same way.
The order is the pool lock, then that one folder lock, and no other lock is taken
under it. A seat that owes work keeps its model until its next start, and so does a
worker on its own folders: its own lane writes its inbox under no lock a restart can
hold. A `/model` typed by hand in a worker's pane
still rewrites the shared default; the core's next start and unpinned sessions follow
it, while every worker start keeps its own `--model`. Sessions their launcher marks
not-a-core (`SUTANDO_CORE_SESSION` set empty) are outside the core model-pin check.

`create_worker.py` validates an existing roster through
`pool_roster.validate_current_roster` before previewing or launching a worker.
Normal and `--dry-run` creation refuse unreadable or malformed rosters and worker
shapes rejected by that validator, reporting the reason before creating an
identity, delivery inbox, session, watcher or recovery timer. An absent roster
remains a valid starting point. This check neither repairs the roster nor adds
validation beyond the existing validator's policy.

Registration still performs its final checks under the roster lock. If the
roster becomes invalid after preflight, creation reports the newly created
worker's id and explains that it will receive nothing until the roster names
it; the live worker and its records are retained.

Once registered, creation starts the worker's own s.space identity by default
(`pool_identity_request.py`, the device-connect flow run in the background; opt out with
`--no-identity` or `WORKER_POOL_IDENTITY_ON_CREATE=0`). That step is reported, never fatal:
a worker whose identity step cannot start is created and answers through the core.

The broker's complete `display.worker_labels` map is applied atomically under
the roster lock. `worker_label_config_version` tracks the last fully applied
label snapshot independently of the general `config_version`, and
`worker_label_profile_mxid` scopes that cursor to the enrolled profile. A new
profile may start at a lower version. Unrelated roster compiles preserve both
fields. Retired IDs are ignored. A snapshot with an unknown ID can update
known workers, but it does not advance the label version, so a later poll can
apply the missing worker after registration. A broker label edit can persist
without advancing `config.version`, so reapplying the current version follows
the owner's map and also repairs local label drift. The pool advertisement, session
list, and human status use `display_label` when present. Routing accepts the
display name when unique, while the roster key and base label remain unchanged.

### Router pass

Input is the roster and one admitted task; nothing else may be read.

1. Load `state/roster.json`. **Unreadable or absent → refuse the pass and report.** Never default to the core.
2. Resolve the target: `requested_worker` if present and non-null, else the binding for the task's source, else `core`. A set resolves to its member list.
3. Any target not in the roster resolves to `core`. State is not read.
4. For each target: if `deliveries/<target>/<task-id>.txt` **or** `<task-id>.accepted` already exists, it is delivered — do nothing. **Checking only the pending name would recreate a sentinel for work in flight and deliver it twice.** Otherwise `os.open(…, O_CREAT|O_EXCL)`, treating `EEXIST` as delivered.
5. A set is step 4 once per member; the payload is never copied.

The name keeps `.txt` because the watcher a worker runs emits for no other extension; accepting substitutes the suffix, so a accepted file stops waking anyone.

Order candidates `urgent > normal > low`, then oldest payload `created_at` first.

**Non-exclusive claim folders.** A folder under `deliveries/` that holds a regular file named `.non-exclusive` (`pool_delivery.NON_EXCLUSIVE_MARKER`) takes claims, not deliveries. A service outside the roster can put `<task-id>.accepted` there while it works on a task, and the core's held-readers (`task_dispatch.worker_holds`, `worker_delivery.holder_of`, the Stop hook) count the task as held, the same as for any recipient folder. The router does not: it never counts that folder as the recipient a task is committed to. So a claim beside a worker's delivery is not "two holders", and it is never adopted as a delivery target. Exclusion between the claimant and a worker is the claimant's own job. The marker MUST exist before the first sentinel is written to that folder: a pass that sees the sentinel without it reads the claimant as the committed recipient and never delivers to the bound worker. The marker is read only in a folder that holds a sentinel for the task being decided; a marked folder that does not hold it is ignored without reading the roster, so a committed replay still finishes without a roster. Where the folder does hold the task, a marker that is not a regular file (a directory, a FIFO, or a symlink even to a regular file, since it is read without following links) refuses the pass, like any other unreadable evidence. So does a marker in the `core` folder or a roster worker's folder, or a marker while the roster cannot be read: the marker can only mean "outside the roster", and a real recipient's deliveries are never skipped. The delivery step enforces the same rule under the folder lock: it never writes or adopts a sentinel in a folder carrying the marker, and refuses the pass instead. One routing pass reads the roster once and uses that snapshot for marker eligibility and for the target. A claimant that dies without removing its sentinel leaves the task held with nobody answering; surfacing that is tracked in #5132.

### Worker loop

1. Watch `deliveries/<me>/`, plus one sweep of the same folder at boot. The sweep is not optional: a delivery written while the session was down produces no event.
2. Candidates are entries ending in `.txt`.
3. Accept: `os.rename(<task-id>.txt, <task-id>.accepted)`. **`OSError` means somebody won the race — skip the task and continue.** It is the core releasing, or another incarnation of this same worker.
4. Read `tasks/<task-id>.txt`. **Missing → the payload was archived under it; remove the stale sentinel and continue.**
5. Execute, then `finish`.

A worker reads no directory but its own, never lists `tasks/`, and never takes work
that was not moved to it. This is the rescue line's `acquire_work` with its
unassigned-pool fallback removed: that fallback let a worker take work nobody
addressed to it, which is routing by another name.

### finish — the single completion path

Refuse, writing nothing, unless all three hold: the caller holds `deliveries/<me>/<task-id>.accepted`; the body's first line is exactly `task: <task-id>`; the body after that line is non-empty.

Then, in this order, each step durable before the next:

1. `results/<task-id>.txt` — write to `results/.tmp-<me>-<task-id>`, `fsync`, `os.rename` into place.
2. `state/workers/<me>/done/<task-id>.flag` — create, `fsync`.
3. Remove the sentinel, then `os.rename` the payload into `tasks/archive/<task-id>.txt`.

Archiving is no-clobber: on collision mint `<task-id>.txt.1`, `.2`, …

### Residue, read at boot

| on disk | means | do |
|---|---|---|
| result, no flag | completed, flag write was interrupted | write the flag, finish the archive; never re-run |
| flag, no result | finished; the bridge already drained the result | archive; never re-run — the flag alone is terminal |
| `.accepted`, no result | died mid-work | rename back to `<task-id>.txt`; the same worker retakes it |
| sentinel, no payload | payload already archived | remove the sentinel |
| payload, no sentinel, not archived | never routed | leave it; the router will place it |

### Supervision timer

An OS timer, 300 s, independent of any agent session.

1. For each worker in the roster that is not `retired` or owner-paused, collect: beat age, whether a session is running, count of `.accepted` files, and the newest `mtime` among its done-flags and results.
2. **Process death** — beat older than 90 s *and* no session *and* not paused, on three consecutive ticks → the pre-authorised remedy: restart that worker's process. Deterministic; needs no core.
3. **Task stalled** — holds `.accepted` files whose age exceeds a threshold while no done-flag or result has appeared → write an anomaly record and route it to the core for diagnosis. **Never authorises a restart.**
4. Anomaly records are deduplicated on `(worker-id, signal)` and cleared when work advances.
5. Verification is that work advanced, not that a process returned.

Sub-agent activity counts as progress. A future-dated beat counts as stale.

**Suspension.** The host that owns the pool can stop it healing workers while that host is
deliberately down, and bring them straight back when it returns:

```
pool_remedy.py --workspace WS --repo REPO --suspend <reason>   # writes state/pool-suspended
pool_remedy.py --workspace WS --repo REPO --resume             # lifts it, then one sweep
```

- While `state/pool-suspended` exists, a sweep observes only: no restart, re-arm, card or
  supervisor start, and the death ladder does not advance. The marker is re-read before every
  action, so a suspension that lands mid-sweep stops the rest of it.
- `--suspend` records which workers the stop takes down: every supervised, non-paused worker not
  already in a death episode, meaning neither escalated nor with a death sample counted (a worker
  alive at the stop but with a stale beat is left out). It reads the ladder's own state, so no
  probe delays a quit; if that state can't be read, it still suspends and names no workers.
  While suspended, escalations are still reported, never acted on.
- `--resume` restarts only those workers, outside the ladder (a deliberate stop is not a
  failure), and clears their ladder evidence. A worker already dead or escalated before the stop
  keeps its ladder. Without a marker it is just a sweep.
- The marker never expires; only `--resume` lifts it. health-check warns (`pool-suspended`) when it is still present while a core is running. It is separate from the owner's
  per-worker `paused` marker, which the host must not use.

**Owner restart.** Once the ladder escalates, sweeps only report that worker. The owner brings
it back with one command, which an app may put behind a button:

```
pool_remedy.py --workspace WS --repo REPO --restart <worker-id>
```

- The CLI has no authorisation gate of its own: the caller (the app's click) is the owner's
  authorisation. It has no `--dry-run`.
- It prints one JSON line, `{"worker_id", "result", "detail"}`, whatever happens. `result` is
  `restarted`, `already-running`, `paused`, `suspended` or `failed`. It exits 0 except for
  `failed` (1) and an invalid id (2). Every `failed` names why in `detail.why`.
- It only (re)starts a dead session. A live worker is left alone, wedged or not: it answers
  `already-running`, loses only its death ladder, and keeps its wedge and watcher ladders, so a
  wedge card still stands. A paused worker and a suspended pool are not restarted.
- `restarted` forgets that worker's whole ladder entry, since every rung was evidence about the
  old session, and ensures its inbox supervisor and input watcher at once rather than on the
  next sweep. A failure in that bookkeeping is reported in `detail.errors`, not raised.
- It takes the same lock (`state/pool-remedy.lock`) as `--sweep`, `--recipient` and `--resume`
  for its whole act-and-save, so a click and a sweep never recover the same worker or save over
  each other's ladder. It waits up to 45 s for a sweep in progress, then answers `failed` with
  `why: "pool busy…"`. `--suspend` never waits for it: a quit must not be delayed.

### Stage 1 — single-core delivery, no routing

**No luggage.** New code on `main`, written to this document, against what `main`
actually has: `watch-tasks-stream.sh`, the Task Bridge, and the core. The rescue line
is consulted the way a reference is — for the failures it already paid for, named in
the notes — and nothing is carried across.

Scope: keep one recipient, `core`. Give the watcher a supervision unit, add the boot sweep and residue rules.

**Moving the core's intake to `deliveries/core/` is DEFERRED, not cancelled** (owner, 2026-09-10, relayed:
*"let's keep the current version, in the short term, we want to prioritize stability"*). Until then the core
keeps today's shape — the router's handler declines a task it does not place, and the watcher hands it to the
core exactly as it did before any pool existed. That is the bypass this section otherwise permits, chosen
deliberately rather than by omission.

**Revisit trigger:** a second worker exists, or the first feature that must cover both the core and a worker is
specified — whichever comes first. The cost being accepted meanwhile is two intake protocols, so every such
feature is written twice, and the router's accounting stays incomplete for tasks it declined.

Acceptance, all four required:
- **Session exit** — kill the session mid-task; on restart, pending deliveries are announced and the in-flight one is retaken.
- **Watcher restart** — kill the watcher; deliveries written while it was down are announced on its return.
- **Missed notification** — write a delivery with no watcher running; it is found by the boot sweep.
- **Stalled consumer** — stop draining; the watcher must not block or lose an event.

Plus a **parity test**: one task end to end through a zero-worker install, byte-identical result file, and no routing decision taken.

### Stage 2 — routing

Scope: roster compiler, router pass, per-recipient folders, worker states, the supervision timer.

Acceptance:
- Replay: same roster and task in, same deliveries out, with no pool running.
- A declared set writes one sentinel per member and exactly one payload.
- A target not on the roster is delivered to the core; a target on the roster but not live still receives its delivery, and nothing is written to any other folder.
- A missing roster refuses rather than defaulting to the core.
- Concurrent accept and release leave exactly one winner, the loser seeing `OSError`.
- Removing the last worker returns the install to the Stage 1 state, and the same code runs in both directions.

### The rescue line

The previous pool lived on an unmerged rescue branch in a separate checkout,
carrying the affinity-era `state/pool/` this design retires. It is the **reference,
not the base**: read for what it learned, never merged or built on.

**It is no longer running** (2026-09-09). Both cores were stopped before Stage 1
began, with an empty queue and no assignments in flight, so Stage 1 starts on a
clear field rather than beside a live predecessor. What remains is dead state —
`state/pool/affinity.json`, `assignments.json` and their siblings — which Stage 1
neither reads nor migrates; removing it is a separate cleanup.

### s.space hand-off for a worker with its own agent (flag)

Behind `WORKER_POOL_SSPACE_HANDOFF` (worker-pool manifest `config`, off by default), `pool_ask`
from the core at team tier to a worker whose identity row is enabled skips the task file and the
router. The core's agent posts one ordinary message to the worker's agent in the configured
hand-off room, records the ask, and returns at once; the worker's threaded reply reaches the core as a
new task, and `pool_ask --asked` lists the recorded asks the asked agent has not answered.
Relayed asks, parent-held asks, a worker's own ask and the usage-limit recovery probe (which
names its routed payload) stay on the folder. A hand-off carries the tier the room gives the core's
agent, so owner-tier work is not delegated this way. Use and authority: `skills/worker-pool/SKILL.md`.

### Migration

Both intakes coexist for a release or two. The rule that must hold: **a task is delivered exactly once.** The Task Bridge stamps which intake owns a task at admission, and the old path skips anything stamped for the new one. Removing the old path is its own change, after a release with no dual-path incidents.

## Out of scope for v1

Each of these is out of scope for v1, and none is an oversight.

- **Bindings that change themselves** are out of scope — sticky affinity, learned or decaying bindings, and the `affinity` file the current implementation carries.
- **Auto-scale** in either direction is out of scope; the router reports saturation and does not resize the pool.
- **Cloud or remote workers** are out of scope: `os.rename` is atomic on one filesystem and is not atomic across a replicated one.
- **A database-backed store** is not used; the filesystem is the store.
- **A scheduling loop inside a worker** is out of scope — its crons are not one.
- **Dedup, access tiers, envelope shape and result markers** are not covered here; they have their own owners.

## Open questions

1. Migrating in-flight work when the layout moves to per-recipient folders.
2. Delegation's depth and volume budgets, and the authorisation record behind them.
3. The parent contract for a set: completion, cancellation, downstream idempotency.
4. How a remote worker carries request, assignment and acceptance without a shared inode.
5. Identity persistence versus context restoration — resuming is not remembering.
6. How a steering message reaches the in-flight task it steers.
7. Per-worker schedule durability, and suppression on pause.

### Usage-limit recovery requests

A live pane classified as `limit` with outstanding deliveries uses a separate
persisted wait, instead of the watcher-loss or human-card ladder. A printed reset
time (including its named timezone) sets the first due time, parsed once per
banner: an unchanged banner keeps that deadline across midnight, and a yearless
date more than half a year past names the next year. A time without a date names
its next occurrence, rolling to tomorrow if it is not in the future; an explicit
`today` or dated past reset stays past. Month/day dates accept an optional comma.
Unreadable or absent reset text uses a 15-minute probe interval. A due tick requests one fresh turn
through `pool_ask` and the normal recipient routing path, asking the worker to
re-arm its session watcher and process its existing inbox. For Claude, a fresh limit capture and empty composer permit a wake-up line
through the existing guarded line sender, pointing at that routed payload.
Under its lock, the sender rechecks both the empty composer and that the pane
still waits on the limit alone (`--require-limit`: no running turn, no other
dialog); refusals consume an attempt
and retain the queued task. The worker is never restarted for this action.

Still-limited observations back off for 15, 30, 60 and 120 minutes, with at most
four delivery requests before escalation. A worker whose session is older than its own folders can't be woken
by any of them: the owner gets a card with **Restart this worker** at the first one. A press restarts it once, and only while it stands at its
limit or is idle with no background work; when it doesn't work, the card says why. The attempt count survives supervisor
restarts and every non-limit observation except an idle pane: a recovery
submission can show a spinner before the same refusal returns, so only a turn
that finished without a limit starts a new episode. Paused workers and workers without outstanding work receive no request.

The standalone notifier deliberately holds limit refusals. The bounded recovery
action supplies the wake-up through the guarded sender instead of waiting for
that notifier. A successful send proves submission, not that the provider accepted
the turn; continued limit observations use the same backoff. Non-Claude workers
are currently refused by the recovery action.
