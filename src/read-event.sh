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
  return "$rc"
}
