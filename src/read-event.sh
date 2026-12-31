# shellcheck shell=bash
# Read lines with a time limit: the watcher's announcements in a notifier, and fswatch's paths in the watcher. From bash 4 on a `read -t` that times out in the
# middle of a line hands over the part it has read; thrown away, that task would never be announced again.

EVENT_CUT=""
# read_event <seconds>: the next whole line in $event, empty when the status is not 0. The start of a cut line waits for
# the next call; bash 3.2 does not hand it over, so there it is lost.
read_event() {
  local rc=0
  event=""
  IFS= read -r -t "$1" event || rc=$?
  join_event "$rc"
}

# join_event <status of a timed read into $event>: the rest of read_event, for a loop that reads by itself.
join_event() {
  event="$EVENT_CUT$event"
  EVENT_CUT=""
  [ "$1" -eq 0 ] || { EVENT_CUT="$event"; event=""; }
  [ "$1" -ne 0 ] || [ -z "${ANNOUNCED_LOG:-}" ] || printf '%s\n' "$event" >> "$ANNOUNCED_LOG.read"
  return "$1"
}

# First thing in a cleanup: the timed read that the signal interrupted still has its alarm set, and going off in there it can
# cut the cleanup short or crash bash. Another timed read clears it; ignoring ALRM helps only bash 3.2.
stop_read_timer() {
  IFS= read -r -t 1 _ < /dev/null || true
}

# queue_lost_announcements: for the caller's time-outs. An announcement in ANNOUNCED_LOG that never came is queued, once.
# From the second time-out on, so that one on its way is not lost; and not while the core may be on it, or a draft stands.
ANNOUNCED_DUE=0
LOST_WAITING="" LOST_LOOKS=0 LOST_LOOKED=0
LOST_DRAFT="a draft is on the screen" LOST_WINDOW="a question or a menu is on the screen"
queue_lost_announcements() {
  local due="$ANNOUNCED_DUE" lost line name why wait screen="" asked="" told="" waiting=0
  [ -s "${ANNOUNCED_LOG:-}" ] || return 0
  ANNOUNCED_DUE="$(( $(wc -l < "$ANNOUNCED_LOG") ))"
  [ "$due" -gt 0 ] || return 0
  # A look starts several processes, and a notifier may time out every second: after four in vain only one look every
  # RETRY_INTERVAL, unless something new was announced. A notifier that has no RETRY_INTERVAL is slow enough.
  [ "$due" -eq "$ANNOUNCED_DUE" ] || LOST_LOOKS=0
  [ "$LOST_LOOKS" -lt 4 ] || [ "$((SECONDS - LOST_LOOKED))" -ge "${RETRY_INTERVAL:-0}" ] || return 0
  LOST_LOOKED="$SECONDS"
  lost="$(awk -v due="$due" 'FILENAME == ARGV[1] { got[$0]++; next } FNR <= due && got[$0]-- <= 0' \
    "$ANNOUNCED_LOG.read" "$ANNOUNCED_LOG" 2>/dev/null)" || return 0
  [ -n "$lost" ] || { LOST_WAITING="" LOST_LOOKS=0; return 0; }
  while IFS= read -r line; do
    name="${line#TASK_FILE: }"
    why=""
    if [ ! -e "$TASKS_DIR/${name##*/}" ]; then
      why="it is no longer in this inbox"
    elif [ -e "$queue_dir/${name##*/}" ]; then
      why="it is in the queue already"
    else
      # The screen is asked once a look for all lines, and before what starts a process for each of them.
      [ -n "$asked" ] || { asked=1; screen="$(screen_holds_lost_line)" || screen=""; }
      wait="$screen"
      if [ -z "$wait" ] && has_result "${name##*/}"; then
        why="it is answered"
      elif [ -n "$wait" ] || wait="$(core_has_lost_task "$name")"; then
        waiting=1
        if [ -z "$told" ] && { [ "$wait" = "$LOST_DRAFT" ] || [ "$wait" = "$LOST_WINDOW" ]; } && declare -F lost_line_meets_draft >/dev/null; then
          told=1      # one a look: the count behind the owner's notice is kept for a single task
          [ "$wait" = "$LOST_DRAFT" ] && BLOCKED_BY=text || BLOCKED_BY=window
          lost_line_meets_draft "${name##*/}"
        fi
        case $'\n'"$LOST_WAITING" in *$'\n'"$name $wait"$'\n'*) continue ;; esac
        LOST_WAITING="$LOST_WAITING$name $wait"$'\n'
        log_notifier "$name was announced, but the line never arrived; it waits: $wait"
        continue
      else
        enqueue_announced_task "$name"
        [ -e "$queue_dir/${name##*/}" ] || why="somebody else has it, or its name could not be checked"
      fi
    fi
    printf '%s\n' "$line" >> "$ANNOUNCED_LOG.read"
    LOST_WAITING="$(printf '%s' "$LOST_WAITING" | awk -v name="$name " 'index($0, name) != 1'; echo .)"
    LOST_WAITING="${LOST_WAITING%.}"
    log_notifier "$name was announced, but the line never arrived; ${why:+not queued: }${why:-queued now}"
  done <<< "$lost"
  LOST_LOOKS=$(( waiting ? LOST_LOOKS + 1 : 0 ))
}

# Status 1 unless the core has the task already, with no answer yet: it handed the task to a background agent, or its
# session worked on it lately. The Stop hook (src/check-pending-tasks.sh) passes a task over for the same two signs.
core_has_lost_task() {
  local id="${1##*/}" file="$1" rc=0
  case "$file" in [A-Za-z]:[\\/]*) id="${id##*\\}" ;; esac
  id="${id%.txt}"
  case "$file" in /*|[A-Za-z]:[\\/]*) ;; *) file="$TASKS_DIR/$file" ;; esac
  "$NOTIFIER_PY" "$REPO/src/task_delegation.py" holder "$id" --task-file "$file" --workspace "$WORKSPACE_DIR" >/dev/null 2>&1 || rc=$?
  if [ "$rc" -eq 0 ] || [ "$rc" -eq 3 ]; then
    echo "a background agent has it"
  elif "$NOTIFIER_PY" "$REPO/src/activity_bus.py" in-progress "$id" --workspace "$WORKSPACE_DIR" >/dev/null 2>&1; then
    echo "the core is working on it"
  else
    return 1
  fi
}

# Status 1 when the screen shows neither a running turn nor text that a person typed. A grey suggestion is not typed,
# automation's leftover is cleared by the queue, and a person can type under a limit too, but not into its numbered menu.
screen_holds_lost_line() {
  local pane verdict text
  pane="$(core_screen)" || pane=""
  [ -n "${pane//[[:space:]]/}" ] && verdict="$(ask_pane_gate classify --json --probe)" && [ -n "$verdict" ] \
    || { echo "the core's screen can't be read"; return 0; }
  text="$(printf '%s\n' "$pane" | "$NOTIFIER_PY" "$PANE_GATE_PY" composer-text --runtime "$CORE_RUNTIME" 2>/dev/null)" || text=""
  case "$verdict" in
    *'"reason": "working"'*) echo "a turn is running"; return 0 ;;
    *'"state": "pending"'*|*'"state": "idle-ready"'*) ;;      # a draft whose first row is empty reads as idle
    *'"state": "abnormal"'*|*'"reason": "usage-limit"'*|*'"reason": "session-limit"'*)
      case "$text" in [0-9]". "*) return 1 ;; esac ;;
    *) return 1 ;;
  esac
  [ -n "$text" ] && ! ask_pane_gate leftover >/dev/null || return 1
  # What reads like typed text outside the input box is a dialog's row.
  printf '%s\n' "$pane" | "$NOTIFIER_PY" "$PANE_GATE_PY" in-box --runtime "$CORE_RUNTIME" && echo "$LOST_DRAFT" || echo "$LOST_WINDOW"
}

ask_pane_gate() {
  printf '%s\n' "$pane" | "$NOTIFIER_PY" "$PANE_GATE_PY" "$@" --runtime "$CORE_RUNTIME" --workspace "$WORKSPACE_DIR" \
    --socket "$TMUX_SOCKET" --session "$SESSION" 2>/dev/null
}
