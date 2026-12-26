# shellcheck shell=bash
# Read the watcher's announcements, a line at a time, with a time limit, and lose none of them.
#
# From bash 4 on, a `read -t` whose time runs out in the middle of a line hands over the part it has read. The next read
# then gets only the rest, and the announcement is gone: nobody announces it again.

EVENT_CUT=""
# read_event <seconds>: the next whole line, in $event; $event is empty when the status is not 0. The start of a line that
# was cut waits for the next call. bash 3.2 does not hand it over, so there it is lost as before.
read_event() {
  local rc=0
  event=""
  IFS= read -r -t "$1" event || rc=$?
  event="$EVENT_CUT$event"
  EVENT_CUT=""
  [ "$rc" -eq 0 ] || { EVENT_CUT="$event"; event=""; }
  [ "$rc" -ne 0 ] || [ -z "${ANNOUNCED_LOG:-}" ] || printf '%s\n' "$event" >> "$ANNOUNCED_LOG.read"
  return "$rc"
}

# queue_lost_announcements: for the caller's time-outs. An announcement in ANNOUNCED_LOG that never came is queued, once.
# From the second time-out on, so that one on its way is not lost; and not while the core may be on it, or a draft stands.
ANNOUNCED_DUE=0
LOST_WAITING=""
queue_lost_announcements() {
  local due="$ANNOUNCED_DUE" lost line name why
  [ -s "${ANNOUNCED_LOG:-}" ] || return 0
  ANNOUNCED_DUE="$(( $(wc -l < "$ANNOUNCED_LOG") ))"
  [ "$due" -gt 0 ] || return 0
  lost="$(awk -v due="$due" 'FILENAME == ARGV[1] { got[$0]++; next } FNR <= due && got[$0]-- <= 0' \
    "$ANNOUNCED_LOG.read" "$ANNOUNCED_LOG" 2>/dev/null)" || return 0
  [ -n "$lost" ] || return 0
  while IFS= read -r line; do
    name="${line#TASK_FILE: }"
    if [ ! -e "$TASKS_DIR/${name##*/}" ]; then
      why="it is no longer in this inbox"
    elif [ -e "$queue_dir/${name##*/}" ]; then
      why="it is in the queue already"
    elif has_result "${name##*/}"; then
      why="it is answered"
    elif why="$(lost_task_waits_for "$name")"; then
      case "$LOST_WAITING" in *"|$name $why|"*) continue ;; esac
      LOST_WAITING="$LOST_WAITING|$name $why|"
      log_notifier "$name was announced, but the line never arrived; it waits: $why"
      continue
    else
      enqueue_announced_task "$name"
      why="somebody else has it, or its name could not be checked"
      [ ! -e "$queue_dir/${name##*/}" ] || why=""
    fi
    printf '%s\n' "$line" >> "$ANNOUNCED_LOG.read"
    log_notifier "$name was announced, but the line never arrived; ${why:+not queued: }${why:-queued now}"
  done <<< "$lost"
}

# Why a lost line has to wait; status 1 when it has not to. The two questions about the task are those the Stop hook asks
# (src/check-pending-tasks.sh): did the core hand it to a background agent, or is the session itself on it?
lost_task_waits_for() {
  local id="${1##*/}" file="$1" rc=0
  id="${id%.txt}"
  case "$file" in /*) ;; *) file="$TASKS_DIR/$file" ;; esac
  "$NOTIFIER_PY" "$REPO/src/task_delegation.py" holder "$id" --task-file "$file" --workspace "$WORKSPACE_DIR" >/dev/null 2>&1 || rc=$?
  if [ "$rc" -eq 0 ] || [ "$rc" -eq 3 ]; then
    echo "a background agent has it"
  elif "$NOTIFIER_PY" "$REPO/src/activity_bus.py" in-progress "$id" --workspace "$WORKSPACE_DIR" >/dev/null 2>&1; then
    echo "the core is working on it"
  else
    screen_holds_lost_line
  fi
}

# Status 1 when the screen shows neither a running turn nor text that a person typed. A grey suggestion is not typed,
# automation's leftover is cleared by the queue, and a person can type under a limit too, but not into its numbered menu.
screen_holds_lost_line() {
  local pane verdict text
  pane="$(core_screen)" || pane=""
  verdict="$(ask_pane_gate classify --json --probe)" || verdict=""
  [ -n "$verdict" ] && [ -n "${pane//[[:space:]]/}" ] || { echo "the core's screen can't be read"; return 0; }
  text="$(printf '%s\n' "$pane" | "$NOTIFIER_PY" "$PANE_GATE_PY" composer-text --runtime "$CORE_RUNTIME" 2>/dev/null)" || text=""
  case "$verdict" in
    *'"reason": "working"'*) echo "a turn is running"; return 0 ;;
    *'"state": "pending"'*) ;;
    *'"state": "abnormal"'*|*'"reason": "usage-limit"'*|*'"reason": "session-limit"'*)
      case "$text" in [0-9]". "*) return 1 ;; esac ;;
    *) return 1 ;;
  esac
  [ -n "$text" ] && ! ask_pane_gate leftover >/dev/null || return 1
  echo "a draft is on the screen"
}

ask_pane_gate() {
  printf '%s\n' "$pane" | "$NOTIFIER_PY" "$PANE_GATE_PY" "$@" --runtime "$CORE_RUNTIME" --workspace "$WORKSPACE_DIR" \
    --socket "$TMUX_SOCKET" --session "$SESSION" 2>/dev/null
}
