#!/usr/bin/env bash
# Sourced: one automated line at a time per session, from its first byte to its Enter. A person takes the
# keyboard under the same lock (src/pane_typist.py), so control never changes hands inside a line.

# turn_unsettled <socket> <session>: 1 only when the pane carries no mark of a person's turn (the usual case,
# asked without starting Python); 0 when it does or tmux did not say.
turn_unsettled() {
  local mark
  mark="$(tmux -S "$1" show-options -pqv -t "=${2#=}:" @sutando_typist 2>/dev/null)" || return 0
  [ -n "$mark" ]
}

# hold_line <python> <socket> <session> <seconds>: 0 holding the lock on fd 9, else not: 75 when text a
# person left unsent is still in the way. LINE_NOTE says what was done about such text, if anything.
hold_line() {
  local keys rc=0 session="${3#=}"
  LINE_NOTE=""
  keys="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/tmux_pane_keys.py"
  # The name is tmux_pane_keys.line_lock_path's.
  { exec 9>>"$2.line-${session//\//_}.lock"; } 2>/dev/null || return 1
  if "$1" "$keys" line-lock "$2" 9 "$4"; then
    turn_unsettled "$2" "$session" || return 0
    LINE_NOTE="$("$1" "$keys" settle-line "$2" "=$session:" 2>/dev/null)" || rc=$?
    [ "$rc" -eq 0 ] && return 0
  fi
  exec 9>&-
  [ "$rc" -eq 75 ] || rc=1
  return "$rc"
}

# A no-op when none is held.
drop_line() { exec 9>&-; }
