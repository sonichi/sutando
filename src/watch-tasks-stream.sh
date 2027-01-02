#!/bin/bash
# Streaming task watcher — the canonical task-detection path.
#
# Runs fswatch indefinitely and emits ONE line per new task file appearance.
# Designed to be invoked via Claude Code's `Monitor` tool, which streams
# stdout lines as per-event notifications without process-restart cycles.
#
# Replaces the one-shot `watch-tasks.sh` (retired 2026-05-14) — that one
# exited on first event so the caller had to restart it; this one stays
# alive for the lifetime of the CLI session.
#
# Output format per event:
#   TASK_FILE: <name>   a basename, or an ABSOLUTE path when a resolver is set.
#   INITIAL_SCAN block at startup for pre-existing files, same shape.
#
# The agent reads the named files via the Read tool when notifications
# arrive — no need to inline file contents in stdout (Monitor's 200ms
# batching window would group multi-line content awkwardly).
#
# SUTANDO_WATCHER_TRANSITION_HOOK=<executable>: run synchronously at each
# ownership transition of a handled task, as `<hook> <transition> <task file>`
# with transition in before-claim | after-handler | after-done. A dependency
# seam for observation and for tests that must interrupt a real transition;
# its exit status is ignored and its stderr dropped.

# fd 9 is a stable dup of the real stdout, taken before anything can rebind fd 1.
# A shutdown emit invoked one $( ) deep writes to the capture pipe, not to stdout.
exec 9>&1

set -u
# Whose watcher this is matters to this script alone, not to a handler or a watcher started from here.
[ -z "${SUTANDO_ANNOUNCED_LOG:-}" ] || export -n SUTANDO_ANNOUNCED_LOG
# Job-control noise (out-of-band socket data, a resized terminal) never ends this
# watcher, whatever disposition a launcher left these signals at.
trap '' URG WINCH

# The handler records ownership before publishing; this wrapper passes its
# resolved interpreter to the shared stage writer.
record_worker_done() {
  write_worker_stage "$1" "$2" "$3" "${SUTANDO_PY_BIN:-}"
}

__SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=delivery/worker-stage.sh
source "$__SCRIPT_DIR/delivery/worker-stage.sh"
# shellcheck source=watcher_sentinel.sh
source "$__SCRIPT_DIR/watcher_sentinel.sh"
# shellcheck source=task-emit.sh
source "$__SCRIPT_DIR/task-emit.sh"
# shellcheck source=bounded-wait.sh
source "$__SCRIPT_DIR/bounded-wait.sh"
# shellcheck source=read-event.sh
source "$__SCRIPT_DIR/read-event.sh"
# shellcheck source=./stop-child.sh
source "$__SCRIPT_DIR/stop-child.sh"
# shellcheck source=inbox-resolve.sh
source "$__SCRIPT_DIR/inbox-resolve.sh"
# shellcheck source=agent/task-event-handler-lookup.sh
source "$__SCRIPT_DIR/agent/task-event-handler-lookup.sh"
# shellcheck source=tasks-dir-resolve.sh
source "$__SCRIPT_DIR/tasks-dir-resolve.sh"
# Windows-only helpers. A tree without the file (macOS, Linux) launches as it always did.
if [ -r "$__SCRIPT_DIR/agent/host-proc.sh" ]; then
  # shellcheck source=agent/host-proc.sh
  . "$__SCRIPT_DIR/agent/host-proc.sh"
else
  sutando_host_windows() { return 1; }
  sutando_native_path() { printf '%s\n' "$1"; }
fi
if sutando_host_windows; then
  # ps, pgrep, pkill and fswatch for Git Bash; it defines nothing on any other host.
  # shellcheck source=agent/host-posix-tools.sh
  source "$__SCRIPT_DIR/agent/host-posix-tools.sh"
fi
__REPO_ROOT="$(cd "$__SCRIPT_DIR/.." && pwd)"

# --role/--inbox are stripped before the positional TASKS_DIR check below so a
# tagged invocation (`watch-tasks-stream.sh /path --role session --inbox /path`)
# still resolves its tasks dir the same as an untagged one. Logged to stderr
# only, never into the sentinel: three readers int() that file as a bare pid
# (watcher_sentinel.sh).
WATCHER_ROLE=""
WATCHER_INBOX_TAG=""
FORCE_RESTART=""
__args=()
while [ $# -gt 0 ]; do
  case "$1" in
    --role) WATCHER_ROLE="${2:-}"; shift 2 ;;
    --role=*) WATCHER_ROLE="${1#--role=}"; shift ;;
    --inbox) WATCHER_INBOX_TAG="${2:-}"; shift 2 ;;
    --inbox=*) WATCHER_INBOX_TAG="${1#--inbox=}"; shift ;;
    --force-restart) FORCE_RESTART=1; shift ;;
    *) __args+=("$1"); shift ;;
  esac
done
set -- "${__args[@]+"${__args[@]}"}"
# A watcher is started by its monitor and says so: the session Monitor command
# or a notifier's standby. No tag, no start, and no sentinel is touched.
case "$WATCHER_ROLE" in
  session|standby) ;;
  "") echo "watch-tasks-stream: refusing to start: no --role. A watcher is started by its monitor; pass --role session|standby --inbox <dir>." >&2; exit 64 ;;
  *) echo "watch-tasks-stream: refusing to start: --role must be session or standby, got '$WATCHER_ROLE'." >&2; exit 64 ;;
esac
if [ -z "$WATCHER_INBOX_TAG" ]; then
  echo "watch-tasks-stream: refusing to start: no --inbox. Pass --role $WATCHER_ROLE --inbox <dir>; the tag is what the supervisor and the self-check read." >&2
  exit 64
fi
# The tag names the inbox when no positional does, so the two can never differ.
[ $# -gt 0 ] || set -- "$WATCHER_INBOX_TAG"
echo "watch-tasks-stream: role=$WATCHER_ROLE inbox=$WATCHER_INBOX_TAG pid=$$" >&2
WATCHER_PID=$$
# A session watcher's owner is its nearest claude/codex ancestor, read now while the
# chain is intact: a Monitor's shell wrapper outlives a SIGKILLed core. None found: never self-exit.
WATCHER_OWNER_PID=""
WATCHER_OWNER_START=""
# Windows only: the shell of the tool call that runs this watcher. Ending that call ends this one shell and
# not its process group, so the watcher would live on unread and hold the inbox: it ends with the shell.
WATCHER_TASK_SHELL=""
if [ "$WATCHER_ROLE" = "session" ] && sutando_host_windows; then
  # The CLI is a native process above this shell's MSYS tree; it has no start time ps can read.
  read -r WATCHER_OWNER_PID WATCHER_TASK_SHELL <<< "$(sutando_native_owner_and_task_shell claude codex)"
  WATCHER_OWNER_START="${WATCHER_OWNER_PID:+native}"
  WATCHER_WINPID="$(cat "/proc/$$/winpid" 2>/dev/null)"
  # Without this watcher's own Windows pid a listing cannot be told from a failed one.
  [ -n "$WATCHER_WINPID" ] || { WATCHER_OWNER_PID=""; WATCHER_TASK_SHELL=""; }
elif [ "$WATCHER_ROLE" = "session" ]; then
  __p="$PPID"
  for _ in $(seq 1 32); do
    case "$__p" in ''|0|1|*[!0-9]*) break ;; esac
    read -r __pp __comm <<< "$(ps -o ppid=,comm= -p "$__p" 2>/dev/null)"
    case "${__comm##*/}" in
      claude|codex)
        WATCHER_OWNER_START="$(ps -o lstart= -p "$__p" 2>/dev/null | sed 's/^ *//; s/ *$//')"
        [ -n "$WATCHER_OWNER_START" ] && WATCHER_OWNER_PID="$__p"
        break ;;
    esac
    __p="$__pp"
  done
  unset __p __pp __comm
fi

# One resolver (tasks-dir-resolve.sh) for this watcher and the supervisor, so the
# two can never name different inboxes: explicit arg -> SUTANDO_TASKS_DIR -> M0 loader.
TASKS_DIR="$(resolve_tasks_dir "${1:-}" "$__REPO_ROOT")" || {
  echo "watch-tasks-stream: cannot resolve workspace — scripts/sutando-config.sh not found at \$__REPO_ROOT. Verify the sutando checkout is intact." >&2
  exit 1
}
mkdir -p "$TASKS_DIR"
# Canonicalize watched dir for the parent-dir filter below. fswatch always
# emits PHYSICAL paths (e.g. /private/tmp/... not /tmp/...), so we resolve
# symlinks with `pwd -P` to match. Without -P, on macOS the comparison
# `dirname "$path"` == `$TASKS_DIR_ABS` fails when /tmp is symlinked to
# /private/tmp — which is the default.
TASKS_DIR_ABS="$(canonical_tasks_dir "$TASKS_DIR")"
if [ "$(canonical_tasks_dir "$WATCHER_INBOX_TAG")" != "$TASKS_DIR_ABS" ]; then
  echo "watch-tasks-stream: refusing to start: --inbox $WATCHER_INBOX_TAG names a different directory than the inbox operand $TASKS_DIR_ABS." >&2
  exit 64
fi
# A watcher on <ws>/deliveries/<id> must not infer the workspace from its
# inbox; whoever named that inbox names the workspace too (tasks-dir-resolve.sh).
WORKSPACE_DIR="$(workspace_dir_for_inbox "$TASKS_DIR")"
# Each start is also on disk: stderr belongs to whoever hosts this watcher, and is gone with it.
{ mkdir -p "$WORKSPACE_DIR/logs" && printf '%s watch-tasks-stream: started role=%s inbox=%s (watcher pid %s)\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$WATCHER_ROLE" "$TASKS_DIR_ABS" "$$" >> "$WORKSPACE_DIR/logs/watch-tasks-stream.log"; } 2>/dev/null || true
RESULTS_DIR="${SUTANDO_RESULTS_DIR:-$WORKSPACE_DIR/results}"

# An inherited worker identity (instance id + its routing vars) is cleared, not trusted,
# when the inbox is the core's own <workspace>/tasks BY REALPATH -- never by basename alone.
CANONICAL_CORE_TASKS_DIR="$(canonical_tasks_dir "$WORKSPACE_DIR/tasks")"
if [ -n "${SUTANDO_INSTANCE_ID:-}" ] && [ "$TASKS_DIR_ABS" = "$CANONICAL_CORE_TASKS_DIR" ]; then
  echo "watch-tasks-stream: SUTANDO_INSTANCE_ID=$SUTANDO_INSTANCE_ID (and worker routing env) set while serving the core's own canonical inbox ($TASKS_DIR_ABS) -- clearing it to match the inbox, never the calling shell's inherited env" >&2
  unset SUTANDO_INSTANCE_ID SUTANDO_INBOX_KIND SUTANDO_INBOX_RESOLVER SUTANDO_INBOX_RESOLVER_TIMEOUT SUTANDO_POOL_DELIVERY_SCRIPT
fi
# A delivery inbox <ws>/deliveries/<id> is worker <id>'s seat: with no id passed, the
# inbox names it, so the sentinel, handler, claims and beat are never the core's.
if [ -z "${SUTANDO_INSTANCE_ID:-}" ] \
   && [ "$(dirname "$TASKS_DIR_ABS")" = "$(canonical_tasks_dir "$WORKSPACE_DIR/deliveries")" ]; then
  SUTANDO_INSTANCE_ID="$(basename "$TASKS_DIR_ABS")"; export SUTANDO_INSTANCE_ID
  echo "watch-tasks-stream: no SUTANDO_INSTANCE_ID on delivery inbox $TASKS_DIR_ABS; serving it as worker $SUTANDO_INSTANCE_ID" >&2
fi

# shellcheck source=../scripts/python-binary.sh
. "$__REPO_ROOT/scripts/python-binary.sh"
SUTANDO_PY_BIN="$(require_python "$__REPO_ROOT" "watch tasks")" || exit 1

# The duplicate check below is a scan, so two starters at the same instant could
# each see the other and both exit (zero announcers) or both run. A per-inbox
# lock dir, held from the scan through the sentinel stamp, serializes them: the
# second waits and then sees the first's sentinel. mkdir is the atomic primitive
# (no flock binary on macOS; an flock'd fd would be inherited by fswatch).
START_LOCK_TIMEOUT_S="${SUTANDO_WATCHER_START_LOCK_TIMEOUT_S:-30}"
START_LOCK="$WORKSPACE_DIR/state/watch-tasks-stream.start-$(printf '%s' "$TASKS_DIR_ABS" | cksum | cut -d' ' -f1).lock"
release_start_lock() {
  [ -n "${START_LOCK:-}" ] || return 0
  [ "$(cat "$START_LOCK/pid" 2>/dev/null)" = "$$" ] && rm -rf "$START_LOCK"
  START_LOCK=""
}
mkdir -p "$WORKSPACE_DIR/state" 2>/dev/null || true
__lock_deadline=$(( $(date +%s) + START_LOCK_TIMEOUT_S ))
while ! mkdir "$START_LOCK" 2>/dev/null; do
  __lpid="$(cat "$START_LOCK/pid" 2>/dev/null)"
  # A lock with no pid file is a winner that died between mkdir and its pid
  # write; older than a few seconds it is nobody's, so it is reclaimed like a dead pid.
  __ldead=""
  if [ -z "$__lpid" ]; then
    __lmt="$(stat -c %Y -- "$START_LOCK" 2>/dev/null || true)"
    case "$__lmt" in ''|*[!0-9]*) __lmt="$(stat -f %m -- "$START_LOCK" 2>/dev/null || true)" ;; esac
    case "$__lmt" in ''|*[!0-9]*) ;; *) [ $(( $(date +%s) - __lmt )) -gt 5 ] && __ldead=1 ;; esac
  fi
  case "$__lpid" in
    ''|*[!0-9]*) ;;
    *) kill -0 "$__lpid" 2>/dev/null || __ldead=1 ;;
  esac
  if [ -n "$__ldead" ]; then
    # Rename, never rm in place: two starters over one dead lock would both
    # rm, and the second rm takes the first's fresh lock with it.
    if mv "$START_LOCK" "$START_LOCK.dead.$$" 2>/dev/null; then
      # mv moves whatever is at the path: if another taker already replaced
      # the dead lock with its live one, give that one back untouched. A third
      # starter creating the lock inside that window nests the returned dir
      # under its own (today's double run at worst; nothing is deleted).
      __mpid="$(cat "$START_LOCK.dead.$$/pid" 2>/dev/null)"
      # A pid-less lock is identified by the MOVED dir's age, never by its empty
      # pid: a brand-new lock whose winner has not written its pid yet looks the same.
      __mold=""
      if [ -z "$__lpid" ] && [ -z "$__mpid" ]; then
        __mmt="$(stat -c %Y -- "$START_LOCK.dead.$$" 2>/dev/null || true)"
        case "$__mmt" in ''|*[!0-9]*) __mmt="$(stat -f %m -- "$START_LOCK.dead.$$" 2>/dev/null || true)" ;; esac
        case "$__mmt" in ''|*[!0-9]*) ;; *) [ $(( $(date +%s) - __mmt )) -gt 5 ] && __mold=1 ;; esac
      fi
      if { [ -n "$__lpid" ] && [ "$__mpid" = "$__lpid" ]; } || [ -n "$__mold" ]; then
        echo "watch-tasks-stream: start lock on $TASKS_DIR_ABS was left by dead pid ${__lpid:-<none>}; taking it over" >&2
        rm -rf "$START_LOCK.dead.$$"
      elif ! mv "$START_LOCK.dead.$$" "$START_LOCK" 2>/dev/null; then
        rm -rf "$START_LOCK.dead.$$"
      fi
    fi
    continue
  fi
  if [ "$(date +%s)" -ge "$__lock_deadline" ]; then
    # Refusing would leave the inbox with no announcer; the scan below still runs.
    echo "watch-tasks-stream: start lock on $TASKS_DIR_ABS held by pid ${__lpid:-unknown} for ${START_LOCK_TIMEOUT_S}s; starting without it" >&2
    START_LOCK=""; break
  fi
  sleep 0.1
done
[ -n "$START_LOCK" ] && echo "$$" > "$START_LOCK/pid"
# Every exit before the sentinel stamp must give the lock back; the main cleanup
# trap armed later replaces this one and releases it too.
trap release_start_lock EXIT

# One announcer per inbox, enforced here rather than by every launcher: a start
# over a holder exits 0 as covered and says so on stdout, and only
# --force-restart replaces the holder, whatever its kind. The one exception is a
# session watcher over a supervisor's standby, which proceeds: the supervisor
# stands its standby down once this one proves ready. An untagged holder is
# nobody's standby, so it counts as covered.
# A holder must be PROVEN: an unreadable process table, or a line that cannot be
# decided, starts the watcher anyway. Refusing would leave the inbox with no
# announcer at all, which is worse than the duplicate this check prevents.
__my_kind="$WATCHER_ROLE"
__holders="$("$SUTANDO_PY_BIN" "$__REPO_ROOT/src/watcher_identity.py" inbox-holders --inbox "$TASKS_DIR_ABS" --exclude "$$" 2>/dev/null)" || __holders="unobserved"
__holders="${__holders//$'\r'/}"  # a native Python ends its lines with CRLF
case "$__holders" in
  none) ;;
  unobserved|"")
    echo "watch-tasks-stream: could not read the process table; starting without the duplicate check on $TASKS_DIR_ABS" >&2 ;;
  *)
    while IFS=' ' read -r __hpid __hrole; do
      [ -n "$__hpid" ] || continue
      # Windows: nobody reads a session watcher whose tool call has ended. It should leave by itself; one that
      # does not is replaced. One whose call is alive, or cannot be judged, keeps the inbox.
      __htakeover=""
      __hstate=""
      if [ -z "$FORCE_RESTART" ] && sutando_host_windows \
         && [ "$__my_kind" = "session" ] && [ "$__hrole" = "session" ]; then
        # A holder whose tool call has only just ended is still listed, and may read as
        # whole, for the few seconds it takes to notice: look again before calling it a holder.
        for _ in $(seq 1 10); do
          kill -0 "$__hpid" 2>/dev/null || { __hstate="left"; break; }
          __hstate="$(sutando_msys_launcher_state "$__hpid" claude codex)"
          [ "$__hstate" = "gone" ] && break
          sleep 1
        done
        kill -0 "$__hpid" 2>/dev/null || __hstate="left"
      fi
      if [ "$__hstate" = "left" ]; then
        echo "watch-tasks-stream: session watcher pid $__hpid on $TASKS_DIR_ABS left while this one was starting; taking the inbox" >&2
        continue
      fi
      if [ "$__hstate" = "gone" ]; then
        echo "watch-tasks-stream: session watcher pid $__hpid on $TASKS_DIR_ABS outlived the tool call that started it; waiting for it to leave" >&2
        __hgone=""
        for _ in $(seq 1 45); do
          kill -0 "$__hpid" 2>/dev/null || { __hgone=1; break; }
          sleep 1
        done
        if [ -n "$__hgone" ]; then
          echo "watch-tasks-stream: it has left; taking the inbox" >&2
          continue
        fi
        # Asked again: one failed look at its parents also reads as gone, and its reader may be alive.
        if [ "$(sutando_msys_launcher_state "$__hpid" claude codex)" = "gone" ]; then
          echo "watch-tasks-stream: it is still there after 45s; replacing it" >&2
          __htakeover=1
        fi
      fi
      if [ -z "$FORCE_RESTART" ] && [ -z "$__htakeover" ]; then
        if [ "$__my_kind" = "session" ] && [ "$__hrole" = "standby" ]; then
          continue   # the designed handoff: the standby leaves once this watcher is ready
        fi
        # An unready live holder is stamped by nobody else; only THIS SEAT's own
        # sentinel may be written, so the inbox must be this identity's own.
        if [ "$__my_kind" = "session" ] && [ "$__hrole" = "session" ] \
           && [ "${SUTANDO_INSTANCE_ID:-}" = "$(basename "$TASKS_DIR_ABS")" -o -z "${SUTANDO_INSTANCE_ID:-}" ] \
           && [ "$("$SUTANDO_PY_BIN" "$__REPO_ROOT/src/watcher_identity.py" sentinel-names-pid "$__hpid" --ready "$WORKSPACE_DIR/state" 2>/dev/null)" = "no" ] \
           && __hsent="$(sentinel_path_for "$WORKSPACE_DIR/state" 2>/dev/null)"; then
          __hprev="$(cat "$__hsent" 2>/dev/null)"
          # Never overwrite a LIVE pid, that file is another watcher's readiness; the one
          # exception is this inbox's standby, which never owned the session's readiness.
          if [ -n "$__hprev" ] && kill -0 "$__hprev" 2>/dev/null \
             && ! printf '%s\n' "$__holders" | grep -qx "$__hprev standby"; then
            echo "watch-tasks-stream: not re-stamping $__hsent: it names live pid $__hprev" >&2
          else
            mkdir -p "$(dirname "$__hsent")" 2>/dev/null || true
            # Temp + rename, so no reader sees the empty file a truncating write leaves.
            if __htmp="$(mktemp "$__hsent.XXXXXX" 2>/dev/null)" \
               && echo "$__hpid" > "$__htmp" && mv -f "$__htmp" "$__hsent"; then
              echo "watch-tasks-stream: re-stamped $__hsent for live holder pid $__hpid (it named '${__hprev:-<nothing>}' before)" >&2
            else
              rm -f "${__htmp:-}" 2>/dev/null || true
            fi
          fi
        fi
        # stdout, in the TASK_FILE shape: a Monitor-hosted caller sees stdout as
        # its event stream and would never read the stderr line.
        __hread="$("$SUTANDO_PY_BIN" "$__REPO_ROOT/src/watcher_identity.py" output-sink "$__hpid" 2>/dev/null | sed -n 's/^read=//p')"
        __hsince="$(ps -o lstart= -p "$__hpid" 2>/dev/null | sed 's/^ *//; s/ *$//')"
        echo "WATCHER_HELD: inbox=$TASKS_DIR_ABS pid=$__hpid role=$__hrole since=\"${__hsince:-unknown}\" read=${__hread:-unknown} replace=\"watch-tasks-stream.sh --force-restart --role ${WATCHER_ROLE} --inbox $TASKS_DIR_ABS\""
        echo "watch-tasks-stream: $TASKS_DIR_ABS is already watched by pid $__hpid ($__hrole); exiting 0. Use --force-restart to replace it." >&2
        exit 0
      fi
      echo "watch-tasks-stream: $([ -n "$__htakeover" ] && echo "orphaned holder" || echo "--force-restart"): stopping watcher pid $__hpid ($__hrole) on $TASKS_DIR_ABS" >&2
      # A parent that has not reaped the holder leaves a zombie that kill -0
      # still sees; its fswatch child is collected first so it cannot linger.
      # Each child is captured with its start time: a recycled pid has another.
      __hkids=""
      for __k in $(pgrep -P "$__hpid" 2>/dev/null || true); do
        __kstart="$(ps -o lstart= -p "$__k" 2>/dev/null | sed 's/^ *//; s/ *$//')"
        # An empty start time could never be re-proven later; say so instead of
        # carrying a child that would be silently left running.
        if [ -z "$__kstart" ]; then
          echo "watch-tasks-stream: --force-restart: child pid $__k of $__hpid has no readable start time; not signaled" >&2
          continue
        fi
        __hkids="$__hkids$__k|$__kstart
"
      done
      # Live means "not proven gone": kill -0 also answers for a zombie, so ps stat
      # settles that, and a ps that cannot answer leaves the pid live.
      __holder_live() {
        local s; kill -0 "$1" 2>/dev/null || return 1
        s="$(ps -o stat= -p "$1" 2>/dev/null)" || return 0
        [ -n "$s" ] || return 1; [ "${s#Z}" = "$s" ]
      }
      # 0: the pid still holds this inbox; 1: observed, and it does not; 2: could
      # not observe (ps unreadable, or an undecidable line that could be it).
      __still_holder() {
        local out
        out="$("$SUTANDO_PY_BIN" "$__REPO_ROOT/src/watcher_identity.py" inbox-holders \
          --inbox "$TASKS_DIR_ABS" --exclude "$$" 2>&1)" || return 2
        printf '%s\n' "$out" | grep -q "^$1 " && return 0
        printf '%s\n' "$out" | grep -q '^undecided=' && return 2
        return 1
      }
      __abort_blind() {
        echo "watch-tasks-stream: pid $1 is still live but cannot be re-proven as the holder of $TASKS_DIR_ABS; not starting and not signaling it" >&2
        exit 3
      }
      # A signal goes only to a pid re-proven as the holder right before it: a dead
      # holder's pid can be recycled onto an unrelated process.
      __signaled=0
      __still_holder "$__hpid"; __sh=$?
      case "$__sh" in
        0) kill -TERM "$__hpid" 2>/dev/null || true; __signaled=1 ;;
        2) __holder_live "$__hpid" && __abort_blind "$__hpid" ;;
      esac
      for __try in $(seq 1 100); do
        __holder_live "$__hpid" || break
        # Asked again every 2 s: bash can drop a trapped TERM (see src/stop-child.sh).
        [ "$((__try % 20))" -ne 0 ] || { __still_holder "$__hpid" && kill -TERM "$__hpid" 2>/dev/null; } || true
        sleep 0.1
      done
      if __holder_live "$__hpid"; then
        __still_holder "$__hpid"; __sh=$?
        case "$__sh" in
          0) kill -KILL "$__hpid" 2>/dev/null || true; __signaled=1
             for _ in $(seq 1 30); do __holder_live "$__hpid" || break; sleep 0.1; done ;;
          2) __abort_blind "$__hpid" ;;
        esac
      fi
      if __holder_live "$__hpid"; then
        __still_holder "$__hpid"; __sh=$?
        case "$__sh" in
          0) echo "watch-tasks-stream: pid $__hpid did not exit; not starting" >&2; exit 3 ;;
          2) __abort_blind "$__hpid" ;;
        esac
      fi
      # The children were captured from the holder; only a holder this watcher
      # signaled can have left them behind, and only a pid whose start time still
      # matches its capture is that child rather than a process reusing its pid.
      if [ "$__signaled" = 1 ]; then
        while IFS='|' read -r __k __kstart; do
          [ -n "$__k" ] || continue
          [ "$(ps -o lstart= -p "$__k" 2>/dev/null | sed 's/^ *//; s/ *$//')" = "$__kstart" ] || continue
          kill -TERM "$__k" 2>/dev/null || true
        done <<< "$__hkids"
      fi
    done <<< "$__holders"
    ;;
esac
unset __try __my_kind __holders __hpid __hrole __hkids __k __kstart __hread __hsince __sh __signaled __htakeover __hgone
unset -f __holder_live __still_holder __abort_blind 2>/dev/null || true
# Optional task handlers run synchronously, inline -- see run_handler_now().
HANDLER_STATE_READY=""
WATCH_RUNTIME_DIR="$(mktemp -d "${TMPDIR:-/tmp}/sutando-task-watch.XXXXXX")"
mkfifo "$WATCH_RUNTIME_DIR/events"
FSWATCH_PID=""
CLEANING_UP=0
CLAIMS_DIR="$WORKSPACE_DIR/state/task-event-handler-claims"
# Per instance: this receipt says "MY optional handler declined this task", and
# a shared one makes another instance bypass its own handler. Owner: util_paths.
FALLBACKS_DIR="$("$SUTANDO_PY_BIN" "$__REPO_ROOT/src/util_paths.py" handler-fallbacks-dir "$WORKSPACE_DIR/state")" || {
  echo "watch-tasks-stream: could not resolve the fallback receipt dir" >&2
  exit 1
}
WATCHER_ID="$$-${RANDOM:-0}"

# Core only: a worker's own inbox is already the routing decision (#4502), so
# it never reads or watches this file. A skill declares the handler by writing
# it (e.g. worker-pool's register_worker()); this process fswatches it below
# and reloads CURRENT_HANDLER the moment it changes -- no restart needed.
HANDLER_CONFIG_PATH=""
HANDLER_CONFIG_DIR=""
CURRENT_HANDLER=""
if [ -z "${SUTANDO_INSTANCE_ID:-}" ]; then
  HANDLER_CONFIG_PATH="$("$SUTANDO_PY_BIN" "$__REPO_ROOT/src/util_paths.py" task-event-handler-config-path "$WORKSPACE_DIR/state")" || {
    echo "watch-tasks-stream: could not resolve the task-event-handler config path" >&2
    exit 1
  }
  HANDLER_CONFIG_PATH="$(sutando_native_path "$HANDLER_CONFIG_PATH")"  # no backslashes: dirname reads only /
  HANDLER_CONFIG_DIR="$(dirname "$HANDLER_CONFIG_PATH")"
  # fswatch names this directory by its physical path; handle_event compares to it.
  if [ -n "$HANDLER_CONFIG_PATH" ]; then
    mkdir -p "$HANDLER_CONFIG_DIR"
    HANDLER_CONFIG_DIR="$(canonical_tasks_dir "$HANDLER_CONFIG_DIR")" || {
      echo "watch-tasks-stream: could not canonicalize the task-event-handler config dir" >&2
      exit 1
    }
    HANDLER_CONFIG_PATH="$HANDLER_CONFIG_DIR/${HANDLER_CONFIG_PATH##*/}"
  fi
fi

# absent: no config on disk (the core takes every task). ready: parsed. broken: a
# config exists but could not be copied or parsed; nothing routes on it.
HANDLER_STATE="absent"
HELD_NAMES=""
ANSWERED_NAMES=""
HELD_RETRY_AT=0
# Tasks whose dead handler claim this watcher retired: their replay is the core's, held or not.
RETIRED_CLAIMS=""
DISPATCHED_IDS=""
DECISION_IDENTITY=""
# What generation_line (task-emit.sh) announces: the file this decision read, and whose it is.
DECISION_GENERATION=""
DECISION_GENERATION_NAME=""
ADMITTED_INBOX_NAMES=""
DECISION_INBOX_NAME=""
record_inbox_admission() {
  [ -n "$DECISION_INBOX_NAME" ] || return 0
  printf '%s' "$ADMITTED_INBOX_NAMES" | grep -qxF -- "$DECISION_INBOX_NAME" && return 0
  ADMITTED_INBOX_NAMES="$ADMITTED_INBOX_NAMES$DECISION_INBOX_NAME
"
}
# Called only where a task is actually admitted: announced to the core, or
# handed to the handler with the claim held. A decision that admits nothing
# records nothing.
record_admission() {
  record_inbox_admission
  [ -z "$DECISION_IDENTITY" ] || DISPATCHED_IDS="$DISPATCHED_IDS$DECISION_IDENTITY
"
}
# GNU first: on GNU, `stat -f` answers a different question and succeeds, so
# the result is validated as numeric rather than trusted by exit status.
file_mtime_s() {
  local m
  m="$(stat -c %Y -- "$1" 2>/dev/null || true)"
  case "$m" in ''|*[!0-9]*) m="$(stat -f %m -- "$1" 2>/dev/null || true)" ;; esac
  case "$m" in ''|*[!0-9]*) printf '' ;; *) printf '%s' "$m" ;; esac
}
# `ls -di` is one line on every POSIX ls; GNU `stat -f` prints a filesystem dump.
task_file_identity() {
  local inode sum
  inode="$(ls -di -- "$1" 2>/dev/null | awk 'NR==1 {print $1}')"
  sum="$(cksum < "$1" 2>/dev/null | awk 'NR==1 {print $1 "-" $2}')"
  printf '%s' "${inode}:${sum}"
}
# A held set replays at once on a task or config event; on any other watched
# event it replays at most this often. No timer exists.
HELD_RETRY_INTERVAL="${SUTANDO_HELD_RETRY_INTERVAL:-30}"
# A sentinel older than this is not racing its payload's write (see dispatch_task).
RESOLVE_RACE_WINDOW_S="${SUTANDO_RESOLVE_RACE_WINDOW_S:-10}"
# One read per routing decision: the bytes are copied once into a private
# snapshot and parsed from there; no cache, no compare, nothing to go stale.
read_handler_config_now() {
  local snap="$WATCH_RUNTIME_DIR/handler-config.snap" state="absent" handler=""
  if [ -n "$HANDLER_CONFIG_PATH" ]; then
    # A dangling or cyclic symlink is a config that exists and cannot be read.
    if [ ! -e "$HANDLER_CONFIG_PATH" ] && [ ! -L "$HANDLER_CONFIG_PATH" ]; then
      handler="$(task_event_handler "$snap.none")" || handler=""
    elif cat -- "$HANDLER_CONFIG_PATH" > "$snap" 2>/dev/null && handler="$(task_event_handler "$snap")"; then
      state="ready"
    else
      state="broken"
      handler=""
    fi
    rm -f "$snap"
  fi
  if [ "$state" = "broken" ] && [ "$HANDLER_STATE" != "broken" ]; then
    echo "watch-tasks-stream: task-event-handler config exists but cannot be read; holding every task until it can" >&2
  fi
  HANDLER_STATE="$state"
  CURRENT_HANDLER="$handler"
}
reload_current_handler() { read_handler_config_now; }
# Tasks decided while the config was broken; replayed at most once per event.
redispatch_held_tasks() {
  local held="$HELD_NAMES" fn
  [ -n "$held" ] || return 0
  # Mid-shutdown a held task stays held: the next lifetime's sweep takes it.
  [ -f "$STATE_DIR/shutdown.sentinel" ] && return 0
  HELD_NAMES=""
  HELD_RETRY_AT=$(( $(date +%s) + HELD_RETRY_INTERVAL ))
  while IFS= read -r fn; do
    [ -n "$fn" ] && [ -f "$TASKS_DIR/$fn" ] && dispatch_task "$TASKS_DIR/$fn"
  done <<< "$held"
}
# An elapsed deadline, checked after every event; a busy stream never resets it.
retry_held_tasks_if_due() {
  [ -n "$HELD_NAMES" ] || return 0
  [ "$(date +%s)" -ge "$HELD_RETRY_AT" ] || return 0
  redispatch_held_tasks
}
[ -n "$HANDLER_CONFIG_PATH" ] && reload_current_handler

# A pid alone can be recycled between a watcher's death and the next sweep;
# the start time beside it, read in one fixed locale, tells them apart.
proc_start() {
  LC_ALL=C ps -o lstart= -p "$1" 2>/dev/null | sed 's/^ *//;s/ *$//'
}

# A zombie answers kill -0 but will never act; ps reports it as Z.
proc_is_zombie() {
  case "$(LC_ALL=C ps -o stat= -p "$1" 2>/dev/null | sed 's/^ *//')" in Z*) return 0 ;; esac
  return 1
}

claim_is_live() {
  local claim="$1" owner_pid owner_start live_start
  [ -f "$claim" ] || return 1
  owner_pid="$(sed -n '1p' "$claim" 2>/dev/null)"
  case "$owner_pid" in
    ""|*[!0-9]*) return 1 ;;
  esac
  kill -0 "$owner_pid" 2>/dev/null || return 1
  proc_is_zombie "$owner_pid" && return 1
  owner_start="$(sed -n '5p' "$claim" 2>/dev/null)"
  [ -n "$owner_start" ] || return 0
  live_start="$(proc_start "$owner_pid")"
  if [ -z "$live_start" ]; then
    # Unknown is not dead: keep the claim (a strand is recoverable, a concurrent
    # handler is not) and say so; every later dispatch re-asks (reconcile_dead_claims).
    echo "watch-tasks-stream: cannot read the start time of pid $owner_pid holding $(basename "$claim"); keeping the claim until ps answers" >&2
    return 0
  fi
  [ "$owner_start" = "$live_start" ]
}

remove_claim() {
  local claim="$1"
  rm -f "$claim"
}

retire_stale_claim() {
  local claim="$1" retired
  claim_is_live "$claim" && return 1
  retired="$CLAIMS_DIR/.stale-$WATCHER_ID-$(basename "$claim")"
  if mv "$claim" "$retired" 2>/dev/null; then
    remove_claim "$retired"
    return 0
  fi
  return 1
}

acquire_task_claim() {
  local filename="$1" task_path="$2" disposition="${3:-fallback}" claim temporary attempts=0
  claim="$CLAIMS_DIR/$filename"
  temporary="$CLAIMS_DIR/.claim-$WATCHER_ID-$filename"
  local own_start
  own_start="$(proc_start "$$")"
  if [ -z "$own_start" ]; then
    # A claim without its owner's start time would read as pid-only forever.
    echo "watch-tasks-stream: cannot read my own start time (ps); not claiming $filename this pass" >&2
    return 2
  fi
  printf '%s\n%s\n%s\n%s\n%s\n' "$$" "$WATCHER_ID" "$task_path" "$disposition" "$own_start" > "$temporary"
  while [ "$attempts" -lt 3 ]; do
    # A hard link publishes the fully written claim atomically and fails if
    # another watcher already owns the destination; it never clobbers.
    if ln "$temporary" "$claim" 2>/dev/null; then
      rm -f "$temporary"
      return 0
    fi
    if claim_is_live "$claim"; then
      rm -f "$temporary"
      return 1
    fi
    retire_stale_claim "$claim" || true
    attempts=$((attempts + 1))
  done
  rm -f "$temporary"
  return 1
}

release_task_claim() {
  local filename="$1" claim retired owner_id
  claim="$CLAIMS_DIR/$filename"
  owner_id="$(sed -n '2p' "$claim" 2>/dev/null)"
  [ "$owner_id" = "$WATCHER_ID" ] || return 1
  # Same atomic move-away-then-delete shape as retire_stale_claim: no separate
  # scratch dir needed now that there's no async queue to house one in.
  retired="$CLAIMS_DIR/.settled-$WATCHER_ID-$filename"
  if mv "$claim" "$retired" 2>/dev/null; then
    remove_claim "$retired"
    return 0
  fi
  return 1
}

claim_is_ours() {
  local filename="$1" owner_id
  owner_id="$(sed -n '2p' "$CLAIMS_DIR/$filename" 2>/dev/null)"
  [ "$owner_id" = "$WATCHER_ID" ]
}

# 0 = must-handle, 1 = fallback, 2 = unknown.
# Only must-handle/fallback may reach the live-core branches.
claim_disposition() {
  local filename="$1"
  case "$(sed -n '4p' "$CLAIMS_DIR/$filename" 2>/dev/null)" in
    must-handle) return 0 ;;
    fallback) return 1 ;;
    *) return 2 ;;
  esac
}

# 0 = the task is settled (failure published, or a real answer already exists).
# 1 = NOT settled: another writer may own the destination, so nothing was touched.
# One place for "this delivery is over", so every terminal publication settles the
# record rather than each call site remembering to.
settle_worker_record() {
  record_worker_done "$1" done "$WORKSPACE_DIR" || true
}

publish_terminal_failure() {
  # $3 is the resolved payload: a sentinel entry's FAILED row must key on the
  # body the resolver named, never the sentinel a basename alone would resolve.
  local filename="$1" reason="$2" payload="${3:-$TASKS_DIR/$1}" result temporary rc
  result="$RESULTS_DIR/$filename"
  # The shared readiness contract, not -f/-s: an empty OR whitespace-only body
  # is the undeliverable placeholder state and must not suppress this failure.
  if handler_result_exists "$filename"; then
    settle_worker_record "$filename"
    return 0
  fi
  mkdir -p "$RESULTS_DIR"
  temporary="$(mktemp "$RESULTS_DIR/.$filename.XXXXXX.tmp")" || return 1
  chmod 600 "$temporary" 2>/dev/null || true
  printf '%s\n' "I $TERMINAL_REFUSAL_MARK this Team-tier task because the restricted runtime $reason. No unrestricted fallback was used." > "$temporary"
  # `ln` is the only write to the destination: it establishes ownership or fails.
  # Reading then mutating a path a provider can still claim has no safe ordering.
  if ln "$temporary" "$result" 2>/dev/null; then
    rc=0
    # The scheduler's FAILED: the task ends here, whatever a provider observed.
    ( "${SUTANDO_PY_BIN:-python3}" "$__SCRIPT_DIR/activity_bus.py" transition FAILED --task-file "$payload" --reason "$reason" >/dev/null 2>&1 & ) 2>/dev/null || true
  elif handler_result_exists "$filename"; then
    rc=0
  else
    echo "watch-tasks-stream: $filename holds an unready result this watcher does not own; leaving it and the claim unsettled rather than publishing a failure over a provider that may still be writing" >&2
    rc=1
  fi
  rm -f "$temporary"
  # A terminal publication settles the delivery, so the record must reach its
  # published stage or `residue` reads `completed` forever and nothing retires it.
  [ "$rc" -eq 0 ] && settle_worker_record "$filename"
  return "$rc"
}

# Only core makes a routing decision (should this task go to a bound worker);
# a worker's own inbox already IS that decision, made by whoever delivered the
# sentinel there (#4502). So a worker never probes a handler, regardless of
# CURRENT_HANDLER, and only core's branch ever calls this.
#
# Idempotent, so a handler declared later still works with no restart; only
# the claim bookkeeping remains -- handler runs are synchronous, no queue.
# Overlapping watchers preserve a live owner's claim. A dead owner's record is
# quarantined before any dispatch: a stale claim makes both notifiers drop the task.
# `hold`: a task freed mid-lifetime joins the held list (retried by the existing
# held-retry path, once), never a dispatch from inside a dispatch.
reconcile_dead_claims() {
  local claim task_path fn
  [ -d "$CLAIMS_DIR" ] || return 0
  # Retiring is a handler's business: the freed task is replayed through a handler,
  # and a watcher without one can only announce it, which a handler claim forbids.
  if [ -z "$CURRENT_HANDLER" ] || [ ! -x "$CURRENT_HANDLER" ]; then
    return 0
  fi
  shopt -s nullglob
  for claim in "$CLAIMS_DIR"/task-*.txt; do
    claim_is_live "$claim" && continue
    task_path="$(sed -n '3p' "$claim" 2>/dev/null)"
    retire_stale_claim "$claim" || continue
    fn="$(basename "$task_path")"
    RETIRED_CLAIMS="$RETIRED_CLAIMS$fn
"
    [ "${1:-}" = "hold" ] || continue
    [ -f "$TASKS_DIR/$fn" ] || continue
    dispatch_note "$fn" "held for an immediate retry: a dead watcher's claim on it was retired"
    hold_task "$fn" now
  done
  shopt -u nullglob
}

# A task decided later: held names are replayed by redispatch_held_tasks once the
# deadline passes ("now" makes the next event the deadline).
# One stderr line per dispatch decision, so a task neither announced nor run always names why.
dispatch_note() {
  echo "watch-tasks-stream: dispatch $1: $2" >&2
}
# Why a claim was not acquired: a live owner (named), or none (our own start unreadable, or a lost race).
claim_hold_reason() {
  local claim="$CLAIMS_DIR/$1" owner
  owner="$(sed -n '1p' "$claim" 2>/dev/null)"
  if [ -n "$owner" ] && claim_is_live "$claim"; then
    printf 'claimed by live watcher pid %s' "$owner"
  else
    printf 'claim not acquired (no live owner: own start time unreadable or a lost race)'
  fi
}

hold_task() {
  local fn="$1"
  printf '%s' "$HELD_NAMES" | grep -qxF -- "$fn" && return 0
  if [ "${2:-}" = "now" ]; then
    HELD_RETRY_AT=0
  elif [ -z "$HELD_NAMES" ]; then
    HELD_RETRY_AT=$(( $(date +%s) + HELD_RETRY_INTERVAL ))
  fi
  HELD_NAMES="$HELD_NAMES$fn
"
}

prepare_handler_state() {
  [ -z "$HANDLER_STATE_READY" ] || return 0
  mkdir -p "$CLAIMS_DIR" "$FALLBACKS_DIR"
  reconcile_dead_claims
  HANDLER_STATE_READY=1
}

# Dependency seam at each ownership transition (see the header): the hook runs
# synchronously with the transition's name, so a kill can land inside it.
transition() {
  [ -n "${SUTANDO_WATCHER_TRANSITION_HOOK:-}" ] || return 0
  # Backgrounded and waited on, so a signal interrupts the wait (bash defers
  # traps until a foreground child exits); cleanup ends it with the other children.
  "$SUTANDO_WATCHER_TRANSITION_HOOK" "$1" "$2" 2>/dev/null &
  wait "$!" 2>/dev/null || true
}

if [ -n "$CURRENT_HANDLER" ] && [ -x "$CURRENT_HANDLER" ]; then
  prepare_handler_state
fi

# Our own terminal-refusal wording, shared by the writer and the reader below so
# a reworded refusal cannot silently stop counting as one.
TERMINAL_REFUSAL_MARK="could not safely process"

handler_result_is_answer() {
  # An archive-only result (no live file) still belongs to the reap path, not
  # to this guard; unchanged from before this function's fix.
  local filename="$1" live="$RESULTS_DIR/$1" ready first
  [ -f "$live" ] || return 1
  [ -n "$SUTANDO_PY_BIN" ] || return 1
  # Once a live file exists, even a placeholder, the refusal-or-answer line
  # must come from find-ready's own READY path, never a hardcoded $live.
  ready="$("$SUTANDO_PY_BIN" "$__REPO_ROOT/src/delivery/task_dispatch.py" find-ready "$RESULTS_DIR" "$filename" 2>/dev/null)" || return 1
  # The FIRST line, anchored: an answer that merely mentions the phrase is an
  # answer, and mistaking it for a refusal re-runs work that already completed.
  IFS= read -r first < "$ready" || first=""
  case "$first" in "I $TERMINAL_REFUSAL_MARK"*) return 1 ;; esac
  return 0
}

handler_result_exists() {
  # Completion is delivery/task_dispatch's contract (every archive layout, walked past
  # empty placeholders to a READY body); a first-hit lookup here would re-decide it.
  local filename="$1"
  [ -n "$SUTANDO_PY_BIN" ] || return 1
  "$SUTANDO_PY_BIN" "$__REPO_ROOT/src/delivery/task_dispatch.py" has-result "$RESULTS_DIR" "$filename" 2>/dev/null
}

# Runs the real (non-probe) handler synchronously, inline: the rc is known
# the instant this returns, so no reap-loop can misjudge crashed-vs-finished.
#
# MUST_HANDLE's failure never falls back to the live core (rc 4 always
# outranks the stored disposition); ACCEPT's failure safely may.
SUTANDO_HANDLER_RUN_TIMEOUT="${SUTANDO_HANDLER_RUN_TIMEOUT:-10}"

run_handler_now() {
  local task_path="$1" disposition="${2:-fallback}" filename announce handler_rc verdict claim_settled
  local timeout_flag timed_out
  filename="$(basename "$task_path")"
  announce="$(task_announce "$task_path")"
  prepare_handler_state
  transition before-claim "$filename"
  acquire_task_claim "$filename" "$task_path" "$disposition"
  case $? in
    0) ;;
    # Not ours now: another watcher's live claim, or our own identity unreadable.
    # Either may clear with nobody to tell us, so the timer re-asks.
    *)
      dispatch_note "$filename" "held: $(claim_hold_reason "$filename"); retried in ${HELD_RETRY_INTERVAL}s"
      hold_task "$filename"; return 0 ;;
  esac
  record_admission
  activity_transition RUNNING "$task_path"
  timed_out=0
  # `pending` before the run so a result the live core sees always has
  # attribution beside it; an injected-but-broken writer fails the task
  # instead of racing the handler.
  if ! record_worker_done "$filename" pending "$WORKSPACE_DIR"; then
    echo "watch-tasks-stream: could not record ownership of $filename for ${SUTANDO_INSTANCE_ID:-}; not running its handler" >&2
    handler_rc=1
  else
    # Bounded (run_bounded) the same way resolve_inbox_entry bounds a resolver
    # in this same single-threaded dispatch loop. A genuinely hung handler was
    # never observed, but is no longer isolated in its own process either
    # now that this call is inline -- SUTANDO_HANDLER_RUN_TIMEOUT (10s,
    # ~250x the measured normal ~35-40ms cost) bounds it regardless.
    timeout_flag="$(mktemp -u "${TMPDIR:-/tmp}/sutando-handler-timeout.XXXXXX")"
    run_bounded "$SUTANDO_HANDLER_RUN_TIMEOUT" "$timeout_flag" -- \
      "$CURRENT_HANDLER" \
      --runtime "${SUTANDO_CORE_RUNTIME:-}" \
      --workspace "$WORKSPACE_DIR" \
      --task-file "$task_path" \
      --results-dir "$RESULTS_DIR" \
      --repo "$__REPO_ROOT" >/dev/null
    handler_rc=$?
    if [ -f "$timeout_flag" ]; then
      timed_out=1
      rm -f "$timeout_flag"
    fi
    transition after-handler "$filename"
    if [ "$handler_rc" -eq 0 ]; then
      record_worker_done "$filename" done "$WORKSPACE_DIR" || handler_rc=1
      transition after-done "$filename"
    fi
  fi
  [ "$handler_rc" -ne 0 ] || dispatch_note "$filename" "handled by the task handler (exit 0)"
  if [ "$handler_rc" -ne 0 ] && ! claim_is_ours "$filename"; then
    dispatch_note "$filename" "handler exit $handler_rc, and the claim is no longer this watcher's; its owner settles it"
  fi

  if [ "$handler_rc" -ne 0 ] && claim_is_ours "$filename"; then
    claim_settled=1
    # A watchdog timeout means WE gave up waiting -- the handler may still
    # be doing legitimate work (e.g. blocked on a real delivery lock), not
    # declining. Never safe to read that as "optional decline, hand to
    # core" regardless of the stored disposition: treat it the same
    # fail-closed way MUST_HANDLE's own rc 4 verdict is treated. Distinct
    # from the handler's own exit code, which this does not override.
    if [ "$timed_out" -eq 1 ] || [ "$handler_rc" -eq 4 ]; then
      verdict=0
    else
      claim_disposition "$filename"
      verdict=$?
    fi
    case $verdict in
      0)
        if [ "$timed_out" -eq 1 ]; then
          echo "watch-tasks-stream: handler timed out for $filename after ${SUTANDO_HANDLER_RUN_TIMEOUT}s (still running, not a decline); publishing safe terminal failure rather than assuming core may inherit it" >&2
          publish_terminal_failure "$filename" "timed out" "$task_path" || claim_settled=0
        elif [ ! -e "$task_path" ]; then
          # Moved out from under the handler (e.g. task-orphan-check archived it): its new owner answers, not us.
          echo "watch-tasks-stream: handler failed for $filename after its payload left $task_path; another owner took it, publishing nothing" >&2
          record_worker_done "$filename" abandon "$WORKSPACE_DIR" || true
        else
          echo "watch-tasks-stream: required Team handler failed for $filename (exit $handler_rc); publishing safe terminal failure" >&2
          # An unsettled publish leaves the claim held rather than clobbering a
          # destination this watcher does not own; cross-restart retry is separate.
          publish_terminal_failure "$filename" "failed" "$task_path" || claim_settled=0
        fi
        ;;
      1)
        printf '%s\n' "$task_path" > "$FALLBACKS_DIR/$filename"
        echo "watch-tasks-stream: optional task handler failed for $filename (exit $handler_rc); falling back to live core (possible at-least-once retry)" >&2
        record_worker_done "$filename" abandon "$WORKSPACE_DIR" || true  # the live core owns it now
        emit_fallback_task_file "$announce"
        ;;
      *)
        echo "watch-tasks-stream: claim for $filename has no recognised disposition; not publishing it to the live core" >&2
        ;;
    esac
    [ "$claim_settled" -eq 1 ] && { release_task_claim "$filename" || true; }
  elif [ "$handler_rc" -eq 0 ]; then
    release_task_claim "$filename" || true
  fi
}

# A name is read relative to the reader's own inbox: a body that resolution
# moved OUT of that inbox must be announced by its full path, not a bare name.

# Shared by dispatch_task's own emit and the queued-handler completion and
# shutdown-recovery paths, which only have the resolved path to work from.
task_announce() {
  local path="$1" dir
  dir="$(cd "$(dirname "$path")" 2>/dev/null && pwd -P)"
  if [ "$dir" = "$TASKS_DIR_ABS" ]; then
    basename "$path"
  else
    printf '%s\n' "$path"
  fi
}

# Order only (urgent > normal > low, mtime FIFO within a tier) -- every
# *.txt; dispatch_task's own checks still decide eligibility, unchanged.
# Empty output with files present is ambiguous (a real empty dir, or the
# helper failing silently) -- fall back to mtime-glob order rather than ever
# silently dropping the backlog; ordering degrades, dispatch never does.
priority_sorted_tasks() {
  local out rc=0 had_files=0 f
  out="$("$SUTANDO_PY_BIN" "$__REPO_ROOT/src/delivery/task_dispatch.py" sort-by-priority "$TASKS_DIR" \
    --resolve-inbox "$WORKSPACE_DIR" "$__REPO_ROOT/src/inbox-resolve.sh" \
    --resolution-cache "$PRIORITY_RESOLUTION_CACHE" 2>/dev/null)" || rc=$?
  if [ -n "$out" ]; then
    printf '%s\n' "$out"
    return 0
  fi
  shopt -s nullglob
  for f in "$TASKS_DIR"/*.txt; do
    had_files=1
    break
  done
  shopt -u nullglob
  [ "$had_files" -eq 1 ] || return 1
  echo "watch-tasks-stream: priority sort broken (rc=$rc); dispatching in mtime order" >&2
  shopt -s nullglob
  for f in "$TASKS_DIR"/*.txt; do
    basename "$f"
  done
  shopt -u nullglob
}

dispatch_task() {
  local task_path="$1" rc filename announce resolved attempt identity
  # Graceful-shutdown gate: every path in (sweep, replay, event, held retry)
  # holds new tasks while the sentinel is present; emitting one would orphan it.
  [ -f "$STATE_DIR/shutdown.sentinel" ] && return 0
  # Resolve before anything observes it: claim, handler and emit must all name
  # the body, never the sentinel that merely pointed at it.
  #
  # A sentinel can be visible to fswatch before its payload's own write is —
  # two separate files, no ordering guarantee between them — so one failed
  # resolve is retried briefly rather than treated as permanent. Same bounded
  # shape as acquire_task_claim's lock race, applied to filesystem visibility
  # instead of lock contention.
  # Only a fresh sentinel can be racing its payload, and only the resolver's
  # typed "no payload" verdict (rc 4) is about the entry rather than the run.
  local max_attempts=3 mtime now age=0
  mtime="$(file_mtime_s "$task_path")"
  now="$(date +%s)"
  [ -z "$mtime" ] || age=$((now - mtime))
  attempt=0
  while :; do
    rc=5
    if [ "$attempt" -eq 0 ] && [ -n "${PRIORITY_RESOLUTION_CACHE:-}" ] \
      && [ -f "$PRIORITY_RESOLUTION_CACHE/$(basename "$task_path")" ]; then
      resolved="$("$SUTANDO_PY_BIN" "$__REPO_ROOT/src/delivery/task_dispatch.py" \
        reuse-inbox-resolution "$PRIORITY_RESOLUTION_CACHE" "$task_path")"
      rc=$?
    fi
    if [ "$rc" -eq 5 ]; then
      resolved="$(resolve_inbox_entry "$task_path")"
      rc=$?
    fi
    [ "$rc" -eq 0 ] && break
    attempt=$((attempt + 1))
    if [ "$rc" -eq 4 ] && [ "$age" -gt "$RESOLVE_RACE_WINDOW_S" ]; then
      echo "watch-tasks-stream: $task_path names no payload and is ${age}s old, past the ${RESOLVE_RACE_WINDOW_S}s race window; not dispatching (1 attempt)" >&2
      return 0
    fi
    if [ "$attempt" -ge "$max_attempts" ]; then
      echo "watch-tasks-stream: resolve_inbox_entry did not resolve $task_path after $attempt attempts; not dispatching" >&2
      return 0
    fi
    sleep 0.2
  done
  announce="$(task_announce "$resolved")"
  task_path="$resolved"
  filename="$(basename "$task_path")"
  # A sentinel nothing retires is re-swept after every restart, and resolution
  # turns that from re-reading an empty file into RE-RUNNING the real task.
  if handler_result_is_answer "$filename"; then
    ANSWERED_NAMES="$ANSWERED_NAMES$(basename "$1")
"
    printf 'already answered, not dispatching again: %s\n' "$announce" >&2
    return 0
  fi
  # The core never routes or announces a task a worker's delivery committed (a worker's lane does so
  # before publishing it), unless this core's own handler claim on it, live or retired, is unfinished.
  if [ -z "${SUTANDO_INSTANCE_ID:-}" ] && [ -d "$WORKSPACE_DIR/deliveries" ] && [ ! -e "$CLAIMS_DIR/$filename" ] \
     && ! printf '%s' "$RETIRED_CLAIMS" | grep -qxF -- "$filename" \
     && "$SUTANDO_PY_BIN" "$__REPO_ROOT/src/delivery/task_dispatch.py" worker-committed "$WORKSPACE_DIR" "$filename" 2>/dev/null; then
    printf 'held by a worker, not routing it: %s\n' "$announce" >&2
    return 0
  fi
  [ -z "$RETIRED_CLAIMS" ] || RETIRED_CLAIMS="$(printf '%s' "$RETIRED_CLAIMS" | grep -vxF -- "$filename")
"
  # By announce, not filename: a resolved entry's activity row must key on
  # the real payload, never the sentinel that basename alone would resolve.
  queued_activity_row "$announce"
  # Only core makes a routing decision; a worker's own inbox already IS that
  # decision (#4502). CURRENT_HANDLER is never populated for a worker (see the
  # SUTANDO_INSTANCE_ID gate at its assignment above), so this is enforced
  # structurally too, not just by this early return.
  # One admission per file identity per watcher lifetime: a later event for the
  # same bytes in the same inode is not a new task; a replaced file is.
  # Read first, before the identity and before any handler sees the file: a file put under this name
  # after this line is not the one this decision is about, and the announcement says which one was.
  DECISION_GENERATION_NAME="$filename"
  DECISION_GENERATION="$(task_file_generation "$task_path")"
  identity="$filename|$(task_file_identity "$task_path")"
  # Without a checksum, inode plus mtime still names these bytes well enough to
  # dedupe a re-examination; no identity at all never dedupes (a duplicate is recoverable).
  case "$identity" in
    *"|"[0-9]*:[0-9]*-[0-9]*) ;;
    *)
      identity="$filename|$(ls -di -- "$task_path" 2>/dev/null | awk 'NR==1 {print $1}'):m$(file_mtime_s "$task_path")"
      case "$identity" in
        *"|"[0-9]*:m[0-9]*) echo "watch-tasks-stream: no usable checksum for $filename; deduping on inode and mtime" >&2 ;;
        *) echo "watch-tasks-stream: no usable file identity for $filename; dispatching without dedupe" >&2; identity="" ;;
      esac
      ;;
  esac
  # For a reader that runs only the announced generation: one this decision could not read, or one that
  # changed while the identity was being read, is not announced and not admitted. Held, so the same
  # watcher decides again on its next event; an identity recorded now would suppress that decision.
  if [ "${SUTANDO_ANNOUNCE_GENERATION:-}" = 1 ] \
     && { [ -z "$DECISION_GENERATION" ] || [ "$(task_file_generation "$task_path")" != "$DECISION_GENERATION" ]; }; then
    hold_task "$filename" now
    echo "watch-tasks-stream: holding $filename: its generation could not be read, or changed while it was being identified; decided again on the next event" >&2
    return 0
  fi
  DECISION_INBOX_NAME="$(basename "$1")"
  if [ -n "$identity" ] && [ -n "$DISPATCHED_IDS" ] && printf '%s' "$DISPATCHED_IDS" | grep -qxF -- "$identity"; then
    record_inbox_admission
    return 0
  fi
  # This decision is its own read: a fresh snapshot, parsed here, used here.
  [ -z "$HELD_NAMES" ] || HELD_NAMES="$(printf '%s' "$HELD_NAMES" | grep -vxF -- "$filename")
"
  # The owner's bare "switch account / model / core" gets its card in code, not from the core
  # (src/switch_card_intercept.py): the core missed it in words and cannot answer at its limit.
  # Anything it does not post, or any failure, falls through to the core unchanged.
  local card_verdict=""
  if [ -z "${SUTANDO_INSTANCE_ID:-}" ] && [ ! -e "$CLAIMS_DIR/$filename" ]; then
    card_verdict="$("$SUTANDO_PY_BIN" "$__REPO_ROOT/src/switch_card_intercept.py" "$task_path" \
          --workspace "$WORKSPACE_DIR" --results-dir "$RESULTS_DIR" --repo "$__REPO_ROOT")" || true
  elif [ ! -e "$CLAIMS_DIR/$filename" ]; then
    # A pool worker: only its own model card, so the owner can switch it while it is busy or limited.
    card_verdict="$("$SUTANDO_PY_BIN" "$__REPO_ROOT/src/switch_card_intercept.py" "$task_path" \
          --workspace "$WORKSPACE_DIR" --results-dir "$RESULTS_DIR" --repo "$__REPO_ROOT" --worker)" || true
  fi
  if [ "$card_verdict" = switch-card-answered ]; then
    DECISION_IDENTITY="$identity"
    dispatch_note "$filename" "the owner's switch request got its card in code; not announced"
    record_admission
    return 0
  fi
  if [ "$card_verdict" = switch-card-held ]; then
    # Recognised, its line not written: held, never announced or admitted; the held retry asks again.
    hold_task "$filename"
    dispatch_note "$filename" "a card line could not be written; held for the retry, not announced"
    return 0
  fi
  read_handler_config_now
  reconcile_dead_claims hold
  if [ -z "${SUTANDO_INSTANCE_ID:-}" ] && [ "$HANDLER_STATE" = "broken" ]; then
    hold_task "$filename"
    echo "watch-tasks-stream: holding $filename: the task-event-handler config exists but cannot be read" >&2
    return 0
  fi
  DECISION_IDENTITY="$identity"
  if [ -n "${SUTANDO_INSTANCE_ID:-}" ] || [ -z "$CURRENT_HANDLER" ] || [ ! -x "$CURRENT_HANDLER" ]; then
    # A handler claim means a handler's outcome is unknown; with no handler here
    # to replay it, the task is held (not announced) until one returns.
    if [ -z "${SUTANDO_INSTANCE_ID:-}" ] && [ -e "$CLAIMS_DIR/$filename" ]; then
      hold_task "$filename"
      echo "watch-tasks-stream: holding $filename: a handler's claim stands and no handler is available here" >&2
      return 0
    fi
    emit_dispatch_task_file "$announce" && record_admission
    return
  fi
  prepare_handler_state
  "$CURRENT_HANDLER" \
    --runtime "${SUTANDO_CORE_RUNTIME:-}" \
    --workspace "$WORKSPACE_DIR" \
    --task-file "$task_path" \
    --results-dir "$RESULTS_DIR" \
    --repo "$__REPO_ROOT" \
    --probe >/dev/null
  rc=$?
  # Every decision after the probe says which way it went: a task that is neither announced nor run is
  # otherwise invisible (one was, in a live core's inbox, with nothing on stderr).
  if [ "$rc" -eq 0 ]; then
    if [ -f "$FALLBACKS_DIR/$filename" ]; then
      dispatch_note "$filename" "probe rc=0: announced to the live core (an earlier run left a fallback receipt)"
      emit_dispatch_task_file "$announce" && record_admission
      return
    fi
    dispatch_note "$filename" "probe rc=0: running the task handler"
    run_handler_now "$task_path" "fallback"
  elif [ "$rc" -eq 4 ]; then
    # A required handler is a security boundary. Remove any legacy fallback
    # receipt and never make this task visible to the unrestricted live core.
    rm -f "$FALLBACKS_DIR/$filename"
    dispatch_note "$filename" "probe rc=4: running the required task handler"
    run_handler_now "$task_path" "must-handle"
  elif [ "$rc" -eq 3 ]; then
    dispatch_note "$filename" "probe rc=3: the handler declined it; announced to the live core"
    emit_dispatch_task_file "$announce" && record_admission
  else
    echo "watch-tasks-stream: optional task handler probe failed for $filename (exit $rc); falling back to live core" >&2
    emit_dispatch_task_file "$announce" && record_admission
  fi
}

# PID file for the Stop-hook cleanup path (see .claude/settings.json Stop
# hook). When a Claude Code session ends, the Stop hook reads this file and
# kills the watcher PID it points at, so the fswatch process doesn't outlive
# the session and turn into an orphan. The trap below removes the file on a
# clean exit; the Stop hook removes it after the kill on dirty exits.
#
# Derived from WORKSPACE_DIR like CLAIMS_DIR and FALLBACKS_DIR, never re-resolved:
# an argv tasks dir moves every other state path but left this one on the checkout.
STATE_DIR="$WORKSPACE_DIR/state"
mkdir -p "$STATE_DIR"
# Per instance: N watchers on one host each stamped the same file, so the
# readers tracked only the newest. Unset $SUTANDO_INSTANCE keeps the old name.
PID_FILE="$(sentinel_path_for "$STATE_DIR")"
# Stamped only once fswatch is confirmed up (below the launch): until then the
# file may still name a live standby that this watcher must not displace.
WATCHER_BEAT_PID=""
OWNER_WATCH_PID=""

# Clean up on exit:
# - rm PID file (so the next session's PID-gate check sees "absent" rather
#   than a stale entry that needs `kill -0` to disqualify).
# - kill every child (and grandchild) by pid, and the process group only when
#   this process leads it, so no fswatch outlives this watcher with no reader.
# - `trap '' TERM HUP INT` right before kill 0: this process IS a member of
#   its own process group, so `kill 0` re-delivers TERM/HUP/INT to itself —
#   while already inside a trap handler for one of those same signals. On
#   some bash/kernel combinations that self-delivery re-enters the trap
#   before `exit 0` runs, so the process never actually terminates on a
#   plain signal (only `kill -9` stops it). Ignoring the signals we're about
#   to re-send to ourselves closes that window; the process is exiting
#   either way so nothing downstream needs to observe them again.
#
# SIGTERM interrupts `wait` immediately, so run_handler_now() never resumes
# to settle its own claim. Nothing is decided here either: the handler may
# already have delivered, its delivery is idempotent, and the next watcher
# retires this dead pid's claim and re-sweeps tasks/ (prepare_handler_state).
settle_own_claims_on_shutdown() {
  local claim filename task_path
  [ -n "${CLAIMS_DIR:-}" ] && [ -d "$CLAIMS_DIR" ] || return
  shopt -s nullglob
  for claim in "$CLAIMS_DIR"/task-*.txt; do
    filename="$(basename "$claim")"
    [ "$(sed -n '2p' "$claim" 2>/dev/null)" = "$WATCHER_ID" ] || continue
    task_path="$(sed -n '3p' "$claim" 2>/dev/null)"
    echo "watch-tasks-stream: task handler in flight for $filename at shutdown; leaving ${task_path:-$filename} to the next watcher's sweep" >&2
  done
  shopt -u nullglob
}

cleanup() {
  [ "${CLEANING_UP:-0}" -eq 0 ] || return
  CLEANING_UP=1
  stop_read_timer
  # EXIT and signal traps share this function. Disarm EXIT before spawning
  # cleanup helpers so a subshell cannot recursively re-enter the trap.
  trap - EXIT
  trap '' TERM HUP INT
  release_start_lock
  # A duplicate watcher can overwrite the sentinel before the stale watcher
  # exits. Only the watcher named by the file may remove it; otherwise the live
  # watcher would look orphaned and recovery would spawn another duplicate.
  sentinel_release_if_owner "$PID_FILE" "$$"
  if [ -n "${FSWATCH_PID:-}" ]; then
    kill -TERM "$FSWATCH_PID" 2>/dev/null || true
  fi
  if [ -n "${WATCHER_BEAT_PID:-}" ]; then
    kill -TERM "$WATCHER_BEAT_PID" 2>/dev/null || true
  fi
  if [ -n "${OWNER_WATCH_PID:-}" ]; then
    pkill -TERM -P "$OWNER_WATCH_PID" 2>/dev/null || true
    kill -TERM "$OWNER_WATCH_PID" 2>/dev/null || true
  fi
  settle_own_claims_on_shutdown
  if [ -n "${WATCH_RUNTIME_DIR:-}" ]; then
    [ -z "${PRIORITY_RESOLUTION_CACHE:-}" ] || rm -rf "$PRIORITY_RESOLUTION_CACHE"
    rm -f "$WATCH_RUNTIME_DIR/events" "$WATCH_RUNTIME_DIR/catchup-mark" "$WATCH_RUNTIME_DIR/catchup-mark.cut"
    rmdir "$WATCH_RUNTIME_DIR" 2>/dev/null || true
  fi
  # A group this process does not lead is its launcher's (a wrapper shell waiting
  # to report this exit), so only a group leader signals the whole group.
  local _c _g
  for _c in $(pgrep -P $$ 2>/dev/null); do
    pkill -TERM -P "$_c" 2>/dev/null || true
    kill -TERM "$_c" 2>/dev/null || true
  done
  _g="$(ps -o pgid= -p $$ 2>/dev/null | tr -d ' ')"
  if [ "$_g" = "$$" ]; then
    kill -TERM 0 2>/dev/null || true
  fi
}
trap cleanup EXIT
# HUP/INT/TERM must explicitly exit after cleanup — a trap only overrides the
# signal's default disposition, it doesn't terminate the process on its own.
# Without the explicit `exit`, `kill <pid>` (plain SIGTERM) ran cleanup() and
# then let the fswatch read-loop resume, so the process never actually died
# (confirmed 2026-07-01: had to `kill -9` to stop stragglers that `kill`
# alone left running). `exit 0` here also re-fires the EXIT trap above, but
# cleanup() is idempotent (rm -f on an already-removed file, kill 0 on an
# already-terminating group are both safe no-ops).
trap 'cleanup; exit 0' HUP INT TERM

# A worker's finished deliveries leave its inbox before the sweep resolves each entry.
# The injected pool writer decides what is finished; a failure only costs a slower sweep.
archive_finished_deliveries() {
  local rc=0
  [ -n "${SUTANDO_INSTANCE_ID:-}" ] && [ -f "${SUTANDO_POOL_DELIVERY_SCRIPT:-}" ] || return 0
  run_bounded 120 -- "$SUTANDO_PY_BIN" "$SUTANDO_POOL_DELIVERY_SCRIPT" --workspace "$WORKSPACE_DIR" \
    --recipient "$SUTANDO_INSTANCE_ID" archive-finished >/dev/null || rc=$?
  [ "$rc" -eq 0 ] || echo "watch-tasks-stream: could not archive finished deliveries (rc $rc); sweeping every entry" >&2
}

# Initial sweep — surface any pre-existing tasks that arrived during a
# restart gap, in priority order. Install cleanup first so an immediately
# exiting fswatch cannot kill a just-started provider before its durable
# fallback receipt is emitted.
startup_sweep() {
  local fn
  archive_finished_deliveries
  reconcile_dead_claims
  PRIORITY_RESOLUTION_CACHE="$WATCH_RUNTIME_DIR/priority-resolution"
  mkdir -p "$PRIORITY_RESOLUTION_CACHE"
  while IFS= read -r fn; do
    dispatch_task "$TASKS_DIR/$fn"
  done < <(priority_sorted_tasks)
  rm -rf "$PRIORITY_RESOLUTION_CACHE"
  PRIORITY_RESOLUTION_CACHE=""
}
# Every CATCHUP_INTERVAL seconds, events or not, the inbox is listed for what the event
# stream never reported. The mark predates the startup sweep's listing; the dedupe absorbs the overlap.
CATCHUP_INTERVAL="${SUTANDO_WATCHER_CATCHUP_SECONDS:-30}"
case "$CATCHUP_INTERVAL" in ''|*[!0-9]*) CATCHUP_INTERVAL=30 ;; esac
CATCHUP_INTERVAL=$((10#$CATCHUP_INTERVAL))
[ "$CATCHUP_INTERVAL" -gt 0 ] || CATCHUP_INTERVAL=30
CATCHUP_MARK="$WATCH_RUNTIME_DIR/catchup-mark"
: > "$CATCHUP_MARK"
# Entries whose ctime (a rename keeps the mtime; ctime is reset) falls after the previous pass
# and before the last second meet one pass each. BSD and GNU -cnewer compare to the mark's mtime.
catchup_sweep() {
  local cut="$CATCHUP_MARK.cut" at stamp f
  at=$(( $(date +%s) - 1 ))
  stamp="$(date -r "$at" +%Y%m%d%H%M.%S 2>/dev/null)" || stamp="$(date -d "@$at" +%Y%m%d%H%M.%S 2>/dev/null)" || return 0
  touch -t "$stamp" "$cut" 2>/dev/null || return 0
  if [ ! "$cut" -nt "$CATCHUP_MARK" ]; then
    rm -f "$cut"
    return 0
  fi
  while IFS= read -r f; do
    [ -n "$f" ] && handle_event "$f"
  done < <(find "$TASKS_DIR_ABS" -maxdepth 1 -name '*.txt' -cnewer "$CATCHUP_MARK" ! -cnewer "$cut" 2>/dev/null | sort)
  redispatch_stranded
  mv -f "$cut" "$CATCHUP_MARK"
}
# Still in the inbox a pass later, never admitted by this watcher, neither held nor answered: dropped on the
# way for a reason nobody logged. Dispatched again each pass, so an unexplained drop heals within two passes.
redispatch_stranded() {
  local f fn
  [ ! -f "$STATE_DIR/shutdown.sentinel" ] || return 0
  while IFS= read -r f; do
    [ -n "$f" ] && [ -f "$f" ] || continue
    fn="$(basename "$f")"
    printf '%s' "$HELD_NAMES" | grep -qxF -- "$fn" && continue
    # Answered once is answered for good: each costs a resolver run, and a long-lived inbox holds many.
    printf '%s' "$ANSWERED_NAMES" | grep -qxF -- "$fn" && continue
    # Catch-up heals only entries never admitted; payload changes belong to the event path.
    printf '%s' "$ADMITTED_INBOX_NAMES" | grep -qxF -- "$fn" && continue
    if handler_result_is_answer "$fn"; then
      ANSWERED_NAMES="$ANSWERED_NAMES$fn
"
      continue
    fi
    dispatch_note "$fn" "re-dispatching: still in the inbox a catch-up pass later and never admitted by this watcher"
    handle_event "$f"
  done < <(find "$TASKS_DIR_ABS" -maxdepth 1 -name '*.txt' ! -cnewer "$CATCHUP_MARK" 2>/dev/null | sort)
}
# A session watcher sweeps only once the standby has stopped (below); any other
# role has no peer on its inbox and sweeps before it subscribes, as always.
if [ "$WATCHER_ROLE" != "session" ]; then
  startup_sweep
fi

# Stream subsequent events. -l 0.5 = 500ms latency batch (fswatch coalesces
# burst events). --event Created --event Renamed catches new file
# appearance whether it lands as a fresh write or a rename-into-place.
#
# TWO filters before emit:
#
# 1. Parent-dir match: the macOS FSEvents monitor (fswatch's default) is
#    recursive even without `-r`, so a rename from `tasks/X.txt` to
#    `tasks/archive/.../X.txt` fires events for BOTH the source AND the
#    destination — and the destination path is in a subdir we don't care
#    about. We only want events for files that landed AS A DIRECT CHILD
#    of $TASKS_DIR. `dirname "$path"` against the absolute watched dir
#    catches this. Caught 2026-05-03 #2: archives in tasks/archive/2026-05/
#    were re-firing TASK_FILE: <name> with a different path but the same
#    basename, making the agent re-process every just-archived task.
#
# 2. Existence check: fswatch fires Renamed events on BOTH ends of a
#    rename — including the source path AFTER the file has moved out.
#    `[ -f "$path" ]` filters those rename-OUT-of-watched-dir events.
#    Caught 2026-05-03 #1 (PR #572).
#
# Mode A fix (#1088): `|| exit 0` on printf — if the consumer pipe is
# dead, the first failed write exits immediately instead of silently
# buffering ~100 events into the kernel pipe buffer.
#
# HANDLER_CONFIG_DIR (core only) rides the SAME fswatch process as a second
# path -- not the file itself, which inotify/poll_monitor can't watch reliably before it exists.
fswatch_paths=("$TASKS_DIR")
if [ -n "$HANDLER_CONFIG_DIR" ]; then
  mkdir -p "$HANDLER_CONFIG_DIR"
  fswatch_paths+=("$HANDLER_CONFIG_DIR")
fi
# The watcher opens both ends of the FIFO itself and hands fswatch the write end: waiting for fswatch to open
# it would never end if fswatch died first. fd 3, the reader, is opened once and kept for life; no write end
# is kept, so fswatch's death still reads as EOF. 0: still up half a second later; 1: it was not.
FSWATCH_READER_OPEN=""
FSWATCH_STARTED_AT=0
open_event_reader() { exec 3< "$WATCH_RUNTIME_DIR/events"; }
launch_fswatch() {
  local args=(--event Created --event Renamed --event Updated "${fswatch_paths[@]}")
  if [ -z "$FSWATCH_READER_OPEN" ]; then
    exec 4<> "$WATCH_RUNTIME_DIR/events"  # read-write never waits, and lets the next open through
    if { open_event_reader; } 2>/dev/null; then
      FSWATCH_READER_OPEN=1
    else
      # Older Git for Windows: its FIFOs refuse this second open, and lose events after a writer has left.
      exec 4>&-
      FSWATCH_READER_OPEN=unnamed
    fi
  fi
  if [ "$FSWATCH_READER_OPEN" = unnamed ]; then
    exec 3< <(fswatch -l 0.5 "${args[@]}" 2>/dev/null 3<&-)  # an unnamed pipe, a new one per launch
    FSWATCH_PID=$!
  else
    exec 4> "$WATCH_RUNTIME_DIR/events"
    fswatch -l 0.5 "${args[@]}" >&4 2>/dev/null 3<&- 4>&- &
    FSWATCH_PID=$!
    exec 4>&-
  fi
  FSWATCH_STARTED_AT="$(date +%s)"
  local _
  for _ in 1 2 3 4 5; do
    kill -0 "$FSWATCH_PID" 2>/dev/null || return 1
    sleep 0.1
  done
  return 0
}
# A dead fswatch is relaunched with backoff; a run lasting FSWATCH_RESTART_STABLE_S resets
# the budget. 0: relaunched, or a failed relaunch the next EOF retries; 1: given up.
FSWATCH_RESTART_MAX="${SUTANDO_FSWATCH_RESTART_MAX:-5}"
FSWATCH_RESTART_STABLE_S="${SUTANDO_FSWATCH_RESTART_STABLE_S:-60}"
FSWATCH_RESTARTS=0
restart_fswatch() {
  local frc delay _s
  wait "$FSWATCH_PID" 2>/dev/null; frc=$?
  [ $(( $(date +%s) - FSWATCH_STARTED_AT )) -lt "$FSWATCH_RESTART_STABLE_S" ] || FSWATCH_RESTARTS=0
  if [ "$FSWATCH_RESTARTS" -ge "$FSWATCH_RESTART_MAX" ]; then
    echo "watch-tasks-stream: fswatch (pid $FSWATCH_PID) exited with status $frc and would not stay up through $FSWATCH_RESTARTS relaunches; giving up on $TASKS_DIR_ABS" >&2
    return 1
  fi
  FSWATCH_RESTARTS=$((FSWATCH_RESTARTS + 1))
  delay=$(( 1 << (FSWATCH_RESTARTS - 1) ))
  [ "$delay" -le 30 ] || delay=30
  echo "watch-tasks-stream: fswatch (pid $FSWATCH_PID) exited with status $frc; restarting it in ${delay}s (relaunch $FSWATCH_RESTARTS of $FSWATCH_RESTART_MAX)" >&2
  # Backgrounded and waited on, so a TERM during the backoff runs cleanup at
  # once (bash defers traps until a foreground child exits).
  sleep "$delay" & _s=$!
  wait "$_s" 2>/dev/null || true
  [ "${CLEANING_UP:-0}" -eq 0 ] || return 1
  if ! launch_fswatch; then
    echo "watch-tasks-stream: relaunched fswatch (pid $FSWATCH_PID) did not stay up" >&2
    return 0
  fi
  echo "watch-tasks-stream: fswatch relaunched as pid $FSWATCH_PID; sweeping $TASKS_DIR_ABS for what arrived meanwhile" >&2
  startup_sweep
  return 0
}
# Exit before the sentinel stamp: a watcher that cannot serve the inbox leaves
# whatever is serving it untouched.
if ! launch_fswatch; then
  echo "watch-tasks-stream: fswatch failed to start; no sentinel written and no standby touched" >&2
  exit 1
fi

# Shared by startup configuration replay and the live event loop.
handle_event() {
  local path="$1" parent
  case "$path" in
    "$HANDLER_CONFIG_PATH"|"$HANDLER_CONFIG_DIR")
      # Matches the file OR its bare dir -- poll_monitor reports the watched
      # DIRECTORY, not the file, on a rename-into-place (measured locally).
      # Reload only: the next task (already fswatched separately, on tasks/)
      # sees the new CURRENT_HANDLER in dispatch_task() and run_handler_now()
      # calls the real handler right there -- nothing queued, nothing to
      # drain on a bare config change. No more HANDLER_DONE case here either:
      # that signaled a background --handler-runner subprocess's completion,
      # which no longer exists now that the handler runs synchronously.
      reload_current_handler
      [ -n "$CURRENT_HANDLER" ] && [ -x "$CURRENT_HANDLER" ] && prepare_handler_state
      redispatch_held_tasks
      ;;
    *.txt)
      parent="$(dirname "$path")"
      if [ "$parent" = "$TASKS_DIR_ABS" ] && [ -f "$path" ]; then
        dispatch_task "$path"
        redispatch_held_tasks
      fi
      ;;
  esac
}

# Readiness is a real round-trip: a probe this watcher writes into its own inbox
# must come back through fswatch. Its name matches no admission pattern.
PRE_READY_EVENTS=""
if [ "$WATCHER_ROLE" = "session" ]; then
  READY_DEADLINE=$(( $(date +%s) + ${SUTANDO_WATCHER_READY_TIMEOUT:-10} ))
  probe_n=0
  : > "$TASKS_DIR/.ready-$$-$probe_n"
  ready=0
  while [ "$(date +%s)" -lt "$READY_DEADLINE" ]; do
    event="" rc=0
    IFS= read -r -t 1 event <&3 || rc=$?
    if ! join_event "$rc"; then
      kill -0 "$FSWATCH_PID" 2>/dev/null || break
      # A probe written before fswatch subscribed raises nothing: write a fresh one.
      probe_n=$((probe_n + 1))
      : > "$TASKS_DIR/.ready-$$-$probe_n"
      continue
    fi
    path="$event"
    case "$path" in
      */.ready-$$-*|.ready-$$-*) ready=1; break ;;
      *) PRE_READY_EVENTS="$PRE_READY_EVENTS$path
" ;;
    esac
  done
  rm -f "$TASKS_DIR"/.ready-$$-*
  if [ "$ready" -ne 1 ]; then
    echo "watch-tasks-stream: no event came back from the inbox within ${SUTANDO_WATCHER_READY_TIMEOUT:-10}s; no sentinel written and no standby touched" >&2
    exit 1
  fi
fi
# In place, never write-elsewhere-then-mv: mv preserves mtime, and
# sentinel_pid_wrote_file reads mtime as "when this watcher stamped".
if [ "$WATCHER_ROLE" = "standby" ] && sentinel_held_by_other_watcher "$PID_FILE" "$$" "$SUTANDO_PY_BIN"; then
  echo "watch-tasks-stream: standby not stamping $PID_FILE: it names live watcher pid $(cat "$PID_FILE" 2>/dev/null)" >&2
elif ! inbox_in_workspace "$TASKS_DIR_ABS" "$WORKSPACE_DIR" \
     && sentinel_held_by_other_inbox "$PID_FILE" "$$" "$TASKS_DIR_ABS" "$SUTANDO_PY_BIN"; then
  # A foreign inbox resolved to this workspace (an inherited SUTANDO_WORKSPACE_DIR): never unready its own watcher.
  echo "watch-tasks-stream: not stamping $PID_FILE: inbox $TASKS_DIR_ABS is outside $WORKSPACE_DIR and the sentinel names live watcher pid $(cat "$PID_FILE" 2>/dev/null)" >&2
else
  echo "$$" > "$PID_FILE" && sentinel_record_native "$PID_FILE" "$SUTANDO_PY_BIN"
fi
# The sentinel is what a waiting starter's scan will see: the lock's job is done.
release_start_lock
# The watcher beat, `state/watchers/<id>.alive` (docs/worker-pool-design.md). It is
# handed this pid and exits when it dies: SIGKILL and a crash run no cleanup trap.
# INJECTED, never located: a core helper may run a path it is handed but must not
# find an optional skill itself (docs/architecture-boundaries.md). Unset = no beat.
if [ -n "${SUTANDO_WATCHER_BEAT:-}" ] && [ -f "${SUTANDO_WATCHER_BEAT}" ]; then
  WATCHER_BEAT_WATCH=(--parent-pid "$$")
  if sutando_host_windows; then
    # The interpreter there is native: $$ is an MSYS pid it cannot ask about, and its OS
    # parent is a forked stub, never this shell. It watches this shell's Windows pid instead.
    __beat_winpid="$(cat "/proc/$$/winpid" 2>/dev/null)"
    [ -n "$__beat_winpid" ] && WATCHER_BEAT_WATCH=(--watch-pid "$__beat_winpid")
  fi
  "$SUTANDO_PY_BIN" "$SUTANDO_WATCHER_BEAT" --workspace "$WORKSPACE_DIR" \
      --kind watcher --id "${SUTANDO_INSTANCE_ID:-core}" "${WATCHER_BEAT_WATCH[@]}" >/dev/null 2>&1 &
  WATCHER_BEAT_PID=$!
fi
# A session watcher lives only as long as the core that owns it: a SIGKILLed core
# runs no Stop hook, and its orphan would hold the inbox until its next write.
# Without its own mark the check could not tell this watcher from a process that reused its pid.
WATCHER_MARK="$(process_mark "$WATCHER_PID")"
if [ -n "$WATCHER_OWNER_PID" ] && [ -n "$WATCHER_MARK" ]; then
  (
    # Also on disk: stderr's only reader was that core, so the line would otherwise be lost.
    say() {
      echo "watch-tasks-stream: $*" >&2
      { mkdir -p "$WORKSPACE_DIR/logs" && printf '%s watch-tasks-stream: %s (watcher pid %s)\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" "$WATCHER_PID" >> "$WORKSPACE_DIR/logs/watch-tasks-stream.log"; } 2>/dev/null
    }
    # The owner was the only reader of stderr: once it is gone a log write raises SIGPIPE.
    trap '' PIPE
    while sleep 3; do
      now="$(process_mark "$WATCHER_PID")"
      if [ "$now" != "$WATCHER_MARK" ]; then
        # Gone, ended or replaced; an empty answer about a pid that still exists is ps failing.
        [ -z "$now" ] && kill -0 "$WATCHER_PID" 2>/dev/null && continue
        exit 0
      fi
      if sutando_host_windows; then
        # One listing answers for the owner and for the tool call's shell. Either counts as gone only on two looks
        # in a row, each on a listing that still shows this watcher: a cut-short list proves nothing.
        rows="$(sutando_proc_rows)" || { last_look=""; continue; }
        read -r look owner_began shell_began <<< "$(printf '%s\n' "$rows" | sutando_owner_look_in \
          "$WATCHER_WINPID" "$WATCHER_OWNER_PID" "$WATCHER_TASK_SHELL" "${owner_began:-}" "${shell_began:-}")"
        case "$look" in
          owner|task) [ "$look" = "${last_look:-}" ] || { last_look="$look"; continue; } ;;
          *) last_look=""; continue ;;
        esac
        if [ "$look" = "task" ]; then
          say "the tool call that started this watcher (shell pid $WATCHER_TASK_SHELL) has ended; exiting so the next watcher can take the inbox"
          term_until_gone "$WATCHER_PID" "$WATCHER_MARK" 20 3 || say "the watcher did not exit after 20 TERMs; NOT stopped"
          exit 0
        fi
        stat=gone
      else
      read -r stat start <<< "$(ps -o stat=,lstart= -p "$WATCHER_OWNER_PID" 2>/dev/null)"
      [ "${stat#Z}" = "$stat" ] && [ "$start" = "$WATCHER_OWNER_START" ] && continue
      fi
      # An empty answer about a pid that still exists is ps failing, not the owner gone.
      [ -z "$stat" ] && kill -0 "$WATCHER_OWNER_PID" 2>/dev/null && continue
      say "the core that owns this watcher (pid $WATCHER_OWNER_PID) is gone; exiting"
      # A minute of asking, then it is left alone: --force-restart clears a holder that will not go.
      term_until_gone "$WATCHER_PID" "$WATCHER_MARK" 20 3 || say "the watcher did not exit after 20 TERMs; NOT stopped"
      exit 0
    done
  ) 3<&- > /dev/null &
  OWNER_WATCH_PID=$!
fi
# The standby is the supervisor's to stop (its session also hosts the supervisor,
# the only re-arm); sweep once it is gone, but never wait on it forever.
if [ "$WATCHER_ROLE" = "session" ]; then
  # Windows: noticing this watcher and stopping the notifier takes the supervisor up to about 20 s on a busy PC.
  STANDBY_WAIT=15; sutando_host_windows && STANDBY_WAIT=45
  STANDBY_WAIT="${SUTANDO_STANDBY_STOP_TIMEOUT:-$STANDBY_WAIT}"
  STANDBY_DEADLINE=$(( $(date +%s) + STANDBY_WAIT ))
  standby="unknown"
  while [ "$(date +%s)" -lt "$STANDBY_DEADLINE" ]; do
    standby="$("$SUTANDO_PY_BIN" "$__REPO_ROOT/src/watcher_identity.py" standby-present --inbox "$TASKS_DIR_ABS" 2>/dev/null)" || standby="unknown"
    standby="${standby%$'\r'}"
    [ "$standby" = "no" ] && break
    sleep 0.5
  done
  if [ "$standby" != "no" ]; then
    echo "watch-tasks-stream: standby watcher still present after ${STANDBY_WAIT}s; sweeping anyway" >&2
  fi
  # Buffered task events belong to the sorted backlog, not arrival-order replay.
  # Preserve config events; dispatch still reads the config at each decision.
  while IFS= read -r path; do
    [ -n "$path" ] || continue
    case "$path" in
      "$HANDLER_CONFIG_PATH"|"$HANDLER_CONFIG_DIR") handle_event "$path" ;;
    esac
  done <<< "$PRE_READY_EVENTS"
  startup_sweep
fi
# While anything is held the read is timed, so a quiet inbox still reaches the held
# retry. bash 3.2 returns 1 for a timeout as for EOF: only a dead writer means EOF.
held_read_timeout() {
  local left
  [ -n "$HELD_NAMES" ] || { echo 0; return; }
  left=$(( HELD_RETRY_AT - $(date +%s) ))
  [ "$left" -gt 0 ] && echo "$left" || echo 1
}
CATCHUP_NEXT=$(( SECONDS + CATCHUP_INTERVAL ))
# fd 3 is the one reader: a second open of the FIFO would race it for bytes.
while :; do
  # A due deadline is served BEFORE the read, so `-t` is never 0 and the held
  # set and deadline are current when the timeout is computed.
  retry_held_tasks_if_due
  if [ "$SECONDS" -ge "$CATCHUP_NEXT" ]; then
    catchup_sweep
    CATCHUP_NEXT=$(( SECONDS + CATCHUP_INTERVAL ))
  fi
  t="$(held_read_timeout)"
  catchup_left=$(( CATCHUP_NEXT - SECONDS ))
  [ "$catchup_left" -gt 0 ] || catchup_left=1
  if [ "$t" -eq 0 ] || [ "$t" -gt "$catchup_left" ]; then
    t="$catchup_left"
  fi
  # Read here, not in read_event: a signal's cleanup that outlasts a read in a function crashes bash 5.
  event=""
  IFS= read -r -t "$t" event <&3; rc=$?
  join_event "$rc"
  path="$event"
  # bash 3.2's `read -t` alarm can cut a TERM trap's cleanup short and resume here.
  [ "${CLEANING_UP:-0}" -eq 0 ] || { CLEANING_UP=0; cleanup; exit 0; }
  if [ "$rc" -eq 0 ]; then
    handle_event "$path"
  elif [ "$rc" -gt 128 ]; then
    :   # the timeout: nothing arrived; the loop head serves the deadline
  elif kill -0 "$FSWATCH_PID" 2>/dev/null && ! proc_is_zombie "$FSWATCH_PID"; then
    :   # a live writer: bash 3.2's timeout
  else
    # EOF: fswatch is gone. Relaunch it (restart_fswatch); only when it will not
    # stay up does this loop end, and then the watcher says so and exits 1.
    EVENT_CUT=""        # the rest of its last line is never coming
    restart_fswatch || { FSWATCH_LOST=1; break; }
  fi
done
if [ "${FSWATCH_LOST:-}" = 1 ]; then
  echo "watch-tasks-stream: leaving $TASKS_DIR_ABS unwatched: fswatch could not be kept running" >&2
  exit 1
fi
