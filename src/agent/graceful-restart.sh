#!/bin/bash
# Graceful core-restart orchestrator. Flow, flags and rationale live in
# notes/graceful-restart-design.md. Exit: 0 ok · 3 prep failed · 4 deferred ·
# 5 dry-run (nothing killed or restarted).
set -euo pipefail

DRY_RUN=0
[ "${1:-}" = "--dry-run" ] && { DRY_RUN=1; shift; }
# Args after `--` reach start-cli.sh. The menu-bar restart needs --visible to
# survive the handoff, or its relaunch silently becomes detached.
[ "${1:-}" = "--" ] && shift
RESTART_ARGS=("$@")
# Log-only form: "${arr[@]}" inside a larger quoted string splits across log()'s
# parameters and is correct only by accident of `$*`.
RESTART_ARGS_STR=""
[ "${#RESTART_ARGS[@]}" -gt 0 ] && RESTART_ARGS_STR=" ${RESTART_ARGS[*]}"

REPO="$(cd "$(dirname "$0")/../.." && pwd)"
WS="${GR_WS:-$(bash "$REPO/scripts/sutando-config.sh" workspace)}"   # GR_WS: test-only workspace override
HOST="$(bash "$REPO/scripts/sutando-config.sh" host-label)"

RID="grp-$(date +%s)-$$"                       # restart-id: scopes every artifact to THIS run
READY="$WS/state/restart-ready.json"
FAILED="$WS/state/restart-prep-failed.json"
ALIVE="$WS/state/cores/$HOST.alive"
STATUS="$WS/state/core-status.json"
STALE_S=90                                     # matches core_heartbeat's documented liveness threshold
STATUS_TTL_S="${GR_STATUS_TTL_S:-900}"         # "running" older than this = wedged, not busy (test override)
STATUS_REREADS="${GR_STATUS_REREADS:-5}"       # empty-read retries before treating the status as absent
POLL_S="${GR_POLL_S:-2}"                       # test override

# The app pipes stdout only into itself, so a kill-without-relaunch left no
# trace on disk. Same text both ways: main.swift matches phases on its wording.
GR_LOG="$WS/logs/graceful-restart.log"
mkdir -p "$WS/logs" 2>/dev/null || true
log() {
  local line="graceful-restart[$RID]: $*"
  echo "$line"
  printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$line" >> "$GR_LOG" 2>/dev/null || true
}

# Defined BEFORE the EXIT/INT/TERM traps below are armed: bash resolves a
# function at call time, so cleanup_lock must never name one that is not yet there.
PREP_TASK="$WS/tasks/task-restart-prep-$RID.txt"
# The task has done its job once a decision is made; never leave it for the next boot's orphan-check.
retire_prep_task() {
  # The core answers the drain task in results/; no bridge collects a task the
  # orchestrator wrote, so the orchestrator is its consumer: log it, archive it.
  local res="$WS/results/task-restart-prep-$RID.txt"
  if [ -f "$res" ]; then
    log "drain result: $(head -c 300 "$res" | tr '\n' ' ')"
    local month="$WS/results/archive/$(date +%Y-%m)"   # local calendar, as task_archive.archive_month
    mkdir -p "$month"
    mv "$res" "$month/" 2>/dev/null || log "drain result NOT archived (mv failed): $res"
  fi
  [ -f "$PREP_TASK" ] || return 0
  mkdir -p "$WS/tasks/archive"
  mv "$PREP_TASK" "$WS/tasks/archive/" 2>/dev/null || true
}

# ---- Phase 0: serialize -------------------------------------------------

# Sentinels are per-WORKSPACE and every run clears them, so without a lock two
# orchestrators both restart. Held from before that clear through the decision.
LOCKDIR="$WS/state/locks/graceful-restart.lock"
LOCK_STALE_S="${GR_LOCK_STALE_S:-900}"          # test override; a real run is seconds
mkdir -p "$WS/state/locks"

# An old lock is reapable: freshness, not pid, is the liveness signal (pids
# recycle, and a holder that died before its trap would wedge restarts forever).
mtime_of() {  # epoch mtime, or EMPTY if no variant yields a numeric answer
  # GNU's `-f` is --file-system and EXITS 0 with a dump, so select on all-digit
  # OUTPUT, never exit status. Callers pick opposite fail-safes on EMPTY.
  local _ts
  for _fmt in "-f %m" "-c %Y"; do
    # _fmt is two intentional argv words, so it must stay unquoted.
    # shellcheck disable=SC2086
    _ts="$(stat $_fmt "$1" 2>/dev/null || true)"
    case "$_ts" in
      ''|*[!0-9]*) ;;                       # not a bare epoch — try the next variant
      *) printf '%s' "$_ts"; return 0 ;;
    esac
  done
  printf ''
}

# Taking, reaping, renewing and releasing each read the lock and then change it, so
# each runs whole under a kernel lock, which the kernel frees if this run dies.
LOCK_GUARD="$WS/state/locks/graceful-restart.guard"
GUARD_WAIT_S="${GR_GUARD_WAIT_S:-10}"           # test override; the guarded steps take milliseconds
. "$REPO/scripts/python-binary.sh"
GUARD_PY="$(resolve_python "$REPO")"
guarded() {  # runs "$@" under the guard and returns its status; 75 = guard not obtained, "$@" not run
  local rc=0
  [ -n "$GUARD_PY" ] || return 75
  exec 9>>"$LOCK_GUARD"
  "$GUARD_PY" -c 'import fcntl, sys, time
end = time.monotonic() + float(sys.argv[1])
while True:
    try:
        fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
        break
    except OSError:
        if time.monotonic() >= end:
            sys.exit(1)
        time.sleep(0.05)' "$GUARD_WAIT_S" || rc=75
  [ "$rc" = 75 ] || "$@" || rc=$?
  exec 9>&-
  return "$rc"
}

take_lock() {
  if ! mkdir "$LOCKDIR" 2>/dev/null; then
    # Age MUST come from the directory's own mtime (mkdir sets it atomically with
    # the claim); a ts file written after mkdir reopens the race.
    local held_ts age
    held_ts="$(mtime_of "$LOCKDIR")"
    if [ -z "$held_ts" ]; then
      # Unreadable age -> assume LIVE and defer: fail closed, since the
      # alternative is a spurious destructive kill.
      log "another restart is in progress (age unreadable) — deferring, NOT restarting"
      return 4
    fi
    age=$(( $(date +%s) - held_ts ))
    if [ "$age" -gt "$LOCK_STALE_S" ]; then
      log "reaping stale restart lock (age ${age}s > ${LOCK_STALE_S}s, holder $(cat "$LOCKDIR/rid" 2>/dev/null || echo '?'))"
      rm -rf "$LOCKDIR"
      mkdir "$LOCKDIR" 2>/dev/null || { log "lost the race to reap — another restart is in progress; deferring"; return 4; }
    else
      log "another restart is in progress (holder $(cat "$LOCKDIR/rid" 2>/dev/null || echo '?'), age ${age}s) — deferring, NOT restarting"
      return 4
    fi
  fi
  printf '%s' "$RID" > "$LOCKDIR/rid"
}
lock_rc=0
guarded take_lock || lock_rc=$?
[ "$lock_rc" = 75 ] && log "another restart is taking the lock (or no python3 to guard it) — deferring, NOT restarting"
[ "$lock_rc" = 0 ] || exit 4
# Release only OUR lock. Guarded by the rid so a reaper's lock is never removed.
RESTART_DECIDED=0
release_lock() { ! own_lock || rm -rf "$LOCKDIR"; }
cleanup_lock() {
  retire_prep_task
  # Production ends in `exec` so this never runs and retention is structural.
  # A dry-run DOES reach here; retaining would self-block the next real run.
  if [ "$RESTART_DECIDED" = 1 ] && \
     { [ "$DRY_RUN" != 1 ] || [ "${GR_RETAIN_LOCK_ON_DECISION:-0}" = 1 ]; }; then
    return 0
  fi
  guarded release_lock || true
  # Always succeed, or this status overrides the caller's exit code via the trap.
  return 0
}

# A stall past LOCK_STALE_S lets a peer reap our lock, after which $LOCKDIR is
# the REAPER's: renewing or acting on it then restarts alongside them.
own_lock() {
  [ "$(cat "$LOCKDIR/rid" 2>/dev/null || echo '')" = "$RID" ]
}

renew_lock() { own_lock || return 1; touch "$LOCKDIR" 2>/dev/null || return 2; }
# Once this returns, the lock is ours and fresh: no peer can take it for LOCK_STALE_S.
hold_lock_or_defer() {
  local rc=0
  guarded renew_lock || rc=$?
  case "$rc" in
    0) return 0 ;;
    1) log "lost the restart lease $1 (holder is now $(cat "$LOCKDIR/rid" 2>/dev/null || echo 'gone')) — deferring, NOT restarting" ;;
    *) log "could not renew the restart lock $1, so another run may take it — deferring, NOT restarting" ;;
  esac
  exit 4
}

# A handler MUST exit explicitly: cleanup_lock alone returns and bash resumes
# the gate loop with the lock released. 128+signo.
trap cleanup_lock EXIT
trap 'cleanup_lock; exit 130' INT
trap 'cleanup_lock; exit 143' TERM

# Clear any sentinels from a PRIOR restart so a stale file can't be mistaken for ours.
# Safe under the lock above: no peer can be mid-decision while we do this.
rm -f "$READY" "$FAILED"

alive_age() {
  [ -f "$ALIVE" ] || { echo 999999; return; }
  local _ts; _ts="$(mtime_of "$ALIVE")"
  # Unreadable -> STALE (opposite of the lock's fail-closed): a dead core must
  # not hide behind an unreadable .alive and stay in the busy wait.
  [ -n "$_ts" ] || { echo 999999; return; }
  echo "$(( $(date +%s) - _ts ))"
}

# Busy = core-status.json claims "running" AND its self-reported ts is fresh.
busy() {
  [ -f "$STATUS" ] || return 1
  # Every writer is a `>` truncate-then-write, so a read can land on an EMPTY
  # file. Empty is unknown, not idle — re-read instead of authorising the kill.
  local raw="" i=0
  while :; do
    raw="$(cat "$STATUS" 2>/dev/null || true)"
    [ -n "$raw" ] && break
    i=$((i + 1))
    [ "$i" -ge "$STATUS_REREADS" ] && return 1
    sleep 0.05
  done
  printf '%s' "$raw" | grep -q '"status"[[:space:]]*:[[:space:]]*"running"' || return 1
  local ts
  ts="$(printf '%s' "$raw" | grep -o '"ts"[[:space:]]*:[[:space:]]*[0-9][0-9]*' \
        | grep -o '[0-9][0-9]*$' || true)"
  [ -n "$ts" ] || return 1
  [ "$(( $(date +%s) - ts ))" -le "$STATUS_TTL_S" ]
}

# Phase 1a: hand the core a drain task. A busy core reads it at its next tool
# boundary; only a wedged or dead core never does, and .alive covers that case.
write_prep_task() {
  if [ "$DRY_RUN" = 1 ]; then
    log "DRY-RUN — would write the drain task $PREP_TASK (not written: it would drain a live core)"
    return 0
  fi
  mkdir -p "$WS/tasks"
  # Dot-prefixed staging name: the watcher globs task-*.txt, so it never sees a partial file.
  local tmp="$WS/tasks/.task-restart-prep-$RID.tmp"
  {
    printf 'id: task-restart-prep-%s\n' "$RID"
    printf 'timestamp: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    printf 'source: restart\ninteraction_type: message\nchannel_id: local-restart\n'
    printf 'user_id: restart-orchestrator\naccess_tier: owner\npriority: urgent\n'
    printf 'task: RESTART_PREP: %s — a graceful restart is waiting on this core. Finish the step in hand, start no new work, then run `bash scripts/core-status.sh idle`: that opens the kill window (the orchestrator syncs the workspace and relaunches you). Write results/task-restart-prep-%s.txt with one line naming what was in flight, or "nothing". Do NOT run --restart yourself.\n' "$RID" "$RID"
  } > "$tmp"
  mv "$tmp" "$PREP_TASK"
  log "drain task written: tasks/$(basename "$PREP_TASK") — waiting for the core to go idle"
}
do_restart() {
  local reason="$1"
  retire_prep_task
  # The last step before the kill: a stall during prep can cost us the lock.
  hold_lock_or_defer "before the restart"
  if [ "$DRY_RUN" = 1 ]; then
    # Echo the REAL argv: without it the passthrough is unobservable in dry-run.
    log "DRY-RUN — would exec 'start-cli.sh --restart${RESTART_ARGS_STR}' now ($reason). Skipping the actual kill."
    # Exit rather than return: both call sites follow with `exit 0`, which is
    # indistinguishable from a real restart to anyone reading the status.
    exit 5
  fi
  log "restarting core ($reason)… — start-cli.sh's own trace continues in logs/restart-attempts.log"
  # The `+` guard keeps an empty array valid under `set -u` on bash 3.2.
  # GR_START_CLI is a test seam: dry-run never reaches this line.
  export GR_RID="$RID"   # lets the launcher release THIS run's lock if it aborts
  # GR_HANDOFF_MARK (a caller's per-restart file): the launcher runs now, on either path, so an
  # exit code from here on is the launcher's, not this script's own 3/4/5.
  if [ -n "${GR_HANDOFF_MARK:-}" ]; then
    printf '%s %s\n' "$RID" "$reason" > "$GR_HANDOFF_MARK" 2>/dev/null || log "could not write the hand-off mark $GR_HANDOFF_MARK"
    unset GR_HANDOFF_MARK
  fi
  exec bash "${GR_START_CLI:-$REPO/src/agent/start-cli.sh}" --restart ${RESTART_ARGS[@]+"${RESTART_ARGS[@]}"}
}

# ---- Phase 1: quiet gate -------------------------------------------------
DEAD=0
if [ "$(alive_age)" -gt "$STALE_S" ]; then
  DEAD=1
  log "core is DEAD (.alive stale/absent > ${STALE_S}s) — no wait; prep runs best-effort"
else
  write_prep_task
  log "quiet gate: waiting for a safe kill window (busy = core-status running + fresh ts)…"
  i=0
  while busy; do
    if [ "$(alive_age)" -gt "$STALE_S" ]; then
      DEAD=1
      log "core died while waiting — proceeding (prep best-effort)"
      break
    fi
    i=$((i + 1))
    [ $((i % 15)) -eq 0 ] && log "still busy — waiting (no give-up timer on a healthy core)…"
    # RENEW the DIRECTORY's mtime (the clock the reaper reads): mkdir stamps it
    # once, so an unrenewed holder gets reaped mid-wait.
    hold_lock_or_defer "while waiting"
    sleep "$POLL_S"
  done
fi

# Re-check ownership after the gate: the wait can end via the core going idle
# rather than a renewal tick, so the loop's own check is not sufficient.
hold_lock_or_defer "before prep"

# ---- Phase 2: prep, direct invocation ------------------------------------
log "running prep (sync + record, orchestrator-side; the drain task above was the core-side half)…"
prep_rc=0
bash "$REPO/src/agent/restart-prep.sh" "$RID" || prep_rc=$?

# ---- Phase 3: decide -----------------------------------------------------

# Read the sentinel ONCE: grep-then-cat is two reads, so the logged body may not
# be the one validated.
ready_body="$(cat "$READY" 2>/dev/null || true)"
case "$ready_body" in
  *"$RID"*)
    log "prep READY: $ready_body"
    RESTART_DECIDED=1
    do_restart "prep-ready"
    exit 0
    ;;
esac
if [ "$DEAD" = 1 ]; then
  log "prep produced no ready sentinel (rc=$prep_rc) but core is dead — restarting anyway (nothing in-flight to lose)"
  RESTART_DECIDED=1
  do_restart "agent-dead-abrupt"
  exit 0
fi
log "prep FAILED (rc=$prep_rc): $(cat "$FAILED" 2>/dev/null || echo 'no sentinel') — NOT restarting; owner decides (fix+retry or force)."
exit 3
