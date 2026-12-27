# Codex CLI as the Sutando core

Sutando can use either Claude Code or Codex CLI as its persistent task
execution core. Claude remains the upgrade-safe default. To select Codex, add
this gitignored per-clone override:

```json
{
  "core": { "runtime": "codex" }
}
```

Save it as `sutando.config.local.json`, then run:

> **Never run `--restart` from inside the sutando-core session** — it kills the core's
> window, which is the agent running the command. Run it from a terminal outside the core,
> or have the owner type `restart core` (or `stop core`) in a **Discord** DM or in their
> **s.space** DM with one of their own agents (the core's, or a pool worker's). Those are the two
> adapters wired to it: `src/discord-bridge.py`, and the gateway bridge through the
> `OWNER_DM_COMMAND` hook that `src/remote-gateway-bridge.py` installs; slack and telegram do not
> import `core_restart_intent`. It needs Sutando.app running to consume the intent. In s.space only
> the owner's own new top-level message in that DM counts, sent within the last 5 minutes: a
> room, a reply, an edit or a late redelivery stays an ordinary message. Each message is claimed
> by its own id (`<workspace>/state/core-restart-claims/`, kept 10 minutes) before the intent is
> written, so a message the bridge handles twice acts at most once and is answered once. If the
> bridge was interrupted between the claim and the intent, the answer says the request was
> interrupted and the owner sends the command again as a new message.
>
> The intent *policy* itself lives in two places, not one: `src/core_restart_intent.py` and a
> hand-written Swift mirror in `src/Sutando/main.swift` (`:427`, `:2661` — "mirror
> core_restart_intent.py exactly": consume-before-act, 10-minute staleness drop). They are kept
> in sync by comment, so a change to one is a change owed to the other.
>
> This is a rule to keep, not a guard that
> keeps it: the Codex launcher exports `SUTANDO_CORE_SESSION=1` unconditionally
> (`src/agent/codex/cli/start-cli.sh:39`) and its `--restart` branch (`:242-244`) does no
> inherited-marker check, so the call is not refused on this path.

```bash
codex login status
bash skills/install.sh
bash src/agent/start-cli.sh --restart
```

That command starts the core and the local agent API (`127.0.0.1:7843`) when
nothing serves it yet; the s.space desktop hands its connect code to that API,
so a core moved to s.space from the desktop needs it running. It does not start
the other local services (voice, web client, dashboard, bridges): for those, start
everything with `bash src/startup.sh`, which then launches the same core.

With `core.runtime: codex`, `skills/install.sh` links every repo skill and every
`<workspace>/skills/` skill into `$CODEX_HOME/skills/` (resolved by
`scripts/sutando-config.sh codex-home-path skills`) as well as Claude's skills
directory. Codex's bundled `.system/` skills and any entry already there with the
same name are left alone. Codex reads skills at session start, so restart the core
after installing.

For skills shared through s.space, the [room skills adapter](../skills/agent-room-ops/SKILL.md#share-or-install-a-room-skill)
writes the approved version directly into the configured Codex skills directory.
It verifies each file and the package digest and preserves bundled links and local edits.
A running session can read the returned SKILL.md immediately. The next session
discovers the skill on startup. The adapter never restarts the core automatically.

The tracked `type=codex` config entry sets `CODEX_HOME=~/.codex`, deliberately
reusing the user's authenticated Codex installation rather than copying login
tokens into the Sutando workspace. A local config may replace
`core_config_dirs` to select another home; because arrays replace wholesale,
include every Claude/Codex entry you still need.

## Runtime behavior

`src/agent/start-cli.sh` is the only generic launch/restart entry point. It
resolves `core.runtime` and delegates to the matching implementation.

The Codex implementation:

- is selected before startup touches Claude credentials, so `startup.sh` does
  not copy Claude login state or run the Claude-only preflight for a Codex core;
- exports the configured `CODEX_HOME` and requires `codex login status` to pass
  before any background service launches;
- resolves `CLAUDE_CONFIG_DIR` the same way the Claude launcher does (the
  configured `core_config_dirs[type=claude]`, else `<workspace>/.claude-sutando`),
  refusing to start when that configuration is invalid, and forwards it with
  `CODEX_HOME` into the core session, so skills that read the engine's channel
  state (such as `ag2space/access.json`) find it whichever CLI is the core;
- starts the local agent API on port 7843 when nothing listens there (skipped with
  `--external-helpers`, whose embedder owns its services);
- owns the same `sutando-core` tmux session used by the menu bar, health checks,
  and terminal attachment;
- validates `codex` availability and authentication before changing the live
  session;
- uses approval policy `never` and sandbox `danger-full-access`, matching the
  full local access required by the owner core;
- enables web search and makes the user's home directory available;
- raises Codex's 32 KiB `project_doc_max_bytes` default, which otherwise drops the
  tail of the checkout's `AGENTS.md`;
- on a desktop-hosted checkout (`<app-support>/engine/<checkout>`), links the
  host's `engine/AGENTS.md` into `$CODEX_HOME/AGENTS.md`
  (`src/codex_host_instructions.py`). Codex reads AGENTS.md only from its project
  root down, so without the link a Codex core never sees the host's first-contact
  and Getting started instructions that a Claude core reads from the parent
  directory. The link is only ever made in the app-private Codex home the launcher
  created: `CODEX_HOME` must be absolute, contain no `..`, and have no symlink or
  non-directory component anywhere. Otherwise the helper refuses it as `invalid-home`,
  creates nothing and the launcher warns; a symlinked `CODEX_HOME` is never followed.
  One owner, `src/codex_home.py` (shell adapter `src/agent/codex/codex-home.sh`),
  resolves the configured Codex home once, checks it with the helper's mutation-free
  `--check`, and creates it only after an explicit `ok` or `no-host`. The startup auth
  preflight, the core launcher, the worker launcher and `skills/install.sh` all call it
  and create nothing themselves; project trust, the host link and the reset timer are
  handed its one resolved home and skip when it is empty. A missing interpreter, a
  failing or silent checker, or a desktop env name other than `CODEX_HOME` (the only one
  Codex reads) refuses. `skills/install.sh` takes its `skills/` folder from the same
  owner (`codex_home.py child`), which on a desktop host refuses a `skills` that is a
  symlink or not a directory, so no skill is linked through it into another tree,
  the owner's `~/.codex/skills` included. A non-desktop checkout is unchanged: its home is created as
  before and the effective home is the one Codex reads. A `CODEX_HOME` that is, case-folded and Unicode-normalized (as APFS compares names), any spelling of `~/.codex` or below
  is refused as `owner-home` from its path alone, before anything is created. The
  spellings are `$HOME/.codex`, `realpath($HOME)/.codex`, and every target its symlink
  chain names, read textually whether or not the target exists; a chain of more than 32
  links (Darwin's limit) refuses. The helper walks down from `/`
  one real directory at a time (`O_DIRECTORY|O_NOFOLLOW`, relative to the parent's
  descriptor). Before each step and before each directory it creates, it compares the
  open directory's identity with the owner's `~/.codex`, or, while that does not exist
  yet, with its nearest existing ancestor plus the missing names compared the same way. A match,
  or an identity it cannot read, refuses the link. That owner record is read again before
  every directory it creates and right before the link, and any change observed by the
  recheck refuses. The helper protects against pre-existing/stable aliases and owner-home
  changes observed before each mutation. Concurrent replacement or retargeting of
  `$HOME/.codex` (or an ancestor) by the user or another same-UID process while the helper
  runs is unsupported. In that worst case the host AGENTS.md link can be created in the
  app home at the instant another process makes that home reachable as `~/.codex`; the
  helper still never removes or replaces an existing entry. Anything already at
  `$CODEX_HOME/AGENTS.md`, a broken link included, is left as it is, with a warning.
  Codex reads `$CODEX_HOME/AGENTS.override.md` in place of `AGENTS.md` only when it can
  open it as a regular file whose whole content (read to EOF, no cap) is not blank:
  content that is not valid UTF-8 counts, any non-whitespace character (a NUL included)
  counts, and blank means only Unicode
  White_Space characters, as Rust's `char::is_whitespace` (U+0009 to U+000D, U+0020,
  U+0085, U+00A0, U+1680, U+2000 to U+200A, U+2028, U+2029, U+202F, U+205F, U+3000).
  So an empty or whitespace-only file, a directory, FIFO, dangling or looping link, or an unreadable
  file there does not count and the link is made. When a readable override
  exists, the launcher links nothing, leaves it as it is and warns that the core reads
  it instead of the host's file;
- honors `SUTANDO_CORE_MODEL`, `SUTANDO_CORE_WORKING_DIR`, and the more specific
  `SUTANDO_CODEX_WORKING_DIR`;
- runs a separate managed `sutando-core-watcher` tmux session that converts
  task-file events into queued Codex prompts, including exact task and result
  paths;
- runs the shared core supervisor so dashboard/runtime health signals continue
  to update when Codex is selected;
- runs a separate `sutando-core-observer` tmux session (`cli/codex-observer.mjs`)
  that follows the core's rollout file and writes its HealthStatus runtime
  observation record (`docs/health-snapshot.md`, "Runtime observation");
- restarts the core and notifier together, preventing duplicate task consumers;
- replaces only the core's own window on `--restart` (the window started as
  `codex`, or `claude` when switching runtimes), so sibling windows in the
  session, such as the desktop's `gateway-<instance>` lanes, keep running. When
  the session outlives its core window (the core exited), the next launch heals
  it the same way: it recreates the core as the session's lowest-index window,
  where the task notifier types, and leaves every sibling untouched. A session
  with no other window still ends with its core, as before. A live window that is neither a
  known sibling (`gateway-*`, `monitor`) nor started as `codex` could be a core the
  launcher cannot identify, so it refuses to heal (exit 3) rather than start a second core.

### Pickup while delegated work continues

The managed core notifier keeps reading task announcements while a previously
submitted task awaits its final result. Every new submission, including the first
one after notifier restart, requires a fresh, healthy, idle observer record bound
to the same core process incarnation. Missing, unknown, stale or moving runtime
state blocks submission even if the terminal looks idle. The launcher gives a genuinely new CLI process a fixed managed liveness prompt:
reply READY without tools, files, or external messages. Existing processes are never
sent this bootstrap on adoption or notifier restart. The normal observer must see
the resulting successful turn before task admission; there is no pane-only fallback. The observer must be restarted to emit incarnation data.
It admits another task only when the
terminal is positively idle and empty, and the observer has witnessed the exact
submitted prompt in a successfully completed **parent** turn. The receipt binds
the prompt digest, its acceptance/completion times and the core process incarnation.
Subagent completions, aborted/failed turns, stale observations and an idle-looking
composer alone cannot release the next prompt. Pool-worker notifiers keep their
existing serial behavior; this does not enable `codex queue` or interrupt a busy turn.

The shared in-flight writer records intent before Enter. A confirmed parent-turn
receipt is remembered separately until the actual task result arrives, so notifier
restarts and later observer turns do not replay delegated work. Related workstream
context remains available until the result is found or the task payload disappears.
Startup and shutdown reconcile retained artifacts, including tasks completed while
the notifier was down and therefore omitted from the watcher’s pending sweep.
Without an explicit `SUTANDO_NOTIFIER_RETRY_INTERVAL`, matching healthy turns are
checked every second; empty, refused, uncertain or held queues wait 30 seconds.
An explicit interval must be an integer from 1 to 3600 seconds; invalid values
refuse notifier startup with a diagnostic. Watcher task announcements wake either wait
immediately; these intervals do not change admission or recovery eligibility.
A new core incarnation invalidates the prior incarnation's markers, as in the
existing shared marker contract; restarting the core is not a duplicate-free retry
for work that might have completed externally.

Missing proof falls back to waiting for the task's result. After the existing
completion deadline, an uncertain submission is retained **without automatic
replay**, and `codex-task-notifier` health reports a warning. A crash between the
intent record and Enter can therefore require operator inspection. No automatic
restart or unsafe keystroke recovery is performed. A fully observed failed root turn carries a separate terminal receipt; it never
acknowledges a task. For `server_overloaded` only, the notifier can send the same
liveness prompt after a fixed 30-second backoff when no in-flight or yielded task
markers remain and the positively empty pane and process incarnation still match.
A durable claim is written before typing. At most one probe is allowed until a
later successfully completed correlated turn, including across notifier restarts and uncertain
keystroke outcomes. A failed probe therefore cannot loop requests. Login, quota,
unclassified API errors, aborted turns, incomplete history and unresolved submitted
tasks require explicit recovery or disposition. They remain queued without replay.
Pre-admission refusals are deduplicated in local diagnostics and reported by health.
The fixed tool-free READY check fits a normal 80-column pane. Recovery requires
one fully visible composer row and a recognized footer; wrapped or ambiguous drafts
are refused without folding whitespace. After one paste, recovery polls for up to
2 seconds on a monotonic clock for the exact probe, accepting only empty or exact
byte-prefix renderings while waiting. Each check refreshes the candidate receipt
and process incarnation; unknown or foreign composer content fails closed. Existing
subprocess timeouts still apply, so this is not a hard 2-second wall-clock limit.
Recovery never pastes again, and a timeout or refusal leaves the claim spent.
If a recovery paste leaves a READY check draft or the staged text does not match,
the claim remains spent. Inspect the pane and manually clear only the draft you
recognize; automation never clears an unknown human composer to retry recovery.
For task pickup, a typing failure before Enter is still retried; this change does not establish its underlying cause.

For a trial, restart the managed notifier and observer to load the new code. The
local `state/codex-pickup.json` records startup code hashes, fixed event counters,
and the latest 64 timing events. Task keys are hashed; prompt text, pane contents,
account identifiers and helper stderr are not copied into this evidence. These
records stay local; publication requires a separate audience/privacy check.
A useful live witness has a parent return while its worker remains outstanding,
then a second task answered before the first result. Unit tests alone are not
that live witness.

Task wakeups leave tmux copy mode before typing. The shared sender issues
`copy-mode -q` and then, in the same tmux command list, an `if-shell -F
'#{pane_in_mode}'` that sends the keys only if the pane is not in a mode at that
moment; tmux can run hooks between the commands of a list, so a pane a hook put back
into a mode gets nothing and the send returns 1. That one call is
bounded to 5 seconds, then a 1-second TERM grace before KILL. It buffers stdout and stderr in
private temporary files, so a stopped tmux server cannot keep the caller
waiting on an output pipe after the client exits. Killing a client does not withdraw
a request already queued with a stopped server, so the send runs inside `if-shell`
only if tmux can claim a one-time ticket file when it executes and the sending
guard process is still alive after the claim: same pid, same start time
(`ps -o lstart`, read with `LC_ALL=C TZ=UTC` on both sides, so a server started in
another zone or locale still matches), not a zombie. Otherwise the claim is renamed
`ticket.orphaned` and nothing is sent, with or without a later sender. On timeout the
sender revokes the ticket first, so a request tmux reaches after the sender has
returned 124 sends nothing. If the ticket was already claimed at timeout, the
outcome is uncertain: status 125 retains a socket-wide fence at
`<socket>.pane-keys-lock`. Every caller must acquire the same OS file lock before
sending, so retries, Enter and recovery keys cannot reach the server
while an uncertain send is outstanding. The file lock releases automatically on
process death and is not inherited by tmux. Contention returns 75 (busy), rather
than 125 (uncertain). A successful tmux reply whose ticket was not claimed, or was orphaned, is a failed send (status 1); any other outcome after a claim, including a signal-killed client, keeps the fence (125).
The guard stores the unique ticket path before submitting
the command. TERM cleanup revokes an unclaimed ticket; after SIGKILL, the next
sender revokes it under the file lock and removes that generation's work directory.
A claimed or unreadable ticket record remains fenced. A claim later renamed
`ticket.orphaned` proves nothing was sent, so the next sender clears the fence it raised. Normal completion clears the pending record, while the guard's
mutex stays in place for later senders. A legacy empty fence requires recovery.

An uncertain send blocks automation on every pane of that socket. To recover,
stop the old tmux server, reconcile the affected task and composer (the send may
have applied), then explicitly clear the fence before starting a fresh server:

```bash
PY="$(bash scripts/sutando-config.sh python-bin)"
"$PY" src/tmux_pane_keys.py recover "$SUTANDO_TMUX_SOCKET"
```

Recovery takes the same file lock and refuses with 75 while a sender is active;
never delete the mutex to bypass it. A guard with no lockable mutex file (a dangling
link, a plain file, a missing or non-file mutex) has no holder, so recovery replaces it. `health-check.py` reports a standing or
unreadable fence as a `pane-key-fence` failure, with the socket path and recovery
instruction. Active contention is healthy. Health checks never clear a fence.
Do not clear the lock while an old request can still run. This state is tied to
the IPC socket and survives notifier restarts. Only an atomically revoked,
unclaimed ticket or an orphaned claim is automatically recovered; uncertainty never expires.
Explicit typing failures with
no staged prompt skip Enter and defer the task; an Enter failure with the prompt still staged
also defers after the configured confirmation retries. An unobservable successful
send keeps the existing advisory behavior. A race with scrolling can leave the
attached terminal's jump prompt visible; Escape dismisses that client prompt.

## s.space MCP without the desktop app

The s.space desktop app writes an `ag2-space` entry into `$CODEX_HOME/config.toml`.
A Codex core set up without the app has no such entry, so it has no s.space
Actions (`room.commons.*` included) until you add the hosted server yourself.

The MCP endpoint belongs to the homeserver your agent is on, so take it from your
primary connection rather than from a fixed URL. Each DotSpace in the registry
(`DEFAULT_INSTANCES` in `src/dotspace.py`, or `core.dotspace.instances` in your
config) names its `mcp_url`:

```bash
server="${AG2_SERVER:-$(python3 scripts/connections.py list --json \
  | python3 -c 'import json,sys; print(next((r["server"] for r in json.load(sys.stdin) if r["primary"]), ""))')}"
mcp_url=""
if [ -z "$server" ]; then
  echo "no primary connection: set AG2_SERVER=<your homeserver, e.g. ag2.space> and rerun" >&2
else
  mcp_url=$(python3 src/dotspace.py "$server" | python3 -c 'import json,sys; print(json.load(sys.stdin)["mcp_url"])')
  [ -n "$mcp_url" ] && echo "$mcp_url" || echo "no mcp_url registered for $server: add it under core.dotspace.instances" >&2
fi
```

With no connections record (a Codex core set up without the app) the first check prints the fix
and leaves `$mcp_url` empty: export `AG2_SERVER` with your homeserver and rerun. Do not continue
with an empty URL.

Find the Codex home with `bash scripts/sutando-config.sh core-config-dir-value codex`,
then add that URL to its `config.toml`:

```toml
[mcp_servers.ag2-space]
url = "<the mcp_url printed above>"
```

`codex mcp add ag2-space --url "$mcp_url"` writes the same entry
and starts the sign-in. The server uses OAuth, so no token goes in the file:

```bash
codex mcp login ag2-space   # sign in to s.space in the browser
codex mcp list              # ag2-space: enabled, Auth no longer "Not logged in"
```

That connection acts as you. To act as your agent, call the server's `agent_link`
tool once from a Codex session with the one-time link code on the agent's
settings page in s.space. Restart the core afterwards
(`bash src/agent/start-cli.sh --restart`, from outside the core session).

## Externally managed monitor and heartbeat

An embedder that owns both helpers can opt out of the launcher's helper lifecycle:

```bash
bash src/agent/start-cli.sh --runtime codex --external-helpers "$RECEIPTS"
```

`$RECEIPTS` must be an existing owner-private directory below the resolved
workspace's `state/`. Start the real helpers from the selected checkout with
absolute script paths, the same resolved workspace and the selected
`SUTANDO_TMUX_SOCKET` / `SUTANDO_TMUX_SESSION`:

```bash
python3 "$REPO/src/core-input-watch.py" --socket "$SUTANDO_TMUX_SOCKET" \
  --session "$SUTANDO_TMUX_SESSION" --out "$WORKSPACE/state/core-supervisor.json" \
  --no-auto-answer --no-chat-escalation --helper-receipt-dir "$RECEIPTS"
python3 "$REPO/src/core_heartbeat.py" --helper-receipt-dir "$RECEIPTS"
```

The embedder starts these as its own processes with private log destinations.
Each helper atomically writes its own `monitor.json` or `heartbeat.json` receipt
(mode 0600), naming its actual PID/start identity and resolved configuration.
One-shot or active-monitor modes refuse receipt publication. The launcher checks
receipt ownership, live kernel argv/start identity, checkout, workspace, socket,
session and passive policy before changing the core and again after startup.
The initial process identities are pinned across these checks; a different valid
helper cannot silently replace one during launch.
Missing, stale, unreadable or mismatched helpers fail the launch; there is no
helper spawn, replacement, log redirect or heartbeat stop in this mode, including
`--restart`. Other runtimes reject this option. Without it, behavior is unchanged.

Receipts are startup identity evidence, not core readiness or a security boundary
against the same OS user. The embedder must independently observe actual core
readiness and keep supervising both helper processes. A post-start failure can
leave the new core running; its owner must stop it. This option does not disable
schedulers, earned-reset timers, authentication checks or the task notifier, and
does not isolate the Codex application home. It must not be treated as a general
sandbox or as permission to fabricate helper state.

### Leave schedule provisioning to the caller

An embedder can independently pass `--no-schedule-reconcile` to skip startup's
durable-cron reconciliation, Codex scheduler installation and earned-reset timer
installation for that invocation:

```bash
bash src/agent/start-cli.sh --runtime codex --external-helpers "$RECEIPTS" \
  --no-schedule-reconcile
```

This does not stop, disable or rewrite existing jobs, change their configuration,
or suppress tasks they already deliver. The caller owns schedule provisioning;
pending schedules are not installed by this launch. Without the flag, all three
startup reconciliation paths run as before. The flag is Codex-only, takes no value
and is not persisted: pass it again on each invocation, including `--restart`.
Authentication, helper checks, the notifier and core startup remain active.
The flag does not isolate the Codex home or change helper ownership by itself.

## The core monitor follows the code on disk

The core supervisor's monitor (`src/core-input-watch.py`) runs outside the core's session and
outlives a core restart. Both runtime launchers start it through `src/agent/core-monitor.sh`,
which stamps it (`--launch-stamp`) with a version of every file under `src/` it loads in its
own process (`python3 src/core_monitor_reload.py files` lists them), the interpreter and its
arguments. A later launcher run that finds the monitor on another stamp stops that one process
and starts a new one. Reading what runs, stopping and starting happen under one lock per
socket and session (`<workspace>/state/locks/core-monitor-<key>.lock`, an flock the kernel
releases when its holder exits), so two launcher runs at once leave one monitor; a run that
cannot have the lock in 20 seconds starts nothing and says so. A process check that cannot answer
(`pgrep` failing with anything but "no match", an unreadable command line) is never read as
"nothing runs": nothing is stopped or started, and one line says why. It is left running, with one line saying why, when it is not this
socket's and session's core monitor, when it is the process that started the launch, or while
it holds something open: a gate on the core's pane, an answer it has just typed, a limit hold
or an account continue. The next launcher run after that replaces it. A worker seat's monitor
is not covered: it runs in the seat's own companion session and ends with the seat. An
externally managed monitor (below) is the host's to restart.

Nothing re-checks the core's monitor while the core keeps running: it follows new code only at the next
launcher run (a start, a restart or an attach). A pool worker's monitor has no launcher, so the pool's sweep
does it (`pool_remedy.replace_input_watch`): it compares the stamp in the monitor's start command with
`core_monitor_reload.code_version`, a hash of the same files, and replaces at most one per sweep. It holds the
lock the monitor keeps through each tick (`state/locks/monitor-tick-<state file>.lock`), so it never ends one in
the middle of an answer. That counts only when the monitor's own reading says that process takes the lock
(`tick_lock`: its pid, and `held`); one that could not take it says `held: false` before it acts again, and, like
an older one that says nothing, is replaced only while no prompt is on the worker's screen or in its reading. The
sweep ends only the monitor and its own `-input` session. A new monitor that writes no
reading is reported in the sweep's output (`input_watches`), and no other is moved to that code until it does.

## Blocked-dialog hooks (on by default)

The core supervisor (`src/core-input-watch.py`) decides whether the core is blocked on its
owner. On Claude it reads the CLI's own hook events (`src/core_block_signal.py`) and uses the
screen only for screens no hook reports (sign-in, usage limits, startup trust). Codex can
send the same events, but Codex runs a session's hooks only once they are trusted in `/hooks`,
and an untrusted hook is skipped or asks for review at startup, which a headless core never
answers.

The launcher registers them on every Codex CLI core launch (not on an app-server seat, below,
which draws no TUI dialog for the supervisor to read): it passes `PermissionRequest`,
`PreToolUse`, `PostToolUse`, `UserPromptSubmit` and `Stop` hooks as `-c hooks.<Event>=…`
overrides for that run only.

Before that it records trust for exactly those five hooks, the way an approval in `/hooks`
does: it starts `codex app-server` against the core's Codex home, asks Codex for each hook's
key and hash (`hooks/list`), and has Codex write the record itself (`config/value/write`,
upserting `hooks.state."/<session-flags>/config.toml:<event>:0:0".trusted_hash` in that home's
`config.toml`). A record holds one hash, so it trusts only a hook with exactly that command;
every other hook, the user's own included, keeps its own trust state, and no trust check is
bypassed. A later launch finds them trusted and writes nothing; a changed command (a moved
checkout) is trusted again. If Codex cannot list or trust all five, the launch passes none of
them and says so, and the supervisor reads the Codex screen as before. The launch output says
which happened in one line.

Set `SUTANDO_CODEX_BLOCK_HOOKS=0` in the launcher's environment to turn them off: the launch
then passes no hooks and records no trust.

## Automatic earned resets

On macOS, launching a Codex core or Codex worker installs a five-minute
LaunchAgent for its configured `CODEX_HOME`. It reads the live Codex App Server
quota and automatically redeems one available earned reset only when the Codex
weekly window reports at least 99.9% used and its next reset is at least 24
hours away. One timer serves sessions that share a Codex home. The job runs
without an active agent session and checks the account again before spending
a credit. API-key-only accounts and accounts without earned reset credits are
left alone.

The Codex CLI must return `workspaceRouting.chatgptAccountId` from
`account/read` so Sutando can tie redemption state to the authenticated
account. This works with Codex CLI 0.157.0; 0.154.0 does not return that field.
When it is missing, the timer reports `unsupported-codex-cli` and skips
redemption without spending a credit. The timer keeps the stable Codex and
Python executable paths, so CLI and package-manager updates can replace their
symlink targets without waiting for another core or worker launch.

The CLI currently reports `usedPercent` as a whole number. In practice the
99.9% rule fires when it reports **100% used**; Sutando cannot detect exactly
0.1% remaining until the API returns finer precision. A successful redemption
is followed by a fresh quota read, and the timer keeps the same idempotency key
when retrying an uncertain request.

The redemption state is shared by Codex cores and workers in one Sutando
workspace, including sessions with different Codex homes. Separate Sutando
workspaces logged into the same ChatGPT account do not share that state; run
automatic redemption from only one of those workspaces.

This feature is enabled by the proactive-loop skill's
`SUTANDO_CODEX_AUTO_RESET_ENABLED=1` manifest setting. Set
`SUTANDO_CODEX_AUTO_RESET_ENABLED=0` in the launcher's environment to disable
redemption; restart the Codex core or worker so the timer captures the change.
An installed timer then wakes but exits without requesting a reset. An unset
value preserves a prior explicit disable; set `SUTANDO_CODEX_AUTO_RESET_ENABLED=1`
and restart to re-enable it. Check the timer
with:

```bash
python3 skills/proactive-loop/scripts/codex-auto-reset-timer.py status \
  --workspace "$(bash scripts/sutando-config.sh workspace)" \
  --codex-home "$(bash scripts/sutando-config.sh core-config-dir-value codex)"
```

`SUTANDO_SKIP_AUTH_PREFLIGHT=1` bypasses either runtime's early authentication
check for one startup. The runtime launcher still performs its own defensive
authentication check before replacing the core session.

For a one-command trial or an explicit switch, run this **outside the core**:

```bash
bash src/agent/start-cli.sh --runtime codex --restart
```

The leading `--runtime` flag wins over `SUTANDO_CORE_RUNTIME`, which otherwise
wins over the s.space desktop's selection, which wins over `core.runtime`. The
desktop selection is `coreRuntime` in the desktop's `runtime.json`
(`$SUTANDO_APP_SUPPORT/runtime.json`, or the directory above a bundled
`engine/<checkout>`), so launchd jobs started without the desktop's environment
resolve the same runtime as the desktop launcher. On a desktop install an explicit
`--runtime` is a switch, so it also becomes the desktop's `coreRuntime` (other keys
kept, atomic replace, as the desktop's own writer does). Otherwise the desktop keeps
relaunching and probing for the old CLI while the new one owns the session. The
dispatcher checks that the selection can be written and refuses (exit 1) without
touching the core when it cannot; the launcher writes it only once the new core is
confirmed, alongside `state/core-runtime.json`, so a launch that exits early (Codex
not installed or not signed in) leaves the desktop selecting the core still running. A runtime environment override may be inherited from an older launch or
loaded from the launcher's environment file; changing config alone does not
remove it. The dispatcher now names that override on stderr. Use the explicit
flag for the intended runtime rather than treating config as proof of which CLI
restarted. Restarts from inside the live core remain refused.

Before any launcher runs, the dispatcher picks the tmux client for the launch:
the `tmux` on PATH, then the host's declared client (`SUTANDO_TMUX_BIN`, which the
desktop exports), preferring the first whose version matches the server on the
core's socket. When neither matches but one still reaches the server, it warns on
stderr naming both versions and launches with that client. The chosen client is
put first on PATH for the launch. It refuses (exit 11) when no client can query the
server, or when no tmux is on PATH while the socket exists: either would make a
live core read as absent, or replace the server with an incompatible build. It
also refuses to launch another checkout's core on a desktop install's socket
(`<app-support>/run/tmux.sock`) unless `SUTANDO_ALLOW_FOREIGN_CORE_CHECKOUT=1`
is set for that launch.

On a desktop install (`$SUTANDO_APP_SUPPORT` set, or the bundled engine), a
launch that names no `SUTANDO_TMUX_SOCKET` uses the desktop's core socket, and
the desktop's bundled tmux (`<app-support>/engine/bin/tmux`) as `SUTANDO_TMUX_BIN`
when none is named. Without this, a terminal launch took `/tmp/sutando-tmux.sock`
and started a second core beside the desktop's, both reading one task inbox. A
switch aimed at any other socket is not the desktop's core, so it leaves the
desktop's `coreRuntime` unchanged.

## Running on `codex app-server` (the default)

By default the Codex core and each Codex pool worker are a seat process on `codex app-server`
(`src/agent/codex/app-server/seat.py`) in their tmux session. With the choice turned off (below)
each is a Codex TUI in tmux instead, and a notifier types every task into it. A host without
tmux, or a launch that cannot read the choice, runs the TUI. The seat:

- owns one `codex -c … app-server --listen stdio://` child and one durable thread. The thread id is
  kept in `<workspace>/state/codex-seat/<tmux session>/thread`, and a restart resumes it.
- runs one turn per pending task, in the dispatch order of `src/delivery/task_dispatch.py`,
  with the prompt the notifier types today. The agent still writes `results/<task file>`
  itself. A turn that ends without that file is logged and recorded under the seat's state
  dir; the task stays pending and is tried again after 30 s, then every 15 min.
- declines every approval and elicitation request, as `--ask-for-approval never` does.
- sends `turn/interrupt` when a Stop ruling opens for the task its turn is on
  (`state/stop-interrupts/<task id>.ruling.json`, written by the agent-activity skill when
  `SUTANDO_STOP_INTERRUPT=1`). A stopped task is not started again by the seat, and a Stop
  seen once also cancels the retry after an app-server failure.
- restarts a dead app-server once, resumes the thread and retries the task once. A second
  failure in a row ends the seat with the task still pending.
- for a worker, records the pool stage `pending` before a task's turn and `done` only after
  its result exists, through `pool_delivery.py mark-done`, as the notifier does. A `done`
  that could not be recorded is recorded again after 30 s, up to five times, without running
  the task again.

The seat reads its folders from a host declaration (`host.json` beside the thread file) in the
`ag2-sparrow.supervised-host/1` schema, read by `src/agent/codex/app-server/supervised_host.py`
(a minimal copy of the parser in the parked #6474, to be replaced by that module if it lands).
No notifier session (`<session>-watcher`) and no observer session (`<session>-observer`) is
started for a seat; the seat runs the standby task watcher as its own child
(`SUTANDO_SEAT_WATCHER=0` leaves it out, and the seat then only polls).

The core seat runs a task only once that watcher has announced it. The watcher gives each task
to the core's task-event handler first (the pool's router, a required Team handler), and its
`TASK_FILE:` line is what says the task is the core's; a task file that has only just landed is
not, since its worker sentinel can be written a moment later. With no watcher running the core
holds what the watcher would hold, and says so once: everything while a shutdown is in progress
(`state/shutdown.sentinel`), and everything while a handler is declared
(`state/task-event-handler.json`, readable or not) or pinned (`SUTANDO_TASK_EVENT_HANDLER`). Only
a workspace known to declare none has nothing to route, and there the core polls as before.
A worker seat's inbox is already the routing decision and is read directly.

An announcement is for one file, not for a name. The seat starts its watcher with
`SUTANDO_ANNOUNCE_GENERATION=1`, and the watcher then prints, before each `TASK_FILE:` line,
`TASK_GENERATION: <name> <dev> <inode> <size> <mtime_ns>`: the file it read before it routed the
task, on every emit path, the handler's fallback included (`<name> -` when it could not read
one). The core runs a pending task only while the file in its inbox is that generation. A file
put under the name at any later point, and a task announced without a generation, are held and
logged once, until the watcher dispatches what is there and announces it. The admitted
generation is carried to the dispatch and read once more, last, before every `turn/start`.
The turn itself never reads the inbox: when a task is picked the seat opens its file once,
checks that open file's generation before and after reading it, and writes those bytes to
`state/codex-seat/<seat>/payloads/<task file>` (mode 0600, removed when the task ends). The
prompt names that copy where the notifier's names the inbox path, so a turn that reads late
still reads what was admitted. A result is settled for the task only while the admitted file
is still in the inbox or has been renamed into the inbox's `archive/` (a rename keeps the
generation); a file that is merely gone settles nothing. When it cannot be settled the result
is moved to `state/codex-seat/<seat>/unsettled-results/`, so that a file now under the task's
name is a pending task, not one answered by another task's result.
A file whose generation the watcher cannot read, or that changes while it is being identified,
is not announced and not recorded as dispatched: the watcher holds it and decides again on its
next event, with no restart. Without the switch the watcher's output is unchanged, so no other
reader of `TASK_FILE:` lines sees a difference.

When the app-server child exits mid-turn the seat restarts it and retries the task once, on the
same thread. Before every `turn/start`, the first attempt and the retry, with the server
already running or just started, the seat reads the queue again: a task answered meanwhile is
settled as done, and one that is no longer this seat's, or no longer the file that was
admitted, is left alone.

The terminal panel shows the seat's log: one line per task, turn, command and tool call. The
same lines go to `<workspace>/logs/codex-seat.log` (a worker: `codex-seat-<session>.log`).

Not supported under the flag yet:

- Typing into the panel, and Codex slash commands. The panel is read-only.
- Status and cards read from the pane: the runtime observation record, the core monitor's
  prompt classification, limit and sign-in cards, pool wedge detection.
- Delivering a task into a running turn (`turn/steer`). Tasks wait for the turn to end.

Switching the core's model from the conversation (`skills/model-switch`) reaches the core seat
without a restart: the seat passes the recorded model on its next `turn/start`. The pick is core-only
(`<workspace>/state/model-switch.json`, `runtime: codex`), so pool workers keep their own model; a
Codex TUI core takes it at its next start, when the launcher passes it as `-m`.

The launch settings are carried over: `danger-full-access`, approvals `never`, the model, the
working directory, and every `-c` override of the TUI launch, the worker's s-space MCP entry
included. `--search` becomes `-c web_search="live"`. `--add-dir` and the bootstrap `READY`
prompt have no counterpart; a worker's boot prompt becomes the thread's developer
instructions. None of this has been run against a real Codex login yet.

It is on unless turned off. To change it for every later launch, record the choice and restart
from outside the core:

```bash
bash scripts/sutando-config.sh codex-app-server-select off   # the interactive TUI; `on` to go back
bash src/agent/start-cli.sh --restart
```

In the AG2 Space app the same choice is the "Run Codex as a background service (app-server)"
toggle on the Sutando core's settings row, which restarts the core for you. The choice lives in
the desktop's `runtime.json` (`codexAppServer`) on a desktop install, else in
`core.codex_app_server` of `<workspace>/sutando.config.local.json`;
`bash scripts/sutando-config.sh codex-app-server` prints the resolved `1` or `0`.
`codex-app-server-select` prints `updated` when it wrote the key and `unchanged` when the stored key
already held that value. It compares the stored key, not the resolved value: on an install with
nothing stored, `select on` writes the key and prints `updated` even though the default was on.
Engine writers of `runtime.json` take one cross-process lock (`runtime.json.lock`) around each
read-merge-replace, and replace only while the file still holds what they read: a desktop write
landing in between is re-read and merged rather than dropped. That narrows, but cannot close, the
window against a writer that skips the lock, so the desktop's own writer should take the same lock
file. The workspace layer (`sutando.config.local.json`) is written the same way under its own lock.
Nothing recorded means on. `SUTANDO_CODEX_APP_SERVER` set non-empty overrides the choice for one
launch (`1` on, anything else off): `SUTANDO_CODEX_APP_SERVER=0 bash src/agent/start-cli.sh --restart`
starts the TUI once.

Turned off, the next restart replaces the seat's window with the TUI and brings the notifier
and observer sessions back. A pool worker reads the same choice, through the same resolver, when
it is spawned, unless the environment of the process that spawns it sets the variable. A seat's
session is marked `SUTANDO_CODEX_SEAT=1`, not with the variable, so a worker spawned by a running
seat core follows the choice saved since, not the mode the core started in.

A seat reopens task intake (clears the shutdown sentinel) only once `seat.py` reports ready, its
app-server initialized and its thread open (`state/codex-seat/<session>/ready`). If that does not
happen within `SUTANDO_SEAT_READY_TIMEOUT` seconds (60), or the seat exits first, the launcher
stops that seat (its session, or the healed window), the launch fails and intake stays shut, so the
next launch starts a seat and checks readiness again instead of finding a half-started one. The seat
is stopped by the tmux id its creation returned, never a name or index. If that stop cannot be confirmed
(the kill fails, or tmux cannot be read), the launch fails loudly and marks intake held for that seat
(`intake-held`); a later launch that finds it running accepts it only once it reports ready, and only
then reopens intake.

## Rollback

Set `core.runtime` back to `claude` (or remove the local override) and run:

```bash
bash src/agent/start-cli.sh --runtime claude --restart
```

Task and result files are runtime-neutral, so queued work survives the switch.

## Diagnostics

```bash
bash scripts/sutando-config.sh core-runtime
bash scripts/sutando-config.sh core-config-dir-value codex
codex login status
tmux -S /tmp/sutando-tmux.sock attach -t sutando-core
tmux -S /tmp/sutando-tmux.sock capture-pane -p -t sutando-core
```

If tmux is unavailable, the launcher can still open Codex directly, but
automatic file-bridge wakeups are disabled; install tmux for unattended use.

Both CLI adapters publish `state/core-runtime.json` atomically only after their
managed session is confirmed present and its panes run that runtime's CLI,
including reuse and successful Claude window healing. A launcher whose runtime
does not match the pane's process leaves the record unchanged and says so on
stderr; the Codex launcher also appends to `session-starts.log` only for a
confirmed new session. A failed launch leaves the last confirmed observation intact;
`started_at` is the tmux session creation time, not the time of an attach.
The file is a launch observation, not a current liveness or task-delivery proof.
Check the session stamp and actual process, then capture a real received-task →
delivered-reply round trip after an authorized outside-core restart.
