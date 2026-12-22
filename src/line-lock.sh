#!/usr/bin/env bash
# Sourced: one automated line at a time per session, from its first byte to its Enter. A person takes the
# keyboard under the same lock (src/pane_typist.py), so control never changes hands inside a line.

# hold_line <python> <socket> <session> <seconds>: 0 holding the lock on fd 9, else not.
hold_line() {
  local keys path
  keys="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/tmux_pane_keys.py"
  path="$("$1" "$keys" line-lock-path "$2" "$3")" && [ -n "$path" ] || return 1
  { exec 9>>"$path"; } 2>/dev/null || return 1
  "$1" "$keys" line-lock "$2" 9 "$4" && { LINE_HELD=1; return 0; }
  exec 9>&-
  return 1
}

# drop_line <python>: a no-op when none is held. Unlocks before closing: a child that outlives the line may still have the descriptor.
drop_line() {
  [ -n "${LINE_HELD:-}" ] || return 0
  LINE_HELD=""
  { "$1" -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_UN)'; } 2>/dev/null || true
  exec 9>&-
}
