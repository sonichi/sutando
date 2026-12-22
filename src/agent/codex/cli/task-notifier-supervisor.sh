#!/bin/bash
# Keep the Codex task notifier alive for as long as the core tmux session
# lives -- but ONLY while no in-session (--role session) watcher already
# covers this inbox. The two hosting modes (a live session's own Monitor
# watcher, vs this supervisor's external notifier+watcher) are mutually
# exclusive by code now, not by an agent instruction: this script
# starts in standby, arms after a grace period with no session-role watcher
# seen for its inbox, and disarms the moment one appears.
set -u

# BASH_SOURCE, not $0: this file's own path whether executed or sourced (a test
# sources it to exercise the helpers); $0 would be the sourcing shell's name.
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../.." && pwd)"
TMUX_SOCKET="${SUTANDO_TMUX_SOCKET:-/tmp/sutando-tmux.sock}"
SESSION="${SUTANDO_TMUX_SESSION:-sutando-core}"
# shellcheck source=../../../tasks-dir-resolve.sh
source "$REPO/src/tasks-dir-resolve.sh"
# shellcheck source=../../../notifier-guard.sh
source "$REPO/src/notifier-guard.sh"
# No positional inbox arg for a supervisor invocation -- SUTANDO_TASKS_DIR (if
# set) or the canonical loader, same as the watcher it's standing in for would
# resolve. A resolution failure leaves TASKS_DIR empty: role_present() then
# runs host-wide (no --inbox), same as without an inbox tag -- degrade, don't abort.
TASKS_DIR="$(resolve_tasks_dir "${SUTANDO_TASKS_DIR:-}" "$REPO")" || TASKS_DIR=""
PY="${SUTANDO_NOTIFIER_PY:-python3}"
WATCHER_IDENTITY="$REPO/src/watcher_identity.py"

# The exact core pane, not the session: a sibling window keeps a session alive
# after the core is gone, and a watcher must not outlive its target.
# With a declared window the gate is that pane; undeclared keeps the session gate.
# A declared pane is the exact target (an index can be reused by a replacement);
# a declared window is the next best; undeclared keeps the session gate.
target_alive() {
  if [ -n "${SUTANDO_TMUX_PANE:-}" ]; then
    [ "$(tmux -S "$TMUX_SOCKET" display-message -p -t "$SUTANDO_TMUX_PANE" '#{pane_id}' 2>/dev/null)" = "$SUTANDO_TMUX_PANE" ]
  elif [ -n "${SUTANDO_TMUX_WINDOW:-}" ]; then
    tmux -S "$TMUX_SOCKET" list-panes -t "=$SESSION:$SUTANDO_TMUX_WINDOW" >/dev/null 2>&1
  else
    tmux -S "$TMUX_SOCKET" has-session -t "=$SESSION" 2>/dev/null
  fi
}
declared_target() { [ -n "${SUTANDO_TMUX_PANE:-}${SUTANDO_TMUX_WINDOW:-}" ]; }

# The same pane the notifier types into, resolved the same way, for the pre-arm
# classify: a declared pane, else the session's core window.
NUDGE_TARGET="${SUTANDO_TMUX_PANE:-$SESSION:${SUTANDO_TMUX_WINDOW:-0}}"
STALE_S="${SUTANDO_NOTIFIER_BEAT_STALE_S:-90}"

# classify_pane's verdict for the target, or "unknown" when the pane cannot be
# read or classified -- unknown is never idle, so it never earns a nudge.
pane_state() {
  local cap
  cap="$(tmux -S "$TMUX_SOCKET" capture-pane -p -e -J -t "$NUDGE_TARGET" 2>/dev/null)" || { echo unknown; return; }
  printf '%s' "$cap" | "$PY" -c \
    'import sys; sys.path.insert(0, sys.argv[1]); from delivery.pane_gate import classify_pane, CLAUDE; print(classify_pane(sys.stdin.read(), CLAUDE).state)' \
    "$REPO/src" 2>/dev/null || echo unknown
}

# The liveness beat file for THIS session: a worker's when launched as one
# (SUTANDO_INSTANCE_ID set), else the core's by host label. Empty when the
# workspace or host label cannot be resolved -- the caller then treats health as
# unknown, which arms, rather than as absent, which would suppress the standby.
beat_path_for_session() {
  local ws
  ws="${SUTANDO_WORKSPACE_DIR:-$(bash "$REPO/scripts/sutando-config.sh" workspace 2>/dev/null)}"
  [ -n "$ws" ] || return 0
  if [ -n "${SUTANDO_INSTANCE_ID:-}" ]; then
    printf '%s/state/workers/%s.alive' "$ws" "$SUTANDO_INSTANCE_ID"
  else
    local host
    host="$(bash "$REPO/scripts/sutando-config.sh" host-label 2>/dev/null)" || return 0
    [ -n "$host" ] || return 0
    printf '%s/state/cores/%s.alive' "$ws" "$host"
  fi
}

# Only a notifier that implements the one-shot --nudge entrypoint can be nudged.
# The shared supervisor's $NOTIFIER defaults to the Codex notifier, which has no
# --nudge handler -- passing it would fall through to that notifier's long-lived
# event loop and never return, wedging nudge_and_wait. A grep for the exact
# entrypoint, never a probe run (a run has the same fall-through hazard).
notifier_supports_nudge() {
  [ -r "$NOTIFIER" ] && grep -q '"--nudge"' "$NOTIFIER" 2>/dev/null
}

# nudge / alert / arm, from the pane verdict and the beat freshness. An
# unresolvable beat path is passed as health=unknown, which decides "arm". A
# notifier without --nudge can only ever arm, so short-circuit there: this also
# avoids classifying a non-Claude pane with the Claude profile pane_state uses.
decide_action() {
  notifier_supports_nudge || { echo arm; return; }
  local ps beat
  ps="$(pane_state)"
  beat="$(beat_path_for_session)"
  if [ -n "$beat" ]; then
    "$PY" "$REPO/src/delivery/nudge_gate.py" --pane-state "$ps" --beat-path "$beat" --stale-s "$STALE_S" 2>/dev/null || echo arm
  else
    "$PY" "$REPO/src/delivery/nudge_gate.py" --pane-state "$ps" --health unknown 2>/dev/null || echo arm
  fi
}

# One nudge, then wait grace-until-idle for the session to re-arm its own
# watcher. Returns 0 when a session-role watcher appears (restored -- the caller
# stays in standby), 1 when the nudge could not be delivered or none appeared
# within the grace (the caller arms the standby instead).
nudge_and_wait() {
  "$PY" -c 'import os, sys; os.setsid(); os.execv("/bin/bash", ["bash", sys.argv[1], "--nudge"])' "$NOTIFIER" \
    || { echo "task-notifier-supervisor: nudge could not be delivered; arming" >&2; return 1; }
  local waited=0
  while [ "$waited" -lt "$GRACE_PERIOD" ]; do
    target_alive || return 1
    [ "$(session_role_verdict)" = "yes" ] && {
      echo "task-notifier-supervisor: nudge restored the session watcher; staying in standby" >&2
      return 0
    }
    sleep "$ROLE_POLL"
    waited=$((waited + ROLE_POLL))
  done
  echo "task-notifier-supervisor: nudge did not restore a session watcher within the grace; arming" >&2
  return 1
}

# An idle frame over a dead or hung agent: surface it once for a restart (the
# owner's lane). The caller still arms afterwards -- see the alert branch.
health_alert() {
  echo "task-notifier-supervisor: pane idle-ready but the session beat is stale/absent for $NUDGE_TARGET; needs a restart (arming the standby meanwhile)" >&2
  bash "$REPO/src/macos-notify.sh" "A Sutando session looks idle but its heartbeat is stale. It may need a restart." || true
}
RESTART_DELAY="${SUTANDO_NOTIFIER_RESTART_DELAY:-1}"
# A notifier dying within RESTART_HEALTHY_S of its start is restarted after a doubling delay, up to the cap.
RESTART_DELAY_MAX="${SUTANDO_NOTIFIER_RESTART_DELAY_MAX:-60}"
RESTART_HEALTHY_S="${SUTANDO_NOTIFIER_RESTART_HEALTHY_S:-30}"
restart_streak=0
TARGET_POLL="${SUTANDO_NOTIFIER_TARGET_POLL:-2}"
NOTIFIER="${SUTANDO_NOTIFIER_SCRIPT:-$REPO/src/agent/codex/cli/task-notifier.sh}"
# Standby gating. GRACE_PERIOD: how long "no session-role watcher for
# this inbox" must hold, continuously, before arming. ROLE_POLL: how often
# that's checked, both in standby and while armed, so a session watcher
# appearing later still disarms this one. Generic knobs, not worker-specific:
# whether a given instance runs this supervisor at all, and what these are
# set to, is for whoever launches it (core's own default, or a skill's
# config) to decide -- this script only reads them.
GRACE_PERIOD="${SUTANDO_NOTIFIER_GRACE_PERIOD:-45}"
ROLE_POLL="${SUTANDO_NOTIFIER_ROLE_POLL:-5}"
# "alert": a Claude seat whose watcher the task-watch Mod hosts. Nothing is typed into the
# pane; after ALERT_GRACE with no ready session watcher the owner is told once per outage;
# ALERT_REPEAT > 0 opts into a reminder that often. Both are validated below supervisor_log.
STANDBY_MODE="${SUTANDO_STANDBY_MODE:-type}"
child_pid=""
# One-shot latch for the idle-but-dead health alert: raised when it fires, so a
# persistent stale/absent beat does not re-notify every grace period; lowered
# again the moment the decision is anything but alert (the session recovered).
alerted=0
alert_seq=0
alert_notified=0

# yes / no / unknown -- unknown (ps snapshot unavailable) is deliberately
# never read as "no": every caller below fails toward keeping whatever
# coverage already exists rather than risk a second decider.
# The sentinel dir is derived exactly as the watcher derives it (one helper in
# tasks-dir-resolve.sh), so both name the same file. No inbox, no gate.
session_role_verdict() {
  local args=(role-present session) out rc
  [ -n "$TASKS_DIR" ] && args+=(--inbox "$TASKS_DIR" --ready "$(workspace_dir_for_inbox "$TASKS_DIR")/state")
  out="$("$PY" "$WATCHER_IDENTITY" "${args[@]}" 2>/dev/null)"
  rc=$?
  if [ "$rc" -eq 0 ] && [ -n "$out" ]; then
    printf '%s\n' "$out"
  else
    echo "unknown"
  fi
}

stop_child() {
  [ -n "$child_pid" ] || return 0
  # The child leads its own group (setsid); bounded, so a notifier ignoring TERM cannot outlive this supervisor.
  stop_group_bounded "$child_pid"
  child_pid=""
  # Killed before its own cleanup ran, the notifier leaves its watcher (a session of its own): stop that too.
  stop_recorded_watcher "$WATCHER_PIDFILE"
}

WATCHER_PIDFILE="${TMPDIR:-/tmp}/sutando-notifier-watcher.$$"

# Start the notifier as the leader of its own group, telling it where to record its watcher. With an inbox it
# holds the serving lock for its whole tree, so no successor's notifier can start while it or its watcher lives.
start_child() {
  rm -f "$WATCHER_PIDFILE"
  if [ -n "$TASKS_DIR" ]; then
    SUTANDO_NOTIFIER_WATCHER_PIDFILE="$WATCHER_PIDFILE" "$PY" "$REPO/src/notifier_slot.py" serve \
      --inbox "$TASKS_DIR" -- /bin/bash "$NOTIFIER" &
  else
    SUTANDO_NOTIFIER_WATCHER_PIDFILE="$WATCHER_PIDFILE" "$PY" -c \
      'import os, sys; os.setsid(); os.execv("/bin/bash", ["bash", sys.argv[1]])' \
      "$NOTIFIER" &
  fi
  child_pid=$!
}

# Sets NEXT_DELAY for a notifier that lived $1 s (set, not echoed: a subshell would lose the streak).
# A fractional RESTART_DELAY is used as given: bash has no float math.
NEXT_DELAY=""
next_restart_delay() {
  local d="$RESTART_DELAY" i=0
  if [ "$1" -ge "$RESTART_HEALTHY_S" ]; then
    restart_streak=0
  else
    restart_streak=$((restart_streak + 1))
  fi
  case "$d$RESTART_DELAY_MAX" in
    *[!0-9]*) NEXT_DELAY="$d"; return 0 ;;
  esac
  while [ "$i" -lt "$restart_streak" ] && [ "$d" -lt "$RESTART_DELAY_MAX" ]; do
    d=$((d * 2)); i=$((i + 1))
  done
  [ "$d" -le "$RESTART_DELAY_MAX" ] || d="$RESTART_DELAY_MAX"
  NEXT_DELAY="$d"
}

# One supervisor per inbox: notifier_slot.py holds a lock on the inbox directory for this process's life.
# A live holder is never signalled; a newcomer waits SLOT_WAIT_S for it to exit, then stands down.
SLOT_WAIT_S="${SUTANDO_NOTIFIER_SLOT_WAIT_S:-15}"
SLOT_RETRY_S="${SUTANDO_NOTIFIER_SLOT_RETRY_S:-5}"
SLOT_UNDECIDED=""
SLOT_PID=""
claim_supervisor_slot() {
  local out verdict deadline wait_s="${1:-$SLOT_WAIT_S}"
  [ -n "$TASKS_DIR" ] || return 0
  out="$(mktemp "${TMPDIR:-/tmp}/notifier-slot.XXXXXX")" || return 2
  "$PY" "$REPO/src/notifier_slot.py" hold --inbox "$TASKS_DIR" --parent "$$" --wait "$wait_s" >"$out" 2>/dev/null &
  SLOT_PID=$!
  deadline=$((SECONDS + wait_s + 10))
  while [ ! -s "$out" ] && kill -0 "$SLOT_PID" 2>/dev/null && [ "$SECONDS" -lt "$deadline" ]; do sleep 0.1; done
  verdict="$(head -1 "$out" 2>/dev/null)"
  rm -f "$out"
  case "$verdict" in
    held) SLOT_UNDECIDED=""; return 0 ;;
    busy\ *)
      echo "task-notifier-supervisor: another supervisor holds ${TASKS_DIR} (pid start: ${verdict#busy }); standing down" >&2
      SLOT_PID=""
      return 1 ;;
  esac
  [ "$SLOT_UNDECIDED" = "${verdict:-no answer}" ] ||
    echo "task-notifier-supervisor: the slot for ${TASKS_DIR} is undecided (${verdict:-no answer}); not serving it until it is held" >&2
  SLOT_UNDECIDED="${verdict:-no answer}"
  release_supervisor_slot
  return 2
}

# Serve nothing until the slot is held: an undecided slot is retried, a busy one or a dead target stands down.
await_slot() {
  local rc
  while :; do
    claim_supervisor_slot "${1:-$SLOT_WAIT_S}"
    rc=$?
    [ "$rc" -eq 2 ] || return "$rc"
    target_alive || return 1
    sleep "$SLOT_RETRY_S"
  done
}

# The slot is this supervisor's only while its helper lives. A dead helper stops the notifier first, then the
# slot is reclaimed (returns 3: start a fresh one) or, held by another supervisor now, this one exits.
fence_slot() {
  [ -n "$SLOT_PID" ] || return 0
  notifier_proc_live "$SLOT_PID" && return 0
  wait "$SLOT_PID" 2>/dev/null || true
  echo "task-notifier-supervisor: the slot helper for ${TASKS_DIR} is gone; stopping the notifier and reclaiming the slot" >&2
  SLOT_PID=""
  stop_child
  await_slot 0 || exit 0
  return 3
}

release_supervisor_slot() {
  [ -n "$SLOT_PID" ] || return 0
  kill -TERM "$SLOT_PID" 2>/dev/null || true
  wait "$SLOT_PID" 2>/dev/null || true
  SLOT_PID=""
}

trap 'stop_child; exit 0' HUP INT TERM
trap 'release_supervisor_slot; rm -f "$WATCHER_PIDFILE"' EXIT

# One notifier lifetime while armed. Returns 0 when it crashed and should be
# restarted (caller's armed-loop continues), 1 when the target died (caller's
# armed-loop and the outer standby loop both end), 2 when a session-role
# watcher appeared and this notifier was stopped to yield to it (caller
# returns to standby).
run_notifier_once() {
  # The notifier leads its own group, so stop_child's group signal ends the
  # notifier's tree and never reaches this supervisor or the tmux session hosting it.
  start_child
  local started=$SECONDS
  # Watch the role verdict while the child runs, UNCONDITIONALLY -- a
  # session-role watcher can arm at any moment and must end this notifier's
  # turn whether or not a pane/window was declared. Target liveness is only
  # checked here when declared (matching the original, pane/window-scoped
  # behavior); undeclared, it's still caught at the outer `while target_alive`
  # once this notifier lifetime ends, same as before this change.
  while kill -0 "$child_pid" 2>/dev/null; do
    fence_slot || return 0
    if declared_target && ! target_alive; then
      stop_child
      return 1
    fi
    [ "$(session_role_verdict)" = "yes" ] && { stop_child; return 2; }
    sleep "$TARGET_POLL"
  done
  wait "$child_pid"
  local status=$?
  child_pid=""
  stop_recorded_watcher "$WATCHER_PIDFILE"
  target_alive || return 1
  [ "$(session_role_verdict)" = "yes" ] && return 2
  next_restart_delay $((SECONDS - started))
  echo "task-notifier-supervisor: notifier exited with status $status; restarting in ${NEXT_DELAY}s" >&2
  sleep "$NEXT_DELAY"
  return 0
}

now_s() { date +%s; }

# Appended to the same log the Claude notifier writes, so one file answers "was the inbox covered".
supervisor_log() {
  local msg="task-notifier-supervisor: $*" ws
  printf '%s\n' "$msg" >&2
  [ -n "$TASKS_DIR" ] || return 0
  ws="$(workspace_dir_for_inbox "$TASKS_DIR")"
  [ -d "$ws/logs" ] && printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$msg" >>"$ws/logs/claude-task-notifier.log" 2>/dev/null
  return 0
}

alert_setting() {  # alert_setting <name> <default> <min> <max>: whole seconds in range, else the default
  local v="${!1:-}"
  [ -n "$v" ] || { printf '%s' "$2"; return; }
  if [[ "$v" =~ ^[0-9]{1,6}$ ]] && [ $((10#$v)) -ge "$3" ] && [ $((10#$v)) -le "$4" ]; then
    printf '%s' "$((10#$v))"
    return
  fi
  supervisor_log "ignoring $1=${v:0:40}: not a whole number of seconds from $3 to $4; using $2"
  printf '%s' "$2"
}
ALERT_GRACE="$(alert_setting SUTANDO_NOTIFIER_ALERT_GRACE 300 1 86400)"
ALERT_REPEAT="$(alert_setting SUTANDO_NOTIFIER_ALERT_REPEAT 0 0 86400)"

# The workspace whose seats count: the same one this seat's beat file is resolved against.
seat_workspace() { printf '%s' "${SUTANDO_WORKSPACE_DIR:-$(bash "$REPO/scripts/sutando-config.sh" workspace 2>/dev/null)}"; }

# "<seat>\t<worker>\t<label>" for a registered seat inbox (judged from the inbox, never from
# SUTANDO_INSTANCE_ID), else "none": no path or session name, as the label leaves the machine.
inbox_seat() {
  local ws
  ws="$(seat_workspace)"
  { [ -n "$TASKS_DIR" ] && [ -n "$ws" ]; } || { echo none; return; }
  "$PY" "$REPO/src/seat_inbox.py" seat --inbox "$TASKS_DIR" --workspace "$ws" 2>/dev/null || echo none
}

duration_phrase() {  # duration_phrase <seconds>
  if [ "$1" -lt 60 ]; then printf 'under a minute'; else printf '%s min' "$(($1 / 60))"; fi
}

# The owner's alert: a proactive result (the owner's DM, never a worker's lane) and the opt-in macOS
# notification. An inbox that is no registered seat gets only the local log line, never a page.
unwatched_alert() {  # unwatched_alert <seconds unwatched> [reminder]
  # Returns 1 only when nothing was published (result_publish exit 1 or 2, or no results folder), so
  # the caller retries; any other outcome counts as sent, since a retry could duplicate the DM.
  local secs="$1" kind="${2:-}" ws msg seat label rc=1
  alert_seq=$((alert_seq + 1))  # two messages in one second must not share a result file
  seat="$(inbox_seat)"
  label="$(printf '%s' "$seat" | cut -f3)"
  if [ "$seat" = none ] || [ -z "$label" ]; then
    supervisor_log "ALERT${kind:+ ($kind)}: no ready session watcher holds ${TASKS_DIR:-this host} (session ${SESSION}) for ${secs}s (alert-only standby; nothing typed); not a registered seat inbox, owner not paged"
    return 0
  fi
  msg="Sutando${kind:+ ($kind)}: $label has had no task watcher for $(duration_phrase "$secs"), so it is not picking up its tasks, and nothing types them in for it. Restarting that session brings its watcher back."
  supervisor_log "ALERT${kind:+ ($kind)}: no ready session watcher holds ${TASKS_DIR} (session ${SESSION}) for ${secs}s (alert-only standby; nothing typed); alerting the owner"
  ws="$(seat_workspace)"
  if [ -d "$ws/results" ]; then
    printf '%s\n' "$msg" | env -u SUTANDO_WORKER_ID "$PY" "$REPO/src/result_publish.py" \
      "$ws/results/proactive-standby-unwatched-$(now_s)-$$-${alert_seq}.txt" >/dev/null 2>&1
    rc=$?
    case "$rc" in
      0) ;;
      1|2|4|5) supervisor_log "could not publish the unwatched-inbox alert (exit $rc, nothing written); it will be retried" ;;
      3) supervisor_log "the unwatched-inbox alert was published, but its directory sync failed; not resent" ;;
      *) supervisor_log "the unwatched-inbox alert's publisher ended with exit $rc, outcome unknown; counted as sent, not resent" ;;
    esac
  else
    supervisor_log "no results folder at the seat's workspace; the unwatched-inbox alert will be retried"
  fi
  if [ "$alert_notified" = "0" ]; then
    alert_notified=1
    bash "$REPO/src/macos-notify.sh" "$msg" || true
  fi
  case "$rc" in 1|2|4|5) return 1 ;; esac
}

retry_wait() {  # retry_wait <consecutive failures>: 1 s doubling, capped at 300 s
  local w=1 i=1
  while [ "$i" -lt "$1" ] && [ "$w" -lt 300 ]; do w=$((w * 2)); i=$((i + 1)); done
  [ "$w" -gt 300 ] && w=300
  printf '%s' "$w"
}

# Alert-only standby: never starts the notifier, so neither a task nor a nudge is typed.
# "unknown" neither opens nor closes an episode; a ready watcher ends it without a word to the owner.
# A send that was certainly not published latches nothing and is retried after a bounded back-off.
run_alert_only() {
  local since="" alerted=0 last=0 v now fail_alert=0 fail_rem=0 hold_alert=0 hold_rem=0
  supervisor_log "alert-only standby for ${TASKS_DIR:-this host}: the task-watch Mod hosts this seat's watcher; nothing is typed into the pane"
  while target_alive; do
    v="$(session_role_verdict)"
    case "$v" in
      yes)
        [ "$alerted" = "1" ] && supervisor_log "a session watcher holds ${TASKS_DIR:-this host} again; the alert-only standby stands down"
        since=""
        alerted=0
        alert_notified=0
        fail_alert=0
        fail_rem=0
        hold_alert=0
        hold_rem=0
        ;;
      no)
        now="$(now_s)"
        [ -n "$since" ] || since="$now"
        if [ "$alerted" = "0" ]; then
          if [ $((now - since)) -ge "$ALERT_GRACE" ] && [ "$now" -ge "$hold_alert" ]; then
            if unwatched_alert $((now - since)); then
              alerted=1
              last="$now"
            else
              fail_alert=$((fail_alert + 1))
              hold_alert=$((now + $(retry_wait "$fail_alert")))
            fi
          fi
        elif [ "$ALERT_REPEAT" -gt 0 ] && [ $((now - last)) -ge "$ALERT_REPEAT" ] && [ "$now" -ge "$hold_rem" ]; then
          if unwatched_alert $((now - since)) reminder; then
            last="$now"
            fail_rem=0
          else
            fail_rem=$((fail_rem + 1))
            hold_rem=$((now + $(retry_wait "$fail_rem")))
          fi
        fi
        ;;
    esac
    sleep "$ROLE_POLL"
  done
}

# Sourced by a test to exercise the helpers in isolation: stop here, before the
# standby loop, so decide_action and its callees can be invoked directly.
if [ "${SUTANDO_SUPERVISOR_SOURCE_ONLY:-}" = "1" ]; then return 0 2>/dev/null || exit 0; fi

target_alive || exit 0
await_slot || exit 0
if [ "$STANDBY_MODE" = "alert" ]; then
  run_alert_only
  exit 0
fi

# "unknown" keeps whatever runs: while armed, the notifier stays; in standby,
# nothing is running to keep, and a host whose ps never answers would otherwise
# never get a watcher at all -- so an unknown that persists for the whole grace
# period arms, the same wait a clean "no" gets.
unknown_since=""
# "yes" then anything else is a ready session watcher gone: logged once, with the
# grace the re-arm waits, so this log says why and how long the inbox was uncovered.
prev_verdict=""
while target_alive; do
  fence_slot
  verdict="$(session_role_verdict)"
  if [ "$verdict" = "yes" ]; then
    prev_verdict=yes
    unknown_since=""
    sleep "$ROLE_POLL"
    continue
  fi
  if [ "$prev_verdict" = "yes" ]; then
    echo "task-notifier-supervisor: the session watcher for ${TASKS_DIR:-this host} is gone (verdict $verdict); the standby arms after ${GRACE_PERIOD}s unless one returns" >&2
  fi
  prev_verdict="$verdict"
  if [ "$verdict" = "unknown" ]; then
    now="$(date +%s)"
    [ -n "$unknown_since" ] || unknown_since="$now"
    if [ $((now - unknown_since)) -lt "$GRACE_PERIOD" ]; then
      sleep "$ROLE_POLL"
      continue
    fi
  else
    unknown_since=""
    waited=0
    clear_to_arm=1
    while [ "$waited" -lt "$GRACE_PERIOD" ]; do
      fence_slot
      target_alive || { clear_to_arm=0; break; }
      sleep "$ROLE_POLL"
      waited=$((waited + ROLE_POLL))
      v="$(session_role_verdict)"
      if [ "$v" = "yes" ]; then
        clear_to_arm=0
        break
      fi
      # "unknown" mid-wait: keep waiting rather than reset the timer or arm
      # early -- a transient ps failure costs time, never coverage either way.
    done
    [ "$clear_to_arm" -eq 1 ] || continue
    # Grace elapsed on a clean "no session watcher". Before arming the external
    # standby, prefer restoring the session's own watcher when it is idle and
    # alive; the unknown-verdict path above skips this and arms as before.
    case "$(decide_action)" in
      nudge)
        alerted=0
        nudge_and_wait && continue   # restored -> back to standby, do not arm
        ;;                            # not restored -> fall through and arm
      alert)
        # Idle frame over a dead/hung agent. Surface it ONCE (a restart is the
        # owner's lane), then still ARM: arming is the current behaviour, it
        # keeps coverage for when the session recovers, and the notifier's own
        # paste gate refuses to inject into an unhealthy pane anyway. Not
        # arming here looped this branch, re-alerting every grace period.
        [ "$alerted" = "1" ] || { health_alert; alerted=1; }
        ;;                            # fall through to arm
      *)
        alerted=0                     # arm (or any other verdict): reset the latch
        ;;
    esac
  fi
  unknown_since=""
  while target_alive; do
    run_notifier_once
    rc=$?
    [ "$rc" -eq 0 ] || break   # 1: target gone (outer loop ends); 2: disarmed (back to standby)
  done
done
