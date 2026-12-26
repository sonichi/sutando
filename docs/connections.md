# Connections: one install, several homeservers

A **connection** is one gateway this install's agent is enrolled at, served by one
remote-gateway bridge instance. The directory of connections lives at
`<workspace>/state/connections.json`, and `src/connections.py` is its only writer:
the CLI (`scripts/connections.py`), the runtime API (`connection.*` methods) and
startup (`src/startup-runtime.sh`) all call that module and never touch the file.

## The model

| Field | Meaning |
|---|---|
| `server` | The homeserver the connection belongs to (`s.space`), never the gateway hostname (`chat.s.space` and `matrix.s.space` are endpoints of that server). |
| `instance` | The bridge instance slug (`s-space`): `GATEWAY_INSTANCE`, the suffix on `state/gateway-status.<instance>.json`, the `task-<instance>~<broker-id>` id prefix, the `channels/<instance>-ag2space/` config dir. `""` only for the legacy unsuffixed bridge imported from `REMOTE_TASK_TOKEN`. |
| `gateway_url` | Stored exactly as the relay issued it inside the `url|secret` token. Never rewritten: an endpoint rename never touches stored rows. |
| `token_ref` | The vault key the secret lives under (`AG2_REMOTE_TOKEN_<INST>`; `REMOTE_TASK_TOKEN` for the legacy row). The secret itself is never in this file. |
| `primary` | At most one row. Proactive nudges and the owner-DM defaults stay with the primary; every other bridge launches with `REMOTE_PROACTIVE_ROOM` set empty, whatever the parent environment holds. |
| `added_by` | `login`, `owner`, `ui` or `env`. |
| `added_at` | ISO 8601 UTC. |
| `verified` | Whether the server came from the gateway's own answer (below) rather than from the gateway hostname. |
| `server_source` | Where `server` came from: `identity` (the DotSpace the resolver registers for the gateway host, confirmed by the gateway's own agent listing), `resolver` (the registered DotSpace alone), or `gateway` (the host itself, provisional). |
| `agent_mxid` | The agent's identity at that server, when the gateway named it. |
| `agent_display_name`, `agent_avatar_url`, `owner_mxid` | Optional, from the same listing entry as `agent_mxid` and only on a verified preview: the entry's `display_name`, its `avatar_url` (stored only as an `mxc://` URI) and its `owner` mxid. Absent until the gateway sends them; never a secret. The list spells every one of them out, `null` when unknown. |
| `disabled` | `true` after `disconnect`: the bridge is stopped and the launch plan skips the row, token and launch record kept, until `reconnect` or `update_token` clears it. Written only over a stopped bridge (below). Absent on older rows, which load as enabled. |
| `parked` | `true` after `park`, `park_legacy` or `promote(park=True)`: its bridge is stopped and nothing launches it, the legacy row included (its launchers skip it and the bridge stands down on it), while the row, its vault key and its launch record stay. Written only over a stopped bridge. `unpark`, or a `promote` back, clears it. Absent means not parked. |
| `launch_keys` | Optional: `AG2_REMOTE_TOKEN_<INST>` names a host wrote for this same server after the row existed (`import-env` records them instead of adding a second row). A host's launcher runs such a key as `<inst>` lowercased, so those are the row's alias instances: the plan never launches them, `start`/`launch` report a bridge already up under one (`lease: alias_running`) instead of spawning beside it, `running` counts it, and `disconnect`, `remove`, `reconnect` and `update_token` stop it with the row's own bridge. |

An explicit `instance` must be a slug of `[A-Za-z0-9_-]{1,32}` and not one of the HTTP
resource's fixed names (`known-servers`, `token`, `legacy`): a row so named could never be addressed
there, so `add` refuses it (400, CLI exit 1) and nothing is written.

Beside the rows, the record may carry `legacy_parked: true`: `park`, `park_legacy` or `promote(park=True)` stopped a legacy
unsuffixed bridge that has no row of its own (its `REMOTE_TASK_TOKEN` names a server a named row
already covers, so `import-env` gave it none), or an add re-adopted the legacy row's server into
a named row (below). `legacy_parked` reads it like a parked legacy row, and `unpark ''` clears it.
It may also carry `relaunch_pending: {"<instance>": <pid>}`: the bridge that was running when an
import made that row primary. While that same pid holds the row's lease the row lists
`relaunch_needed: true`; a restarted bridge ends it.

### Refusals by code

Every refusal that comes from a row's or a code's state is a `connections.Refusal` whose
`CODE` each surface returns as is: HTTP **409** `{"error": "<code>"}`, runtime API
**CONFLICT** with the module's message, CLI exit 1 with `connections: <code>: ...` on
stderr. Nothing is written when one is raised, except `token_restore_failed` and `token_state_unknown`,
which say what reading the vault back found.

| Code | Raised by | Meaning |
|---|---|---|
| `primary_cannot_disconnect` | `disconnect` | The row is primary; make another row primary first. |
| `disabled_cannot_be_primary` | `set_primary`, `promote` | The row is disconnected; a disabled primary never launches, so no bridge would carry the proactive room. Reconnect it first. |
| `parked_cannot_be_primary` | `set_primary` | The row is parked and would not launch. `promote` it (which un-parks it and starts its bridge), or `unpark` it first. |
| `primary_cannot_park` | `park` | The row is the primary; its bridge carries the proactive room. Promote another connection first. Nothing changed. |
| `no_primary` | `park_legacy` | No row is primary, so there is no lane to keep. Promote one first. Nothing changed. |
| `legacy_bridge_not_running` | `promote` | The target is the legacy row and its bridge is not running; the engine never launches that bridge, so `unpark` it, start it (`bash src/startup.sh`, or let the launchd job resume it), then promote. Nothing changed. |
| `new_primary_not_started` | `promote` | The new row's bridge did not start (the message names the launch `reason`). The old primary was never stopped; the primary flag and a `parked` flag the call cleared are restored. |
| `promote_conflict` | `promote` | Another writer moved the primary, or removed or parked the row this promote was to park, while the new bridge was connecting. That change stands: the bridge this call started is stopped, a `parked` flag it cleared is restored, and nothing was parked or stopped. Re-read the list and retry if still wanted. |
| `new_primary_not_connected` | `promote` | The new row's bridge started but its own status never showed a gateway poll within `CONNECT_TIMEOUT_S` (`reason: timeout`), showed its token rejected (`auth_rejected`), or the bridge exited (`exited`). Rolled back: that bridge is stopped, the primary and `parked` flags are restored, a secondary bridge the call stopped to relaunch is started again, and the old primary's bridge was never touched. |
| `legacy_row_unmanaged` | `disconnect`, `update_token` | The legacy unsuffixed row (`instance: ""`) is launched from `REMOTE_TASK_TOKEN` in the environment, not from this directory; change that variable instead, or paste a fresh code through `add`, which re-adopts the server into a named row. |
| `legacy_primary_in_use` | `add` | A fresh code for the legacy row's server arrived while the legacy bridge runs as the primary (the legacy row is primary, or no row is). Getting the code already rotated its credential, but it is not adopted underneath the bridge carrying the proactive room: promote another connection first, then paste the code again. Nothing changed. |
| `bridge_still_running` | `disconnect`, `remove`, `reconnect`, `update_token`, `promote`, `park`, `park_legacy`, `add` (re-adopt) | The bridge still held its lease past the stop deadline, released it but was still running at the deadline, or refused the signal; the message names the pid. Nothing changed: the row stays (never marked `disabled` over a live process), `remove` keeps the row, launch record, status file and vault key, `reconnect` spawns no second bridge, and `update_token` writes nothing and says the bridge was not confirmed stopped and may still be running on the old code. `promote` rolls back: the old primary stays primary and unparked, a bridge the call started for the new row is stopped and a `parked` flag it cleared is restored (left cleared when that bridge will not stop either). Retrying is safe. |
| `bridge_lease_indeterminate` | `disconnect`, `remove`, `reconnect`, `update_token`, `set_primary`, `promote` | The bridge's lease file exists but does not prove which process holds it (unreadable or malformed, written for another role, workspace or schema such as a copied lease, another host's, no recorded start time, or a start time that cannot be checked); the message names which. Nothing is signalled or written. Restart that bridge (`bash src/restart.sh`) so it writes a current lease. |
| `legacy_primary_running` | `set_primary` | The legacy unsuffixed bridge holds its lease, whatever the record's primary (legacy, none, or a named row). It settles the proactive room once, right after taking its lease, so it may carry it and would keep it. Stop it (`bash src/restart.sh --stop-only`), make the new row primary, then start again (`bash src/startup.sh`). |
| `token_source_shadowed` | `update_token` | The row's `token_ref` (`AG2_REMOTE_TOKEN_<INST>`) is set in the environment, which the bridge reads before the vault; the new secret would be stored and never used. Unset the variable (or let `import-env` own that row) and retry. |
| `token_server_mismatch` | `update_token` | The code previews as another server, or as a server another row already holds. |
| `token_agent_mismatch` | `update_token` | The row names an agent and the code's gateway names another; that agent is its own connection. |
| `token_unverified` | `update_token` | The row names an agent and the preview did not confirm it (gateway unreachable, an error, a listing naming none or several); the code is not shown to be this connection's. |
| `token_rejected` | `add`, `update_token` | The gateway answered 401/403 on the preview. |
| `vault_unreadable` | `update_token` | The vault could not say whether it holds the row's current secret (a read error, not a miss). Refused before the stop and the write, because a rollback to "absent" would delete a working code. |
| `token_restore_failed` | `update_token` | Not a clean refusal: a write after the vault write began failed, and so did putting the previous secret back. The message names both failures; read back, the vault holds the **new** code while the row is unchanged. The bridge is not relaunched. |
| `token_state_unknown` | `update_token` | Not a clean refusal: a write after the vault write began failed and reading the key back could not establish which secret it holds (the read failed, or it showed another writer's value, which is left in place). The message claims neither code and carries no secret; the bridge is not relaunched on a guess. Run `update-token` again with the code you want. |
| `vault_key_in_use` | `add` | The vault already holds a secret under the new row's key and no row owns it. |

The record is validated on every read (schema, bounds, one primary, unique instance /
token_ref / server) and published atomically under a lock file beside it, so a reader
never sees a half-written or forged row.

### Two policies, kept apart

The connections list is the install's **instance directory**: it decides which
bridges startup launches and where each one's state lives. It is *not* an
authorization list. Adding a connection never widens the Sutando Cloud bearer
allowlist, never reads or writes `state/auth/` or anything `cloud_auth` reads, and
grants the new gateway nothing beyond what its own token already carries.
`tests/connections-no-cloud-trust.test.py` pins that.

## Adding: preview, then confirm

Adding is two-step and does not care where the code came from (pasted into the UI,
typed at the CLI, handed over by a browser flow, present in the environment):

1. **Preview.** `preview_connection(token)` first checks the gateway URL and host: the
   URL must be `https`, and the host a multi-label server name under none of the reserved
   suffixes (`.localhost .local .internal .test .example .invalid .onion .home.arpa`),
   never an IP literal or a single label (the resolver's own `is_server_name` and
   never-fetched rules). It then resolves the name **once** and refuses it if any answer
   is loopback, private, link-local, multicast, reserved, unspecified or an IPv4-mapped
   form of those. Any of these is `invalid_gateway` before a single packet, so a token
   cannot aim the probe at the operator's own machine or network; a name that does not
   resolve is `unreachable (resolution)`, also unprobed. The probe itself is **pinned**
   to the vetted address (TCP to that IP, SNI and `Host` carrying the original name), so
   a DNS re-answer between the check and the connect cannot swap the target. It then
   asks the DotSpace resolver which server the host is registered for
   (`dotspace_for(gateway_host)`, source config or well-known) and runs the bridge's own
   authenticated probe (`GET /v1/agents` under the token's bearer, following no redirect).
   The same guard runs on confirm (which previews again server-side) and on `reconnect`'s
   identity learn. **A listing can confirm an identity, never establish one:**
   `verified: true` (`server_source: identity`) only when the gateway names exactly one
   agent whose server is the registered server. A registered host whose listing disagrees
   or is missing stays `resolver`; an unregistered host is the server itself (`gateway`)
   whatever the listing claims. `error` names a refusal: `auth_rejected` (401/403),
   `not_a_gateway` (404), `http_<code>`, or `unreachable (...)`. Nothing is saved.
2. **Confirm.** `add_connection(token, expected_server=<what the preview showed>)`
   runs the preview again and saves only if the identity still matches; a changed
   answer is a `ConnectionMismatch` (the runtime API answers `CONFLICT`, HTTP 409
   `mismatch`, the CLI exits 1). A token the gateway rejected on the probe is never
   stored (`TokenRejected`, 409 `token_rejected`); an unreachable gateway is stored as
   a pending, unverified row. The secret goes to the vault under `token_ref` first; a
   vault key that already holds a secret no row owns is never overwritten
   (`VaultKeyInUse`, 409 `vault_key_in_use`), and if the vault refuses, the add fails
   closed and nothing is written.

Adding through the HTTP route or the runtime API **starts the row's bridge at once**
(`start_added`, which calls `start`: `launch` unless a process already holds the lease), so a
saved connection never waits for the next restart; the response carries that `launch`
record, and a start that fails leaves the row `failed` with its `reason`. A disabled row is
not started (`reconnect` is the verb), nor the legacy row. Before saving, an add imports any
`AG2_REMOTE_TOKEN_<INST>` launch key (environment or s.space channel env file) that no row holds
yet, under the instance its own launcher runs it as; a token for one of those servers adopts that row
(`created: false`) rather than saving a second row whose bridge would hold another lease. `start`'s
check for a running bridge is advisory; the bridge lease is what keeps one holder. The CLI `add` saves only; `start`
runs the same unit. Adding is **idempotent per connection** and starts no second bridge (the
bridge's singleton lock is the backstop, not the policy). A row whose server the registry or an
identity vouches for (`resolver`/`identity`) matches a token for the same server, so one
registered homeserver's endpoints (`chat.` and `matrix.`) are one connection. A
provisional (`gateway`) row matches only a token for its own gateway host, so it can
never stand in for a real connection elsewhere: a gateway at another host claiming
someone else's identity gets its own provisional row and the real token is still stored.
A verified preview, or a `reconnect` that learns the identity, **re-keys** a provisional
row to the identity's server in place: one row, one bridge, the instance slug and vault
key unchanged. A row keyed by identity is never demoted.

### Re-adopting the legacy row's server

The legacy row (`instance: ""`) runs on `REMOTE_TASK_TOKEN` from the environment, and getting a
new code from the portal rotates that credential. So a **verified** code that matches the legacy
row (by server, as above) and is not the secret that row already holds (its vault key, the
environment or the channel env file) is not "already connected": `add` adopts it. Under one hold of
the record lock it stores the secret under the new row's `token_ref`
(`AG2_REMOTE_TOKEN_<INST>`, default instance from the server, e.g. `ag2-space`), stops a running
legacy bridge, drops the legacy row, records `REMOTE_TASK_TOKEN` in `removed_env` and sets the
record's `legacy_parked`, the same state `promote` leaves for a legacy bridge a named row covers.
The launchd wrapper and the bare launch then stand the legacy bridge down, `import-env` never brings
the row back, and the new row is matched for that server from then on. The result is `created: true`
(201), and the HTTP and runtime adds start the new bridge as for any added row. It is a secondary
unless the install has no primary left (a stopped legacy primary hands it over); `promote` or
`set_primary` moves the primary. A code for another agent than the one the legacy row learned
is refused (`token_agent_mismatch`, as `update_token` refuses it), a legacy bridge that runs as the
primary is refused (`legacy_primary_in_use`), and a bridge that will not stop (`bridge_still_running`) takes the
new secret back out; either way nothing changed. An unverified preview, or the code the legacy
row already runs on, answers the legacy row with `created: false` as before.

A client gates its "Reconnect with a code" action on `legacy_readopt` in the list's
`capabilities` (`connections.CAPABILITIES`); an engine without this answers no such field.

A saved row is primary only when the install has no primary yet. `import-env` gives the
flag to the `REMOTE_TASK_TOKEN` row (the legacy unsuffixed bridge). A named
`AG2_REMOTE_TOKEN_<INST>` row gets it only when it is then the record's sole row, with no
primary, no unsuffixed row or token, and no legacy bridge configured in the environment (a
token source, `REMOTE_TASK_TOKEN_FILE` included, or `REMOTE_TASK_URL`/`AG2_REMOTE_URL` beside
`AGENT_ID`, the desktop's rule; a relay URL alone is a leftover and counts for nothing): a
desktop signed in only on a secondary homeserver; with two or more rows none is picked. When its bridge already runs (the
flip can happen inside a list read, which never relaunches), the record keeps that bridge's pid
under `relaunch_pending`: until that bridge is replaced, its row lists `relaunch_needed: true`
and the health check warns that it has no proactive room until it restarts. Rows with no primary
are reported: the list answers `no_primary: true` and the health check warns "no primary
connection — choose one in Settings → Connections". A legacy row that is not primary is said in
`list` and the health check; moving the primary back to it is an explicit `promote ''`, never
an import or a sign-in. Removing
the primary leaves none until `set_primary` or the next saved row. Adding **never changes which row is primary** except that the very
first row saved becomes primary. `set_primary(instance)` is the one way to move it,
and moving it is what moves proactive and owner-DM routing **at the next launch**: a bridge
already running keeps the environment it was launched with. A disabled row is refused
(`disabled_cannot_be_primary`). The returned row carries `relaunch_needed: true` when the
new primary's bridge is running (it has no proactive room yet); the panel shows it. The
handoff order is therefore **promote B, reconnect B, then disconnect A**: after the
reconnect B's launch carries `REMOTE_PROACTIVE_ROOM`, and A's next launch does not. Promoting
and disconnecting A straight away would stop the only bridge that had the room.

Unaddressed proactive messages (a `results/proactive-*.txt` naming no room) and the owner's
cards go to the primary row's bridge, under its instance or a launch-key alias, read from the
record on every pass (`connections.owns_unaddressed`, injected as the bridge's
`OWNS_UNADDRESSED`), so a promotion moves them without a relaunch. With no named primary, or an
unreadable record, the legacy unsuffixed bridge owns them. While the primary's bridge is down they
are held, never handed to another lane. A desktop host moves the primary to the lane the owner
signed in on; the other lanes keep running.

### Two lanes, one answer

A message in a room where two of one agent's lanes are members (a federated room, during the
core's move from one homeserver to another) can reach both lanes with the same `event_id`. The
cross-lane guard (`src/lane_dedupe.py`, the bridge's `TASK_INTAKE_GATE`) makes it one task for that
agent. The guard is per agent (`connections.lane_agent_group`: a pool worker's id, or the core's
rows together): a message that reaches the core and a pool worker is a task for each, and each
decides whether the message is for it. A lane whose agent cannot be read claims for itself alone,
so the worst case is a duplicate, never a drop. Among one agent's lanes,
`connections.event_owner_lanes` picks the lane that answers it from facts every lane reads alike:
the one lane whose agent the message names by full mxid or replies to (`reply_to_sender`), else
the primary. Any other lane waits up to `OWNER_WAIT_S` (6 s) for that lane's claim and settles as
a redelivery once it appears; the wait runs after the round's other acks, so it holds none of them. There is no preference (the first lane to see it answers) unless two
enabled rows exist, the owner's bridge runs and its agent is listed in the task's `room_members`,
so a room only one agent is in is answered at once by that agent's lane. A message the owner lane
never receives is answered by the waiting lane after the wait, never dropped.

While the **legacy** bridge (`instance: ""`) runs the order differs. Its launchers (the
launchd wrapper and the bare launch in `startup-runtime.sh`) read `primary` before they spawn
it, and the bridge itself settles the room once, right after it takes its lease: it re-reads
`primary` under the record lock (`connections.legacy_keeps_proactive_room`, injected as the
bridge's `PROACTIVE_ROOM_KEEP`) and drops `REMOTE_PROACTIVE_ROOM` when a named row is primary.
A running legacy bridge never learns about a later promotion, so `set_primary` of any named row
is refused while the legacy bridge holds its lease (`legacy_primary_running`), whatever the
record's primary, before anything is written. Both sides take the record lock, and the bridge
takes its lease before it reads: either the promotion committed first and the bridge drops the
room, or the bridge's lease is already there and the promotion is refused; exactly one bridge
carries the room. An unreadable record keeps the room (the same fail-open as the env-only launch). The handoff is **stop the legacy bridge** (`bash src/restart.sh
--stop-only`), **promote B**, **start again** (`bash src/startup.sh`): the legacy bridge comes
up with `REMOTE_PROACTIVE_ROOM` empty and B's launch carries it.

### Promote: one operation, old primary running

`promote(instance)` is the move a running install makes when the owner adds a homeserver and
wants it primary now, with the old primary's bridge (often the legacy one, on a terminal-run core)
still up. The old bridge keeps running as a secondary: it answers its own homeserver's rooms, and
people still writing to its agent get replies. `promote(instance, park=True)` (CLI `--park`, HTTP
`{"park": true}`) also parks it, as step 4 below. In order:

1. Under the record lock: refuse a disabled row (`disabled_cannot_be_primary`); note the current
   owner of unaddressed messages (the primary row, else the legacy row while its bridge runs);
   clear the row's `parked` flag and make it the only primary, so `launch_env` hands its bridge
   `REMOTE_PROACTIVE_ROOM`.
2. If the row's bridge already runs, it was launched as a secondary without the room: stop it.
   Then `start` it. A failure is `new_primary_not_started`.
3. Wait up to `CONNECT_TIMEOUT_S` (60 s, past the bridge's first long poll) for that bridge's own
   `gateway-status.<instance>.json`, written by its pid, to show `connected: true`: the gateway
   accepted its token. A rejected token, an exit or the deadline is `new_primary_not_connected`.
   Steps 2 and 3 roll back on failure and the old primary's bridge is never touched.
4. Under one hold of the record lock (`park` only): stop the old owner's bridge by the same path `disconnect`
   uses (lease-proven pid, SIGTERM, wait for lease release and exit) and mark that row `parked`;
   a legacy bridge with no row of its own is stopped and recorded as `legacy_parked`. First it
   checks the row is still the primary and the row to park is still there and unparked; if another
   writer changed either during step 3, it is `promote_conflict`. A refused stop or a conflict
   rolls back as the table says. Without `park` this step only confirms the row is still the primary.

`promote('')`, back to the legacy row, needs that bridge running (`legacy_bridge_not_running`:
the engine never launches it) and runs the flip (and, with `park`, step 4) alone. The legacy bridge settled the proactive room
when it started, so when a named row was primary it runs without the room: the answer carries
`relaunch_needed: true`, and restarting it (`bash src/restart.sh`) brings it up with the room.

Ownership never doubles: delivery is claim-based and every bridge reads `owns_unaddressed` from the
record on each pass, so before the flip only the old bridge owns unaddressed messages and cards,
after it only the new one, and until the new bridge polls nobody does (they wait, never lost).
During the connect wait (step 3, `CONNECT_TIMEOUT_S`, 60 s at most) both bridges hold
`REMOTE_PROACTIVE_ROOM` in their environment; only the one `owns_unaddressed` names posts there. The
result is the new row plus `previous` (the parked instance, `""` for the legacy row, `null` when
nothing was parked), `kept` (the old owner left running, `null` when none or parked), `stopped_pid`, `legacy_stopped_pid` (a rowless legacy bridge stopped, else 0),
`launch` (the start record, `null` for the legacy row), `changed` and `relaunch_needed` (the new
primary's bridge runs without the proactive room and needs a restart).
Promoting the current primary is a no-op that only starts its bridge if it is down
(`changed: false`), so a retry after any failure is safe. A promote back to a parked row un-parks
it; with `park` it parks whichever row it takes the primary from.

### Park: explicit, and the cutover

`park(instance)` stops one secondary's bridge (and any held under its alias names) and marks its row
`parked`, under one hold of the record lock; the primary is refused (`primary_cannot_park`), and a
bridge that will not stop leaves the row as it was. `park('')` with no legacy row parks the rowless
legacy bridge (`legacy_parked`). `park_legacy()` is the final cutover's single step: it parks every
lane but the primary's, the rowless legacy bridge included, and refuses with no primary
(`no_primary`). Nothing parks a lane on its own.

A parked **legacy** row needs no change to `REMOTE_TASK_TOKEN`: the engine owns the flag. The
launchd wrapper checks `connections.py legacy-parked` before each launch and, while parked,
launches nothing (no owner alert) but keeps the agent-bridge supervisor running, and resumes by
itself once the row is unparked. The bare launch in `startup-runtime.sh` skips it with a ⊘ line.
The bridge itself asks `connections.legacy_parked` under the record lock right after taking its
lease (injected as the bridge's `STAND_DOWN_GATE`) and exits 75 when parked, so a launch that
raced the promote never polls. An unreadable record parks nothing.

`unpark(instance)` clears the flag. A named row's bridge is started as a secondary (`launch` in the
answer); the legacy row's launchers resume it (the launchd job within its relaunch delay, a bare
install at the next `bash src/startup.sh`). Un-parking never moves the primary and is idempotent.
`reconnect` also clears `parked`.

### Moving a terminal-run core to s.space

A core started from a shell, not the desktop app, is never signed in to s.space for you: it keeps
the ag2.space bridge it started with, and goes silent if ag2.space stops taking writes. The health
check warns (`sspace-migration`) while every row is on ag2.space and none on s.space. Nothing
migrates by itself; from the repo, try the agent's existing secret first:

```
python3 scripts/connections.py move --dry-run
python3 scripts/connections.py move --repo . --logs-dir "$(bash scripts/sutando-config.sh workspace)/logs"
```

s.space's registry started as a copy of ag2.space's, so an agent that neither server has re-coded
since still has the same relay secret on both. `move` swaps only the gateway: it takes the ag2.space
row's secret (the primary, else the legacy row; name another instance to pick it), puts it behind
s.space's registered gateway and asks that gateway who it is. Only when s.space verifies the same
agent localpart does it save the `s-space` row (settling its backlog), promote it (the ag2.space
bridge keeps running as a secondary until you `park-legacy`), re-point the agent MCP descriptor
and, when the worker pool is installed, bind each ag2.space room's s.space twin to the same worker.
The descriptor is the one the core's Claude Code MCP config names (`AG2_MCP_DESCRIPTOR`) inside the
workspace, else `state/ag2-mcp.json`; the desktop app's own descriptor is the app's and never
touched. Its mint and MCP URLs, `relay` and `agent_id` move to s.space, and `env_file` names a
0600 file holding the code, single-quoted. `bearer_digest` stays because the secret is the same.
The old descriptor is kept as `<name>.bak-ag2-space`. A move whose promote failed is resumed by
running `move` again. `--dry-run` checks and writes nothing. The secret
is never printed. Over HTTP the same step is `POST /api/v1/connections/move` (`{"dry_run": true}`
to check; `{"instance": "legacy"}` names the legacy row), answering `{ok, instance, agent_mxid}` or
`{ok: false, reason}`.

A refusal writes nothing and names its reason: `auth_rejected` (either server issued a new code
since the copy), `agent_mismatch` (another agent or owner), `unverified` (a server did not confirm
the agent), `no_token`, `no_successor` or `successor_exists` (another agent's row is already on
s.space). Then fall back to a code:

1. Get a connect code for this agent at s.space's agent portal.
2. `python3 scripts/connections.py add '<code>'` — quote it (the code holds a `|`); it previews the
   server and agent and asks before saving the `s-space` row (a secondary, its bridge not started).
3. `python3 scripts/connections.py promote s-space --repo . --logs-dir "$(bash scripts/sutando-config.sh workspace)/logs"`
   — starts the s.space bridge as primary, waits for it to connect, then stops and parks the
   ag2.space bridge (the legacy one included). A failure rolls back and changes nothing.

To go back: `unpark ''`, let its launcher resume the legacy bridge, then `promote ''`.

## State

`status_for(row)` joins the row with the bridge's own
`state/gateway-status[.<instance>].json` and with the launch record `launch` leaves
under `state/connections-launch/<instance>.json`:

| `state` | When |
|---|---|
| `pending` | Saved; no sidecar yet (bridge not up, or never launched). |
| `connected` | The sidecar says `connected: true`. |
| `disconnected` | The sidecar says `connected: false` for a non-auth reason. |
| `parked` | With `reason: disabled`: the owner disconnected the row; its bridge is stopped and no launcher starts it until `reconnect` (whatever a stale sidecar still says). With `reason: parked`: `park`, `park_legacy` or `promote(park=True)` stopped it; down until `unpark` or a promote back. |
| `failed` | With `reason`: `no_token`, `no_identity` (a named row whose gateway named no agent), `launch_failed`, `lease_timeout`, `exited` (the child ended and no other process holds the lease; `rc` in the launch record), `retained_lease`, `auth_rejected` (the sidecar reports a 401/403 or a pending re-enrol). |

Readers that must not write take the record through the read-only helpers, which never import
from the environment: `read_rows`, `primary_row`, `primary_server` (the install's default server
for `dotspace`, in place of a named one) and `enabled_rows` (neither disabled nor parked). The
health check reads the primary row's sidecar as the gateway's own, skips the lanes of parked and
disabled rows, and names each lane's server; a parked legacy row's `gateway-status.json` is never
read, so it may go stale without a warning. Agent identity (`scripts/sutando-whoami.sh`,
`src/runtime-api/rundir.py`) is the primary row's `agent_mxid` first.

Beside `state`, every row carries `running`: `true` while a process is proven to hold the
row's bridge lease, `false` when none does, `null` when the lease proves nothing
(`bridge_lease_indeterminate`).

Which process runs a bridge is read from the bridge's own lease, `state/locks/gateway-bridge.<instance>.lock`, the JSON record `workspace_lock` writes and heartbeats: `bridge_pid` reads it with `workspace_lock.read_lease` and accepts a pid only when `workspace_lock.lease_process` proves it is the process that wrote the record (this host, same recorded start time), so no unproven pid is ever signalled and a lease that proves nothing is `bridge_lease_indeterminate`, never "no bridge". `read_lease` also binds the record to what was asked: its `role`, `workspace` (compared as real paths) and `schema_version` must be the caller's, so a record copied from another bridge's path never lends that bridge's pid to this one. The writer is generation-aware the same way: acquire, heartbeat, release and retain take a record as their own only when pid, host **and** start time match, and a same-host holder whose pid now runs with another start time is reaped as gone.

The start time is `/proc` on Linux, `sysctl` on macOS and, on Windows, the process creation time from `outbox.process_identity` (the repository's one Windows process-identity primitive), read once per decision and used by the writer and the reader alike (an `UNKNOWN` answer is
indeterminate, never a generation mismatch that reaps a live holder), so disconnect, remove, reconnect and update-token work there too. Freshness is wall-clock seconds in the record: a macOS clock step forward of more than the stale window (90 s) can make a live bridge's lease read as stale, so a successor reaps it; the next heartbeat then fails and the old bridge stops polling.

`disconnect(instance)` stops the one bridge holding that instance's lease (the
same stop `remove_connection` and `reconnect` use) and **then** marks the row `disabled`; the
row, its vault key and its launch record stay, so the owner can come back without a new
token. The stop is SIGTERM, then a wait of `STOP_TIMEOUT_S` until no process holds the lease
(released, or its writer gone) **and** the signalled process has exited, so a status write it
makes after releasing its lease lands before the stop returns; a bridge that still holds it, is
still running past the deadline after releasing it, or refuses the signal is
`bridge_still_running` with its pid, and the row is not touched, so `disabled` never masks a
live sidecar. The launch plan omits a
disabled row, so a core restart leaves it down. The primary cannot be disconnected while it
is primary (`primary_cannot_disconnect`): make another row primary first. The legacy
unsuffixed row cannot be disconnected here at all (`legacy_row_unmanaged`): the legacy
launchers start it from `REMOTE_TASK_TOKEN` and never read the flag. Disconnecting a
disabled row is a no-op. `launch` holds the record lock from the plan read until its child
is proven to hold the lease, by the same check the stop path uses (bound role and workspace,
`lease_process` returning the child's pid, fresh), or has exited, so a disconnect or remove
that starts in between waits and then stops the bridge it started; a bridge never comes up
against a row that already says it is down. A same-pid record with another start time or
from another host is never taken for the child's lease, and the child is polled around the proof,
so one that wrote its lease and then exited (still unreaped) is never held. A child that **exits** is a success
only when another process is proven to hold the lease (`lease: exited`, `holder_pid`: it stood
down to a live duplicate). A child that stood down (rc 75) to a **retained** lease whose writer
has gone is spawned once more when that lease goes stale within the bound, else the launch
fails with `retained_lease`; any other exit fails with `exited` and the child's rc. A child
still without a lease after `LEASE_TIMEOUT_S` is killed and the launch fails (`lease_timeout`).
`reconnect(instance)` clears the flag, stops the bridge if one is
running, learns the identity its token answers to now and launches it again; the other
connections keep running. A plain `launch` of a disabled row is refused by name
("disconnected; reconnect it"). `update_token(instance, token)` is for a code that was
rotated or revoked on the homeserver (Get new token, Revoke) or an agent moved away and
back. It is refused with the vault and the row untouched, in this order: on the legacy row
(`legacy_row_unmanaged`); when the row's `token_ref` is **set in the environment**
(`token_source_shadowed`) — `launch_env` and the bridge's own source order read the variable
before the vault, so a vault write would report success and the relaunch, and every later
restart, would run on the old code; rows that `import-env` created from
`AG2_REMOTE_TOKEN_<INST>` are the usual case, and the owner unsets the variable first (or
lets the import path own that row); for a code the gateway rejected (`token_rejected`); for
another server, or for a server another row already holds (`token_server_mismatch`); and,
while the row names an agent, unless the preview **confirms that same agent**: an unconfirmed
preview (gateway unreachable, an error, a listing naming none or several agents) is
`token_unverified`, another agent `token_agent_mismatch` (a code for another agent is a new
connection, never pasted over this row). A provisional row with no agent keeps its earlier
behaviour and learns the identity. The new row is built and validated **before** any
external effect; only then is the bridge stopped (`bridge_still_running` if it will not) and
the vault written. The row, its `token_ref` and the previous secret are read **inside the
record transaction**, right before the stop and the vault write, with a read that tells a miss
from a failure (`vault_unreadable` on a failure), so a concurrent update that committed, or a
remove and re-add, is never undone by a stale snapshot. Once the vault write has begun, any
failure (the Keychain write landed but the vault manifest did not, or the record write failed)
is reconciled by **reading the key back** while the same hold of the record lock is kept (a writer
that would commit meanwhile waits), compared by digest and never logged.

The vault has **one writer transaction**, `vault_intercept.writer_lock`: two cross-process locks,
re-entrant within the thread that holds them and always taken in this order: `writer.lock` beside the
canonical manifest (`state/secret-vault/`), the only one older versions take, then the Mac user's
`~/.sutando-secret-vault/writer.lock`, because the Keychain is one per user and a workspace is not. An
older version is kept out in its own workspace only, until it is updated. Every vault write runs
inside it, Keychain and manifest alike: `set_vault_key`, `delete_vault_key`, chat interception
(`vault set` in a message) and the secret-vault CLI all reach the same locked writer. **The one
exception** is `src/claude_setup_token.py enroll`: `security` itself asks for that token on the
terminal, and a lock held while a person pastes would block every other writer. (Its `remove` takes
the lock, gives up after 15 s and reads back like every other delete.) Before it stops the bridge, `update_token` probes the lock, waiting at
most 2 s so a chat interception's brief write is absorbed: a lock still held after that refuses the
update with `vault_busy` and the bridge is never stopped. The probe is released before the stop, because a stopping bridge may be finishing its own
vault write. After the stop it takes the lock again (bounded, below) and holds it from the
prior-value snapshot through the new vault write, the record publication and any restore, so no
other vault writer, in this process or another, can land in between. A narrow race remains: a
writer that takes the lock between the probe and the re-take makes the re-take wait for it, with
the bridge already stopped (and relaunched on the unchanged code if that wait runs out). The lock order is
`connections.lock`, then the vault lock; nothing in the vault layer takes `connections.lock`. The
lock is released when its holder raises or exits (a killed holder's lock is dropped by the
kernel), and its file stays empty. A lock that cannot be taken fails the write.
The tradeoff is that vault writes are serialized: every other vault writer waits for the length
of an `update_token` transaction (about 7 s in the live receipt). Both waits are bounded, so a
hung Keychain prompt cannot block every vault writer on the host: a writer that cannot take the
lock within `_WRITER_LOCK_WAIT_S` fails with `vault_busy` and writes nothing, and a `security`
store or delete that gives no answer within 15 s is killed. The key is read back (5 s) after
**every** store or delete, whatever `security` answered: neither a failed exit nor exit 0 counts as
proof. So the manifest follows what the Keychain holds: a write that took effect is kept (a store
registered, a delete dropped) and succeeds; one that did not fails with `vault_not_written`
(`vault_keychain_timeout` when `security` gave no answer),
nothing changed; a read-back that fails is `vault_keychain_state_unknown`, the manifest
unchanged (a delete's entry is kept, so no secret is stranded; an `add` that saw it also deletes
the key it may have stored). The lock is released either way. `_WRITER_LOCK_WAIT_S` (95 s) is
derived from those bounds to exceed the longest legitimate hold, an `update_token` that stores,
fails and restores: two stores (each a write, its read-back and a read of the fingerprint key), that
key made once, plus three reads (85 s), plus 10 s margin.
The bridge stop is outside the lock, so it does not count. Through `connections` both surface as `vault_unavailable` (HTTP 503), the
message naming the code; only a leading `vault_*` code is passed through from the vault's error,
never its free text, so no Keychain output or secret reaches the message. A `security` write holds a copy of the lock: when
its writer is killed, the lock is freed only once that write has ended, so nothing lands after the next
writer's save. While such a write waits on a Keychain prompt, other writers get `vault_busy`.
`update_token` first makes sure that the current secret could be written back; one saved by an older
version can be too long for that, and is refused before the bridge is stopped.

**Replacing one save.** Each save writes a random `save_id` into its index entry (`vault_save_id(name)`
reads it; an entry from an older version has none) and a fingerprint of the value: an HMAC bound to that
name and id, whose key is a Keychain item of its own (account `sutando-vault-index`), so the index alone
helps nobody guess a value. `replace_if(name, expected_id, new_value)` replaces only while the entry has
that id **and** the Keychain still holds what that save wrote, in one hold of the lock; otherwise it fails
with `vault_changed` and writes nothing. An entry with no id or no fingerprint is refused until it is saved
again. `set_vault_key` still replaces whatever is there; its result's `overtook` (and the chat and CLI
replies) say when another write of the key in this workspace landed while it waited.

**Requests with an id** (`src/vault_saves.py`; `current`, `set`, `remove` and `check` of
`skills/secret-vault/secret-vault.py`) let a caller that lost an answer ask how its save or removal came out,
and write only while the name still is as the caller saw it. They hold the same writer lock. What they must
remember is in `state/secret-vault/saves.json`, beside the index and never in it: requests not settled yet,
marks for what the index does not describe, and closed request ids (kept for a day). None of it is a value.

**A locked keychain** is asked about before every write (`src/keychain_status.py`), without waiting and without a
dialog: `security` would only wait there. Such a write is `vault_keychain_locked`, a kind of not written; the
requests with an id answer `locked`. A status that cannot be read counts as not locked.

**The value travels on stdin**, as one `security -i` line (`src/keychain_stdin.py`), never as an argument.
That line holds 4,000 bytes: about 3.9 KB of printable ASCII, or about 1.9 KB of anything with a newline,
tab or non-ASCII character, which goes as hex. A longer value is refused with `vault_value_refused` and its
sizes; there is no fallback to an argument. Such a value **reads back as hex**, not as typed: that is
how `security` prints one, and `get_vault_key`, the CLI's `get` and `env`, and `src/vault-secret.ts` pass
it on. A reader that needs it must decode it; a key or token in plain ASCII is not affected.

The first lock lives beside the manifest of the **configured** workspace (`resolve_workspace`), not
the `workspace=` a `connections` call is given: the record and the vault lock can sit in different
workspaces. Keychain items are per user and per key, not per workspace, so two checkouts of one user
with different workspaces share the same `AG2_REMOTE_TOKEN_<INST>` items. The per-user lock serializes
their writes, but the later one still replaces the other's value. Give each checkout's rows distinct
instance names, or point both at one workspace.

The restore is still a compare-and-swap on the stored value: the previous secret is written back
only when a read shows exactly the new code this update wrote, then read back again. Read back
as the previous secret, a bridge stopped for the update is relaunched on it and the error says
whether that worked; still the new code, `token_restore_failed`; any other value or a read that
fails, `token_state_unknown`, with the row unchanged. Neither of the last two relaunches. A public
write that arrives meanwhile, a different value or the same new code, waits for the transaction
and then lands, so its value is the final one. Only a write that bypasses `vault_intercept` (the
`security` command run by hand) is outside the transaction.

On success `update_token` replaces the secret under the row's existing
`token_ref`, keeps the instance, primary flag, `added_at` and launch record, updates
`gateway_url` and the identity fields from the preview, clears `disabled` and relaunches the
bridge the way `reconnect` does, so a disconnected or failed row comes back on the new code;
a relaunch that fails is the row's `failed` state, not an error of the update. A row keyed by
identity refreshes its identity fields only from a verified preview of **the same agent**:
adding or previewing another agent's code on that server leaves the row (and its token)
exactly as it was. `remove_connection(instance)`
stops that bridge the same way, then drops the row, its vault key, its launch record and its
status sidecar (`gateway-status.<instance>.json`, so a re-added name lists as `pending` until
its new bridge reports, not with the removed row's `connected` and `last_ok_ts`), and nothing
else. All of it happens under the record lock, after the stop has seen the old bridge exit, so
neither a concurrent re-add of the same name nor the old bridge's last status write can be
undone or land afterwards. The legacy row's sidecar stays, since its bridge is not stopped here. The primary needs `force`, and no remaining row inherits the flag. A
removed env-imported row is remembered in the record's `removed_env` list, so
`import-env` does not bring it back while the variable is still set (it says
"connection removed earlier; unset the variable"); an explicit add of that key clears
the tombstone.

## Startup

`start_gateway_lanes` (in `src/startup-runtime.sh`) first runs `import-env`, which
creates a row once for `REMOTE_TASK_TOKEN` and each `AG2_REMOTE_TOKEN_<INST>` in the
environment (copying the secret into the vault unless one is already there; never
overwriting a row), then launches one bridge per `launch-plan` line through
`scripts/connections.py launch <instance>`. When the environment holds no
`REMOTE_TASK_TOKEN`, the primary row comes from the s.space channel env file instead
(the one `scripts/channel-env.sh` resolves; `REMOTE_TASK_TOKEN` or the legacy
`AG2_REMOTE_TOKEN`, environment first when both exist): a desktop install signs in after
the engine started, so the connect flow reaches the file but never this process's
environment. A bare secret (no `https://<gateway>|` prefix) counts only beside a gateway URL,
`REMOTE_TASK_URL` or the legacy `AG2_REMOTE_URL`, paired as the bridge pairs them: an environment
secret with the environment's URL, a file secret with the environment's URL, else that file's.
The vault then holds the joined `url|secret`; half a pair, or a URL that is not a gateway URL,
imports nothing. `list` runs that import once when the record has never been written (an initialized record
that is empty stays empty: its rows were removed on purpose), so the panel
shows the connection on its next refresh without an engine restart; an import that fails
is logged and the list still answers. A record that exists still adopts, on `list`, any
`AG2_REMOTE_TOKEN_<INST>` the channel env file or environment holds that no row owns and
`removed_env` does not name: the key a desktop sign-in on another homeserver writes. A key whose
instance another row already holds is skipped without a write. A row's sidecar reads as not
connected when a pid-liveness check proves its writer gone: the pid is free, or now names a
process with another start time (`proc_start`). A hung but live bridge still reads as connected. The plan lists every enabled row with an
instance (a disabled row stays down, and its env token is not re-planned either) plus any
env token the import could not record, so an unavailable vault degrades to the previous
behaviour instead of losing a gateway. The plan is startup's only source of what to launch,
so `disconnect` needs nothing from the shell. An unreadable record never reads
as "no secondaries": `launch-plan` exits non-zero naming the parse error, startup prints
a ⚠ line and launches each `AG2_REMOTE_TOKEN_<INST>` with `launch --env-only`, from the
variable alone. That env-only path is fail-open by design: an unreadable record cannot say a row
is disabled, so its token launches anyway rather than leaving every secondary down. The legacy
unsuffixed bridge keeps its own launch path.

Each named bridge runs as its own row's agent (`agent_mxid`), whatever the launching shell holds:
startup loads the legacy channel env first, and its `AGENT_ID`/`AGENT_MXID` would otherwise make
every later lane report, judge rooms and stamp tasks as the legacy agent. `launch` drops the
inherited `AGENT_ID`, pins `AGENT_MXID` to the row's agent (the bridge then reads no identity from
a channel file or the host binding) and drops `AG2_DEVICE_ENV`, the legacy row's credential file.
A row with no agent learns it first from a verified preview of its own token; an env-only launch
takes it from that preview without writing the record. A lane still without one is not started:
`no_identity` in its launch record, named in `remote-gateway-bridge.log`. Reconnect it once its
gateway answers. The legacy row's environment is unchanged. Each `launch` waits up to `LEASE_TIMEOUT_S` (20 s)
for its child's lease, one bridge after another, so startup can take N × 20 s when every one of
N bridges stalls before its lease.

### Upgrading

A legacy bridge started by an earlier version does not settle the proactive room after its
lease. Before the first `set_primary` to a named row, restart once (`bash src/restart.sh
--stop-only`, then `bash src/startup.sh`): `set_primary` refuses while that bridge runs anyway
(`legacy_primary_running`), and the restarted bridge settles the room itself.

The bridge environment (`GATEWAY_INSTANCE`, `REMOTE_TASK_TOKEN` from the env var of
the same name or the vault, empty `REMOTE_TASK_URL`, `REMOTE_TASK_CHANNEL_DIR`,
`REMOTE_PROACTIVE_ROOM` only for the primary, `SUTANDO_SUPERVISED=1`) is composed in
`connections.launch_env`, nowhere else. The legacy unsuffixed bridge keeps both of its launch
paths (the launchd wrapper, and the bare launch when no job is installed); each asks
`connections.py primary` before every launch, and once a named row holds the primary launches
with `REMOTE_PROACTIVE_ROOM` empty, so exactly one bridge posts nudges. Otherwise the variable
passes through untouched, unset included: the bridge reads the desktop's device env only when it
is unset, so an exported empty value would silence nudges on a plain install.

## Acting in a room

A tool that acts in a room outside the task bridge (`room_ops.py`, `notify.py`,
`scripts/channel-env.sh --room <room-id>`) asks `connections.room_credential(room_id)` which
connection to use. The rule:

- a room ID's domain (after its first colon) picks the row whose `server` (or `agent_mxid`
  server) is **exactly** that domain, so a room on `dev.example.org` never matches a row for
  `example.org`;
- an ID with no domain picks the primary (which lane once had a task in the room never decides:
  a bridge's `state/remote-task-rooms[.<instance>].json` is its own delivery ledger, not an
  identity signal);
- no room picks the primary;
- fewer than two rows, no primary, or an unreadable record answers `None`, and the tool keeps
  its single-connection credential chain unchanged.

A domain no row serves, or a disconnected row, is refused with `NoConnectionForRoom` naming the
server, and so is a row with no token for its own gateway. The token is the first of the row's
environment variable, its launch keys, its channel env file and its vault key whose embedded
gateway, if any, is the row's own host: another server's token is never used. A bare secret
(no embedded gateway) is handed on joined to the row's own `gateway_url` as `url|secret`, so the
identity learner's preview reaches that gateway; a row gateway that is not a gateway URL makes
it no token. `room_ops.py`
prints `{"ok": false, "reason": ...}` and exits 1; `channel-env.sh` prints nothing and exits 1.

The same rule serves every other gateway client: the pending-questions and Crons room databases
and the tutorial page (`channel_credentials.room_env`), `ensure-cron-room.py` and
`cron-notify.py`, `bee_actions.py`, and `health-check.py --notify-gateway`, which posts to the
`REMOTE_ALERT_ROOM` of the primary's channel dir. The owner DM those databases default to is read
from the primary's `state/owner-routing.<instance>.json`. `room_ops.py` verbs that name no room
(`rooms`, `history`, `agents`, `resolve`, `events list|pull|stream`) act through the primary.

### In a pool worker's session

A pool worker that has its own agent (`pool_identity.py add`) acts as that agent from its own
session. The seat names its worker in `SUTANDO_WORKER_ID`, and `connections.acting_identity`
answers before the rule above:

- identity comes from the task being answered, never from which lane once handled the room. A
  client answering a task passes it (`room_ops.py <verb> --task-file <task>`, `notify.py
  --task-file`), and the reply posts as exactly the agent the task was addressed to, or is refused
  (`connections.task_reply_agent`). The file must be readable and the live file of the id it
  declares; its `receiving_instance` header and the lane that queued it must agree; the post's room
  must be the task's own (`channel_id`, else `source_room_id`). A task addressed to the worker's
  agent then posts as the worker's row. One addressed to a core agent also needs a verified task
  envelope (`task_envelope.verify_text`; unsigned, invalid or unverifiable is refused), the worker to hold
  it (in its own tasks folder, or in `tasks/` with the pool's delivery sentinel naming it) and the
  task to be neither answered nor archived (`task_disposition`); it posts as that agent's core row.
  A sentinel carries a lease, `{"delivered_at", "ttl_s"}`, written by the router
  (`WORKER_POOL_DELIVERY_TTL_S`, default 4 h). A lapsed, missing or unreadable lease is logged
  (`pool_delegation_not_current`) and still allowed. `WORKER_POOL_DELIVERY_EXPIRY=enforce`, which
  would refuse it, is unavailable: `pool_delivery.ENFORCE_AVAILABLE` is False, so a configured
  `enforce` reads as `warn` and logs `pool_delegation_enforce_unavailable`. It stays off until a
  hand-back or renewal path lands, because a refused reply leaves the task in neither lane (the
  review gap raised on #6760).
  A mismatch is refused, never answered as another identity;
- a post with no task is the worker's own: its row on the room's server, with the token its vault
  key holds and its `agent_mxid`; with no room or a domainless one, its only serving row (neither disabled nor parked). A core
  lane's own owner DM (`state/owner-routing[.<instance>].json`, under the row's instance or a
  launch-key alias its bridge runs as) stays the core's. A server the worker has no row on is
  refused, never posted as the core;
- when nothing serves the room the post is refused (`NoConnectionForRoom`), never sent with the
  shared env or vault token;
- a worker's session with no serving row of its own (none, or only disabled or parked ones) is refused
  (`WorkerHasNoIdentity`: `no_identity`, `disabled`, `record_missing`, `record_unreadable`), never
  sent as the core, except that a core task it holds, bound as above, is still answered as that core
  agent. `connections.worker_acts_as_core` is the one exception: with the worker-pool switch
  `WORKER_POOL_ACT_AS_CORE` on (the launchers carry it into the seat as `SUTANDO_WORKER_ACT_AS_CORE`), a
  worker with no row at all in a record that exists and parses falls through to the rule above, as
  every worker did before workers had identities. The core's session falls through to that rule
  always; the core never acts as a worker's agent.

A worker's lane delivers each task it queues to its worker itself, before the core can see it. The
lane stages the task file, runs the core's declared task-event handler (the pool router, from
`state/task-event-handler.json`) on the staged copy with `--from-lane --payload <staged>`, and only
then publishes it to `tasks/`. The router writes the delivery sentinel and the attribution in
`deliveries/<worker>/` under its own locks, so the task is already held when it appears, and the
core's watcher never routes or announces a task a worker holds. Once the task is published, the lane
runs the router again with `--renotify`, which replaces a still-pending sentinel, so a worker's
watcher that gave up on the bare pointer (a slow or killed router, or a lane that died and the task
was served again) is told. The payload stays in `tasks/`, where the worker's resolver,
`task_disposition.py`, archiving and the bridges read it. A worker off the roster or retired, a
picker command, a router that fails or takes longer than 10 s, or no handler declared: nothing is
held, the task is published as before and the core's watcher routes it. A lane started from inside a
session (`connections.py start` from a worker's shell) carries none of that session's variables
(`connections.SESSION_ENV`), so it runs as the lane keeper's launch would.

A worker's row has no channel env file: its token is in the vault alone, so
`channel-env.sh <its lane>` exits 1 saying so, and room clients resolve it by room.

Whether a worker acts as its own agent on a server is one test, `connections.worker_enabled_identity`
(`server=`): its row on that server exists and is neither disabled nor parked, so a lane serves it. A
worker with no serving row anywhere acts as no one: its room clients, its proactive notes and its
seat's `s-space` MCP tools (see below) refuse with the reason rather than act as the core, unless
`WORKER_POOL_ACT_AS_CORE` covers it (no row at all, in a record that exists and parses). Its task
results are unchanged: the lane that queued the task delivers them as that task's agent.
health-check's `pool-worker-identity` row lists every such roster worker the switch does not cover, with its
reason (`connections.worker_identity_gap`, the same decision) and the fix; it warns and posts nothing. It
reads the switch by the launchers' own parser (`connections.pool_act_as_core_configured`, CLI > env > the host's
.env > the manifest that declares it, read bounded; two declaring manifests make the row unknown), so it
describes each seat's next launch: a running seat keeps the value it was launched with until reseated.
A command that acts as the core's own agent with no task to answer (the core Actions client,
`pool_provision.core_actions`, behind the connections, model, runtime and account cards and the pool's
room hand-off) is refused in a worker's seat (`connections.require_core_seat`): `own_identity` for a worker
with an agent of its own, else the reasons above, with the same opt-in. The cards answer that refusal as a failed result naming the reason; nothing is posted.
Naming the worker (`--worker`) is the worker's own path and is unchanged.

A worker holds at most one identity per server, so it can have one on each homeserver the core is
connected to (`require_no_worker_identity` is the one check, on the server of the `--lane` it is
added through). Every reader picks the one for the server it acts on: a room's server for room
operations; for the seat's MCP tools, `--server`, else the server of the descriptor the seat's proxy
reads (`mcp_seat_server`). That server comes from the descriptor alone, never from which row is
primary now: its agent's server, or, for a descriptor naming no agent, the server whose row's gateway
is the descriptor's own relay or mint host, or the row its lane names outright. A descriptor that names
no one server by these is refused (`descriptor_unresolved`), and so is one that `AG2_MCP_DESCRIPTOR`
names but that cannot be read (`descriptor_missing`): the workspace's descriptor never stands in for
it. Where nothing names a server (a room operation with no room, an MCP seat with no descriptor) it
refuses by name (`WorkerRoomAmbiguous`, `ambiguous_server`) instead of guessing.
`retire_worker_identity` removes them all.

A proactive file such a worker's session writes is the worker's lane's to deliver. The session
publishes it through `result_publish.py`, which stamps the name
(`proactive-<ts>.by-<worker>[.to-<channel>].txt`; `connections.session_proactive_name`, over
`proactive_routing.stamp_worker`); a session that writes the file by hand uses the same name. A
worker `worker_acts_as_core` lets act through the core publishes the name unchanged, and a core lane
sends it as before; any other worker with no serving identity is refused at publish
(`WorkerHasNoIdentity`, exit 2 from `result_publish.py`, nothing written).
The one claim rule is `proactive_routing.lane_claims_proactive(name, lane_worker)`: a stamped file
is claimed only by the lane running as that worker (with an identity on several servers, by one of
them, `worker_lane.is_worker_note_lane`: the lane serving the worker on the server of the room the note
names, and none when no identity serves there; a note naming no room goes from its home lane, the
identity on the primary's server; a note with no home is refused at publish), which posts it as the worker's agent into that
agent's own owner DM; a core lane and every other bridge (Discord, Slack, Telegram, their
fallbacks) refuse it, and a worker's lane claims nothing unstamped. The gateway's drain asks its
host (`PROACTIVE_OWN_FILE`) whether an owner-directed file is the lane's own, so a worker's lane
delivers its worker's files although it owns no unaddressed ones and projects no cards.
Only a name with no destination, or one destined for `ag2space` (the worker lane's own bridge), is
stamped; a name destined for Discord, Slack or Telegram keeps its bare name so that bridge delivers
it. `scripts/ask-owner.py` and the pending-questions skill name their text ask through the same
helper (`result_publish.worker_published_path`), so a worker asks the owner as its own agent, and
the question records that agent (`asked_by`, the row's `Asked by`, via
`connections.proactive_author_agent`). Its text names that worker, not the core
(`connections.proactive_author_phrase`: "<name> (a worker on <host>)", with the agent's display
name, else the worker's roster label; else just "a worker on <host>". The name never stands alone;
it is bounded and stripped of format characters, and one that reads as the core is dropped). A decision card it asks is its own
too: the card records the worker (`subject.by_worker`) and its title names it, and only that worker's
lane posts it (`proactive_routing.lane_claims_card`, the gateway's `CARD_CLAIM`), in its own DM, where
the owner's click comes back to it; its fallback text, and the pointer for a card never posted, go
through that lane as well. Exactly one of its lanes posts a card (`worker_lane.card_lane`), and the card's destination is checked at the ask and at the claim alike, however many lanes serve: a card bound for a room is the serving identity's on that room's server and no other lane's; for the owner's DM, the only serving lane, else the one on the primary's server, else the lowest instance. A card whose room no serving lane reaches (its identity there disabled or parked, or none) is refused at the ask (asked as text, the note naming why) and logged undeliverable by the lane. The core's cards stay the primary lane's. A skill writing a proactive file itself still publishes
the name it gives.

The seat's `s-space` MCP proxy (the desktop app's `ag2-mcp-proxy.mjs`) mints its access token
from the worker's own credential when the worker acts as its own agent. The launcher exports
`AG2_MCP_WORKER_CREDENTIAL`, the JSON argv of `scripts/connections.py worker-mcp-credential
--worker <id>` (`connections.worker_mcp_credential`): one JSON line, either `acts_as: "worker"`
with the worker's `lane`, `server`, `agent_id`, `relay` and `bearer` (resolved as every room
client resolves a token, `connection_credential`, the vault's, and handed to the proxy's memory,
never a file). A worker with no serving identity of its own is refused (exit 1, nothing on
stdout) with a reason on stderr: `record_missing` (there is no connections record) or
`record_unreadable` (it cannot be read or parsed; both checked first), `disabled` (its row here is disabled or parked) or `no_identity` (no row on the
seat's server); its seat still starts, and its `s-space` tools answer every Action with a refusal,
so it has no s.space session. The worker-pool manifest's `WORKER_POOL_ACT_AS_CORE` (default `0`)
covers one case only, a pool without per-worker identities: on, both worker launchers add
`--allow-core` to the argv, and a worker with no identity row at all in a record that exists and
parses answers
`acts_as: "core"` (`reason: "no_identity"`) and acts through the core's agent, whose proxy then
reads the core's lane env, as every worker did before workers had identities. Even then a missing
or unreadable record, a disabled or parked identity, or an identity only on another server is
refused. A worker that holds a serving identity always acts as itself. The
proxy runs it when `SUTANDO_WORKER_ID` is set, uses a worker's bearer only when its relay is the
descriptor's, loads none of the core's extra lanes for a worker acting as itself, and with no
resolver, a refusal, or an enabled identity whose token cannot be read (`no_token`, exit 1),
answers every Action with a refusal rather than mint as the core. The core's own seat runs no
resolver and acts as the core. A Codex worker's proxy inherits no environment, so it does
not yet take this path.

A seat with no desktop proxy can be given the same reach, one worker at a time. When the worker-pool
manifest's `WORKER_POOL_OWN_MCP_WORKERS` (comma-separated worker ids; empty by default, so off; set it
in the host's `.env` to survive an update) lists the worker, the Claude worker launcher runs
`scripts/connections.py worker-mcp-config --worker <id>` (`connections.worker_mcp_config`) once the
seat's Claude folder is final, and starts the session with `--mcp-config` naming the file it wrote:
`<workspace>/state/worker-mcp/<id>.json`, 0600, one `ag2-space` HTTP server at the MCP endpoint of
the worker's server (its DotSpace, read from config) whose `headersHelper` is `scripts/connections.py
worker-mcp-headers --worker <id> --server <server> --endpoint <that url>`
(`connections.worker_mcp_headers`). The helper command carries the very URL its entry names, so a
session's helper is bound to the endpoint that session loaded; a later launch that rewrites the file
does not move it. At each connect the helper reads the worker's own token from the vault
(`worker_mcp_credential`, pinned to that server), runs the relay's discovery with it, and mints and
prints only the short-lived `Authorization` header when the MCP endpoint discovery returns is
`--endpoint` (`connections.mcp_endpoint_key`: https only, with no query, fragment or credentials;
the host compared case-insensitively, port 443 made explicit, an empty path read as `/`; the path
otherwise exact, a trailing slash included). Discovery follows no redirect. Otherwise it prints
nothing and exits 1 with the reason (`endpoint_missing`, `endpoint_not_https`, `discovery_failed`,
`endpoint_mismatch`), and no other credential is tried; a mismatch is fixed by relaunching the
worker. The file holds no secret. Nothing is written, any earlier file is removed,
and the session starts with no `ag2-space` server of this kind when: the seat's Claude config
registers the desktop's `s-space` proxy (that path is used instead, unchanged), already registers an
`ag2-space` server in user or local scope (kept; its identity is whatever it was registered with),
cannot be read, there is no primary connection (`no_primary`: the primary's server is the worker's
only home, and the session's own environment never picks one), the worker has no serving identity
of its own on the primary connection's server, or that server registers no MCP endpoint. Whether it
has one is the same decision the seat's proxy resolver makes (`connections.worker_identity_decision`,
which reads no secret), skipped under that decision's own reason (`no_identity`, `disabled`,
`record_missing`, `record_unreadable`; the server is always the primary's, so its server-picking
refusals cannot arise here), and
`WORKER_POOL_ACT_AS_CORE` never applies to it: this file is only ever the worker's own agent. The helper refuses (exit 1) for a worker
with no token of its own and never uses the core's credential. A worker not listed is launched
exactly as before. A Codex worker does not take this path yet.

A seat's Claude config can also hold an MCP entry that connects straight to a server (`url`, no
proxy). When that server has moved, the entry is refused on every connect, and the move re-points
only the proxy's descriptor. `scripts/connections.py moved-mcp-servers`
(`connections.moved_mcp_servers`) lists such entries with the successor's endpoint and the
`claude mcp remove` command (`connections.mcp_remove_command`: the name shell-quoted after `--`,
and the command pinned to the file that was read, `CLAUDE_CONFIG_DIR=<folder>` in front, or
`env -u CLAUDE_CONFIG_DIR` for `.claude.json` in the home folder itself, which is what Claude Code
uses with no config folder set and what the check reads by default); only user-scope entries are
checked, and a `--mcp-config` file not named `.claude.json` is named as the file to edit, with no
command. `env -u` is not POSIX `env`, but macOS and GNU both have it. The check, the proxy-descriptor
lookup and the lane lookup share one default file (`connections.claude_config_file`):
`$CLAUDE_CONFIG_DIR/.claude.json`, else `.claude.json` in the home folder. The Claude worker launcher prints one warning per entry when the seat
starts, and never edits the config.

The resolver's argv, `--allow-core` included, is fixed when the seat starts; the proxy runs it
again at most every 30 seconds (and at once after an auth rejection), so a change to the record or
to the checkout's resolver reaches a running seat within about 30 seconds, while turning
`WORKER_POOL_ACT_AS_CORE` on or off takes effect only when the seat is restarted. A worker given
its own agent while its seat runs: once the worker's credential exists every call
fails with "descriptor changed during the call": the identity changed under the seat, and the fix
is to restart the seat. `pool_identity.py` does that after any add that creates the identity
(`pool_manage.py reseat <worker>`); a seat that owes work is left running and the command prints
the reseat to run once it is done.

`connections.task_agent_mxid(task_id)` names the agent a task is answered as: the agent of the
lane that queued it (`task-<instance>~…`). Each row of `state/agent-activity.jsonl` for such a
task carries it as `agent`.

### MCP lanes for the s-space proxy

The bundled MCP proxy serves its main descriptor and one extra lane per `*.json` in its lanes
directory (`AG2_MCP_LANES_DIR`, else `<workspace>/state/ag2-mcp.d/`), routing each Action to the
lane of its room's homeserver. `connections.sync_mcp_lanes` (`scripts/connections.py
sync-mcp-lanes`) writes, for each enabled core row the main descriptor does not already serve
(matched by server or relay), `conn-<instance>.json` (`conn-legacy.json` for the legacy row) and a
0600 `conn-<instance>.env` holding the row's token under its `token_ref`. The descriptor carries
`lane`, `server`, `env_file`, `env_key`, `relay` (the token's gateway), `agent_id`, `bearer_digest`,
`mint_url` (the main descriptor's mint path on the row's own relay origin) and `mcp_url` (the row
server's DotSpace); a row with no token or no such endpoints is skipped by reason, and so is a
token holding `'` or a line break (`unquotable_token`), since the env readers only strip the outer
quotes. Every other `conn-*` file is removed, and so is any `.conn-*.tmp` a crashed write left.
The main descriptor is found from an explicit path, then `AG2_MCP_DESCRIPTOR`, then any descriptor
the Claude Code MCP config names, then any the Codex `config.toml` names under
`[mcp_servers.<name>.env]` (`CODEX_HOME`, else the codex `core_config_dirs` entry), then
`state/ag2-mcp.json`. Without a readable main descriptor nothing is touched. `drop_mcp_lane` takes
the same lanes lock as the sync, so a sync that read a row before it was disabled cannot write its
lane back.

A successful `launch` (startup, add, reconnect, a named row's unpark, update-token) runs the sync;
`promote` (and its rollbacks), the legacy promotion and `unpark` also sync after their committed
record write, since no launch follows them. `disconnect`, `park`, `park-legacy` and `remove` drop
that row's lane at once.

The env file is a copy of the row's token wherever `connection_credential` found it, the Keychain
included. **Unless the proxy resolves vault lanes (below), a secret that lives only in the vault is
written to disk with no command run and no opt-in:** on every successful `launch`, and on `promote` and `unpark`, the sync copies it into a 0600
`state/ag2-mcp.d/conn-<instance>.env` (rewritten only when its content changed). The file is created
0600 before any byte is written (`mkstemp`, `fchmod`, fsync, `os.replace`), and no result, log line
or descriptor carries the secret. The copy is kept in `state/` (never in the
channel dir, where `connection_credential` would read it ahead of the vault). The vault sync carries
nothing under `state/` unless `vault.sync.include` names it, and the shipped `vault.sync.exclude`
carves `state/ag2-mcp.d/` out even then.

#### Vault lanes: `lane-mcp-credential`

A proxy that resolves vault lanes needs no copy. The desktop host says so by setting
`AG2_MCP_LANE_CREDENTIAL` (a JSON argv ending in `lane-mcp-credential`) in the env of the MCP
client entry that names the main descriptor, in the Claude Code MCP config or the Codex
`config.toml` (or in the sync's own environment). With it, a row whose token, as
`connection_credential` resolves it, is the one the vault holds gets a descriptor whose `env_file`
is `(vault)`, and its `conn-<instance>.env` is removed after the descriptor is rewritten. Without
it, or when the environment or a channel file holds a token the vault does not, the env file stays
the default. The setting says the desktop shipped a proxy that reads `(vault)`; a proxy process
started before that update keeps the old reader until its client restarts it. An entry whose value is not a JSON array of non-empty strings
counts as unset, as it does for the proxy.

The proxy runs that argv plus `--lane <lane>` (`scripts/connections.py --workspace <ws>
lane-mcp-credential --lane <lane>`, `connections.lane_mcp_credential`). On success it exits 0 and
prints one line to stdout, nothing on stderr. It reads the token from the vault alone (by the row's
`token_ref`, on the row's own gateway host), never the environment or a channel file, so the
proxy's stripped environment cannot make it answer differently from what the sync checked:

```json
{"bearer": "<secret half of the row's token>", "lane": "<lane>", "relay": "<the token's gateway, no trailing slash>"}
```

The proxy accepts it only for the lane it asked about, a relay equal to the descriptor's and a
bearer whose sha256 is the descriptor's `bearer_digest`. Anything else exits 3 with one line on
stderr, `lane-mcp-credential: refused, <reason>: <detail>`, which never holds the secret (the
proxy logs that first line): `not_owner` (this user does not own the workspace), `unknown_lane`
(no core row has that lane, or the main descriptor serves it: a pool worker's identity and the
primary lane are never one, and with no readable main descriptor, found as the sync finds it,
no lane is answered), `disabled`, `parked`, `not_engine_descriptor` (no `conn-<lane>.json` in the
lanes dir that, opened once without following a symlink, is a regular file of this user, writable
by no one else, at most 64 KiB, version 1, naming this lane, `(vault)` and the row's
`token_ref`), `no_token` (the vault holds none), and `descriptor_stale` (the row's current token is not the relay
and digest the descriptor was written for, until the next sync rewrites it). Argument errors exit
2. The primary lane never reads the vault: the resolver refuses it as `unknown_lane`, and the proxy
refuses a primary descriptor naming `(vault)`.

### A worker's agent as a declared Sparrow bridge

A worker's own agent can run as a Sparrow agent bridge that sparrowd supervises
(`src/sparrowd.py --agent-bridges`) instead of as a lane the gateway wrapper's lane loop starts.
The worker wiring above (addressee, routing before publish and the re-raise after it, the claim and
own-file gates) is one module, `src/worker_lane.py`, which both the lane loader
(`remote-gateway-bridge.py`) and the agent bridge (`sparrow_agent_bridge.py`) install.

`python3 src/worker_lane.py declare --worker <id>` (each verb takes `--workspace`) writes the declaration
(`<workspace>/agents/<segment>.bridge/worker.json`, `written_by: worker-lane declare`), where the
segment is the one the worker row's `agent_mxid` names. The file chooses nothing: the agent bridge
re-derives its name and env from the segment, as for any declaration, and runs it only when the
connection record names its `AGENT_MXID` as exactly one worker's own agent, held by the core's
owner, neither disabled nor parked (`connections.worker_serving_agent`). The worker and its lane
instance come from that row. Such a bridge runs the lane's own loader, `remote-gateway-bridge.py`,
on the workspace's `tasks/`, `results/` and `state/` with the lane's identity env
(`connections.lane_identity_env`: `GATEWAY_INSTANCE`, the lane's worker, its `not_before`). It
therefore carries every host gate the lane does (intake dedupe and backlog, the room and thread
check, dispatch and ack vetoes, the lane-server check, status, the send roots) and the worker
wiring, from the one place that sets them. Its revision covers the declaration and what it takes
from the row, so a record-only change restarts it. It names no
vault key: its token is the row's own, read where the lane reads it (`connection_credential`, by the
row's `token_ref`), so no copy of the relay token is stored. A record that cannot be read keeps a
running bridge as it is; any other mismatch skips the declaration with its reason.

While a valid declaration exists (`worker_lane.declared_bridge`, the agent bridge's own check), the
lane keeper (`keep_lanes_up`) leaves the worker's lane down while the declared bridge holds the
lane's lease, and for up to `DECLARED_BRIDGE_GRACE_S` (180 s) after it first finds nobody holding it.
Past that, it starts the lane and says so, so a bridge that is not supervised, cannot read its
token or keeps crashing never leaves the worker's agent silent. The row stays enabled, so
`worker_enabled_identity` still answers it: the worker's session stamps its proactive files and its
MCP proxy acts as the worker's agent. A check that cannot be made starts the lane as before.
`declare` refuses a worker whose row token cannot be read.
`withdraw --worker <id>` removes the declaration: sparrowd stops the bridge on its next scan and
the keeper starts the lane on its next pass.

One bridge serves a worker's agent at a time because both run under the same lease: the gateway
bridge's poller lock for its instance (`state/locks/gateway-bridge.<instance>.lock`). A second
bridge for that instance exits 75 at start while the first holds it, and sparrowd restarts a
declared bridge with backoff (at most 60 s) whatever its exit code. `connections.py stop`, `park`
and `disconnect` stop whichever process holds that lease, the declared bridge included.

Cutting a worker over:

1. `python3 src/worker_lane.py declare --worker <id>`. sparrowd (run with `--agent-bridges`) picks it up
   on its next scan; its bridge finds the running lane holding the lease and exits 75, and sparrowd
   keeps retrying.
2. `python3 scripts/connections.py stop <instance>` stops the lane once. The keeper waits out its
   grace, and the declared bridge takes the lease on its next retry (sparrowd's backoff is at most
   60 s). If it does not, the keeper starts the lane again and logs why.
3. `python3 src/worker_lane.py status --worker <id>` prints one JSON line: `declared`, the lease's
   holder pid and `held_by`, which is `declared-bridge` only when that pid is the agent bridge for this
   declaration and a sparrowd running `--agent-bridges` is its parent; `other`, `none` or `unknown`
   otherwise. `sparrowd` lists each running sparrowd: whether it runs `--agent-bridges`, whether its
   checkout's agent bridge accepts a worker declaration (`serves_workers`: its
   `ACCEPTS_WORKER_DECLARATIONS = 1` line), and whether the code it loaded (the agent bridge,
   `worker_lane.py`, `connect_bridge.py`) changed after it started (`code_changed_since_start`: restart
   it). Paths are matched against the raw command line, never split into words, so a checkout or
   workspace under a folder with a space is read correctly.
4. Check with a live round trip: a message to the worker's agent reaches the worker and its reply
   is posted as that agent.

Undo: `python3 src/worker_lane.py withdraw --worker <id>`; the keeper starts the lane on its next
pass, which takes the lease once sparrowd has stopped the bridge.

### A worker on its own folders (`dirs: "own"`)

A worker has one task/result folder across all its connection identities. The connection record's
`worker_storage` map pins that worker's existing agent-root path and own/shared setting; changing the
primary connection, rotating an identity, or removing the original identity does not move its inbox.
Older records derive the anchor from the existing own-folder row (otherwise the first identity), and
the next locked record write preserves it. `dirs: "own"` remains on rows for compatibility.

A worker configured with its own folders keeps its tasks and results in its anchored folder,
`<workspace>/agents/<segment>/{tasks,results}` (the folder a claude-local bridge for that agent uses), not
the workspace's shared `tasks/` and `results/`; `state/` stays shared. `connections.worker_dirs(worker)` is
the one answer (None for every other worker) and `connections.task_home(task_id)` maps a lane-queued task to
its folders. Its lane, whether the gateway wrapper's or a declared Sparrow bridge, runs on those folders
(`worker_lane.lane_dirs`): the folder is the worker's inbox, so no router runs; the pre-publish hook only
records the task as the worker's (`--attribute-only`), and the worker's stamped proactive files still landing
in the shared `results/` are moved into its own. Only the worker lane on the current primary connection
may adopt shared files, and it must hold that lane's lease. All serving lanes read the same worker folder:
room-addressed proactive notes are claimed by the lane on the room's server, and unaddressed notes by
the primary. A primary change changes adoption and unaddressed routing, not the storage location. Its session reads a plain inbox of task files and answers in
its own results (`spawn_worker.inbox_env`, `result_publish`). A worker without the field is unchanged.

A switch passes through two states before `own` (`connections.worker_dirs_state`). `dirs: "migrating"`:
the worker still runs on the shared folders (`worker_dirs` is None), so its lane, its seat's inbox and
supervision read `deliveries/<id>/` as before. `dirs: "committing"`: its lane has moved onto its own folders
(`connections.worker_lane_dirs`; a declared bridge's revision changes here, so sparrowd replaces it), while
its seat and supervision still read the shared ones. `own` is written only after that lane has stopped and
started again, or been replaced. In both states the router delivers it no new core task: `deliver_one`
re-reads the state under the deliveries folder's lock, the lock the switch empties that folder under, so a
pass that chose the worker before the switch began is `fenced` and the core takes the task. A trusted stop
for work it holds still reaches it (`deliver_one(stop=True)`). A task its own lane queued goes to it while
"migrating"; once "committing" or "own", such a task is never given to the core: the handler answers
"must handle" (`pool_router.lane_holder`), the task waits in the shared `tasks/`, and the switch's final step
moves it into the worker's own folder.

Supervision (`pool_supervise.owed_task_ids`) counts both the unanswered tasks in the worker's own tasks
folder (`pool_supervise.own_inbox_owed`, in any of the three states) and any owed sentinel still in
`deliveries/<id>/`, so reseat, stop and retire never lose sight of work on either side. `pool_manage.py
retire` refuses a worker owing either. Its own agent goes in two steps: `connections.begin_worker_retirement`
marks the row `retiring` (the identity row's own writer, under the worker's switch lock) and stops its lane
with the row disabled; then, under that lock, the tasks it still owes in its own folder are handed to the
core (`retire --hand-off`, `pool_delivery.hand_off_own_inbox`: moved to the shared `tasks/` and touched, never
replacing a file) or refuse the retire. Only once that has fully succeeded are the row and its secret removed
(`connections.retire_worker_identity`). A stop, move or name collision that fails leaves the worker retired
with its row kept: the retire reports `failed`, a re-run finishes it, and `pool_manage.py enable` takes it back
(`connections.end_worker_retirement`, then its lane is started). A `retiring` row is never switched:
`set_worker_dirs` refuses every state but clearing, and the handler moves nothing for it.

**Lock order.** Task (`pool_router.task_arbitration`) -> deliveries folder (`pool_delivery.arbitration`) ->
the worker's switch lock (`connections.worker_switch_lock`) -> the connection record's lock. The switch lock
is held only for a switch's final step (the `own` write and its moves), each handler pass's moves, and
retirement's marker write and its read and hand-off of the worker's own inbox.

A worker that gets its first own agent moves to its own folders. That covers a new worker whose agent
`create_worker.py` requests (the default; `--no-identity` opts out) and an existing worker given one by
`pool_identity.py add`, pasted or `--device-flow`. The identity save and the lane start each run under the
roster fence retirement takes, so a worker retired meanwhile gets neither; the folder switch between them
runs outside it, since its handler passes can take minutes. The switch runs as soon as the agent is
saved, before its lane first starts and before the seat restarts as that agent, through the same
`worker_lane.migrate_dirs` as `--apply` below, so work already in `deliveries/<id>/` moves or is handed back
as described there. The add reports `dirs` as `own`; as `migrating` when the switch could not finish (a
handler that failed, or work the worker accepted and still owes), in which case its lane and seat stay on the
shared folders; or as `shared` when nothing was switched. A reason and the command that finishes it go to
stderr; the identity and lane go ahead either way. `add --shared-dirs` keeps the worker on the shared folders: use it only
while something still reads that worker's work from the shared `tasks/` and `results/`, and switch it later
with `migrate-dirs --apply`. A resend of an expired link keeps that choice; a link started before this
default existed keeps the shared folders. A rotate never changes a worker's
folders, and neither do the `provision-*` verbs (run `migrate-dirs --apply` after one). A worker without its
own agent stays on the shared folders.

For a worker that already has its own agent, `python3 src/worker_lane.py migrate-dirs --worker <id>` shows what switching the worker would do (its
folders, who holds its lane, what is delivered to it, and which tasks and results would move) and writes
nothing. With `--apply` it switches the worker over:
1. It finds the declared task-event handler first. A failed lookup, or work delivered with no handler to
   move it, refuses before anything changes.
2. It writes `dirs: "migrating"` (in the worker's `worker_storage` entry, shared by all its identities and
   mirrored on each identity row), creates the folders (a private agent root) and has the handler empty the
   worker's `deliveries/<id>/` as in step 4. While the worker still owes a task it accepted, nothing moves;
   that, or a handler that fails, ends the run there with the worker still on the shared folders, and a
   re-run picks it up. A worker whose retirement has begun is refused here.
3. It writes `dirs: "committing"` and relaunches every lane of the worker's identities under the record lock.
   A wrapper lane is stopped and started again on its own folders in that same
   hold, through `connections.start`, because not every install runs a lane keeper (the desktop app starts
   lanes once). A start that finds the lane already held spawns nothing. One that fails ends the run not
   ok (exit 1, the reason in `lane` and `why` with the command that starts it) and keeps the switch. The
   restart is recorded as owed, one record per lane, before the lane is stopped, so a run that dies between the stop and the
   start leaves it too: a re-run starts that lane, if it is still down, before finishing the rest. The
   record goes once the lane runs again, or when the lane is disabled or parked. A declared bridge is
   waited for until sparrowd has replaced it. A lane that did not stop or start leaves it "committing".
4. It has the handler empty the worker's `deliveries/<id>/` again under the router's locks, for anything its
   old lane queued before it stopped. A task its own lane queued moves into its tasks folder and its sentinel
   is archived. A core task the worker never accepted is handed back (attribution first, then the sentinel)
   and touched so the core's watcher picks it up. One it answered stays as residue.
5. Under the worker's switch lock it writes `dirs: "own"` (refused once its retirement has begun, which ends
   the run) and moves into the worker's folders any task its own lane queued that is still in the shared
   `tasks/`, and the worker's unclaimed live results.

It prints one JSON line and is idempotent: a refusal, or a file that could not be moved, says why, and a
re-run finishes. It restarts no session: respawn the worker so its session takes the new inbox.
`--undo --apply` clears the field, relaunches the lane, and returns the worker's live tasks (touched; one
already answered stays) and results to the shared folders.

### The core bridge under sparrowd (opt-in)

By default the launchd gateway wrapper launches and supervises the host's core gateway bridge
itself. A host can move that job to sparrowd. Nothing changes until the opt-in file
`<workspace>/state/sparrowd/core.enabled` exists. The wrapper checks for it when it starts, and
`src/startup-runtime.sh` checks for it before its bare launch. When the file is there:

- The wrapper launches no bridge, runs no token check and does no eviction. It keeps
  `src/sparrowd.py --core --agent-bridges` alive (relaunching it `SUTANDO_GATEWAY_BRIDGE_RESTART_DELAY`
  after it exits) and still runs the lane keeper. Startup's bare launch starts that same sparrowd. A
  second sparrowd waits on the first one's lock.
- sparrowd's `core-gateway-bridge` worker (`src/sparrow_core_bridge.py`) picks the bridge the wrapper
  would run. That is the legacy one while its row is unparked and it has a token. Otherwise it is the
  named primary lane. Otherwise there is none (with no token and no named primary, the worker is
  simply absent and sparrowd says why once).
- The legacy bridge gets the wrapper's own environment (`src/launchd/gateway-bridge-lib.sh`, which
  the wrapper sources), with the proactive room emptied once a named row holds the primary. A named
  primary gets its lane's `launch_env`, logs to `logs/remote-gateway-bridge.<instance>.log` and
  writes its launch record.
- The worker evicts a stray bridge of this checkout first, then execs `src/remote-gateway-bridge.py`
  in place. The process carries the same argv and command line as the wrapper's child, so `pgrep`,
  health-check and the eviction helper find it as before. It keeps the owner DM, the device env and
  the proactive room.
- sparrowd restarts the worker when the connection it serves changes: a primary move, the legacy
  row parked or unparked, a rotated token file, or the row's token_ref, gateway URL or agent. Exit 75
  (the bridge's stand-down) holds it until one of those changes, or until a later scan finds the lease
  free, which re-arms it. While held, sparrowd's `health` reports unhealthy and health-check's
  gateway-bridge check warns that this install's bridge is not serving. Any other exit is restarted
  with backoff (at most 60 s).
- Each restart raises the wrapper's alert, within the same deliberate-restart window and cooldown.
  There are two exceptions: a poll stall (rc 69), and a start that failed before any bridge ran
  (rc 78, for example a named primary with no recorded agent).
- The worker's launcher refuses a start (rc 78) for several reasons: a named primary with no recorded
  agent, a lane already running under an alias, a supervisor outside sparrowd, an eviction that did
  not complete, or a launch record that could not be written while an earlier record is still at its
  path. No bridge is started, the worker retries with backoff and no alert is sent. While it waits,
  health-check's gateway-bridge check warns that sparrowd could not start its core bridge. The reason
  is the launcher's latest `[sparrow-core-bridge]` line in the log sparrowd writes to
  (`logs/remote-gateway-bridge.log` when startup launched it).
- For the launch-record reason the line reads `lane <name> not started: the launch record <path> was
  not written ... and the earlier one could not be removed ...` (or names the records lock). The earlier
  record is left byte for byte. To fix it, make `<workspace>/state` and
  `<workspace>/state/connections-launch` owned and writable by the user the engine runs as (a folder
  restored from a backup or created from an elevated session is the usual cause); on Windows, also
  close whatever holds the old record open. The next retry then starts the lane. Until then `status`
  still shows the earlier record.
- While the opt-in file is there, health-check's `--fix` does nothing to the gateway bridge, whatever
  its check row said earlier: it does not restart the gateway's launchd job, kill that job's child,
  evict a bridge or spawn one. It reads the file's presence itself before each of those acts. Only a
  file proven absent under a workspace folder that exists counts as "not opted in", and only then does
  it restart as it did before (through launchd where this checkout owns the job, else directly). A
  workspace or `state` folder it cannot read, a missing workspace, or a `core.enabled` that is a folder
  or a link to nothing counts as unknown, and unknown refuses like opted in. The launchd job is
  refused too because its wrapper reads the file with the wrapper library's check, which takes all of
  those unknowns for "not set" and would then start a bare bridge. sparrowd's own scan uses that same
  check. The reads are not a lock: a change between the last read and the act is not excluded.
- One supervisor per bridge. A stray bridge of this checkout whose parent is gone is evicted. A
  bridge that another live process keeps (an app's keepalive, the gate-off wrapper) is refused, and
  the worker retries until that supervisor is gone.
- sparrowd reads the gate itself on every scan, so removing the file stops the core in whichever
  sparrowd runs it, including one that startup's fallback started outside the launchd job.
- The bridge is told sparrowd restarts it (`SUTANDO_BRIDGE_RESTART_OWNER=sparrowd`) unless its
  environment already names a restart owner (the plist names `launchd`). Its stall exits stay armed
  either way.
- While sparrowd's core serves a named primary, it records that in `state/sparrowd/core.json`.
  The lane keeper then leaves that lane to it, as for a declared bridge: while any process holds the
  lane's lease, and for `DECLARED_BRIDGE_GRACE_S` (180 s) after it first finds nobody holding it.

Cut-over (on the host, by its owner):

1. `date +%s > "$(bash scripts/sutando-config.sh workspace)/state/channel-bridge-supervisor/deliberate-restart"`
   so that the restart raises no alert.
2. `mkdir -p "$(bash scripts/sutando-config.sh workspace)/state/sparrowd" && touch "$(bash scripts/sutando-config.sh workspace)/state/sparrowd/core.enabled"`.
3. `launchctl kickstart -k gui/$(id -u)/com.sutando.gateway-bridge`. The gateway log then shows
   `core gate set: sparrowd runs the gateway bridge`, sparrowd's `worker core-gateway-bridge: started`,
   and the bridge's own `acquired workspace poller lock`.
4. Check with a live round trip: a message in, the reply delivered.

Undo: `rm "$(bash scripts/sutando-config.sh workspace)/state/sparrowd/core.enabled"`, stamp the
deliberate restart as in step 1, then `launchctl kickstart -k gui/$(id -u)/com.sutando.gateway-bridge`.
The wrapper stops sparrowd with its bridge and goes back to launching the bridge itself. Any other
`sparrowd.py --core` drops its core on its next scan (within 30 s).

## Sparrow MCP stdio boundary

Sparrow's `mcp_name_shim` adapts granted MCP tool names for clients with restricted
identifier alphabets. A client method name must be a string: other values receive
the existing method-not-allowed error when a reply is requested, or are dropped
as notifications. Non-string tool names in a server's `tools/list` answer are
omitted. Both cases leave later valid traffic usable on the same connection;
tool and per-turn grants still apply. This changes no credential or connection
configuration. See the [package MCP guide](../packages/ag2-sparrow/README.md).

## Known servers

`known_servers()` is the Add picker's offer: every DotSpace the resolver registers
(`dotspace.registered_instances()`: the configured `core.dotspace.instances` list, else
the built-in default; `src/dotspace.py` is the one place those names live), one entry per
server in registry order, joined read-only with the rows:
`{"server", "connected": <a row exists>, "instance": <that row's slug or null>, "primary", "disabled"}`.
Nothing is fetched and no vault key name is in the answer. A server with no row is what the
picker offers; one with a row is already in the directory (and, when `disabled`, resumes
through reconnect rather than a new add). A row for an unregistered server is in the list,
not here.

## Surfaces

- CLI: `scripts/connections.py list | known-servers | add | set-primary | promote | park | park-legacy | unpark | legacy-parked | remove | disconnect | reconnect | update-token | launch | start | import-env | launch-plan | primary | enabled | bridge-pid`. `bridge-pid [INSTANCE]` prints the pid `bridge_pid` proves holds that bridge's lease, nothing when none runs, and exits 3 when the lease proves neither; the launchd wrapper passes it to `evict_own_bridge` so a straggler holding the lease is evicted even when `ps` cannot show its identity. `enabled` prints each row a bridge serves (neither disabled nor parked) and exits 1 when there is none: what "is a gateway configured here" asks (health-check, runtime-health, the voice navigation tool). `promote INSTANCE --repo DIR --logs-dir DIR [--park]`, `park INSTANCE`, `park-legacy` and `unpark INSTANCE --repo DIR --logs-dir DIR` (`''` names the legacy row); `legacy-parked` exits 0 when the legacy row is parked, else 1. `update-token INSTANCE -` reads the new code from stdin, which keeps it out of the process list (`ps` shows every argument); a literal code in its place is for scripts. `set-primary` prints "reconnect it" when the new primary's bridge is running.
- Runtime API (Unix socket, JSON-RPC): `connection.list` (`{connections, capabilities}`, as over HTTP), `connection.known_servers`, `connection.add` (`{token}` previews; `{token, confirm: true, expected_server}` saves and starts the bridge), `connection.remove`, `connection.set_primary`, `connection.promote` (`{instance, park?}`), `connection.park` and `connection.unpark` (`{instance}`, `""` for the legacy row; promote answers `{connection, previous, kept, stopped_pid, launch, changed, relaunch_needed}`, park `{connection, stopped_pid}`, unpark `{connection, launch}`), `connection.park_legacy` (`{primary, parked, stopped}`), `connection.disconnect`, `connection.reconnect`, `connection.update_token` (`{instance, token}`). Every refusal by code (the table above) is `CONFLICT`, the same class the HTTP 409 carries.
- HTTP (`src/agent-api.py` on `127.0.0.1:7843`, the web client's transport; routes dispatch to the same units):

  | Route | Body | Answer |
  |---|---|---|
  | `GET /api/v1/connections` | — | 200 `{"connections": [rows joined with status, state, server_source, disabled, parked, legacy, identity fields; no secrets], "capabilities": ["legacy_readopt", "promote_keeps_lanes"]}` (`promote_keeps_lanes`: promote leaves the old primary running unless asked to park it) |
  | `GET /api/v1/connections/known-servers` | — | 200 `{"servers": [{"server", "connected", "instance", "primary", "disabled"}]}`; matched before any `<instance>` route (405 for another method, never a slug lookup) |
  | `POST /api/v1/connections` | `{"token", "confirm": false}` | 200 `{"preview": {...}}` |
  | `POST /api/v1/connections` | `{"token", "confirm": true, "expected_server", "added_by": "ui"}` | 201 `{"created": true, "launch": record, "connection": row}`, the bridge started (`launch` null for a disabled row); 200 `{"created": false, ...}` for an existing row, started when it was not running; 201 for a fresh code that re-adopts the legacy row's server into a named row; 409 `{"error": "mismatch", "server_from_token", "expected_server"}`, `legacy_primary_in_use`, `token_agent_mismatch` or `bridge_still_running` (nothing changed); 400 `{"error": ...}`; 503 `{"error": "vault_unavailable"}` |
  | `DELETE /api/v1/connections/<instance>[?force=1]` | — | 204; 409 `{"error": "primary"}`; 409 `bridge_still_running`; 404 |
  | `POST /api/v1/connections/<instance>/primary` | `{}` | 200 `{"connection": row}` (with `relaunch_needed`); 409 `{"error": "disabled_cannot_be_primary"}`, `legacy_primary_running` or `bridge_lease_indeterminate` (nothing moved); 404 |
  | `POST /api/v1/connections/<instance>/promote` | `{}` or `{"park": true}` | 200 `{"connection": row, "previous", "kept", "stopped_pid", "launch", "changed", "relaunch_needed"}`: the new row's bridge relaunched as primary and connected; the old owner's keeps running (`kept`), or with `park` is stopped and its row `parked`; 400 for a non-boolean `park`; 409 `disabled_cannot_be_primary`, `legacy_bridge_not_running`, `new_primary_not_started`, `new_primary_not_connected`, `promote_conflict`, `bridge_still_running` or `bridge_lease_indeterminate` (rolled back, primary unmoved); 404 |
  | `POST /api/v1/connections/<instance>/park` | `{}` | 200 `{"connection": row, "stopped_pid"}`; 409 `primary_cannot_park` or `bridge_still_running` (row unchanged); 404 |
  | `POST /api/v1/connections/park-legacy` | `{}` | 200 `{"primary", "parked": [instance], "stopped": {instance: pid}}`; 409 `no_primary` or `bridge_still_running` (rows stopped before it stay parked; rerun); 405 for another method |
  | `POST /api/v1/connections/<instance>/unpark` | `{}` | 200 `{"connection": row, "launch": record}`: `parked` cleared and the bridge started as a secondary; 404 |
  | `POST /api/v1/connections/<instance>/disconnect` | `{}` | 200 `{"connection": row}` (`disabled: true`, state `parked`, bridge stopped and left down across restarts); 409 `{"error": "primary_cannot_disconnect"}` or `bridge_still_running` (row unchanged); 404 |
  | `POST /api/v1/connections/<instance>/reconnect` | `{}` | 202 `{"launch": record}`; clears `disabled` and starts the bridge now; 409 `bridge_still_running` |
  | `POST /api/v1/connections/<instance>/token` | `{"token"}` | 200 `{"connection": row}` (secret replaced under the same `token_ref`, `disabled` cleared, bridge relaunched); 409 `{"error": "<code>"}` for `token_source_shadowed`, `token_server_mismatch`, `token_agent_mismatch`, `token_unverified`, `token_rejected`, `bridge_still_running`, `vault_unreadable` (nothing changed), `token_restore_failed`, `token_state_unknown`; 400 without a token; 404 |

  The legacy row (`instance: ""`, `legacy: true` in the list) is addressed by the fixed segment
  `legacy`, matched before any slug: `POST /api/v1/connections/legacy/unpark`, `.../legacy/promote`,
  and the rest, which answer as for that row (`legacy_row_unmanaged` where the table says).

### Authorization for the HTTP routes

  Every connections route, GET included, is behind one gate (`src/local_api_gate.py`,
  the same module the dashboard's mutation gate lives in), checked in this order:

  1. **Host** must name loopback (`127.0.0.1`, `localhost`, `[::1]`) on the service's
     bound port — a DNS-rebinding page puts another name here — else 403.
  2. **Origin** must be absent (a local tool, a same-origin proxy) or loopback, else 403.
  3. **Bearer** `Authorization: Bearer <token>` must match, always: `SUTANDO_API_TOKEN`
     when the operator configured one, else the per-install secret the service mints
     once into `<workspace>/state/agent-api.token` (0600, atomic). No bearer is 401 on
     all six routes, with no `SUTANDO_API_TOKEN` set as much as with one.

  Responses carry `Access-Control-Allow-Origin` only for a loopback Origin whose request
  passed the whole gate (echoed, with `Vary: Origin`), never `*`, and never on a
  refusal; the preflight grants a loopback Origin `GET, POST, DELETE, OPTIONS` and
  `Content-Type, Authorization` and grants nothing else. `check_auth` (the `POST /task`
  gate, which is open when `SUTANDO_API_TOKEN` is unset) is **not** enough here: a
  reconnected bridge runs tasks at the local tier cap, which defaults to owner, so a
  page that could add or reconnect a connection would run owner-tier tasks under an
  attacker's token. The web client must present the bearer; the desktop shell reads
  `state/agent-api.token` and supplies it, and until that ships the UI shows "needs
  the desktop update" instead of calling these routes.

`instance_for` keeps a slug within the bridge's 32-character limit by appending a short
digest to a long server name, so two long names never share a slug.
