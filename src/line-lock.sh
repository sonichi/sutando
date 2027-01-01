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
  if _lock_by_helper; then _hold_line_by_helper "$1" "$2" "$session" "$4" "$keys"; return; fi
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

# Windows: a native Python cannot lock a file this shell holds open, so a helper process holds each lock
# (src/lock_holder.py) until its stdin closes; this shell's death closes it too.
_lock_by_helper() { case "${OSTYPE:-}" in msys*|cygwin*) return 0 ;; esac; return 1; }

# take_lock_by_helper <python> <lock file> <seconds>: 0 holding it, 75 another holder kept it, 76 no helper ran.
take_lock_by_helper() {
  local said="" here until="${3%%.*}"
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  drop_lock_by_helper
  # In a string: macOS's bash 3.2 has no coproc and would end this function at the brace. `exec`, so the pid
  # is the helper's own and a kill leaves nothing behind that holds the lock.
  eval 'coproc LOCK_COPROC { exec "$1" "$here/lock_holder.py" "$2" "$3" 2>/dev/null; }' 2>/dev/null || return 76
  # Kept under other names: bash drops the coproc's own variables the moment it ends.
  LOCK_HELPER_PID="${LOCK_COPROC_PID:-}" LOCK_HELPER_IN="${LOCK_COPROC[1]:-}" LOCK_HELPER_OUT="${LOCK_COPROC[0]:-}"
  [ -n "$LOCK_HELPER_PID" ] && [ -n "$LOCK_HELPER_OUT" ] || { LOCK_HELPER_PID=""; return 76; }
  # A start-up message may come first; a Python that says nothing in time is ended.
  until=$((SECONDS + ${until:-0} + 30))
  while [ "$SECONDS" -lt "$until" ] && read -r -t "$((until - SECONDS))" said <&"$LOCK_HELPER_OUT" 2>/dev/null; do
    [ "${said%$'\r'}" != held ] || return 0
    said=""
  done
  _end_lock_helper
  [ "$LOCK_HELPER_RC" -eq 75 ] || return 76
  return 75
}

# Closes the helper's stdin, which ends it, and leaves its exit code in LOCK_HELPER_RC. One that is still
# there after a few seconds is killed, so nothing waits on it for good.
_end_lock_helper() {
  local until=$((SECONDS + 5))
  LOCK_HELPER_RC=0
  [ -z "${LOCK_HELPER_IN:-}" ] || eval "exec ${LOCK_HELPER_IN}>&-" 2>/dev/null || true
  while [ "$SECONDS" -lt "$until" ] && kill -0 "$LOCK_HELPER_PID" 2>/dev/null; do sleep 0.05; done
  kill -KILL "$LOCK_HELPER_PID" 2>/dev/null || true
  wait "$LOCK_HELPER_PID" 2>/dev/null || LOCK_HELPER_RC=$?
  LOCK_HELPER_PID="" LOCK_HELPER_IN=""
}

# A no-op when none is held.
drop_lock_by_helper() {
  [ -n "${LOCK_HELPER_PID:-}" ] || return 0
  _end_lock_helper
}

# hold_line's steps with the lock held by the helper: <python> <socket> <session> <seconds> <keys script>.
_hold_line_by_helper() {
  local rc=0
  if take_lock_by_helper "$1" "$2.line-${3//\//_}.lock" "$4"; then
    turn_unsettled "$2" "$3" || return 0
    LINE_NOTE="$("$1" "$5" settle-line "$2" "=$3:" 2>/dev/null)" || rc=$?
    [ "$rc" -eq 0 ] && return 0
  fi
  drop_lock_by_helper
  [ "$rc" -eq 75 ] || rc=1
  return "$rc"
}

if _lock_by_helper; then drop_line() { drop_lock_by_helper; }; fi
