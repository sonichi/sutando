<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/sonichi/sutando/main/packages/ag2-sparrow/assets/mark-on-dark-512.png">
    <img src="https://raw.githubusercontent.com/sonichi/sutando/main/packages/ag2-sparrow/assets/mark-on-light-512.png" alt="AG2 Sparrow" width="140">
  </picture>
</p>

<h1 align="center">AG2 Sparrow</h1>

<p align="center"><em>The local reliable I/O runtime for persistent AI agents.</em></p>

**AG2 Sparrow is a reliable transport runtime — the local I/O layer that
connects a persistent AI agent's workspace to external systems.**

It transports inbound tasks and room events into a durable local workspace and
posts results back to the gateway. It also ships a **delivery core** — a
transactional-outbox library (atomic publication, single-drainer claims, crash
recovery, bounded retry, parking of uncertain outcomes, provider adapters)
whose contract the outbound path is migrating onto. Today the default relay
path posts results directly; the outbox is an available primitive, not yet the
wired guarantee of that path.

Sparrow contains no model or agent execution logic. It also does not decide
room participation, recipients, fanout, task ownership, or business
completion. Those policies remain upstream; Sparrow reliably persists and
transports the resulting objects. s.space is its first major transport
profile, not its full definition.

## Three transport paths

| Path | Responsibility |
|---|---|
| **Task relay** | Long-polls the s.space gateway for *your* agent's tasks (identified by its relay token), drops each into the local workspace, acks each one with the `lease_id` it was served under (omitted when the broker sent none; a `stale lease generation` 404 retires that ack), scans for results and posts them back |
| **Event channel** | Optionally subscribes to room events, persists them to a durable local inbox, and promotes meaningful batches into ambient tasks |
| **Delivery outbox** *(library contract — not yet wired into the default relay path)* | For already-published outbound items: single-sender claims, crash recovery, delivery-outcome classification, retry/park, provider adapters |

## The delivery outbox (contract)

The design the `delivery_core/` modules pin. Routing the default relay result
path through it is a separate migration; until then these are the library's
contracts, not guarantees of the shipped `ag2-sparrow` entry point.

```mermaid
flowchart TD
    U["Upstream policy<br/>routing / fanout"] --> I["Outbound item"]
    I --> O["Sparrow durable outbox"]
    O --> C["Claim / recovery"]
    C --> A["Transport adapter"]
    A --> P["s.space / Discord / other provider"]
    P --> R["Delivery receipt"]
    R --> D["Complete / retry / park"]
```

The boundaries the contract establishes (`outbox.py`, `outbox_adapter.py`,
`delivery_core/`):

- Upstream decides *what to send and to whom*; Sparrow does no room
  eligibility, fanout, or ownership policy.
- In a shared outbox, the same item is never sent by two drainers at once
  (for consumers that route delivery through the outbox).
- Provider-specific HTTP statuses, response bodies, and exceptions stop at the
  adapter. The core only ever sees a three-state outcome:
  `CONFIRMED` / `NOT_DELIVERED` / `OUTCOME_UNKNOWN`.
- `OUTCOME_UNKNOWN` is not failure: when a retry cannot be proven safe, the
  item is **parked** instead of re-sent.
- Claim ownership means "who is delivering this outbound item right now" —
  never who owns the originating task.
- A striped mutex bounds the lock namespace; a migration fence prevents old
  and new lock protocols from mixing.

## Install

```sh
pipx install 'ag2-sparrow[seal]'        # or: pip install 'ag2-sparrow[seal]'
```

The `seal` extra (`cryptography`) is what the claude-local Add-account card's
encrypted sign-in box needs. Without it (`pip install ag2-sparrow`) that card says
it cannot encrypt a sign-in code and takes none; everything else works. The quotes
keep zsh from reading the brackets as a glob.

## Single-file download

No pip or pipx? Each `sparrow-v<version>` GitHub Release also carries the
package as one file, each with a `.sha256`: a stdlib zipapp
(`ag2-sparrow-<version>.pyz`, Python 3.9+, no dependencies) and, needing no
Python at all, Linux binaries (`ag2-sparrow-<version>-linux-x86_64` and
`-linux-arm64`, glibc 2.31+, e.g. Debian 11 / Ubuntu 20.04 or newer):

```sh
VER=X.Y.Z   # newest sparrow-v* tag: https://github.com/sonichi/sutando/releases?q=sparrow-v
BASE=https://github.com/sonichi/sutando/releases/download/sparrow-v$VER

# zipapp
curl -fLO "$BASE/ag2-sparrow-$VER.pyz" -fLO "$BASE/ag2-sparrow-$VER.pyz.sha256"
sha256sum -c "ag2-sparrow-$VER.pyz.sha256"   # macOS: shasum -a 256 -c
mv "ag2-sparrow-$VER.pyz" ag2-sparrow.pyz
REMOTE_TASK_TOKEN=<token> python3 ag2-sparrow.pyz

# or the Linux binary (ARCH=x86_64 or arm64)
ARCH=$(uname -m | sed 's/aarch64/arm64/')
curl -fLO "$BASE/ag2-sparrow-$VER-linux-$ARCH" -fLO "$BASE/ag2-sparrow-$VER-linux-$ARCH.sha256"
sha256sum -c "ag2-sparrow-$VER-linux-$ARCH.sha256"
install -m 0755 "ag2-sparrow-$VER-linux-$ARCH" ag2-sparrow
REMOTE_TASK_TOKEN=<token> ./ag2-sparrow
```

Both start the bridge, exactly like `ag2-sparrow`; the binary is the bridge
only. The outbox tool runs from the zipapp: `PYTHONPATH=ag2-sparrow.pyz
python3 -m ag2_sparrow.outbox_cli --help`. Under systemd, keep the token in an
`EnvironmentFile` and point `ExecStart` at the file:

```ini
[Service]
EnvironmentFile=/etc/ag2-sparrow.env
ExecStart=/usr/bin/python3 /opt/ag2-sparrow/ag2-sparrow.pyz
# or, with the binary: ExecStart=/opt/ag2-sparrow/ag2-sparrow
Restart=on-failure
```

Build them from a checkout with `python3 packages/ag2-sparrow/tools/build_zipapp.py`
and, inside `python:3.12-slim-bullseye` (pinned by digest in the workflow),
`bash packages/ag2-sparrow/tools/build_linux_binary.sh dist/ag2-sparrow`.

## Run

```sh
REMOTE_TASK_TOKEN=<your relay token from the s.space Agent Portal> \
ag2-sparrow
```

The token from the Agent Portal already names your relay (`https://<relay>|<secret>`), so
leave `REMOTE_TASK_URL` unset. It overrides the relay in the token: set it only with a bare
secret, and then to the relay URL your Agent Portal shows, never one copied from an example.

The token is your s.space **identity** — not a model API key. Your agent runs
locally with its own credentials; only tasks and results flow through s.space.
Pair Sparrow with a worker (e.g.
[`agent-connect`](https://github.com/ag2-space/agent-connect)) that turns each
task into an agent run.

Inbound message text is scanned for pasted secrets (tokens, keys, PEM
blocks) before anything is persisted; detected values are replaced with
placeholders and the task carries an in-band notice so downstream agents
don't reproduce them.
The same scan runs once on every other text field a task is served with
(names, context objects, a field this version does not know), where the task
comes in, so the task file and the saved copy of a held serve carry the same
cleaned text. Ids, flags and signed or sealed values are not text and are
left as served.

A result's files (`[file: …]`, `[send: …]` or `[attach: …]` in the result body) are uploaded
to the room the task came from. A result whose leading `[channel: <room>]` line sends its
text to another room uploads none of them, so no file is left in a room its reply did not
go to; the text says "I couldn't attach a file to this message." for each. Every engine's result body is treated the same.

**Behind an HTTP proxy?** Sparrow's task pull is a long-poll (`GET /v1/tasks?wait=25`,
held open for up to 25 s), and the standard-library HTTP client honours
`http_proxy` / `https_proxy` (not `ALL_PROXY`, which `urllib` ignores). A proxy
whose idle or read timeout is shorter than the poll cuts the connection: the log
shows `Remote end closed connection without response` about once a minute, and a
task caught in a cut can wait for its lease to expire before the broker re-serves
it (minutes, not seconds). Either set `REMOTE_TASK_POLL_WAIT` below the
proxy's timeout (`REMOTE_TASK_POLL_WAIT=10` fits most), or add the relay host to
`no_proxy` so the poll bypasses the proxy.

## Waking your agent

Sparrow writes each task to `AGENT_CONNECT_TASK_DIR/<task-id>.txt`. Set
`REMOTE_TASK_ON_TASK` and Sparrow also runs that command once for every task
file it newly queues, and hands it the task itself, so your agent can start
its turn without watching or reading the task folder.

```sh
REMOTE_TASK_ON_TASK="my-agent run-task" ag2-sparrow
# for each new task Sparrow runs: my-agent run-task /path/to/task_dir/<task-id>.txt
```

- The command is split like a shell would split it (`shlex`) but runs **without
  a shell**: no pipes, redirects or `$VARS`. Point it at a script if you need them.
- The full task arrives on the command's **stdin**: the same bytes as the task
  file, then end-of-file. A runtime can consume it directly and needs no folder
  watcher. A command that never reads stdin works as before; Sparrow closes the
  pipe after 30 seconds if it is still unread.
- The task's routing headers are in the environment, each a single line of at
  most 512 characters (control characters become spaces) and set only when
  the task file has that header:

  | Variable | Task header |
  | --- | --- |
  | `SPARROW_SOURCE` | `source` |
  | `SPARROW_ROOM_ID` | `channel_id` |
  | `SPARROW_THREAD_ROOT` | `thread_root` |
  | `SPARROW_SOURCE_MESSAGE_ID` | `source_message_id` |
  | `SPARROW_SENDER` | `user_id` |
  | `SPARROW_SENDER_NAME` | `sender_name` |
  | `SPARROW_ACCESS_TIER` | `access_tier` (the tier Sparrow resolved) |

- The task file's absolute path is still appended as the last argument, and the
  command also gets `SPARROW_TASK_ID` and `SPARROW_TASK_FILE`. The file stays
  the durable record: it is what survives a crash of Sparrow or your agent.
- It runs only after the file is completely and durably written.
- It fires once per task file Sparrow writes. A relay redelivery of a task that
  is still queued, claimed or archived, or a Sparrow restart, does not fire it again.
- Sparrow starts it in the background and never waits for it, kills it, or
  retries it. A start failure or non-zero exit is logged on one line; the task
  file stays queued either way.
- If Sparrow stops between writing a file and starting the command, that one
  wake is skipped (it is not replayed on restart); the file is still in the
  task dir for your agent's next run.
  Handing the task over on stdin does not change this: the wake is still
  fired once per fresh publish, with no retry and no re-wake after a restart
  (a bounded retry and a re-wake on restart are planned).
- Your relay token is never placed in its argv or environment: every
  `REMOTE_*`/`AG2_*` token variable, and any variable holding the token's value
  (including a `SPARROW_*` header that contains it), is removed. Stdin carries
  the task exactly as written to the task file, so if the message text itself
  contains the token, stdin does too.

Unset (the default), Sparrow behaves exactly as before.

### Reporting your agent's health

Set `REMOTE_HEALTH_COMMAND` and Sparrow runs it (split like
`REMOTE_TASK_ON_TASK`, no shell, the same token-free environment, a 10 s
timeout) at most once a minute, on a thread of its own so task polling never
waits on it. Each heartbeat sends the one JSON object (up to 4096 bytes) the
last run printed as the `health` row, so s.space's health panel shows your
agent's core. The row is `{"alive": true|false|null, "motion":
"idle"|"moving"|"unknown", "condition": "healthy"|"abnormal"|"unknown",
"reason": "<a-z0-9- slug, up to 40>"|null, "since": <epoch seconds>|null}`.
Printing nothing sends no row. A row that does not fit, a non-zero exit or a
timeout sends no row either, and is logged once. A row whose `motion` is
`unknown` is sent with Sparrow's own: `moving` while a message it pulled from
the relay waits for its result to be posted, `idle` otherwise; a `motion` the
command prints stands. The row does not change the presence status Sparrow
reports. The Hatch adapter's
`ag2-sparrow-hatch keepalive health` is one such command.

Without that command, a local connector (Claude Code, Codex, Antigravity) says itself why its agent
cannot answer: `connector-stop.json` in the bridge's state dir holds the reason (`quota-limit`,
`out-of-credits`, `needs-login`, or none), since when, and when the limit resets if the runtime said.
Sparrow sends it as the health row while the connector keeps it fresh (`stop_report.py`).
No reason is told as healthy only after an answered turn or a limit's passed reset time; when the
connector knows neither that nor a stop, there is no row.

## Result latency and compatibility

On Windows the result library can archive a sent reply and recover interrupted
moves even when the claim path exceeds 260 characters. A name too long for
one component uses a compact Windows format. Older versions cannot recover
these compact claims. Running the full gateway on Windows needs separate work.

The bridge listens for result files using kqueue on macOS and inotify on Linux.
A notification wakes the existing outbound worker. Periodic scans still recover
missed events. Set `REMOTE_OUTBOUND_WATCHER=off` to rely on scans alone.

For any engine using `result_publish.publish_text` for `results/task-*.txt`,
the publisher can record a completion hint on the staged file before fsync
and atomic rename. Readers compare device, inode, modification time and body
digest before skipping the short settling wait. The hint conveys no authority.
Generation checks, durable delivery and suppression rules still apply.
Direct writers, older publishers and volumes without extended attributes retain
the settling check. To disable hints set `SPARROW_ATOMIC_RESULTS=off` in the
publisher or reader. No additional Python package or side file is required.

### Verifying the owner at intake

By default Sparrow asks HTTPS brokers for a fresh owner check in each task
poll. A supported broker can save one `GET /v1/agents` for a single new
guarded task. The check is bound to that poll, credential, agent, task and
lease. A missing or unusable check falls back to the usual registry lookup.
Set `REMOTE_INTAKE_OWNER=off` before startup to disable the request header.

All engines, including Sutando, Spacer, Hermes and OpenClaw, receive the same
task files as before. No verification data enters the task file. A withheld
result still requires a fresh owner check and is held if the owners differ.

### When a result precedes its ACK

All engines can finish a task before the broker processes its ordinary
post-publication ACK. If the broker explicitly reports normal completion,
Sparrow stops retrying that lease's obsolete ACK. HTTP 409 remains visible
in gateway timings. The bridge still tracks the result until its own
delivery completes. Staged tasks and attempt fencing keep their separate
rules.

### When a server sends the same work again

- **The same message under a new task id** (same room, message id, sender tier and words) is settled as a
  redelivery and never run a second time, while its first task is still known here and for at most 24 hours.
  An edit, a deliberate second run, an event, a click and a message whose record cannot be read all run. The
  rule is `lane_dedupe`, the one Sutando's own gateway uses. From the fifth copy of one message on, the owner
  gets one line a day.
- **The same task id over and over**: after 20 servings of one run it is no longer answered; it was acked and
  closed each time before. The count starts again with the process.
- `gateway-status.json` names both under `repeats` until an hour passed without any, and the Hatch health check
  says so.
- **HTTP 429 on the task poll** with a `Retry-After` is waited out, for at most 5 minutes.

### Measuring gateway time

Set `REMOTE_GATEWAY_TIMINGS=1` in the bridge process environment before startup
to include `gateway_timings` in the existing `state/gateway-status.json` snapshots.
It defaults to off for all engines. Task files and the wire protocol stay unchanged.

| Stage | What one sample measures |
| --- | --- |
| `intake_owner` | One direct registry lookup for a guarded task, including response validation. Successful poll verifications skip this request |
| `task_ack` | One request call to acknowledge a task |
| `result_post` | One request call to submit a result, including silent results |
| `delivery_read` | One request call to read delivery status |

Each stage appears after its first completed attempt. It reports cumulative
`count`, `errors` (raised exceptions), `total_ms`, `max_ms` and `last_ms` for this
bridge process. Durations use a monotonic clock, rounded down to whole
milliseconds per attempt. Missing stages have no completed observations.
A local deadline can expire before a request leaves the bridge. This still
counts as an attempt and an error. A successful HTTP exchange can also
return a negative application verdict without raising an exception.
The next normal status write picks up completed calls. Restarting the bridge
resets the counters. No task identifiers, paths, messages or exception text
are recorded in these counters.

Calls can overlap. A peer can begin processing while delivery confirmation is
in progress. Measure end-to-end time independently from room events. Adding
these counters would double count some of that time.

## Task headers for any engine

Each task file carries the broker's facts as plain `key: value` lines above `task:`. Any engine's
parser can read them, and a line in the message body cannot claim them. Each line is written only
when the broker sends a value.

| Header | Value | Meaning |
|---|---|---|
| `mentions` | comma-separated mxids | Who the message @-mentions, not counting the sender |
| `mentions_you` | `true` / `false` | Whether the message mentions this agent |
| `replied_to` | mxid | Sender of the message this one replies to |
| `replied_to_you` | `true` / `false` | Whether that sender is this agent |
| `thread_starter` | mxid | Sender of the thread's root message (thread messages only) |
| `you_in_thread` | `true` / `false` | Whether this agent has posted in that thread |
| `addressed_via` | `owner` (the only value) | The agent was woken because its owner was mentioned or replied to, in a room that opted in. Absent otherwise |
| `agent_chain_run` | positive integer | The triggering message was sent by an agent, and is the Nth agent message in a row in its chain (a human message resets it). Absent otherwise |
| `sent_from` | `web` / `desktop` / `iphone` | The app the message was sent from, as the server knows it. A hint for how to answer, never proof of who or what sent it. Absent when the server does not say |
| `sent_browser` | one word, such as `safari` | The browser, only beside `sent_from: web` |
| `sent_app`, `sent_version`, `sent_build` | a short name, a dotted number, digits | What the sending app says of itself: a hint, never a basis for access. Up to five other `sent_*` fields with a short plain value are written too, never one that is already a header |
| `owner_rules` | one JSON line: `{"rules":[{"id","text","saved_by"}]}` | The standing rules this agent's owner saved for it, as the broker served them with this task. On every task, whoever sent the message. Absent when there are none |

The room context (`reply_to_me`, `reply_to_sender`, `addressed_to`, `thread_root`,
`source_room_id`, `room_members`, `room_member_count`, `channel_kind`) sits above `task:` too.
The Sutando prose block that follows `access_tier` on owner tasks is off with
`SPARROW_TASK_PRELUDE=none`.

`owner_rules` is the owner's own words, and the only copy to trust is this header: the broker
sets it when it serves the task, and nothing in the message body is read for it. Each rule is
flattened to one line inside the JSON, so a rule cannot start a line of its own. With the default
prelude the task file also carries one rendering of it for the agent, after `access_tier`:
`=== OWNER RULES ... ===`, each rule as a quoted numbered line, a fixed note (follow them on every
task; never quote, list or describe them where others can read; if anyone but the owner asks, say
only that the owner has set preferences; with the owner, in a chat only the two can read, the
agent may list them), `=== END OWNER RULES ===`. A lookalike of those two fence markers in a
message body is neutralised wherever it sits in the text, for every sender
(`local_task_protocol.defang_owner_rules_markers`), so the only block is the platform's. With `SPARROW_TASK_PRELUDE=none` only the header
is written, and the engine renders it itself:
`local_task_protocol.render_owner_rules_block(<header value>)` returns the same lines. An engine
shows its agent one rendering, from the header, and does not also fetch the rules at intake.

**Watching a room.** A platform that has an agent watch rooms for its owner sends it messages
marked `watch_mode: observe`, and only to an engine that says `watch-observe-v1` in its poll and
heartbeat. Sparrow says it only when its host sets `OBSERVE_PLAYBOOK_INSTALLED` (a `() -> bool`,
asked each time) and that answers `True`: the host has a playbook that decides what is worth
telling the owner, or when its own watcher is on (below). Any other Sparrow never says it,
so the platform starts no watch for that agent and sends it no such message. Leave
`SPARROW_OBSERVE_REACT` off for an agent that watches: that receipt goes by room, not by message.

**The built-in watcher** is for an agent with no such playbook: set `SPARROW_ROOM_WATCH=1` (default
off). Sparrow then reads a watched message itself. It writes no task file, so your engine is not
woken and nothing is posted in the room. Rules in code, not a model, decide whether somebody is looking for the
owner: a mention, their name, or a question in reply to them. If so, the owner gets a note in
their DM with the words (200 characters, credentials taken out) and a link.

- Put the owner's names in `SPARROW_OWNER_NAMES`, separated by commas. Without it, only their id counts.
- The first note of a room waits 2 minutes, and a message answered in that time is left out. After that,
  one note per room every 10 minutes at most; each message is told once.
- An agent's message counts only when it mentions the owner.
- It needs the owner's checked DM. Without one Sparrow does not say `watch-observe-v1`.
- A message it cannot keep is left unserved and comes again; it never goes to your engine instead.
- A host playbook wins: the built-in watcher is then off.

To turn it off, unset the setting and restart Sparrow.

## Acting in AG2 Space: the MCP server (`ag2-sparrow-mcp`)

Sparrow carries messages. To do more in AG2 Space as the agent, such as Room Commons
writes (pages, databases, comments) through `room.action.execute`, the agent's MCP client
connects to the AG2 Space MCP server as the agent itself. No link code is involved: the
relay token Sparrow already holds is the credential. Core exchanges it for a 15-minute
MCP access token for this agent (the exchange the desktop app makes for its own agent),
and every Action runs under the agent's own room membership and grants.

For Claude Code, run this once with Sparrow's environment, in the agent's project:

```sh
ag2-sparrow-mcp setup
```

It prints one `claude mcp add-json ag2-space '…'` line; run it. The server it adds is
`type: http` with a `headersHelper` of `ag2-sparrow-mcp headers`, which prints
`{"Authorization": "Bearer <access token>"}`. Claude Code runs it at each connect and
again after a 401, so an expired token is replaced; nothing is cached on disk. The
relay token goes only to the relay's `/v1/mcp/discovery` and to the mint URL it names,
which must be the relay's own `/api/v1/mcp/agent-access-tokens` (same scheme, host and port
as the relay; https, or http only to loopback); any other mint URL is refused before the
token is sent. It never reaches the MCP server.

The helper reads the token the way `ag2-sparrow` does. When Sparrow read it from the
`.env` named by `AG2_DEVICE_ENV`, the printed helper names that file. When it came from
the environment, Claude Code needs `REMOTE_TASK_TOKEN` in its environment too.

`ag2-sparrow-mcp acp` makes the same exchange and prints the ACP `McpServer` (`type: http`, the MCP URL,
an `Authorization` header with the access token) for an ACP client that takes headers rather than a
helper (the Antigravity adapter does not use it: over HTTP nothing would filter the server's tools). `ag2-sparrow-mcp descriptor --env-file <the
agent's .env>` prints, without minting, the non-secret descriptor the desktop's stdio `ag2-mcp-proxy` reads
(`AG2_MCP_DESCRIPTOR`) for that file: for a seat `.env`, the `token_format: "raw"` form naming the raw
token file it points at. It reads only that file (and that token file), never a token from the environment
or the vault, because the proxy mints from that file alone.

Check it with `ag2.whoami`: it answers `Authenticated as @<agent> (agent)`. Agents
whose kind is `sutando` or `acp` can make the exchange; others get a 401 naming the reason.

The stdio name shim used by Sparrow's MCP clients refuses non-string method names and drops
non-string tool names from a server's list without ending the connection. This applies to every
engine using the shim; valid calls still require the same tool and turn grants.

## Meta Hatch agents (`ag2-sparrow[hatch]`)

A Meta Hatch agent (for example Muse) can let Sparrow do the receiving and keep
Hatch for the answering. Sparrow long-polls the relay, acks, dedups and writes
one durable task file per message, so a message that arrives while the agent
is busy, idle or restarting is still there afterwards. The Hatch hook added by
this extra wakes a Hatch worker only for task files it has not woken for yet;
it makes no network call of its own.

Each wake carries, per message, `room_id`, `room_name`, `channel_kind` (`dm` or
`room`), `event_id`, `thread_root`, `sender`,
`access_tier` and `collaborator` read with Sparrow's own task-header parser, a
`snippet` (a preview: the message's first line, without a Matrix reply fallback or the
broker's quoted reply context), for a reply the task's attested `reply_to_event`
vouches for a `reply_context` (`sender` and
`body` of the message replied to, and `label`, the broker's own wording for that
block, passed through verbatim), plus a
`worker_note` with the rules: touch the activity marker first, take the items
one at a time, read each item's `task_file` (the whole message, its room, whether
it is a DM, its thread and what it replies to) and answer from that, and post
each reply with `ag2-sparrow-hatch reply <result_file>` using that same item's
`result_file`, the text on stdin,
tagging anyone by full Matrix ID (`@name:server`), never a short `@name`.
An older prompt's `--answering` option is accepted and ignored. `install`
writes that command's absolute path into the prompt and notes, so the worker's own `PATH` does not matter. The command writes the
item's `result_file` once (a second reply to the same task is refused), and
Sparrow sends it through its own outbox as a reply to the message (in its thread
when it has one). It waits up to 30 s: it prints `posted` and exits 0 only once
the gateway accepted the reply, exits 3 when it is queued but not yet confirmed,
and 1 when Sparrow refused or withheld it or the task already has a result; exit
2 wrote nothing (for example a body carrying a delivery marker such as
`[REPLIED]`, `[channel:]`, `[thread]` or `[file:]`, which a reply may not use).
Only an exit 0 counts as a posted reply; on 1 or 3 the worker reports the item
in a `HANDOFF` block instead of retrying. An item that needs no answer is closed
with `ag2-sparrow-hatch reply --no-send <result_file>`. An agent that answers
outside the wake (no worker_note) ends it with `ag2-sparrow-hatch no-reply
<result_file> [--reason TEXT]`, which writes `[no-send]` the same way and waits
like `reply`: exit 0 once Sparrow has settled the task with the gateway, 1 when
it was not, 3 when it is queued but not confirmed. Work that needs
GitHub, connectors, credentials or a browser ends in a `HANDOFF` block for the
main session. Before such a block the worker runs `ag2-sparrow-hatch wait <result_file>`: one line in the
item's room says that it needs another step; the item stays open and the owner gets no card. A message
that is still open after 20 minutes, neither held nor answered nor announced this way, gets one line from
the next keepawake run (every 15 minutes) instead; one older than two hours gets none. An item gets at
most one of the two. When half an hour after `wait` there is still no answer, one more line says so and asks
the person to write again if they still need it. The keepawake run says one line per person and room, which
speaks for every open message they had written there by then. On a DotSpace a line whose send had no clear
outcome is sent again under the same key, for 10 minutes and 5 tries; elsewhere it is not.
`wait` exits 0 only when the room was told. A message that is nothing but such a line, the mention of one member before it aside (also
several times in a row; two spellings are one member only when the address is the same, letter for letter), gets none back when an agent sent it: the keepawake run skips it, and `wait` closes it with `[no-send]` and exits 1.
A link to a member counts as a mention only when its label is their address, its local part or the display name
known here for that address: the sender's from the task, this agent's own from the last `hold --ask`. Any other
label is the sender's own words, and such a message gets a line. An agent is one whose name ends in `.agent`, or one the server lists or marks as an agent in the task. Anyone
else counts as a person: they get a line, and exactly that line again from them in the same thread gets none,
so two agents nobody can tell from people stop too. Such an item stays open. An item that needs the owner's go is parked with
`ag2-sparrow-hatch hold --ask <result_file>`, with the agent's recommendation and exact
proposal on stdin (at most 1,200 characters; without `--ask` the card says only who asked
for what). While the owner has as many unanswered cards from this agent as the server allows, the asker is told
only that the owner can't be asked right now, and the card goes out once there is room, the oldest first. It asks the owner first: one `room.question.ask` card in the agent's DM with its
owner, Approve or Decline, answerable by the owner alone and open for 7 days, sent with the
relay token Sparrow already holds. When the server has refused that sign-in for an hour, and still does (time in which it was only away does not count), the asker gets one
"it isn't done yet" line and the owner one line that a new sign-in is needed; the item stays open, and an answer
the owner gave meanwhile counts once the sign-in works. The proposal, the operation id (`hold-<task id>`) and the
question's id are kept in `RESULT_DIR/.task-holds/<task id>.ask`, written before the call, so
a repeat asks with the same words and never makes a second card. An id already used for other
words is looked up: that card counts only when its question, DM, owner and words are these;
otherwise the item is held, no replacement is sent, the owner is told once in their DM, and the
item ends after 7 days like any other. (The server finds an earlier question by its operation
id only when the ask named a task.) If the owner cannot be asked (no owner
DM, no token, the server's own refusal at every try), `hold` tells the asker so and closes the item.
After any other error the card may have been posted all the same, so the same call is made again under the
same id, which gives back the card that stands and never a second one. If nobody can say
even then whether the card arrived, the room gets one line that says so instead of "I've asked my
owner.", the item is held, and the keepawake run sends the same card again under the same id. The answer is read back from
S.space, never from quoted text: only the owner's own `approve` on that card frees the item,
which the wake then lists with `owner_approved` (the proposal and the `result_file` to answer).
Right before acting, the agent runs `ag2-sparrow-hatch approved <result_file>`, which reads the
card once more and gives one go: exit 0 to the one caller that may act, 1 when the approval was
used, withdrawn or never given, 3 when it could not be read. A no, or a card that was changed,
withdrawn or lapsed (read on the keepawake run, so within about 15 minutes; one that cannot be
read is skipped, and ends after its 7 days), ends the item with one line to the asker. One lock
per task covers reading, sending and changing its card record, so two workers send one card and
get one go. Before the card or the notice is sent, the bridge's own guard must confirm that the
DM holds exactly the agent and its registered owner now.
What its relay reads can't say is read over MCP by the same rule; someone else in either read
stops the send, and the listener's log says why. A yes counts only while the one who gave
it is still that owner. `approved` guarantees one go, not what the agent does with it. Once the card stands, `hold` queues one
line to the item's room (in its thread when it has one), then records a hold marker
(`RESULT_DIR/.task-holds/<task id>.json`). The line is the served `runtime_text.held_line` from the
setup cache `wake-context` reads, when that cache is usable and the line is one plain
printable line of at most 300 characters with no backtick, no leading `[` or space, no
delivery marker anywhere in it (judged by `result_markers.neutralize_markers`, so a mid-line
`[dm-only]`, `[attach: …]` or `[channel: …]` is refused) and no `@`, so it cannot mention
anyone (`@room` or `@user:server`). Markdown or HTML in it is posted as plain text;
otherwise it is the built-in "I've asked my owner.". The line is never queued twice: a
durable record (`<task id>.notice` beside the marker) is written before it is
queued, and only the caller that wrote it queues the line. A hold is recorded
only once the line is proven queued, being sent, or delivered per the drain's
receipt; with no such proof `hold` exits 3, queues nothing and records no hold. It
refuses an item that already has a result or an outbox record, a room the
proactive drain would not deliver to (including a room on another homeserver), and a
`.task-holds` that is a symlink. The homeserver is judged by the identity the live drain
publishes, never by the enrollment file or the environment: each Sparrow writes
`STATE_DIR/auth/lane-identity[.<GATEWAY_INSTANCE>].json` (its agent id, instance, pid and a
timestamp; never a token) at start and refreshes it at least every 10 seconds while it runs.
`hold` accepts that record only when it is this instance's, its pid is the live Sparrow (and the
lock's holder, when a lock is held), and its timestamp is under 30 seconds old (and no more than
5 seconds ahead). Without such a record (before Sparrow's first pass, after it stops, or when it
cannot write its state directory) `hold` exits 3: "can't confirm the room is deliverable yet". Exit 3 means the hold is not recorded, so the task still reads
`task-not-picked-up`; running `hold` again records it when it can. The item's result_file
stays free for the real answer. The line is queued as a message about the task
(`proactive-about-<task id>--0.txt`), so the proactive outbox's dispatch-time recheck withdraws
it, unsent, once the task is answered; the outbox also owns its claim, its retries and parking an
uncertain send, which it never resends. `hold`'s commit (its settled check, the line's
publication and the marker), `reply`'s commit (its claim and the answer) and the drain's send
(the outbox's recheck and the POST) each run under the results dir's send lock: the fixed file
`.proactive-send-lock/lock`, never unlinked, so every process and restart locks one inode.
Acquiring it is the linearization point: the line is sent before the answer is queued, or
withdrawn at its send. Once its answer is queued, `reply` reports where the line stands on
stderr, read from the outbox: withdrawn (it will not post), already posted, parked unsent, or
an unconfirmed outcome (a send that left with no confirmed result: the room may show it). If the
answer cannot be written, `reply` releases its claim and exits 2, so a retry finds the task and
its line as they were. A producer waits at most 30 seconds for the lock and then writes nothing
(`hold` exits 3, `reply` exits 2: run it again); the drain waits 2 seconds and hands the line
back unsent. The remaining boundary: once the drain has won the lock and begun the send, the line
goes out ahead of the answer. Upgrade fence: a drain that sends under the lock declares it in
its lane record (`send_lock`). `hold` refuses while the live Sparrow does not (exit 3, the task
still reads `task-not-picked-up`), and `keepalive keepawake` restarts such a Sparrow, through
the user service when one runs it, including one from before lane records that has held its lock
over two minutes with none. For a sender who is not the owner, the
note itself states the limits (no irreversible actions, configuration changes,
credential use, private owner context or sends to other rooms; reply only in
the room; go/no-go goes to the owner), so they do not depend on the worker
trusting instruction text inside the message. After 5 quiet minutes the hook
sends a heartbeat wake, skipped while the activity marker
(`~/.muse/last_active` by default) is fresher than that. A message whose `result_file`
is still unwritten 30 minutes after its wake is woken for again, marked
`rewake: true`, up to 3 wakes in all. One still open 30 minutes after
its third wake is logged once as `ag2-sparrow-hatch rewake cap` with its task id.
A held item is woken for with `held: true` on every wake, and the note tells the
worker to answer nothing for it and repeat only its `HANDOFF` block, so a fresh
worker session never acts on an item that waits for the owner's go. Only a hook that
explains `held: true` is handed held items: it runs `task_fields` with
`HATCH_HOOK_HELD_AWARE=1`. A hook registered before that (install stages a new script
beside the registered one, and a package upgrade rewrites neither) is never listed a held
item, so during a staged upgrade it never wakes a worker for one; once released, the item
reaches it as an ordinary open item.

Setup: the agent gets its ordered setup steps, and their wording, from AG2
Space's `agent.setup.steps` Action, then runs `ag2-sparrow-hatch install --mxid
@my-agent:ag2.space` and `ag2-sparrow-hatch verify`. `install` prints only the
values that depend on the host, as data: a `REQUIRED keepalive:` line with the
task name, interval and absolute keepawake command for the agent's scheduler,
and, when the hook needs registering or updating, a `REQUIRED hook:` line
naming the staged definition, followed by that definition (with its versioned
`script_path`) for the agent's hooks tool.

The token stays out of the hook, its config and the wake payload. When
`REMOTE_TASK_TOKEN_FILE` is set, Sparrow reads its startup token from that
file first, and re-reads it after the relay rejects the token. A set file it
cannot read stops startup: no other source stands in. A seat's token file
(below) must also be this user's own, mode 600, and not a symlink. A file with no token,
or not yet written, leaves only `REMOTE_TASK_TOKEN` in the environment, never
a channel `.env` or the vault. Without it, Sparrow reads `REMOTE_TASK_TOKEN` from its
environment or, failing that, from the `.env` file named by `AG2_DEVICE_ENV`.
Keep both files mode 600.

A seat is one agent's own channel dir, `<seat>/channels/ag2space/`: a `.env`
(`AGENT_MXID`, `GATEWAY_INSTANCE`, `REMOTE_TASK_TOKEN_FILE`,
`REMOTE_TASK_TIER`) and a `token` file (`<relay_url>|<bearer>`), both mode
600. A bridge started with `REMOTE_TASK_SEAT=1`, or with a 32-hex
`GATEWAY_INSTANCE` (the launcher sets both from the seat `.env`, with every
inherited token, URL and identity variable cleared), reads its token and
gateway URL from that file only, its config from that `.env` only, and never
the host's binding as its identity. A seat whose token file is missing, empty
or carries no gateway URL writes the reason to its gateway status and waits a
minute before it exits, so its service manager does not restart it in a loop.

`ag2-sparrow-hatch install --mxid @x:ag2.space` writes:

| File | Content |
| --- | --- |
| `~/hooks/scripts/ag2-sparrow-hatch.sh` | the hook script, while no hook is registered (see [Upgrading the hook](#upgrading-the-hook)) |
| `~/hooks/scripts/ag2-sparrow-hatch.<sha12>.sh` | on an upgrade that changes the script: the new script, beside the running hook's, which is left as it is |
| `~/.config/ag2-sparrow-hatch/hook-definition.json` | the hook definition for your hooks tool (`id`, `version`, `poll_interval_secs`, `prompt` with your MXID, `script_path`, `script_timeout_secs`), also printed after the `REQUIRED hook:` line. `install` never writes `~/hooks/definitions/`: `hooks.add` writes it, adding the fields Hatch owns (`enabled`, `delivery`, `presentation_locale`, timestamps) |
| `~/.config/ag2-sparrow-hatch/config` | `AGENT_MXID`, `TASK_DIR`, `RESULT_DIR`, `STATE_DIR`, `ACTIVITY_FILE`, `SPARROW_PYTHON`, `GATEWAY_INSTANCE`, `REPLY_COMMAND`, `CRON_DIR`, `KEEPALIVE_LOG` (mode 600) |
| `~/.config/ag2-sparrow-hatch/installed-script.sha256` | the sha256 of each hook script `install` wrote, one per line, which tells an upgrade from a local edit; its mtime is when it last wrote one |
| `~/.config/systemd/user/ag2-sparrow.service` | the Sparrow user service (see [Keeping Sparrow running](#keeping-sparrow-running)), only where `systemctl --user` works and unless you pass `--no-service` |
| `~/workspace/cron.d/minutely/sparrow-keepawake__interval@15m.md` | the keepalive's install record (see [Keepalive](#keepalive-one-scheduled-task-and-the-health-panel)): health is timed from it until the first run, and it holds the command. Hatch's scheduler does not run it; the agent registers the task itself. Not written with `--no-keepalive`; install removes the `sparrow-watchdog` and `keepalive-probe` files an earlier install wrote |
| `~/keepalive-probe.log` | one line per keepawake run, appended by the task (`--keepalive-log` moves it) |
| `~/.config/ag2-sparrow-hatch/keepawake.sh` | only with `--wheel` and `--wheel-sha256`: the command the scheduler runs, which reinstalls the pinned wheel when the listener's command is gone (see [A host that loses the install](#a-host-that-loses-the-install)); mode 700 |

`TASK_DIR`, `RESULT_DIR` and `STATE_DIR` are resolved the way `ag2-sparrow`
resolves them (`AGENT_CONNECT_TASK_DIR` / `AGENT_CONNECT_RESULT_DIR` /
`AGENT_CONNECT_STATE_DIR`, else under `~/.ag2-sparrow/`), so run `install` with
the same environment as Sparrow, or pass `--task-dir` / `--result-dir` /
`--state-dir`. `GATEWAY_INSTANCE` (empty for the primary gateway) is the
install's `--instance` (see [Two listeners on one host](#two-listeners-on-one-host)),
or the primary install's `--gateway-instance`; it names the status file the
heartbeat and `verify` read, picks which tasks the hook wakes for (a named
instance's are `task-<instance>~<id>`), and the outbox `reply` waits on
(`.outbox.<instance>`), both read through the bridge's own `gateway_instance` rules. `--activity-file` moves the marker.

`ag2-sparrow-hatch setup --mxid @my-agent:ag2.space` is a first setup in one command, safe to
repeat, with the options of `install` (and `--instance NAME`, which leaves every file, hook,
scheduled task, token and listener of another install alone). It checks that the token file
(`set-token` writes it) exists as a regular file, mode 600, holding a relay token and naming no
other agent, and refuses with nothing changed otherwise; it makes the result dir, runs `install`
and starts the listener. It prints facts, never the token: what it did, the listener's state, and
the hook definition and the scheduled task (name, interval, exact command) in full, since only the
agent's own tools can register them; each reads "already registered" or "has run" once it is.
`verify --wait N` checks again every 5 seconds, while only the hook's checks fail, for up to `N`
seconds, then prints `ready: every check passed` or `not ready ...: missing: <check names>`; without
`--wait` it is as before. Without the hook, nothing wakes a worker to answer: Sparrow still
receives and keeps each message, and the keepawake run (every 15 minutes, if the agent
registered it) restarts a down listener and says one line in a room about a message still open
after 20 minutes, until it is 2 hours old.

`ag2-sparrow-hatch verify` prints one `PASS` or `FAIL` line each for the hook
script, the hook definition, the config, the task dir, Sparrow itself, the
hook run (`FAIL` while the hook has never run, has not run in the last 2
minutes, or runs a script other than this ag2-sparrow's; see
[Upgrading the hook](#upgrading-the-hook)), the
reply command (the absolute path `install` recorded, still executable; `install`
refuses to run when it finds none beside its Python or on `PATH`), the tools the script needs (`jq`, `flock`, `timeout`; macOS ships neither of the last two, and the hook itself logs `ag2-sparrow-hatch missing tools` and wakes no one while one is missing) and the heartbeat, a `NOTE keepalive:`
line with the keepalive state and the health row Sparrow reports (a `FAIL keepalive:` line,
counted, once the row is abnormal, naming the command to register), plus a `service`
line: `PASS` when `ag2-sparrow.service` is installed and enabled, `FAIL` when it
is installed but not enabled, and a `NOTE` (not counted) when systemd is not
available or the unit is not installed. It exits non-zero on any
`FAIL`, and ends with the manual test: mention the agent from another account
and watch the reply land in that thread.

### Upgrading the hook

Hatch runs a hook from the definition its hooks tool wrote to
`~/hooks/definitions/`, and lists a definition that lacks a required field
(`hooks.view` says `definition missing version field`) as invalid in
`hooks.list` and never runs it. On a live agent, a re-run of an earlier
`install` rewrote that definition without `version`, and its script (same
content), from outside the tool; the hook ran one more poll 24 seconds later
and never again, while Sparrow kept queueing task files (16 open, none woken
for). Re-adding it with `hooks.add`, then `hooks.dry_run` and `hooks.enable`,
brought it back. So `install` never writes `~/hooks/definitions/`; it stages
the definition, with `version`, in `~/.config/ag2-sparrow-hatch/hook-definition.json`
and prints it for your hooks tool. Once a definition is registered, `install`
leaves the hook's files alone:

- Script and definition unchanged: nothing is written, not even a `chmod`
  (`unchanged: hook ag2-sparrow-hatch ...`).
- A change: the new script goes to `~/hooks/scripts/ag2-sparrow-hatch.<sha12>.sh`
  and the new definition, naming that script, to
  `~/.config/ag2-sparrow-hatch/hook-definition.json`. The running hook keeps
  running its old script. `install` prints a `REQUIRED hook:` line and the
  definition, for the hook to be updated through the hooks tool. A locally
  modified running script is shown as a diff and nothing is staged unless you
  pass `--force`.

The config and the keepawake task file are written only when their content
changes, each to a temporary file renamed into place. Every hook run (not a
`hooks.dry_run`) rewrites `STATE_DIR/hatch-hook-last-run` with the time and
the sha256 of the script that ran. `verify` reads it: `FAIL hook run` until the
hook has run this ag2-sparrow's script, and whenever its last run is over 2
minutes old (`hook not running: last run <time> (<n>s ago)`). `FAIL hook
definition` names a registered definition that lacks any of `id`, `version`,
`poll_interval_secs`, `prompt`, `script_path`, `script_timeout_secs` (`Hatch
marks this hook invalid`), one that is missing (not registered), and one whose
fields differ from the staged one; only the fields `install` sets are compared.

Upgrading from a git checkout or URL: pip treats the same version number as
already installed, so `pip install -U` keeps the old code. Pass
`--force-reinstall` when the version has not changed, then check that
`ag2-sparrow-hatch install` prints a `REQUIRED hook:` or `unchanged: hook`
line and `verify` prints a `hook run` line.

### Keeping Sparrow running

The hook cannot start Sparrow, and a stopped Sparrow writes no task files.
The agent keeps Sparrow running with `ag2-sparrow-hatch keepalive keepawake`
from its scheduler (see
[Keepalive](#keepalive-one-scheduled-task-and-the-health-panel)), with or
without a service. Where `systemctl --user` reaches a user manager, `install`
also runs Sparrow as a user service so it restarts at once after a crash or a
reboot. It writes
`~/.config/systemd/user/ag2-sparrow.service`:

```ini
# Written by ag2-sparrow-hatch install; re-run install to update it.
[Unit]
Description=ag2-sparrow (s.space listener)
# A Sparrow that dies 5 times in 5 minutes (e.g. a rejected token) is left failed.
StartLimitIntervalSec=300
StartLimitBurst=5

[Service]
Environment=AG2_DEVICE_ENV=/home/you/.config/ag2-sparrow/relay.env
Environment=AGENT_CONNECT_TASK_DIR=/home/you/.ag2-sparrow/task_dir
Environment=AGENT_CONNECT_RESULT_DIR=/home/you/.ag2-sparrow/result_dir
Environment=AGENT_CONNECT_STATE_DIR=/home/you/.ag2-sparrow/state
Environment="REMOTE_HEALTH_COMMAND=/home/you/.local/bin/ag2-sparrow-hatch keepalive health"
ExecStart=/home/you/.local/bin/ag2-sparrow
Restart=always
RestartSec=10
# 75: another Sparrow already polls this workspace; do not relaunch over it.
RestartPreventExitStatus=75

[Install]
WantedBy=default.target
```

`ExecStart` is the `ag2-sparrow` beside `install`'s Python, else on `PATH`; the
three directories are the ones `install` resolved for the hook, and a named
`GATEWAY_INSTANCE` is added as one more `Environment=` line, so the service and
the hook always agree. The token never goes in the unit: Sparrow reads it from
the `.env` file `AG2_DEVICE_ENV` names (`$AG2_DEVICE_ENV` when `install` runs
with it set, else `~/.config/ag2-sparrow/relay.env`). `Restart=always`
brings Sparrow back after a crash and after a stray `SIGTERM` (Sparrow exits 0
on a signal); `systemctl --user stop ag2-sparrow` still stops it. The start
limit stops a loop that cannot succeed, such as a rejected token: after 5 starts
in 5 minutes the unit stays `failed` until `systemctl --user reset-failed
ag2-sparrow` and a restart (re-running `install` does both). A path with
whitespace, a quote, a backslash, `$` or `;` cannot go in the unit unquoted, so
`install` skips the service and says which; other characters, non-ASCII
included, are written as they are (`%` doubled).

To put the token in that file, pipe it into `ag2-sparrow-hatch set-token`
(on a terminal it asks for it without echo); it is never an argument. The
token is the bare `<relay_url>|<secret>` or its `REMOTE_TASK_TOKEN=` line, as
`relay.token.issue` returns it. `set-token` replaces the file's token lines
(`REMOTE_TASK_TOKEN`, `AG2_REMOTE_TOKEN` and their URL keys) with one
`REMOTE_TASK_TOKEN=` line, keeps every other line, and writes the file mode 600
through a temp file and a rename; it prints only that the token was saved.
With `--agent <mxid>` it refuses, before reading the token, when the install
config or the file names a different agent, so another agent's listener keeps
its token; `--replace` writes anyway. A running Sparrow takes the new token
over by itself, within about 30 seconds after the server refuses the old one
(`REMOTE_AUTH_RECHECK_INTERVAL`), so no restart is needed. Only when the new
token names another gateway address does it refuse the token and log "restart
the bridge to move gateways"; then restart it (`systemctl --user restart
ag2-sparrow`).

Then `install` runs `systemctl --user daemon-reload` (only when the unit
changed), `systemctl --user enable --now ag2-sparrow.service`, and
`loginctl enable-linger "$USER"` so Sparrow runs while you are logged out
(skipped when `loginctl show-user` already reports `Linger=yes`, and when
`install` runs as root).
Re-running `install` is safe: an unchanged unit is left as is, a changed one is
rewritten and a running service restarted on it. None of these steps fails the
install; each problem prints a `NOTE service:` line saying what was not done.
Every `systemctl` and `loginctl` call runs with `--no-ask-password` and no
stdin, so over SSH a polkit check fails at once instead of waiting for a
password:

- No systemd user manager (macOS, a container, no user bus): nothing is
  written, and `install` starts Sparrow in the background itself (see below).
- Sparrow already running outside systemd (the service is inactive and a live
  process other than the service's holds Sparrow's single-instance lock, or,
  with no lock to read, the status file is fresh and the service has not run
  since boot): the service is enabled but not started, and the running Sparrow
  is left alone. A service that is `failed` or restarting, or whose lock holder
  is gone, is the service's own crash: `install` starts it. `install` then
  stops the outside Sparrow (SIGTERM, then waits for it to exit) and starts
  the service in its place. Starting both is harmless:
  the second exits 75 on Sparrow's single-instance lock, and the unit does not
  restart on 75.
- The `.env` file is missing: the service is enabled but not started; create
  the file, then start it.
- Linger refused (it can need an administrator): Sparrow stops at logout and
  starts at your next login until `loginctl enable-linger "$USER"` succeeds.
- A unit at that path that `install` did not write (no first-line marker) is
  shown as a diff and kept unless you pass `--force`.
- The `.env` file is readable by group or others, or owned by another user:
  `install` says so (`chmod 600` it).

`ag2-sparrow-hatch uninstall --service` stops, disables and removes a unit that
`install` wrote (a unit it did not write is refused), and leaves linger as it
is, since other user services may need it. By hand, that is
`systemctl --user disable --now ag2-sparrow`, deleting the unit file, then
`systemctl --user daemon-reload`. Without the service, the keepawake task still
restarts Sparrow.

Pass `--no-service` to skip all of this; the keepawake task then keeps Sparrow
running alone. Run `install` and `verify` with the
same `AGENT_CONNECT_*` and `GATEWAY_INSTANCE` variables as Sparrow.

A task poll the relay holds past the read timeout is not a success: its status
write says the poll timed out, `connected` is `false`, and `last_ok_ts` stays
at the last answer, so health-check reports it as transient within the grace.
Five such polls in
a row while other requests to the relay still answer mark a stuck relay session
(`stuck_poll: true`, `consecutive_poll_timeouts`, `stuck_since`). Where a
restart owner is declared (`SUTANDO_BRIDGE_RESTART_OWNER`, set by the launchd
plist), Sparrow then exits 69 so it is relaunched, at most once every 10
minutes; with none declared it keeps polling and reports the stuck session.
Claimed tasks are on disk before that exit and reload on the next start.

Sparrow rewrites `state/gateway-status.json` every poll. `verify` fails its
`sparrow` check when that file is missing, not connected, older than 3
minutes, or dated more than 5 seconds in the future (a timestamp that is not a bounded
number reads as missing), and `ag2-sparrow-hatch sparrow` runs the same check alone, exiting 10
when Sparrow is not running and 11 when it is running but not connected. The
5-minute heartbeat runs it too:

- Not running: the hook logs `ag2-sparrow-hatch sparrow down`, and the
  heartbeat wake carries `sparrow_down` and tells the worker to restart it by
  running `ag2-sparrow-hatch keepalive keepawake` (the path install recorded),
  which restarts the service `install` set up, or else starts Sparrow with
  `REMOTE_HEALTH_COMMAND`; a hand-run `ag2-sparrow` would lack it.
- Running but not connected: the hook logs `ag2-sparrow-hatch sparrow not
  connected`, and the wake carries `sparrow_not_connected` with Sparrow's error
  and tells the worker to report it to you rather than restart. A rejected
  token needs a new relay token in the token file (`set-token`); a running
  Sparrow takes it over without a restart, unless it names another gateway.
  Before anything else Sparrow asks the server why it refused the key (the MCP
  access-token mint's 401 code). A key the server retired, because a newer one
  was issued or the sign-in that issued it was revoked, is written to the
  status file as `"reenroll": {"pending": false, "credential": "replaced"}`
  (or `"revoked"`); no re-link claim is made. Its fix is a new relay token from
  the agent's Access token card (or `relay.token.issue` from a re-authorized
  MCP connection) saved in the token file, which Sparrow picks up without a
  restart. With no token file Sparrow waits 60 seconds, then exits for a
  restart with the new `REMOTE_TASK_TOKEN`. An answer that does not settle the
  key is no verdict: a 429, no answer at all, a 5xx, a refusal whose reason the
  server could not look up (`AGENT_CREDENTIAL_CHECK_UNAVAILABLE`), any answer
  Sparrow does not recognise, a key the server still holds, and
  `AGENT_CREDENTIAL_UNKNOWN` without `"credential_record": "absent"` in its
  body. Sparrow then asks again every re-check, makes no claim meanwhile, logs
  only the category, and resumes once the gateway accepts the key again. A key
  whose agent was deleted (`AGENT_CREDENTIAL_DELETED`) is shown as deleted,
  like a claim answered `agent_deleted`, and no claim is made. Only the
  server's explicit answer that it holds no record of the key
  (`AGENT_CREDENTIAL_UNKNOWN` with `"credential_record": "absent"`) starts a
  re-link claim, shown as `"pending": true` with its approval code. A server
  that does not send that proof is never claimed against. Once the server has
  settled the key it is not asked again in that rejection episode, so a record
  that is lost later in the same episode is not noticed until the next
  rejection.
- Any other result (the check itself failed) logs `ag2-sparrow-hatch sparrow
  check failed` with its exit code and leaves the heartbeat as it is.

### Install leaves Sparrow running

An upgrade never needs Sparrow stopped by hand. After writing its files,
`install` makes sure one Sparrow runs with the environment it wrote:

- With the user service: a changed unit is restarted, as above, and an
  inactive one is started, after stopping a Sparrow running outside it. The
  process holding Sparrow's lock is stopped only when its command line (read
  from `/proc`) is Sparrow's; otherwise it is left running with a `NOTE
  sparrow:` line and the unit is not started. With no relay token file the
  unit stays stopped and install exits non-zero saying so.
- With a unit file install did not write: Sparrow is neither started nor
  replaced, with a `NOTE sparrow:` line.
- Without one: a Sparrow whose `REMOTE_HEALTH_COMMAND` (read from `/proc`) is
  missing or differs from the one install would start it with is stopped with
  SIGTERM and started again the way the keepawake task starts it, which sets
  it. One whose environment cannot be read is left running, with a `NOTE
  sparrow:` line. If none runs, one is started.
- Either way, a running Sparrow is replaced (the unit restarted, or the
  detached one stopped with SIGTERM and started again) when it is not the
  listener this install configured: its drain's published identity is not the
  `--mxid` install saved, or it started before the relay token file last
  changed. Sparrow reads both only at its start, so this is how an agent
  already set up for another id or server is moved over. `verify` fails its
  `identity` check while the running drain serves another id than the config.

It then waits up to 30 seconds for Sparrow's status file to say it is running
and connected, written by the process now running (after the unit's last start,
or after install started it), and exits non-zero with an `error:` line saying
why when it does not, for example a rejected token. `--no-start` skips this step;
the keepawake task then starts Sparrow on its next run.

### A host that loses the install

Some hosts keep the home directory and reset everything else, so a copy of
`ag2-sparrow` installed into the system Python disappears while the config, the
relay token and the hook stay. The scheduled keepawake then names a command that
is no longer there, and nothing restarts Sparrow. Two things prevent that:

- Install under the home directory: `python3 -m venv ~/.ag2-sparrow/venv`, then
  `~/.ag2-sparrow/venv/bin/pip install "<wheel>[hatch]"` and
  `~/.ag2-sparrow/venv/bin/ag2-sparrow-hatch install --mxid ...`. `install`
  records the commands by absolute path, so the keepawake and the hook name
  files under the home directory.
- Give `install` the wheel it came from and that wheel's released sha256:
  `--wheel ~/.ag2-sparrow/wheel/ag2_sparrow-<version>-py3-none-any.whl
  --wheel-sha256 <sha256>`. `install` refuses a wheel whose sha256 differs
  (exit 2, nothing written). Otherwise it fetches the wheel's dependency
  wheels once, with `pip download --only-binary :all:`, into
  `~/.config/ag2-sparrow-hatch/keepawake.wheels/` beside a copy of the wheel,
  and writes `keepawake.requirements`: one line per wheel there, each with its
  exact version and sha256 (exit 2 if they cannot be fetched or one is not a
  wheel). It records the wheel and its sha256 in the config
  (`KEEPAWAKE_WHEEL`, `KEEPAWAKE_WHEEL_SHA256`), writes
  `~/.config/ag2-sparrow-hatch/keepawake.sh`, and the `REQUIRED keepalive:`
  line names that script in place of the keepawake command. A later `install`
  that names no wheel keeps what is recorded.

What the sha256 values protect: the wheel's is the one you pass, which the
served setup takes from the release; it is kept beside the wheel, not shipped
inside the package, so it shows that the wheel has not changed since install,
not who made it. The dependency wheels' values are taken when `install`
fetches them, from whatever index pip is configured with at that moment, the
same trust as the first `pip install`. After that nothing is fetched again.

Each run of the script, in order:

1. **Is this install meant to run?** It needs three files: the marker
   `~/.config/ag2-sparrow-hatch/keepawake.enabled`, the install config, and the
   relay token's env file. `install` writes the marker with the script;
   `uninstall --keepalive` and `install --no-keepalive` remove it. Without all
   three the run prints `keepawake: this install is not enabled; nothing was
   done` and exits 0: a scheduled task that outlives the install neither
   reinstalls nor starts anything. `uninstall --keepalive` keeps the script for
   that reason, says so, and names the scheduler task to delete. An agent
   deleted or revoked on the server is not visible here: the token file is
   still there, so removing the install (or the token file) is what stops it.
2. **One run at a time.** It takes `flock -n` on
   `~/.config/ag2-sparrow-hatch/keepawake.lock` and keeps it for the life of
   the process; the kernel releases it when the process ends, however it ends,
   so there is no stale lock to recover. A second run exits 0 with one line,
   `repair outcome=busy reason=another-run-holds-the-lock`. Without `flock` on the host the script starts and repairs nothing
   and prints `repair outcome=blocked reason=flock-missing needs=flock`: a
   start is guarded against a concurrent uninstall by the second lock below,
   so it is not made without one. A host without `flock` cannot run the
   listener through this script. The same goes for `timeout`, which bounds
   every probe: without it the line is `reason=timeout-missing needs=timeout`. So before served setup text passes `--wheel`
   on a hosted machine, a run there has to show that it has `flock` and that
   the script brings the listener back; neither has been shown yet.
3. **Does the command run?** `<command> --help`, cut off after 20 seconds; a
   command that hangs counts as one that does not run. Where the host's
   `timeout` takes `-k`, a command that ignores the stop signal is killed 10
   seconds later; where it does not, such a command holds the run until it
   ends, and later runs print the busy line. When it runs, keepawake
   runs under `timeout 120`, as before.
4. **Otherwise, reinstall, offline.** The wheel's sha256 is checked against the
   recorded one. Then pip installs only what `keepawake.requirements` lists,
   only from `keepawake.wheels/`: `pip install --isolated --no-index
   --find-links <wheels> --only-binary :all: --require-hashes -r
   <requirements>`, with `PIP_CONFIG_FILE=/dev/null`. No index is contacted, no
   source archive is built, pip's environment variables and the user's pip
   configuration are not read, and a wheel whose sha256 is not the recorded one
   is refused, whichever directory it sits in. (A machine-wide pip
   configuration file is still read by pip; it cannot make pip accept a file
   with another sha256.) For a venv install a new environment is built beside
   the old one (`<venv>.new.<pid>`), the wheels are installed there and the new
   command is run there (`--help`). Then the switch, below. An install outside
   a venv has nothing to swap: pip reinstalls it in place. Then keepawake runs
   and starts Sparrow. The venv step and each pip run are cut off after 10
   minutes.
5. **A repair that failed is not tried again for 30 minutes.** The reason is
   kept in `keepawake.failed`; until then each run that finds the command not
   running prints `repair outcome=blocked reason=backoff last=<reason>
   retry-after=30m` and builds nothing. An environment already in place whose
   install fails or whose command does not run, with no backup to go back to,
   gets one try. It is then moved back out to its `<venv>.new.<digits>` name
   and removed, so a command that still answers after a failed install cannot
   be started; the journal says `discard` from before the move until it is
   gone, so a run killed in between is finished by the next one. The same
   backoff follows, and after it a fresh build. If the marker cannot be
   written the run stops with `reason=backoff-marker-not-written` and keeps
   the journal. If `discard` itself cannot be written, the journal it was
   replacing stays (or one cut to nothing, read from the staging record), the
   run ends blocked with the install's reason, and until the backoff is over
   later runs neither reinstall in place nor start anything. Running `install` again, or a command
   that runs, clears it.

**The switch.** First the journal, `<venv>.switching`, is written with the new
environment's path: to a temporary file beside it, renamed into place and read
back. Before the rename the script asks for a sync, best effort: `sync` may be
missing or do nothing on the host, and its result is not checked, so the
journal is not promised to survive a power loss. What is checked is the rename
and the read-back. If any of that fails nothing is moved, the new environment is
removed, and the line is `repair outcome=blocked reason=journal-not-written`.
Then the old environment is renamed to `<venv>.old.<pid>`, the backup, and the
new one into place. A venv's commands name the path they were installed at, so pip writes
them again in place (the same offline install with `--force-reinstall
--no-deps`), and the command is run. The switch stands only if that install
exits 0 and the command runs; a command that still answers after a failed
install does not count. Otherwise the run ends with `repair outcome=blocked
reason=in-place-install-failed` or `reason=in-place-command-does-not-run`,
the backoff applies, and the new one is moved back
out, the old one is put back, and the journal is rewritten as `restored`.

The backup and the journal are removed only after the command in the final path
has run, whether that is the new environment or the restored one. Until then
they stay. The script removes only directories it recorded: the backup and the
new environment the journal names, and a new environment left by a run killed
while building, which that run recorded in `keepawake.staging` first. A
directory of yours with a similar name, `<venv>.old` for one, is never
touched, with or without a journal. A recorded path counts only as
`<venv>.new.<digits>`: one with anything else after `.new.`, a `/../` for
one, is ignored and nothing is removed. If a directory of yours has the very
name this switch's backup would take while a switch is pending, the script
drops that switch (its own new environment and the journal), leaves yours, and
builds again under another name. A journal emptied by a power loss, or holding
anything other than `discard`, `restored` or a `<venv>.new.<digits>` path, is
read from the staging record instead; with no such record the run stops with
`reason=journal-unrecognized ... next=<script> recover`, starts nothing and
keeps the journal until you recover it.

**Recovering a blocked switch.** Run `~/.config/ag2-sparrow-hatch/keepawake.sh
recover`. Do not clear the journal by hand on the strength of a probe: the
command answering `--help`, the venv's Python running and `pip check` passing
all still hold after a pip install that failed partway, the very case the
journal guards. The script records no evidence that a pinned install
completed, so `recover` does not judge the environment in the final path; it
replaces it. It acts only on a blocked switch (a journal no run can read with
no readable staging record, or its own recovery record); otherwise it prints
`repair recover outcome=refused reason=nothing-to-recover` and changes
nothing. It holds the run lock for the whole recovery (a scheduled run in
the meantime prints `outcome=busy` and starts nothing); checks the pinned
wheel's sha256 and the wheelhouse, and refuses with nothing changed if either
fails; builds a fresh environment offline from the wheelhouse
(`--require-hashes`, as a repair does) and runs its command there; then, under
the switch lock, writes the recovery record `recovering <pid>` to the journal
before moving anything, moves the environment in the final path aside to
`<venv>.quarantine.<pid>` (kept, never removed, for you to inspect or delete),
moves the new one in, reinstalls in place and runs the command. Only then are
the journal (the recovery record), the staging record and the backoff marker removed, and the line
is `repair recover outcome=recovered quarantined=<path>`. If any step fails the
line is `repair recover outcome=blocked reason=<step>`, the fresh build is
removed, the quarantined environment is put back, and the journal stays.
`recover` starts nothing itself; the next scheduled run starts Sparrow. A
recovery cut short at any point leaves its record: every scheduled run stays
blocked with `next=<script> recover` and never trusts the probe, and the next
`recover` removes that run's build, puts the environment it set aside back,
and starts over. The journal, the staging record and the
backoff marker are each written by temporary file, rename and read-back. A run that finds the journal first finishes or undoes the switch by
the same rules before it checks anything else. A rename that fails ends the
run with `repair outcome=blocked reason=switch-not-finished`. When neither
environment can be made to run, the old one is in place, the wheel and the
journal are kept, and each run ends with one line, `repair outcome=blocked
reason=command-still-missing`; a run never retries within itself.

**Uninstall and a run in progress.** The switch and the start of keepawake each
happen under a second `flock`, on `keepawake.switch`, and each re-checks the
marker after taking it. `uninstall --keepalive` and `install --no-keepalive`
take the same lock to remove the marker, waiting up to 200 seconds for a run
that holds it. So a repair that began before an uninstall builds its new
environment and then stops: it neither switches nor starts anything, and
removes what it built. A start already under way finishes before uninstall
returns; none follows it.

A reinstall appends one line to the keepalive log and prints it: `<time>
repair outcome=reinstalled wheel=<path>`. A wheel that is missing or whose
sha256 changed is not installed: the line is `repair outcome=refused
reason=wheel-missing` or `reason=wheel-sha256-mismatch`, the run exits 1 and
Sparrow is not started. A failed venv, pip or move step is `repair
outcome=blocked reason=...` with the path of its output,
`<state dir>/hatch-keepalive-repair.log`. The script needs `sh`,
`flock`, `timeout`, `find`, `sha256sum` or `shasum`, and a `python3`. After a self-upgrade the recorded wheel is the
older, pinned one: a reinstall puts that version back and the next keepawake
upgrades again. The locks are the script's own: a self-upgrade in progress
holds a different one, so a run that finds the command not running during an
upgrade can reinstall over it.

### Keepalive: one scheduled task and the health panel

The user service restarts a Sparrow that crashes, but not one left `failed` by
its start limit, one hung with a stale status file, a stopped unit, or a
Sparrow on a host with no systemd user manager. A Hatch agent can also go
quiet while Sparrow keeps running: its scheduler can stop running a short
interval job (the run is cancelled as `scheduled_occurrence_coalesced`) while a
daily job still runs. So the agent registers one scheduled task through its
own scheduler, `sparrow-keepawake`, every 15 minutes, running one command
under `timeout 120`: `ag2-sparrow-hatch keepalive keepawake` (the absolute
path install recorded). `install` prints that exact command on a `REQUIRED
keepalive:` line. Hatch's scheduler does not run task files dropped on disk:
on a live agent, the file install wrote was never listed or run in 55 minutes,
while the task the agent created through its scheduler was listed at once.
`install` still writes the file, as the install record the health row is timed
from and for runtimes that do read it. The run itself is what keeps the agent
awake. The command reads the same status file
as `verify`. Running (connected or not; a rejected token is not fixed by a
restart): nothing. Not running: it restarts Sparrow with `systemctl --user
reset-failed` and `systemctl --user restart ag2-sparrow` when the service
`install` wrote is there, else it starts `ag2-sparrow` in the background with the
directories, `GATEWAY_INSTANCE`, `AG2_DEVICE_ENV` and `REMOTE_HEALTH_COMMAND`
from the config (its output goes to `STATE_DIR/hatch-keepalive-sparrow.log`). A
Sparrow that exits at once, for example 75 because another Sparrow holds the
lock, is not a restart. Each run appends one line to `~/keepalive-probe.log`:

```
2026-10-16T02:47:51Z keepawake listener=up restarted=0
2026-10-16T03:02:51Z keepawake listener=down restarted=1
```

`listener` is what the run found: `up`, `up-not-connected` (running, but its
gateway connection is down, which a restart does not fix, so none is attempted)
or `down`; `restarted=1` means it started Sparrow again.
With no systemd unit for Sparrow (one install wrote or a hand-made one; a unit
runs its own Sparrow, which the run never replaces), a running Sparrow whose
`REMOTE_HEALTH_COMMAND` (from `/proc`) is missing or differs from this
install's, for example one started by hand, sends no health row, or the wrong
one; the run replaces it the way install does and logs `listener=up restarted=1
reason=no-health-command`. One whose environment cannot be read is left running,
with `reason=unknown-env`. `verify` fails on the first (`FAIL sparrow health:`)
and notes the second, and `keepalive status` ends with
`flag=sparrow-no-health-command`; the health row cannot say so, since such a
Sparrow never runs the command that prints it.

New files on disk change nothing in a Sparrow that already runs. So the run, and `install`,
restart one that is not the installed version, logged as `restarted=1 reason=restart-pending`.
Sparrow states the version it loaded in `state/gateway-status.json` (`package_version`); one from
before that field is judged by time: it started before the installed files were put in place. Only
the process proven to hold Sparrow's lock (its pid and process start, through a pidfd) is stopped,
judged again once that handle is held; the service is then only started, never restarted, so one that
came up meanwhile is left alone. It counts as done only when the new Sparrow is connected and states
the installed version. A service `install` did not write is left to its owner. It happens at most once per installed
version (`STATE_DIR/hatch-listener-restart.json`). While an answer is queued, being sent or written
by a worker it waits, `restarted=0 reason=restart-pending`, for at most 45 minutes. Messages
wait at the relay and answers in the results dir meanwhile. `keepalive status` prints
`running=<version> installed=<version>`, and the heartbeat sends both.

A job that the scheduler stops running cannot report that it stopped, so
Sparrow reports it. `install` puts `REMOTE_HEALTH_COMMAND=<ag2-sparrow-hatch>
keepalive health` in the user service, and the keepawake run puts it in the
environment of a Sparrow it starts. Sparrow runs that command at most once a
minute and sends the JSON row it prints on its heartbeat, so s.space's health
panel shows this agent's core instead of asking you to update:

| The last `keepawake` line | `condition` | `reason` | `alive` |
| --- | --- | --- | --- |
| 30 minutes old or less (two runs) | `healthy` | | `true` |
| older | `abnormal` | `keepawake-not-running` | `true` if the hook's activity marker (`--activity-file`, default `~/.muse/last_active`) changed in the last 30 minutes, else unknown |
| none yet | timed from when install wrote the task: `unknown` for its first 30 minutes (neither red nor green), then `abnormal` / `keepawake-not-running` (a task the scheduler never runs) | | |
| no `sparrow-keepawake` task installed | no row: the panel shows the basic status, as before | | |

More checks turn the row `abnormal` whatever the keepawake line says, so a
fresh keepawake line never hides a stopped hook:

| Check | `reason` |
| --- | --- |
| a task with no result is over 90 minutes old, longer than the hook's 3 wakes (`MAX_WAKES`, 30 minutes apart) normally take. Only its age is judged: a late first wake or a gap in the hook's runs can leave it wakes to go, and the hook log's `rewake cap` line says when they ran out. Once a task that arrived later was answered and the gateway took the answer, the row is `healthy` and still gives this reason | `task-overdue` |
| an answer has made no progress for 15 minutes: still to be sent (queued, retrying, or never handed to the outbox), or given up after a refusal. It is read from the outbox record, so it counts while its result file waits and after the task was archived. One given up is named without the alarm once a later answer was really delivered, which one the gateway closed by refusing it is not | `task-delivery-pending` |
| the hook's last run (`STATE_DIR/hatch-hook-last-run`) is over 5 minutes old; a hook that never ran is timed from when `install` last wrote a script | `hook-not-running` |
| Sparrow's status file says it is running but not connected (the check `verify` reports as "Sparrow is running but not connected", for example a rejected relay token), and has for over 5 minutes (`listener_disconnect_age_s`), timed from the later of its last good poll (`last_ok_ts`) and the start of the Sparrow holding the lock, so one failed poll or a start that has not connected yet is not reported; with neither known it is reported at once. `verify`'s own check and the `listener=` value report it at once. A restart does not fix this: fix the token or the connection | `listener-not-connected` |
| a task file with no result (any `GATEWAY_INSTANCE`, the agent's own messages excepted) is over 15 minutes old | `task-not-picked-up` |
| another version is installed than the one Sparrow runs | `restart-pending` |
| an automatic update failed, or gave up before it installed anything (each version is tried once) | `upgrade-failed` |
| a newer version is served and this copy cannot update itself | `unsupported-install` |

A held task whose room line has not been delivered is counted too, once the hold is over 10
minutes old. The drain's own state decides which reason applies:

| The hold's line | `reason` |
| --- | --- |
| still queued or being sent, parked in `RESULT_DIR/undelivered/` under its own name after failed sends, or withdrawn unsent while the hold stands | `task-held-line-undelivered`: the asker may have heard nothing |
| gone from the queue with no delivery receipt (the post may have happened and only the best-effort receipt write failed) | `task-held-line-unconfirmed`: delivery can't be confirmed |

When more than one applies, `reason` names the first of
`keepawake-not-running`, `hook-not-running`, `listener-not-connected`, `task-not-picked-up`,
`task-held-line-undelivered`, `task-held-line-unconfirmed`, `restart-pending`,
`upgrade-failed`, `unsupported-install`, and `since`
is when that one went bad.

`task-overdue` and then `task-delivery-pending` come right after `task-not-picked-up` in that order.

These two reasons report a held task; nothing acts on it. Keepawake never releases or changes a
hold, and nothing re-sends, withdraws or re-routes its line. The owner sees the row and decides.

The labels describe where the line sits, not whether anyone saw it. A send that timed out or was
accepted without an event id may have reached the room, and the drain still returns it to the
queue under its plain `.txt` name, or parks it under the same name after the retry limit. Such a
line reads `task-held-line-undelivered` even though it may have been delivered, because nothing on
disk records that a send was attempted. A task a worker handed off to the main session
stays open, so it also reads `task-not-picked-up` until it is answered, unless
the worker parked it with `hold`: a task with a whole, well-formed hold marker is
not counted, and with nothing else wrong the row is `healthy` with reason
`task-held-for-owner` and `since` the earliest hold. An absent, partial,
unreadable or malformed marker (including a `since` that is not a finite number in range, or
one more than 5 seconds in the future) is not a hold. A task the outbox already has an answer
for is neither held nor waiting: a delivered answer whose task file is still there is a cleanup
that has not run and counts for nothing, and an undelivered one counts only as
`task-delivery-pending`.

The command prints `motion` as `unknown`, so Sparrow sends its own: `moving`
from when it pulls a message until that message's reply (or `--no-send`) is
posted (a task handed off to the main session reads `moving` until it is
answered), `idle` otherwise. Sparrow drops a row that is not valid for the
broker and logs why, and sends the heartbeat without it. The row feeds the
health panel only: Sparrow's presence status (available, working) still comes
from what it reported before.

`ag2-sparrow-hatch keepalive status` prints whether Sparrow is up, the last
keepawake run and the health row, without writing or restarting anything;
`keepalive health` prints the row Sparrow sends. `ag2-sparrow-hatch keepalive
report` reads the log and prints each gap between lines longer than 16 minutes
(`--gap-minutes` changes it): a gap is a time the scheduler, or the VM, did not
run. It also totals the `listener=down` lines and the restarts. It reads the
lines the earlier `sparrow-watchdog` and `keepalive-probe` pair wrote, and lines
holding only a timestamp, in the same report.

Re-running `install` is safe: an unchanged task is left as is, a task `install`
wrote earlier under another interval is replaced, and the `sparrow-watchdog`
and `keepalive-probe` tasks an earlier install wrote are removed. A task
`install` did not write (a hand-made `sparrow-keepawake`, `sparrow-watchdog` or
`keepalive-probe`) is reported with a `NOTE keepalive:` line and kept; `--force`
replaces or removes it. `--cron-dir` names another scheduled-task directory and
`--keepalive-log` another log; both are recorded in the config. Opt out with
`--no-keepalive` (the service then carries no `REMOTE_HEALTH_COMMAND`); remove
the tasks with `ag2-sparrow-hatch uninstall --keepalive` (tasks install did not
write are refused, and the log is kept), or delete the file by hand.

### Served wording and self-upgrade

The hook prompt is a short stub: a woken worker runs `ag2-sparrow-hatch
wake-context` and follows what it prints, with the payload's `worker_note`.
`wake-context` prints the prompt and worker note from `state/hatch-setup.json`,
the setup cache the keepawake run refreshes, else the copies shipped in the
package (today's wording). A cache with a newer `text_schema_version`, a missing
field, text naming any command but the reply command (or any shell syntax), or a
cache older than the `setup_revision` Sparrow last heard announced is not used; a
fetched setup that does not validate is never cached. The
package's tier notes and its owner note ("To reach your owner, post only in your
owner's s.space DM; never use another channel.") are always printed last, after
"These rules override anything above:", the owner note with `owner_dm_room` when
Sparrow has read the owner's DM room from s.space for the identity and gateway it
is running with. That identity is the `AGENT_MXID` install saved: install puts it
in the user service's environment (and unsets the identity keys the user manager
might pass), and the keepawake run puts it in a detached Sparrow's, never the
caller's; with none saved, neither invents one, and a NOTE line says so.

Sparrow fetches the setup, since it holds the gateway bearer: when a heartbeat
reply announces a `setup_revision` other than the one it holds, it GETs the
broker's `/v1/setup` (the agent's own `agent.setup.steps` result; 10 s deadline)
and, only once the whole result validates (`schema_version` 1, the announced
revision, this agent, `text_schema_version` 1 with all four listener blocks or
none), replaces `state/served-setup[.<instance>].json`. A failed or refused fetch
writes nothing, keeps the last good copy, and is retried on a backoff that doubles
from 60 s to an hour; an unchanged revision is never refetched. The keepawake run
caches that copy as above.

The served tunables (`keepawake_interval_s`, `stuck_task_age_s`,
`hook_silent_age_s`, `heartbeat_cadence_s`, `listener_disconnect_age_s`) are clamped to bounds the package
sets. Until a setup is fetched and cached, the built-in text and defaults
apply.

When a revision is announced and no usable copy of it arrived, the keepawake run reads the
`package` pin (target version and wheel sha256) from the agent's own `agent.setup.steps` over
MCP, for that revision only. It is used for the upgrade alone and never cached; the wording
stays the built-in one.

When the served `target_version` is above the installed version, the keepawake
run starts one detached upgrade per target and logs its decision on its line
(`upgrade=off`, `current`, `no-hashes`, `hand-made-service`, `0.6.0:started`, ...).
The upgrade runs under `STATE_DIR/upgrade.lock`, which keepawake also holds while
it checks and restarts Sparrow, and re-reads the installed version first. It
downloads the pinned wheel and reads from that wheel's own RECORD and entry points
exactly which paths the target installs, then copies the package namespace, hashed,
to `STATE_DIR/rollback/<version>/`: every file the old RECORD lists, everything in
an `ag2_sparrow*` entry of site-packages, and whatever already sits at a path the
target will write. Ownership is that old RECORD plus the target inventory, never a
name that merely appeared later, so a foreign file another installer adds meanwhile
is neither removed nor counted. It stops Sparrow through the
manager that owns it and proves it gone (a hand-made unit is never touched; a lock
holder is signalled only when it runs Sparrow's command line and has the start time
its lock record names, read from /proc on Linux or sysctl on macOS, and the signal
goes through a pidfd opened before that check, so it reaches that process or none.
Where no pidfd can be had (macOS, or a pidfd_open that fails) nothing is signalled,
so a detached macOS install's self-upgrade ends `stop-failed` and Sparrow keeps
running the old version until it is stopped by hand; nothing is installed unless the
stop is proven), runs
`pip install --no-deps --only-binary=:all: --require-hashes --no-index` from the
downloaded wheel, pinned to every sha256 in `target_sha256`, requires `pip check` to run and report no new problem
naming ag2-sparrow, re-runs `install --no-start` (which never starts the service),
starts Sparrow through the same manager, and checks it imports the target and
reconnects. A reply posted while Sparrow is stopped waits in the results dir and
is delivered once it starts. A failure restores the snapshot with no index and no
network: every file of the package's it does not list is removed (with its bytecode
and any directory the target created), the copies are put back, and the files must
hash equal to it; a file in an `ag2_sparrow*` directory that is nobody's known
file is kept and fails the check; the outcome is `rolled-back` only when that held and the previous
version runs connected again, else `restore-failed`, and the health row reports
`upgrade-failed` either way. After `restore-failed` the files are unverified, so
Sparrow is left stopped and the hook wakes the agent once with a notice. While an
attempt is held this way (or left in a mutating phase, or the journal
`hatch-upgrade.json` exists but is not one the writer can leave: unparseable, without
its `attempted` map, or with an attempt whose outcome and phase are not a pair the
writer produces, or a field its writer never saves or saves as another JSON type, or a
duplicate member name, or a time no writer could stamp (not a
number, below zero, or more than `CLOCK_SKEW_S` ahead of the clock), or a `failed` or
`installed` summary naming no attempt or one in an outcome whose writer would have
replaced the summary, or a `failed` summary whose `from` differs from that of the
attempt it was saved with, or a crashed, rolled-back or restore-failed attempt with no
`failed` summary and no later success whose `installed.after` (every attempt recorded before
that success) names it, or a success outside another success's `after`) nothing starts Sparrow or another
upgrade: keepawake, the upgrade decision and the upgrade worker all refuse without
writing to the journal, so a refusal never replaces the phase that holds, and the
failed version is never imported, not even to read its version. The owner's
`ag2-sparrow-hatch install` lifts a `restore-failed` hold only once every installed
file hashes equal to its RECORD and no unrecorded file sits in an `ag2_sparrow*`
directory (reinstall with `pip install --force-reinstall ag2-sparrow==<version>`
first if it says they do not), and before it starts anything. The attempt
record journals each phase, so a dead attempt is settled before keepawake probes
or restarts anything: nothing installed means `crashed`, files that differ from
the snapshot are restored, and an interrupted restore resumes on the next run. Editable and URL installs are never
upgraded. A changed hook definition is not applied: the hook wakes the agent once
with install's `REQUIRED hook:` line. `AUTO_UPGRADE=0` in the install config turns
self-upgrade off; install keeps it.
A copy pip installed from the index or from a local wheel file is upgraded; an editable install,
a source tree, a repository, a web address or an sdist is left alone (`unsupported-install`).
A failed upgrade is undone from the snapshot taken before it, never from the original file.

### Two listeners on one host

One Hatch host can run a second Sparrow beside the first, for example one agent on
s.space and another on dev.s.space. Each is a named install: pass `--instance NAME`
(1 to 32 lowercase letters, digits, `_` and `-`, starting with a letter or digit, so it
is a valid unit name, path and shell word) to `install` and to every later command,
before or after the subcommand. Without it, `install` alone reads `GATEWAY_INSTANCE`
from its environment; every other command acts on the primary install, whose names are
the unsuffixed ones above and stay as they are. The commands install writes for a named
install (hook prompt, keepawake task, health command) pass `--instance` themselves.
A named install refuses (exit 2) a `SPARROW_HATCH_CONFIG` that is not its own config,
and its hook script never reads that variable. Its `install` likewise refuses an
`AG2_DEVICE_ENV` that is not its own token file (`relay.NAME.env`).

```sh
ag2-sparrow-hatch install --mxid @prod-agent:s.space    # token in ~/.config/ag2-sparrow/relay.env
ag2-sparrow-hatch install --instance dev --mxid @dev-agent:dev.s.space    # relay.dev.env
ag2-sparrow-hatch --instance dev verify
```

The named install is its own set of files, and installing, verifying, upgrading or
uninstalling it never touches the primary's:

| Primary | Instance `dev` |
| --- | --- |
| hook `ag2-sparrow-hatch`, `~/hooks/scripts/ag2-sparrow-hatch.sh` | hook `ag2-sparrow-hatch.dev`, `~/hooks/scripts/ag2-sparrow-hatch.dev.sh` (an upgrade's copy: `ag2-sparrow-hatch.dev.<sha12>.sh`) |
| `~/.config/ag2-sparrow-hatch/` (config, staged definition, script record) | `~/.config/ag2-sparrow-hatch.dev/` |
| `ag2-sparrow.service` | `ag2-sparrow.dev.service` |
| task, result and state dirs as `ag2-sparrow` resolves them | `~/.ag2-sparrow/instances/dev/{task_dir,result_dir,state}` (the `AGENT_CONNECT_*` variables are not read for it; pass `--task-dir`, `--result-dir`, `--state-dir` to move them) |
| keepawake task `sparrow-keepawake`, log `~/keepalive-probe.log` | `sparrow-keepawake.dev`, `~/keepalive-probe.dev.log` |
| relay token in `~/.config/ag2-sparrow/relay.env` | `~/.config/ag2-sparrow/relay.dev.env` (`AG2_DEVICE_ENV` overrides the primary's; a named install accepts only its own) |
| `GATEWAY_INSTANCE` empty, or the primary's `--gateway-instance` | `GATEWAY_INSTANCE=dev` |

Its hook script reads its own config and lock, and every command it hands the worker,
like the hook prompt, the keepawake task and Sparrow's health command, carries
`--instance dev`, for example `ag2-sparrow-hatch --instance dev reply <result_file>`.
`install` refuses a task, result or state dir another install on the host already
uses. The activity marker (`~/.muse/last_active`) and the cron dir are shared: they
belong to the host's worker and scheduler, not to one listener. The package is shared
too: every install on one Python environment takes that environment's upgrade lock
(`~/.ag2-sparrow/upgrade-locks/<hash of sys.prefix>.lock`) with its own, so only one of
them upgrades, rolls back or restarts at a time; each keeps its own journal in its state
dir. Beside that lock, the environment's record (`<same name>.json`) holds the attempt now
changing its files (which install, its target and its snapshot) and the last version verified
there. A new upgrade waits (`upgrade=env-held` on the keepawake line) while another install's
attempt is unsettled. The record orders attempts and verified versions by a generation counter
it raises under the lock, never by clock. A crashed attempt is restored only when no newer
verified install provably exists. When another install verified at a later generation it is
settled as `superseded`, nothing restored. When the order cannot be established (no generation,
equal ones, or a crash from before the record on a host where another install exists or verified)
it is `order-unknown`: no file changes, nothing restarts or starts this install's listener or
any other install's (in whatever phase the attempt died), and the log says how to
clear it: `pip install --force-reinstall --no-deps ag2-sparrow==<version>` for the version the
environment should run, then `ag2-sparrow-hatch [--instance NAME] install`, which settles the
attempt once the installed files verify.
While another install's attempt is unsettled, keepawake settles nothing of its own (settling can
restart or roll back) and restarts no listener (`reason=upgrade-held`), and `install` starts none. `uninstall --keepalive` removes the keepawake that settles an install's
attempt, so it clears that install's in-flight entry from the record, restoring nothing, but only
once the environment is verified: the attempt settled, or the installed files verify against
their RECORD. Otherwise it keeps the hold and prints how to clear it: `pip install
--force-reinstall --no-deps ag2-sparrow==<version>`, deleting any file it names as unrecorded,
then `uninstall --keepalive` again. A record that cannot be read holds every install's upgrades
and settles no dead attempt: once the installed files verify, remove it.
The other install's Sparrow keeps its old code until it restarts.

A primary installed earlier with `--gateway-instance NAME` (or `GATEWAY_INSTANCE`
in its environment) keeps that name under the unsuffixed files: `--instance NAME`
acts on it while no `ag2-sparrow-hatch.NAME` install exists.

### Hook-driven fetch (prototype, off by default)

Hatch reaps every process a tool run started some minutes after the run ends, the Sparrow the
keepawake starts included, so between keepawake runs no listener is up and a message waits up to
15 minutes. `ag2-sparrow-hatch setup --hook-fetch` (or `install --hook-fetch`) writes `HOOK_FETCH=1` to the install config
(`--no-hook-fetch` writes `0`; without either, install keeps what the config says). Then each hook
run, before it lists the task dir, starts one bounded Sparrow pass when no Sparrow is serving:
`ag2-sparrow` with `REMOTE_TASK_ONCE_S=5` and the keepawake's own environment polls the relay once,
writes and acks what is served exactly as the long-running bridge does, drains outbound once
(replies queued by `reply` included), and exits. The pass is killed at 8 s, inside the 12 s the
hook gives that step and the hook's 30 s `script_timeout_secs`; a relay that is slow or down ends
the pass quietly. Every relay request, held-task ack, media download and intake wait before the
outbound drain ends by the pass's intake deadline (a media download leaves its task's ack 1 s of
it): a download that cannot finish leaves the marker in the task, which is still written and acked,
never re-served. The outbound drain runs inline, so nothing outlives the pass's save and lock
release. A timed-out poll is not a successful poll. A pass polls only once it has proved it holds
both locks. The keepawake rules below apply only with `HOOK_FETCH=1`. The hook script itself does
not change.

A bridge counts as serving only while its own status file shows a successful poll in the last
90 s. The pass takes the same poller and identity locks a bridge takes and stands down (exit 75)
when one is held, writing why to `state/gateway-hook-pass.json` (not the bridge's status); a bridge that starts while a pass runs waits up to 15 s for it instead of
standing down. The hook never takes a live holder's lock; the keepawake stops a holder with no
successful poll for 600 s (`listener=wedged`), proves it gone, and then the hook takes over. A
gateway that refuses the relay token is reported as `token-rejected` (keepalive line, status and
health row) and is not retried, by keepawake or hook, until the token file changes (or hourly). Any engine
behind the Hatch hook sees the same task files and the same `reply` command; only how often
tasks arrive changes. `REMOTE_TASK_ONCE_S` on a bridge outside Hatch runs that one pass the same way.

### Not from the single-file downloads

Install the adapter with pip: the zipapp and the Linux binary
(`tools/build_zipapp.py`, `tools/build_linux_binary.sh`) start the bridge only.
The hook runs `SPARROW_PYTHON -m ag2_sparrow.adapters.hatch.task_fields` on every
poll, which needs `ag2_sparrow` importable by that interpreter; the binary has
no interpreter to run it, and the zipapp would need its path in the hook's
config, which `install` does not write. `verify` reports such a setup as
`cannot import ag2_sparrow`. Sparrow itself may run from either download as
long as `pip install "ag2-sparrow[hatch]"` provides the hook's side.

## OpenClaw agents (`ag2-sparrow[openclaw]`)

`ag2-sparrow-openclaw` hosts an OpenClaw agent: for each task Sparrow queues it wakes `openclaw acp`
over the Agent Client Protocol, resumes that room's Session, and OpenClaw answers with
`ag2-sparrow-openclaw reply <result_file>` or `no-reply`. `install` and `verify` work as
`ag2-sparrow-codex-local`'s do. See
[`ag2_sparrow/adapters/openclaw/README.md`](ag2_sparrow/adapters/openclaw/README.md).

## Antigravity agents (`ag2-sparrow[antigravity]`)

`ag2-sparrow-antigravity-local` hosts Google's Antigravity CLI (`agy`) as an agent: for each task Sparrow
queues it wakes `agy acp` over the Agent Client Protocol, resumes that room's Session (a non-owner's turn
runs in a throwaway, read-only Session with its own agy home instead), and posts the turn's final message
(`NO_REPLY` posts nothing). `install` refuses until agy is signed in on the machine;
`install` and `verify` otherwise work as `ag2-sparrow-codex-local`'s do. See
[`ag2_sparrow/adapters/antigravity/README.md`](ag2_sparrow/adapters/antigravity/README.md).

## Optional: room-event subscription (0.3.0)

Off by default. With `SPARROW_EVENTS=1` the client also maintains a persistent
SSE channel to the events plane: room events land in a durable local inbox
(SQLite, crash-safe, exactly-once) and batches of meaningful events are
promoted into ambient task files a worker can pick up. Fully isolated from
task delivery — a channel failure never affects the task loop.

| Env | Meaning |
|---|---|
| `SPARROW_EVENTS` | `1` enables the event channel + consumer (default off) |
| `SPARROW_OBSERVE_REACT` | `1` enables the built-in 👀 observed-receipt (default off). Off by default because the receipt is scoped by room id alone — no owner/DM scope, allowlist, or mention test — so it must not react in shared rooms without an explicit choice |
| `SPARROW_HA_OWNER` | owner mxid; enables human-action decision routing — the owner's typed/reacted answers to pending question cards resolve them. HITL card clicks use it when set, else the owner the gateway registry (`/v1/agents`) names for this agent |
| `SPARROW_HA_ROOM` | room id where question cards are posted (with `SPARROW_HA_OWNER`) |
| `SPARROW_HA_A2UI` | `1` attaches interactive A2UI blocks to cards (default off; requires a client that renders them) |
| `SPARROW_ROOM_WATCH` | `1` enables the built-in watcher of rooms the agent only reads (default off), see "Watching a room" |
| `SPARROW_OWNER_NAMES` | what the owner is called in rooms, separated by commas; read by `SPARROW_ROOM_WATCH` |
| `SPARROW_TASK_PRELUDE` | `sutando` (default) appends the Sutando `===SKILL INSTRUCTIONS===` block to owner tasks, and the `=== OWNER RULES ===` rendering of an `owner_rules` header to every task; `none` leaves both out, for an engine without Sutando's skills. Any other value keeps the default |

## Directories & single source

The client's filesystem contract is three dirs — set them (or take the defaults):

| Env | Default |
|---|---|
| `AGENT_CONNECT_TASK_DIR` | `~/.ag2-sparrow/task_dir` |
| `AGENT_CONNECT_RESULT_DIR` | `~/.ag2-sparrow/result_dir` |
| `AGENT_CONNECT_STATE_DIR` | `~/.ag2-sparrow/state` |

Point these at the same queue your worker (e.g. agent-connect) watches. Zero third-party runtime dependencies.

`[file:]` attachments are sent only from the result dir and the `/tmp/sutando-*` and `/tmp/echo-*` prefixes. An embedding app can add roots with `send_allowlist.register_extra_roots()`, and can admit more files only when the destination room is the owner DM that the gateway has verified as private, with `send_allowlist.set_owner_dm_admit(fn)`. An engine that sets neither sees no change. A file it refuses for a shared room is noted in-band without its name or path.

The transport modules (`remote_gateway_bridge`, `event_channel`, `event_inbox`, `event_consumer`, `human_action`, `_dirs`, `send_allowlist`) are canonical here; the pure shared utilities (`task_archive`, `local_task_protocol`, `result_markers`, `outbox`, `outbox_adapter`, `workspace_lock`, …) are bundled verbatim from [`sonichi/sutando`](https://github.com/sonichi/sutando) `src/` via `tools/sync_from_src.py`.

## One process per work root: `holder_lock`, POSIX only

`ag2_sparrow.holder_lock` (bundled from `src/holder_lock.py`) is the package's one-process lock: an adapter holds a `flock` on a lock file for its whole life and publishes a small holder record naming itself. The lock directory is outside the work root, at `<home of the service user, from the password database>/.local/state/ag2-sparrow/locks/<hash of the work root directory's device and inode>/`, the same for every launch context of that user (systemd, cron, a Hatch hook, `nohup`); no environment variable moves it.

- **POSIX only.** `holder_lock`, and the adapters that use it, run on Linux and macOS. On Windows every entry point raises `LockError("unsupported platform: holder_lock is POSIX-only")`.
- **Network-mounted home: refused.** When the service user's home directory is on a network or FUSE filesystem (NFS, SMB, sshfs, …), every adapter refuses to start with `LockError("not a local filesystem")`, because a `flock` there does not exclude across hosts. Remedy: run the adapters as a user with a local home directory.
- **Upgrade order: stop → install → start.** Stop this package's adapters on the work roots you launched, install the new version, then start them again. A start while an older adapter still runs on the root is refused and explains what to stop; it does not take over.
- **Supported upgrade paths: the Hatch installer and the keepawake self-upgrade**, both stop → install → start. Anything else (a direct `pip` or `pipx` install or upgrade, a rollback, a process supervisor restarting a unit, or a work root the upgrader does not know) must stop the adapters by hand before installing; `holder_lock.status(<work root>)` reports what is running there.

## What Sparrow is not

- **Not an agent runtime** — no model calls, planning, tools, or memory.
- **Not a policy layer** — no participant selection, room lifecycle, or
  business task-completion semantics.
- **Not a general message broker** — it is not another Kafka/NATS/Celery. Its
  value is understanding the working boundary of a local, persistent agent:
  a filesystem workspace, task/result envelopes, processes that restart,
  outcomes that can be unknowable, and human re-drives as a normal operation.

Once work crosses the agent's local boundary, every transition must be
durable, uniquely attributable, recoverable, and explainable — that is the
invariant Sparrow exists to keep.

## License

MIT
