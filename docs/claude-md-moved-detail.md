# Detail moved verbatim from CLAUDE.md (2026-08-17 context-budget diet)

## Windows task watcher

Claude Code 2.1.168 on Windows does not ship the `Monitor` tool. `src/startup.ps1`
therefore launches `src/task-dispatcher.ps1`, a `FileSystemWatcher` process that
atomically claims task files and invokes `claude --print`. The dispatcher gives
chat low latency while the long-running core retains scheduled/proactive work.
Each dispatched task is a separate subprocess, so continuity is stored per
channel through resumable Claude sessions rather than shared process context.

## Result-marker parser migration status

*Migration status: all four Python consumers conform, and the guard enforces it.*
`discord-bridge.py`, `dm-result.py`, `telegram-bridge.py`, and `slack-bridge.py` all
obtain marker grammar from `parse_markers()`, and `tests/bridge-marker-no-leak.test.py`
fails if any of them declares the grammar itself — matching the grammar in any regex
literal, so a renamed private parser cannot slip past. Telegram's `send_reply()` used to
compile its own `file|send|attach` regex and Slack declared the same regex dead at module
scope; both are gone. Add any new consumer to that guard when it starts handling markers.
A consumer may apply
only the actions its transport supports, but must NOT recognise, strip, or prioritise
markers with local regexes or `startswith` checks. Attachment-path authorization is a
separate concern owned by `src/send_allowlist.py`, applied immediately before the
upload sink. 
## Vault recipes

Moved verbatim from CLAUDE.md "Vault — secure secret storage" (2026-10-16 context-budget diet):

Python: import `get_vault_key`/`list_vault_keys` from `src/vault_intercept.py` (path-bootstrap snippet: [Vault python usage](#vault-python-usage)).

**CLI (for subprocesses):**
```bash
python3 skills/secret-vault/secret-vault.py list                           # list stored key names
python3 skills/secret-vault/secret-vault.py get KEY                        # print value
python3 skills/secret-vault/secret-vault.py env KEY1 KEY2 -- python3 x.py  # inject as env vars
```

If an integration needs a key that isn't in the vault yet, ask the user to send `vault set KEY value` via Slack or Discord — the bridge intercepts it securely before it touches disk. The command stands alone on its line: a name, then one word, or one text in quotes of any kind. In any other form nothing is stored, everything after the command is removed, to the end of the message, and the reply says how to send it. A value over several lines, such as a JSON key file, goes in at the computer: `python3 skills/secret-vault/secret-vault.py set KEY < file`. Anywhere else (web or desktop chat, voice, phone, SMS, the local API) the command stores nothing and is removed; there, the secret goes in at the computer too. The same goes for a scheduled prompt, a question between workers and a GitHub event: a prompt that explains the command by writing it out loses everything after it, at every run.

## Vault python usage

```python
import sys
from pathlib import Path

# Make the repo's src/ importable from any script stored inside this checkout.
repo = next(p for p in Path(__file__).resolve().parents
            if (p / "src" / "vault_intercept.py").is_file())
sys.path.insert(0, str(repo / "src"))

from vault_intercept import get_vault_key, list_vault_keys

keys = list_vault_keys()  # returns list of stored key names
api_key = get_vault_key("OPENAI_API_KEY")  # raises KeyError if not found
```

## Core liveness payload schema

Payload schema:
```json
{"host": "...", "pid": ..., "heartbeat_pid": ..., "started_at": ..., "last_beat_at": ..., "status": "...",
 "socket": "...", "session": "sutando-core", "locality": {"kind": "local|cloud", "host": "..."},
 "backend": "tmux", "tmux_binary": "/opt/homebrew/bin/tmux", "tmux_version": "3.6b", "tmux_server_version": "3.6b",
 "tmux_verified": true, "tmux_candidates": ["/opt/homebrew/bin/tmux"], "schema_version": 4}
```

For an explicitly selected non-Claude runtime, `pid` comes only from the panes
of the recorded socket and exact session; a same-named Claude process elsewhere
cannot supply it. Claude and unknown-runtime resolution retain the existing
name-identity fallback, which is not socket attestation. `heartbeat_pid` remains
the writer's PID, separate from the core PID.

This is foundation for the lease-based multi-core scheduler — workers consult
the alive directory to know who's available before assigning a claim. For
single-machine use today it also gives `health-check.py` and the dashboard a
cleaner liveness probe than scanning `pgrep -f claude`.

`backend` / `tmux_binary` / `tmux_version` / `tmux_server_version` / `tmux_verified` / `tmux_candidates` (schema 4): a tmux client **verified** to speak to this core's server — the first of the PATH `tmux` (what the launchers run) and `SUTANDO_TMUX_BIN` (what the app exports) that proves two facts with two commands — `display-message -p -t =<session> '#{version}|#{socket_path}'` must answer with the **server's own socket path** (tmux renders `#{session_name}` empty under `-t`, so the session is never taken from that output), and `has-session -t =<session>` on the **same binary** must resolve the observed session (an arbitrary executable that exits 0 is rejected; a `-V` that does not start with `tmux` records no version) — with its `-V`, and the version the **server itself** reports. Every probe the writer makes (session discovery, core pid) goes through that same client, so a protocol-refused PATH `tmux` beside a compatible exported one still finds the session. `restart.sh` and the Codex launcher's `--restart` run `core_heartbeat.py --stop` first, so an upgrade hands `.alive` to the new writer instead of keeping the old one (and its old schema) alive. Recorded because tmux versions with incompatible protocols cannot talk to each other, and a client that cannot connect reads a live core as absent; a reader starts from the recorded client instead of guessing. `tmux_binary` is a compatible client, **not** a claim about who created the server; when nothing speaks the fields are null and `tmux_verified` is false. The backend record is re-verified on every beat; the client the probes use is re-chosen at most once per beat (a hit is kept ~10 s, a miss retried every call). `--stop` signals only the writer(s) this checkout's own records name (its pidfile and `.alive`'s `heartbeat_pid`) after `ps` shows an interpreter running exactly this script — never an argv sweep — and both restart paths resolve that interpreter through `scripts/python-binary.sh`, failing closed with a warning when none resolves. A reader should still re-verify before trusting a recorded path — it may have moved. `pid` is the core's, `heartbeat_pid` the writer's (schema 3); `session` is the observed tmux session.

`locality` is the core's self-reported {kind: local|cloud, host} (Track 10) —
additive and informational; mtime remains the liveness signal, so readers that
don't know the field are unaffected.

`socket` records the tmux socket the core launched on (its own
`${SUTANDO_TMUX_SOCKET:-/tmp/sutando-tmux.sock}`). It's the **runtime-authored**
answer to "which socket?" — read by `sutando-config.sh runtime` so the
AgentRuntime descriptor reports the real socket (custom sockets included)
without trusting a foreign caller's ambient env.

## Durable per-host install state: `state/auth/`

`<workspace>/state/auth/` holds **per-host install/identity state**
that survives across upgrades and MUST NOT be wiped by transient-state cleanup
jobs (or by clear-on-restart logic that targets `state/*.json` generically).
Current contents (the protection is DIRECTORY-level — everything under
`state/auth/` is exempt, including additions after this list):
- `cloud-auth.json` — per-host cloud-side auth credentials
- `device.json` — per-host device identity (UUID + provisioning metadata)
- `ag2space.json` — enrolled agent identity (a stand_id source, beside the ag2space
  channel `.env`; `agent_identity.host_enrolled` sets stand_id only when they agree)
- `stand.json` — Stand record + OwnerBinding (owner-confirmed, 2026-08-23)
- `entrance-links.json` — verified EntranceLink records (I2)
- `owners-seen.json` — the owners the s.space gateway bridge has seen, each with when it was first recorded
  (append-only; a waiting owner message written before that, when another person owned the install earlier, is
  kept in `results/undelivered/` and its name carries `before-owner`)
- `task-hmac.key` — task-envelope trust root
- `devices/`, `pairing/`, `scp-tls/`, `scp-wss.token` — SCP device auth

Both are placed via M1 Part 2 (`scripts/sutando-migrate.sh`); pre-M1 they
were loose at workspace root, mistreated as transient JSON snapshots and
sometimes wiped. Treat `state/auth/` like `state/cores/<hostname>.alive` —
per-host, structural, never overwritten by newest-mtime resolution across
sources. Codex + Mini confirmed the destination + the exemption from cleanup
in #design 2026-06-02.
## Result-marker semantics (full detail)

Moved verbatim from CLAUDE.md "Task bridge" (2026-08-21 context-budget diet).
The bridge handles delivery specially when the result body STARTS with one of
these markers. Use them when multiple related tasks should produce ONE
user-facing reply instead of N separate ones:

- `[deduped: task-<other-id>]` — both voice (task-bridge) and Discord (discord-bridge) silently archive this task as done, no narration, no DM. Put the full reply in the other task's result file and put this marker in each superseded task's result. The canonical way to handle thread-consolidated replies (e.g. when voice over-delegates 3 tasks for the same continuation utterance — see `src/task-bridge.ts:527`).
- `[no-send]` — Discord bridge skips delivery for this task (still archives). Use when the task is internally handled but produces no user-visible reply.
- `[REPLIED]` — skip delivery because the answer was already sent through another path.
  A dedup holder with this marker counts as answered; it must not trigger a
  "delivered nothing" requeue or warning. This trusts the marker assertion,
  not an independently verified receipt. `[no-send]`, missing/empty results,
  and chained `[deduped:]` holders still require recovery; sender checks still apply.
- `[channel: <channel-id>]` — when this is the first non-empty line of the body, the bridge delivers the rest of the body to `<channel-id>` instead of the originating channel (and drops `thread_ts` since the post is moving threads). Discord ids are 17-20 digits; Slack ids match `[CDG][A-Z0-9]+`. Use when a task arrives in a noisy channel but the reply belongs somewhere else (e.g. #dev). Telegram silently drops it — no concept of "channels" on that surface.
- `[thread: <root event id>]` — a leading line, before or after `[channel:]` (or with no `[channel:]`, for the owner's DM): the s.space gateway posts a proactive body (`results/proactive-*.txt`) INSIDE that thread, through the same `thread_root` field `room_ops.py say --thread-root` sends (an `m.thread` relation built by the gateway). Only a whitespace-free id starting with `$` counts; any other value is ignored — the body is posted top level and the gateway logs the malformed marker. The marker is stripped from the posted body in every case, and bridges without threads (Discord, Telegram, Slack, dm-result) just post the stripped body. The root must be in the room the body is posted to: under `[dm-only]`, or when the leading lines name two different rooms (a voice result's own `[channel:]` under the origin's), the root is dropped, the body posted top level and the drop logged. On a task result the marker is stripped and ignored, except a voice task's result, which is forwarded as a proactive file and honoured. A skip marker (`[no-send]`, `[REPLIED]`, `[deduped:]`) belongs on the first line; placed directly after the leading markers (`[thread:]`, `[thread]`, `[reply:]`, a standalone `[dm-only]`) it is still a skip, the same verdict the broker reaches on the body it is sent, so nothing is posted. Directly after a `[channel:]` it is a skip too for the s.space gateway and voice (`parse_markers(..., skip_after_channel=True)` on the guarded body): nothing is posted to that room and the lease closes `no_send`. The team guard reads the plain `parse_markers`, where it stays text, so a non-owner's redirect-plus-skip is still withheld for owner review. The gateway's suppression journal reads the delivery verdict, so a guarded result it closes this way (a `[dm-only]` drops the redirect, so the guard does not withhold it) still gets its `suppressed-team-results/` record. Discord, Telegram and Slack still use the plain verdict. **Rule:** an update about a thread already in use carries `[thread: <root>]` so it stays in that thread; a new topic goes top level, with no marker. The root is the thread's first event (a task's `thread_root` header, or the `event_id` the root post returned).
- `[thread]` (bare, no id) — a task result's leading line that is exactly `[thread]` on a line of its own (indentation and trailing blanks allowed; `[thread]ing …`, `[thread] text`, or `[thread]` after another marker on the same line is prose and left alone; `neutralize_markers` quotes only the standalone form), in any order with `[channel:]`/`[thread:]`/`[reply:]` and after any skip marker: the s.space gateway adds `"thread": "ask"` to its ordinary `POST /v1/results`, and the broker answers in a new thread rooted on the task's own asking message. No event id is sent, so it can only thread on the message the task was asked in. An ask already in a thread is answered in that thread with or without it; the broker ignores the flag and posts a plain reply when the task has no source message, the body carries `[channel:]`, or the ask cannot root a thread (a broker that predates the field ignores it too). A `[channel:]` redirect drops the field. Everything else is unchanged: the tier guard runs first and the marker is read from the guarded body, attribution and the outbox/lease/idempotency path are the same, and attachments upload as before. Only `"ask"` is sent and backend#2138 defines it as valid, so a 400 for it is a bug to investigate: it parks like any other 4xx, with no re-post. It is stripped everywhere: on a proactive file, an orphan-recovered result, the voice task bridge (local and relay watchers: `stripVoiceControlLines` in `src/skip_marker_ownership.ts`, never spoken or logged; skip and ownership decisions read the raw body through `bodyIsSkipMarked`, which mirrors `parse_markers`: `[thread]` directly above `[no-send]`, `[REPLIED]` or `[deduped:]` is a skip in voice, gateway and broker alike) or any other bridge it has no effect. Wire contract: `docs/remote-gateway-protocol.md` `POST /v1/results`. **Rule:** threading a task answer is the agent's judgment — a side discussion of several messages that would crowd the main timeline is one example, not the list; when unsure, reply in the timeline.
- `[dm-only]` — privacy guard: suppresses any `[channel:]` redirect on the same body (regardless of marker order), so a body carrying private data can never be *redirected* out to a shared channel. It marks dm-only intent but does not by itself force a DM — that stays the consumer's job. In practice the private producer (the morning briefing's calendar + email) is emitted as a proactive result (`results/proactive-*.txt`), which every bridge already delivers to the owner's DM; `[dm-only]` reinforces that by guaranteeing no stray `[channel:]` redirect overrides it. **Detected anywhere in the body** — that is what makes the guard undefeatable by marker order, and over-triggering it fails safe. **Stripped only when the marker stands alone on its line**, before delivery and before voice speaks it; a marker mentioned inline in prose is detected but the text is delivered verbatim. Parsed by `result_markers.parse_markers`.
- `[file: /path]` / `[send: /path]` / `[attach: /path]` — Discord bridge extracts and attaches the file alongside the text body. On s.space, a task result's files are uploaded to the room the task came from, so a result that also redirects its text to another room with `[channel:]` sends no file: the reply says "I couldn't attach a file to this message." A proactive message (`results/proactive-*.txt`) is different: its files are uploaded after its text, to the room that text was delivered to.

Why private parsers are forbidden (incident history): private copies drift —
`discord-bridge.py` and `dm-result.py` each carried a regex that only matched
`/...` or `~/...` values, so a marker every other consumer stripped was
delivered to the owner as literal text. Guarded by
`tests/bridge-marker-no-leak.test.py`; see also "Result-marker parser migration
status" above and `docs/architecture-boundaries.md` "HTTP route boundaries".

## Workspace env-var deprecation + historic fallback anti-pattern

Moved verbatim from CLAUDE.md "Workspace contract" (2026-08-21 context-budget diet):

> The `$SUTANDO_WORKSPACE` env var is no longer honored for workspace resolution
> as of v0.8 / #1440; if set, it is still detected to fire a one-time deprecation
> warning and trigger one-time auto-migration via per-source sentinels (PR #1478),
> but the resolver ignores its value. Historic anti-pattern: bridges fell back to
> the script's repo root via `Path(__file__).resolve().parent.parent`, which
> polluted `git status` and — when invoked from an app-bundled `src/` symlink —
> stranded owner DMs in a bundle-tasks/ dir while the watcher polled
> workspace-tasks/.

Current policy + protection layers: `docs/workspace-config.md`.

## PR checklists

Moved verbatim from CLAUDE.md "Repo rules" (2026-10-16 context-budget diet):

### Creating a PR or issue

`CONTRIBUTING.md` is the canonical process and you MUST follow it. Before opening
a PR, read and adhere to its "Before starting a PR", "The PR body should answer",
and "After opening the PR" sections. The short checklist:

- Search existing open + recently-closed PRs/issues for duplicates (`gh pr list --search "closes #N"`)
- Confirm your git author email is GH-mapped — not `*.local` (macOS hostname auto-fill) or `noreply@anthropic.com` (Claude Code default). CLA-Assistant silently leaves the check PENDING on unmappable emails.
- Single concern per PR; no bundled refactors
- Confirm the bug exists on `upstream/main` before adding a fix
- **Paste before/after evidence** — the actual command output at the parent commit and at HEAD, not a description of it. This is the #1 change-request on this repo. Every claim in the body must be checkable from the diff or that output.
- **Live path (bridge / network / delivery loop / startup)?** Include a real post-restart round trip, not just unit tests — reviewers reject harness-only proof for these.
- **Stacked PR?** Name the parent and merge order; after the parent lands, rebase/update the child and rerun its full checks.
- Scan added lines for hardcoded host paths and inline path fallbacks; production code must use the repo's path helpers.
- **Ready? Send every ask at the same time**: the review, the slot or exception from whoever decides about merges, and the owner's card where his yes is needed (`ask-owner.py --kind merge --pr <link>`; it is merged only once approved)
- `license/cla` missing after a push or `update-branch`? It is SHA-bound and the auto-recheck comment is unreliable — **close+reopen the PR** is the retry that works. Full ABSENT-vs-FAILING triage: `CONTRIBUTING.md` → "Check the CLA status"

### Reviewing a PR

When you review a PR (including another agent's), you MUST follow `CONTRIBUTING.md`'s
"Reviewing PRs" section. In short:

- Be evidence-first: cite the commit, file, line, repro, or failing test. If you did not verify a claim, say so explicitly.
- Distinguish blockers from nits so the author knows what gates merge.
- Add evidence, not noise — don't stack a bare "LGTM" under an existing approval.
- APPROVE / REQUEST_CHANGES is a formal GitHub review action (`gh pr review`), not a Discord 👍 or a plain comment.
- Review the current head and, for a stack, the child-only layer plus cumulative interaction. Re-check CI and approval freshness after every update/rebase.
- Scan added lines for hardcoded host paths on every review; keep fixture exclusions token-specific so they cannot hide another real path on the same line.
- Once a requested change is verified fixed, dismiss or replace the stale REQUEST_CHANGES state. If it remains, cite the exact unresolved behavior.
- Merge only when the current head is mergeable, required CI + CLA are green, and it has the approvals the `main` ruleset requires. Never substitute a comment, bot recommendation, stale approval, or admin bypass.

## Chat-path task and result recipes

Moved verbatim from CLAUDE.md "Chat-path task tracking" (2026-10-16 context-budget diet):

**How:**
```bash
WORKSPACE="$(bash scripts/sutando-config.sh workspace)"
local _ts="$(date +%s)"
cat > "$WORKSPACE/tasks/task-chat-${_ts}.txt" << EOF
id: task-chat-${_ts}
timestamp: $(date -u +%Y-%m-%dT%H:%M:%SZ)
source: chat
interaction_type: message
channel_id: local-chat
user_id: ${SUTANDO_DM_OWNER_ID:-chat-local}
access_tier: owner
priority: normal
task: <concise description of what you're doing>
EOF
```

**When done:**
Write a result file using the same task ID (re-use the `WORKSPACE` from above).
**Write it atomically** — a drain can claim `results/task-*.txt` the moment it appears, so a file
built in place is published half-written. Use the publisher every in-repo writer uses (body on
stdin; staged beside the target, fsynced, renamed whole):
```bash
python3 src/result_publish.py "$WORKSPACE/results/task-chat-${_ts}.txt" << EOF
<result summary>
EOF
```

## Workspace resolution

Moved verbatim from CLAUDE.md "Workspace contract" (2026-10-16 context-budget diet):

**Resolution (every service reads the same):**

**Default:** the workspace lives at `<repo>/workspace/` (in-repo). To override, edit `sutando.config.local.json` (per-clone, gitignored). `$SUTANDO_WORKSPACE` is no longer honored as of v0.8 / #1440 — see [`docs/workspace-config.md`](workspace-config.md) for its deprecation behaviour and the repo-root fallback anti-pattern.

**Use the helper, don't reinvent the fallback:**
- Python: `from workspace_default import resolve_workspace` → returns a `Path`.
- TypeScript: `import { resolveWorkspace } from './workspace_default.js'` → returns a `string` (added in #821).
- Swift: `AppDelegate.workspace` property in `src/Sutando/main.swift` (added in #837 — split alongside `repoRoot` for code-adjacent paths).

## Per-channel pull namespace

Moved verbatim from CLAUDE.md "Task bridge" (2026-10-16 context-budget diet):

**Per-channel pull namespace** — `results/<channel-key>.task-{id}.txt`. The DEFAULT result filename remains `results/task-{id}.txt` for every task — keep using it unless you specifically need to push a result to a non-delegating consumer. Use the scoped form ONLY when a result needs to be claimed by a pull-side consumer that didn't delegate the work:
- phone → key built via `phoneCallKey(callSid)` → `phone-<safe(call-sid)>`

**Always go through the typed key constructor** (`phoneCallKey` in TS, `phone_call_key` in Python) — both the writer and the scanning consumer must agree on the prefix.

Helper: `src/result-channel-key.ts` (TS) / `src/delivery/channel_key.py` (Python). Why the scoped name slides past existing consumers, and how the phone drain claims it: [Per-channel pull namespace — existing consumers](#per-channel-pull-namespace--existing-consumers) "Per-channel pull namespace".

## Per-channel pull namespace — existing consumers

Moved verbatim from CLAUDE.md "Task bridge" (2026-09-21 context-budget diet):

> The per-consumer prefix is code-enforced (single helper, single source of truth) so cross-consumer namespace collisions are impossible regardless of what ID format a future consumer adopts.
>
> Existing consumers (`discord-bridge.py`, `telegram-bridge.py`, `slack-bridge.py`, `task-bridge.ts`, `agent-api.py`) all key off the legacy `task-{id}.txt` shape — specific tracked task_id or `task-*` glob — so a `<key>.task-{id}.txt` filename slides past them. The matching scan inside `skills/phone-conversation/scripts/conversation-server.ts` reads-and-deletes the file, then injects its body into the live Gemini session via the same `transport.sendContent` path the work-tool result drain uses.

## Core status wrapper

**Use the wrapper, not a `>` redirect.** A redirect truncates before it writes, so a reader polling
in that window sees a zero-length file — graceful-restart's `busy()` gate read that as "idle" and
authorised a kill (#3156). `scripts/core-status.sh` writes via temp-file + `os.replace`, so the swap
is atomic, and it stamps `ts` itself so a caller cannot omit or misformat it.

## Core liveness signal

Each running sutando-core writes `<workspace>/state/cores/<hostname>.alive`
every 30 seconds (started by `src/startup.sh` as a background process; source
at `src/core_heartbeat.py`). The file is per-host so multiple cores on
different machines coexist; mtime is the cross-host "is this core alive?"
signal (younger than ~90s → alive). On SIGTERM/SIGINT the .alive file is
unlinked so peers see a graceful shutdown immediately.

Payload schema + locality/socket field semantics: [Core liveness payload schema](#core-liveness-payload-schema).

## Session Continuity

On each context compaction, `src/session-handoff.sh` saves a snapshot to `<workspace>/session-state.md` (system status, recent commits, open PRs, quota, tasks). Read this file at session start to understand what the previous session was doing. It lives under the workspace (per the workspace contract), not the repo root.

The recent-conversation section comes from `src/context_resume.py`. Its `--turns`
limit counts cleaned, nonempty user/assistant turns (including tool summaries),
and its `--chars` limit counts the complete markdown payload, including role
prefixes and separators. Newest turns take priority and render in chronological
order.
A newest turn that exceeds the character limit is shortened with `[…truncated]`;
a budget too small for its role prefix and marker produces only `…`. The CLI adds
one final stdout newline outside the payload budget.

Both limits must be nonnegative. Zero emits no context (the CLI exits 1 with its
usual no-conversation diagnostic); a negative limit exits 1 with a limit error.
The reader retains at most the requested number of cleaned turns while scanning
the full transcript. This bounds retained turn count, not transcript scan time or
the memory needed to parse an individual JSON line. Shared transcript-cleaning
rules and session-state publication are unchanged.

## Voice session context

Moved verbatim from CLAUDE.md "Task bridge" (2026-10-16 context-budget diet):

**Voice session context.** Voice-agent's Gemini context window rolls off after ~10 minutes of turns; voice forgets specifics like "the post" or "Mini Draft A" that landed earlier in your session. Whenever you make a durable decision the voice agent may need to reference later — picking a draft, writing text to clipboard for a pending paste, committing to an active task — update `state/voice-session-context.json`. Schema:
```json
{
  "updated_at": "<ISO ts>",
  "active_drafts": [{"name": "...", "summary": "...", "path": "..."}],
  "pending_action": {"kind": "paste|review|other", "what": "...", "where": "..."} | null,
  "last_results": [{"task_id": "...", "subject": "...", "ts": "..."}]
}
```
Keep `active_drafts` and `last_results` to ~3 entries each (drop oldest). Voice can call the `recent_context` tool to read this file when it senses confusion ("what was the post?" / "what's pending?"). Per Chi 2026-05-13.
