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

# queue_lost_announcements: for the caller's time-outs. The lines the watcher wrote into ANNOUNCED_LOG that never came
# through `read_event` go to `enqueue_announced_task`, each once; it refuses what is queued, claimed or answered. A line is
# looked for only from the second time-out after it was written, so one that is on its way is not taken for lost.
#
# Nothing else is looked at: what to announce, and to whom, stays the watcher's decision. Two things can have changed since
# then. The task may have left this inbox, taken back or accepted. And a core that is working may have found it itself, so
# nothing is queued until `core_is_idle`; by then the answer is there.
ANNOUNCED_DUE=0
queue_lost_announcements() {
  local due="$ANNOUNCED_DUE" lost line name
  [ -s "${ANNOUNCED_LOG:-}" ] || return 0
  ANNOUNCED_DUE="$(( $(wc -l < "$ANNOUNCED_LOG") ))"
  [ "$due" -gt 0 ] || return 0
  lost="$(awk -v due="$due" 'FILENAME == ARGV[1] { got[$0]++; next } FNR <= due && got[$0]-- <= 0' \
    "$ANNOUNCED_LOG.read" "$ANNOUNCED_LOG" 2>/dev/null)" || return 0
  [ -n "$lost" ] && core_is_idle || return 0
  printf '%s\n' "$lost" >> "$ANNOUNCED_LOG.read"
  while IFS= read -r line; do
    name="${line#TASK_FILE: }"
    [ -e "$TASKS_DIR/${name##*/}" ] || continue
    log_notifier "queueing $name: the watcher announced it, but the line never arrived"
    enqueue_announced_task "$name"
  done <<< "$lost"
}
