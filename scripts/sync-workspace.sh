#!/bin/bash
# sync-workspace.sh — Bidirectional sync of the Sutando workspace to a private vault repo.
#
# Replaces scripts/sync-memory.sh. Architecture per 2026-06-04 #design + the
# 05:11Z simplification (owner: "remove the Memory translation layer. Keep
# do simple pull"):
#
#   OLD (sync-memory.sh): workspace is a regular dir; sync via rsync to a
#   separate vault clone at ~/.sutando/memory-sync/. Two file trees on disk,
#   bidirectional copy mechanics.
#
#   NEW (sync-workspace.sh): the workspace ITSELF is a git repo, with the
#   vault as its remote. Selective tracking via .gitignore exposes only the
#   carrier set. Sync = vanilla git push/pull on the workspace — no in-script
#   translation layer, no canonical-id mapping, no projects.map.json.
#
# Branch-per-host topology: each host pushes only to its own branch
# `host/<hostname>/<wsId>`; pulls all peers via fetch + merge. Conflicts use 3-way
# merge first, `git checkout --ours` fallback on unresolvable conflicts.
#
# Per-host Claude Code memory dirs (`.claude-sutando/projects/<local_slug>/`)
# are each tracked independently. Hosts see peers' subdirs after pull but
# memory is NOT auto-merged across slugs — peer memory is visible-not-merged.
# Operator/agent can browse peer subdirs manually if curious. This is the
# simplification (versus the earlier canonical-id translation-layer design).
#
# User-configurable carrier set: vault.sync.{include, exclude} in
# sutando.config.{json,local.json}.
#
# `include` REPLACES the default list wholesale — it does NOT add to it.
# Config merging is `_deep_merge` (src/sutando_config.py), whose contract is
# "dicts merge; everything else (lists, scalars, None) is REPLACED by the
# override", and that behaviour is pinned by
# tests/sutando-config.test.py::test_local_replaces_arrays_wholesale.
#
# This matters more than an ordinary doc nit because the carrier set is a
# WHITELIST: _compose_exclude_content() emits `*` (ignore everything) and then
# un-ignores exactly the include list. So setting vault.sync.include to add one
# path silently DROPS every default path — notes/, hosts/*/ and the whole
# .claude-sutando/projects/*/memory/ corpus — out of the backup, while this
# script goes on printing "pushed to <branch>" on every run. To add an INCLUDE
# path you must restate the full carrier set.
#
# `vault.sync.exclude_extra` appends instead of replacing — use it rather than
# restating `exclude`. No `include_extra`: unioning a whitelist widens the vault.
#
# `exclude` subtracts, carving subpaths out of an included parent (emitted after
# the includes so gitignore's last-match-wins applies).
#
# Usage:
#   bash scripts/sync-workspace.sh                # default: pull + push (one tick)
#   bash scripts/sync-workspace.sh --pull-only    # fetch + merge peers, no push
#   bash scripts/sync-workspace.sh --push-only    # commit + push to own host branch
#   bash scripts/sync-workspace.sh --init         # one-time init: git init + setup vault remote
#   bash scripts/sync-workspace.sh --migrate-from-legacy  # move ~/.sutando/memory-sync/ → workspace-as-git-repo
#   bash scripts/sync-workspace.sh --status       # show sync state
#   bash scripts/sync-workspace.sh --help         # show this usage
#
# Env vars:
#   SUTANDO_VAULT             — git URL of the private vault repo (REQUIRED)
#                               Legacy alias: SUTANDO_MEMORY_REPO (honored one release)
# Vault URL resolution (PR-2 — issue #1445 followup):
#   1. --vault-url <url> CLI flag (tests, one-shot overrides; canonical for explicit)
#   2. sutando.config.local.json → vault.remote_url (per-clone canonical)
#   3. sutando.config.json → vault.remote_url (tracked default)
#   4. .env SUTANDO_MEMORY_REPO (deprecated legacy alias; warn-and-honor for one release)
#   5. the workspace repo's own `origin` remote (recovery — see Priority 5 below)
#
# Note: SUTANDO_VAULT env var (introduced in PR-1 = #1445) is REMOVED in PR-2.
# Brand new, no users to deprecate; CLI flag + config-file is the canonical surface.
#
# Other env vars:
#   SUTANDO_REPO_DIR          — path to sutando code checkout. Auto-detected from script path.
#   NO_COLOR                  — suppress ANSI escapes in warnings (no-color.org)
#   SUTANDO_SYNC_MAX_DELETE   — mass-deletion absolute tripwire (default 50)
#   SUTANDO_SYNC_MAX_DELETE_PCT — mass-deletion percentage tripwire (default 50;
#                                  catches small-workspace catastrophic deletes)
#   SUTANDO_FORCE_SYNC        — bypass mass-deletion tripwire (set =1)
#   SUTANDO_SYNC_MAX_FILE_MB  — new or changed files larger than this are never committed
#                               (default 50; GitHub refuses any file over 100 MB). A tracked
#                               file that grows past it stays at its last committed version.
#                               New SQLite files (*.sqlite*, *.db, -wal/-shm/-journal, any
#                               case) are never committed; already-tracked ones keep syncing.
#   SUTANDO_SYNC_ALLOW_SQLITE — =1 lets new SQLite files sync too. Sync a consistent copy
#                               (`sqlite3 live.db ".backup notes/snap.db"`), not a live file.
#   SUTANDO_SYNC_PUSH_FAIL_ALERT — tell the owner after this many failed pushes in a row
#                               (default 3)
# Exit codes of the default sync and --push-only: 0 done; 4 pushed, but the pull was incomplete
#   (a peer's changes could not be merged, or a held-back edit is not back yet); else failed.
# --recover-oversize: when unpushed commits hold a file over the cap, the sync stops
#   pushing and alerts once; this rebuilds them without that file (it stays on disk).

set -euo pipefail

# --------------------------------------------------------------------------- #
# Section 0 — Global flags (parsed from args before subcommand dispatch)        #
# --------------------------------------------------------------------------- #

DRY_RUN=0            # --dry-run: skip mutating ops, print "would: ..." instead
FORCE_GITIGNORE=0    # --force-gitignore: overwrite existing .gitignore without warning
VAULT_URL_FLAG=""    # --vault-url <url>: explicit vault URL override (PR-2)

# Parse global flags out of $@ (leaves only the subcommand + its args). Two-arg
# flags (`--vault-url <url>`) supported via _consume_next state; equals-form
# (`--vault-url=<url>`) supported via prefix match.
_args=()
_consume_next=""
for _arg in "$@"; do
    if [ -n "$_consume_next" ]; then
        case "$_consume_next" in
            vault-url) VAULT_URL_FLAG="$_arg" ;;
        esac
        _consume_next=""
        continue
    fi
    case "$_arg" in
        --dry-run)         DRY_RUN=1 ;;
        --force-gitignore) FORCE_GITIGNORE=1 ;;
        --vault-url)       _consume_next="vault-url" ;;
        --vault-url=*)     VAULT_URL_FLAG="${_arg#--vault-url=}" ;;
        *)                 _args+=("$_arg") ;;
    esac
done
if [ -n "$_consume_next" ]; then
    echo "sync-workspace: --$_consume_next requires a value" >&2
    exit 2
fi
# Reset $@ to non-flag args
set -- "${_args[@]:-}"
unset _args _consume_next

# --------------------------------------------------------------------------- #
# Section 1 — Bootstrap (paths, env, config)                                   #
# --------------------------------------------------------------------------- #

# Rewrites every `scheme://user[:pass]@` in stdin, URLs embedded in free text included, to
# `scheme://***@`. Display only; git operations keep the real value. scp-style `git@host:path` has no secret.
_redact_url_text() {
    LC_ALL=C sed -E "s|([A-Za-z][A-Za-z0-9+.-]*://)[^/?#[:space:]'\"]*@|\\1***@|g"
}
_redact_url() {
    printf '%s\n' "$1" | _redact_url_text
}
# Appends the command's stdout+stderr to $LOG with credentials redacted; under pipefail the
# pipeline's status is the command's own, so callers' `if`/`|| rc=$?` see git's exit code.
_log_cmd() {
    local _rc=0
    "$@" 2>&1 | _redact_url_text >>"$LOG" || _rc=$?
    return "$_rc"
}

_self="${BASH_SOURCE[0]:-$0}"
if command -v realpath >/dev/null 2>&1; then _self="$(realpath "$_self")"; fi
SCRIPT_DIR="$(cd "$(dirname "$_self")" && pwd)"
unset _self
SCRIPT_PARENT="$(cd "$SCRIPT_DIR/.." && pwd)"

# Load .env from the sutando workspace early — non-interactive shells (cron,
# launchd) don't run user shell startup.
if [ -f "$SCRIPT_PARENT/.env" ]; then
    set -a
    # shellcheck disable=SC1091
    . "$SCRIPT_PARENT/.env"
    set +a
fi

# Resolve REPO_DIR (the sutando code checkout). Auto-detect from script path
# when invoked as `<repo>/scripts/sync-workspace.sh`; honor SUTANDO_REPO_DIR
# override; fall back to SCRIPT_PARENT as last resort.
if [ -n "${SUTANDO_REPO_DIR:-}" ]; then
    REPO_DIR="$SUTANDO_REPO_DIR"
elif [ -f "$SCRIPT_PARENT/CLAUDE.md" ] && [ -d "$SCRIPT_PARENT/skills" ] && [ -d "$SCRIPT_PARENT/.git" ]; then
    REPO_DIR="$SCRIPT_PARENT"
else
    REPO_DIR="$SCRIPT_PARENT"
fi
if [ ! -d "$REPO_DIR" ]; then
    echo "sync-workspace: repo not found at $REPO_DIR; set SUTANDO_REPO_DIR or invoke from <repo>/scripts/." >&2
    exit 1
fi

# Resolve WORKSPACE_DIR via the canonical M0 helper. SCRIPT_PARENT-anchored
# lookup so we don't fall through to a stale SUTANDO_REPO_DIR pin (see
# feedback_stale_repo_dir_pin memory).
if [ -f "$SCRIPT_PARENT/scripts/sutando-config.sh" ]; then
    WORKSPACE_DIR="$(bash "$SCRIPT_PARENT/scripts/sutando-config.sh" workspace)"
else
    echo "sync-workspace: sutando-config.sh helper not found beside this script. Cannot resolve workspace." >&2
    exit 1
fi
if [ -z "$WORKSPACE_DIR" ] || [ ! -d "$WORKSPACE_DIR" ]; then
    echo "sync-workspace: resolved WORKSPACE_DIR ($WORKSPACE_DIR) is empty or missing." >&2
    exit 1
fi

# Resolve vault URL via the PR-2 priority chain. The `.env` file was already
# `set -a; . .env; set +a`-loaded above, so SUTANDO_MEMORY_REPO appears as an
# env var if set in .env — no need to re-grep the file (eliminates the
# var=$(grep | head | ...) set-e trap class entirely; see Mini #1445 v4 Medium).
VAULT_URL=""
# Provenance for --status: resolution reports it on stderr as it runs, but
# --status is read long after those lines have scrolled away.
VAULT_URL_SOURCE=""
VAULT_URL_DECLINED=""
VAULT_URL_DECLINED_REASON=""

# Priority 1: --vault-url CLI flag (explicit)
if [ -n "$VAULT_URL_FLAG" ]; then
    VAULT_URL="$VAULT_URL_FLAG"
    VAULT_URL_SOURCE="--vault-url flag"
fi

# Priority 2+3: sutando.config.{local,base}.json → vault.remote_url
# (loader merges local + base + applies ${REPO_DIR} substitution)
if [ -z "$VAULT_URL" ] && [ -f "$SCRIPT_PARENT/scripts/sutando-config.sh" ]; then
    VAULT_URL="$(bash "$SCRIPT_PARENT/scripts/sutando-config.sh" vault-url 2>/dev/null || true)"
    [ -n "$VAULT_URL" ] && VAULT_URL_SOURCE="sutando.config"
fi

# Priority 4: legacy .env SUTANDO_MEMORY_REPO (warn-and-honor for one release)
if [ -z "$VAULT_URL" ] && [ -n "${SUTANDO_MEMORY_REPO:-}" ]; then
    VAULT_URL="$SUTANDO_MEMORY_REPO"
    VAULT_URL_SOURCE="SUTANDO_MEMORY_REPO (deprecated)"
    echo "sync-workspace: SUTANDO_MEMORY_REPO is deprecated; move vault URL to sutando.config.local.json under vault.remote_url." >&2
fi

# Priority 5: the workspace repo's own origin, adopted only when it already
# carries THIS workspace's own `host/*/<wsId>` branch.
if [ -z "$VAULT_URL" ] \
   && [ "$(git -C "$WORKSPACE_DIR" rev-parse --show-toplevel 2>/dev/null || true)" \
        = "$(cd "$WORKSPACE_DIR" && pwd -P)" ]; then
    _origin_url="$(git -C "$WORKSPACE_DIR" remote get-url origin 2>/dev/null || true)"
    # Read the id, never mint one: _ws_id() is defined below and persists a
    # fresh id, which would invent an identity no vault can be carrying.
    _wsid="$(tr -d '[:space:]' < "$WORKSPACE_DIR/.sutando-vault/ws-id" 2>/dev/null || true)"
    # The id goes into a ref glob, so it must match what _ws_id mints: a
    # persisted `*` asks for host/*/*, which any host branch anywhere answers.
    case "$_wsid" in
        [0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]) _wsid_ok=1 ;;
        *) _wsid_ok=0 ;;
    esac
    if [ -n "$_origin_url" ] && [ -z "$_wsid" ]; then
        VAULT_URL_DECLINED="$_origin_url"
        VAULT_URL_DECLINED_REASON="workspace has no .sutando-vault/ws-id to identify its vault branch"
        echo "sync-workspace: no vault URL configured, and this workspace has no .sutando-vault/ws-id to identify its vault branch; refusing to recover a URL from the workspace repo's origin ($(_redact_url "$_origin_url"))." >&2
    elif [ -n "$_origin_url" ] && [ "$_wsid_ok" != "1" ]; then
        VAULT_URL_DECLINED="$_origin_url"
        VAULT_URL_DECLINED_REASON="workspace ws-id is not a valid workspace id (expected six lowercase hex characters), so it identifies no vault branch"
        echo "sync-workspace: this workspace's .sutando-vault/ws-id is not a valid workspace id (expected six lowercase hex characters); refusing to recover a URL from the workspace repo's origin ($(_redact_url "$_origin_url"))." >&2
    elif [ -n "$_origin_url" ]; then
        # Unreachable is not the same answer as not-a-vault, and an operator
        # told the wrong one edits the wrong thing.
        _ls_rc=0
        _ls_out="$(GIT_TERMINAL_PROMPT=0 git ls-remote --heads "$_origin_url" "host/*/$_wsid" 2>/dev/null)" || _ls_rc=$?
        if [ "$_ls_rc" != "0" ]; then
            VAULT_URL_DECLINED="$_origin_url"
            VAULT_URL_DECLINED_REASON="unreachable this run, so it could not be confirmed either way"
            echo "sync-workspace: could not reach the workspace repo's origin ($(_redact_url "$_origin_url")) to confirm it is a vault; not recovering a URL from it this run." >&2
        elif [ -n "$_ls_out" ]; then
            VAULT_URL="$_origin_url"
            VAULT_URL_SOURCE="workspace repo origin, identity-verified (carries host/*/$_wsid)"
            echo "sync-workspace: no vault URL configured; recovered it from the workspace repo's own origin ($(_redact_url "$VAULT_URL")). Restore vault.remote_url in sutando.config.local.json to silence this." >&2
        else
            VAULT_URL_DECLINED="$_origin_url"
            VAULT_URL_DECLINED_REASON="carries no host/*/$_wsid branch, so this workspace has never pushed to it"
            echo "sync-workspace: the workspace repo's origin ($(_redact_url "$_origin_url")) carries no host/*/$_wsid branch, so it is not a vault this workspace has pushed to; refusing to recover a vault URL from it." >&2
        fi
        unset _ls_rc _ls_out
    fi
    unset _origin_url _wsid _wsid_ok
fi

# --------------------------------------------------------------------------- #
# Section 2 — Logging + UI                                                     #
# --------------------------------------------------------------------------- #

# Per-user log path: on multi-user machines a shared /tmp/sync-workspace.log is
# owned by whichever account wrote it first; the sticky bit blocks every other
# account from appending or replacing it. $TMPDIR is per-user on macOS.
LOG="${SYNC_WORKSPACE_LOG:-${TMPDIR:-/tmp}/sync-workspace.log}"


log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" >> "$LOG"; }

color_warn() {
    if [ -t 2 ] && [ -z "${NO_COLOR:-}" ]; then
        printf '\033[1;31m%s\033[0m\n' "$1" >&2
    else
        printf '%s\n' "$1" >&2
    fi
}

die() {
    color_warn "sync-workspace: $1"
    exit "${2:-1}"
}

# Host identity (used for `host/<host>` branch name + commit messages).
# SUTANDO_HOST_OVERRIDE is a TEST-ONLY shim — set per-invocation so the
# hermetic multi-host test can simulate two hosts from a single machine
# (sutando-workspace.test.sh Test 23, Codex P1.3 reproducer). Not for
# production use.
_host() {
    if [ -n "${_HOST_ONCE:-}" ]; then printf '%s\n' "$_HOST_ONCE"; return; fi
    # The configured label FIRST, through the one helper that reads
    # sutando.config*.json — a pin placed where the config lives is invisible to
    # a reader that only consults the process environment, and this one names
    # the vault branch.
    # Guarded: the bash parity test evals this function ALONE under `set -u`,
    # where the main body's $SCRIPT_PARENT does not exist.
    local _root="${SCRIPT_PARENT:-}"
    if [ -n "$_root" ] && [ -f "$_root/scripts/sutando-config.sh" ]; then
        local _cfg
        _cfg="$(bash "$_root/scripts/sutando-config.sh" host-label 2>/dev/null || true)"
        _cfg="${_cfg#"${_cfg%%[![:space:]]*}"}"
        _cfg="${_cfg%"${_cfg##*[![:space:]]}"}"
        if [ -n "$_cfg" ]; then
            printf '%s\n' "$_cfg"
            return
        fi
    fi
    # Fallback when the helper is absent (the script guards for that elsewhere).
    # Lockstep with `_host_label()` in src/util_paths.py. Precedence:
    #   1. $SUTANDO_HOST_LABEL (or legacy $SUTANDO_HOST_OVERRIDE)
    #   2. macOS `scutil --get LocalHostName` (stable Bonjour name)
    #   3. short `hostname`
    # scutil before hostname because a DHCP-assigned hostname can drift (e.g.
    # Comcast → Chis-MBP) and split per-host paths/branches from the stable
    # LocalHostName (Chis-MacBook-Pro). 2026-06-22 incident.
    local env="${SUTANDO_HOST_LABEL:-${SUTANDO_HOST_OVERRIDE:-}}"
    # Trim first: `[ -n "  " ]` is true, so a blank-but-set override became the
    # host label and produced a whitespace-named branch/dir. Lockstep with
    # _host_label()'s strip() — trim the ENDS only, so an (unusual but legal)
    # label containing a space is preserved rather than silently compacted.
    env="${env#"${env%%[![:space:]]*}"}"
    env="${env%"${env##*[![:space:]]}"}"
    if [ -n "$env" ]; then
        printf '%s\n' "$env"
        return
    fi
    # Capture scutil ONCE and guard exit-0-but-empty output (parity with the
    # py side's non-empty `.strip()` check) — an empty LocalHostName must not
    # win over the hostname fallback.
    local lhn="" _scutil="${SCUTIL_BIN:-/usr/sbin/scutil}"
    # Absolute by default: a restrictive PATH can omit /usr/sbin. Overridable
    # (SCUTIL_BIN) so a test can point this at a stub instead of a real binary.
    if [ -x "$_scutil" ]; then
        lhn="$("$_scutil" --get LocalHostName 2>/dev/null)"
    fi
    if [ -n "$lhn" ]; then
        printf '%s\n' "$lhn"
    else
        hostname | sed 's/\..*//'
    fi
}
# The label cannot change during one run, and each lookup starts a shell and a Python.
_HOST_ONCE=""
_HOST_ONCE="$(_host)" || _HOST_ONCE=""

# Workspace identity (used for `host/<host>/<wsId>` branch name).
# Persisted at <workspace>/.sutando-vault/ws-id — 6-char lowercase hex,
# generated on first --init and reused thereafter. Decouples branch identity
# from hostname so the same host can run multiple workspaces (different
# checkouts) without their vault branches colliding. The wsId travels WITH the
# workspace, so moving the same workspace to a different host keeps pushing
# to the same wsId branch under the new hostname subdirectory — that reflects
# "workspace is the identity" rather than "host is the identity."
#
# SUTANDO_WS_ID_OVERRIDE is a TEST-ONLY shim (sibling of SUTANDO_HOST_OVERRIDE)
# so the hermetic multi-workspace test can pin two known wsIds. Not for prod.
_ws_id() {
    local ws_id_file="$WORKSPACE_DIR/.sutando-vault/ws-id"
    # File wins when present — guarantees stable identity across invocations
    # and across env-var noise.
    if [ -f "$ws_id_file" ]; then
        tr -d '[:space:]' < "$ws_id_file"
        printf '\n'
        return 0
    fi
    # No existing file: figure out what wsId to materialize.
    local new_id
    if [ -n "${SUTANDO_WS_ID_OVERRIDE:-}" ]; then
        # Test-only shim pins the wsId to a known value and PERSISTS it so
        # subsequent invocations (e.g. a follow-up --status without the env)
        # read the same value from disk. That matches the production
        # "generate-then-persist" contract — override just supplies the seed
        # rather than letting /dev/urandom pick.
        new_id="$SUTANDO_WS_ID_OVERRIDE"
    else
        # Generate fresh: 6 lowercase hex chars (24 bits = 16M permutations;
        # collision probability negligible for any plausible host's number
        # of workspaces).
        new_id="$(LC_ALL=C tr -dc 'a-f0-9' </dev/urandom 2>/dev/null | head -c 6)"
        if [ -z "$new_id" ]; then
            # Fallback when /dev/urandom is unavailable (some CI sandboxes).
            new_id="$(date +%s%N 2>/dev/null | LC_ALL=C tr -dc 'a-f0-9' | tail -c 6)"
            [ -z "$new_id" ] && new_id="$(printf '%06x' $$)"
        fi
    fi
    mkdir -p "$(dirname "$ws_id_file")"
    printf '%s\n' "$new_id" > "$ws_id_file"
    log "_ws_id: generated fresh wsId $new_id for workspace $WORKSPACE_DIR"
    printf '%s\n' "$new_id"
}

# Composite host-and-workspace branch name segment. Joined with `/` so the
# resulting refspec `host/<hostname>/<wsId>` forms git's natural ref-tree
# hierarchy — e.g. `git for-each-ref refs/remotes/origin/host/<hostname>/`
# enumerates all workspaces on that one host.
_host_ws_segment() {
    printf '%s/%s\n' "$(_host)" "$(_ws_id)"
}

# --------------------------------------------------------------------------- #
# Section 3 — Lock (atomic mkdir, POSIX, no flock dependency)                  #
# --------------------------------------------------------------------------- #

LOCK_DIR="${SUTANDO_SYNC_LOCK_DIR:-/tmp/sync-workspace.lock.d}"

# Holder identity = pid + process start time, so a pid recycled after a reboot
# (/tmp survives reboots on macOS) fails the check instead of passing kill -0.
# Empty, not a failure, when the process is gone: under pipefail a failed ps would end the
# caller, so a killed run's lock was never reclaimed.
_proc_start() { { ps -o lstart= -p "$1" 2>/dev/null | tr -s ' ' | sed 's/^ //;s/ $//'; } || true; }

acquire_lock() {
    # Stale means the HOLDER IS GONE (or its identity does not match), not
    # "older than N minutes": a run whose report step outlasts the cadence must
    # not be overtaken by the next starter. The age bound below is a loud
    # backstop for a holder that is alive but wedged, not the liveness test.
    local max_min="${SUTANDO_SYNC_LOCK_MAX_MIN:-180}"
    if [ -d "$LOCK_DIR" ]; then
        local holder="" hstart="" now_start=""
        [ -f "$LOCK_DIR/pid" ] && holder="$(head -1 "$LOCK_DIR/pid" 2>/dev/null)"
        [ -f "$LOCK_DIR/start" ] && hstart="$(head -1 "$LOCK_DIR/start" 2>/dev/null)"
        [ -n "$holder" ] && now_start="$(_proc_start "$holder")"
        if [ -n "$holder" ] && [ -n "$now_start" ] && { [ -z "$hstart" ] || [ "$hstart" = "$now_start" ]; }; then
            if find "$LOCK_DIR" -maxdepth 0 -mmin +"$max_min" 2>/dev/null | grep -q .; then
                log "WARNING: lock holder pid $holder is alive but the lock is older than ${max_min} min — reclaiming (hung sync?)"
                echo "sync-workspace: WARNING reclaiming a ${max_min}+ min lock from live pid $holder (hung sync?)" >&2
                rm -rf "$LOCK_DIR"
            else
                log "Another sync (pid $holder) already in progress, exiting."
                echo "sync-workspace: another instance is running (pid $holder), skipping."
                exit 0
            fi
        elif [ -n "$holder" ]; then
            if [ -n "$now_start" ]; then
                log "Stale lock removed (pid $holder is alive but started at '$now_start', lock says '$hstart' — recycled pid)"
            else
                log "Stale lock removed (holder pid $holder is gone)"
            fi
            rm -rf "$LOCK_DIR"
        elif find "$LOCK_DIR" -maxdepth 0 -mmin +10 2>/dev/null | grep -q .; then
            # A lock with no pid file predates this rule; age is all it can say.
            log "Stale lock removed (no holder recorded, older than 10 min)"
            rm -rf "$LOCK_DIR"
        fi
    fi
    if ! mkdir "$LOCK_DIR" 2>/dev/null; then
        [ -d "$LOCK_DIR" ] || die "cannot create the lock $LOCK_DIR (missing parent or not writable); nothing synced"
        log "Another sync already in progress, exiting."
        echo "sync-workspace: another instance is running, skipping."
        exit 0
    fi
    echo "$$" > "$LOCK_DIR/pid"
    _proc_start "$$" > "$LOCK_DIR/start"
    trap 'rm -rf "$LOCK_DIR"' INT TERM
    trap '_note_backup_run "$?"; rm -rf "$LOCK_DIR"' EXIT
}

BACKUP_RUN=0
# One line for the health check: start of the latest backup run, how it ended (exit code, or
# "running" when it never did), and the last run that ended with 0 (the first run while none has).
_note_backup_run() {
    [ "$BACKUP_RUN" = 1 ] && [ -d "$WORKSPACE_DIR/.git" ] || return 0
    local _f="$WORKSPACE_DIR/.git/sutando-last-backup" _start _clean _now
    _now="$(date +%s)"
    { read -r _start _ _clean < "$_f"; } 2>/dev/null || true
    case "${_clean:-}" in ''|*[!0-9]*) _clean="$_now" ;; esac
    if [ "$1" = running ]; then _start="$_now"; fi
    if [ "$1" = 0 ]; then _clean="$_now"; fi
    { printf '%s %s %s\n' "$_start" "$1" "$_clean" > "$_f.tmp" && mv -f "$_f.tmp" "$_f"; } 2>/dev/null \
        || log "_note_backup_run: could not write $_f"
}

_begin_backup_run() {
    [ "$DRY_RUN" != 1 ] || return 0
    BACKUP_RUN=1
    _note_backup_run running
}

# --------------------------------------------------------------------------- #
# Section 4 — .gitignore generation                                             #
# --------------------------------------------------------------------------- #

# Compose .gitignore content to stdout (does not write). Used by both
# `generate_gitignore` (the writer) and the diff/warn logic to compare against
# an existing user-edited .gitignore. Whitelist mode: `*` ignores everything;
# selective un-ignore for the carrier set (ancestor dirs must each be
# un-ignored, gitignore can't re-include a child if parent is excluded).
# PR-3: emit gitignore lines for a single include path. Recursively un-ignores
# ancestor directories (gitignore can't include a child whose ancestor is
# excluded by `*`). Paths ending in `/` are treated as directories (emit
# ancestor `!prefix/` chain + final `!path/**`); paths without trailing `/`
# are files (ancestor chain + verbatim `!path`).
_emit_include_lines() {
    local path="$1"
    [ -z "$path" ] && return
    local is_dir=0
    if [[ "$path" == */ ]]; then
        is_dir=1
        path="${path%/}"
    fi
    # Ancestor chain: for dir-path = full chain; for file-path = parent chain only
    local chain_target="$path"
    [ "$is_dir" = "0" ] && [[ "$path" == */* ]] && chain_target="${path%/*}"
    # Emit ancestor un-ignores when there IS a directory chain
    if [ "$is_dir" = "1" ] || [[ "$path" == */* ]]; then
        local prefix="" part
        IFS='/' read -ra _parts <<<"$chain_target"
        for part in "${_parts[@]}"; do
            if [ -z "$prefix" ]; then prefix="$part"; else prefix="$prefix/$part"; fi
            echo "!${prefix}/"
        done
        unset IFS _parts
    fi
    # Final un-ignore
    if [ "$is_dir" = "1" ]; then
        echo "!${path}/**"
    else
        echo "!${path}"
    fi
}

# PR-3: emit gitignore line(s) for a single exclude path. Excludes carve out
# subpaths from an otherwise-included parent. For dirs emit `path/` + `path/**`;
# for files emit verbatim. Emitted AFTER includes so last-match wins.
_emit_exclude_lines() {
    local path="$1"
    [ -z "$path" ] && return
    if [[ "$path" == */ ]]; then
        local stripped="${path%/}"
        echo "${stripped}/"
        echo "${stripped}/**"
    else
        echo "${path}"
    fi
}

# Return success only for a literal host label that is safe to compare as a
# path segment. In particular, reject gitignore glob metacharacters and dot
# segments: vault.sync.include intentionally accepts patterns, and those are
# operator customizations rather than legacy per-host labels.
_is_literal_host_label() {
    local label="$1"
    [ "$label" != "." ] \
        && [ "$label" != ".." ] \
        && [[ "$label" =~ ^[[:alnum:]_.-]+$ ]]
}

# A pre-multi-host local config may still scope the carrier to exactly this
# machine's `hosts/<label>/` directory. That shape is unsafe now that peer
# subtrees form one durable aggregate: after a pull, carrier enforcement
# interprets every peer path as newly excluded and propagates its deletion.
# Widen only the literal validated current host label; gitignore patterns and
# nested paths retain their explicit operator-authored meaning.
_normalize_include_path() {
    local path="$1" own_host
    own_host="$(_host)"
    if _is_literal_host_label "$own_host" \
        && [ "$path" = "hosts/$own_host/" ]; then
        printf '%s\n' "hosts/*/"
        return 0
    fi
    printf '%s\n' "$path"
}

# Compose the sync rule set written to `<workspace>/.git/info/exclude`.
#
# Why `.git/info/exclude` and not `<workspace>/.gitignore`:
# The outer sutando repo ignores `workspace/*`, but a tracked-in-tree
# `workspace/.gitignore` with `!notes/` un-ignore rules was overriding
# that outer deny — gitignore's deeper-dir-wins precedence let inner
# un-ignores leak workspace content into the OUTER repo's `git status`
# (data-leak reproduced 2026-06-04: `workspace/.gitignore` and
# `workspace/notes/` showed as `??` in outer despite outer's `workspace/*`).
# `.git/info/exclude` lives INSIDE `.git/` which outer treats as opaque,
# so identical un-ignore rules here cannot cross the inner/outer boundary.
#
# Carrier set driven by vault.sync.{include,exclude} in
# sutando.config.{json,local.json} (PR-3). Edit those to customize.
_compose_exclude_content() {
    echo "# Generated by sync-workspace.sh — do not edit by hand."
    echo "# Source: scripts/sync-workspace.sh::_compose_exclude_content"
    echo "# Lives at <workspace>/.git/info/exclude — per-clone, not tracked."
    echo "# Outer sutando repo treats .git/ as opaque, so un-ignore (\`!\`)"
    echo "# rules below cannot leak across the inner/outer boundary."
    echo "# Carrier set driven by vault.sync.{include,exclude} in"
    echo "# sutando.config.{json,local.json}. Edit those to customize."
    echo ""
    echo "# Whitelist mode: ignore everything by default, un-ignore the carrier set."
    echo "*"

    # Includes from config (per-clone overrides in sutando.config.local.json)
    local include_list exclude_list path
    include_list="$(bash "$SCRIPT_PARENT/scripts/sutando-config.sh" vault-sync-include 2>/dev/null || true)"
    if [ -n "$include_list" ]; then
        echo ""
        echo "# Carrier set — from vault.sync.include"
        while IFS= read -r path; do
            [ -z "$path" ] && continue
            path="$(_normalize_include_path "$path")"
            _emit_include_lines "$path"
        done <<<"$include_list"
    fi

    # Excludes — emitted after includes so gitignore last-match wins
    exclude_list="$(bash "$SCRIPT_PARENT/scripts/sutando-config.sh" vault-sync-exclude 2>/dev/null || true)"
    if [ -n "$exclude_list" ]; then
        echo ""
        echo "# Carve-outs — from vault.sync.exclude"
        while IFS= read -r path; do
            [ -z "$path" ] && continue
            _emit_exclude_lines "$path"
        done <<<"$exclude_list"
    fi

    echo ""
    echo "# Hard-deny credentials regardless of carrier set"
    echo ".env*"
    echo "*.heartbeat"
    echo "*.alive"
    echo "*.sentinel"
    echo "*.pid"
    # Secret material — name-pattern deny (M3). The deny list above caught
    # transient state + .env*; it did NOT cover SSH private keys or
    # cert/key material, which would be carried if they ever landed in a
    # synced path. These are gitignore-style globs composed into
    # .git/info/exclude. Public keys (*.pub) are intentionally NOT denied.
    echo "id_rsa"
    echo "id_dsa"
    echo "id_ecdsa"
    echo "id_ed25519"
    echo "*.pem"
    echo "*.key"
    echo "*.p12"
    echo "*.pfx"
    echo "*.ppk"
    echo "*.keystore"
    echo "*.jks"
}

# Print `existing` with a legacy per-host carrier scope rewritten to the shared
# `hosts/*/` form. Unchanged when the host label is not a literal path segment.
_widen_legacy_host_scope() {
    local existing="$1" own_host
    own_host="$(_host)"
    if ! _is_literal_host_label "$own_host"; then
        cat "$existing"
        return 0
    fi
    awk -v host="$own_host" '
        $0 == "!hosts/" host "/" {
            print "!hosts/*/"
            next
        }
        $0 == "!hosts/" host "/**" {
            print "!hosts/*/**"
            next
        }
        { print }
    ' "$existing"
}

# Return success only when an existing generated rule set differs from the
# desired one solely because one or more legacy `!hosts/<label>/` entries need
# widening to `!hosts/*/`. This narrow comparison preserves the existing
# operator-edit protection while allowing the #2391 safety migration to heal
# automatically on the next sync tick.
_is_safe_legacy_host_scope_widening() {
    local existing="$1" desired="$2" own_host
    own_host="$(_host)"
    _is_literal_host_label "$own_host" || return 1
    cmp -s <(_widen_legacy_host_scope "$existing") "$desired"
}

# Comments and blanks are inert in gitignore, so header drift between generated
# versions must not decide whether a refresh is safe.
_exclude_rules_only() {
    grep -vE '^[[:space:]]*(#|$)' "$1" | sort
}

# A previously-generated exclude whose ONLY difference is carve-outs the shipped
# config now adds is safe to refresh: no operator-authored rule is lost.
_is_safe_carveout_addition() {
    local existing="$1" desired="$2" shipped shipped_rules line path widened rc
    # Compare against the HOST-WIDENED existing content: the two safe migrations are
    # independent, so a file needing both was refused by each recognizer alone.
    widened="$(mktemp -t sync-workspace-widened.XXXXXX)" || return 1
    _widen_legacy_host_scope "$existing" > "$widened"
    existing="$widened"
    shipped="$(bash "$SCRIPT_PARENT/scripts/sutando-config.sh" vault-sync-exclude 2>/dev/null || true)"
    [ -n "$shipped" ] || { rm -f "$widened"; return 1; }
    # Compare against what the composer EMITS, not the raw config value: a
    # directory yields both `p/` and `p/**`, and a real older file lacks all of them.
    shipped_rules=""
    while IFS= read -r path; do
        [ -n "$path" ] || continue
        shipped_rules+="$(_emit_exclude_lines "$path")"$'\n'
    done <<<"$shipped"
    shipped="$shipped_rules"
    rc=0
    # Refuse if the refresh would DROP any rule the existing file carries.
    if [ -n "$(comm -23 <(_exclude_rules_only "$existing") <(_exclude_rules_only "$desired"))" ]; then
        rc=1
    else
        # Every added rule must be a shipped carve-out, never an operator's line.
        while IFS= read -r line; do
            [ -n "$line" ] || continue
            grep -qxF -- "$line" <<< "$shipped" || { rc=1; break; }
        done < <(comm -13 <(_exclude_rules_only "$existing") <(_exclude_rules_only "$desired"))
    fi
    rm -f "$widened"
    return "$rc"
}

# Write `<workspace>/.git/info/exclude` from the composed content. Also
# deletes a legacy `<workspace>/.gitignore` if one exists (migration from
# the pre-(6) layout that wrote rules to that tracked-in-tree path).
#
# Pro #1445 review fix #3: don't silently clobber an existing exclude file.
# If the file exists AND differs from what we'd write, refuse to overwrite
# unless the operator passes `--force-gitignore`. Print a diff so they can
# see what would change. The risk this protects against: an
# operator-edited exclude file that explicitly blocks something the user
# DOES want synced would silently get reinstated by overwrite → data loss
# in the vault.
generate_exclude() {
    local exclude_path tmp_path legacy_gitignore
    exclude_path="$WORKSPACE_DIR/.git/info/exclude"
    legacy_gitignore="$WORKSPACE_DIR/.gitignore"
    tmp_path="$(mktemp -t sync-workspace-exclude.XXXXXX)"
    _compose_exclude_content > "$tmp_path"

    # Migration: an in-tree .gitignore is the leak source — drop it. The
    # rules now live in .git/info/exclude (per-clone, opaque to outer).
    #
    # If it is TRACKED — an older host committed it to the vault, and its own
    # `!.gitignore` rule self-tracks it — a plain `rm -f` deletes only the
    # local copy: the file is re-materialized on the next peer pull/merge, so
    # the inner/outer leak (workspace content showing in the OUTER repo's
    # status; see the boundary note above) recurs forever. `git rm` instead, so
    # the untrack is committed and propagates through the vault history — the
    # file then disappears from every device on its next pull. Fall back to
    # `rm -f` when untracked (fresh local cruft, or pre-first-commit --init).
    if [ -f "$legacy_gitignore" ] && [ "$DRY_RUN" != "1" ]; then
        if git -C "$WORKSPACE_DIR" ls-files --error-unmatch .gitignore >/dev/null 2>&1; then
            git -C "$WORKSPACE_DIR" rm -q -f .gitignore
            log "generate_exclude: git-rm'd TRACKED in-tree $legacy_gitignore (untrack propagates via vault; rules live in .git/info/exclude)"
        else
            rm -f "$legacy_gitignore"
            log "generate_exclude: removed untracked in-tree $legacy_gitignore (rules moved to .git/info/exclude)"
        fi
    fi

    # NB: do NOT mkdir in --dry-run. Creating `.git/info` when no real repo
    # exists leaves a STUB `.git/` (a lone `info/`, no HEAD/objects). A later
    # `_init_impl` then sees `.git` present, skips `git init`, and git walks UP
    # to a parent repo's worktree (e.g. a submodule) — hijacking it. A dry-run
    # must never mutate state. (See the toplevel-isolation guard in _init_impl.)
    if [ "$DRY_RUN" != "1" ] && [ ! -d "$WORKSPACE_DIR/.git/info" ]; then
        mkdir -p "$WORKSPACE_DIR/.git/info"
    fi

    if [ -f "$exclude_path" ]; then
        if diff -q "$exclude_path" "$tmp_path" >/dev/null 2>&1; then
            # Identical — no-op
            rm -f "$tmp_path"
            log "generate_exclude: existing $exclude_path matches; no-op"
            return 0
        fi
        # `.git/info/exclude` ships with a stock git-init comment header
        # only (no `*` rule). Treat that case as "first generation, not
        # operator-customized" and overwrite without prompting.
        if ! grep -qE '^[^#]' "$exclude_path" 2>/dev/null; then
            log "generate_exclude: existing $exclude_path is stock comments only; overwriting"
        elif _is_safe_legacy_host_scope_widening "$exclude_path" "$tmp_path"; then
            log "generate_exclude: safely widened legacy hosts/<label>/ carrier rules to hosts/*/"
            color_warn "sync-workspace: widened legacy hosts/<label>/ carrier rules to hosts/*/ so peer host state remains durable"
        elif _is_safe_carveout_addition "$exclude_path" "$tmp_path"; then
            log "generate_exclude: refreshed a previously-generated exclude with shipped carve-outs only"
            color_warn "sync-workspace: added shipped carve-out(s) to the existing exclude file; no operator rule was removed"
        elif [ "$FORCE_GITIGNORE" != "1" ]; then
            color_warn "sync-workspace: $exclude_path EXISTS and DIFFERS from the generated content."
            color_warn "Refusing to overwrite (operator-authored content may block carrier-set paths)."
            echo "" >&2
            echo "Diff (existing → would-be-generated):" >&2
            # NB: `diff` exits 1 when files differ + `head -40` may SIGPIPE on
            # long output → with `set -euo pipefail` the pipeline exits nonzero,
            # tripping set -e before tmp_path cleanup. Mini #1445 v3 Medium fix.
            diff -u "$exclude_path" "$tmp_path" 2>&1 | head -40 >&2 || true
            echo "" >&2
            echo "To overwrite anyway: pass --force-gitignore" >&2
            echo "(Or merge desired changes into the existing file by hand.)" >&2
            rm -f "$tmp_path"
            return 1
        else
            log "generate_exclude: overwriting existing $exclude_path (--force-gitignore)"
        fi
    fi

    if [ "$DRY_RUN" = "1" ]; then
        echo "DRY-RUN: would write $exclude_path ($(wc -l < "$tmp_path" | tr -d ' ') lines)" >&2
        rm -f "$tmp_path"
        return 0
    fi
    mv "$tmp_path" "$exclude_path"
    log "generate_exclude: wrote $exclude_path"
}

# Carrier-set enforcement, pre-stage half — heal the exclude rules and
# untrack anything that is tracked but now excluded. Runs on EVERY push
# tick, not just --init: the 2026-06-11 incident showed a workspace whose
# info/exclude was never written (a stale engine copy ran the hooks for
# weeks) — and because gitignore-class rules never untrack already-tracked
# files, channel-token .env files + 5,130 task/result files ratcheted into
# vault history with no path back. generate_exclude is a cheap no-op when
# current, and the untrack walk only pays when rules and index disagree.
_enforce_carrier_set_pre() {
    # Respect an operator-customized exclude file: generate_exclude returns 1
    # and prints the diff in that case; the tick continues against the
    # operator's rules rather than dying.
    generate_exclude || log "_enforce_carrier_set_pre: keeping operator-authored exclude file (see warning above)"
    local _untracked_n=0 _ex
    # `git check-ignore --stdin` exits 1 when nothing matches — that exit
    # dies inside the process substitution, which set -e does not observe;
    # the loop simply sees no input. NUL-delimited for metachar/space paths.
    # --no-index is LOAD-BEARING: without it check-ignore consults the index
    # and never reports tracked files as ignored — which is precisely the
    # population this walk exists to untrack (verified live 2026-06-11: the
    # 5,130-file walk found zero candidates until this flag).
    while IFS= read -r -d '' _ex; do
        git rm -q --cached -- "$_ex" 2>/dev/null || true
        _untracked_n=$((_untracked_n + 1))
    done < <(git ls-files -z | git check-ignore -z --stdin --no-index 2>/dev/null)
    if [ "$_untracked_n" -gt 0 ]; then
        log "_enforce_carrier_set_pre: untracked $_untracked_n newly-excluded file(s) from the vault index"
        echo "sync-workspace: carrier-set enforcement untracked $_untracked_n file(s) that exclude rules no longer cover (content stays on disk; untrack propagates via vault)" >&2
    fi
}

# Carrier-set enforcement, post-stage half — refuse credential-shaped files
# at the staging boundary even when exclude rules missed them (defense in
# depth; the exclude file is config, this is policy). File-level refusal,
# not run-level: dying here would wedge every future tick behind one bad
# path — silent staleness, the exact failure mode sync exists to prevent.
_credential_shaped_path() {
    case "$1" in
        # NB: deliberately NOT a bare `*token*.json` — that matched
        # design-tokens-starter.json (a UI template) on first live run.
        # Credential-shaped means: .env family, credentials*.json, and
        # files whose basename is exactly token.json / *_token.json /
        # *-token.json (cloud-auth.json style lives under state/auth/,
        # which is never tracked to begin with).
        .env|*/.env|.env.*|*/.env.*|*credentials*.json|token.json|*/token.json|*_token.json|*-token.json) return 0 ;;
    esac
    return 1
}

# Tell the owner once per path that a credential-shaped file is being kept out of the backup.
# $2 = "tracked" when the vault already has the file.
_alert_secret_once() {
    local _seen _msg
    _seen="$(git rev-parse --git-dir)/sutando-secret-alerted"
    grep -Fxq -- "${2:-new} $1" "$_seen" 2>/dev/null && return 0
    if [ "${2:-}" = "tracked" ]; then
        _msg="'$1' looks like a credential and is already in the vault; your edit was not synced. Remove it from the vault deliberately (see docs/workspace-sync.md), or add it to vault.sync.exclude."
    else
        _msg="Workspace backup is keeping '$1' out of the vault: it looks like a credential file. It stays on disk. To stop this alert for good, move it out of the workspace or add it to vault.sync.exclude."
    fi
    _alert_owner "$_msg" && printf '%s\n' "${2:-new} $1" >> "$_seen"
    return 0
}

# Fails when it cannot scan or clean up, or a credential-shaped change is still staged after.
_refuse_staged_secrets() {
    local _secret_hits=0 _sf _list
    _list="$(git rev-parse --git-dir)/sutando-secret-scan"
    git diff --cached --no-renames --name-only --diff-filter=AMT -z > "$_list" || return 1
    while IFS= read -r -d '' _sf; do
        if _credential_shaped_path "$_sf"; then
            # A file the vault already has keeps its committed version: untracking it would
            # commit a deletion that removes the peers' working copies.
            if git cat-file -e "HEAD:$_sf" 2>/dev/null; then
                git reset -q HEAD -- ":(literal)$_sf" 2>/dev/null || return 1
                color_warn "sync-workspace: SECRET-GUARD kept the vault's version of '$_sf' (credential-shaped path); the edit stays on disk, unsynced"
                _alert_secret_once "$_sf" tracked
            else
                git rm -q --cached -- ":(literal)$_sf" 2>/dev/null || git reset -q HEAD -- ":(literal)$_sf" 2>/dev/null || return 1
                color_warn "sync-workspace: SECRET-GUARD refused '$_sf' (credential-shaped path) — kept on disk, never synced"
                _alert_secret_once "$_sf"
            fi
            _secret_hits=$((_secret_hits + 1))
        fi
    done < "$_list"
    # --diff-filter=AMT is LOAD-BEARING (T: a file turned into a symlink is a new write): a staged DELETION of a secret is the
    # carrier-set untrack doing its job — on first live run the unfiltered
    # loop matched those D entries and its reset fallback RESTORED the .env
    # files to the index, silently undoing the heal (caught 2026-06-11).
    git diff --cached --no-renames --name-only --diff-filter=AMT -z > "$_list" || return 1
    while IFS= read -r -d '' _sf; do
        _credential_shaped_path "$_sf" || continue
        log "_refuse_staged_secrets: '$_sf' is still staged after cleanup"
        return 1
    done < "$_list"
    [ "$_secret_hits" -gt 0 ] && log "_refuse_staged_secrets: refused $_secret_hits credential-shaped file(s)"
    return 0
}

_max_file_bytes() { echo $(( ${SUTANDO_SYNC_MAX_FILE_MB:-50} * 1048576 )); }

# A live SQLite file copied mid-write is corrupt, and these grow past any size cap.
_refused_sqlite_path() {
    local _lc
    [ "${SUTANDO_SYNC_ALLOW_SQLITE:-0}" = "1" ] && return 1
    _lc="$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')"
    case "$_lc" in
        *.sqlite|*.sqlite3|*.db|*.sqlite-*|*.sqlite3-*|*.db-wal|*.db-shm|*.db-journal) return 0 ;;
    esac
    return 1
}

# Carrier files that must never be staged, NUL-separated: new SQLite files, and any
# new or modified file over the cap. Fails when the scan could not finish.
_oversize_candidates() {
    local _p _list
    _list="$(git rev-parse --git-dir)/sutando-stage-candidates"
    git ls-files -z -o --exclude-standard > "$_list" || return 1
    while IFS= read -r -d '' _p; do
        if _refused_sqlite_path "$_p"; then printf '%s\0' "$_p"; fi
    done < "$_list"
    git ls-files -z -m --exclude-standard >> "$_list" || return 1
    while IFS= read -r -d '' _p; do
        if [ -f "$_p" ] && [ ! -L "$_p" ]; then printf './%s\0' "$_p"; fi
    done < "$_list" \
        | xargs -0 sh -c 'm=$1; e=$2; shift 2; [ $# -eq 0 ] && exit 0
            find "$@" -prune -type f -size +"$m"c -print0 2>"$e" && exit 0
            grep -q . "$e" && ! grep -qv "No such file or directory" "$e"' \
            sh "$(_max_file_bytes)" "$_list.err" \
        | while IFS= read -r -d '' _p; do printf '%s\0' "${_p#./}"; done
}

# `git add` that never hashes a refused file (a 200 MB SQLite file every tick fills the store).
# Returns 2, staging nothing, when the size scan fails; git's own code when `git add` fails.
_stage_carrier() {
    local _p _n=0 _specs _cands
    _specs="$(git rev-parse --git-dir)/sutando-stage-pathspec"
    _cands="$_specs.candidates"
    if ! _oversize_candidates > "$_cands"; then
        log "_stage_carrier: size scan failed; staged nothing"
        color_warn "sync-workspace: SIZE-GUARD scan failed, so nothing was staged this run; see $LOG"
        return 2
    fi
    printf '.\0' > "$_specs"
    while IFS= read -r -d '' _p; do
        printf ':(exclude,literal)%s\0' "$_p" >> "$_specs"
        _n=$((_n + 1))
        if git ls-files --error-unmatch -- "$_p" >/dev/null 2>&1; then _alert_tracked_oversize "$_p"; fi
        log "_stage_carrier: refused '$_p' (SQLite file or over ${SUTANDO_SYNC_MAX_FILE_MB:-50} MB)"
    done < "$_cands"
    if [ "$_n" -gt 0 ]; then
        color_warn "sync-workspace: SIZE-GUARD kept $_n file(s) out of the vault (SQLite, or over ${SUTANDO_SYNC_MAX_FILE_MB:-50} MB); they stay on disk. See $LOG"
    fi
    git add "$@" --pathspec-from-file="$_specs" --pathspec-file-nul || return
    if ! _unstage_refused; then
        color_warn "sync-workspace: SIZE-GUARD could not unstage a refused file, so this run stops; see $LOG"
        return 2
    fi
}

# The pathspec only filters this run's `git add`; an entry staged earlier must be checked too.
# New SQLite files leave the index; an over-cap blob goes back to HEAD's version, or out.
_unstage_refused() {
    local _max _st _p _size _inv
    _max="$(_max_file_bytes)"
    _inv="$(git rev-parse --git-dir)/sutando-staged-inventory"
    git diff --cached --no-renames --name-status -z --diff-filter=AM > "$_inv" || return 1
    while IFS= read -r -d '' _st && IFS= read -r -d '' _p; do
        # A nested repo is staged as a gitlink whose commit is not in this object store.
        case "$(git ls-files -s -- ":(literal)$_p")" in 160000\ *) continue ;; esac
        _size="$(git cat-file -s ":$_p")" || return 1
        if [ "$_st" = "A" ] && _refused_sqlite_path "$_p"; then :
        elif [ "$_size" -gt "$_max" ]; then :
        else continue
        fi
        # Index-only removals: the file on disk is never touched.
        if [ "$_st" = "M" ]; then
            git reset -q HEAD -- ":(literal)$_p" || return 1
            _alert_tracked_oversize "$_p"
        else
            git update-index --force-remove -- "$_p" || return 1
        fi
        log "_unstage_refused: unstaged '$_p' (SQLite file or over ${SUTANDO_SYNC_MAX_FILE_MB:-50} MB; kept on disk)"
        color_warn "sync-workspace: SIZE-GUARD unstaged '$_p' (SQLite, or over ${SUTANDO_SYNC_MAX_FILE_MB:-50} MB); it stays on disk"
    done < "$_inv"
}

# Count of blobs over the cap in commits $2 (default HEAD) has and the vault does not; $1 = the
# vault tip, or empty. Fails when that range cannot be scanned.
_unpushed_oversize_count() {
    local _bases=() _not=() _ref _objs
    [ -n "$1" ] && _bases+=("$1")
    while IFS= read -r _ref; do _bases+=("$_ref"); done \
        < <(git for-each-ref --format='%(objectname)' refs/remotes/origin/)
    [ "${#_bases[@]}" -gt 0 ] && _not=(--not "${_bases[@]}")
    _objs="$(git rev-list --objects "${2:-HEAD}" ${_not[@]+"${_not[@]}"})" || return 1
    printf '%s\n' "$_objs" | cut -d ' ' -f 1 | sed '/^$/d' \
        | git cat-file --batch-check='%(objecttype) %(objectsize)' \
        | awk -v max="$(_max_file_bytes)" '$1 == "blob" && $2 > max { n++ } END { print n + 0 }'
}

# Commits made before the guard can hold a file the vault refuses, failing every push.
# Returns 0 (blocked; the owner is told once how to recover), 1 (clear), 2 (scan failed).
_push_blocked_by_oversize() {
    local _remote_sha="$2" _n _mark
    _mark="$(git rev-parse --git-dir)/sutando-stuck-alerted"
    # Without a confirmed, local remote tip the unpushed range is unknown; the push decides.
    [ "${3:-}" != "unverified" ] || return 1
    if [ -n "$_remote_sha" ]; then
        git cat-file -e "${_remote_sha}^{commit}" 2>/dev/null || return 1
    fi
    if ! _n="$(_unpushed_oversize_count "$_remote_sha")"; then
        log "_push_blocked_by_oversize: could not scan the unpushed commits; not pushing"
        color_warn "sync-workspace: SIZE-GUARD could not scan the unpushed commits, so nothing was pushed; see $LOG"
        return 2
    fi
    if [ "$_n" -eq 0 ]; then rm -f "$_mark"; return 1; fi
    log "_push_blocked_by_oversize: unpushed commits hold $_n file(s) over ${SUTANDO_SYNC_MAX_FILE_MB:-50} MB; not pushing"
    color_warn "sync-workspace: SIZE-GUARD not pushing: unpushed commits hold $_n file(s) over ${SUTANDO_SYNC_MAX_FILE_MB:-50} MB"
    [ -f "$_mark" ] && return 0
    _alert_owner "Workspace backup is stuck: a commit not yet in the vault holds a file over ${SUTANDO_SYNC_MAX_FILE_MB:-50} MB, so nothing is pushed. Your files are safe on disk. To fix, run this once; it commits your changes again without the big files, which stay on disk:
bash $(printf '%q' "$REPO_DIR/scripts/sync-workspace.sh") --recover-oversize" && : > "$_mark"
    return 0
}

# Pushes HEAD to this host's branch; every push attempt feeds the consecutive-failure alert.
# $3 = "unverified" when ls-remote failed.
_push_host_branch() {
    local _b=0
    _push_blocked_by_oversize "$1" "$2" "${3:-}" || _b=$?
    case "$_b" in
        0) return 1 ;;
        2) _record_push_result fail; return 1 ;;
    esac
    if _log_cmd git push origin "HEAD:refs/heads/host/$1"; then
        _record_push_result ok
        return 0
    fi
    _record_push_result fail
    return 1
}

# Failed pushes went unnoticed for weeks when only stderr knew; count them and tell the owner.
# $2 = what the alert says instead, for a refusal that a retry does not clear.
_record_push_result() {
    local _f _told _n=0 _limit="${SUTANDO_SYNC_PUSH_FAIL_ALERT:-3}" _msg
    case "$_limit" in ''|*[!0-9]*|0)
        color_warn "sync-workspace: SUTANDO_SYNC_PUSH_FAIL_ALERT='$_limit' is not a positive number; using 3"
        _limit=3 ;;
    esac
    _f="$(git rev-parse --git-dir)/sutando-push-failures"
    _told="$(git rev-parse --git-dir)/sutando-push-alerted"
    if [ "$1" = "ok" ]; then rm -f "$_f" "$_told" "$(git rev-parse --git-dir)/sutando-stuck-alerted"; return 0; fi
    [ -f "$_f" ] && _n="$(tr -dc '0-9' < "$_f")"
    _n=$(( ${_n:-0} + 1 ))
    echo "$_n" > "$_f"
    # Once per streak, counted from the alert that could be queued: one that could not is tried again.
    [ "$_n" -ge "$_limit" ] && [ ! -e "$_told" ] || return 0
    _msg="Workspace backup has failed to push $_n times in a row, so nothing new reaches your vault. Details: $LOG. Retry: bash $REPO_DIR/scripts/sync-workspace.sh --push-only"
    [ -z "${2:-}" ] || _msg="$2"
    log "_record_push_result: alerting owner after $_n consecutive push failures"
    if _alert_owner "$_msg"; then : > "$_told" || true; fi
    return 0
}

ALERT_SEQ=0
# Fails when the alert could not be queued. Each alert gets its own result name.
_alert_owner() {
    local _ts _rc=0
    color_warn "sync-workspace: $1"
    mkdir -p "$WORKSPACE_DIR/results" 2>/dev/null || true
    ALERT_SEQ=$((ALERT_SEQ + 1))
    _ts=$(( $(date +%s) * 1000 + ALERT_SEQ ))
    while [ -e "$WORKSPACE_DIR/results/proactive-$_ts.txt" ]; do _ts=$((_ts + 1)); done
    printf '%s\n' "$1" | python3 "$REPO_DIR/src/result_publish.py" \
        "$WORKSPACE_DIR/results/proactive-$_ts.txt" --machine-notice >/dev/null 2>&1 || _rc=$?
    [ "$_rc" -eq 0 ] || log "_alert_owner: could not queue the owner alert"
    bash "$REPO_DIR/src/macos-notify.sh" "$1" "Sutando sync" >/dev/null 2>&1 || true
    return "$_rc"
}

# A tracked file that grows past the cap silently stops syncing; tell the owner once per path.
_alert_tracked_oversize() {
    local _seen
    _seen="$(git rev-parse --git-dir)/sutando-size-alerted"
    grep -Fxq -- "$1" "$_seen" 2>/dev/null && return 0
    _alert_owner "Workspace backup stopped syncing '$1': it grew past ${SUTANDO_SYNC_MAX_FILE_MB:-50} MB. The vault keeps its last version and the file stays on disk." \
        && printf '%s\n' "$1" >> "$_seen"
    return 0
}

# A host owns its own hosts/<label>/ subtree. This deletion-focused guard
# refuses any staged removal below a foreign label before commit/push,
# including the source side of a rename. It catches both stale carrier rules
# and future writers that accidentally treat absence as permission to delete a
# peer's durable state. In-place foreign-file modifications are outside this
# guard's #2391 deletion scope. The existing explicit force switch remains the
# operator escape hatch for intentional recovery.
_refuse_foreign_host_deletions() {
    [ "${SUTANDO_FORCE_SYNC:-0}" = "1" ] && return 0

    local own_host foreign_hits=0 path relative path_host first_path=""
    own_host="$(_host)"
    while IFS= read -r -d '' path; do
        case "$path" in
            hosts/*/*)
                relative="${path#hosts/}"
                path_host="${relative%%/*}"
                if [ -n "$path_host" ] && [ "$path_host" != "$own_host" ]; then
                    foreign_hits=$((foreign_hits + 1))
                    [ -z "$first_path" ] && first_path="$path"
                fi
                ;;
        esac
    done < <(git diff --cached --no-renames --name-only --diff-filter=D -z)

    if [ "$foreign_hits" -eq 0 ]; then
        return 0
    fi

    log "_refuse_foreign_host_deletions: ABORT — would delete $foreign_hits foreign host file(s); first=$first_path own_host=$own_host"
    echo "sync-workspace: refusing push — would delete $foreign_hits foreign host file(s) (first: $first_path). Only '$own_host' may write its hosts/<label>/ subtree. Restore/pull the peer state, or set SUTANDO_FORCE_SYNC=1 for an intentional recovery." >&2
    git reset -q
    return 1
}

# Snapshot the per-host config from the canonical Claude config dir into
# <workspace>/hosts/<host>/ so it's carried by the hosts/*/ vault glob and
# survives a rebuild. Startup exports this same path as CLAUDE_CONFIG_DIR for
# Claude Code / the bridges. Resolve it from config here because launchd/cron
# does not reliably inherit that export; falling back to ~/.claude would copy
# stale pre-migration access state over the live backup.
#
# NOT snapshotted: PERSONAL_CLAUDE.md / stand-identity.json / tab-aliases.json —
# those follow the RELOCATION model (migrator one-time move + personal_path /
# CLAUDE.md readers that prefer hosts/<host>/). Snapshotting them would make the
# reader prefer a stale snapshot over the live root file.
#
# Secret-safe: copies ONLY access.json, never the sibling .env (bot tokens).
# Non-fatal by construction: every step tolerates failure and the function
# returns 0, so a snapshot hiccup can never block the push.
_snapshot_per_host_config() {
    local _cfg
    _cfg="$(bash "$SCRIPT_PARENT/scripts/sutando-config.sh" claude-sutando-config-dir)" || return 0
    local _host_dir="$WORKSPACE_DIR/hosts/$(_host)"
    mkdir -p "$_host_dir" 2>/dev/null || return 0

    if [ -f "$_cfg/settings.json" ]; then
        cp -p "$_cfg/settings.json" "$_host_dir/settings.json" 2>/dev/null || true
    fi

    # Channel access.json only (allowlists / TOFU / tier-maps). Never the
    # sibling .env — that's a hard-denied secret.
    local _ch _svc
    for _ch in "$_cfg"/channels/*/access.json; do
        [ -f "$_ch" ] || continue
        _svc="$(basename "$(dirname "$_ch")")"
        mkdir -p "$_host_dir/channels/$_svc" 2>/dev/null || continue
        cp -p "$_ch" "$_host_dir/channels/$_svc/access.json" 2>/dev/null || true
    done

    # build_log.md is per-host (F1 decision) but its loop-writer keeps it at the
    # workspace root and reads it from there — so it's snapshot-model like the
    # files above (live at root, backup here; nothing reads the hosts/ copy live,
    # so no read/write skew). Its root entry is dropped from vault.sync.include
    # in tandem with this (it was colliding across hosts as a bare carried path);
    # this snapshot is what carries it per-host instead.
    if [ -f "$WORKSPACE_DIR/build_log.md" ]; then
        cp -p "$WORKSPACE_DIR/build_log.md" "$_host_dir/build_log.md" 2>/dev/null || true
    fi
    return 0
}

# Guard against running push/pull on a workspace that has a `.git` directory
# but was never properly sync-initialized. Without this, a stray `.git` (from
# a half-completed prior init, a backup restore, or operator-`git init` for
# unrelated reasons) lets `_push_only_impl` run `git add -A` against a tree
# with NO whitelist, silently staging + committing + pushing the WHOLE
# workspace — credentials, media, vendor caches, everything. Lucy's Maddy
# v0.8 migration report (2026-06-06): plain `bash scripts/sync-workspace.sh`
# silent-committed an uninitialized state.
#
# Sentinels we accept as proof of a real init (either suffices):
#   1. `.git/info/exclude` contains the generator marker from
#      `_compose_exclude_content()` — proves we wrote the whitelist.
#   2. `.sutando-vault/ws-id` — proves _init_impl reached its ws-id step (PR #1459).
#
# If neither is present, refuse with a clear error pointing to --init.
# Override: `SUTANDO_SYNC_SKIP_INIT_GUARD=1` for an operator who knows what
# they're doing (e.g. resurrecting a pre-marker init from before this fix).
_assert_sync_initialized() {
    local _caller="${1:-sync}"
    [ "${SUTANDO_SYNC_SKIP_INIT_GUARD:-0}" = "1" ] && return 0

    local _exclude="$WORKSPACE_DIR/.git/info/exclude"
    local _wsid="$WORKSPACE_DIR/.sutando-vault/ws-id"
    if [ -f "$_exclude" ] && grep -q "Generated by sync-workspace.sh" "$_exclude" 2>/dev/null; then
        return 0
    fi
    if [ -f "$_wsid" ]; then
        return 0
    fi
    die "${_caller}: $WORKSPACE_DIR has .git but sync was never initialized (no whitelist marker in .git/info/exclude and no .sutando-vault/ws-id). Refusing to push — git add -A here would commit the WHOLE workspace tree with NO carrier-set filter. Run: bash scripts/sync-workspace.sh --init  (or set SUTANDO_SYNC_SKIP_INIT_GUARD=1 to bypass at your own risk)"
}

# --------------------------------------------------------------------------- #
# Section 5 — Subcommand bodies                                                #
# --------------------------------------------------------------------------- #

cmd_init() {
    acquire_lock
    _init_impl
}

_init_impl() {
    [ -z "$VAULT_URL" ] && die "init: SUTANDO_VAULT not set in env or .env"

    cd "$WORKSPACE_DIR" || die "init: cannot cd to $WORKSPACE_DIR"
    _finish_pending_rollback
    _assert_no_pending_recovery "init"

    if [ "$DRY_RUN" = "1" ]; then
        echo "DRY-RUN: would init workspace as git repo at $WORKSPACE_DIR" >&2
        echo "DRY-RUN: would set git remote origin = $(_redact_url "$VAULT_URL")" >&2
        echo "DRY-RUN: would (re)generate .git/info/exclude" >&2
        echo "DRY-RUN: would stage + commit + push to refs/heads/host/$(_host_ws_segment)" >&2
        # Still call generate_exclude — its own dry-run logic will print the diff (no write)
        generate_exclude || true
        return 0
    fi

    # 1. git init if not already a *valid, isolated* repo.
    #
    # A bare `-d .git` check is insufficient. A stub `.git/` (e.g. a lone
    # `.git/info/` left by a prior `--dry-run`, a half-finished init, or a
    # backup restore) passes `-d` but is NOT a real repo. git then walks UP to
    # the nearest parent repo's worktree — e.g. when the workspace lives inside
    # a git SUBMODULE — and every subsequent remote/add/commit/push silently
    # hijacks that parent (rewrites its origin, commits its whole tree, pushes
    # it to the vault). Decide by the resolved toplevel: this is "already a
    # repo" ONLY if git resolves THIS dir as its own toplevel.
    local _top
    _top="$(git -C "$WORKSPACE_DIR" rev-parse --show-toplevel 2>/dev/null || true)"
    if [ -n "$_top" ] && [ "$_top" -ef "$WORKSPACE_DIR" ]; then
        log "_init_impl: $WORKSPACE_DIR is already a git repo"
    else
        git init -q
        log "_init_impl: git init done in $WORKSPACE_DIR"
        echo "sync-workspace: git init done in $WORKSPACE_DIR" >&2
        # Fail-safe: confirm the fresh repo isolated (git did NOT climb out to
        # a parent worktree). If it still resolves elsewhere, refuse rather
        # than operate on — and corrupt — a parent repo.
        _top="$(git -C "$WORKSPACE_DIR" rev-parse --show-toplevel 2>/dev/null || true)"
        if ! { [ -n "$_top" ] && [ "$_top" -ef "$WORKSPACE_DIR" ]; }; then
            die "init: $WORKSPACE_DIR did not isolate as its own git repo (git resolved toplevel: ${_top:-<none>}). Refusing — remote/commit/push would leak into a parent repo. If the workspace is nested inside another git repo (e.g. a submodule), run 'git -C \"$WORKSPACE_DIR\" init' manually, verify 'git -C \"$WORKSPACE_DIR\" rev-parse --absolute-git-dir' points at \$WORKSPACE_DIR/.git, then re-run --init."
        fi
    fi

    # 2. Set vault remote (idempotent — replace if URL changed)
    if git remote get-url origin >/dev/null 2>&1; then
        local existing
        existing="$(git remote get-url origin)"
        if [ "$existing" != "$VAULT_URL" ]; then
            log "_init_impl: changing remote origin from $(_redact_url "$existing") to $(_redact_url "$VAULT_URL")"
            echo "sync-workspace: updating remote origin from $(_redact_url "$existing") to $(_redact_url "$VAULT_URL")" >&2
            git remote set-url origin "$VAULT_URL"
        fi
    else
        git remote add origin "$VAULT_URL"
        log "_init_impl: added remote origin $(_redact_url "$VAULT_URL")"
        echo "sync-workspace: added remote origin $(_redact_url "$VAULT_URL")" >&2
    fi

    # 3. Generate .git/info/exclude (refuses to overwrite an existing
    # exclude file without --force-gitignore per Pro #1445 review fix #3;
    # see generate_exclude comment). Also removes a legacy in-tree
    # .gitignore on first run (the (4)→(6) leak-fix migration).
    generate_exclude

    # 4. Initial commit + push to host branch. The carrier-set whitelist
    # lives in .git/info/exclude (opaque to outer sutando repo), so plain
    # `git add -A` honors the un-ignore rules without crossing the
    # inner/outer boundary that the in-tree .gitignore previously breached
    # (2026-06-04 leak fix).
    local _stage_rc=0
    _stage_carrier -A 2>/dev/null || _stage_rc=$?
    [ "$_stage_rc" -ne 2 ] || die "init: size scan failed, nothing committed; see $LOG"
    [ "$_stage_rc" -eq 0 ] || die "init: staging failed (exit $_stage_rc), nothing committed; see $LOG"
    _refuse_staged_secrets || die "init: the credential guard failed, nothing committed; see $LOG"
    # First-init must push a host branch to the vault even on an empty
    # workspace (no carrier-set files yet). The pre-(6) layout had an
    # in-tree .gitignore that always staged a non-empty index; with rules
    # moved to .git/info/exclude there's nothing tracked-in-tree to anchor
    # the initial commit. Allow an empty commit only when HEAD doesn't
    # exist yet (first init); on a re-init with HEAD present, a clean
    # index stays a no-op so the script doesn't spam "Initial bootstrap"
    # commits on every invocation.
    local _do_commit=0
    if ! git rev-parse --verify HEAD >/dev/null 2>&1; then
        _do_commit=1
        local _empty_flag="--allow-empty"
    elif ! git diff --cached --quiet; then
        _do_commit=1
        local _empty_flag=""
    else
        local _empty_flag=""
    fi
    if [ "$_do_commit" = "0" ]; then
        log "_init_impl: nothing to commit on init (already-initialized re-run, or empty workspace)"
    else
        # Commit message includes path=<workspace_path> so a peer host
        # browsing the vault can map `host/<host>/<wsId>` back to a local
        # folder via `git log host/<host>/<wsId>` without an extra metadata
        # file. The path is the absolute workspace directory on the host
        # that initialized this branch.
        # shellcheck disable=SC2086  # intentional word-split on $_empty_flag
        git commit -q $_empty_flag -m "Initial workspace-vault sync: bootstrap host=${SUTANDO_HOST_OVERRIDE:-$(hostname)} path=${WORKSPACE_DIR}"
        log "_init_impl: initial commit created"

        local host_ws_seg
        host_ws_seg="$(_host_ws_segment)"
        if _log_cmd git push origin "HEAD:refs/heads/host/${host_ws_seg}"; then
            _record_push_result ok
            log "_init_impl: pushed to origin host/${host_ws_seg}"
            echo "sync-workspace: initialized + pushed to host/${host_ws_seg}"
        else
            _record_push_result fail
            log "_init_impl: push failed (may need to set up tracking on first push)"
            echo "sync-workspace: initialized but push failed; check $LOG" >&2
            return 1
        fi
    fi
    return 0
}

# wsId migration (#1459 follow-up): retire pre-wsId flat `host/<host>` branches.
# Before #1459 each host pushed to a flat branch `host/<host>`. Post-#1459 the
# branch is nested: `host/<host>/<wsId>`. A leftover flat branch — local OR on
# the vault — is a leaf ref that DIRECTORY/FILE-conflicts with the nested ref:
# git cannot create `refs/{heads,remotes/origin}/host/<host>/<wsId>` while a ref
# named `.../host/<host>` exists ("cannot lock ref ... exists"). Left unhandled
# this stranded the pull-side `checkout -B` (whose error used to be swallowed by
# `... 2>&1 | tee >/dev/null`), so the script ran on the WRONG branch and
# reported success while pushing nothing. This helper carries the flat branch's
# history into the wsId branch and removes the flat ref (local + remote +
# remote-tracking) so the wsId scheme can take over. Idempotent: a no-op once no
# flat ref remains. Run BEFORE the checkout/fetch-merge in _pull_only_impl.
_migrate_flat_branch() {
    local host flat_branch wsid_branch
    host="$(_host)"
    flat_branch="host/${host}"
    wsid_branch="host/$(_host_ws_segment)"
    # Defensive: only meaningful while flat != nested (always true post-wsId).
    [ "$flat_branch" = "$wsid_branch" ] && return 0

    # --- local flat branch ---
    if git show-ref --quiet "refs/heads/${flat_branch}"; then
        local flat_sha
        flat_sha="$(git rev-parse "refs/heads/${flat_branch}")"
        log "_migrate_flat_branch: local flat $flat_branch ($flat_sha) -> $wsid_branch"
        echo "sync-workspace: migrating local flat branch $flat_branch -> $wsid_branch (wsId migration)" >&2
        # Move HEAD off the flat branch so it can be deleted.
        if [ "$(git symbolic-ref --short HEAD 2>/dev/null)" = "$flat_branch" ]; then
            git checkout --detach --quiet >>"$LOG" 2>&1 \
                || die "wsId migration: failed to detach HEAD off $flat_branch"
        fi
        # Decide whether the wsId branch needs seeding BEFORE we delete the flat
        # branch (don't clobber an existing wsId branch — it already carries this
        # content or newer).
        local _need_seed=0
        git show-ref --quiet "refs/heads/${wsid_branch}" || _need_seed=1
        # Delete the flat branch FIRST: it is a leaf ref that D/F-conflicts with
        # the nested `host/<host>/<wsId>` ref, so the wsId branch cannot be
        # created while it exists. flat_sha (captured above) preserves its tip.
        git branch -D "$flat_branch" >>"$LOG" 2>&1 || true
        if [ "$_need_seed" -eq 1 ]; then
            git branch "$wsid_branch" "$flat_sha" >>"$LOG" 2>&1 \
                || die "wsId migration: failed to seed $wsid_branch from $flat_branch"
        fi
    fi

    # --- remote flat branch (and its stale remote-tracking ref) ---
    if git show-ref --quiet "refs/remotes/origin/${flat_branch}"; then
        local remote_flat_sha
        remote_flat_sha="$(git rev-parse "refs/remotes/origin/${flat_branch}")"
        # Only retire the remote flat branch once its content is preserved in our
        # wsId branch (ancestor check) — never drop unmerged history. If it isn't
        # contained yet, warn and leave it for the operator (rather than the
        # pre-fix behavior of silently colliding).
        if git show-ref --quiet "refs/heads/${wsid_branch}" \
           && git merge-base --is-ancestor "$remote_flat_sha" "refs/heads/${wsid_branch}"; then
            echo "sync-workspace: retiring vault flat branch $flat_branch (superseded by $wsid_branch)" >&2
            # Delete the remote flat branch BEFORE pushing the nested wsId branch:
            # git refuses to create refs/heads/host/<host>/<wsId> on the vault
            # while the leaf ref refs/heads/host/<host> exists — even inside an
            # `--atomic` push (the loose-ref backend D/F-checks before completing
            # the delete). Content is already preserved in our local wsId branch
            # (ancestor check above), so the brief window where the vault has
            # neither ref is safe: the push below re-establishes it immediately,
            # and on failure the content stays local for the next sync to re-push.
            _log_cmd git push origin --delete "$flat_branch" \
                || log "_migrate_flat_branch: remote delete of $flat_branch failed (already gone?)"
            # Drop the local remote-tracking ref so it neither D/F-conflicts with
            # the nested tracking ref on the next fetch nor gets merged as a bogus
            # "peer" in the loop below.
            git update-ref -d "refs/remotes/origin/${flat_branch}" >>"$LOG" 2>&1 || true
            # Push the wsId branch now so this host's content stays visible to
            # peers. We cannot defer to the bidirectional push step — it skips a
            # clean tree (nothing-to-commit gate), so on a no-change pass the
            # nested branch would never land.
            local _mp_rc=0
            _log_cmd git push origin "refs/heads/${wsid_branch}:refs/heads/${wsid_branch}" || _mp_rc=$?
            if [ "$_mp_rc" -eq 0 ]; then
                log "_migrate_flat_branch: retired remote flat $flat_branch, pushed $wsid_branch"
            else
                _record_push_result fail
                log "_migrate_flat_branch: push of $wsid_branch failed (exit $_mp_rc) after retiring flat; content is local, next sync re-pushes"
                echo "sync-workspace: WARNING — retired vault flat branch but $wsid_branch push failed; content safe locally, will retry next sync (see $LOG)" >&2
            fi
        else
            log "_migrate_flat_branch: NOT deleting remote flat origin/$flat_branch — content not yet in $wsid_branch"
            echo "sync-workspace: vault flat branch $flat_branch not retired — its history isn't in $wsid_branch yet; resolve manually" >&2
        fi
    fi
}

# Pull-side: fetch all peer branches, merge into local host/<hostname> branch
# with 3-way auto-merge first. On unresolvable conflict, use-local fallback
# via `git checkout --ours`. Pull ordering: oldest peer push first (minimizes
# per-step merge diff under the use-local-on-conflict rule).

cmd_pull_only() {
    acquire_lock
    _pull_only_impl
}

# Resolve every unmerged path by keeping OUR side — after preserving THEIRS.
#
# `--ours` is right for host-local state and lossy for anything both hosts
# append to. On 2026-07-31 it silently dropped two MEMORY.md index lines
# (merge 64dec1b2) and a WIRE episode-index entry (merge 258c349b); the second
# stayed missing for ~2 days. Neither surfaced: the log named the PEER but
# never which files lost their incoming version, and `git log -- FILE` cannot
# show a change destroyed IN a merge, because history simplification hides
# merge commits — so the normal way of looking finds nothing.
#
# Stage 3 is "theirs". The copy goes under state/, which the sync excludes
# (0 tracked files there), so a backup can never itself become a conflicting
# tracked file. Best-effort throughout: a failure to preserve must never block
# the merge, and a DD conflict (both sides deleted) has no stage 3 to save.
#
# Extracted from the caller so the behaviour can be tested against a REAL
# conflicted index rather than a re-implementation of this loop — a test that
# rebuilds the loop it checks passes just as happily against the unfixed script.
_resolve_conflicts_keep_ours() {
    local peer="${1:-peer}" backup_root="${2:-}" f
    # Default location is INSIDE the git dir, not under state/. `state/` looked
    # safe because it currently has 0 tracked files — but that is an observation
    # of one config, not an invariant: `vault.sync.include` is user-configurable
    # and _compose_exclude_content emits includes before excludes (last match
    # wins), so a supported `state/` include un-ignores `state/**` and the next
    # push would stage these backups. Anything under the git dir is never
    # tracked by construction, whatever the carrier set says. `rev-parse
    # --git-dir` resolves correctly for a worktree too, where .git is a file.
    # (john-the-dev, #2476 review blocker 2.)
    if [ -z "$backup_root" ]; then
        local _gitdir; _gitdir="$(git rev-parse --git-dir 2>/dev/null || echo .git)"
        backup_root="$_gitdir/sutando-sync-conflicts/$(date -u +%Y%m%dT%H%M%SZ)-$(printf '%s' "$peer" | tr '/' '_')"
    fi
    # Counted, not assumed: the summary below must be a FUNCTION of what
    # actually got written. v1 logged only on success and then claimed "each
    # discarded incoming file is preserved" whenever the directory merely
    # existed — so a failed mkdir/write discarded the peer's version silently
    # while telling the operator it was recoverable (blocker 1, reproduced by
    # the reviewer by making backup/dir a regular file).
    local saved=0 failed=0 failed_list=""
    while IFS= read -r -d '' f; do
        if git show ":3:$f" >/dev/null 2>&1; then
            if mkdir -p "$backup_root/$(dirname "$f")" 2>/dev/null &&
               git show ":3:$f" > "$backup_root/$f" 2>/dev/null; then
                saved=$((saved + 1))
                log "_resolve_conflicts_keep_ours: discarded incoming $f -> $backup_root/$f"
            else
                failed=$((failed + 1))
                failed_list="${failed_list:+$failed_list, }$f"
                # Loud per-file: this one is genuinely unrecoverable.
                log "_resolve_conflicts_keep_ours: FAILED to preserve $f — incoming version is LOST"
                color_warn "sync-workspace: could NOT preserve the incoming version of $f (backup write failed under $backup_root) — that version is discarded unrecoverably"
            fi
        else
            log "_resolve_conflicts_keep_ours: discarded incoming $f (no stage-3 blob to preserve)"
        fi
        # `--ours` fails on DD-conflicts (both sides deleted) — the file isn't
        # on our side either. Fall back to `git rm` so the merge can complete
        # cleanly. Surfaced by Mini #1445 v3 Test 12. Preservation stays
        # best-effort: a backup failure must never block the merge.
        if git checkout --ours -- "$f" 2>/dev/null; then
            git add -- "$f"
        elif [ -e "$f" ] || [ -L "$f" ]; then
            # Carrier enforcement untracks while KEEPING bytes on disk, so a
            # DD path can still hold live local state git no longer owns.
            # `--cached` resolves the index; `-f` would delete that data.
            # `-L` because `-e` FOLLOWS the link: a dangling symlink reads as
            # absent and would take the deleting branch (the `workspace` link
            # is exactly this shape while its target is unavailable).
            git rm -q --cached -- "$f" 2>/dev/null || true
        else
            git rm -f -- "$f" 2>/dev/null || true
        fi
    done < <(git diff --name-only --diff-filter=U -z)
    if [ "$failed" -gt 0 ]; then
        color_warn "sync-workspace: kept the local version on conflict with $peer; $saved incoming file(s) preserved under $backup_root, $failed NOT saved ($failed_list)"
    elif [ "$saved" -gt 0 ]; then
        color_warn "sync-workspace: kept the local version on conflict with $peer; all $saved discarded incoming file(s) preserved under $backup_root"
    fi
}

# Pre-pull anchor migration (#2567). `state/current-track.md` is per-host state
# that used to be carried at a shared flat path; that path is removed from the
# carrier set in this change. On any vault where the file is still TRACKED,
# `_enforce_carrier_set_pre` will untrack it and COMMIT that deletion — and a
# peer pulls the deletion before its own enforcement ever runs (the pull half of
# `cmd_default_bidirectional` precedes the push half). Without this helper that
# peer loses its anchor.
#
# Same-commit migration on the PUSHING host does not fix it: that host can only
# add ITS OWN `hosts/<label>/current-track.md`, which is not the puller's anchor.
# The guarantee therefore has to be local and to run BEFORE the fetch/merge —
# each host rescues its own copy. Same placement and contract as
# `_migrate_flat_branch` above.
#
# Called from BOTH entry points, and the reason is worth stating because the
# pull-side rationale above does not imply it. The hazard is not the merge; it
# is `_enforce_carrier_set_pre`, which untracks newly-excluded files and lets
# the caller commit that deletion. `--push-only` runs that enforcement without
# ever passing through `_pull_only_impl`, so a pull-only call site leaves the
# explicit push mode able to delete the sole carried copy of an anchor it never
# replaced. Idempotent, so calling it twice in the default bidirectional path
# costs one `[ -e ]`. Idempotent: a no-op once the per-host file
# exists, so it costs one `[ -e ]` per tick thereafter.
_migrate_flat_anchor() {
    local _flat _dest
    _flat="$WORKSPACE_DIR/state/current-track.md"
    _dest="$WORKSPACE_DIR/hosts/$(_host)/current-track.md"
    [ -f "$_flat" ] || return 0
    [ -e "$_dest" ] && return 0
    # DRY_RUN is checked HERE, not only at the call site: this helper runs before
    # _pull_only_impl's dry-run early return (it must, to beat an incoming
    # deletion), so the guard has to live with the mutation it protects. A future
    # caller cannot reintroduce the violation by placing the call differently.
    if [ "$DRY_RUN" = "1" ]; then
        echo "DRY-RUN: would migrate state/current-track.md -> hosts/$(_host)/current-track.md (#2567)" >&2
        return 0
    fi
    mkdir -p "$(dirname "$_dest")" || return 0
    cp "$_flat" "$_dest" || return 0
    log "_migrate_flat_anchor: copied state/current-track.md -> hosts/$(_host)/current-track.md before pull (#2567)"
    echo "sync-workspace: migrated the per-host anchor to hosts/$(_host)/current-track.md (was at the shared flat path; #2567)" >&2
}

# Commit modified + new carrier files before a pull. Runs generate_exclude first
# so an out-of-carrier path cannot ride into the vault on this commit.
_commit_local_pre_pull() {
    generate_exclude 2>/dev/null || true
    local _stage_rc=0
    _stage_carrier --ignore-removal 2>/dev/null || _stage_rc=$?
    [ "$_stage_rc" -eq 0 ] || { color_warn "sync-workspace: staging failed, so nothing was committed before the pull; see $LOG"; return 1; }
    _refuse_staged_secrets || { color_warn "sync-workspace: the credential guard failed, so nothing was committed before the pull; see $LOG"; return 1; }
    if ! git diff --cached --quiet 2>/dev/null; then
        git commit -q -m "Sync ${SUTANDO_HOST_OVERRIDE:-$(hostname)} $(date +%Y-%m-%dT%H:%M) path=${WORKSPACE_DIR}" \
            && log "_pull_only_impl: committed local edits before the pull (a refused pull now resets to a commit that holds them)"
    fi
}

# Refused-pull rollback state: the target commit, the saved local edits, and "saved" once the
# save is complete. It is cleared only after the edits are restored.
_rollback_dir() { echo "$WORKSPACE_DIR/.git/sutando-rollback"; }

# Guard-kept edits to files the vault has block a peer's merge; those the peers ($@) change wait
# in a per-run folder during the merges. $HELD_DIR.list has "<HEAD blob>\t<path>" each.
HELD_DIR=""
_hold_back_edits() {
    local _p _sha _list _peer _touched _t
    HELD_DIR="$(git rev-parse --absolute-git-dir)/sutando-held-back/$(date +%Y%m%dT%H%M%S)-$$"
    _list="$HELD_DIR.scan"; _touched="$HELD_DIR.touched"
    mkdir -p "$(dirname "$HELD_DIR")" && : > "$HELD_DIR.list.tmp" && : > "$_touched" || return 1
    for _peer in "$@"; do
        # -z keeps non-ASCII paths unquoted, so they match the worktree list below.
        { git diff --name-only --no-renames -z "HEAD...$_peer" 2>/dev/null || git diff --name-only --no-renames -z HEAD "$_peer"; } \
            | tr '\0' '\n' >> "$_touched" || return 1
    done
    git diff --name-only --no-renames --diff-filter=M -z > "$_list" || return 1
    while IFS= read -r -d '' _p; do
        [ -f "$_p" ] && [ ! -L "$_p" ] || continue
        grep -Fxq -- "$_p" "$_touched" || continue
        _sha="$(git rev-parse -q --verify "HEAD:$_p")" || continue
        # A created temp, never a derived name: a held file may be literally named <other>.tmp.
        mkdir -p "$(dirname "$HELD_DIR/$_p")" && _t="$(mktemp "$HELD_DIR/.hold.XXXXXX")" || return 1
        { cp -p -- "$_p" "$_t" && mv -f -- "$_t" "$HELD_DIR/$_p" && cmp -s -- "$_p" "$HELD_DIR/$_p"; } || { rm -f -- "$_t"; return 1; }
        printf '%s\t%s\n' "$_sha" "$_p" >> "$HELD_DIR.list.tmp" || return 1
    done < "$_list"
    rm -f "$_list" "$_touched"
    # The manifest is in place before any file is reset, so a stopped run can be reconciled.
    mv "$HELD_DIR.list.tmp" "$HELD_DIR.list" || return 1
    while IFS="$(printf '\t')" read -r _sha _p; do
        git checkout -q HEAD -- ":(literal)$_p" || return 1
        log "_hold_back_edits: '$_p' held in $HELD_DIR during the merge"
    done < "$HELD_DIR.list"
}

# A run stopped between holding edits back and putting them back leaves its manifest;
# finish each one the same way, never writing over a file changed since.
_reconcile_held_back() {
    local _m _keep="$HELD_DIR"
    # It visits every manifest, so it alone decides whether any edit is still not back.
    HELD_INCOMPLETE=0
    for _m in "$(git rev-parse --absolute-git-dir)"/sutando-held-back/*.list; do
        [ -f "$_m" ] || continue
        HELD_DIR="${_m%.list}"
        log "_reconcile_held_back: finishing held edits left by an earlier run in $HELD_DIR"
        _restore_held_back
    done
    HELD_DIR="$_keep"
}

# Puts each held edit back unless a merge changed or removed that file; then the local
# version stays in the held folder and the owner is told where.
HELD_INCOMPLETE=0
PULL_HELD_ONLY=0
_restore_held_back() {
    local _sha _p _now _retry _t _wfail=0 _pending=0
    local -a _done
    _done=()
    [ -n "$HELD_DIR" ] && [ -f "$HELD_DIR.list" ] || return 0
    _retry="$HELD_DIR.list.retry"
    : > "$_retry" 2>/dev/null || _wfail=1
    while IFS="$(printf '\t')" read -r _sha _p; do
        # Never reset (a stop before its checkout): the edit is still on disk.
        if [ -f "$_p" ] && cmp -s -- "$_p" "$HELD_DIR/$_p"; then _done+=("$HELD_DIR/$_p"); continue; fi
        _now="$(git rev-parse -q --verify "HEAD:$_p" || true)"
        if [ "$_now" = "$_sha" ] && git diff --quiet HEAD -- ":(literal)$_p" 2>/dev/null; then
            # A checked temp in the held folder (same filesystem; a worktree leftover would be
            # committed) renamed over HEAD's version, so a failed copy never truncates the file.
            _t="$(mktemp "$HELD_DIR/.restore.XXXXXX" 2>/dev/null)" || _t=""
            if [ -n "$_t" ] && cp -p -- "$HELD_DIR/$_p" "$_t" && cmp -s -- "$_t" "$HELD_DIR/$_p" \
                && git diff --quiet HEAD -- ":(literal)$_p" 2>/dev/null && mv -f -- "$_t" "$_p"; then
                _done+=("$HELD_DIR/$_p"); continue
            fi
            [ -z "$_t" ] || rm -f -- "$_t"
            log "_restore_held_back: could not put '$_p' back yet; kept for the next run"
            color_warn "sync-workspace: could not put your held-back edit to '$_p' back yet (it is safe in $HELD_DIR); the next sync retries"
            _pending=1
            printf '%s\t%s\n' "$_sha" "$_p" >> "$_retry" 2>/dev/null || _wfail=1
            continue
        fi
        log "_restore_held_back: '$_p' changed while held back; the local edit stays at $HELD_DIR/$_p"
        # Once per path: a manifest that could not be updated lists it again next run.
        grep -Fxq -- "$_p" "$HELD_DIR.changed" 2>/dev/null && continue
        printf '%s\n' "$_p" >> "$HELD_DIR.changed" 2>/dev/null || true
        _alert_owner "'$_p' changed while your local edit was held back (a peer changed it, or it was edited after an interrupted sync); your version is at $HELD_DIR/$_p." || true
    done < "$HELD_DIR.list"
    # Copies go only once the manifest no longer lists them; a failed write keeps the
    # original manifest and every copy, so the next run redoes this exactly.
    if [ "$_wfail" = 0 ]; then
        if [ "$_pending" = 1 ]; then mv -f "$_retry" "$HELD_DIR.list" || _wfail=1
        else rm -f "$HELD_DIR.list" || _wfail=1; fi
    fi
    if [ "$_wfail" = 1 ]; then
        rm -f "$_retry" 2>/dev/null || true
        log "_restore_held_back: could not update $HELD_DIR.list; kept it as it was"
        [ "$_pending" = 1 ] || { color_warn "sync-workspace: every held-back edit is back on disk, but $HELD_DIR.list could not be updated; the next sync tidies it"; return 0; }
    elif [ "${#_done[@]}" -gt 0 ]; then
        rm -f -- "${_done[@]}"
    fi
    if [ "$_pending" = 1 ]; then
        HELD_INCOMPLETE=1
        if [ ! -e "$HELD_DIR.alerted" ]; then
            _alert_owner "A held-back local edit is not back on disk yet; it is safe in $HELD_DIR and the next sync retries. See $LOG." \
                && : > "$HELD_DIR.alerted" 2>/dev/null || true
        fi
        return 0
    fi
    rm -f "$HELD_DIR.list.tmp" "$HELD_DIR.alerted" "$HELD_DIR.changed"
    find "$HELD_DIR" -type d -empty -delete 2>/dev/null || true
}

# 0 when every file the rollback is about to overwrite still holds what it saved, so an edit
# made after the save (a run stopped, the owner kept working) is never lost.
_rollback_overwrites_nothing_new() {
    local _d="$1" _p _todo="$1/check"
    if [ -f "$_d/reset" ]; then cp "$_d/list" "$_todo"; else git diff --name-only -z HEAD > "$_todo"; fi || return 1
    while IFS= read -r -d '' _p; do
        if [ -f "$_d/keep/$_p" ] && cmp -s -- "$_p" "$_d/keep/$_p"; then continue; fi
        [ -e "$_p" ] || [ -L "$_p" ] || continue
        # After the reset HEAD is the target, so a file still matching it is just not restored yet.
        if [ -f "$_d/reset" ] && git diff --quiet HEAD -- ":(literal)$_p"; then continue; fi
        log "_run_rollback: '$_p' changed after the rollback saved it; stopping"
        color_warn "sync-workspace: '$_p' changed after an unfinished rollback saved it, so the rollback stops; nothing is overwritten (saved copies: $_d/keep)"
        return 1
    done < "$_todo"
}

# `reset --hard` to the recorded target that keeps uncommitted edits to tracked files (the size
# guard leaves some out of the pre-pull commit). The save and the reset each happen once.
_run_rollback() {
    local _d _sha _p
    _d="$(_rollback_dir)"
    _sha="$(tr -d '[:space:]' < "$_d/target")" || return 1
    if [ ! -f "$_d/saved" ]; then
        # A run killed mid-merge leaves conflict markers; they are not local edits.
        if git rev-parse -q --verify MERGE_HEAD >/dev/null; then git merge --abort >> "$LOG" 2>&1 || return 1; fi
        rm -rf "$_d/keep" && mkdir -p "$_d/keep" || return 1
        git diff --name-only -z HEAD > "$_d/list" || return 1
        git diff --name-only --diff-filter=D -z HEAD > "$_d/deleted" || return 1
        while IFS= read -r -d '' _p; do
            [ -f "$_p" ] || continue
            mkdir -p "$_d/keep/$(dirname "$_p")" && cp -p "$_p" "$_d/keep/$_p" || return 1
        done < "$_d/list"
        : > "$_d/saved" || return 1
    fi
    _rollback_overwrites_nothing_new "$_d" || return 1
    if [ ! -f "$_d/reset" ]; then
        git reset --hard "$_sha" 2>&1 | tee -a "$LOG" >/dev/null || return 1
        : > "$_d/reset" || return 1
    fi
    cp -pR "$_d/keep/." . || return 1
    while IFS= read -r -d '' _p; do rm -f -- "$_p" || return 1; done < "$_d/deleted"
    rm -rf "$_d"
}

# A run that stopped between the merge and the end of its rollback leaves HEAD on a refused
# merge. Every entry point that can stage or push finishes that rollback first, or stops.
_finish_pending_rollback() {
    local _d _sha
    _d="$(_rollback_dir)"
    [ -f "$_d/target" ] || return 0
    _sha="$(tr -d '[:space:]' < "$_d/target")"
    if [ "$DRY_RUN" = "1" ]; then
        echo "DRY-RUN: would first finish an earlier pull's rollback to $_sha (local edits saved under $_d)" >&2
        return 0
    fi
    git cat-file -e "${_sha}^{commit}" 2>/dev/null \
        || die "an earlier pull did not finish its rollback, and its pre-pull commit '$_sha' is gone; local edits are saved under $_d/keep; fix by hand, then remove $_d"
    _run_rollback \
        || die "an earlier pull did not finish its rollback to $_sha, and it still cannot; local edits are saved under $_d/keep; nothing pushed"
    log "_finish_pending_rollback: finished the rollback to $_sha left by an earlier run"
    color_warn "sync-workspace: finished an earlier pull's rollback to $_sha before syncing"
    # That run also stopped before putting held-back edits back.
    _reconcile_held_back
}

_pull_only_impl() {
    cd "$WORKSPACE_DIR" || die "pull-only: cannot cd to $WORKSPACE_DIR"
    [ -d ".git" ] || die "pull-only: $WORKSPACE_DIR is not a git repo; run --init first"

    _assert_sync_initialized "pull-only"
    _finish_pending_rollback
    _assert_no_pending_recovery "pull-only"

    # Rescue this host's anchor BEFORE any peer deletion can merge in (#2567).
    _migrate_flat_anchor

    if [ "$DRY_RUN" = "1" ]; then
        echo "DRY-RUN: would fetch + merge peer branches" >&2
        return 0
    fi
    _reconcile_held_back

    log "_pull_only_impl: fetching all peer branches"
    # --prune: without it, a peer's branch rename (e.g. the #1459 flat →
    # nested wsId migration) leaves a stale local remote-tracking ref that
    # D/F-conflicts every subsequent fetch ("cannot lock ref") — wedging
    # this host permanently while the error is swallowed into the log below.
    # Bit for 6 days on Qingyuns-MBP 2026-06-05..11.
    # Every step checks its own result: the default sync calls this inside `||`, where errexit is off.
    local _frc=0
    _log_cmd git fetch --all --prune --quiet || _frc=$?
    if [ "$_frc" -ne 0 ]; then
        log "_pull_only_impl: fetch failed (exit $_frc); nothing merged"
        return "$_frc"
    fi

    # Retire any pre-#1459 flat `host/<host>` branch before the checkout below,
    # which would otherwise D/F-conflict with the nested wsId ref.
    _migrate_flat_branch

    # Ensure we're on the host-and-workspace branch (idempotent). Post-wsId
    # the branch is `host/<hostname>/<wsId>` so two workspaces on the same
    # host land in distinct refs.
    local host_ws_seg current_branch
    host_ws_seg="$(_host_ws_segment)"
    current_branch="host/${host_ws_seg}"
    if [ "$(git symbolic-ref --short HEAD 2>/dev/null)" != "$current_branch" ]; then
        # NOTE: capture the real checkout exit status the set-e-safe way
        # (`|| rc=$?`, not `cmd; rc=$?` which set -e would short-circuit, nor a
        # `| tee` pipe whose $? reflects tee, not git). The pre-fix `| tee
        # >/dev/null` form SWALLOWED a failed checkout (e.g. a D/F conflict from
        # a stale flat branch), leaving HEAD on the wrong branch while the run
        # reported success and pushed nothing. Fail loudly instead.
        local _co_rc=0
        if git show-ref --quiet "refs/remotes/origin/${current_branch}"; then
            git checkout -B "$current_branch" "origin/${current_branch}" >>"$LOG" 2>&1 || _co_rc=$?
        else
            git checkout -B "$current_branch" >>"$LOG" 2>&1 || _co_rc=$?
        fi
        [ "$_co_rc" -eq 0 ] || die "pull-only: failed to switch to $current_branch (git checkout exit $_co_rc); see $LOG"
    fi

    # A refused pull resets to pre_pull_sha, so local edits must already be IN
    # it; deletions stay unstaged for the push-side tripwire to count.
    # A pull without that commit could reset uncommitted edits away.
    _commit_local_pre_pull || { log "_pull_only_impl: skipped the pull (a staging guard failed)"; return 1; }

    # Pro #1445 review fix #2: snapshot pre-pull state for the mass-deletion
    # tripwire on the pull side. The push-side tripwire only catches staged
    # deletions, but `git merge` can DELETE files in the working tree directly
    # if a peer's branch removed them. Save the pre-merge SHA + tracked-file
    # count so we can detect + roll back a mass-delete merge.
    local pre_pull_sha pre_pull_count
    pre_pull_sha="$(git rev-parse HEAD 2>/dev/null || echo "")"
    pre_pull_count="$(git ls-files | wc -l | tr -d ' ')" \
        || { log "_pull_only_impl: could not count tracked files; nothing merged"; return 1; }
    # Sort peer branches by last-push time, oldest first (per design)
    local peers
    peers=$(git for-each-ref --format='%(committerdate:unix) %(refname:short)' refs/remotes/origin/host/ 2>/dev/null \
                | sort -n | awk '{print $2}') \
        || { log "_pull_only_impl: could not list peer branches; nothing merged"; return 1; }
    # Cleared only when the pull ends cleanly or its rollback finishes; see _finish_pending_rollback.
    if [ -n "$pre_pull_sha" ]; then
        { rm -rf "$(_rollback_dir)" && mkdir -p "$(_rollback_dir)" && echo "$pre_pull_sha" > "$(_rollback_dir)/target.tmp" \
            && mv "$(_rollback_dir)/target.tmp" "$(_rollback_dir)/target"; } \
            || die "pull-only: cannot record the pre-pull state; nothing merged"
    fi

    # shellcheck disable=SC2086
    if ! _hold_back_edits $(printf '%s\n' $peers | grep -vFx "origin/${current_branch}"); then
        _restore_held_back
        die "pull-only: could not hold back local edits for the merge, nothing merged; any saved copies are under $HELD_DIR"
    fi

    local merged=0 _mfail=""
    for peer in $peers; do
        [ "$peer" = "origin/${current_branch}" ] && continue
        # P1.3 fix (Codex review on #1454): when two hosts each ran `--init`
        # independently against the same vault, their initial commits have NO
        # common ancestor. `git merge` then errors with "refusing to merge
        # unrelated histories" — Codex repro'd against two fresh vault clones.
        # Detect the no-merge-base case and pass `--allow-unrelated-histories`
        # so the first cross-host merge roots both lineages. After that, the
        # shared root exists and the flag becomes a no-op on subsequent peers.
        local -a merge_args=(--no-edit)
        if ! git merge-base HEAD "$peer" >/dev/null 2>&1; then
            log "_pull_only_impl: $peer has unrelated history with HEAD; using --allow-unrelated-histories"
            echo "sync-workspace: $peer has unrelated history with HEAD; merging with --allow-unrelated-histories" >&2
            merge_args+=(--allow-unrelated-histories)
        fi
        log "_pull_only_impl: merging $peer into $current_branch"
        if git merge "${merge_args[@]}" "$peer" 2>&1 | tee -a "$LOG" >/dev/null; then
            merged=$((merged + 1))
        elif [ ! -f "$(git rev-parse --git-dir)/MERGE_HEAD" ]; then
            # git refused before merging (a local file in the way): nothing from this peer arrived.
            log "_pull_only_impl: git refused to merge $peer; nothing from it was merged"
            color_warn "sync-workspace: could not merge $peer (a local file is in the way); see $LOG"
            _mfail="$_mfail $peer (a local file is in the way)"
        else
            log "_pull_only_impl: conflict merging $peer; resolving via --ours (use-local fallback)"
            # NUL-delimited walk: the previous `for f in $(git diff ...)` form
            # word-split paths with spaces (routine in notes/), so those
            # conflicts were never resolved — the merge stayed open while the
            # run still reported success, wedging every later sync behind
            # "You have not concluded your merge". Review #2 finding (2026-06-11).
            _resolve_conflicts_keep_ours "$peer"
            git -c core.editor=true commit --no-edit 2>/dev/null || true
            # Verify the merge actually concluded — unmerged entries here mean
            # the resolution above missed something; abort rather than leave a
            # half-merge that poisons every subsequent pull while logs say OK.
            if ! git diff --quiet --diff-filter=U || [ -f ".git/MERGE_HEAD" ]; then
                log "_pull_only_impl: merge of $peer did NOT conclude; aborting it"
                color_warn "sync-workspace: conflict resolution for $peer failed to conclude — aborted that merge; will retry next tick"
                git merge --abort 2>/dev/null || true
                _mfail="$_mfail $peer (its conflicts could not be resolved)"
                continue
            fi
            merged=$((merged + 1))
        fi
    done

    log "_pull_only_impl: merged $merged peer branch(es)"

    # Pull-side mass-deletion tripwire — catches deletions that landed via
    # git merge rather than staged rm. Mini #1445 v3 Medium fix: count ACTUAL
    # deletions in the merge diff, not (pre_count - post_count) net change —
    # otherwise a "delete 60 / add 60" merge bypasses with net=0. Also adds a
    # percentage threshold so catastrophic small-workspace cases (e.g. 20-of-30
    # deletions) still trip below the absolute 50-file default.
    local max_delete max_pct deleted_via_merge tripped tripped_reason
    max_delete="${SUTANDO_SYNC_MAX_DELETE:-50}"
    max_pct="${SUTANDO_SYNC_MAX_DELETE_PCT:-50}"
    if [ -n "$pre_pull_sha" ]; then
        # `-M` enables rename detection (default 50% similarity) so legitimate
        # file moves count as rename, not delete+add — they don't trip the
        # tripwire. Mini #1445 v4 Low.
        deleted_via_merge=$(git diff -M --name-only --diff-filter=D "$pre_pull_sha" HEAD 2>/dev/null | wc -l | tr -d ' ') \
            || deleted_via_merge=-1
    else
        deleted_via_merge=0
    fi
    tripped=0
    tripped_reason=""
    if [ "$deleted_via_merge" -lt 0 ]; then
        tripped=1
        tripped_reason="could not be checked for deletions"
    elif [ "$deleted_via_merge" -gt "$max_delete" ]; then
        tripped=1
        tripped_reason="deleted $deleted_via_merge files (>SUTANDO_SYNC_MAX_DELETE=$max_delete)"
    elif [ "$pre_pull_count" -gt 0 ] && [ "$deleted_via_merge" -gt 0 ]; then
        local pct=$(( deleted_via_merge * 100 / pre_pull_count ))
        if [ "$pct" -ge "$max_pct" ]; then
            tripped=1
            tripped_reason="deleted $deleted_via_merge of $pre_pull_count files (${pct}% >=SUTANDO_SYNC_MAX_DELETE_PCT=$max_pct%)"
        fi
    fi
    if [ "$tripped" = "1" ] && [ "${SUTANDO_FORCE_SYNC:-0}" != "1" ]; then
        log "_pull_only_impl: ABORT — pull $tripped_reason; resetting to $pre_pull_sha"
        if [ -n "$pre_pull_sha" ] && ! _run_rollback; then
            # Pushing an unfinished rollback would publish the refused merge. Held edits go back
            # only once HEAD is the pre-pull commit; otherwise the post-rollback reconcile does.
            [ "$(git rev-parse HEAD 2>/dev/null)" != "$pre_pull_sha" ] || _restore_held_back
            die "pull-only: rollback to $pre_pull_sha did not finish; local edits are saved under $(_rollback_dir)/keep${HELD_DIR:+, and held-back edits under $HELD_DIR}; nothing pushed"
        fi
        _restore_held_back
        echo "sync-workspace: REFUSING pull — peer $tripped_reason. Reset to pre-pull state. Set SUTANDO_FORCE_SYNC=1 to override." >&2
        return 1
    fi

    _restore_held_back
    rm -rf "$(_rollback_dir)" \
        || { log "_pull_only_impl: could not clear $(_rollback_dir); the next run rolls this pull back"; return 1; }
    local _mmark
    _mmark="$(git rev-parse --git-dir)/sutando-merge-failed-alerted"
    if [ -n "$_mfail" ]; then
        log "_pull_only_impl: could not merge:$_mfail"
        if [ ! -f "$_mmark" ]; then
            _alert_owner "Workspace backup could not bring in changes from:$_mfail. See $LOG." && : > "$_mmark"
        fi
        echo "sync-workspace: pull-only incomplete (merged $merged peer branches; could not merge:$_mfail)" >&2
        return 1
    fi
    rm -f "$_mmark"
    if [ "$HELD_INCOMPLETE" = 1 ]; then
        echo "sync-workspace: pull-only incomplete (merged $merged peer branches; a held-back edit is not back on disk yet)" >&2
        PULL_HELD_ONLY=1
        return 1
    fi
    echo "sync-workspace: pull-only complete (merged $merged peer branches)"
    return 0
}

# Push-side: stage all changes (gitignore filters to carrier set), mass-deletion
# tripwire, commit if anything changed, push to origin/host/<hostname>.

_recover_dir() { echo "$WORKSPACE_DIR/.git/sutando-recover"; }
_recover_die() { unset GIT_INDEX_FILE; rm -rf "$(_recover_dir).build"; die "$@"; }

# Stops recovery, changing nothing; $1 lists the paths, $2 says why. Alerts the owner with
# the documented way through (--set-aside).
_recover_refuse() {
    local _names
    _names="$(paste -sd ',' "$1" | sed 's/,/, /g')"
    _alert_owner "Workspace backup recovery stopped, nothing changed: $2 ($_names). To continue, run: bash $(printf '%q' "$REPO_DIR/scripts/sync-workspace.sh") --recover-oversize --set-aside. It copies this host's versions of those files to a new folder under $(printf '%q' "$WORKSPACE_DIR/.git/sutando-set-aside/"); the next sync brings back the other host's versions, and you redo your changes to them by hand." || true
    _recover_die "recover-oversize: stopped, nothing changed: $2 ($_names); see the alert above"
}

# An unfinished rebuild leaves HEAD on the vault tip without this host's changes; a normal
# sync would commit the half-built state as if it were complete.
_assert_no_pending_recovery() {
    [ -f "$(_recover_dir)/old" ] || return 0
    die "$1: an earlier --recover-oversize did not finish; run it again before syncing. Nothing changed"
}

cmd_recover_oversize() {
    acquire_lock
    case "${1:-}" in
        '') _recover_oversize_impl ;;
        --set-aside) _recover_oversize_impl 1 ;;
        *) die "recover-oversize: unknown option '$1' (only --set-aside)" ;;
    esac
}

# Owner-run fix for a stuck vault: replays this host's own unpushed commits onto the vault tip
# without over-cap files (peer changes are merged again later); built before HEAD moves.
_recover_oversize_impl() {
    cd "$WORKSPACE_DIR" || die "recover-oversize: cannot cd to $WORKSPACE_DIR"
    [ -d ".git" ] || die "recover-oversize: $WORKSPACE_DIR is not a git repo; run --init first"
    _assert_sync_initialized "recover-oversize"
    _finish_pending_rollback
    if [ "$DRY_RUN" = "1" ]; then
        echo "DRY-RUN: would rebuild unpushed commits without files over ${SUTANDO_SYNC_MAX_FILE_MB:-50} MB, then push" >&2
        return 0
    fi
    local _seg _out _tip _n _d _old _c _p _st _host _max _empty _parent _tree _new _resume _sz _ex=()
    # Each run keeps its own copies, so an earlier run's copy is never mistaken for this one's.
    local _set_aside="${1:-}" _aside="$WORKSPACE_DIR/.git/sutando-set-aside/$(date +%Y%m%dT%H%M%S)-$$"
    _seg="$(_host_ws_segment)"
    _d="$(_recover_dir)"
    _max="$(_max_file_bytes)"
    # A run that stopped after it began changing the workspace resumes from the commit it recorded.
    if [ -f "$_d/old" ]; then
        _old="$(tr -d '[:space:]' < "$_d/old")"
        git cat-file -e "${_old}^{commit}" 2>/dev/null \
            || die "recover-oversize: an earlier run recorded commit '$_old', which is gone; fix by hand, then remove $_d"
        color_warn "sync-workspace: finishing an earlier --recover-oversize run (from $_old)"
        [ -f "$_d/set-aside" ] && _set_aside=1
        [ -s "$_d/aside-dir" ] && _aside="$(cat "$_d/aside-dir")"
    else
        git rev-parse -q --verify HEAD >/dev/null || { echo "sync-workspace: nothing to recover (no commit yet)"; return 0; }
        _old="$(git rev-parse HEAD)"
    fi
    _out="$(git ls-remote --heads origin "host/${_seg}" 2>/dev/null)" || die "recover-oversize: cannot reach the vault; nothing changed"
    _tip="$(printf '%s\n' "$_out" | awk 'NR==1{print $1}')"
    _log_cmd git fetch --all --prune --quiet || die "recover-oversize: fetch failed; nothing changed"
    if [ -n "$_tip" ] && ! git merge-base --is-ancestor "$_tip" "$_old" 2>/dev/null; then
        die "recover-oversize: the vault's host/${_seg} ($_tip) is not in local history; nothing changed"
    fi
    if [ ! -f "$_d/old" ]; then
        # Moving HEAD replaces the index, so anything staged but not committed would be lost.
        git diff --cached --quiet \
            || die "recover-oversize: there are staged changes not yet committed; run a normal sync once, then run this again. Nothing changed"
        _n="$(_unpushed_oversize_count "$_tip" "$_old")" || die "recover-oversize: could not scan the unpushed commits; nothing changed"
        if [ "$_n" -eq 0 ]; then
            echo "sync-workspace: nothing to recover (no unpushed file over ${SUTANDO_SYNC_MAX_FILE_MB:-50} MB)"
            return 0
        fi
    fi
    rm -rf "$_d.build" && mkdir -p "$_d.build" || die "recover-oversize: cannot write $_d.build; nothing changed"
    # Own commits: the first-parent line, minus peer commits a fast-forward pull brought in.
    git rev-list --reverse --first-parent --no-merges "$_old" ${_tip:+--not "$_tip"} > "$_d.build/commits" \
        || _recover_die "recover-oversize: cannot list the unpushed commits; nothing changed"
    _empty="$(git hash-object -t tree /dev/null)"
    export GIT_INDEX_FILE="$_d.build/index"
    if [ -n "$_tip" ]; then git read-tree "$_tip"; else git read-tree --empty; fi \
        || _recover_die "recover-oversize: cannot read the vault tip; nothing changed"
    : > "$_d.build/left-out"; : > "$_d.build/own"; : > "$_d.build/added"; : > "$_d.build/peer-files"
    while IFS= read -r _c; do
        [ -z "$(git for-each-ref --contains "$_c" --count=1 refs/remotes/origin/)" ] || continue
        echo "$_c" >> "$_d.build/own"
        # A file this host changed that neither the vault tip nor its own earlier commits have
        # came in from a peer while stuck; replaying the change would drop the peer's history.
        while IFS= read -r -d '' _st && IFS= read -r -d '' _p; do
            case "$_st" in
                A) printf '%s\n' "$_p" >> "$_d.build/added" ;;
                *) grep -Fxq -- "$_p" "$_d.build/added" && continue
                   [ -n "$_tip" ] && git cat-file -e "$_tip:$_p" 2>/dev/null && continue
                   grep -Fxq -- "$_p" "$_d.build/peer-files" || printf '%s\n' "$_p" >> "$_d.build/peer-files" ;;
            esac
        done < <(git diff-tree -r --root --no-renames --no-commit-id --name-status -z "$_c")
    done < "$_d.build/commits"
    [ ! -s "$_d.build/peer-files" ] || [ "$_set_aside" = "1" ] \
        || _recover_refuse "$_d.build/peer-files" "this host changed files another host created while the vault was stuck"
    # Replay. With --set-aside, a path whose change conflicts joins the set-aside list and the
    # replay starts over; without it, recovery stops and names the paths.
    local _try=0
    while :; do
        _try=$((_try + 1)); _ex=(); : > "$_d.build/left-out"; : > "$_d.build/conflicts"
        while IFS= read -r _p; do
            _ex+=(":(exclude,literal)$_p"); printf '%s\n' "$_p" >> "$_d.build/left-out"
        done < "$_d.build/peer-files"
        if [ -n "$_tip" ]; then git read-tree "$_tip"; else git read-tree --empty; fi \
            || _recover_die "recover-oversize: cannot read the vault tip; nothing changed"
        while IFS= read -r _c; do
            # Left out for good: blobs over the cap, and SQLite files the vault never had.
            while IFS= read -r -d '' _p; do
                _sz="$(git cat-file -s "$_c:$_p" 2>/dev/null || echo 0)"
                if [ "$_sz" -gt "$_max" ] || { _refused_sqlite_path "$_p" && ! { [ -n "$_tip" ] && git cat-file -e "$_tip:$_p" 2>/dev/null; }; }; then
                    _ex+=(":(exclude,literal)$_p"); printf '%s\n' "$_p" >> "$_d.build/left-out"
                fi
            done < <(git diff-tree -r --root --no-renames --no-commit-id --name-only -z "$_c")
            _parent="$(git rev-parse -q --verify "$_c^" || echo "$_empty")"
            git diff --binary --full-index --no-renames "$_parent" "$_c" -- . ${_ex[@]+"${_ex[@]}"} > "$_d.build/patch" \
                || _recover_die "recover-oversize: cannot read commit $_c; nothing changed"
            [ -s "$_d.build/patch" ] || continue
            git apply --cached --3way "$_d.build/patch" >> "$LOG" 2>&1 && continue
            git ls-files -u | cut -f 2- | sort -u > "$_d.build/conflicts"
            [ -s "$_d.build/conflicts" ] \
                || git diff --name-only --no-renames "$_parent" "$_c" -- . ${_ex[@]+"${_ex[@]}"} > "$_d.build/conflicts"
            break
        done < "$_d.build/own"
        [ -s "$_d.build/conflicts" ] || break
        if [ "$_set_aside" != "1" ] || [ "$_try" -gt 20 ]; then
            _recover_refuse "$_d.build/conflicts" "this host's changes to these files conflict with the vault's version"
        fi
        while IFS= read -r _p; do
            grep -Fxq -- "$_p" "$_d.build/peer-files" || printf '%s\n' "$_p" >> "$_d.build/peer-files"
        done < "$_d.build/conflicts"
    done
    _tree="$(git write-tree)" || _recover_die "recover-oversize: the rebuilt tree has conflicts; nothing changed"
    unset GIT_INDEX_FILE
    if [ -n "$_tip" ] && [ "$_tree" = "$(git rev-parse "$_tip^{tree}")" ]; then
        _new="$_tip"
    else
        _new="$(git commit-tree "$_tree" ${_tip:+-p "$_tip"} -m "Sync ${SUTANDO_HOST_OVERRIDE:-$(hostname)} $(date +%Y-%m-%dT%H:%M) path=${WORKSPACE_DIR} (rebuilt without files over ${SUTANDO_SYNC_MAX_FILE_MB:-50} MB)")" \
            || _recover_die "recover-oversize: cannot write the rebuilt commit; nothing changed"
    fi
    # Recovery publishes commits that never reached the vault, so check everything it adds or
    # changes against the vault tip, not only what is staged.
    git diff --name-only --no-renames --diff-filter=AMT -z "${_tip:-$_empty}" "$_new" \
        | while IFS= read -r -d '' _p; do if _credential_shaped_path "$_p"; then printf '%s\n' "$_p"; fi; done > "$_d.build/secrets" \
        || _recover_die "recover-oversize: cannot check the rebuilt commit for credentials; nothing changed"
    if [ -s "$_d.build/secrets" ]; then
        _p="$(paste -sd ',' "$_d.build/secrets" | sed 's/,/, /g')"
        _alert_owner "Workspace backup recovery stopped, nothing changed: this host's unpushed commits hold credential-shaped files ($_p), and recovery would publish them. Move each one out of the workspace or add it to vault.sync.exclude, so no later sync picks it up; then untrack it and commit (git -C $(printf '%q' "$WORKSPACE_DIR") rm -q --cached -- <file> && git -C $(printf '%q' "$WORKSPACE_DIR") commit -qm 'untrack credentials'), and run recovery again." || true
        _recover_die "recover-oversize: stopped, nothing changed: the rebuilt commit would publish credential-shaped files ($_p); see the alert above"
    fi
    # Same rule as the push guard: this host never deletes another host's subtree.
    _host="$(_host)"
    if [ -n "$_tip" ] && [ "${SUTANDO_FORCE_SYNC:-0}" != "1" ]; then
        while IFS= read -r -d '' _p; do
            case "$_p" in hosts/"$_host"/*) ;; hosts/*/*) _recover_die "recover-oversize: would delete another host's file '$_p'; nothing changed" ;; esac
        done < <(git diff --name-only --no-renames --diff-filter=D -z "$_tip" "$_new")
    fi
    if [ ! -f "$_d/old" ] && [ -s "$_d.build/peer-files" ]; then
        # Set-aside files are replaced on disk, so an uncommitted edit to one must be committed first.
        : > "$_d.build/dirty"
        while IFS= read -r _p; do
            if git cat-file -e "$_old:$_p" 2>/dev/null; then
                git diff --quiet "$_old" -- ":(literal)$_p" 2>/dev/null || printf '%s\n' "$_p" >> "$_d.build/dirty"
            elif [ -e "$_p" ] || [ -L "$_p" ]; then
                printf '%s\n' "$_p" >> "$_d.build/dirty"
            fi
        done < "$_d.build/peer-files"
        if [ -s "$_d.build/dirty" ]; then
            _p="$(paste -sd ',' "$_d.build/dirty" | sed 's/,/, /g')"
            _recover_die "recover-oversize: stopped, nothing changed: these files have uncommitted changes ($_p); run a normal sync once to commit them, then run this again"
        fi
    fi
    # Nothing has changed up to here. From now on, a stop is finished by running this again.
    if [ ! -f "$_d/old" ]; then
        { mkdir -p "$_d" && { [ "$_set_aside" != "1" ] || { : > "$_d/set-aside" && echo "$_aside" > "$_d/aside-dir"; }; } \
            && echo "$_old" > "$_d/old.tmp" && mv "$_d/old.tmp" "$_d/old"; } \
            || _recover_die "recover-oversize: cannot record $_old; nothing changed"
    fi
    _resume="run --recover-oversize again to finish (the old commit is $_old)"
    # A file still as the old commit had it now matches the rebuilt one; a file edited since,
    # one left out, or a big file the old commit held stays as it is on disk.
    while IFS= read -r -d '' _p; do
        # A set-aside file keeps this host's copy in this run's directory, then waits for the
        # peer's version. The file on disk is replaced only once its exact bytes are saved.
        if grep -Fxq -- "$_p" "$_d.build/peer-files"; then
            if [ -e "$_aside/$_p" ]; then
                # Saved by this run before it stopped: done if disk already shows the result.
                [ -e "$_p" ] || continue
                if git cat-file -e "$_new:$_p" 2>/dev/null && git diff --quiet "$_new" -- ":(literal)$_p" 2>/dev/null; then continue; fi
                cmp -s -- "$_p" "$_aside/$_p" \
                    || _recover_die "recover-oversize: '$_p' changed since this run set it aside; nothing more changed. $_resume"
            elif [ -e "$_p" ]; then
                { mkdir -p "$(dirname "$_aside/$_p")" && cp -p "$_p" "$_aside/$_p.tmp" \
                    && mv "$_aside/$_p.tmp" "$_aside/$_p" && cmp -s -- "$_p" "$_aside/$_p"; } \
                    || _recover_die "recover-oversize: could not set aside '$_p'; $_resume"
            fi
            if git cat-file -e "$_new:$_p" 2>/dev/null; then
                git checkout -q "$_new" -- ":(literal)$_p" || _recover_die "recover-oversize: could not update '$_p'; $_resume"
            else
                rm -f -- "$_p" || _recover_die "recover-oversize: could not remove '$_p'; $_resume"
            fi
            continue
        fi
        git diff --quiet "$_old" -- ":(literal)$_p" 2>/dev/null || continue
        grep -Fxq -- "$_p" "$_d.build/left-out" && continue
        _sz="$(git cat-file -s "$_old:$_p" 2>/dev/null || echo 0)"
        [ "$_sz" -gt "$_max" ] && continue
        if git cat-file -e "$_new:$_p" 2>/dev/null; then
            git checkout -q "$_new" -- ":(literal)$_p" || _recover_die "recover-oversize: could not update '$_p'; $_resume"
        else
            rm -f -- "$_p" || _recover_die "recover-oversize: could not remove '$_p'; $_resume"
        fi
    done < <(git diff --name-only --no-renames -z "$_old" "$_new")
    { git update-ref -m "sync-workspace: recover-oversize" HEAD "$_new" && git read-tree "$_new"; } \
        || _recover_die "recover-oversize: could not move the branch; $_resume"
    if [ -s "$_d.build/peer-files" ]; then
        echo "sync-workspace: after the next sync, redo this host's changes to the set-aside files:"
        while IFS= read -r _p; do
            if [ -e "$_aside/$_p" ]; then echo "  edit again:   $_p (this host's version: $_aside/$_p)"
            else echo "  delete again: $_p"; fi
        done < "$_d.build/peer-files"
    fi
    rm -rf "$_d" "$_d.build"
    log "_recover_oversize_impl: rebuilt $_old on ${_tip:-an empty branch} as $_new"
    _push_host_branch "$_seg" "$_tip" || _recover_die "recover-oversize: rebuilt locally, but the push failed; see $LOG"
    echo "sync-workspace: recovered and pushed to host/${_seg}; the next sync merges peer changes again"
}

cmd_push_only() {
    acquire_lock
    _begin_backup_run
    # A bare call, so errexit still holds inside; a failure exits with its own code.
    _push_only_impl
    # 4, as for the default sync: pushed, but a held-back edit is not back on disk yet.
    [ "$HELD_INCOMPLETE" != 1 ] || return 4
}

_push_only_impl() {
    cd "$WORKSPACE_DIR" || die "push-only: cannot cd to $WORKSPACE_DIR"
    [ -d ".git" ] || die "push-only: $WORKSPACE_DIR is not a git repo; run --init first"

    _assert_sync_initialized "push-only"
    _finish_pending_rollback
    _assert_no_pending_recovery "push-only"

    if [ "$DRY_RUN" = "1" ]; then
        echo "DRY-RUN: would stage + commit + push to refs/heads/host/$(_host_ws_segment)" >&2
        return 0
    fi
    _reconcile_held_back

    # Whitelist enforcement lives in .git/info/exclude (see _init_impl
    # rationale + the 2026-06-04 leak fix that motivated moving it there).
    # Heal rules + untrack newly-excluded BEFORE staging; sweep staged
    # credential-shaped paths AFTER (see the two functions' rationale).
    # Back up per-host config ($CLAUDE_CONFIG_DIR settings.json + channel
    # access.json) into hosts/<host>/ before staging, so it's carried + survives
    # a rebuild. Non-fatal: never blocks the push.
    _snapshot_per_host_config || color_warn "sync-workspace: per-host config snapshot failed (non-fatal); push continues"
    # Rescue this host's anchor BEFORE carrier enforcement can untrack it
    # (#2567/#2607). `--push-only` never reaches `_pull_only_impl`, so without
    # this call the enforcement below regenerates the exclude, untracks the
    # now-uncarried flat `state/current-track.md`, and COMMITS that deletion —
    # on a host whose anchor exists only at the flat path that removes the sole
    # carried copy and writes no replacement. Pull-side placement alone is not
    # enough: the hazard is carrier enforcement, and both entry points run it.
    _migrate_flat_anchor
    _enforce_carrier_set_pre
    if ! _stage_carrier -A; then
        _record_push_result fail
        return 1
    fi
    if ! _refuse_staged_secrets; then
        color_warn "sync-workspace: the credential guard failed, so nothing was committed or pushed; see $LOG"
        _record_push_result fail
        return 1
    fi
    if ! _refuse_foreign_host_deletions; then
        _record_push_result fail
        return 1
    fi
    if git diff --cached --quiet; then
        log "_push_only_impl: nothing to commit"
        # A clean tree does NOT mean "done": a prior push may have failed (auth
        # blip, network, the recovered-from case during first --init) leaving a
        # local commit that the remote never received. Without this, a transient
        # push failure leaves the host branch silently stale until the NEXT
        # content change happens to create a fresh commit.
        #
        # Check the remote AUTHORITATIVELY with ls-remote rather than the local
        # remote-tracking ref: a fetch without --prune leaves a stale
        # refs/remotes/origin/... ref after the remote branch is gone, which
        # would falsely read as "up to date" and skip the recovery push.
        local host_ws_seg local_sha remote_out ls_rc remote_sha
        host_ws_seg="$(_host_ws_segment)"
        local_sha="$(git rev-parse HEAD 2>/dev/null || echo "")"
        # set -e-safe rc capture: a plain `var=$(cmd)` assignment is NOT
        # exempt from errexit — offline, the failing ls-remote killed the
        # whole script HERE, before ls_rc was ever read, making the graceful
        # "let the next tick retry" branch below dead code. Same class as
        # the repo's documented feedback_var_assign_setminus_e catches.
        ls_rc=0
        remote_out="$(git ls-remote --heads origin "host/${host_ws_seg}" 2>/dev/null)" || ls_rc=$?
        remote_sha="$(printf '%s\n' "$remote_out" | awk 'NR==1{print $1}')"
        if [ -z "$local_sha" ]; then
            echo "sync-workspace: nothing to push (no local commit yet)"
            return 0
        fi
        if [ "$ls_rc" -ne 0 ]; then
            # Unreachable remote: no push attempt. Unpushed unless HEAD is within the last-known
            # vault tip and no earlier push failed; then this tick fails too.
            if [ -s "$(git rev-parse --git-dir)/sutando-push-failures" ] \
                || ! git merge-base --is-ancestor HEAD "refs/remotes/origin/host/${host_ws_seg}" 2>/dev/null; then
                _record_push_result fail
                echo "sync-workspace: push still pending (could not reach remote); check $LOG" >&2
                return 1
            fi
            echo "sync-workspace: nothing to push (clean tree; could not reach remote to verify)"
            return 0
        fi
        if [ "$remote_sha" = "$local_sha" ]; then
            _record_push_result ok
            echo "sync-workspace: nothing to push (clean working tree, remote up to date)"
            return 0
        fi
        # ls-remote succeeded but the host branch is missing or behind HEAD →
        # the local commit was never (fully) pushed. Push it now.
        if _push_host_branch "$host_ws_seg" "$remote_sha"; then
            log "_push_only_impl: pushed previously-unpushed commit(s) to host/${host_ws_seg}"
            echo "sync-workspace: pushed previously-unpushed commit(s) to host/${host_ws_seg}"
            return 0
        fi
        log "_push_only_impl: push of unpushed commit(s) failed"
        echo "sync-workspace: push failed (clean tree, unpushed commit); check $LOG" >&2
        return 1
    fi

    # Mass-deletion tripwire (carried over from sync-memory.sh)
    local deleted staged_d untracked_by_policy max_delete _p
    # `-M` for rename detection: legitimate moves (refactor) don't count as
    # deletions. Mirrors pull-side tripwire fix. Mini #1445 v4 Low.
    # Every step checks its own result: the default sync calls this inside `||`, where errexit is off.
    staged_d=$(git diff -M --cached --name-only --diff-filter=D | wc -l | tr -d ' ') \
        || { log "_push_only_impl: could not count staged deletions; nothing pushed"; _record_push_result fail; return 1; }
    # A policy untrack leaves the file on disk; a real deletion does not. Both
    # stage a D under an excluded path, so disk presence is the discriminator.
    untracked_by_policy=0
    while IFS= read -r -d '' _p; do
        if [ -e "$_p" ] || [ -L "$_p" ]; then
            untracked_by_policy=$(( untracked_by_policy + 1 ))
        fi
    done < <(git diff -M --cached --name-only --diff-filter=D -z \
        | git check-ignore -z --stdin --no-index 2>/dev/null || true)
    deleted=$(( staged_d - untracked_by_policy ))
    [ "$deleted" -ge 0 ] || deleted=0
    if [ "$untracked_by_policy" -gt 0 ]; then
        log "_push_only_impl: tripwire counts $deleted real deletion(s); $untracked_by_policy staged D(s) are policy untracks still on disk"
    fi
    max_delete="${SUTANDO_SYNC_MAX_DELETE:-50}"
    if [ "$deleted" -gt "$max_delete" ] && [ "${SUTANDO_FORCE_SYNC:-0}" != "1" ]; then
        log "_push_only_impl: ABORT — would delete $deleted files (>$max_delete tripwire)"
        echo "sync-workspace: refusing push — would delete $deleted files (>SUTANDO_SYNC_MAX_DELETE=$max_delete). Set SUTANDO_FORCE_SYNC=1 to override." >&2
        git reset -q
        _record_push_result fail "Workspace backup has stopped: $deleted backed-up files are gone from this workspace, more than the limit of $max_delete, so nothing new reaches your vault. The vault still has them. First look at which ones: git -C $(printf '%q' "$WORKSPACE_DIR") ls-files --deleted. Only if they are all meant to be gone, run this once: SUTANDO_FORCE_SYNC=1 bash $(printf '%q' "$REPO_DIR/scripts/sync-workspace.sh") --push-only"
        return 1
    fi

    # Same path= suffix as _init_impl — see comment there. Cross-host
    # wsId → folder discovery works from `git log host/<host>/<wsId>`.
    if ! git commit -q -m "Sync ${SUTANDO_HOST_OVERRIDE:-$(hostname)} $(date +%Y-%m-%dT%H:%M) path=${WORKSPACE_DIR}"; then
        log "_push_only_impl: commit failed; nothing pushed"
        echo "sync-workspace: commit failed, so nothing was pushed; check $LOG" >&2
        _record_push_result fail
        return 1
    fi

    local host_ws_seg _rs="" _rs_ok=""
    host_ws_seg="$(_host_ws_segment)"
    _rs="$(git ls-remote --heads origin "host/${host_ws_seg}" 2>/dev/null | awk 'NR==1{print $1}')" || _rs_ok="unverified"
    if _push_host_branch "$host_ws_seg" "$_rs" "$_rs_ok"; then
        log "_push_only_impl: pushed to origin host/${host_ws_seg}"
        echo "sync-workspace: pushed to host/${host_ws_seg}"
        return 0
    else
        log "_push_only_impl: push failed"
        echo "sync-workspace: push failed; check $LOG" >&2
        return 1
    fi
}

# Default: pull peers first (so own commits build on latest peer state), then push.

cmd_default_bidirectional() {
    # Cross-machine sync is opt-in — enabled only when a vault URL is configured
    # (--vault-url, sutando.config vault.remote_url, or the legacy
    # SUTANDO_MEMORY_REPO). When none is set, sync is INTENTIONALLY disabled, and
    # this automated (cron) path must skip cleanly rather than fall into
    # _pull_only_impl → `die "…is not a git repo; run --init first"`, which paints
    # a red error and a non-zero exit on every tick (every 30 min for a typical
    # cron). A disabled feature erroring loudly is noise, not a signal. The
    # explicit subcommands (--init / --pull-only / --push-only) keep their loud
    # "run --init first" feedback because the operator asked for them directly.
    if [ -z "$VAULT_URL" ]; then
        log "cmd_default_bidirectional: no vault URL configured — cross-machine sync disabled; skipping."
        echo "sync-workspace: cross-machine sync disabled (no vault URL configured) — skipping." >&2
        return 0
    fi
    acquire_lock
    _begin_backup_run
    # A failed pull doesn't block the push; it exits 4 (see the header) unless the push failed.
    local _prc=0
    _pull_only_impl || _prc=$?
    # `|| _rc=$?`, NOT a bare call then `$?`: under `set -e` a non-zero
    # `_push_only_impl` would exit before the reporter below ever runs.
    local _rc=0
    _push_only_impl || _rc=$?
    # A pull short only of a held-back edit counts as done once the push's reconcile put it back.
    [ "$PULL_HELD_ONLY" != 1 ] || [ "$HELD_INCOMPLETE" = 1 ] || _prc=0
    [ "$_rc" -ne 0 ] || [ "$_prc" -eq 0 ] || _rc=4
    [ "$_rc" -ne 0 ] || [ "$HELD_INCOMPLETE" != 1 ] || _rc=4
    # Report rather than auto-merge: a union merge loses no line but resurrects
    # an in-place retraction beneath its own correction, where it reads as current.
    _report_unmerged_conflicts || true   # fail-open: never change sync's outcome
    return "$_rc"
}

# Print preserved-but-unmerged peer content. Deliberately does NOT gate on the
# reporter's exit status: a broken diagnostic must not fail a good sync.
_report_unmerged_conflicts() {
    local script="$REPO_DIR/scripts/sync-conflicts-report.py"
    [ -f "$script" ] || return 0
    command -v python3 >/dev/null 2>&1 || return 0
    local out
    # --daily: a full scan can outlast the 30-minute fire, so report at most once a day.
    out="$(python3 "$script" --daily "$WORKSPACE_DIR" 2>&1)" || true
    # Only speak up when there is something to merge back; the clean case is
    # silent so a 30-minute cron does not grow a nag nobody reads.
    case "$out" in
        *"no unmerged peer content"*) log "_report_unmerged_conflicts: clean" ;;
        "sync-conflicts: skipped"*) log "_report_unmerged_conflicts: $out" ;;
        "") : ;;
        *) log "_report_unmerged_conflicts: $out"; printf '%s\n' "$out" ;;
    esac
    return 0
}

cmd_status() {
    echo "WORKSPACE_DIR: $WORKSPACE_DIR"
    echo "REPO_DIR:      $REPO_DIR"
    # A recovered URL and a configured one print identically without the source,
    # and a declined candidate reads as an <unset> naming nothing to go fix.
    if [ -n "$VAULT_URL" ]; then
        echo "VAULT_URL:     $(_redact_url "$VAULT_URL")${VAULT_URL_SOURCE:+  (source: $VAULT_URL_SOURCE)}"
    else
        echo "VAULT_URL:     <unset>"
        if [ -n "$VAULT_URL_DECLINED" ]; then
            echo "               candidate NOT adopted: $(_redact_url "$VAULT_URL_DECLINED")"
            echo "               reason: $VAULT_URL_DECLINED_REASON"
        fi
    fi
    # Surface the wsId only if it exists — don't generate just for status.
    # Pair it with the local workspace path on the same line so the
    # wsId↔folder mapping is visually unambiguous for the operator.
    local ws_id_file="$WORKSPACE_DIR/.sutando-vault/ws-id"
    if [ -f "$ws_id_file" ]; then
        local _ws_id_val
        _ws_id_val="$(tr -d '[:space:]' < "$ws_id_file")"
        echo "WS_ID:         ${_ws_id_val}  ← this id identifies workspace ${WORKSPACE_DIR}"
    elif [ -d "$WORKSPACE_DIR/.git" ]; then
        # Legacy: workspace was --init'd before the wsId scheme landed. Push
        # path goes to host/<hostname> instead of host/<hostname>/<wsId>.
        echo "WS_ID:         <legacy — pre-wsId init; next --init or --push-only will create + migrate to new host/<host>/<wsId> branch>"
    fi
    if [ -d "$WORKSPACE_DIR/.git" ]; then
        cd "$WORKSPACE_DIR" || return 1
        local current_branch
        current_branch="$(git symbolic-ref --short HEAD 2>/dev/null || echo "<detached>")"
        echo "current branch: $current_branch"
        echo "remote branches:"
        git for-each-ref --format='  %(refname:short) (last push: %(committerdate:relative))' refs/remotes/origin/host/ 2>/dev/null | head -20 || true
    elif [ -f "$WORKSPACE_DIR/.git" ]; then
        # A linked worktree has a .git FILE. Reporting it as "not a git repo"
        # contradicts the VAULT_URL line printed just above it.
        echo "git status: workspace is a linked git WORKTREE (.git is a file); --push-only refuses this layout"
    else
        echo "git status: workspace is NOT a git repo (run --init)"
    fi
    return 0
}

cmd_migrate_from_legacy() {
    acquire_lock
    _migrate_from_legacy_impl
}

# One-time migration from the legacy ~/.sutando/memory-sync/ git repo to the
# new workspace-as-git-repo model. Steps:
#
#   1. Detect legacy clone at $HOME/.sutando/memory-sync/ (or
#      $SUTANDO_MEMORY_SYNC_DIR if set)
#   2. Curated copy of legacy content into workspace's tracked paths:
#      - legacy/notes/ → workspace/notes/
#      - legacy/memory/*.md → workspace/.claude-sutando/projects/<local_slug>/memory/
#        (uses this host's Claude Code-derived slug — `-<REPO_DIR-with-slashes-replaced>`)
#      - legacy/pending-questions.md → workspace/hosts/<hostname>/pending-questions.md
#      - legacy/build_log.md → workspace/hosts/<hostname>/build_log.md
#        (both per-host, hostname-qualified per the hosts/<hostname>/ convention
#        — owner decision 2026-06-20 "F1: per host"; matches what the
#        personal_path/personalPath readers probe first, #1718)
#   3. Call _init_impl to git-init the workspace + push to vault
#   4. Print operator-supervised next-steps recipe
#
# Safe-by-default: never deletes the legacy dir; never overwrites existing
# workspace files (cp -n everywhere). Operator deletes legacy manually after
# verifying.

_migrate_from_legacy_impl() {
    [ -z "$VAULT_URL" ] && die "migrate: SUTANDO_VAULT not set in env or .env"

    local legacy_dir
    legacy_dir="${SUTANDO_MEMORY_SYNC_DIR:-$HOME/.sutando/memory-sync}"

    if [ ! -d "$legacy_dir" ]; then
        die "migrate: legacy clone not found at $legacy_dir; nothing to migrate"
    fi
    if [ ! -d "$legacy_dir/.git" ]; then
        die "migrate: $legacy_dir exists but is not a git repo; expected a clone of the old memory-sync"
    fi

    log "_migrate_from_legacy_impl: starting migration from $legacy_dir → $WORKSPACE_DIR (DRY_RUN=$DRY_RUN)"
    if [ "$DRY_RUN" = "1" ]; then
        echo "DRY-RUN: migrate from $legacy_dir → $WORKSPACE_DIR" >&2
    else
        echo "sync-workspace migrate: copying from $legacy_dir into $WORKSPACE_DIR" >&2
    fi

    # Claude Code dashes EVERY non-alphanumeric char, not just `/`; a path with a
    # space or dot would otherwise resolve to a slug it never creates.
    local local_slug
    local_slug="$(printf '%s' "$REPO_DIR" | tr -c 'A-Za-z0-9' '-')"

    # Per-host segment for hostname-qualified destinations (build_log,
    # pending-questions). Computed once; matches `_host()` + the reader probe.
    local host
    host="$(_host)"

    # Wrapper: run a command OR print "DRY-RUN: would ..." prefix. Per Pro
    # review fix #1 (--dry-run safety for the destructive migration path).
    _do() {
        if [ "$DRY_RUN" = "1" ]; then
            echo "DRY-RUN: would: $*" >&2
            return 0
        fi
        "$@"
    }

    _do mkdir -p "$WORKSPACE_DIR/notes" \
                "$WORKSPACE_DIR/hosts/${host}" \
                "$WORKSPACE_DIR/.claude-sutando/projects/${local_slug}/memory"

    # Full import mapping (owner directive 2026-06-20 "include everything that
    # should be"). Shared content → shared paths; per-host content → hosts/<host>/;
    # stale hosts dropped (unique skills salvaged first); bulky regenerable media
    # excluded from git (stays archived in the legacy repo); skills are SHARED.
    # Stale/defunct machine-<host> dirs to DROP (their unique skills are
    # salvaged into shared skills/ BEFORE they're skipped below). Per-clone /
    # owner-specific — read from the gitignored clone CONFIG
    # (sutando.config.local.json → migrate.stale_hosts), NOT committed to this
    # (public) repo and NOT from .env (this is config, not a secret). Default
    # empty (drop nothing).
    local STALE_HOSTS
    STALE_HOSTS="$(bash "$SCRIPT_PARENT/scripts/sutando-config.sh" migrate-stale-hosts 2>/dev/null | tr '\n' ' ')"

    # ---- SHARED: notes/ (text only; EXCLUDE bulky regenerable media) ----
    if [ -L "$WORKSPACE_DIR/notes" ]; then
        log "_migrate_from_legacy_impl: workspace/notes is a symlink → $(readlink "$WORKSPACE_DIR/notes"); removing + copying content"
        _do rm "$WORKSPACE_DIR/notes"
        _do mkdir -p "$WORKSPACE_DIR/notes"
    fi
    if [ -d "$legacy_dir/notes" ]; then
        if [ "$DRY_RUN" = "1" ]; then
            local n_notes excluded_size
            n_notes=$(find "$legacy_dir/notes" -type f -not -path "$legacy_dir/notes/generated/*" -not -path "$legacy_dir/notes/media/*" 2>/dev/null | wc -l | tr -d ' ')
            excluded_size=$(
                {
                    if [ -d "$legacy_dir/notes/generated" ]; then
                        du -skL "$legacy_dir/notes/generated" 2>/dev/null || true
                    fi
                    if [ -d "$legacy_dir/notes/media" ]; then
                        du -skL "$legacy_dir/notes/media" 2>/dev/null || true
                    fi
                } | awk '{kb += $1} END {
                    if (kb >= 1048576) printf "%.2f GB", kb / 1048576
                    else if (kb >= 1024) printf "%.1f MB", kb / 1024
                    else if (kb > 0) printf "%d KB", kb
                    else printf "0B"
                }'
            )
            echo "DRY-RUN: would: rsync notes/ (EXCL generated/ + media/) → workspace/notes/  (${n_notes} text files; ${excluded_size} generated/media left archived in legacy)" >&2
        else
            rsync -a --exclude='generated/' --exclude='media/' "$legacy_dir/notes"/ "$WORKSPACE_DIR/notes"/ 2>/dev/null || true
            log "_migrate_from_legacy_impl: rsynced notes/ (excl generated,media) → workspace/notes/"
        fi
    fi

    # ---- SHARED: memory/*.md → this host's local-slug core-memory dir ----
    if [ -d "$legacy_dir/memory" ]; then
        local copied=0 would_copy=0
        for f in "$legacy_dir/memory"/*.md; do
            [ -f "$f" ] || continue
            if [ "$DRY_RUN" = "1" ]; then
                would_copy=$((would_copy+1))
            else
                cp -n "$f" "$WORKSPACE_DIR/.claude-sutando/projects/${local_slug}/memory/" 2>/dev/null && copied=$((copied+1))
            fi
        done
        if [ "$DRY_RUN" = "1" ]; then
            echo "DRY-RUN: would: copy ${would_copy} memory file(s) → local_slug=${local_slug}" >&2
        else
            log "_migrate_from_legacy_impl: copied $copied memory file(s) → local_slug=${local_slug}"
        fi
    fi

    # ---- SHARED: misc top-level dirs verbatim ----
    local shared_dir
    for shared_dir in papers talk-slides voice-contexts assets; do
        [ -d "$legacy_dir/$shared_dir" ] || continue
        if [ "$DRY_RUN" = "1" ]; then
            echo "DRY-RUN: would: cp -an $shared_dir/ → workspace/$shared_dir/  ($(find "$legacy_dir/$shared_dir" -type f 2>/dev/null | wc -l | tr -d ' ') files)" >&2
        else
            _do mkdir -p "$WORKSPACE_DIR/$shared_dir"
            cp -an "$legacy_dir/$shared_dir"/. "$WORKSPACE_DIR/$shared_dir"/ 2>/dev/null || true
            log "_migrate_from_legacy_impl: copied $shared_dir/ → workspace/$shared_dir/"
        fi
    done

    # ---- SHARED: skills/ (canonical) + salvage host-only skills ----
    # skills are SHARED (verified vs git: vault-root skills/ = canonical). Copy
    # it, then promote any skill that lives ONLY under machine-*/skills/ (a
    # host-only orphan, incl on stale hosts) into shared so nothing is lost.
    if [ -d "$legacy_dir/skills" ]; then
        if [ "$DRY_RUN" = "1" ]; then
            echo "DRY-RUN: would: cp -an skills/ → workspace/skills/  ($(ls -1 "$legacy_dir/skills" 2>/dev/null | wc -l | tr -d ' ') skills, shared canonical)" >&2
        else
            _do mkdir -p "$WORKSPACE_DIR/skills"
            cp -an "$legacy_dir/skills"/. "$WORKSPACE_DIR/skills"/ 2>/dev/null || true
        fi
        # Host-only orphan skills to NOT promote to shared (stale/superseded).
        # They stay retrievable in the legacy archive. Per-clone / owner-specific
        # — read from the gitignored clone CONFIG (sutando.config.local.json →
        # migrate.skip_skills), NOT committed to this (public) repo and NOT from
        # .env (config, not a secret). Default empty (salvage all host-only).
        local SALVAGE_SKIP
        SALVAGE_SKIP="$(bash "$SCRIPT_PARENT/scripts/sutando-config.sh" migrate-skip-skills 2>/dev/null | tr '\n' ' ')"
        local ms sk b
        for ms in "$legacy_dir"/machine-*/skills; do
            [ -d "$ms" ] || continue
            for sk in "$ms"/*; do
                [ -e "$sk" ] || continue
                b="$(basename "$sk")"
                [ -e "$legacy_dir/skills/$b" ] && continue   # already in shared
                case " $SALVAGE_SKIP " in
                    *" $b "*)
                        [ "$DRY_RUN" = "1" ] && echo "DRY-RUN: would: SKIP stale host-only skill '$b' (superseded; left in legacy archive)" >&2
                        continue ;;
                esac
                if [ "$DRY_RUN" = "1" ]; then
                    echo "DRY-RUN: would: SALVAGE host-only skill '$b' (from ${ms#"$legacy_dir"/}) → workspace/skills/$b" >&2
                else
                    cp -an "$sk" "$WORKSPACE_DIR/skills/" 2>/dev/null || true
                fi
            done
        done
    fi

    # ---- PER-HOST: this host's pending-questions + build_log → hosts/<host>/ ----
    local pq_src
    if [ -f "$legacy_dir/machine-${host}/pending-questions.md" ]; then
        pq_src="$legacy_dir/machine-${host}/pending-questions.md"
    elif [ -f "$legacy_dir/pending-questions.md" ]; then
        pq_src="$legacy_dir/pending-questions.md"
    else
        pq_src=""
    fi
    if [ -n "$pq_src" ]; then
        _do cp -n "$pq_src" "$WORKSPACE_DIR/hosts/${host}/pending-questions.md"
        [ "$DRY_RUN" != "1" ] && log "_migrate_from_legacy_impl: copied $pq_src → workspace/hosts/${host}/pending-questions.md"
    fi
    local bl_src
    if [ -f "$legacy_dir/machine-${host}/build_log.md" ]; then
        bl_src="$legacy_dir/machine-${host}/build_log.md"
    elif [ -f "$legacy_dir/build_log.md" ]; then
        bl_src="$legacy_dir/build_log.md"
    else
        bl_src=""
    fi
    if [ -n "$bl_src" ]; then
        _do cp -n "$bl_src" "$WORKSPACE_DIR/hosts/${host}/build_log.md"
        [ "$DRY_RUN" != "1" ] && log "_migrate_from_legacy_impl: copied $bl_src → workspace/hosts/${host}/build_log.md"
    fi

    # ---- PER-HOST: peer machines' full subtree (EXCEPT skills/) → hosts/<peer>/ ----
    # Each non-stale machine-<peer>/ (config: build_log, crons.json,
    # PERSONAL_CLAUDE, stand-identity, data/, notes/, tab-aliases, voice-context,
    # channels/access.json, settings.json) → hosts/<peer>/. skills/ excluded
    # (handled as shared above). This host (no machine-<host> in the repo) is
    # handled via the legacy-root pq/bl above; its access/settings come from the
    # live ~/.claude post-migration (not present in the legacy clone).
    local md mname peer
    for md in "$legacy_dir"/machine-*; do
        [ -d "$md" ] || continue
        mname="$(basename "$md")"
        case " $STALE_HOSTS " in
            *" $mname "*)
                [ "$DRY_RUN" = "1" ] && echo "DRY-RUN: would: DROP stale $mname (unique skills already salvaged to shared)" >&2
                continue ;;
        esac
        peer="${mname#machine-}"
        [ "$peer" = "$host" ] && continue   # this host handled above
        if [ "$DRY_RUN" = "1" ]; then
            echo "DRY-RUN: would: rsync $mname/ (EXCL skills/) → hosts/$peer/  ($(find "$md" -type f -not -path "$md/skills/*" 2>/dev/null | wc -l | tr -d ' ') files)" >&2
        else
            _do mkdir -p "$WORKSPACE_DIR/hosts/$peer"
            rsync -a --exclude='skills/' "$md"/ "$WORKSPACE_DIR/hosts/$peer"/ 2>/dev/null || true
            log "_migrate_from_legacy_impl: rsynced $mname/ (excl skills) → hosts/$peer/"
        fi
    done

    # 5. Hand off to _init_impl for git init + first push (DRY_RUN propagates)
    log "_migrate_from_legacy_impl: handing off to _init_impl for git init + first push"
    _init_impl

    # 6. Operator-facing next steps
    cat <<EOF >&2

sync-workspace migrate: complete.

Next steps (operator-supervised):
  1. Verify the new workspace has the expected content:
       ls $WORKSPACE_DIR/notes/ | head            # text only (generated/+media/ left in legacy)
       ls $WORKSPACE_DIR/.claude-sutando/projects/${local_slug}/memory/ | head
       ls $WORKSPACE_DIR/skills/                   # shared canonical + salvaged host-only skills
       ls $WORKSPACE_DIR/hosts/                    # per-host: this host + peers (machine-<peer>/ minus skills/)
  2. Confirm the first push landed in your $(_redact_url "$VAULT_URL") repo (web UI).
  3. Run a normal sync to verify push + pull work end-to-end:
       bash scripts/sync-workspace.sh
  4. Once you're satisfied, you can delete the legacy clone:
       rm -rf $legacy_dir
     (Optional — keeping it around as a backup costs ~minor disk only.)
  5. Update your crons to invoke 'sync-workspace.sh' instead of 'sync-memory.sh'
     (PR-1 keeps sync-memory.sh untouched; PR-2 will add a backward-compat shim
     that auto-redirects).
EOF
    return 0
}

cmd_help() {
    sed -n 's/^# \?//;1,/^$/ {/^$/q;p;}' "$0" | head -50 || true
    return 0
}

# --------------------------------------------------------------------------- #
# Section 6 — Subcommand dispatch                                              #
# --------------------------------------------------------------------------- #

cmd="${1:-default}"
case "$cmd" in
    --init|init)                       cmd_init ;;
    --pull-only|pull-only)             cmd_pull_only ;;
    --push-only|push-only)             cmd_push_only ;;
    --recover-oversize)                cmd_recover_oversize "${2:-}" ;;
    --status|status)                   cmd_status ;;
    --migrate-from-legacy)             cmd_migrate_from_legacy ;;
    --help|-h|help)                    cmd_help ;;
    --default|default|'')              cmd_default_bidirectional ;;
    *)
        echo "sync-workspace: unknown subcommand '$cmd'. Try --help." >&2
        exit 2
        ;;
esac
