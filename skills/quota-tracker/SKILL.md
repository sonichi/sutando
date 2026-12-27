---
name: quota-tracker
description: "Track Claude Code quota usage via Anthropic API rate limit headers. Shows 5h and 7d utilization, reset times, and quota status. Works with both subscription and API key auth."
---

# Quota Tracker

Monitor your Claude Code quota in real time by intercepting Anthropic API rate limit headers.

## When to Use

- "How much quota do I have left?"
- "Am I close to the rate limit?"
- "When does my quota reset?"
- Before starting expensive tasks

## How It Works

A credential proxy sits between Claude Code and the Anthropic API. It reads `anthropic-ratelimit-unified-*` headers from every API response and writes quota state to a JSON file.

Without the proxy, the status line recorder writes the same file from Claude Code's own reports (next section). Both sources write one record; the newest write wins.

## Without the proxy: the status line recorder

On by default. At every Claude session launch (the core and each pool worker), the skill's `on_session_config` hook (`scripts/install-statusline.py`) writes two entries into that session's config-dir `settings.json`:

- `statusLine`: `scripts/statusline-record.py`, refreshed every 60 seconds. It reads the status line input's `rate_limits.five_hour` / `seven_day` (`used_percentage`, `resets_at`) and records them through `src/quota_record.py`, with `source: "statusline"`, the proxy's field shape and synthesized `anthropic-ratelimit-unified-5h/7d-utilization` and `-reset` headers. An observation older than the record on disk is dropped, so an idle session cannot overwrite a newer one. The observation time is the session's last API reply: the newest provider-served turn in the tail of its transcript or of its newest subagent transcripts. The transcript's last change is not used, since queued messages, hooks and titles move it with no reply while the status line re-renders the last numbers it holds. A transcript with no reply in reach files nothing; a status line input whose transcript is not named or does not exist is dated now. An entry holding a window a reply dated is marked `dated_by: "reply"`, and `reply_dated` keeps each such window's last reply-dated `utilization`, its `resets_at` and that reply's time (`at`); a reading no reply dates leaves them as they are. A lower percentage than that for the same window (resets within 60 seconds) is refused while the window is still open, because usage only grows within a window. Only that window is refused: it keeps its stored figure, and the other one is still recorded when it is newer (a later reset, or more used), which moves `last_checked`. `checked_at` then keeps the time the refused window's stored figure was read (a window it does not name was read at `last_checked`), and readers take the record to be as old as its oldest window, or as its file when that is older (the loop cadence limits the two apart: 30 minutes for the file, 45 for the reading). A standing rejection stays until a reading with no refused window clears it, whatever `rejected_until` says: the status line never names the window a request was rejected for. A window with another reset time is another window and is not held to this, so an early reset by the provider is recorded. Each write is keyed by the writing session's login, a digest of the non-secret `oauthAccount` identity in its config dir's `.claude.json`. The top level is the core's login only, and every login's latest entry is under `accounts`. An entry is continued only from the same login's earlier entry: after a login change in one config dir, the old login's numbers and rejections are not carried over. A session with no `oauthAccount` is recorded under a digest of its config dir, as advisory only: it never becomes the top level, never seeds or clears anything, and no reader uses it. Readers trust a status line record only when its `account` matches the account the core's config dir is signed in to now. A worker signed in to another account never changes the core's numbers, and its rate-limit stop never marks the core rejected; a worker on the core's account updates them.
- A `StopFailure` hook (`matcher: rate_limit`, `scripts/stopfailure-record.py`): a turn that ends on a rate limit appends a 429 to `recent_rejections` (the newest 20 are kept) and marks the record rejected. The rejection holds until the same login observes, after the rejection's timestamp, a reply whose numbers moved with every window under its limit; an older observation, a re-render of unchanged numbers, or a record not bound to a login never clears it, and readers refuse a status line record with a 429 at or after its own observation. Turning the recorder off restores the saved status line, reads the settings back, and only then removes the saved copy.

If the config dir already had a status line, the installer saves it beside that settings file as `quota-statusline-passthrough.json` and the recorder pipes the same input to it and prints its output unchanged; otherwise the recorder prints a short line (model, 5h and 7d percentages). Turning the recorder off puts the saved status line back.

Config (`manifest.json` `config`; env overrides):

- `QUOTA_STATUSLINE_ENABLED` (default `true`): `false` removes the recorder and hook at the next launch, and routes sessions through the proxy again.
- `QUOTA_STATUSLINE_PASSTHROUGH`: a status line command to pass through to instead of the saved one.

With `source: "statusline"`, the readers (`src/quota_availability.py`, health-check's `credential-proxy` and `quota-telemetry` rows) treat a missing proxy as expected, not as a failure. `quota-telemetry` warns when the record's `last_checked` is more than 10 minutes (the gate's freshness window) older than the core's last recorded work.

What it gives up compared with the proxy:

- no pre-send `rejected` or overage status: the headline is `allowed` until a StopFailure says otherwise, and no `overage-status` is recorded;
- only 429s, from StopFailure; other upstream rejections are not recorded;
- percentages only to the precision Claude Code reports (often whole numbers);
- nothing for API-key, Bedrock or Vertex logins (Claude Code sends no `rate_limits` there);
- a refresh only when a session on that login gets a reply; between replies the record ages and goes stale as usual.

## Model-scoped weekly lanes from `/usage`

The status line reports only the 5-hour and 7-day windows, and either can be absent. Claude Code's `/usage` screen also lists a weekly limit per model (for example `Current week (Fable)`). `claude -p` gives the same rows locally, with no model turn and no tokens, in two ways (both marked experimental, so their shape may change). The first is the control request `get_usage` with `skip_behaviors`, sent on stdin (`--input-format stream-json`): the plan rows only. The second is `/usage` as a prompt, answered by an assistant message carrying `usage_report` (`SDKUsageReport` in the Agent SDK reference); it also reads every transcript of the last seven days, which on a machine with large transcripts can outlast the time limit, so it is asked only when the first is refused, not answered, or answered without a usable row. The report's `rate_limits.limits` rows have a `kind` (`session`, `weekly_all`, `weekly_scoped`), a `percent`, a `resets_at` and, on a scoped row, `scope.model.display_name`.

- **Who fetches.** Each subscriber session's status line (a render whose input has `rate_limits`) checks a small per-account state file, `state/quota-usage-report/<account>.json`, and when a fetch is due starts `scripts/usage_report.py` detached; the render never waits. The fetch takes the account's lock, runs `claude -p` with `get_usage` once (then `/usage` if that gave no usable row; never after a timeout, nor when the first was rate limited or could not read the limits, since it asks the same endpoint) from an empty temporary folder with only `PATH`, `HOME`, `USER`, `LOGNAME`, `LANG`, `TMPDIR` and the session's `CLAUDE_CONFIG_DIR`, with `--tools ""`, `--max-turns 1`, `--no-session-persistence`, `--strict-mcp-config` and `--setting-sources project`, so no user hook, MCP server or saved session is involved (managed settings still apply). It never reads a credential: Claude Code uses the config dir's own sign-in. The core and every pool worker on its own account are covered by their own sessions' status lines, with no restart.
- **Cadence.** At most once per `QUOTA_USAGE_REPORT_INTERVAL_S` seconds per account (default 600, never below 300). A failed fetch (no report, a report without rows, a request that took over 60 seconds) waits the interval, then twice it, up to 2 hours; a success resets that. `/usage`'s own endpoint is rate limited, and a rate-limited answer is a failed fetch. A session that moved in place to its folder's new account fetches once at that move, whatever the interval.
- **Why a fetch failed.** The account's state file keeps `last_failure` until the next success: `at`, and in `attempts` one entry per request tried, with `request`, `reason` (`timeout`, `exit`, `refused`, `no_answer`, `not_started`, `usage_not_read` (the account has plan limits, but the CLI could not read them just now, for example because it was rate limited), `no_usable_row`, `no_binary`) and, when there is one, `exit_code`, `error` (what the CLI answered) and `stderr`. Those two are words from a fixed list (`ERRORS`: `not signed in`, `rate limited`, ...) or `unknown error (<n> characters)`; the CLI's own text is never stored. An answer with usable rows counts whatever the exit code. One that lacks a model's line, or gives it no number, is recorded with `note: {"at", "reason": "no_model_row"}` (always so on a plan with no per-model limit).
- **What is recorded.** `src/quota_record.py` files the rows under the session's account as the entry's `usage_report` block: `weekly_scoped` (model name as the report gives it, used percentage, reset), `weekly_all`, `session` when present, `weekly_scoped_kept` (the last value of a model this answer had no usable line for, with its own `read_at`, until its window resets), the read time and a staleness bound of three intervals. A used percentage above 100 is stored as 100 (the limit is reached); a negative or non-finite one, an unknown kind or a malformed row is skipped; a model name keeps only letters, digits, spaces, dots and hyphens. A report with no usable row writes nothing and counts as a failed fetch. A status line write carries the block across, unless the block's all-model week and the reading's 7-day window are both open and end at different times: those are two accounts' numbers, and such a report is not filed beside that window either.
- **Who reads it.** `src/quota_status.py` `scoped_lanes()` returns the lanes of a block read within its bound whose window has not reset, most used first; anything older is never sent or used as current. `quota_status.py show --scoped` prints older ones as `weekly_scoped_last`, each lane with its own `read_at` and `age_s`, for a person to read; no decision and no heartbeat uses them. Dropped in both is a block read before the session moved to the account or one whose week is another account's than the entry's own 7-day window. While the core is between two accounts, no block is served at all. A `session` row fills the 5-hour window only when the status line did not report one. `read-quota.py` shows the most-used lane as the top-tier weekly lane (`7d-oi window (<model>)`, `utilization_7d_oi` and `model_7d_oi` in `--json`) when the proxy's `7d_oi` header is absent, so `quota-tier.py` can bind on it. The status line's own short line adds `<model> <used>%`. The block the heartbeat sends (`quota_status.read`, `read_worker`) shows the 7-day figure of a fresh, newer usage report (with its 5-hour row when that is newer too, and `last_checked` the older shown figure's time) while no limit stands and the stored figure is not used up; the account choice and every time an account comes back read the stored figures.
- **Config.** `QUOTA_USAGE_REPORT_ENABLED` (default `true`) turns the fetch off. `QUOTA_SCOPED_WEEKLY_PUBLISH` (default `true`) adds the lanes to the heartbeat block (below); `false` leaves them out.

## Which account a record is

A record's `account` is an opaque digest (status line) or its `acct_` label (proxy), which is what decisions match on. Beside it each record carries `identity`: `email`, `organization`, `organization_type`, `organization_role` (each only when the CLI's `oauthAccount` has it) and `label`, the text to show a person. The label is `<email> · <organisation name>`; without an organisation name it uses a short form of the organisation id (`<email> · org 1a2b3c4d`), so two organisations under one sign-in address never share a label. One function owns the rule, `account_identity` in `src/claude_account.py`; `src/quota_record.py` stamps it on the live record and on that login's entry under `accounts`, and the proxy stamps the same fields by the same rule (both run `tests/fixtures/account-identity.parity.json`). Only those identity fields are read; no token is.

A record written before identities existed has no `identity`: it stays valid, reads as `unnamed`, and is named the next time its own login writes. No name is guessed for it. The digest, the `acct_` label and what `record_for_account` matches on are unchanged.

Who is shown a name. A name is an email address and an organisation, so it is shown only where the reader is the owner at their own machine, as `<label> (acct_xxxxxx)` (`quota_availability.account_display`):

- `read-quota.py --accounts`: one line per recorded login. `*` marks only the row of the login the core is signed in to now (`claude_account.core_account`, the source `trusted_record` uses). After a login change and before the new login's first reading, no row is marked and a line says the current login has no reading yet; the earlier logins stay listed.
- The status line recorder's own short line, in the session's terminal. When the core's or a pool worker's launch account (its launch record, `core_limit_hold.session_account_change`) is known and its folder is now signed in to another, the line depends on which sign-in the session uses. With a stored sign-in file in the folder the session keeps its launch account, so the line names it by its recorded label and the restart that switches it (`<launch label> · restart to use <folder's label>`), or `previous account · restart to switch` when the quota record has no label for that account. With none, the session takes the folder's sign-in with its next request: the line reads `<label of the account it is on> · next request uses <folder's label>`, and names the folder's account with no hint once two requests have finished since that switch was first seen (the status line input's `cost.total_api_duration_ms` grew twice). The line alone is a hint: the session's readings and rate limits are filed under neither account until it is confirmed on the folder's account. That takes two things: the folder's sign-in has read the same for 15 minutes (`core_limit_hold.MOVE_SETTLE_S`, counted from its last change, so a change back starts it over), and the session's transcript ties what it shows to its own request: the last served reply names (`requestRef`) the newest request the transcript records as started (Claude Code's `api-request` entry), and that one started after the 15 minutes. The 15 minutes only withhold: they prove no account, and neither does a finished request or any usage window. After a change every reading is held to that tie, not only the first, so a reading while a request is under way, or after an older request answered last, is not filed. A transcript that records no request starts leaves the session unconfirmed until it restarts. Each window of a reading is decided by its own evidence: one the folder's account has on record must end at the same time, or the whole reading is withheld; one it has none on record for is left out of what is filed while it still ends when the session's did before the change. Agreement in one window says nothing for another, and no percentage is used to decide an account. A rate limit after a change is judged by the failure's own entry in the transcript, never by when it is looked at: the entry's parent chain is followed back to the prompt that began its turn, and the limit is the folder's account's only when that turn began after the 15 minutes (`core_limit_hold.limit_failure_turn`), so every request of the turn started under the folder's present sign-in. A failure from an earlier turn, one whose chain reaches no prompt, one a served reply has followed, or one with no entry at all stays unattributed however late it is seen: it is filed under no account. A session that is neither the core nor a pool worker is held to the same from the first change of its folder on record. What cannot be read is withheld; no account is a default: a launch record or a folder sign-in that is there and cannot be read is an error, never 'no change', a session with no launch on record is judged by its folder's recorded changes, and an entry for the folder in the switch record that is not whole (an account, a generation and a time), or a switch record that had to be written anew, is a lost history: every session launched before it stays unconfirmed until it is launched again, whatever its transcript shows. The switch record carries one random id for its whole history, which stays through ordinary changes; a launch record keeps the id it found. Each folder's entries carry a lineage id in the same way, new for an entry written anew for that folder alone. A session can be confirmed after a change only in the history and the lineage its launch found: one launched in an earlier history, or under a record that has since vanished, or before the record had an id, waits for its next launch. Such a limit still holds the session and reaches the owner (the launch gate reads the session's own transcript and limit screen), but an unattributed limit marks no account as limited and starts no automatic account move (`limit_switch` answers `unattributed`). No session's write changes the record's top level while the core is unconfirmed. With no launch account on record, or in any other session, it names the folder's account as before. Only digests are compared.

Not named, on purpose: every dashboard response (it has no owner authentication, so `get_quota_status` strips each `identity`, top level and under `accounts`, whatever the bind, and the tile shows the `acct_` label), `read-quota.py`'s default and `--json` output (the self-diagnose bundle and the proactive loop capture it), the `quota_status.v1` block sent to s.space, the recovery record, and health-check details.

Because the record names a sign-in address, both writers replace `quota-state.json` atomically with an owner-only (0600) file, which also tightens a wider file already on disk. The quota history and burn history hold numbers only.

## Sessions call Anthropic directly

This is the default after upgrading, for new and existing installs alike, and there is no fallback to the proxy. A session that worked through the proxy may have no login of its own, because the proxy injected the credential. If so, you are asked to sign in: health-check's `claude-sign-in` row fails, naming the config dir, and your DM gets one message a day until it is signed in. The message carries the exact command to run in a terminal on this computer, for example:

```bash
CLAUDE_CONFIG_DIR='<config dir>' claude auth login
```

Follow the link it prints and sign in; the next session launch picks the login up. The check (`src/claude_signed_in.py`) runs `claude auth status --json` with the environment the direct session gets and counts only exit 0 with `"loggedIn": true`; a probe that times out (8 seconds) or a missing `claude` is unknown and sends no message. Config dirs are probed four at a time, and the daily message markers are removed after 7 days. It never changes routing and never reads a credential.

With the recorder on, Sutando's Claude sessions (the core and every pool worker) no longer go through the credential proxy. The core and worker launchers (`src/agent/claude/cli/session-launch.sh`) and `src/startup.sh` drop an `ANTHROPIC_BASE_URL` that points at the local proxy (`http://localhost:7846`, `127.0.0.1` or `[::1]`), in the launcher and in the session's own environment, and no longer set it. A base URL the owner set to anything else is left alone.

- The proxy's shared-credential role no longer applies to these sessions: each one uses its own config dir's login. On a host where workers run in the core's config dir, that is the core's login for all of them.
- The credential-proxy launch agent (`com.sutando.credential-proxy`) is turned off automatically once it is verifiably unused. At each session launch, `scripts/proxy_retire.py` (run by the session-config hook) runs `launchctl bootout` only on complete positive evidence, when all of these hold:
  - status line tracking is on;
  - every process this user owns was enumerated (`ps -U <uid>`), not only `claude`, and none carries the local proxy as `ANTHROPIC_BASE_URL` (an SDK or node client counts too); nor does `env` in the settings a live Claude process runs under (its config dir's `settings.json`, its project's `.claude/settings.json` and `settings.local.json`). A process list that exits non-zero (a signal or timeout included), prints diagnostics, comes back empty or has a row without a PID and command, and an environment, working folder or settings file that cannot be read, each keep the proxy, since an idle session can hold no connection and still point at it;
  - a clean `lsof` read (no diagnostics, well-formed rows) finds no established connection on port 7846; only lsof's own no-match (exit 1, silent) counts as none, and any other exit, a signal or a timeout is unknown; an empty result never outweighs a failed process read;
  - a fresh status line record exists for the core's account.

  The plist stays in `~/Library/LaunchAgents/`. The job is per user, so the intent is recorded per user, in `~/Library/Application Support/Sutando/credential-proxy-retire.json`: `retiring` before the bootout, `retired` once the port stops listening. Nothing is signalled, by PID or by name. Retirement and the opt-out route hook share one per-user lock beside that file (`credential-proxy-retire.lock`). The route hook holds it from starting the proxy through its port wait, and never proceeds without it. It waits up to 25 seconds, which covers a retirement running in a config hook that is killed after 10. Once it holds the lock, it reads the job state again, so a retirement that just finished is undone. If it still can't take the lock, or can't open the lock file, it starts nothing and claims nothing: the launcher's own port check decides, and a session with no listener runs unrouted with a warning. Retirement re-checks every condition while holding the lock, and keeps the proxy for that launch if it can't take the lock within 3 seconds. If the port is still served after the bootout, the retirement stays unconfirmed and is logged. The next run reconciles a `retiring` intent: a job loaded again means the bootout didn't take (`kept`); an unloaded job whose port is quiet is confirmed `retired`. When the proxy is kept, the agent keeps running and the reason, naming the client still using it, goes to the launch log and `state/quota-proxy-retire.json`. `python3 scripts/proxy_retire.py --dry-run` shows the decision without acting. Health-check does not fail when the proxy is down and the quota record comes from the status line. While sessions go direct, `src/startup.sh` neither installs nor starts the proxy; it leaves a loaded job alone, since retiring it is this step's call. With the recorder on and nothing still using the proxy, a running proxy that is out of date or reports an exhausted credential is shown as `ok`, unused, with that state as information.
- To route through the proxy again, set `QUOTA_STATUSLINE_ENABLED` to `false` (env, the host's `.env`, or the skill's `manifest.json` `config`) and restart the sessions. This also removes the recorder and puts back the saved status line. Before that first launch decides its routing, `scripts/route-proxy.py` (the skill's `on_session_route` hook) makes sure the proxy launch agent runs, and waits for its port to listen, so the session is routed through the proxy from its first launch, never left with neither proxy nor recorder. A loaded job is left running; an unloaded one is bootstrapped from its plist, whoever unloaded it (this skill's retirement, `restart.sh --stop-only` or a manual `launchctl bootout`); with no plist installed, `src/install-credential-proxy-launchd.sh install` runs.
- To keep the proxy off, set `CREDENTIAL_PROXY_ENABLED` to `false` (env, or the skill's `manifest.json` `config`; default `true`). That is the only owner-off signal: the session launch then never starts or installs the proxy, and `src/startup.sh` doesn't either. Sessions are routed direct even if a proxy is still running: the launchers drop a local-proxy `ANTHROPIC_BASE_URL`, from the launcher and from the session's tmux environment, and keep any other base URL. It does not stop a running proxy; `bash src/install-credential-proxy-launchd.sh --uninstall` does. With tracking off and the proxy kept off, sessions call Anthropic directly with no quota tracking.
- Known limit: a long-lived process started with the old proxy URL as `ANTHROPIC_BASE_URL` keeps retirement off until it exits, since it still points at the proxy. `lsof` diagnostics on stderr (for example a warning about an unreadable mount) also keep it, by design.
- Known limits for opting out (tracking off). None of these has been checked live; the tests cover them with stubs.
  - **A race with a retirement.** Tracking is turned off for one launch while another launch, with tracking still on, is retiring the proxy at the same moment. The new launch can be pointed at the proxy just before the retirement stops it. That session is already routed through the proxy, so it recovers once the proxy runs again: the next opted-out launch starts it, or `launchctl kickstart gui/$(id -u)/com.sutando.credential-proxy` does at once.
  - **The route hook's 40-second limit.** On a slow first install, reading the job, running the installer and waiting for the port all share that one limit, so it can trip with no retirement involved. A wait for the lock behind a retirement adds to it. When it trips, that one session starts unrouted and its quota goes untracked. The launcher logs its warning when a job is loaded but its port never listens; if the hook was stopped before any job was registered, there is no warning.
  - **A session that started unrouted stays unrouted.** The launcher sets the proxy address only at launch, so restarting the proxy doesn't help it. Once the proxy is listening, relaunch that session. If the job is loaded, `launchctl kickstart` starts the proxy. If the install never registered a job, there's nothing to kickstart: run `bash src/install-credential-proxy-launchd.sh install`, then relaunch. Later launches are routed once the proxy is up.

## The quota in the s.space agent sidebar

On by default. The gateway bridge sends the core's quota to s.space as `health.quota` on its existing heartbeat (`POST /v1/heartbeat`, capability `quota_status.v1`), next to `health.recovery`, so the agent sidebar can show it. The block is built by `src/quota_status.py` from a record of the core's own login, by the rule the recovery state and the limit hold use (`quota_availability.record_for_account`): a status line record only for the core's current login, a proxy record only when its `acct_` label is that login's (an unlabeled proxy record only while the core's account is unreadable). Another login's record sends no block. It carries only:

```json
{"v": 1,
 "five_hour": {"used_pct": 42.0, "resets_at": 1795190400},
 "seven_day": {"used_pct": 7.0, "resets_at": 1795600000},
 "limit_state": "allowed",
 "last_checked": 1795176000}
```

and, when limited:

```json
{"v": 1,
 "five_hour": {"used_pct": 100.0, "resets_at": 1795190400},
 "seven_day": {"used_pct": 7.0, "resets_at": null},
 "limit_state": "rejected",
 "resumes_at": 1795190400,
 "last_checked": 1795176000}
```

Times are epoch seconds. `limit_state` is `allowed`, `overage` or `rejected`. `resumes_at` is omitted when the state is `allowed`; otherwise it is present, and null when no reset time is known. A window the record does not name is left out. A window's `resets_at` and the block's `last_checked` are null when the record does not carry them. `used_pct` is not clamped: in `overage` it can exceed 100, and a consumer may clamp it for display. No account digest, other login's numbers, headers, rejection ledger or model is sent. The full heartbeat examples are `contracts/quota_status.v1/heartbeat.json` (allowed) and `heartbeat-limited.json` (limited).

- The block changes when a used percentage moves by at least 1 point or the limit state flips, and is otherwise refreshed at most every 5 minutes; a change sends a heartbeat early, nothing else does. The status line never sends anything.
- A failed read keeps the last block; a broker that refuses a block carrying `weekly_scoped` (400/422) gets the same beat at once with the block without the lanes, and blocks without them for an hour, after which the lanes are tried again; a broker that refuses the block without lanes gets beats without it for an hour.
- A pool worker's own lane sends its worker's block instead. A worker on the core's Claude folder follows that folder's sign-in, so it sends the core's block, whatever its launch record says. A worker on a Claude folder of its own sends the record of the account its current run was launched on (`core_limit_hold.seat_launch`: only a launch record naming that run's incarnation id), the top level when it is that login's, else its entry under `accounts`, by the same trust rule; with that account unknown or without a reading it sends none. A Codex worker sends none. The block and the run, account and folder it belongs to are read together; it is replaced at once when any of them changes, and nothing is held while they are unknown or change mid-read.
- Not sent from a Codex core or a standalone Sparrow.
- `QUOTA_STATUS_PUBLISH` (`manifest.json` `config`, default `true`; env overrides): `false` stops it at the gateway's next start.

- With `QUOTA_SCOPED_WEEKLY_PUBLISH` on (default `true`; read at the gateway's start), the block also carries `weekly_scoped`: each fresh model-scoped weekly lane, most used first, as `{"model": "<the report's display name>", "used_pct": 41.0, "resets_at": 1796547600}`. It is left out when there is none. A lane added, removed or moved by 1 point counts as a change. Example: `contracts/quota_status.v1/heartbeat-scoped.json`.

- When no block is sent because the core is between two accounts (its Claude folder's sign-in changed under it and the session is not yet confirmed on the new account), the beat carries `health.quota_state` instead, with capability `quota_state.v1`: `{"v": 1, "state": "unconfirmed", "reason": "account_changed"}`. Never beside a block, never with an account name. It also carries, only while the last heartbeat answer lists `quota_state.account_reading` in `accepts` and the folder's account and switch generation are unchanged at the moment of sending, `account_reading` (`quota_status.account_reading`): the current reading of the account the folder is signed in to, `{"scope": "account", "checked_at", "five_hour"?, "seven_day"?}` with `used_pct` and `resets_at` per window, from that account's own entry in the quota record, read within 10 minutes, windows not yet reset. It is the account's, not the session's: no limit state, no resume time, and nothing that holds, resumes or switches work reads it; the session's own readings are still withheld until it is confirmed. A worker on the core's Claude folder sends the core's. A broker that refuses it (400/422) gets the same beat at once without it, and beats without it for an hour; one that refuses only `account_reading` gets the state without it, and beats without the field for an hour. Examples: `contracts/quota_state.v1/heartbeat-unconfirmed.json`, `heartbeat-unconfirmed-with-reading.json`.

`python3 src/quota_status.py show` prints the block as it would be sent now (`show --scoped` with the lanes), or that object when it is why there is none.

## Quick Check

```bash
# Read current quota state
cat quota-state.json
```

Output includes:
- `anthropic-ratelimit-unified-5h-utilization` — % of 5-hour window used
- `anthropic-ratelimit-unified-7d-utilization` — % of 7-day window used
- `anthropic-ratelimit-unified-5h-reset` — when the 5h window resets (epoch)
- `anthropic-ratelimit-unified-7d-reset` — when the 7d window resets (epoch)
- `anthropic-ratelimit-unified-status` — "allowed" or "rejected"

`limit_state` is `allowed`, `overage` or `rejected`. `overage` means a limit window is rejected but `anthropic-ratelimit-unified-overage-status` is `allowed`/`allowed_warning` and no 429 has landed since: the core is serving on extra usage, so `available` stays `true`. Clients read this field rather than re-deriving it from the headers; the rule is `classify_limit_state` in `src/quota_availability.py`.

`recent_rejections` is a bounded ledger (newest 20) of upstream responses the proxy forwarded with a 4xx/5xx other than 401 — `{ts, status, path, snippet, model, user_agent, peer_port, account}` — the proxy serves every seat on the host, so the client fields are what make a rejection attributable; the probe counts only entries for this core's own model (`SUTANDO_CORE_MODEL` or `core-runtime.json`) and counts every client when that is unknown. `account` (on a rejection and on the record) is the `acct_` label of the credential the request was sent with, present only when the proxy took it from its config dir's own keychain item; a rejection counts toward the limit state only on a record of the same account (`record_rejections` / `boundRejections`), a model-less request keeps `last_request` only from a record of the same account, and the recovery state and limit hold act on the record only when it is labeled with the core's signed-in account (`record_for_account`; while that account is unknown, only an unlabeled record, and the resulting hold is marked `account_unread` so it does not bind an account read later). It survives the per-response header rewrite, and `health-check.py`'s `core-request-rejections` probe warns on one inside 15 minutes and fails on five inside an hour, so a credits/overage rejection that leaves every unified-status header `allowed` still reaches the owner.

## Setup

### 1. Start the credential proxy

```bash
npx tsx "$SKILL_DIR/scripts/credential-proxy.ts"
```

This starts on port 7846 and reads OAuth credentials from macOS keychain.

### 2. Route Claude Code through the proxy

```bash
ANTHROPIC_BASE_URL=http://localhost:7846 claude ...
```

Or add to your voice agent's launchd plist:
```xml
<key>ANTHROPIC_BASE_URL</key>
<string>http://localhost:7846</string>
```

### 3. Read quota state

```bash
python3 "$SKILL_DIR/scripts/read-quota.py"           # human readable
python3 "$SKILL_DIR/scripts/read-quota.py" --json     # machine readable
python3 "$SKILL_DIR/scripts/read-quota.py" --gate     # exit 1 if exhausted, not routed, OR stale
python3 "$SKILL_DIR/scripts/read-quota.py" --accounts # every recorded login, named by email and organisation
```

## Requirements

- macOS (reads OAuth from keychain)
- Claude Code logged in (subscription or API key)
- Node.js with tsx
