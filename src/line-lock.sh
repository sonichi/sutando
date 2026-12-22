#!/usr/bin/env bash
# Sourced: one automated line at a time per session, from its first byte to its Enter. A person takes the
# keyboard under the same lock (src/pane_typist.py), so control never changes hands inside a line.

# hold_line <python> <socket> <session> <seconds>: 0 holding the lock on fd 9, else not.
hold_line() {
  local keys session="${3#=}"
  keys="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/tmux_pane_keys.py"
  # The name is tmux_pane_keys.line_lock_path's.
  { exec 9>>"$2.line-${session//\//_}.lock"; } 2>/dev/null || return 1
  "$1" "$keys" line-lock "$2" 9 "$4" && return 0
  exec 9>&-
  return 1
}

# A no-op when none is held.
drop_line() { exec 9>&-; }
