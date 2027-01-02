# Workspace configuration

Sutando keeps **per-user runtime state** (tasks, results, notes, state, logs, etc.) under `<repo>/workspace/`, separate from the tracked code in the rest of the repo. This doc covers how the workspace path is resolved and how to override it.

## The default

```
<repo>/workspace/
```

That's it for a fresh clone — no setup, no env var, no config file. The directory is gitignored except for `.gitkeep`, so user data never sneaks into commits.

## Resolution order (highest wins)

1. **`sutando.config.local.json`** → `workspace.path` — per-clone override. Gitignored.
2. **`sutando.config.json`** → `workspace.path` — tracked default. The repo ships `${REPO_DIR}/workspace`.
3. **Baked-in fallback** — `${REPO_DIR}/workspace`, used if neither config file exists.

**Note:** `$SUTANDO_WORKSPACE` is **no longer honored** by the resolver as of PR #1440 (workspace contract v0.3.0). If set, startup emits a one-time stderr deprecation warning + invokes auto-migration via `src/startup.sh`. Migrate to `sutando.config.local.json` to silence the warning.

`${REPO_DIR}` in any config string expands to the repo root, the checkout that holds `sutando.config.json` (== git toplevel for a sane checkout). That holds in all three files, including `<workspace>/sutando.config.local.json`: there it still means the engine checkout, not the workspace.

## The config files

**`sutando.config.json`** — tracked, shared across all clones. Defines the contract + defaults:

```json
{
  "core": { "runtime": "claude" },
  "workspace": {
    "path": "${REPO_DIR}/workspace"
  },
  "vault": { ... }
}
```

**`sutando.config.local.json`** — gitignored, per-clone overrides. Optional — empty file or missing file both mean "use defaults":

```json
{
  "workspace": {
    "path": "/Volumes/MyExternalSSD/sutando-workspace"
  }
}
```

A sample is shipped as `sutando.config.local.json.example`. Copy + edit, or start from scratch — the loader tolerates any subset of fields.

**`<workspace>/sutando.config.local.json`** — optional, per-user, highest layer. Same shape as the repo-local file, deep-merged over it (precedence: workspace file > repo `sutando.config.local.json` > `sutando.config.json`). Use it for settings that must survive an engine tree that is replaced on update (a desktop install): `vault.remote_url`, `vault.sync.exclude_extra`, `core.*`, and so on. It is read from the workspace the repo files resolve, so it **cannot set `workspace`** — that key is dropped with a one-time stderr warning; keep `workspace.path` in the repo-local file. A malformed or unreadable workspace file fails loudly, exactly as the repo-local file does, with an error that names the file. Because this file survives an engine replace, that failure persists across updates: **the Python and TypeScript loaders raise, so the core and every Python/TS service stop at startup until the file is fixed or removed.** The native app (`SutandoConfig.swift`) does not exit: it writes the same error to stderr, still resolves the workspace from the repo files (the layer cannot move it, so this is the workspace the other loaders would use), and `resolveCoreRuntime` returns no runtime rather than a guessed default. An unknown top-level key is reported against the file that holds it. All three loaders (`src/sutando_config.{py,ts}`, `src/Sutando/SutandoConfig.swift`) apply it, so `bash scripts/sutando-config.sh <key>` and every script built on it see the merged value. The vault does not carry the file unless your `vault.sync.include` names it.

Keys whose name starts with `_` (e.g. `_comment`) are stripped before validation, so the `.example` file can carry inline documentation without affecting runtime.

## The `env` stanza

Non-secret settings that code reads with `config_get(KEY)` (`src/sutando_config.py`) live under `env` in
these files, as strings. They are config keys, not environment variables: `config_get` reads the file
layers first and falls back to the process environment only as a deprecated path that prints a one-time
warning. Secrets never go here; they stay in `.env` / the vault.

```json
{ "env": { "SUTANDO_HEALTH_LOAD_RATIO": "2.0" } }
```

Known keys (`docs/sutando-config.schema.json` → `env.properties` is the reference):

| Key | Default | Read by | Meaning |
|---|---|---|---|
| `SUTANDO_HEALTH_LOOP_STALE_SEC` | `600` | health-check `core-proactive-loop` | seconds `core-status.json` may read `running` without advancing before it warns |
| `SUTANDO_HEALTH_QUEUE_AGE_SEC` | `300` | health-check `task-queue` | age of the oldest pending task that, with the count below, warns |
| `SUTANDO_HEALTH_QUEUE_COUNT` | `3` | health-check `task-queue` | pending-task count that, with the age above, warns |
| `SUTANDO_HEALTH_LOAD_RATIO` | `1.5` | health-check `system-load` | a pass is high when the 1-min load exceeds this times the core count |
| `SUTANDO_HEALTH_LOAD_PASSES` | `3` | health-check `system-load` | consecutive high passes before it warns |
| `SUTANDO_HEALTH_LOAD_REAP` | `0` (unset is off) | health-check `system-load` | only exactly `1` lets every `--fix` run (the desktop app runs one every 30 min) reap leftover test processes automatically, at most once per episode; anything else is off |

## macOS notifications (`notifications.macos`)

Sutando posts no macOS desktop notifications unless you opt in:

```json
{ "notifications": { "macos": true } }
```

Off by default. Only a JSON `true` turns them on; any other value, or a config that cannot be read, leaves them off. Every macOS sender asks the one reader: `resolve_macos_notifications()` in `src/sutando_config.py` (TypeScript: `resolveMacosNotifications()` in `src/sutando_config.ts`; shell: `bash scripts/sutando-config.sh macos-notifications`, used by `src/macos-notify.sh`). With it off, pending questions, bridge restarts, the agent shepherd and health alerts still reach you through your DM or the core's task queue; a banner that only acknowledged your own action (a context drop, a screen recording) is simply not shown.

## Account card as a screen (`cards.account_status`)

```json
{ "cards": { "account_status": true } }
```

Off by default; only a JSON `true` turns it on. With it on, the account card and a usage-limit or signed-out card
also carry an `AccountStatus` screen under `space.ag2.surface`, beside the card they are today, and the record of
their buttons is made from that screen. A card the screen has no field for, or that is past one of the catalog's
limits, goes out as before. Leave it off until the apps draw `AccountStatus`.

## Windows launch route (`launch.windows_route`)

Sutando has two sets of launchers: the PowerShell scripts (`src/startup.ps1` and its siblings) and the
POSIX scripts (`src/startup.sh` and its siblings). macOS and Linux always use the POSIX set. Windows uses
the PowerShell set unless the host opts in:

```json
{ "launch": { "windows_route": "posix" } }
```

The opt-in is for a host application that embeds the engine and runs it under Git for Windows. Do not set
it on a standalone Windows installation: the POSIX launchers are not yet complete on Windows.
Any other value, or a config that cannot be read, keeps `powershell`.

One reader decides: `resolve_launch_route()` in `src/sutando_config.py`, `bash scripts/sutando-config.sh
launch-route` from a shell, and `Resolve-SutandoLaunchRoute` in `src/workspace_default.ps1`. Each startup
script asks it and stops with one line naming the other script when it is not the selected route.

## The owner's agents room (`bridges.agents_room`)

The room where you and your agents talk, by its id. Set it once on each computer:

```json
{ "bridges": { "agents_room": "!your-room:example.org" } }
```

Empty by default. While a session stands at Claude Code's question which account to go on with, and I can't answer it, you get a card as before; with a room set, one plain line there says so too, for all sessions of the computer together, and one more when the last of them is through. The line names no account and no address, and says that only you can choose. No bridge posts it later than 15 minutes after it was written; it is tried once more when the bridge is back and the question still stands. The one reader is `resolve_agents_room()` in `src/sutando_config.py`.

## Verified digests in Team results (`SUTANDO_VERIFIED_DIGEST_SOURCES`)

A Team result that carries a 64-hex digest (for example a review package's SHA-256) is held, because the secret filters cannot tell a digest from a hex credential. The result is released only when the digest's provenance is verified by the guard itself, against an allowlist of GitHub check runs.

The allowlist is the config key `SUTANDO_VERIFIED_DIGEST_SOURCES`, declared (empty) in `src/policy/egress/public_digest.manifest.json` per [`skills/MANIFEST.md`](../skills/MANIFEST.md). It is read env > that manifest's `config` > this file's `egress.verified_digest_sources`; the first one that is set decides:

```json
{ "egress": { "verified_digest_sources": [
  { "repo": "owner/name", "check_name": "behavior-review-package" }
] } }
```

The env value is the same array as JSON text. The AG2 Sparrow gateway runs without this repository's config loader, so on that path only the env value applies (set it in the gateway's environment). Edits take effect when the reading process restarts.

The result must cite the check run by URL (`https://github.com/owner/name/runs/<id>`). The guard reads the repository and the run from the GitHub API **without credentials**, so only evidence anyone can read counts, and masks a digest only if the repository reports `private: false` and `visibility: "public"`, the run is in a listed repository, has the listed name, was created by GitHub Actions, its own output states ``Assessment digest: `<digest>` ``, and its workflow run ran in that repository on its default branch (a run from a fork's pull request, or on any other branch, does not count). Only a digest standing alone as a token is masked, and masking can only remove a hex-digest detection; everything else in the body is still scanned. Unset (the default), a value that does not parse, a private repository, visibility that cannot be read (an API error, a rate limit, a missing field), an unreachable GitHub, a redirect, an answer over 1 MiB, or any mismatch clears nothing. At most 5 cited runs are read, and all lookups together are given 15 seconds; past that nothing is released. At most 4 lookups run at once; while 4 are still running, a further result is held without a lookup. The rule lives in `src/policy/egress/public_digest.py`.

## Three common overrides

```json
// 1. Use Codex CLI as the persistent core
{ "core": { "runtime": "codex" } }

// 2. Move workspace outside the repo (e.g. shared between clones)
{ "workspace": { "path": "/Users/you/.sutando/workspace" } }

// 3. Enable vault sync to a private remote
{ "vault": { "enabled": true, "remote_url": "https://vault.example.com/you/workspace.git" } }

// 3b. Pin a host that intentionally runs off a non-main branch (e.g. the
//     dual-run pinned nodes). health-check's live-checkout-branch probe warns
//     when the live checkout drifts off this branch; default is "main".
//     Config (not env) is the durable home — launchd/Sutando.app callers
//     never inherit an interactive shell's exports. SUTANDO_EXPECTED_BRANCH
//     remains a per-invocation env override (wins over config).
{ "core": { "expected_branch": "v0.4.0-pre-workspace-revamp" } }

// 3c. Tune when a checkout on the RIGHT branch is nonetheless too stale.
//     Being on `main` is only half of being current — a checkout can sit on
//     main and still execute weeks-old code, which is how merged guards end up
//     not running with nothing to report it. Default 10; deliberately not 1,
//     because main moves several times a day and a probe that fires on every
//     ordinary delta is one the reader learns to skip. Invalid values
//     (non-integer, zero, negative) fall back to 10 rather than crashing the
//     health check or warning on an up-to-date checkout. No env-var override —
//     config is the only home.
{ "core": { "checkout_behind_warn": 25 } }

// 4. Multiple overrides
{
  "workspace": { "path": "/Users/you/.sutando/workspace" },
  "vault": { "enabled": true, "remote_url": "https://vault.example.com/you/workspace.git" }
}
```

## Use the loader, never reinvent the fallback

| Language | API |
|---|---|
| Python | `from sutando_config import resolve_workspace, resolve_vault, resolve_core_runtime, load_config` |
| TypeScript | `import { resolveWorkspace, resolveVault, resolveCoreRuntime, loadConfig } from './sutando_config.js'` |
| Swift | `SutandoConfig.resolveWorkspace()` / `SutandoConfig.loadConfig()` |
| Bash | `WORKSPACE="$(bash scripts/sutando-config.sh workspace)"`; runtime via `core-runtime` |

`src/workspace_default.{py,ts}` (the legacy resolver) now delegates to the loader transparently — existing callers don't need code changes.

## Protection layers

The workspace must never end up in commits. Three layers enforce this:

1. **`.gitignore`** — `workspace/*` with a `!workspace/.gitkeep` exception. Prevents `git add .` from picking up runtime files.
2. **Local pre-commit hook** — `.githooks/pre-commit` refuses any commit whose staged files include `workspace/`-prefixed paths (except `.gitkeep`). Auto-installed by `src/startup.sh`; one-time manual install via `bash scripts/install-git-hooks.sh`.
3. **CI workspace-leak check** — the `refuse workspace/ contents in commits` step of `.github/workflows/lint.yml` mirrors the hook on every PR + push to main. Catches anyone who bypassed the local hook.

Escape hatch for the rare legitimate case (updating `.gitkeep` itself): `git commit --no-verify`.

## CI lint: forbid new direct resolution

The `refuse new direct workspace-path resolution` step of `.github/workflows/lint.yml` refuses PRs that introduce new code outside the loader reading `$SUTANDO_WORKSPACE` directly, hardcoding `~/.sutando/workspace`, or using the historic `Path(__file__).resolve().parent.parent` walk-up. Existing legacy offenders are not flagged (the CI uses `--diff` mode); they're migrated separately.

## Migrating from the old default

Older installs used `~/.sutando/workspace/` as the default. If you have one:

- **Path-only override:** add `{"workspace":{"path":"/Users/you/.sutando/workspace"}}` to `sutando.config.local.json`. Done.
- **Move into the in-repo default:** copy your old workspace contents into `<repo>/workspace/`. The loader will emit a `.env` drift warning if your `.env` still declares `SUTANDO_WORKSPACE=` — remove that line once you've migrated.

The M1 milestone will ship a dedicated recovery skill (`bash scripts/sutando-migrate.sh`) for users who want a guided audit + move.

## Related

- `CLAUDE.md` § Workspace contract — the project-wide contract this doc operationalizes
- `docs/sutando-config.schema.json` — JSON Schema for the config file (editor autocomplete + validation)
- `sutando.config.local.json.example` — annotated override sample at the repo root


## Deprecated `$SUTANDO_WORKSPACE`, and the repo-root fallback anti-pattern

Relocated from `CLAUDE.md` to keep the always-loaded file under its 40 KiB budget; the operative
rule stays there, the history lives here.

`$SUTANDO_WORKSPACE` is no longer honored for workspace resolution as of v0.8 / #1440. If it is set
it is still *detected*, to fire a one-time deprecation warning and trigger one-time auto-migration
via per-source sentinels (PR #1478) — but the resolver ignores its value.

**Historic anti-pattern:** bridges fell back to the script's repo root via
`Path(__file__).resolve().parent.parent`. That polluted `git status`, and when invoked from an
app-bundled `src/` symlink it stranded owner DMs in a `bundle-tasks/` directory while the watcher
polled `workspace-tasks/`. Use the helpers listed in `CLAUDE.md` instead of reinventing the fallback.
