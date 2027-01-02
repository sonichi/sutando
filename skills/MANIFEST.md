# Manifest-loaded skills

Sutando's skill system has two shapes. Most skills are invoked through Claude Code's slash-command surface (`/skill-name`) or as standalone scripts. A subset are **manifest-loaded skills** that contribute *tools* directly into the agent's runtime tool table — so they appear alongside the built-in inline tools and Gemini can call them like any other function.

This doc covers the manifest-loaded path: what it is, how it works, who consumes the tools, how to add one.

## What it is

A manifest-loaded skill is a directory containing:
- `manifest.json` — declares the skill, its access tier, and (optionally) a tools entry point and config block
- `tools.ts` (if `manifest.tools` is set) — exports `tools: ToolDefinition[]`, picked up at agent startup
- optional `server.py` / `start.sh` / other runtime infrastructure the tools rely on

At voice-agent startup, `loadSkillManifestTools()` in `src/inline-tools.ts` scans `<repo>/skills`, `<workspace>/skills`, the optional `$SUTANDO_MEMORY_DIR/skills/` (legacy `$SUTANDO_PRIVATE_DIR` honored for one release per #870), each `$SUTANDO_EXTERNAL_PLUGIN_DIRS` entry's `skills/` and every sibling checkout's `skills/`, dynamically imports each tools entry point, and merges the exported tool definitions into `inlineTools` (see "Loader behavior" for the order and how duplicates resolve).

The same `inlineTools` list is also pushed into the phone agent's tool table (see `skills/phone-conversation/scripts/conversation-server.ts:587`), so any tool a manifest-loaded skill contributes is automatically available to:

- The web voice agent (Gemini Live ↔ bodhi ↔ web-client)
- The phone agent (Twilio ↔ bodhi ↔ Gemini Live), for owner callers

Tools that need an instant response (sub-second round-trip) live in `src/inline-tools.ts` directly; everything else should live in a manifest-loaded skill.

## Manifest schema

```json
{
  "name": "skill-name",
  "enabled": true,
  "access_tier": "owner",
  "description": "Short human-readable summary; surfaced in code-review when changes land.",
  "tools": "./tools.ts",
  "server": "./server.py",
  "startup": "./start.sh",
  "config": {
    "SUTANDO_SOMETHING_URL": "http://localhost:7877"
  }
}
```

| Field | Required | Behavior |
|---|---|---|
| `name` | yes | Logged at load time; used for diagnostics |
| `enabled` | yes | `false` (or missing) → skill is skipped at startup |
| `access_tier` | yes | Currently informational; tier enforcement still happens at the call-site (work tool dispatch, Discord bridge, etc.) |
| `description` | recommended | Human summary for code review and docs |
| `tools` | optional | Relative path to a TS file exporting `tools: ToolDefinition[]`. Only present if the skill contributes runtime tools. |
| `server` | optional | Relative path to a long-running server script. Not auto-started — referenced for ops |
| `startup` | optional | Relative path to a script that boots the server (manual or via an orchestrator) |
| `playbook` | optional | `true` lets an AgentTrigger task's `playbook` header name this skill (`src/agent_triggers.py`); without it the header is refused and the event's default playbook runs |
| `config` | optional | Each entry is exported into `process.env` at agent startup, but only if the env var is not already set (so a user override wins over a manifest default) |

## Loader behavior

```text
1. Build dirsToScan = [
     <repo>/skills,
     <workspace>/skills,
     $SUTANDO_MEMORY_DIR/skills (if set; legacy $SUTANDO_PRIVATE_DIR also honored),
     <each $SUTANDO_EXTERNAL_PLUGIN_DIRS entry>/skills,
     <each sibling checkout of the repo>/skills
   ]
2. For each dir, read each subdirectory:
   - If no manifest.json, skip.
   - If manifest.enabled is false/missing, skip.
   - Apply manifest.config -> process.env (setdefault semantics).
   - If manifest.tools is unset, skip (config-only skill).
   - Dynamic-import the tools file. If it exports an array `tools`, append.
3. The skill tools are deduped by tool name, last-write-wins in scan order.
4. The merged array is appended into `inlineTools` at module load, and
   `assertUniqueToolNames(inlineTools)` refuses a skill tool that collides with a built-in one.
```

The extra roots let a user keep personal tools (per-talk highlight maps, per-deck deictic targets, scratch tools) in their workspace or private memory-sync repo with real git history, and let a plugin live in its own checkout, without forking the public repo.

Order: public first, then workspace, private, external plugins and siblings. A later root's skill shadows an earlier one's tool of the same name (last-write-wins), so the same skill found in two roots, or two skills declaring one tool name, registers that tool once; only a clash with a built-in inline tool fails at startup.

## Session hooks: `setup(ctx)` and `voiceSurface()`

A tools entry point may export two optional hooks besides `tools`. Both are
product-neutral: the host names no skill, and works unchanged when none exports them.

**`setup(ctx)`** runs once per voice session, synchronously, after the session
exists. `ctx` (`SkillSetupCtx`, `src/skill-setup-runner.ts`) carries:

| Member | Purpose |
|---|---|
| `session`, `injectText(session, text)` | the live session and the realtime text inject |
| `clientAttached()` | true while a client is attached |
| `sendClientFrame(frame)` | send one JSON frame to the attached client; `false` when none took it |
| `onClientFrame(handler)` | offered every client JSON frame the host does not own; return `true` to claim it |
| `onClientDisconnected(handler)` | the client left: drop per-client state |
| `injectContext(text)` | a framed system line the model should know, retried until the session is live |
| `setVoiceSessionOrigin(origin)`, `getVoiceSessionOrigin()` | where delegated work came from (`VoiceSessionOrigin`, `src/task-bridge.ts`); `null` is the owner DM |
| `setVoiceTaskOriginResolver(fn)` | recover a task's origin from its header lines after a restart |

A handler that throws or rejects is logged and never reaches another skill's handler.

**`voiceSurface()`** is evaluated once at load and returns what the skill adds to
the **web voice session only** (`VoiceSurfaceContribution`):

| Field | Effect |
|---|---|
| `tools` | declared on the voice session and listed in its prompt; never on the phone tool table. Return `[]` when the install cannot serve them, so the tool is gated at exposure |
| `promptRules` | lines added to the voice prompt's RULES block |
| `contextLines()` | lines added to the voice context, re-evaluated at every prompt build |
| `answeringTools` | names of tools that fetch the whole answer: a turn handled with one is not also sent to the core |
| `actionTools` | names of tools that act on this computer: the relay's turn check is told each one's outcome and sends the core only the rest. A result counts as done only when its `status` is one of `WORKED_STATUSES` (`src/voice-answering-tools.ts`); an `error`, any other word or no `status` is told as not done |

With no contribution the voice prompt is byte-identical to the default.

## Config-only manifests (non-tools skills)

A skill that contributes **no** runtime tools may still ship a `manifest.json` purely to **declare config** — omit `tools` and the loader applies `config → process.env` (setdefault) then skips the tools import (step 2 above). This is how a pipeline skill keeps its channel ids / feature flags / toggles out of ad-hoc `os.environ[...]` literals and in one declared place (the `config` block is the source of truth + default).

Precedent: `skills/wire-monitor/manifest.json` (`WIRE_REPORT_CHANNEL`) and `skills/wire-newsroom/manifest.json` (`WIRE_PUBLISH_CHANNEL`, `WIRE_AUTO_PACKAGE`). Their `description` notes "manifest present to DECLARE config per this convention."

How a **pipeline script** (a Python/bash stage that runs *outside* the voice-agent process, so it doesn't inherit the loader's `process.env`) reads a declared value, most specific first:

```
CLI arg  >  env override  >  the host's .env  >  manifest.json config[key]  >  another config file (e.g. sources.yaml)  >  a per-host state/<key> file
```

`src/skill_config.py` (`dotenv_value`, and `skill_config.py dotenv KEY` for shell) owns the `.env` tier, so a host can override a manifest default without editing the checkout, which an update replaces. The core launcher (`forward_skill_manifest_config` in `src/agent/claude/cli/session-launch.sh`) exports each declared key the env lacks into the core session. A key the host `.env` sets is left unexported, so consumers read it from the `.env` through `config_value` and the manifest default never outranks it (`skill_config.py dotenv-defer`). The launcher never copies a host `.env` value into the session: a manifest is third-party input and must not pick which host values are exported. If that step fails at launch, every default is exported as declared and the launcher says so on stderr. A reader that asks only the environment and the manifest does not see the `.env`; use `config_value`.

Read the manifest directly when needed — e.g. `publish-wire-episode.py:manifest_config()` reads `skills/wire-newsroom/manifest.json` `config[key]`; `wire-monitor` uses `${ENV:-$(cat state/wire-report-channel)}`. Never wire a bare invented `os.environ[...]` as the *primary* source.

## Supervised workers (`supervised_worker`)

A skill whose feature needs a **long-running loop** declares it here, and `sparrowd` supervises it. The declaration is how the core learns the worker exists: `src/sparrowd.py` scans `skills/*/manifest.json` and **names no skill**, because a skill is optional and self-contained (`docs/architecture-boundaries.md` → "Optional adapter capabilities").

```json
"supervised_worker": {
  "name": "example-presence",
  "script": "scripts/presence_daemon.py",
  "interpreter": { "config": "EXAMPLE_PYTHON", "needs": "pycrdt + websockets" }
}
```

- `name` — the supervisor's worker name; a plain name, not a path (it reaches a state dir and a log line).
- `script` — relative to the skill directory, and it must resolve **inside** it. A manifest is attacker-adjacent (`skills/trusted-capabilities` installs third-party skills), so traversal is refused rather than trusted.
- `interpreter.config` — the config key naming the interpreter, read **env first, then this manifest's `config` block**. It is required and never guessed: these loops may import packages the core's own python does not have, and started under the wrong one the worker crash-loops under the supervisor, which reads as a broken daemon rather than a missing setting. Unset is a skipped worker with a reason on stderr.
- `interpreter.needs` — optional; quoted back in that reason so the operator knows what the interpreter must provide.

**Prefer the env override for the interpreter on a desktop install.** The engine tree is replaced on every update, so a value edited into the tracked `manifest.json` does not survive an upgrade; an export does.

## Pending-questions store adapter (`pending_questions_store`)

`"pending_questions_store": "scripts/<adapter>.py"` declares the script that IS the store of owner
pending questions — its `room_store(workspace)` opens the room database, `gather`/`waiting`/`count`
read it (read-only; `unavailable: True` and `done: None` when the room cannot be read, never a zero),
`reconcile_pass` replays the local outbox and close records, `resolve` closes a row, `ask_owner`
records a question (for a merge card it also gets `approve_note`, the line above the buttons) and `remind(argv, workspace, resolved=None)` runs the reminder — `resolved` is optional:
the core entry passes its one resolution of the adapter when `remind` accepts the keyword, and a
two-arg `remind(argv, workspace)` still works. The field is in `schemas/skill-manifest.schema.json`
(a relative `.py` path, no `..`), and `scripts/lint-skill.py` checks the script exists inside the skill. Core reaches it only through
`src/pending_questions_reader.py`, which takes the adapter path its caller injects and names no
skill; each edge (the thin entries, the reader CLI, agent-api, the dashboard, the briefing,
friction-detector, obsidian-mirror) resolves that path with `src/skill_roots.py` —
`declared("pending_questions_store", workspace)` scans that FIELD alone across both installed
roots, `<repo>/skills` and `<workspace>/skills` (the pair `skills/install.sh` links; the script must
resolve inside its skill), and refuses when more than one installed skill declares it, in one root
or one per root — except the same skill name in both roots, where the shipped copy wins and the owner's is shadowed, the rule `skills/install.sh` applies; a `--store-adapter <path>` flag overrides the scan. The reminder
(`pending_questions_remind.py`) reads an adapter through exactly these entry points: `reconcile_pass(workspace)`,
its errors kept as notes, then `gather(workspace)` — a `gather` keyword is not part of the contract.
With none declared there is no store: readers report `unavailable` with that reason (never a
zero), a close is refused with it, and `scripts/ask-owner.py` does only what core can — it queues
the owner's DM through the proactive path and keeps one generic record under
`<workspace>/state/ask-owner/` (`src/local_record.py`), saying that nothing lists or closes it.
The outbox, the ask-id grammar and every question schema are the declaring skill's.

## Audience (`audience`)

`"audience": "developer"` marks a skill for people developing Sutando, kept out of ordinary
installs. Absent or `"user"` (the default) means every install.

| Value | Linked by the installers |
|---|---|
| absent, `"user"` | always |
| `"developer"` | only where sutando config sets `skills.developer` to `true` |
| anything else, or an unreadable `manifest.json` | as `"developer"` |

An unknown value fails closed: a typo in a developer skill must keep it away from users, not
ship it to them. `scripts/lint-skill.py` rejects it, so a repo skill cannot merge with one.

The opt-in is a host setting, not skill config, so the `CLI > env > manifest > config-file >
state` precedence above does not apply: `skills.developer` is read from the merged
`sutando.config.json` / `sutando.config.local.json` / `<workspace>/sutando.config.local.json`
only, and only a JSON `true` opts in.

```json
{ "skills": { "developer": true } }
```

`src/skill_audience.py` owns the decision and every installer calls it: `skills/install.sh`
(both roots, `<repo>/skills` and `<workspace>/skills`, into the Claude and Codex skills
dirs), `skills/install.ps1`, and `health-check.py --fix` (`skill-symlinks`). A developer
skill already linked on a host without the opt-in is left in place with a note; nothing deletes
it. `skills/refresh-skill.sh` only refreshes links that already exist, so it needs no check.

Runtime scans read skill directories themselves, past the installers, so `scripts/lint-skill.py`
refuses their fields on a developer-only skill. Which directories depends on the consumer:

- `tools` (`src/inline-tools.ts`): `<repo>/skills`, `<workspace>/skills`, `$SUTANDO_MEMORY_DIR/skills`
  when set, each `$SUTANDO_EXTERNAL_PLUGIN_DIRS` entry's `skills/`, and sibling checkouts' `skills/`;
- `documented_for_core` (`src/inline-tools.ts`): `<repo>/skills`, `<workspace>/skills` and
  `$SUTANDO_MEMORY_DIR/skills`;
- `pending_questions_store`, `owner_question_gate`, `result_gate`, `message_gate`, `on_launch`, `on_stop_requested`, `on_session_config`,
  `on_session_route`, `platform_card_taps` and `known_accounts` (`src/skill_roots.py`): `<repo>/skills` and `<workspace>/skills`;
- `hooks` (`src/skill_hooks.py`), `claude_plugin` (`src/skill-manifest-config.sh`) and
  `supervised_worker` (`src/sparrowd.py`): `<repo>/skills` only. A `hooks` entry may carry
  `"only_when": "<CONFIG_KEY>"`: it is registered only while that key reads as on (environment, then
  the checkout's `.env`, then the manifest's `config`), looked at when hooks are installed.

## Launch hook (`on_launch`)

`"on_launch": "scripts/<hook>.py"` (or `.sh`) declares a script to start once per core launch.
Both core launchers run `src/launch_hooks.py` before they start the runtime: on POSIX the dispatcher
`src/agent/start-cli.sh`, which every launch goes through (`src/startup.sh` execs it, and so does
the desktop app on each start, update, watchdog restart and reload); on Windows
`scripts/start-cli.ps1`, which `src/startup.ps1` runs, on both its window and `-NoWindow` paths.
`src/launch_hooks.py` resolves every enabled declarer with `skill_roots.declared_scripts` across
`<repo>/skills` and `<workspace>/skills` and starts each one, naming no skill. The contract:

- run with no arguments: `<python> <script>` for a `.py`, `bash <script>` for a `.sh`; any other
  suffix is never run, even from a manifest that skipped lint;
- in its own session (on Windows, detached in its own process group), stdin from the null device,
  output appended to `<workspace>/logs/launch-hook-<skill>.log`, which must be a regular file (a
  symlink, FIFO or anything else there means that hook is not started);
- nobody waits for it, so it must finish on its own and bound its own I/O; a hook that cannot start
  is reported on stderr, the others still start, and the launch never fails for it;
- a manifest is read only when it is a regular file of at most 1 MiB, opened without waiting, and a
  manifest that cannot be read or resolved skips only its own skill. The launcher waits at most
  10 seconds for discovery and start, whatever a skill root does.

Several skills may declare one; each runs on every launch, a restart included, so a hook must be
cheap when it has nothing to do.

## Session-config hook (`on_session_config`)

`"on_session_config": "scripts/<hook>.py"` (or `.sh`) declares a script that edits a Claude
session's own config dir before the session starts. `apply_skill_session_config` in
`src/agent/claude/cli/session-launch.sh` runs `src/session_config_hooks.py` right after
`CLAUDE_CONFIG_DIR` is resolved, on both the core launcher (`src/agent/claude/cli/start-cli.sh`)
and the pool worker launcher (`skills/worker-pool/scripts/launch-worker-session.sh`), naming no
skill. The contract:

- run as `<python> <script> --config-dir <dir>` for a `.py`, `bash <script> --config-dir <dir>`
  for a `.sh`; any other suffix is never run;
- stdin from the null device, output to the launcher's stderr, waited on for at most 10 seconds
  (then killed), 20 seconds for all of them; the exit status is reported and never fails the launch;
- it runs on every launch, so it must be idempotent and leave alone what it did not write.

`"on_session_route": "scripts/<hook>.py"` (or `.sh`) declares a script run the same way, with no
arguments, by `apply_skill_session_route` (`session_config_hooks.py --route`) just before the
launcher decides the session's API routing (`resolve_claude_credential_proxy`), in both launchers.
The launchers' env-printing probes (`--print-core-env`, `--print-env`) skip it. A route hook gets
a longer budget than a config hook (`ROUTE_HOOK_SECONDS`, 40 s; the phase `ROUTE_TOTAL_SECONDS`, 45 s), since it may wait out
work a config hook holds; it is still killed past that, and the launch continues.

## Stop handler (`on_stop_requested`)

`"on_stop_requested": "scripts/<handler>.py"` (or `.sh`) declares a script the task watcher offers
each Stop it reads (a `CANCEL_INSTRUCTION` naming a task). `src/task-emit.sh` runs
`src/stop_hooks.py`, which resolves the declarers with `skill_roots.declared_scripts` and names no
skill. The contract:

- run as `<python> <script> <task id> --tasks-dir <inbox> --control-file <control task>` (`bash`
  for a `.sh`), in the background of the watcher's emit;
- exit 0 takes the stop: the task gets a stop request, and the handler owns ruling it (CANCELLED,
  or left to delivery). Any other exit, or none within 10 seconds, offers it to the next handler;
  with none taking it, the task is CANCELLED at once;
- a handler that takes it must return promptly and do the rest detached.

## Owner-question gate (`owner_question_gate`)

`"owner_question_gate": "scripts/<gate>.py"` declares a script whose `refusal(question, context)`
returns why an owner question must not be sent, or `""`. `scripts/ask-owner.py`, an edge, resolves
every declaration with `skill_roots.declared_scripts("owner_question_gate", roots)` (both installed
roots; containment is as for `pending_questions_store`; `--question-gate <path>` adds one more gate after them and replaces none),
runs them all in skill-name order after its own input checks, and when any refuses prints each
reason, sends and records nothing, and exits 3. With none declared it asks as it always has. A gate
whose `refusal` takes a third argument, `refusal(question, context, card)`, also gets the card as a
dict: `default`, `reason`, `options` (a list of `(label, what)`), `kind`, `changes`, `code` (a list), `code_short`,
`users_get_it`, `work_together` and `acts_on_answer`, each as the sender gave it or `None`. Every declaration
counts: if any declared gate cannot run (its script missing or outside the skill, a load failure, or
it raises), ask-owner holds the question even when another declaration works: it names the problem,
sends and records nothing, and exits 4. `skills/flaky-to-author` declares one: a flaky test goes to
its author, not to the owner. `skills/owner-ask-gate` declares one, off until a
computer turns it on: a lint on the shape of a pull-request card.

## Known accounts (`known_accounts`)

`"known_accounts": "scripts/<reader>.py"` declares a script whose `labels(workspace)` returns the names of
the sign-ins the skill keeps ("email" or "email · organisation"). `src/policy/egress/account_identity.py`
reads every declaration when it checks a message for anyone but the owner. It must be quick, read no
credential and print nothing; one that fails is reported in one line and blocks no message.

## Result gate (`result_gate`)

`"result_gate": "scripts/<gate>.py"` declares a script whose `check(path, text)` returns
`(refusal, text)`: why the result body must not be published yet (or `""`), and the body to publish.
`src/result_publish.py`'s CLI resolves every declaration across both installed roots
(`src/skill_roots.py`; `--result-gate <path>` adds one, never replaces them) and runs them in turn
before publishing a task's result (`task-*.txt`); no other result loads a gate. A refusal publishes nothing and exits 4. A declared gate that cannot run (its script
missing or outside the skill, a load failure, or it raises) holds the body: nothing is published,
exit 5. `"result_gate_results": ["task", "proactive"]` lists which results the gate wants; the default is
`["task"]`. A proactive result (`proactive-*.txt`, published through the CLI) loads only the gates that
list `proactive`, with the same refusal and hold outcomes; a script that publishes machine-written
notices through the CLI passes `--machine-notice`, which skips them. With none declared the CLI publishes as it always has. `skills/commitments` declares one: an
answer to an owner's message records whether it made a commitment.

## Message gate (`message_gate`)

`"message_gate": "scripts/<gate>.py"` declares a script whose
`check_message(room_id, thread_root, text, workspace)` returns a question to put to the sender before a
message goes out, or `""`. `room_ops.py say` and `mention` (`skills/agent-room-ops`) resolve every
declaration across both installed roots (`src/skill_roots.py`) and run them in skill-name order, only
when the room is the owner's DM (`connections.is_owner_dm`). The first question is printed as the usual
JSON (`"ok": false`, `"state": "not_sent"`, the question as `reason`) with exit 4, and nothing is sent.
The gate itself must let the same text through the next time. Unlike a `result_gate`, one that cannot run
(its script missing or outside the skill, a load failure, or it raises) holds nothing: one line on
stderr, and the message goes out. A script that sends through this command line passes
`--machine-notice`, which skips the gates. Only the command line runs them, not the Python functions
behind it. `skills/late-date-check` declares one.

## Orphan reaper (`orphan_reaper`)

`"orphan_reaper": "scripts/<reaper>.py"` declares the script that finds, and stops, orphaned test
processes. Core reaches it only through `src/system_load.py`, which takes the path its caller
injects and names no skill. `src/health-check.py` resolves it with `skill_roots.declared("orphan_reaper",
roots=[claude_home_path("skills")])`: only a skill **installed** (linked there by `skills/install.sh`)
counts, never the shipped copy in `<repo>/skills`; containment and the one-declarer rule are as for
`pending_questions_store`. The contract health-check relies on:

- no arguments: report only, exit 0, one `would stop <kind>=<id> pids=<pid,...> ...` line per target,
  then a summary line carrying `mode=report ... candidates=<n>`;
- no summary line means it did nothing (another run holds its lock, or it failed);
- exit status 2 is a usage error and is never retried;
- `--reap --spotlight`: stop the candidates, then the same summary with `mode=reap ... terminated=<n>
  killed=<n> aborted=<n>`. A health-check pass without `--fix` never runs this. Every `health-check.py
  --fix` run does, in the same run that warns, at most once per high-load episode (recorded in
  health-check's state), when the warning's action is `reap-once`; a repeated `--fix` in the episode
  stops nothing. The desktop app runs `--fix` every 30 minutes and at startup, so with the opt-in a
  desktop host reaps automatically on that timer; the launchd fallback runs without `--fix`.

With none installed, the `system-load` warning says its cause is unclassified. A warning ends its
detail with `cause=<leftover-test-processes|other|unclassified> action=<reap-once|none>` and carries
the same two keys in `--json`. `action=reap-once` means `--fix` **will** reap:
the cause is leftover test processes, the reaper has not run this episode, and
`SUTANDO_HEALTH_LOAD_REAP` is exactly `1`. `action=none` means `--fix` will not reap for any reason
(another cause, already ran or failed this episode, or reaping off, which is the default); with
`cause=leftover-test-processes` the core can still run the reaper by hand.

## Platform card taps (`platform_card_taps`)

Some cards are posted by the platform as this agent and drawn by the client from the platform's own
data (the guided-setup Agents card is one). The agent never sent them, so no record of its own
(`src/issued_cards.py`) holds them, and their buttons send a short action in the click with fixed
words as the message, not the words themselves. A skill that expects such a tap declares the card
family:

```json
"platform_card_taps": [
  {"card_id_prefix": "onboarding-agents:", "taps": {"continue": "Continue", "later": "I'll do the rest later"}}
]
```

`python3 src/agent_card.py click` (the edge) scans the field across `<repo>/skills` and
`<workspace>/skills` (`src/skill_roots.py` `declared_values`) and passes the families to
`click_verdict`, which names no skill. A click whose card id is the prefix plus a plain id
(`[A-Za-z0-9._-]{1,64}`) is then the owner's own words (`owner_words`), never a command, only when
all of these hold: the action is in `taps` and maps to exactly the message's words; the message
replies to an event the broker says this agent sent (`reply_to_me: true`, which the platform's
post as this agent is); and it is the owner of the connection the task came in on, at owner tier,
in their DM. Anything else on that family is `forged_or_stale_click`. A prefix two skills map
differently is dropped (nobody picks), and so is a malformed family; `scripts/lint-skill.py` uses
the same check. A skill whose `audience` is not `user` is skipped by the scan itself, not only by the
linter: the scan reads `<repo>/skills` past the installers' audience check. The run or revision a card id names is not checked here: the words are what the
owner could have typed, and the skill reading them checks its own state, as for typed words.

## Claude plugin (`claude_plugin`)

`"claude_plugin": "./plugin"` names a Claude Code plugin directory inside the skill. The Claude
launchers (core and Claude pool workers) pass each enabled skill's directory as `--plugin-dir`.
A path with a space goes in through a link under `~/.cache/sutando/claude-plugins`, so a plugin
that finds its checkout from its own path must keep that path's ending, not compare the whole path.
The path must resolve to a real directory inside the skill folder and the manifest must be
`"enabled": true`; anything else is skipped with a note on stderr. Codex seats ignore it.

## Currently active manifest skills

Run `grep -l '"enabled": true' skills/*/manifest.json "$SUTANDO_MEMORY_DIR/skills"/*/manifest.json` for the live list (legacy users may need `$SUTANDO_PRIVATE_DIR` in place of the new var).

As of 2026-05-03, the public repo has no manifest-loaded tools shipping by default; the four currently-active manifest skills all live in the private dir:

| Skill | Tools contributed | Notes |
|---|---|---|
| `voice-context` | `set_voice_context`, `list_voice_contexts` | Switches the active per-talk voice script via `$SUTANDO_MEMORY_DIR/voice-contexts/active` (legacy `$SUTANDO_PRIVATE_DIR` honored). Restarts voice-agent on switch so the new context loads. |
| `talk-highlight` | `highlight_slide`, `presenter_mode`, `set_active_slides` | Drives on-stage slide highlights during live talks via the local highlight server (`localhost:7877`). `highlight_slide` glows a topic key and dims siblings; `presenter_mode` toggles the session-level talk flag; `set_active_slides` swaps the deck pointer (`talk-slides/active`) so the same server can drive different decks across a session. (A fourth tool, `fullscreen_presenter`, is defined in the skill but deregistered since 2026-04-25 — core's generic `fullscreen` now auto-branches deck-vs-video, and the overlap confused tool routing; the function is kept for easy re-enable but is not loaded.) |
| `personal-deictic` | `read_selection` | Reads the macOS selected text + cursor via the `ax-read` Swift binary; foundation for "this/that" deictic edits. |
| `personal-talk-prep` | (none — script-only skill, invoked via `/personal-talk-prep`) | Listed for completeness; no manifest tools. |

When a Sutando user enables a new manifest skill, the tool name appears in `[skill-loader] loaded N tool(s) from <name>` in the voice-agent log, and the tool becomes immediately callable from Gemini after the next voice-agent restart.

## How to add a new manifest-loaded skill

1. Create `skills/<name>/manifest.json` (or `$SUTANDO_MEMORY_DIR/skills/<name>/manifest.json` for personal tools; legacy `$SUTANDO_PRIVATE_DIR` honored for one release per #870).
2. Set `"enabled": true`, `"access_tier": "owner"`, `"tools": "./tools.ts"`.
3. Write `tools.ts` that exports `tools: ToolDefinition[]`. Each tool needs `name`, `description`, `parameters` (a Zod schema), `execution: 'inline'`, and an `execute()` function. Reuse the shape from existing skills.
4. Restart voice-agent: `launchctl kickstart -k gui/$(id -u)/com.sutando.voice-agent`.
5. Confirm the skill loaded in `logs/voice-agent.log`.

The phone agent picks up the same tools automatically — no separate registration step.

## Phone-agent tool access

For owner callers, `conversation-server.ts` deduplicates by name and pushes `inlineTools` into the call session's tool table (`conversation-server.ts:587`). This means the phone agent has the **same inline-tool surface** as the web voice agent for owner calls, including all manifest-loaded skills. (System prompt and conversation lifecycle differ between phone and web — what's identical is the inline-tool table.)

For non-owner callers, only `anyCallerTools` and (for verified callers) `configurableTools` are exposed — manifest-loaded tools are NOT exposed to non-owners.

This implies, for the original questions:

- **Voice context switch (`set_voice_context` / `list_voice_contexts`)** — owner phone callers can switch context mid-call.
- **Presenter mode (`presenter_mode`)** — same; owner phone callers can toggle it.
- **`highlight_slide`** — same; useful if Chi is on stage with a phone call routing through Sutando.

Treat that as a feature, not a quirk: a call from a phone is conceptually the same agent the web client talks to, so the tools should match for the owner. Non-owners stay on the restricted surface.

---

## Package identity (v1) — the skill-package model, Phase 1

As of the skill-package work, a `manifest.json` is a **package manifest**, not just a
tool-loader config. It carries identity + a contract so we can build versioning,
trust, dependency resolution, and promotion around skills. Schema:
[`schemas/skill-manifest.schema.json`](../schemas/skill-manifest.schema.json);
validator: [`scripts/lint-skill.py`](../scripts/lint-skill.py).

**Design principle — transport-agnostic.** The manifest + a checksum + a lockfile
are the format; where a package is *resolved from* (a git repo today, a hosted
registry later, e.g. s.space) is a separate concern. git→hosted is a resolver
backend swap, never a re-format.

### Fields (superset of the tool-loader fields above)

| Field | Required | Meaning |
|---|---|---|
| `name` | yes | skill id / slug; must match the directory name |
| `scope` | opt | publish namespace for the SkillPack registry; `name` + `scope` → canonical `@scope/name` (e.g. `@sutando/zoom`). In-repo `name` stays flat, so the loader is unaffected |
| `version` | yes | SemVer. MAJOR=breaking, MINOR=compat feature, PATCH=fix/eval |
| `owner` | yes | who maintains it (handle / team / org) |
| `stability` | yes | `stable` \| `experimental` \| `deprecated` |
| `audience` | opt | `user` (default) \| `developer`; see [Audience](#audience-audience) |
| `license` | rec | SPDX id (default: repo license) |
| `description` | rec | one-line summary (code review + registry) |
| `agent_compatibility` | opt | SemVer range of the agent runtime, e.g. `">=0.9 <2.0"` |
| `dependencies` | opt | `{skill-id: semver-range}` |
| `permissions` | rec | `{network, filesystem: none\|read-only\|read-write, secrets: none\|[keys]}` |
| `contract` | opt | `{inputs, outputs, guarantees}` — what downstream depends on across versions |
| `provenance` | opt | `{source_repo, forked_from, upstream_intent}` — keeps forks trackable |
| `enabled`, `access_tier`, `tools`, `server`, `startup`, `config` | — | manifest-loaded skills only (see above) |
| `documented_for_core`, `core_description` | opt | a skill the core runs (no `tools`): `core_description` is read by `loadCoreDocumentedSkills()` (`src/inline-tools.ts`) into the voice prompt, so voice delegates it through `work` instead of saying it cannot |

`permissions` is a **declaration the linter cross-checks**: e.g. `network: false`
on a skill whose code calls `fetch`/`urllib` is flagged, because a permission that
lies is worse than none.

### Skill maturity (`stability`)

`stability` is a *signal that must be earned*, not a vibe — and it's meant to be
driven by **objective signals** so the agent can (eventually) self-maintain it:

- **`stable`** — earned when a skill has (a) been in the tree a while (rule of
  thumb: **age > ~3 months**), **and** (b) meaningful real usage with net-positive
  feedback (positive > negative), **and** (c) a committed interface — breaking
  changes require a MAJOR version bump.
- **`experimental`** (default) — new or unproven: limited usage, or an interface
  that may still shift in MINOR/PATCH. Every skill starts here.
- **`deprecated`** — superseded; don't adopt.

**Signals that drive promotion:**
- *Age* — computable today from git history (a skill's first-added date).
- *Usage + feedback* — net-positive real usage. Today a maintainer judgment; with
  the hosted registry (Phase 3) it becomes measurable (download counts, ratings).

**Intent — self-maintaining maturity.** As these signals accrue, a periodic job
re-derives `stability` from them, so the registry (and the agent) maintains the
field rather than relying on manual guesses. The initial manifest backfill seeded
`stability` from **age alone** (added on/before 2026-04-30 → `stable`, since we
have no usage data yet and the repo is young); the signal-driven process refines
that seed over time.

### Lint

```bash
python3 scripts/lint-skill.py skills/<name>     # one skill
python3 scripts/lint-skill.py --all             # every skills/*/manifest.json (CI)
python3 scripts/lint-skill.py --all --strict    # warnings are errors
```

### Migration status

Phase 1 migrates the manifest-loaded skills (`zoom`, `screen-companion`,
`gws-gmail-voice`, `obsidian-vault`) to v1. Backfilling the remaining
slash-command skills (adding a minimal `manifest.json` with `version`/`owner`/
`stability`) is the mechanical follow-up. Later phases add the registry index,
`skill.lock` + precedence resolution, and per-skill evals in CI.

### Trusted GitHub resolver

`skills/trusted-capabilities/` provides the first allowlisted GitHub resolver
for the package model. It discovers `SKILL.md` packages in the repositories
declared by its manifest, statically surfaces risk signals, resolves an exact
upstream commit, and installs file-by-file into the runtime skills directory.
Managed installs carry `.sutando-source.json`, which makes later update checks
repeatable and preserves source, path, and commit provenance.

Only sources marked `installable` may write files, and only below each source's
declared root. Tool repositories can be discovered and inspected but, like
awesome-list indexes, remain install-disabled: their install procedures and
runtime permissions are too source-specific for the generic skill installer.
Writes require `--yes` and replace the destination atomically; omitting it
performs an inspection-only dry run.

### Marketplace resolver

`skills/marketplace/` is the Superpower Station counterpart: it installs the
owner's marketplace skills (tar.gz bundles verified against the cloud's
sha256) and activates cloud tools through the same cloud routes the Marketplace
UI uses. Both resolvers share `src/skill_install.py` (atomic swap, symlink
refusal, safe tar extraction) and write `.sutando-source.json`, so `update`
and `uninstall` can tell whose directory is whose.
