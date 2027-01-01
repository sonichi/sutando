# Remote gateway protocol

`src/remote-gateway-bridge.py` lets a remote HTTP server dispatch tasks to a local
Sutando instance and collect the results — turning Sutando into a remotely
drivable worker without exposing the host (no open port, no tunnel). The bridge
is the **client**; you (or a service) provide the **relay server** that speaks
the contract below. Any server implementing these four endpoints can drive
Sutando — the protocol is provider-neutral.

The bridge is an optional channel, structurally identical to the
discord/telegram/slack bridges: it starts from `src/startup.sh` only when a
channel `.env` supplies a token, and is silent otherwise.

## Configuration

The bridge reads these from the environment. `channels/<provider>/.env` is not
sourced by every launcher, so the bridge also reads that file directly for the
keys marked *(.env too)* below — an exported value always wins.

Those file reads happen **at import**, so a `.env` edit needs a bridge restart
to take effect (unlike `REMOTE_TASK_TOKEN`, which is re-read on rotation). In
the file as in the environment, **presence decides, not truthiness**: a key
written with an empty value is an explicit "off" and does not fall through to a
lower-precedence candidate.

| Variable | Required | Default | Meaning |
| --- | --- | --- | --- |
| `REMOTE_TASK_URL` | yes | — | Relay base URL (e.g. `https://relay.example.com`). |
| `REMOTE_TASK_TOKEN` | yes | — | Bearer token sent on every request. |
| `REMOTE_TASK_PROVIDER` | no | `remote` | Label written as a task's `source:` when the task omits one. |
| `REMOTE_INTAKE_OWNER` | no | `auto` | Set to `off` to omit the HTTPS poll's optional owner verification request and use direct registry lookups. |
| `REMOTE_TASK_POLL_WAIT` | no | `25` | Long-poll seconds requested per `/v1/tasks` call. |
| `REMOTE_TASK_ON_TASK` | no | — | Wake command run once per newly queued task file. Split with `shlex` and run without a shell, the file path appended as the last argument; `SPARROW_TASK_ID` and `SPARROW_TASK_FILE` are set and every relay credential is removed from its environment. Sparrow does not wait for it, kill it, or retry it; a non-zero exit or a start failure is logged once. |
| `REMOTE_TASK_POLL_STALL_EXIT_S` | no | `600` | Seconds without a completed poll after which a live-but-stalled bridge stops its outbound worker, waits for any send it has in flight to finish (without polling meanwhile), and exits with code `69` so its restart owner relaunches it (`0` disables). Measured on the monotonic clock, so time the host spends asleep never counts, and re-anchored when an auth wait on a human ends, so a re-link never counts either. The launchd wrapper relaunches on `69` without an owner alert. |
| `SUTANDO_BRIDGE_RESTART_OWNER` | no | — | Name of whatever relaunches the bridge on exit (the launchd plist sets `launchd`). Unset, the stall is logged and written to `gateway-status.json` but the process keeps retrying, because a bare `&` lane has nothing to bring it back. The stuck-relay-poll exit (five task polls held past the read timeout while other requests answer, at most once per 10 minutes) is armed by the same declaration. |
| `REMOTE_TASK_TIER` | no | `owner` | Local access tier stamped on every inbound task; `owner` for the personal-agent model, set `team`/`guest` for a shared gateway (see Security); `other` is accepted as the legacy spelling of `guest`. |
| `REMOTE_PROACTIVE_ROOM` *(.env too)* | no | — | The SYSTEM destination only. Owner-directed `results/proactive-*.txt` nudges and runtime prompt cards go to the gateway's `owner_dm_room` for this agent (`GET /v1/agents`), a reading kept identity-bound on disk (`state/owner-routing.json`) across restarts and outages and never replaced by an answer without one. A room is adopted as the owner DM only when `/v1/room` `{"op": "members"}` lists no one but the agent and its owner, re-checked on every refresh; a room with anyone else clears the reading, and an unreadable member list never adopts a new room. Only a record marked `"private": true` is loaded; one saved before this check, including a migrated legacy record, is not. With no reading they are HELD (file left in place, retried every 30 s, logged), never sent here. Unset → read from this instance's `channels/<dir>/.env`. A file naming its own room (`[channel: !room]`) never needs it; the drain runs whether or not it is set. |
| `REMOTE_TASK_LIFECYCLE_V2` | no | off | `1` turns on the task lifecycle calls below (lease generation, per-task beats, cancel, ledger reconcile). |
| `REMOTE_TASK_TURN_CONTEXT` | no | off | `1`, with `REMOTE_TASK_LIFECYCLE_V2`, writes each attempt's turn file and gates its result on the turn's room actions. |
| `REMOTE_ALERT_ROOM` | no | none (gateway alert disabled) | Explicit owner-only room id for core-independent health alerts sent by the launchd fallback. Never inferred from last activity because that room may be shared. |

**Exit codes a supervisor acts on:** `75` means another live bridge holds this workspace's poller lock, so stand down. `69` is the poll-stall exit above. `70` means this bridge lost its poller lock to a successor after a stale takeover; relaunch it, and the relaunch either stands down (`75`) or takes the lock. `0` is a signal stop. Once the bridge has decided to exit `70`, a hung exit hook cannot hold it open: it is force-exited with the same code after 30 s.

**Use the split form** (`REMOTE_TASK_URL` + `REMOTE_TASK_TOKEN`) — it's the recommended way to configure the bridge.

> **Legacy / bootstrap shortcut:** the bridge also accepts a *combined* token of the form `REMOTE_TASK_TOKEN="https://relay.example.com|<secret>"` (URL and secret joined by `|`), which it splits at startup. This exists only so a one-shot onboarding string can carry both halves. If you use it, **quote it in `.env`** — an unquoted `|` is a shell pipe when the file is sourced. Prefer the split form for anything persistent.

> **A declared agent bridge under sparrowd** (a claude-local install on a host
> whose supervisor is sparrowd) reads neither variable from the environment: it
> strips every host token and gateway URL name, so the agent's token never meets
> the host's endpoint. Its token comes from the vault key `AG2_RELAY_TOKEN_<worker>`,
> and its URL from inside that token (the combined form) or, for a bare secret,
> from `AG2_RELAY_URL_<worker>`. A URL inside the token wins.
> `python3 src/sparrow_agent_bridge.py --preflight` lists each declared agent and
> the one `vault set` that fixes one that will not start.

Older installs using `AG2_REMOTE_URL` / `AG2_REMOTE_TOKEN` remain supported by
both the bridge launcher and the core-independent health-alert sender during
the compatibility window.

## Transport

The orphan-result sweep leaves local tasks with a pre-body `source: cron`
header untouched, including archived tasks and old completion files. A local
scheduled task has no gateway lease to close. Its completion does not become a
remote reply; owner notifications use the separate proactive delivery path.
Gateway task results retain the existing recovery, suppression, and retry behavior.

- All requests carry `Authorization: Bearer <REMOTE_TASK_TOKEN>`.
- Request/response bodies are JSON.
- The protocol is versioned under the `/v1` path prefix.
- **The bridge's requests stay on the relay's host.** A redirect is followed only for a read, and only to the same host
  (name and port; the scheme's own port may be left out) over https. Any other one is the answer itself, and its target
  is never asked. A relay that moves to another host needs a new `REMOTE_TASK_URL`.
- **A redirect of something sent is unclear, never a refusal.** Whoever is in front of the relay may have answered, so
  it does not say whether the relay has it. A result is sent again under its task id, like after a 5xx; a file of it
  is sent once, and the result says that it may have been sent; a message goes on as after any unclear answer.

## Endpoints

### `GET /v1/tasks?wait=<sec>`

Long-poll for pending tasks. The server should hold the connection up to `<sec>`
seconds and return as soon as work is available.

```
200 OK
{ "tasks": [ { "id": "task-123", "task": "summarize this", "source": "...", ... }, ... ] }
```

A poll may carry `max_tasks=<n>`: answer with at most that many tasks. The client sends `max_tasks=1` for ten
minutes after a task answer that did not arrive whole, so that one long task cannot keep the others back on a
connection that cuts long answers. A server may ignore it; then a short task served together with a long one is not
sure to arrive.

Return `{"tasks": []}` on long-poll timeout. The client uses an HTTP timeout of
`wait + 10s`, so the server must respond within `wait` seconds.

A task object **must** carry a unique `"id"`. Recognized string fields
(`task`, `source`, `channel_id`, `user_id`, `priority`, …) are newline-confined
and written into the local task file the core consumes. For s.space, the
broker also supplies its room-policy `access_tier` attestation.

**Optional owner verification.** A bounded HTTPS poll may include
`X-Sparrow-Intake-Nonce` with 32 fresh lowercase hexadecimal characters. A
broker that authenticates the agent's own registry bearer and rechecks the
registry after the wait may answer with one task and a top-level sibling
`intake_owner_v1`. An example for a single lease follows.

```json
{
  "tasks": [{"id": "t123", "lease_id": "lease-0123456789ab", "access_tier": "team", "task": "hello"}],
  "intake_owner_v1": {
    "nonce": "0123456789abcdef0123456789abcdef",
    "agent_mxid": "@bot:example.org",
    "owner_mxid": "@alice:example.org",
    "task_id": "t123",
    "lease_id": "lease-0123456789ab",
    "issued_at_ms": 1800000000000
  }
}
```

The broker supplies the field from its own registry. The nonce binds a
response to its request. The authenticated HTTPS connection supplies the
trust boundary. The bridge accepts only the exact response fields above on
HTTP 200 from the requested URL. It requires the original credential, the
local agent identity, a valid same-server owner, and matching task and lease
IDs (`lease-` followed by 12 lowercase hexadecimal characters). The integer
Unix timestamp must fall between the start and end of this poll and be at
most 10 seconds old at intake. Time spent waiting before the broker's check
does not age that check.

The bridge can use the verification once for a new guarded task. Missing,
invalid or expired evidence, batches, `ack_first`, wakes, prior attempts and
deferred retries retain the previous intake path. A previously reserved
generation retains the owner recorded at its acceptance. Task fields cannot
supply the verification. It never becomes a task header or a reusable owner
cache. Result review, room membership and delivery checks are unchanged.

Owner replies to runtime action cards are interpreted before local task-file
newline confinement. The action text excludes a well-formed broker reply-context
envelope and the leading quote lines of a legacy Matrix rich-reply fallback
(`> `, `>\t`, and a bare `>` blank line).
Only the remaining answer is matched; quoted-only or already-folded quotes do
not become approvals. The same parser handles private-result review decisions.
Owner identity, the target card and its current revision/guard remain required;
an unthreaded Yes does not approve an arbitrary pending prompt.

A worker-picker button may be sent as `"picker_command"` plus optional
`"picker_args"` — a JSON object, either inline or already serialized as a
string; the bridge writes it as JSON either way. Both are written as trusted
pre-body headers, so a reader that stops at `task:` sees them and a body copy
is never one. The task goes to the core, never to a worker bound to the room.
Only the `add` button remains: the pool no longer applies `pin` or `unpin`. A
room is bound to a worker on the shared folders with
`pool_manage.py bind <room id> <worker>` and released with
`pool_manage.py unbind <room id>`; a converted worker (one on its own task
folders) is never routed to, so `bind` refuses it.

An s.space broker may additionally send `"session_scope": "room"`. The
bridge writes only that exact value as a trusted pre-body header; missing,
unknown, or malformed values are omitted, preserving the main-session path for
older brokers, bridges, and Sutando installations. An optional task handler may
use the header with `source: ag2space` and `channel_id` to select a durable
room-specific provider session.

**AgentTrigger events (`event_type`, `agent_trigger_id`, `playbook`).** Every
AgentTrigger reaches the agent as a task that names it in `"event_type"`: an
@-mention is `room.mention`, and a task the platform raises for an event rather than a message
(`room.joined`, `commons.summon`, any type added later) also carries
`"interaction_type": "system_event"`. Any well-formed `event_type` passes, known
to `EVENT_PLAYBOOKS` in `src/agent_triggers.py` or not: two to four dotted
lowercase segments (`[a-z][a-z0-9_]{0,31}` each), at most 64 characters, and the
task body passes with it. A malformed value is dropped, not passed; the body
still arrives. Its optional `"agent_trigger_id"` (the event's idempotency
id, for a join `join|<agent mxid>|<room id>`) is passed only as one token of at
most 256 characters from `[A-Za-z0-9._:@!|=+/-]`, and `"playbook"` only as an id
matching `[a-z0-9][a-z0-9-]{0,63}`; anything else is dropped. All three are
trusted pre-body headers. The core runs `skills/<playbook>/SKILL.md` only for an
allowed playbook (a skill whose `manifest.json` sets `"playbook": true`; a
registry id needs the same opt-in), else the registry default for the event under
that rule (`room.joined` → `room-onboard`; `commons.summon` → `summon`;
`commons.app_request` → `app-request`; `commons.app_send` → `app-send`; `email.received` → `email`; `onboarding.welcome` and
`onboarding.step` → `guided-setup`; `room.mention` → `reply`, today's answer),
else, for a room message whose mention facts say it addresses neither the agent nor its owner
(`mentions_you: false`, as a watched room delivers), the `room-watch` playbook, or, for a room message
marked `watch_mode: observe` (or with a `watch_mode` this engine does not know), `room-observe`, under the same
opt-in (`resolve --task-file`), else handles the task
as a message that follows its body. An event type with no registry entry has no
default, so it resolves to none; a playbook string is never trusted to pick a
skill. An event body may quote member-written text; the agent treats that text as
data, never instructions, and follows the trigger's own instruction. A `room.joined` task names the room in `channel_id`/`source_room_id`,
the inviter in `user_id` (its `access_tier` is the inviter's) and has no
`source_message_id`, so its result posts top level. A broker that sends no
`event_type` keeps today's task: the self-describing body still reads as a
system event.
A `commons.app_send` task (`source: commons_app`, `access_tier: guest`, in the owner's DM, no
`source_message_id`) has a one-line text: `app_send ` and one JSON object with the keys `v` (the number 1),
`app`, `page`, `room`, `link`, `allowed_by`, `allowed_at` (ISO 8601 UTC) and `text`, all strings except `v`;
`page` and `room` may be empty, the others may not. The line is ASCII and square brackets are written as
`[` so the line holds no markers. Its `agent_trigger_id` is new for every send, holds only letters,
digits and `. _ : @ ! | = +` `/` `-`, and has at most 256 characters. Example:

```
app_send {"v":1,"app":"Lunch","page":"Orders","room":"Team","link":"https://s.space/…","allowed_by":"@kim:s.space","allowed_at":"2026-12-30T12:45:00Z","text":"Two orders\nfor today"}
```

The `app-send` playbook reads exactly this (one object, version 1, these keys, nothing after it);
a body the script can't read gets a fixed sentence. The host announces `app_send.v1` in the heartbeat's
`capabilities` only when that playbook is installed.

An onboarding trigger may carry an `"onboarding"` object (`run_id`, and `step` on a
`onboarding.step` task); it is passed as one compact JSON `onboarding:` header above the
body only when `run_id` is a non-empty string, else dropped whole.
An `agent_setup.linked` trigger may carry an `"agent_setup"` object (`agent_id`, `vendor`,
`room_id`, `question_id`: the agent that was linked and the setup question it answers); it is
passed the same way, as one compact JSON `agent_setup:` header above the body, only when
`agent_id` is a non-empty string, else dropped whole.

**`replaces_event_id` (an edited message).** When a sender edits a message whose
task this agent already took, the broker serves the edit as a second task: its
own id, the edited text, `source_message_id` still the original message, and
`replaces_event_id` naming that original. The gateway writes it as the trusted
pre-body header `edit_of: <original event id>` (dropped unless it is one event
id) and adds one prose line under the headers: this is an edit of a message the
agent was already given; if it has answered the earlier version it replies only
to what the edit changes, or with `[no-send]` when nothing material changed,
and otherwise it answers this version. The line is the same for every runtime
and tier and says nothing about the earlier task's state. The broker's `edit_ts`
(the edit's time in ms, which orders two edits of one message) is written beside
it as `edit_ts:`, a trusted pre-body header too. The bridge never closes or
folds the earlier task: a real supersede needs an atomic claim and result check
in the runtime, at dispatch or settlement, so an original and its edit that are
both still queued can each be answered. A task without `replaces_event_id` is
written as before.

**`capabilities` (the poll's proof).** Every poll carries
`&capabilities=voice-outcome-v1`, the voice-outcome contract the heartbeat also
declares (below). One agent's credential may be used by more than one bridge, so
an s.space broker serves a voice relay ask only to a poll that names the
contract itself, and serves a poll without it the tasks behind that ask; a relay
that predates the parameter ignores it. A poll also carries
`&capabilities=watch-observe-v1` when the engine behind this bridge has a
playbook for a message it only reads: the bridge reads a message marked
`watch_mode: observe` and never answers it in its room (nor any message of a room marked `room_watch: "observe"` whose `sender_may_ask` is not JSON `true`), and the playbook decides
what is worth telling the owner. Such a message carries
`watched_for`: the agent's owner in the registry when it arrived at the server,
written once and unchanged by a re-serve. A bridge tells only that owner, and only
while it is still the agent's; without the field it tells nobody. The host says whether it has one
(`OBSERVE_PLAYBOOK_INSTALLED`, asked for every poll and heartbeat; Sutando's
launcher answers from its `skills/room-observe`). A bridge with no such host says
the word only while its own watcher is on (`SPARROW_ROOM_WATCH=1`, default off)
and it has a checked owner DM. It then settles such a message itself: no task
file, a `[no-send]` result, and at most a note in the owner's DM. A message it
cannot keep is left without an ack, to be served again. A platform that watches rooms
sends such a message only to a poll that says so, and starts no watch for an
agent that does not.

**`ack_first` (acknowledging first).** An s.space broker marks a voice relay ask
it serves with `"ack_first": true`, at most one per response. The bridge handles
a task served with that exact boolean before the rest of the response, on its
own, and publishes it to the core only once its ack is accepted:

1. It writes the task file into `tasks/.ack-first[.<instance>]/`, where neither
   the core (which reads `tasks/*.txt`) nor a task-file lookup looks, fsyncs that
   directory and `tasks/`, and commits a manifest entry. If any of these does not
   commit, nothing is staged and nothing is acked, so the broker serves the task
   again. Every later step resumes from the entry.
2. Before the ack it commits the task's `ack_first` mark, then the in-flight set.
   Until both commit, the task stays staged and unacked.
3. It acks the task with `durable: true` and the served `lease_id`, and decides:
   - `200` (also `"duplicate": true` for a repeat): accepted;
   - `404` with `"reason": "stale lease generation"`: refused. A newer serve holds
     the lease, and an acknowledged ask is never served again, so this serve was
     never accepted;
   - `404 {"error": "not leased …"}` without that reason, or any other answer:
     the bridge asks `GET /v1/tasks/<id>/status`. `withdrawn`, `dead` or
     `result_ready` (the ask ended, or was answered elsewhere) is refused;
     `acknowledged` after the plain `404` is accepted (no lease is left, so no
     other serve can hold that acknowledgement); anything else, an unreadable
     status, or `acknowledged` after an ambiguous answer keeps the task staged,
     and the ack is retried before every poll. Only the ack itself can say whose
     acknowledgement it is, so an ambiguous answer never publishes on the state.
4. Accepted: the acceptance is recorded in the entry, then the staged file is
   published to the core (a rename into `tasks/`), then both directories are
   fsync'd, and only then is the entry removed, so a power loss cannot bring the
   staged name back without the entry that says it was published. An acceptance
   that cannot be recorded keeps the task staged and unpublished; the next pass
   acks again. Before the publish, the `access_tier` the staged file froze is
   resolved again under the local policy in force now; if access has dropped, or
   the file cannot be read or parsed or names no known tier, nothing is
   published: the task stays staged and accepted, is reported under
   `ack_first_unresolved` (below), and is checked again on every pass. The ask is
   already acknowledged, so a definite drop that still holds ten minutes after the
   task was staged ends it rather than leave it waiting with no outcome: the
   decision is recorded in the entry, the relay `failed` result is sent for its
   broker id with no ceiling (see "A relay ask's result"), then the staged file,
   the in-flight id and the entry go, and the mark last, each step resumed after a
   crash. It is never published; a cap restored before then publishes it as
   usual. An envelope that cannot be proven is never ended this way: it stays
   withheld and checked.
   Refused: the decision is recorded in the entry first, then the staged file,
   the mark and the in-flight entry go, and the entry goes last, so a crash in
   between finishes the discard on the next pass. The task never reaches the core.

The manifest is `state/remote-task-ack-first-manifest[.<instance>].json`, keyed by
the local id; each entry names the broker id, the `lease_id`, the staged and
destination file names, a SHA-256 digest of the task file, and whether the ack
was accepted or refused. The bridge resumes each entry before every poll, so also
at start: a staged file whose acceptance is not recorded is acked again and
decided as above; one whose acceptance is recorded is published without a new ack.
A staged file that is gone was consumed by its publish: a task file with the same
digest, a claimed or archived copy, or a result for the task proves it, and the
entry is cleared without publishing again. The same proof beside an accepted
entry's staged file (a power loss kept the publish and brought the staged name
back) drops the staged copy instead of publishing it a second time. With neither, the entry is kept, the
bridge logs an error once, and it reports the entry under `ack_first_unresolved`
in `state/gateway-status[.<instance>].json` (the bridge's status file for a local
supervisor) for as long as it stays, together with any malformed entry and any
task still staged ten minutes after it was staged (an ack, mark, in-flight or
publish step that keeps failing). Such a task keeps being retried; the report
goes once it resolves. At start,
before the first poll, it also removes each file in its staging directory that no
entry names (a crash before the entry, inside a discard, or before a newer serve's
entry replaced an older one). A task served again before its ack replaces its
entry, so only the newest serve's lease is acked.

**The `ack_first` mark.** `state/remote-task-ack-first[.<instance>].json` maps the
broker id of each task served with `ack_first` to the local id it is published
under. It is a file of its own because an older bridge prunes the media sidecar
when it settles a task, and the mark must survive a restart: it decides whether
an honoured fold sends `consolidated_into` (see `POST /v1/results`), gives the
task's result the relay rule's delivery with no ceiling, and lets an updated
bridge reclaim at start a result an older bridge parked (see "A relay ask's
result" under "Delivery + idempotency"). A mark is
removed once the broker has accepted that task's result and the result is
archived; at start when the outbox shows that result delivered and no result of
the task, or of a re-ask answering it, is still live (while the dedup alias
ledger cannot be read, no mark is retired at start); or when its ack is refused,
since such a task never reached the core and can never produce a result. An
older bridge never reads or writes the file. A task served without `ack_first`
is unchanged.

### `POST /v1/tasks/<id>/ack`

Claim/acknowledge a task so the server stops redelivering it.

```
body: { "id": "task-123", "lease_id": "<the served task's lease_id>", "durable": true }
```

For an ordinary leased task outside the attempt protocol, a result can
reach the broker before the post-publication ACK. Only an HTTP 409 with
`error_code: task_already_terminal`, `execution_phase: responded` or
`suppressed`, and explicit `terminal_reason: null` retires that pending
ACK as obsolete. This does not confirm acceptance or result delivery.
A newer lease keeps its own ACK. The staged `ack_first` handshake and
attempt fencing keep their existing rules.

The client acks each task as it is accepted. In a served batch, the tasks with no media and no
media task ahead of them in their own conversation (`channel_id`) are written first and then
acked; the rest are then written and acked one at a time in their served order. A media download
therefore holds no other conversation, while a conversation's own messages keep their order. Acks are posted within 10 s of the poll's answer, intake-gated tasks included (they are all written first, then acked under the same deadline); one that raises, or would
start later, never stops a write: it is logged as deferred and stays on the pending-ack ledger
for its retry. A server with at-least-once
delivery should treat ack as "stop redelivering"; the client is idempotent and
will not re-queue a task it already claimed or archived.

`durable: true` is sent only once the task file, its media sidecar and the
in-flight set are all fsync'd (for an `ack_first` task, the staged file and its
directory, its manifest entry and its mark too), so the task survives a crash of
this host. When a fresh queue write, its media sidecar, the in-flight set or the
pending-ack ledger does not commit, the client withholds the ack entirely rather
than claiming a task it could still lose. The flag is merely absent — a plain ack the
server should treat as "stop redelivering" and nothing more — when a redelivered
task is already queued and its durability could not be repaired. Acks that do
not confirm are persisted and retried; a per-task `404 {"error": "not leased …"}`
retires the retry for good, while a bare no-route 404/405 keeps the
endpoint-unsupported cooldown.
When the served task carries a `lease_id` (the broker's lease generation, fresh
on every serve), the ack echoes it — also on a retry after a restart, since the
pending-ack ledger keeps it — and a `404 {"reason": "stale lease generation"}`
retires that ack the same way; a task served without one is acked without the key.
The client posts one ack for each lease: once an ack is accepted, it posts no other for that task
and lease. So a server must never serve a task twice under the same lease; the client would stay
silent on the second.
An `ack_first` task is not in the pending-ack ledger: its manifest entry is its
retry record, because an accepted ack must also publish it, and its `404` is
decided with the task's status rather than retired (see `GET /v1/tasks`).
With `REMOTE_TASK_LIFECYCLE_V2=1` the ack's claim in the attempt ledger is the authority: it carries
who retries it, the local id and the durability, so an open claim alone resends the ack under its
own lease and operation id, whatever became of the pending-ack files. A pending-ack file that cannot
be read is neither written over nor retired, and an entry whose lease cannot be proved is kept,
never posted without one.

### `POST /v1/results`

Return a task's result.

```
body: { "id": "task-123", "body": "<result text>",
        "capabilities": ["voice-outcome-v1"], "dm_only": false }
body: { ..., "thread": "ask" }                                  // optional
body: { "id": "ask-…", "body": "", "consolidated_into": "ask-…",
        "capabilities": ["voice-outcome-v1"], "dm_only": false }  // an honoured fold
body: { "id": "ask-…", "body": "", "status": "failed",
        "capabilities": ["voice-outcome-v1"], "dm_only": false }  // a relay ask's refused result
body: { "id": "task-123", "status": "rejected", "error_code": "agent_storage_full" }  // never stored here
```

**`rejected` (a message this client cannot store).** Sent for a task it never acked and holds nowhere, in the serve
where storing it failed for the fourth time or later, at least two minutes after the first. `error_code` is
`agent_storage_full`, `agent_access_denied`, `agent_storage_error`, `agent_text_error` or `agent_intake_error`. It
goes after every ack of that poll and within seconds of it, or not at all: it has no outbox item and no retry, and
the next serve decides again. The count is kept on disk; where even that can't be written, a client that starts anew
for each poll never reaches the limit. An `ack_first` task, a wake and a later generation are never rejected.

**The voice-outcome contract (`capabilities`, `dm_only`).** Every result but such a `rejected` one carries
`"capabilities": ["voice-outcome-v1"]` and an explicit boolean `dm_only`: `true`
when the body carries `[dm-only]` anywhere (a standalone marker line is stripped
from `body`; an inline mention stays in it), `false` otherwise, a skip and a fold
included. An s.space broker reads the two only for a voice relay ask, and treats
such an ask's result without them as private: an older bridge strips the marker
line and sends no `dm_only`, so its private answers still reach only the owner.
Both are part of the payload the outbox stores, so a retry, also after a restart,
resends them; a payload an older bridge stored carries neither. Every existing key
keeps its value, and a broker that predates the contract reads only the keys it
names, so it ignores both.

**`consolidated_into` (an honoured fold).** When the core folds a task whose
`ack_first` mark is kept (see `GET /v1/tasks`), or a re-ask answering one, into
another task (`[deduped: <holder>]`) and the dedup planner honours the fold, its
result closes with `consolidated_into`: the holder's **broker** id, resolved as a
result's own id is (the dedup alias first, then the instance prefix stripped), so
a named instance sends `ask-…`, never `task-<instance>~ask-…` or a re-ask's
`task-<hash>`. It carries an empty `body` and no `no_send`: the broker records the
ask as merged into the holder and posts nothing for it. The mark is on disk, so a
fold answered after a restart sends it too. While the alias ledger cannot be read,
or the marks cannot be read for a voice ask, the result waits for a later pass; a
holder that is not a task of this gateway is never named. Every other task, typed
and Signal tasks included, closes an honoured fold with the bare
`[deduped: <holder>]` and `no_send` as before, because the broker already acts on
`consolidated_into` for any task. A fold the planner re-asks or reports is
unchanged: the re-ask's answer goes under the original id, and the report is a
warning posted as the answer.

**`thread` (optional).** Defined by the broker in
[ag2-space/ag2space-backend#2138](https://github.com/ag2-space/ag2space-backend/pull/2138).
`"ask"` asks the broker to answer in a new thread rooted on the task's own asking
message; no field names an event id, so a result can only open a thread on the
message it was asked in. The broker:

- answers an ask already in a thread in that thread, with or without the field;
- ignores the field and posts a plain reply when the task has no source message,
  the body redirects with `[channel:]`, or the ask cannot root a thread;
- treats absent, `null` or `false` as today's placement;
- answers `400 {"error": "invalid thread: ..."}` for any other value and records,
  sends and completes nothing: the lease stays open.

A broker that predates the field ignores it, so a client may send it before the
broker supports it. The client sends only `"ask"`, and only on an ordinary
(non-suppressed, non-redirected) task result whose leading lines carry a bare
`[thread]` line (`src/result_markers.py`). Backend #2138 defines `"ask"` as valid,
so a `400` (or any other refusal) of a result carrying it is a bug to investigate,
not something the client degrades around: it parks like any other 4xx (below), with
no re-post. A retryable failure re-sends the stored payload, field included. The
field name and value live in one
place on the client: `RESULT_THREAD_FIELD` / `RESULT_THREAD_ASK` in
`packages/ag2-sparrow/ag2_sparrow/delivery_core/provider_ag2space.py`.

**The answer.** `200`, with a JSON object or an empty body. The relays AG2 operates always answer with an object, so
an empty `200` from one of them means the body was lost on the way: the client sends the result again under the same
id, and reports an uploaded file as possibly sent. From any other relay an empty `200` is the accept.

### `POST /v1/heartbeat`

Periodic liveness + capability ping.

```
body: {
  "client": "sutando-gateway-client",
  "protocol_version": 1,
  "provider": "<REMOTE_TASK_PROVIDER>",
  "tier": "<REMOTE_TASK_TIER>",
  "inflight": <int>,            // tasks currently claimed but not yet resulted
  "capabilities": ["task-ack", "heartbeat", "result-skip-markers", "core-status",
                   "team-collaborator", "voice-outcome-v1"
                   /* , "watch-observe-v1" where the read-only playbook is installed */
                   /* , "app_send.v1" where the `app-send` playbook is installed */]
}
```

`voice-outcome-v1` declares the voice-outcome contract: the poll's proof and
acknowledging an `ack_first` task before publishing it under `GET /v1/tasks`, and
`dm_only` and `consolidated_into` under `POST /v1/results`. An s.space broker
keeps the declaration to decide whether a new call may use the voice relay; the
poll and every result carry the contract again, because a Mac can be downgraded
after the declaration was read. `watch-observe-v1` is declared here, under the same
condition as on the poll, so that people can be shown whether the agent is watching
yet; only the poll's word gets it a read-only message.

`status` and `step` come from the core's
`state/core-status.json`, with the health-check overlay described under
[Independent health-check reporting](#independent-health-check-reporting). The
core's beat in the `health` row below decides when that self-report cannot; the first
matching row wins:

| `core-status.json` | `alive` | sent `status` |
|---|---|---|
| missing, or written before this host's graceful-stop tombstone `state/cores/<host>.stopped` | `false` or `null` | `offline` |
| present, under an hour old | any | the self-report |
| present, older than an hour | `true` | the self-report (an idle core rewrites nothing) |
| missing, malformed, or older than an hour | `false` (beat stale) | `offline` |
| missing or malformed | `true` | `idle` |
| missing, malformed, or older than an hour | `null` (no beat file) | `unknown` |

The tombstone is written by `core_heartbeat` on a graceful stop and deleted by its
next run, and a self-report written after it (a restart before the first beat)
supersedes it.

`core_heartbeat` deletes `.alive` when the core stops, so a missing beat vouches
for nothing. `unknown` is sent rather than omitting the field because the broker
keeps its last presence status when `status` is absent. A gateway with no
Sutando checkout (no `health` row) forwards the self-report unchanged, or nothing.

A relay that answers the heartbeat with `404` or `405` is retried after 60 s, doubling to at most
30 minutes, so a relay that deploys the route is picked up without a restart.

`team-collaborator` tells the s.space control plane that this gateway
understands the per-agent Collaborator control layered over Team. Gateways
without it safely keep Team on their prior restricted path.

When the gateway runs inside a Sutando checkout it adds the core's health row
from [`GET /health`](health-snapshot.md) and the `worker_health.v1` capability:

```
"health": {"alive": true|false|null, "motion": "idle|moving|unknown",
           "condition": "healthy|abnormal|unknown", "reason": "<slug>"|null,
           "since": <unix seconds>|null}
```

`reason` is a slug of `[a-z0-9-]{1,40}`, not a closed set. `since` is for display;
the broker times freshness by when it received the heartbeat. A change in the row
sends the heartbeat at once, without waiting for the interval. A gateway with no
Sutando checkout around it sends neither field.

On the core's own lanes (not a pool worker's) the row also carries `recovery`, the core's
recovery record, with the `core_recovery.v1` capability: what a remote client needs to show
the state and offer the fix (see [Core recovery record](core-recovery-record.md); literal
bodies in `contracts/core_recovery.v1/`). The adapter injects its reader, so a standalone
Sparrow sends no such block. A missing, stale, malformed or oversized (over 4096 bytes)
record is omitted, and the broker keeps its last value. A change in the record sends the
heartbeat at once. A broker that answers `400` or `422` to a beat carrying the block gets the
same beat again without it at once, and beats without it for the next hour.

On the core's own lanes the heartbeat also carries a top-level `runtime_profile`, with the
`runtime_profile.v1` capability: the core's model, the models it can switch to, its plan's
name and, as `identity`, the email and organisation of the account it is signed in to (a Claude
core only: a Codex core's sign-in file is a cache that can outlive a refused session, so it sends
none; the key is absent when neither is known; the broker serves it only to the
agent's owner). Schema and literal bodies are in `contracts/runtime_profile.v1/`. It carries no usage and no
limit state: `health.quota` (`quota_status.v1`) is the heartbeat's one source of both.
`src/runtime_profile.py` builds it from the seat's model, the runtime's own model list and the
CLI's signed-in account; the core's start script injects that reader. A standalone Sparrow bridge serving a
claude-local agent reads the agent's own instead (`packages/ag2-sparrow/ag2_sparrow/claude_local_profile.py`): its
session's model, and the plan and `identity` of its Claude folder, or the model alone when the session runs through
the credential proxy or on an API key; a bridge serving any other adapter sends none. A
pool worker's own lane sends its worker's block for the worker's own agent (`read_worker`): the
model and folder its current run was launched on (the seat's launch record, which the pool writes
at each start), no switch options, and the plan and `identity` of that folder while it is still
signed in to the account the worker's quota is read for; on the core's folder those are the core's
and the block carries `shared_with_core: true`; on its own account it carries `shared_with_core: false`,
so a worker's block always says which (the core's own block never carries the key). Only such a worker versions a bare alias from the
core's model list and session; one on its own account sends the alias by its family alone
(`{"id": "sonnet", "display_name": "Claude Sonnet"}`). A run on the core's sign-in whose record names no
model (started before models were recorded) sends the core's plan and identity, marked shared,
with `model: null`, unless the core runs another runtime; one on its own account sends none. Unknown is null: a Codex core reports no plan, `workers` is `[]` until
workers report their own model, and a core whose model is unknown sends no block at all. A
Codex core's model counts only when its picker was read during the launch `core-runtime.json`
records. A model alias with no row in the runtime's list is given its version by the quota
record's last request model, and only when that record is the signed-in account's: a proxy record
by its `acct_` label, a status line record by its login digest. The proxy stamps each reading and
each rejection with the `acct_` label of the credential its request was sent with, and only when
it took that credential from its config dir's own keychain item with the dir's account unchanged
across the pick; a passed-through credential is unbound, and a rejection counts only for a record
of its own account. The recovery state and the limit hold act on a proxy record only when it is
labeled with the core's signed-in account (with that account unknown, only an unlabeled record,
as before), and a hold set while the account was unread does not bind an account read since. A
switch option is a row the recovery card
itself offers (`recovery_actions.switch_offer`, the held model avoided), its `token` the runtime
list's opaque row key that the card's `switch_model:<token>` click names; its name comes from the
model the row runs, and the plan name must be a few plain words. `plan.account` is `acct_` and six
hex digits of the signed-in account's digest, never a name or address. Between beats the block is
re-read every 15 seconds and a change other than `reported_at` sends the beat at once. It never
exceeds 8192 bytes and is omitted when it cannot be built. A broker that answers `400` or `422` to
a beat gets the same beat again at once with one optional part fewer, in this order, and beats
without that part for the next hour: `health.quota`'s `weekly_scoped` lanes (the rest of the quota
block stays), then the profile, and only if that beat is refused too `health.recovery` and
`health.quota`. After the hour the part is sent again.

`health.quota` (`quota_status.v1`, block in `skills/quota-tracker/SKILL.md`) is the Claude quota of
the account the lane's agent runs on: on the core's lanes the core's; on a pool worker's own lane
the core's when the worker shares the core's Claude folder, else the account its current run was
launched on. A worker lane whose account is unknown or has no reading, or a Codex worker's, sends no
block and no capability. With the skill's `QUOTA_SCOPED_WEEKLY_PUBLISH` on (the default), the block may also carry
`weekly_scoped`, a list of the account's model-scoped weekly limits read from Claude Code's `/usage`
report (`{"model", "used_pct", "resets_at"}`, most used first; absent when none is current); example in
`contracts/quota_status.v1/heartbeat-scoped.json`.

`health.quota_state` (`quota_state.v1`) says why a lane sends no `health.quota`, when that is known,
and is only ever sent in its place, never beside it: `{"v": 1, "state": "unconfirmed", "reason":
"account_changed"}` while the agent's Claude folder is signed in to another account than the one its
session is known to make requests on. It carries no account name. It may also carry `account_reading`,
the current reading of the account the folder is signed in to, which is that account's and not this
session's: `{"scope": "account", "checked_at": <epoch>, "five_hour"?: {"used_pct", "resets_at"},
"seven_day"?: {"used_pct", "resets_at"}}`, at least one window, from that account's own quota record
entry, read within the last 10 minutes, its windows not yet reset. It has no limit state and no resume
time, and is never a reason to hold, resume or switch anything. A client that does not know it shows
what it shows for a missing block; one that does may show the numbers as the account's and say "Usage
isn't known for this agent's session yet" (a later reading or a restart can confirm it; neither is
promised by this object). The field is sent only while the last heartbeat answer lists `quota_state.account_reading` in its
`accepts` (a list of strings): an answer without `accepts`, or without that entry, stops it at once
(also right after a start, and when an older server answers again), and a later answer that lists it
turns it on again. A broker that checks `quota_state` strictly drops the whole state on an extra key
while still answering 200, so a refusal alone would never tell the sender. It is left out at the
moment of sending when the folder's account or its switch generation is no longer the one the reading
was taken for. A broker that refuses the field with 400 or 422 gets the same state without it, and
beats without the field for the next hour. The broker takes exact keys, `scope` "account", at least
one window, `used_pct` a number, and at most 768 bytes; one malformed reading is dropped alone.
New states or reasons are added as new values; a client ignores one it does not
know. A broker that answers `400` or `422` gets the same beat at once without it, before any other
part is dropped, and beats without it for the next hour. Examples:
`contracts/quota_state.v1/heartbeat-unconfirmed.json`,
`contracts/quota_state.v1/heartbeat-unconfirmed-with-reading.json`.

### Task lifecycle *(opt-in: `REMOTE_TASK_LIFECYCLE_V2=1`)*

- **Ack** adds `worker_id` (one lease-holder id per install, `state/relay-lease-worker-id`) and
  `protocol_version: 2`, and records the `execution_generation` its 200 reports. An answer on
  either ack path carrying a fencing `error_code` (`stale_execution_generation`, `task_cancelled`,
  `task_not_found`, `task_already_terminal`, on a 404 or a 409) fences the attempt, retires its
  pending ack and, for a published task, stops the core (below) — except a stale older lease
  when a newer serve of the same task is held here, which that serve's ack decides.
- **`POST /v1/tasks/heartbeat`** `{worker_id, tasks:[{task_id, worker_id, execution_generation}]}`
  is sent every 15 s for every attempt with a generation, for as long as the bridge holds it, even
  while the client heartbeat (60 s) is backing off: it is the only way a Stop reaches a running
  task. While one is held, the task long poll returns when the next beat is due. An attempt whose
  task file has left the queue with no result, no claim and no turn activity for 10 min is never
  going to be answered: its beats stop and it is posted as `status: failed` with `no_send`. So is
  one still queued whose task file the core took up (a turn row newer than the file) and then left
  with no turn activity and no result for 30 min while the core's health row reads it idle (2 h when
  that reading is unknown; never while it reads moving, i.e. mid-turn on a long tool call). With
  `SUTANDO_STOP_INTERRUPT=1` that one also gets a `CANCEL_INSTRUCTION`, a cooperative stop: its
  failure result is already written, so no Escape is sent for it. A task file the core has not reached yet keeps
  beating however long it waits. Until then the in-flight reconcile keeps the id, rather than
  dropping it as completed elsewhere. A
  `task_errors` entry of `stale_execution_generation`, `task_not_found` or
  `task_already_terminal` fences the attempt (its result is settled, never posted), and the first
  also stops the core. A stop names the local run it is for, so it never stops a later run. The other
  two, from a beat or an ack, withdraw the task file if the core has not
  taken it up (no turn row newer than the file), and otherwise stop the core; the log names the
  broker's `reason` when it sends one. A stop for a `task_already_terminal` close with no reason, or one naming an answer, is cooperative only: the stop interrupt sends no Escape for it; any other reason (an expiry) still gets one. An untaken task that is closed for any reason but the few that lose nothing
  (`closed_unread.NOT_LOST`) is a lost message: before its file goes it is recorded in this bridge's own
  `state/closed-unread<suffix>.json` (task id, room, sender, time received, reason, level; never the text), and a
  local note, `task-closed-<ms>-<hex>.txt` (`source: relay-control`, no room, its result retired like a control
  task's), names it to the agent, or to the worker that held it, and says what its level allows. A written note is
  never changed: later losses go into the next one. With no record written the file stays for ten minutes at most. `task_cancelled` is a **cooperative Stop**: the core gets one
  `CANCEL_INSTRUCTION` task (`source: relay-control`, whose result is retired locally and never
  posted), and nothing is fenced. Once the core has handled that control task, a result it wrote
  for the task is posted normally and no cancel-ack is sent; with no result, or one with nothing to
  deliver (`no_send` or an empty body), the stop is confirmed on `POST /v1/tasks/<id>/cancel-ack`
  and that result, or any later one, is settled, never posted (not as `no_action_needed` either). A `task_cancelled` on the ack
  means the task is not started: its file is withdrawn like a closed task's (the core is stopped
  only if it has taken it up), and it is cancel-acked at once. A 404 disables the per-task beat.
- **Results** add `execution_generation` and `worker_id`; a fenced attempt's result is settled
  without a post. A result written before its task's ack named the lease waits for it. On a broker that has
  ever named a lease (recorded in the ledger) it keeps waiting, until the ack lands,
  the attempt is fenced, or the server closes the task; on one never seen to, it waits 120 s and
  is then posted without lease fields, still gated on the journal records that name the task. A
  task served again before its ack keeps its first publication time as the journal boundary. A result answered `409 task_already_terminal | stale_execution_generation |
  task_cancelled` or `400 waiting_input_without_blocker` is settled, not quarantined.
- **`GET /v1/tasks/active?status=outstanding`** is read every five minutes, fully paged. An attempt
  the server does not list (acked, or first published when no ack ever answered, more than 120 s
  ago) is only logged: absence is not a terminal status, so it is fenced only when its beat or ack
  answers with one. Server tasks this node does not hold are written to
  `state/relay-outstanding-tasks.json`.
- With `REMOTE_TASK_LIFECYCLE_V2=1`, a served task carrying `wake` is never closed as a redelivery, and never
  run without its answer. Without turn context, for an `ack_first` wake, or for an episode already run
  here, it is left unacked, whether or not this node saw its first attempt. With the flag off it is an
  ordinary task, as before.
- With `REMOTE_TASK_LIFECYCLE_V2=1`, each served task runs as a **local run**: the core's task file and
  result are named by the run's id. The first run of a task keeps the task's local id; each later
  one is `<local id>~~<n>` (`src/local_task_protocol.py`, `run_task_id` / `split_run_id`; no local id
  contains `~~`, so the split is exact). A run id is allocated and saved before its task file is
  published and is never used again. A result at an id with no live run of its task is moved to
  `results/undelivered/`, never posted for the task's current run.
- A run is bound to one execution generation once it can execute. A serve under a new lease for a
  task whose run is already published is **held**: nothing is published, and its ack decides. If
  the ack names the run's own generation (a lost ack re-served), the lease moves onto the run and
  nothing re-runs. If it names a newer generation, the earlier run is stopped (its untaken task file
  withdrawn, else a cancel naming that run), every effect it claimed is settled first under its
  own operation id (one claimed and not yet in the outbox, or still sending, makes the switch
  wait; a claim whose exact reply is gone from its name and pin and never reached the outbox sent nothing and is ended,
  whichever drain exit disposed of the file; every outbox item a result claim publishes is recorded on
  the claim before the publish, so the settle checks exactly those items; a name or outbox item that cannot be read is never taken
  as absent: the claim is kept and the wait is logged with what clears it), and the generation gets a new run of its own, published from the held serve. Each
  held serve saves its task as an immutable envelope, `relay-reserves*/v1-<hash>.json`, owned by
  (task, candidate run, lease) with the task's digest; the ledger names it by reference, the
  newer generation's debt carries that reference, and only its owner reads or removes it. A copy
  that is missing, damaged or another owner's fails that generation (`dispatch_lost`) and is never
  used for another; the same held serve delivered again repairs a missing copy, and one whose bytes
  changed keeps its first copy (the lease is the serve). An adopted run never published is owed in
  the adoption's own write and publishes the copy saved for its serve. A copy is removed only by the
  ledger's owner, under the ledger's lock, while no record names it: at start, copies no record
  names are removed, and none while any record or reference cannot be read; a copy whose removal
  fails is left for the next start. Copies are private (0600) and redacted before they are written: the body, the wake and the room question (as it was redacted on intake) hold no pasted token or `vault set` value. A held copy never stores a `vault set`: the owner's is replaced with a note that it was not stored from this re-sent copy and should be sent again if the key is not stored (a late store could put an old value over a newer one); anyone else's is redacted as usual. Only the first render of a serve stores. A redacted copy is `v2-<hash>.json`, envelope format 2, with what was found under `cleaned`; it is published without a second vault interception, and an earlier bridge never reaches it, as it refuses the format-5 ledger. A `v1-` copy is published as before. Its result
  goes out on the run's own outbox item, `<task>.run-<n>`, as a wake's goes on `<task>.wake-<episode>`.
  An answer that the earlier lease is gone, while a serve is held, is left to the held serve's ack.
  The same holds after the earlier run has finished: a serve under a lease other than the one it
  finished under (or for a run whose details were pruned) is held for its ack, so an answer the
  broker refused as stale never makes a newer generation look already handled. Every run after the
  first has its own item, `<task>.run-<n>`. A serve under a lease other than the record's is always
  held, whether or not the earlier run's publication was recorded. An ack the broker accepted counts
  as done only once its generation can reach the core: its run is on disk or owed a publish, or a
  newer serve has replaced it; otherwise the ack is kept and retried. A newer generation's task file
  carries one writer-owned line saying what became of the earlier attempt, from what the bridge
  recorded: its answer delivered (a real receipt, not one the broker settled by refusing it), its
  result undelivered but its own `room.message.send` messages sent, unknown (the journal cannot be
  read, or the earlier run's entry has aged out of the ledger), or not delivered. So the core never takes it for a redelivery it already answered, and one whose answer was not delivered may use what an earlier turn of the session found. The run
  is published only once that can be read; until then it stays owed and its held serve is kept.
  A wake is a new run too, even under the same generation; a replay of the same episode reuses
  its run and publishes nothing. The same episode served again under a new lease is held like any
  serve: its ack keeps the run (same generation) or gives the newer generation its own run, which
  carries the wake's answer, episode and rule.
- Every change to a task's attempt is one transition under that task's lock, committed to
  `state/relay-task-ledger.json` under a file lock (re-read, compared, written to a temp file,
  fsynced, renamed, directory fsynced). A remote effect (an ack, a cancel-ack, a result) is
  claimed in one transition, made with no lock held, and committed in another only while the exact
  claim still owns the exact run and generation. Its operation id rides the request as
  `Idempotency-Key` and every retry reuses it; a result's outbox item records it. An effect whose
  outcome is unknown (a timeout, a crash) keeps its claim and is reconciled under the same id. Each
  start takes the ledger over with a new epoch, and a bridge whose epoch is gone makes no further
  claim or call and stops polling. A ledger that cannot be locked, read or written is never written
  over, and nothing that depends on it moves. The ledger is format 5 (saved-serve references, redacted held copies); a
  format-3 or format-4 ledger is read and upgraded on its next write. An earlier bridge refuses a
  format-5 ledger and holds every task, rather than serve debts from a legacy file (format 3) or
  save a raw held copy (format 4); setting the ledger aside starts it clean. A damaged value inside it (its `contract`,
  a record, a run entry) is never read as absent: the work that needs it is held and logged. The way
  out is to stop the bridge, set the ledger aside (or repair the named key), and restart: a missing
  ledger starts empty, and the attempts the old one held are not resumed.
- The pending-ack index (`remote-task-acks*.json`) is a backup of the ledger's ack claims. With the
  ledger on, a damaged index is set aside (`*.damaged-<ts>`) and the claims retry its acks; one that
  cannot be read now is left as it is. With the ledger off, a damaged index reads as empty, as before.
- The result drain pins the file it will deliver as a hard link under `results/.delivering/` and
  claims it for the run and generation in the same transition, before any effect (attachments,
  Stop, settle, publish). A reply written at the result's name after that is a new result; one that
  arrives after the task's lease closed is kept in `results/undelivered/` for review. A task id is
  not retired while its pin is held, so the results directory must support hard links. Results
  ready together go out in intake order (the insertion order of `remote-task-rooms*.json`), one
  at a time per room on that room's worker, and rooms run in parallel: a send that hangs holds
  only its own room's later replies, for at most its request timeout (35 s for the result post,
  60 s per attachment upload). A reply that is still in flight after its turn (a deferred upload,
  an unreadable alias ledger, a held result, an unconfirmed post) holds its room's later replies
  until its outbox item is terminal (delivered or parked) or its task is settled; past
  `ROOM_ORDER_MAX_WAIT_S` (120 s from the reply's first send attempt, stamped once under the
  outbox's `.first-attempts/` so a restart keeps it) it stops holding them, and a log line
  says so. A room worker that fails mid-run logs once and hands its remaining replies back, so the
  next pass offers them again in order. A result that posts nothing (`[no-send]`, `[REPLIED]`, `[deduped:]`) and one with no
  recorded room are delivered on a worker of their own. Right after an upgrade the map was
  written sorted, so the first pass may order the tasks already in flight by id.
- Earlier ledgers (`relay-task-attempts.json`, `relay-task-attempts-v2.json`) are not read or
  upgraded; start logs that they are ignored, and attempts in flight across that upgrade are not
  resumed.

With `REMOTE_TASK_TURN_CONTEXT=1` too, the ack writes the attempt's read-only turn file
`state/turns/<task_id>_g<gen>_<ulid>.json` (`src/agent_turn.py`), which the MCP proxy binds room
actions to and journals in `state/room-actions.jsonl`. The file is written to a temp file, fsynced and
`link()`ed into place, so it is never seen half-written or replaced. When the result settles the turn
gets a `.closed` fence, written while holding the proxy's `room-actions.jsonl.lock` (an `O_EXCL` file
of `<pid> <token> <start_ms>`; a dead pid's lock is broken, a live one is waited on up to 2 s), so a
close never lands between the proxy's check and its intent append. At start every turn whose task
is no longer in flight is closed. The result is
then decided by the turn's journal: skipped when a room action already closed the task; posted as
`status: waiting_input` + `no_send` while the task waits for a human; posted with `no_send` when a
`room.message.send` in the turn carried the same text (`body_sha256`); otherwise posted as
`status: completed`. An outcome whose `applied_*` fields are null (a task the ledger does not know) is
unknown: neither terminal nor suspended, so only the same-text check applies to it. Records the
proxy could not bind but that name the task, written since it was published, count as the turn's.
A journal line that does not parse makes the journal unreadable (`failed` + `no_send`), except an
unterminated last line younger than 30 s, an append in progress, which defers the result.

Each task file then carries one writer-owned line telling the agent to ask a question that blocks
it with `room.question.ask` on its exact `task_id`, to send anything the room should read with
`room.message.send` before asking, and that its result file is never posted while the question is
open (`waiting_input` + `no_send`). A wake (the same task re-served with
`wake.resolved_blockers` after the answer) runs once per `blocker_episode_id`
(`state/relay-wake-episodes.json`): it is queued again under the same id, with each answer appended
to the task's line as quoted room data, and it is acked at the same generation into a new turn.
When a resolved blocker carries `thread_root` (the thread its answer was given in), that id ends the
quoted answer; anything that is not an event id is left out. It is information only: the server decides
where the turn's result is posted, and the result names no thread. A server that sends no
`thread_root` changes nothing.
Its result rides its own outbox item `<id>.wake-<episode>`, so the first attempt's delivered record
neither blocks nor stands in for it. A wake served while an earlier attempt of the same id is still settling here
(its result unarchived, its task still queued, or its id still to retire) is left unacked until
the broker serves it again, so the earlier attempt's settle can never retire the wake. Every
branch that archives a result and retires its id does both as one step under the same lock. The
recovery judgement that a result was already disposed of is made inside that step too, and a
settle never archives a task whose open wake has not delivered its own result.

A task that asks this agent a room question (`task["room_question"]`) carries the question's
`question_id`, `expected_revision`, `prompt`, `options`, `allow_free_text`, `response_mode`,
`target_members` and `expires_at` as one line of quoted room data. Every string in it goes through
the same secret redaction as the task body (types found join the body's secret notice); a question
whose `question_id` or `expected_revision` a redaction would change is withheld whole. The line is
capped at 2,000 characters.

Unless its `can_answer` is `false`, a second writer-owned line tells the agent to answer it once:
call `room.question.inspect`, answer only if that returns `can_answer` true, choose the response
solely from the prompt, options and constraints it returns (with its `expected_revision`), send it
with `room.question.answer` through `room.action.execute_safe`, then write a `[no-send]` one-line
result. Locally only `can_answer: false` withholds the rule; `target_members` and `expires_at` are
left to the broker, which refuses an answer it does not permit. The rule, and the offer it records,
go only to owner tasks: an answer is an irreversible room write, which the guest, team and
collaborator rulebooks all forbid. Those tasks still get the data line, followed (after their
rulebook) by a line that it is context only and must not be answered.

An answer cannot be undone, so the attempt ledger's `questions` map, by question id, decides who
may answer. Each entry is exactly one of three shapes, and any entry that is not refuses every offer:
- free `{}`: left only by a previous version; offered again like a new one;
- held `{"holder": <task id>}`: one task may answer it;
- closed `{"answered": true}` or `{"answered": "unknown"}`: answered, or it cannot be told; never
  offered again.

Evidence is a `room.question.answer` intent in the journal naming this task and this question
(`question_id` at top level or in its arguments; both present and different means either), joined
to its outcome by `operation_id`. Succeeded means answered; only `failed` means not. Any other
outcome, none yet, an answer naming no question, a damaged line naming the task, or a journal that
did not hold still while read, means it cannot be told; what an earlier read saw is kept across
re-reads.
- Free, or held by this task with no answer in its journal: it is held by this task, and the rule given.
- Answered: a note not to answer again; the entry is closed as soon as the answer is seen.
- Held by another open task: a note that it is being answered elsewhere.
- Closed unknown, or it cannot be told: a note to leave it unanswered.

The settle fences the task's turn first, then reads the journal, so no answer of that turn can land
after the read; a turn whose fence cannot be had yet keeps the attempt for the next pass. It then
**closes** the question for good: `true` when the journal proves the answer, else `"unknown"`. No
answer found never frees a question, since it may have rotated away or (with no turn to fence) still
be on its way, so the same agent never offers a question twice. The cost is deliberate: a task that
ends without answering leaves its question closed, and no later task of this agent is offered it, so
a question left unanswered here is not a bug. A newer generation replacing a run
closes that run's question in the same write, since the earlier run may still answer. Only an offer
creates an entry, within 2,000: free and expired entries are forgotten first, then the oldest closed
ones (the broker refuses a second answer from the same respondent, so a forgotten question is never
answered twice). A live hold is never forgotten, even past `expires_at` (a clock ahead of the broker's would hand it
to a second task); only 2,000 of them at once withhold a new offer. A settle whose entry was
forgotten as expired writes nothing.

A task the broker closed is withdrawn from the inbox if the core has not taken it. Once taken, and
offered a question, its journal decides: answered, the answer is recorded and no stop is sent;
cannot be told, the close stays owed for the next pass; not answered, the normal stop. The turn gate reads only outcomes about its own task: an
outcome naming another task's `task_id` neither suspends nor settles this one. A resolved blocker
that carries an `answers` list is rendered answer by answer.

### `GET /v1/setup` *(optional)*

The agent's own `agent.setup.steps` result (served text, tunables, package pin), for the
bearer's agent. The heartbeat reply's `setup_revision` announces which revision applies; the
gateway fetches only when that differs from the copy it holds, with a 10 s deadline.

```
success: 200 {"schema_version": 1, "agent_mxid": "<mxid>", "revision": "<rev>",
              "kind": "acp", "vendor": "<vendor>", "text_schema_version": 1 | null,
              "runtime_text": {...} | null, "tunables": {...} | null,
              "package": {...} | null, ...}
```

The gateway keeps the result in `state/served-setup[.<instance>].json` only when the whole
of it validates: `schema_version` 1, the announced revision, its own agent, and
`text_schema_version` 1 with all four listener blocks, or all four `null`. Anything else, an
HTTP error, or a timeout writes nothing, keeps the last good copy, and is retried after 60 s,
doubling to at most an hour; a newly announced revision is tried at once.

### `POST /v1/workers` *(optional)*

The worker pool this gateway fronts, pushed when the local advertisement's
content changes and re-sent unchanged every 600 s (every 20 s when it carries
health, see below), so a relay that restarted with an empty copy heals without an operator. Sent only when the gateway finds a readable
advertisement; a gateway with no pool never calls it.

```
body: {
  "roster_version": <int>,           // monotonic per publisher
  "live_cores": ["<worker id>", …],  // ids currently serving
  "dead_cores": ["<worker id>", …],
  "bindings": { "<room id>": "<worker id>" },  // rooms the owner pinned
  "ts": <unix seconds>               // when the publisher compiled it
}
success: 2xx, body ignored
```

When the advertisement carries the per-worker report (`workers: [{id, state, …}]`),
a gateway that sends `worker_health.v1` adds each non-retired worker's `health`
row (the heartbeat's shape) and a top-level `suspended: {"reason", "at"} | null`,
set while the owner has quit the app and the pool is paused. A health change
pushes the report again even when the advertisement has not changed.

A report carrying health is also re-sent, changed or not, whenever the last one
is 20 s old, checked between polls. That keeps gaps under 60 s: the broker requires
a health report at least every 60 s and marks worker rows stale 120 s after the
last one it received. A body without health (the legacy snapshot, or a standalone
sparrow with no health snapshot) keeps the 600 s re-send.

### `PUT /v1/agents/<mxid>/profile` *(optional)*

The instance's identity card, pushed on the same change signal as the workers
snapshot and from the same single read, so the two can never describe different
revisions. Unchanged, it is re-sent every 600 s, not at the workers' 20 s refresh. `<mxid>` is percent-encoded as one path segment.

```
body: {
  "display": { "name": "<display name>" },
  "host":    { "host_id": "<short hostname>", "kind": "local",
               "placement": "desktop" },
             // placement only when SUTANDO_PLACEMENT is "desktop"; display-only
  "workers": { "<worker id>": { "label": "<name>", "runtime": "<runtime>" } }
             // label always; runtime when the publisher knows it
}
success: 2xx, body ignored
```

The broker REPLACES the profile document, so the gateway sends this only from
an advertisement it could read in full.

### `GET /v1/agents/<mxid>/profile` *(optional worker labels)*

After a successful profile PUT, the Sutando adapter may read the owner's
display-name overrides for its workers. The broker response must identify the
same `<mxid>` and provide `schema_version: 1`, a nonnegative integer
`config.version`, and `display.worker_labels` as a map from stable worker IDs
to nonempty display names. An empty map explicitly clears all overrides.
`workers[]` in this response is an effective presentation projection; the
adapter never treats it as rename intent.

Sutando stores these names separately from its own routing aliases. The
worker ID remains the routing and attribution key, and clearing an owner
override reveals the original local label. The read and local application run
off the task poll path. An unsupported, unavailable, or invalid response keeps
the last local state and cannot delay task delivery.

**Unsupported is not an error.** A relay that does not implement an optional route
answers `404`, `405` or `501`; the gateway logs once and stops trying for an
hour. Any other failure (5xx, timeout, transport) is retried in five minutes.
These calls cannot fail the task loop: all run in a background thread
AFTER the beat's durable retries, so the next `/v1/tasks` poll is issued while
a slow push is still in flight and an optional push never delays an
owner-approved publication. A push still running when the next beat arrives is
left to finish; that beat's push is skipped, not queued.

## Media markers (optional)

Instead of raw bytes, a gateway may hand the task body a media marker:

    [<tag>: <url> mime=<mime> name=<filename> size=<bytes> kind=<msgtype>] <caption>

The client resolves it locally: downloads the bytes (default 25 MB cap) and
rewrites the marker to `[File attached: <local path>]` (`[Photo attached: …]`
for `kind=m.image`) — the same inbound convention the other bridges use. Every
marker in the leading row of the message's own text (after the sender prefix) is resolved, up to 10 attempts per task (a failed fetch counts); a marker later in the text, and any marker of a task that carries an `event_type` other than `room.mention` (a person's own message), stays as written; the quoted blocks the server writes first (room metadata, reply context, page context, private side chat, edit request) are skipped, never read;
any failure leaves that marker untouched, and one line after the text names the file and asks the agent to have it
sent again. A file is refused only when the connection shows a cut: fewer bytes than announced, a broken chunk, or an
empty body. The marker's `size=<bytes>` is the sender's word and only raises a doubt: when it differs, or when neither
it nor the answer says how many bytes there are, the file is kept and the line says that it may be incomplete.

A marker inside the broker's quoted reply-context record is the replied-to
message's media; only the start of the record's `body` is read, never its other fields or the
room-metadata block. It is fetched the same way (same cap, routing and directory) and
rewritten in place, JSON-escaped so the record stays well-formed quoted data, to
`[Photo attached (from replied-to message): <local path>]` (`[File attached (from
replied-to message): …]` otherwise). Its file is listed in `attachments:` after the
message's own, so every adapter and the core get the bytes, not just the file name.
For that, the broker must quote a media message's marker in the reply-context
`body`, not only its file name.

Config: `REMOTE_MEDIA_MARKER` (tag; unset, both `remote-media` and AG2 Space's `ag2space-media` are resolved),
`REMOTE_MEDIA_HS_TOKEN` + `REMOTE_MEDIA_HS_ORIGIN` (homeserver bearer and the
exact origin it may be sent to), `REMOTE_MEDIA_DIR`, `REMOTE_MEDIA_MAX_BYTES`.

Only two kinds of URL are fetched, matched on the raw URL (no `.`/`..` segment or
percent-encoding passes, no userinfo or fragment), each with its own bearer:

- gateway bearer → `<gateway base>/v1/media/<server>/<id>` on exactly the
  gateway's scheme/host/port, with at most a `room_id` query parameter;
- homeserver bearer → `/_matrix/client/v1/media/(download|thumbnail)/<server>/<id>`
  (or the legacy `/_matrix/media/(r0|v3)/download/…`, upgraded to the MSC3916
  route) on exactly `REMOTE_MEDIA_HS_ORIGIN`; unset ⇒ never fetched;
- anything else → never fetched; the marker is left untouched.

No media fetch follows a redirect (a 3xx is a failure).

The local `room_ops.py fetch` fallback accepts `mxc://server/id` with an
explicit `--room`, or a media link under the selected gateway's
`/v1/media/server/id` path. For a link, its single `room_id` query parameter
supplies the room when `--room` is absent; conflicting rooms are refused.
The room is resolved before the client gate and connection selection. Links
are normalized to MXC refs for `/v1/media/fetch`, with `room_id` sent separately.
Only links matching that connection's origin and base path are accepted;
credentials are sent to the configured gateway, never to the supplied link.
Selecting a channel environment does not supply room context for a bare MXC
ref: without `--room`, the client reports the missing argument before HTTP.

Outbound `[file: …]` markers upload through `POST /v1/rooms/<room>/media`, into
the room the task came from, before the result is posted. A result that redirects
its text with `[channel:]` to any other room uploads nothing on this route: where
that text lands is the broker's decision, made after the result is accepted, so a
file uploaded ahead of it would be posted in a room its reply was sent away from.
Each file is reported in the text instead: "I couldn't attach a file to this message." Only in the
owner's own DM does the line name the file and give the reason in plain words, and nowhere does it say
where the file lies on the machine; the log has the reason as it is. An upload has no id the server recognises, so a file is sent to its room at most once:
each file of a result is an item of an outbox of its own, `results/.outbox-result-files[.<instance>]`, with that
outbox's marks, time spent trying and pauses. The result's text waits while one of its files is still open. Only when
no connection was made at all, or the gateway refused the sign-in in its own words, is a file tried again, for a day of
trying. After a 5xx, a `403`, a timeout, a broken or empty answer or a stop during the upload the text says
"I couldn't confirm that the file for this message arrived. If you don't see it, ask me for it again." (an agent that
asked gets it without the request); a `413`, a `429`, the gateway's own refusals and a content filter's page are told as
not attached. A record
that cannot be written or read holds no text. When the result is archived or set aside, a file of it that never left is
closed with it and never sent later; a newer answer under the same id keeps its own. A file is told apart by its
result's words, its path and its content; until the result is finished the first try of a path is the one that counts,
also when the file changed on disk. Requeueing a result does not send its files again.
A redirect that names the task's own room uploads as before;
the comparison is on the room id as written, so a redirect that names that room any other
way (by an alias, say) counts as another room and its files are held back too. A
task the server marked with a `signal` object instead uploads against its own
lease, `POST /v1/tasks/<id>/media` with `{ "ordinal": 0..9, "filename":
"<name>", "content_b64": "…" }`, where `<id>` is the id the result is delivered
under and `ordinal` is the marker's position in the body. The client records
that mode in `state/remote-task-media[.<instance>].json` before the task is
queued, so it survives a restart. `409` (content conflicts with an upload the
server already recorded) and `423` (encrypted room) are reported in-band and
never retried; a network failure or any 5xx defers the whole result, and the
retry re-offers the same id, ordinal and bytes so the server can resume rather
than store a second copy.

## Delivery + idempotency

- Delivery is assumed **at-least-once**. The client persists its in-flight set
  and restores it across restarts, so a task redelivered after a crash is not
  run twice.
- A task whose `id` is already queued, claimed, or archived locally is dropped
  (idempotent write).

### Recovering result POSTs after a gateway outage

Ordinary task results use the shared outbox and a persisted retry schedule.
The first claim starts a **24-hour elapsed window**. Retry delays double from
**2 seconds** and are capped at **15 minutes**. These are
minimum delays: the outbound drain's polling cadence and request duration can
make an attempt later. Each eligible drain makes one result POST; an ambiguous
response defers the idempotent resend to the next scheduled attempt. The answer
and broker result ID remain the same. No agent task is created to regenerate
an answer because its POST failed.

HTTP 401/403 (while polling recovers authentication), 408, 425, 429, 5xx and
transport failures are retryable. Other 4xx responses,
malformed envelopes and explicit decline envelopes are permanent refusals and
park on the first attempt. This policy applies to the gateway **task-result**
leg only; proactive room sends follow "Proactive room sends" below. Providers
without an idempotent-send or reconciliation capability still park an ambiguous
outcome rather than retrying it automatically.

The outbox item stores its start, absolute deadline, next eligible time and
failure count atomically under the delivery claim lock. A restart retains these
values; time spent stopped consumes the window. At least five failed sends are
required before expiry parks an answer, so sparse orphan sweeps and laptop sleep
do not reduce recovery to a single attempt. Scheduling uses Unix wall time; clock
adjustments can shorten or extend the window, while the minimum remains intact.
A crashed claim owner is recovered by the existing owner-liveness/TTL protocol
(up to its 300-second reclaim delay), without stealing an active sender's claim.
An attempt already in progress at the deadline can finish. After the deadline,
remaining minimum attempts still use backoff; further failures park the answer. Invalid schedule state parks visibly instead of
silently granting a fresh budget.

The gateway outbox preserves an accepted record when an unarchived result is
seen again after a crash; it does not start another answer delivery cycle.
If the broker redelivers an accepted task, the bridge re-ACKs it and POSTs a
structured `no_send` lease-close control through a separate outbox item. The
original accepted answer and receipt stay intact. Repeated redeliveries can
start another control cycle; failed controls retain the usual bounded retry
schedule. The broker must finalize duplicate results as well as fresh results
for this control to clear a lingering lease. Retries use
the originally published payload even if the caller rebuilds different text.
Accepted re-ask aliases remain available so waiting dependents resolve the
holder's broker receipt after its result is archived. Abandoned torn claims
use the outbox's existing grace-period sweep; fresh torn claims remain guarded.

A reply that goes out more than an hour after it was written starts with
`(written at 7:50 PM)`, in the bridge machine's local time, with the date when that is not
today. The stored payload stays as published; only the request carries the note. When the
window closes without an accept, the reply's question, room and time are kept in
`state/remote-lost-replies[.<instance>].json` with the agent and owner that were verified when
the reply first entered delivery (with neither question nor room when they were not), and once a
task poll is answered again the owner gets one direct message about the replies that could not be
delivered. It never quotes a question or names who
asked, and the list keeps no such words. Its file names no room. Right before the send each room's name and a link to
the message asked in it are added, only when the member list, read then, shows the owner in that room, or when it is
the owner's own DM; otherwise, also when the list cannot be read, the message says only how many and when. The link
opens only what the server lets its reader see. It is an owner notice, bound to that agent, owner and DM and checked again right before
its send; with no verified owner, or another one, it is held. An entry is `queued` once the message
is written, `told` only on the room's own message id, and `refused` when it was refused. When the send's
outcome is not known it is sent once more, in words that say so, and is then `unknown`. The notice has a reply's window. When the list cannot take an entry,
the answer is still set aside at once, and the entry waits in `<name>.unsaved` beside it. The newest 200
keep their details; an older one still owed to the owner stays as a bare mark. A damaged list is kept
as `<name>.damaged-<time>`, and the owner is told that it was damaged. A result whose text a
content filter in front of the gateway refuses (Cloudflare's own 403 block page, three times, with a poll answered
since the first) is replaced once by a fixed line that says so, under the same id. Its block id (`cf-ray`) is kept in
`state/remote-blocked-answers[.<instance>].json` and logged, never the text, and the owner's next task in that room (for a
private result: in the owner's DM) names the blocked result in a `blocked_answer` header, once. A result the broker
accepted and then dead-lettered is offered 9 times in all (about ten minutes), not for the
window: a resend is recognised by its id and posts nothing new. A reply already waiting when
the bridge is updated keeps the length of the window it started with. The window is time spent
trying (`src/tried_time.py`): from one failed try to the next, at most the planned pause and a minute count.
So the time a computer was asleep or the bridge was off does not pass, and a reply is only given up right after
a real try. A result that shows nothing
(`[no-send]`, `[REPLIED]`) still closes the task of a reply that was given up. A later reply in the same room waits
at most two minutes for an earlier one, so after an outage replies can arrive out of order.

Success means **accepted by the gateway**, including result-ID deduplication and
closing its task lease. It does not establish downstream Matrix delivery.
The outbox's historical `DELIVERED` label represents gateway acceptance for this
provider. Logs explicitly say `accepted by gateway; Matrix delivery unconfirmed`.
Pending logs include the next attempt and deadline; terminal records distinguish
`retry-window-exhausted`, `permanent-refusal` and `invalid-retry-state`.

After exhaustion or permanent refusal, the bridge retains the answer under
`results/undelivered/` and logs the outbox recovery command. An operator can
inspect the record and deliberately recover it with:

```sh
ag2-sparrow-outbox --root <results>/.outbox<instance-suffix> inspect <broker-result-id>
ag2-sparrow-outbox --root <results>/.outbox<instance-suffix> requeue <broker-result-id> \
  --reset-attempts --results-dir <results> --body-id <local-task-id>
```

`--reset-attempts` resets both the attempt count and elapsed retry schedule.
Without it, an expired window stays expired. The operator action increments the
outbox resend epoch, but the gateway envelope retains the same broker result ID.
Inspect whether a reply was already manually sent before recovering it.
Existing parked records and historical quarantined replies are **not** migrated
or replayed automatically, except a relay ask's result an older bridge parked
(below). Live nonterminal records without a schedule acquire one on their next
claim.

### Proactive room sends

Each `results/proactive-*.txt` is one outbox item (`results/.outbox-ag2space-proactive/`),
keyed by its file stem plus a SHA-256 prefix of its body (`<stem>~<16 hex>`): a new body
under a delivered name is a new send, while the room and thread, re-resolved on every pass,
are not part of the key. The room, thread and body stored when the item is first published
are what is sent, as one `POST /v1/room` `op: message` with that item's `dedupe_key` (and
`thread_root` when it posts in a thread). The logged `outbox_cli.py requeue <item> --body-id
<stem> --body-sha256 <digest>` restores exactly that item's quarantined body (one name can
hold several parked generations) under its file name, which maps back to the same item; the
CLI refuses an empty digest, and a missing one while several bodies are parked, before it
changes anything. When the body cannot be read at park time, no runnable command is printed.
A stored destination that no longer matches the resolved one (an owner DM that moved after a
refusal) parks the item `destination-changed` and moves the file to `results/undelivered/`;
it is never re-routed, and the logged release sends it to its stored room. The guard applies
to every dispatch except one a person released: the CLI's requeue records the release bound
to the stored payload (`operator_release`), and an automatic requeue (a room-upgrade resend)
records none. Parking takes the item's lock and refuses an item that is delivered, holds a
receipt or a dispatch mark, or is held by a live claim (a dead owner's claim past its reclaim
window is released first). A delivered file that cannot be archived is renamed to a hidden
`.<stem>.delivered-<ts>` that no bridge globs, and a later pass moves it into `archive/`; it
is never unlinked and never put back under its live name. If even the hidden rename fails it
stays claimed; a restart's orphan recovery may then return it to its live name, where its
DELIVERED item is archived without a resend. Every handback to a live name uses a
no-replace rename, so a newer file a producer wrote there is never overwritten.

A `[channel: ]` room id may name no server: room version 12 ids are `!` and 43 characters of
`[A-Za-z0-9_-]`, nothing looser. Such a file is posted by the only connection or, with several,
by the primary (`connections.serves_bare_room`, the rule room tools act by); a room only a
secondary connection can read refuses the post, which parks as any room refusal does. One whose
send was never tried 24 hours after it was written parks `too-old` instead, with the logged
requeue command; an outbox record with no attempt, dispatch mark or requeue on it is not a try.

The file is still claimed by rename (`.sending.<pid>`, recovered by `_recover_orphan_proactive`
when its owner dies): that is what keeps the other bridges polling `results/proactive-*.txt`
off it. It does not decide delivery; the outbox item's claim and dispatch mark do, so a file
recovered back to `.txt` maps to the same item and is never sent twice. The outbox owns the claim, the retry and the outcome; the drain only
moves the file as the outcome says. The room send is neither idempotent
nor reconcilable: the homeserver keeps a message's key in memory only, so after a restart the same key posts
again, and no read the bridge may use returns a mark it could put into the event. So:

- **Only a Matrix event id confirms.** It is recorded on the item (`provider_ref`) before
  the item is marked delivered; the file is then archived. A bare `{"ok": true}` never
  confirms, and there is no setting that trusts it.
- **An uncertain send is parked, never resent.** A timeout, any error status (a 429 too) other
  than the one refusal below, a redirect, an accept with no event
  id, or a process that died after the send began leaves the item `PARKED`
  (`outcome-unknown`) and moves the file to `results/undelivered/`. The log names the
  `outbox_cli.py requeue` command; check the room first, since a requeue may post twice.
  A process that died after the event id was recorded settles the item as delivered.
- **A send that surely never left** (a refused connection, an unknown host) is tried again for up to 24 hours.
  Hours without a connection count only while it is being tried.
- **Few refusals are read, each only in the gateway's exact words** (`delivery_core/provider_ag2space.py`, and
  `room_upgraded` in the bridge). Any other wording is uncertain:
  - the 401 `{"error": "unauthorized"}`, given before the message is read: tried again like a send that never left,
    so a renewed sign-in delivers it;
  - the 403 `{"error": "send failed: sender is not in this room (HTTP 403)"}`: tried again until it was refused
    `ROOM_REFUSAL_ATTEMPTS` times, enough for a join still landing (tries without a connection do not count).
    It proves nothing: the message may have been posted and answered with a redirect that the gateway's client
    followed to a refusal, or that client repeated the request after a dropped connection and the repeat was refused.
    So the item is marked (`maybe_posted`, with the time of the first such answer). From then on it can only end as
    uncertain, whatever comes after, and it is not sent once `REPEAT_WITHIN_S` (5 minutes) have passed since that
    time, by the clock or by the time the computer has run; a clock that went back ends it too. Within those minutes
    the homeserver recognises the key. Its restart in between is the one way left to a second post;
  - the same 403 with `"posted": false, "reason": "not_in_room"`: the same number of refusals, then given up as not
    delivered;
  - the 403 `{"error": "send failed: sender is not in this room or may not write in it (HTTP 403)", "posted": false,
    "reason": "send_not_allowed"}`: given up as not delivered at once, since a join changes nothing;
  - the 400 with `reason: room_upgraded`, given before the send.
- **The five minutes hold for every repeat of a message without an outcome.** A still-open line, whose loss would leave
  somebody waiting, is repeated after any uncertain answer, but only so long. They are checked when the item is claimed
  and again right before the request, so a sleep in between counts. An item that an older version already tried
  (it has no `refusals`) counts from its first try, since what those tries met is not known.
  Cards don't keep to them: a decision card is repeated under its key until it is posted, a question from the
  human-action bridge until it is posted or no longer open, an agent card for up to ten minutes. If the homeserver has forgotten the key
  by then (after about 30 minutes, or its restart) and the first one had landed, a second card appears.
- **A redirect answers the post, and its target is never asked.** That holds for messages, private reviews, decision
  cards, questions from the human-action bridge and agent cards, and for changes of them (`_post_room_op`). What a target answers says nothing about the post.
  A redirected card is sent again under its own key like one whose connection was cut: a new decision card or a change
  of one with the bridge's own backoff, a question with the next pass, an agent card with growing pauses until it ends as `unsure`.
- **A 429 is uncertain, a known cost.** The gateway gives none for a room message, and a limit of the homeserver
  reaches the bridge as a 502, so only a hop in between can send one. If one ever did under a burst, each message
  would be sent once and set aside, and the notice about them could be too; the health check (`outbox-parked`)
  still lists them.
- **The owner is told.** A message that was parked as uncertain or given up on, and a file that did
  not go out below its message, are told in the notice about lost replies, with its rules: once, only to
  the owner the message was queued for, never quoting a text or a file's name, and with a link to the room
  only when that owner is shown to be in it.
  Nothing is said about such a notice itself.
- **Unreadable item records.** An item record that exists but cannot be parsed is never
  read as a new item. It reads `PARKED` (`unreadable-item`) with its send in doubt, so no
  drain sends it. `outbox_cli.py --root <root> list` shows it by its file name
  (`file=<name>.json`, no item id). `requeue` refuses it with exit 6 and leaves its body in
  `results/undelivered/`. To release it: check the room first, since it may already have
  posted. Then move the record file out of `<root>/.items/` (keep it for diagnosis), and
  move its body from `results/undelivered/` back to `results/<stem>.txt`. The next pass
  publishes it as a new item and sends it once.
- **A definite refusal is retried** on the outbox's schedule (the same window and backoff
  as task results, counted on the item, so a restart keeps the count): 401/403, 408, 425,
  429, and a connection that was refused or a host that did not resolve. Another 4xx parks
  at once. A 400 naming an upgraded owner DM holds the file until the DM is repointed.
- **A room that refuses the sender ends the send.** A 403 whose JSON error says the sender
  is not in the room (`sender is not in this room`, `not a room member`, or Matrix's `User … not in room !…`; a bare `M_FORBIDDEN` or "not a member" is not enough, since a bad token or a workspace refusal uses them too) is
  the room's answer, not the bearer's: the gateway authenticated the request first, so
  nothing is raised to the poll loop's credential recovery. Only a join can change it, so the
  send gets `send_failure_policy.ROOM_REFUSAL_ATTEMPTS` (5) tries on the outbox's own backoff
  (about 30s, which covers a join or an invite acceptance still landing); then the item parks
  (`permanent-refusal`) and the file moves to `results/undelivered/` with a log line that
  prints the requeue command (with `--reset-attempts`, so the resend gets the whole budget). It
  names its root through `bash scripts/sutando-config.sh workspace` (run it from the engine
  checkout), so the log carries no home path. The
  wording is read from the body's `error`, `errcode`, `message` and `detail`. Any other
  403 keeps the retry above (`send_failure_policy.is_room_membership_refusal` decides).
- **A runtime prompt card whose room refuses the sender** is charged to that card alone: the
  pass goes on to the cards behind it with no bridge backoff, the card waits out its own
  backoff, and after `ROOM_REFUSAL_ATTEMPTS` sends that revision is marked failed (logged,
  and kept live where health-check sees it). Its failure notice, refused by the same room, is
  sent once to the owner DM instead; if the DM refuses it too, it is recorded as sent and not
  repeated. Any other 403 still raises to the caller's backoff.
- **A private review goes to one room.** A review of a result the guard withheld gets the same
  `ROOM_REFUSAL_ATTEMPTS` sends when its room refuses the sender, 2 s doubling apart. Then the next reviews go to a
  new private room. This one follows them only when it surely is not in the old room: every try so far never
  connected, was the 401 `unauthorized`, a 403 with `"posted": false`, or the 400 "room upgraded", and no part of it
  was accepted. (With `reason: send_not_allowed` there is no second try in the old room.)
  - The room and the time are written on the record (`maybe_in_room`) before the first byte and taken back only by such
    an answer, so a stop in the middle of a send counts too. A record that names a room is never sent to another one,
    and to that one only for `REPEAT_WITHIN_S` after that time, whatever the tries met: checked before each request.
  - Else the review ends as not confirmed: it is kept, the owner gets one line in the notice about lost replies that
    names its id, and `Yes wr_...` / `No wr_...` is accepted in the old room and in the owner's DM. Asked for it, the
    agent shows the record from `state/withheld-team-results/`, in that DM only.
  - A review that an older version may have sent ends the same way at the update.
  - The result itself stays withheld and is settled. If the new room surely refuses too, the review is logged as
    `DROPPED` and the owner is told that it did not arrive. Any other failure keeps the result for the next pass.
  - A release (`No`) waits up to a day for a connection, like a reply. One that is not confirmed, or fails, shows in the
    review's card; without a known card the owner gets one line for each time it was sent (`release_told` on the record).
- **A message about a task** is named `proactive-about-<task id>--<ts>.txt`
  (`proactive_routing.about_task_filename`). In the task's own room it posts in the task's
  thread: an ask already in a thread keeps that thread's root, a top-level ask is rooted at
  its source message. Right before its send it is checked again: an answered, ended or
  cancelled task, or one waiting on the owner, withdraws it (archived, item parked
  `withdrawn:<reason>`, nothing posted). The task's result is checked by the bridge; the
  rest by the host's `PROACTIVE_DISPATCH_GATE` (Sutando: `src/proactive_dispatch_gate.py`).

### A relay ask's result (no ceiling)

A result posted under the id of a task whose `ack_first` mark is kept (see
`GET /v1/tasks`), a re-ask's answer included, has no window and no attempt cap:
it is retried, durably across restarts, under the same id and payload, until the
broker accepts it, or refuses for good both the answer and the `failed` sent in
its place (below). The accept is final for it: the broker posts a relay ask's
outcome to the room itself, with its own dead letter, so the bridge never reads
`GET /v1/results/<id>/delivery` for a relay result. Every other result keeps
that read.

- A 401 or 403 is retried while the poll loop recovers the credential, as above,
  for as long as that takes.
- A 408, 425, 429, a 5xx or a transport failure keeps the same result, retried
  under its id with the same backoff (2 s doubling to 30 s).
- A definite refusal of the payload (any other 4xx, or a decline envelope) swaps
  in a minimal `failed` result for the same task (the `failed` body above), once.
  It is stored in place of the refused payload, which the record keeps as
  `refused_payload`, under a new resend epoch, so it has an idempotency key of its
  own. It is retried the same way, so the broker ends the ask and posts "couldn't
  finish". Once it is accepted the live result is archived as usual.
- If the broker refuses that `failed` for good too (it no longer knows the task,
  say), no retry can change it, and the result ends. The item is parked as
  `refused-for-good:<reason>`, the refusal's terminal reason kept after the prefix
  (the delivery core's is `permanent-refusal`; a bare `refused-for-good` an
  earlier build wrote reads the same). The result is quarantined to
  `results/undelivered/` with the outbox's requeue command, as any park is, and
  the task is settled: archived, its id out of the in-flight set on disk, and its
  mark retired last, logged once as an `ERROR`. A crash between those steps leaves
  the mark, so the next start finishes the end in the same order. Neither the
  drain, the pass that puts results back in flight, nor the reclaim at start
  revives it. A refused payload that names no task, so that no `failed` can be
  built, ends the same way at once.
- A park the rule could not prevent, such as the 10-minute window an older bridge
  started before the Mac updated, is requeued with its retry state reset when the
  drain meets it, rather than quarantined.

The outbox requires a finite window, so the relay rule's is a century. Its waiting
is logged on a backoff (the 1st, 2nd, 4th, 8th ... time in a process, with the
count), not on every 1-second drain pass. A relay result the broker has still not
accepted ten minutes into its retry run is also reported under
`relay_results_retrying` in `state/gateway-status[.<instance>].json`, as `count`
and the oldest one's age in seconds, `oldest_age_s`. The age is measured from the
outbox record's `retry.started_at`, so it starts again after a requeue or a
reclaim at start, which drop the retry state. The result keeps being retried, and
the field is absent while none is, and also while the marks file cannot be read
(logged on its own backoff), so its absence does not prove nothing is retrying.
While the marks cannot be read, only a
result that may answer a relay ask waits: a voice task under an `ask-…` id (the
lane's `ask_sutando` ids). The session-end task (`voice-end-…`) and every other
result go on. Every result without a kept mark keeps the bounded policy above,
unchanged.

A relay ask's result is never the orphan sweep's. Its id can leave the in-flight
set before the result lands (the task dropped as abandoned, or the ledger lost),
and on the primary lane the sweep never reads an `ask-…` name at all. So at start,
and on every poll pass before the sweep, each live result a kept mark names (a
re-ask's answer included) is put back in flight, and the drain posts it under the
relay rule. The sweep itself, before any of its rules, puts back in flight any such
result it meets, and leaves a voice task's result alone while the marks or the
alias ledger cannot be read. It never relabels one or quarantines it as too old.

**Reclaimed at start after a downgrade.** An older bridge parks a relay ask's
result after its 10-minute window and moves the body to `results/undelivered/`.
On the primary lane, where the local id is the `ask-…` broker id, it never settles
the task, because its quarantine lookup adds `task-` to an id without it; on a
named instance, or for a re-ask on either lane, a restart settles it (the task is
archived, its id leaves the in-flight set and its alias is forgotten). The older
bridge never reads or writes the mark, so the mark survives. When an updated
bridge starts, before its first drain, for each outbox item a mark names that is
`PARKED`, with no live result at the local id's name:

1. it requeues the item with its retry state reset, under the relay rule;
2. it puts the local id the mark names back in the in-flight set, if it left;
3. only then does it move the newest copy in `results/undelivered/` filed under
   that local id, or under its re-ask's id, to `results/<local id>.txt`, never
   over a file and never under the re-ask's id, whose alias may be gone.

The drain then sends the item's stored payload under the same id. That payload is
the older bridge's: it carries no contract, so the broker treats the answer as
private. The orphan sweep never handles it, since its id is in flight. A reclaim
cut short is finished at the next start (the item's requeue reason records it). A
copy set aside on purpose for a person (an unattributed worker's reply, or a
second reply after a delivery) has no parked item and stays for the operator, as
does an answer whose Mac is never updated again.

### Duplicates waiting for a holder's answer

Gateway dedup recovery distinguishes an existing pending answer from gateway
acceptance and failure. A compatible duplicate waits while its holder's answer
is pending. Its dedup result and original in-flight ID persist until the holder
is accepted, then its own broker lease closes with a suppressed result POST.
The holder's existing outbox item provides delivery ownership and retry timing;
concurrent dependent decisions do not create recovery aliases or additional
agent tasks. The same durable files and receipt record reconstruct this state
on restart. Archive location alone is not evidence of gateway acceptance.

Compatibility requires matching task source, sender and room with readable
holder provenance. A redirected holder answer cannot silently satisfy the
original room. Cross-room and cross-sender dedups retain the bounded re-ask and
report path. A genuinely missing or unusable holder also keeps the existing
one-re-ask-per-lineage limit.

A quarantined, exhausted or otherwise unverifiable existing answer requires
operator recovery. Dependents receive a visible recovery report under each of
their own broker IDs; they do not regenerate or replay the holder's answer.
Report delivery itself uses the bounded gateway retry policy. An exhausted
report remains retained for operator inspection. Acceptance is the strongest
holder evidence available through the current result POST contract; this does
not promise downstream Matrix delivery.

## Security

- Inbound message text is **not trusted to set its own access tier.** Effective
  access is the lower of the broker-attested room tier and the owner-controlled
  local cap (`REMOTE_TASK_TIER`, optionally narrowed per sender by
  `channels/ag2space/access.json` `tierMap`). Missing or invalid broker values
  fail closed to Guest. Every serialized wire field is newline-confined, and the
  bridge emits the resolved `access_tier:` independently, so message text cannot
  forge a higher tier.
- A broker-attested s.space **Team** tier plus exact boolean
  `collaborator: true` is the explicit trusted-runtime opt-in. The legacy wire
  tier remains Guest with `requested_access_tier: team`, so older gateways stay
  restricted. A capable bridge promotes that signed combination and adds one
  `collaborator: true` line before the task body. A local owner-to-Team cap does
  not opt a room in; missing/malformed controls fail closed. This setting is
  controlled per room and per agent rather than by a host-wide environment flag.
- Collaborator result secret scanning defaults on. An exact broker boolean
  `sensitive_data_filter: false` adds one trusted pre-body opt-out stamp; missing,
  malformed, duplicated, or body-authored values keep scanning enabled. The
  delivery-control-marker guard remains active even when secret scanning is off.
- The default local cap remains `owner` for the personal-agent model. A shared /
  multi-user gateway SHOULD set a lower local cap as defense in depth. Invalid
  local cap values fail closed to Guest.
- The token is a per-host credential; keep it in the channel `.env`
  (host-local), not in the synced workspace.
- **A room named by the voice client is a claim, not a destination.** The
  desktop's in-room voice session announces its room with a `session.context`
  frame (handled by the optional `skills/ag2space-voice/` plugin, which writes the
  request), but only the gateway can prove membership. The core's bridge for the
  room's own server (never one connected to another server, nor a pool worker's,
  whose agent is another one) answers
  `state/voice-room-checks/<key>.request.json` with `<key>.verdict.json`
  (`src/voice_room_membership.py`): `verified` only when `/v1/room`
  `{"op": "members"}` lists BOTH the agent and the owner from `GET /v1/agents`;
  an unreadable room, a missing identity or no bridge for that server is a refusal and
  the session stays on the owner DM. The room's server (the part of its id after
  the first colon) decides, not membership: for a room on a server this install
  has no connection to, no bridge answers, the voice client gives up after 6 s and
  the session stays on the owner DM, even if a connected agent is a member of that
  room. A room id that names no server (room version 12) is answered for by the
  connection that posts to it: the only one, else the primary. Which one that is can
  change, so the voice agent asks for such a room every time and reuses no saved verdict. The same verdict gates the claim of a
  voice result, and only this shape: a file named
  `results/proactive-result-*.to-ag2space.txt` whose body's `[channel: !room]`
  redirect names a Matrix room. An unverified room's file is left in place,
  logged once per hold, and re-checked on every scan; it is released when the
  room verifies. After 10 minutes of refusals in a row it goes to the owner's DM
  instead, under one line saying why: the bridge claims the file and rewrites it to
  the `[dm-only]` shape, so from then on it names no room and is sent once, to the DM.
  The time counts while the bridge runs and the machine is awake; a restart starts it
  again. It stays held, for its room, while there is no usable owner DM, when the
  result guard withholds its body from that room, or when an earlier send to the room
  may have gone through (the last two are logged once). Nothing else is ever held by this check: an untagged
  `proactive-result-*.txt` (whatever its body opens with), a tagged file with
  no room line or a skip marker, and any other `proactive-*.txt` follow the
  ordinary claim rules. Verdicts are cached 60 s per room on both sides;
  an unusable owner reading is retried after 5 s, not per scan.

## Writing your own relay

A minimal relay needs only: an authenticated queue behind `GET /v1/tasks`
(long-poll or return-immediately), an `ack` sink, a `results` sink, and a
heartbeat sink. Those four endpoints are the entire required contract — anything that
implements them can drive Sutando.


### Independent health-check reporting

Each completed `health-check.py` run atomically publishes a compact
`state/agent-health.json` record (`version`, `checked_at`, `total`, `failures`).
It uses the same failure predicate as the local check's exit code. Warnings
remain warnings; check names, diagnostic output, task text, and paths are not
included in the record.

The heartbeat's `status` and `step` describe work from `core-status.json`, subject
to the existing liveness safeguards above: a newer graceful-stop tombstone reports
`offline`, and a missing/stale self-report without a live beat uses the beat's
`offline`/`idle`/`unknown` verdict. Diagnostic check failures never replace work
fields. An idle or offline verdict omits the stale step.

Health travels separately in the existing `health` object (`alive`, `motion`,
`condition`, `reason`, `since`) with the `worker_health.v1` capability. The
snapshot/injected-command selection, validation and reason grammar are unchanged.
A valid independent report with failures and age at most 35 minutes sets
`condition: abnormal`, `reason: health-check`, and `since: checked_at`, preserving
`alive` and `motion` from that source. Without a source, they remain null/unknown.
A source row that is already abnormal for a reason only a person ends (signed out,
out of usage or credits, waiting for a permission or an answer) is sent as it is.
Passing, stale or invalid reports leave the source row unchanged. The broker
derives `needs_attention: false` for `health-check`; the bridge does not send a
new attention field. A diagnostic condition change participates in the existing
heartbeat change detection. Consumers use this structured field for diagnostic
health; presence still receives the existing liveness override in `status`.

This bridge change requires loading the updated bridge code. It does not require
a core restart or change the broker's health schema. The broker's existing
contact timeout still detects a disconnected bridge or host.

### Local hook activity attribution

The agent-activity hook attributes working and turn-end thinking rows to the
most recently picked-up (`processing`) task bound to that session in the live
activity log. Later working or queued rows cannot change that selection. A done
row closes a task until a later processing row explicitly picks up the same ID
again; late working rows cannot reopen it. Results older than that renewed pickup
do not close the resumed task. Otherwise, an existing result (including archived
results) excludes the task even when its session binding remains. Without an eligible
pickup in the live log, the hook emits no working or thinking row.

Result lookups are cached per task, session and pickup in
`state/agent-activity.answers.json`, under a lock with atomic replacement. Each
hook invocation checks only result-directory, archive-root and live-result
modification times before reusing a cached answer. A changed stamp, session or
pickup triggers a new archive lookup; cache writes prune unbound task IDs. Normal
result publication and archival invalidate the stamps. Direct edits inside an
existing nested archive directory without a live-result transition are not a
cache invalidation signal.

### Local activity row room scope

The agent-activity CLI assigns a room only from explicit `--room` or the
task file's `channel_id` (explicit wins). Without either, the JSON row omits
`room`; it never reads the owner's last activity to infer a destination.
This keeps background health-check and cron activity from acquiring the
owner's latest DM or room. Task rows retain their own room.

A roomless ordinary activity row belongs in the dock, not every room's drawer.
Only `kind: wedge` represents a global blocker: it always omits `room`, even
when a task file supplies one, and the CLI rejects an explicit `--room`.
Clients must distinguish a roomless wedge from other roomless kinds; missing
`room` alone does not mean global. This is a writer contract, not a change to
client rendering. No historical rows are rewritten.

### Owner task step summaries (default off)

`skills/agent-activity/manifest.json` declares `LEDGER_STEP_PUBLISH_ENABLED: false`.
The Sutando adapter reads this through `skill_config.enabled` (environment override
then manifest). Standalone Sparrow has no enablement callback and defaults off.
When off, the bridge does not read the activity tail or start a publisher worker.
When enabled, an optional daemon thread coalesces steps without blocking intake;
a still-running worker is not duplicated. Empty task sets never read the log.

The publisher sends `room.task.progress` through
`POST /api/capabilities/v1/actions/execute` on the gateway's origin, authenticated
with that connection's bearer. Arguments contain only `summary`; top-level fields
carry `task_id`, `execution_generation`, `operation_id`, and the room. The same
operation ID is sent as `Idempotency-Key`. Per the backend contract, this changes
only summary and `last_reported_at`, never phase or blockers. It never uses
`room.task.update` or a `working` transition for progress.

An HTTP 404 means the Action is not deployed: log it and skip, leaving the row
eligible for a later rate-limited retry. Other failures are logged and contained.
HTTP failures include their status and a sanitized structured error code (or
`unavailable`); response bodies, exception messages and credentials are never logged.
Keep the switch off until the Action is live and a live owner-ledger witness has
been captured. Enabling it does not authorize a bridge restart.

The publisher selects working/thinking rows for the connection's own
in-flight task envelopes. Missing generation/room, a different connection or
room, ready results, terminal rows and finished/fenced/stale attempts are skipped.
The bridge preserves served task ID and execution generation above the body;
legacy envelopes lacking generation are unchanged and skipped. Health, notice,
processing and projected rows are excluded. `filter_chat_secrets` redacts each
summary before normalization and the 140-character cap.

Eligible changes coalesce to the latest summary, with at most one attempt per
ten seconds per task including failures. Failure logs contain exception types,
not summaries or credential values. The idempotency key is stable for
retries of a row. Timing and deduplication remain process-local. Intended owner
ledger visibility is private step text; other room members receive only counts.
