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

# lost_announcements: the lines the watcher wrote into ANNOUNCED_LOG that never came through `read_event`, each once.
# For the caller's time-outs. A line is looked for only from the second time-out after it was written, so one that is on
# its way is not taken for lost. Nothing else is looked at: what to announce, and to whom, stays the watcher's decision.
ANNOUNCED_DUE=0
LOST_ANNOUNCEMENTS=""
lost_announcements() {
  local all
  LOST_ANNOUNCEMENTS=""
  [ -s "${ANNOUNCED_LOG:-}" ] || return 0
  all="$(wc -l < "$ANNOUNCED_LOG")" || return 0
  [ "$ANNOUNCED_DUE" -eq 0 ] || LOST_ANNOUNCEMENTS="$(
    awk -v due="$ANNOUNCED_DUE" 'FILENAME == ARGV[1] { got[$0]++; next } FNR <= due && got[$0]-- <= 0' \
      "$ANNOUNCED_LOG.read" "$ANNOUNCED_LOG" 2>/dev/null)" || LOST_ANNOUNCEMENTS=""
  ANNOUNCED_DUE=$(( all ))
  [ -z "$LOST_ANNOUNCEMENTS" ] || printf '%s\n' "$LOST_ANNOUNCEMENTS" >> "$ANNOUNCED_LOG.read"
}

# queue_lost_announcements: `enqueue_announced_task` for each of them, which refuses what is queued, claimed or answered.
queue_lost_announcements() {
  local line
  lost_announcements
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    log_notifier "queueing ${line#TASK_FILE: }: the watcher announced it, but the line never arrived"
    enqueue_announced_task "${line#TASK_FILE: }"
  done <<< "$LOST_ANNOUNCEMENTS"
}
