#!/usr/bin/env bash
# tmux-pane-keys.sh [--tmux BIN] --python PY -S SOCKET -t TARGET [--timeout SECS] [--expected-pid PID] -- <send-keys args...>
# tmux-pane-keys.sh [--tmux BIN] --python PY -S SOCKET -t PANE [--timeout SECS] --fence PREDICATE ACTION
# --look-again TOKEN, before --: on Windows pane_gate.py may-key's question is asked again right before the key.
# Leaves pane mode and sends in one tmux step, bounded; or runs ACTION only while the format PREDICATE
# holds for PANE, else orphans the ticket (exit 1, nothing sent). Exit: status, 124 revoked timeout,
# 125 uncertain, 75 busy, 2 usage. The interpreter for the guard is the caller's, never a repo helper.

# Copy-mode letters can open a command-prompt that blocks the sending client.
set -u
WORK=""
if [ "${1:-}" = --guarded ]; then WORK="$2"; shift 2; fi
WINDOWS=""; case "${OSTYPE:-}" in msys*|cygwin*) WINDOWS=1 ;; esac
# The Windows guard hands the arguments over as NUL-ended records in a file, not on its command line.
# (`mapfile -d` needs bash 4.4; no other host reaches it.)
if [ -n "$WINDOWS" ] && [ -n "$WORK" ] && [ $# -eq 0 ] && [ -f "$WORK/args" ]; then mapfile -d '' -t _ARGS < "$WORK/args"; set -- "${_ARGS[@]}"; fi
ARGS=("$@")
TMUX_BIN=tmux; SOCK=""; TARGET=""; TIMEOUT=5; PY=""; FENCED=""; FENCE_PRED=""; FENCE_ACTION=""; EXPECTED_PID=""
[ -z "$WINDOWS" ] || TIMEOUT=15
while [ $# -gt 0 ]; do
  case "$1" in
    --tmux) TMUX_BIN="${2:?}"; shift 2 ;;
    --python) PY="${2:?}"; shift 2 ;;
    -S) SOCK="${2:?}"; shift 2 ;;
    -t) TARGET="${2:?}"; shift 2 ;;
    --expected-pid) EXPECTED_PID="${2:?}"; shift 2 ;;
    --timeout) TIMEOUT="${2:?}"; shift 2 ;;
    --fence) FENCE_PRED="${2:?}"; FENCE_ACTION="${3:?}"; FENCED=1; shift 3 ;;
    --fence-keys) FENCE_PRED="${2:?}"; FENCED=keys; shift 2 ;;
    --account-answer) shift ;;
    --look-again) : "${2:?}"; shift 2 ;;  # the guard's (tmux_pane_keys.py)
    --) shift; break ;;
    *) echo "tmux-pane-keys: unknown argument $1" >&2; exit 2 ;;
  esac
done
[ -n "$SOCK" ] && [ -n "$TARGET" ] && { [ $# -gt 0 ] || [ -n "$FENCED" ]; } \
  || { echo "tmux-pane-keys: need -S, -t and keys after -- (or --fence PREDICATE ACTION)" >&2; exit 2; }
case "$EXPECTED_PID" in *[!0-9]*) echo "tmux-pane-keys: invalid expected pid" >&2; exit 2 ;; esac
[ -z "$EXPECTED_PID" ] || [ -z "$FENCED" ] || { echo "tmux-pane-keys: expected pid takes keys, not an action" >&2; exit 2; }
[ "$FENCED" != 1 ] || [ $# -eq 0 ] || { echo "tmux-pane-keys: --fence takes no keys" >&2; exit 2; }
[ "$FENCED" != keys ] || [ $# -gt 0 ] || { echo "tmux-pane-keys: --fence-keys needs keys after --" >&2; exit 2; }
case "$TIMEOUT" in ''|*[!0-9]*) echo "tmux-pane-keys: --timeout takes whole seconds" >&2; exit 2 ;; esac

[ "$((10#$TIMEOUT))" -gt 0 ] || { echo "tmux-pane-keys: --timeout must be positive" >&2; exit 2; }
source "$(dirname "${BASH_SOURCE[0]}")/bounded-wait.sh"
if [ -n "$WINDOWS" ]; then
  # The interpreter, the server and its shell are native: they get native path spellings, and no
  # argument (a key such as /clear, a command list) may be rewritten as a path on its way to them.
  DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  DIR="$(cygpath -m "$DIR")"; SOCK="$(cygpath -m "$SOCK")"
  [ -z "$WORK" ] || WORK="$(cygpath -m "$WORK")"
  export MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*'
fi
if [ -z "$WORK" ]; then
  [ -n "$PY" ] || { echo "tmux-pane-keys: need --python <interpreter> for the guard" >&2; exit 2; }
  # Native Python cannot start /c/…/tmux, and could not ask that server who is typing.
  if [ -n "$WINDOWS" ]; then for ((i = 0; i + 1 < ${#ARGS[@]}; i++)); do case "${ARGS[i]}" in --) break ;; --tmux) case "$TMUX_BIN" in */*) ARGS[i + 1]="$(cygpath -m "$TMUX_BIN")" ;; esac; break ;; esac; done; fi
  [ -n "$WINDOWS" ] || DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  exec "$PY" "$DIR/tmux_pane_keys.py" run "$SOCK" "${ARGS[@]}"
fi
TIMEOUT_FLAG="$WORK/timed-out"

# Output goes to files, never to a pipe anyone waits on: a client killed while its server is
# stopped leaves its fds with that server, which would hold a pipe open past the bound.
bounded() {
  local rc
  rm -f "$TIMEOUT_FLAG"
  run_bounded "$TIMEOUT" "$TIMEOUT_FLAG" -- "$TMUX_BIN" -u -S "$SOCK" "$@" > "$WORK/out" 2> "$WORK/err" < /dev/null
  rc=$?
  if [ -e "$TIMEOUT_FLAG" ]; then
    echo "tmux-pane-keys: $1 to $TARGET timed out after ${TIMEOUT}s" >&2
    return 124
  fi
  return "$rc"
}

# tmux single-quoted word: literal; an embedded ' closes, is double-quoted, reopens.
tmux_quote() { local sq="'\"'\"'"; printf "'%s'" "${1//\'/$sq}"; }

# A queued request outlives its client: it sends only if it claims this one-time ticket and the guard ($PPID,
# same start time read in a fixed locale and zone, not a zombie) is alive after the claim; else orphaned.
TICKET="$WORK/ticket"
if [ -n "$WINDOWS" ]; then
  # The server's shell is PowerShell and the guard is a native process: the guard's interpreter
  # claims and orphans, against the pid and creation time the guard exported.
  GUARD_PID="${SUTANDO_PANE_KEYS_GUARD%% *}"; STARTED="${SUTANDO_PANE_KEYS_GUARD#* }"
  case "$GUARD_PID$STARTED" in ''|*[!0-9]*) STARTED="" ;; esac
  [ -n "$PY" ] && [ -n "$STARTED" ] && [ "$STARTED" != 0 ] || { echo "tmux-pane-keys: cannot read the guard's start time" >&2; exit 1; }
  # PowerShell ends a quoted word at a curly quote too (U+2018 to U+201B): each is doubled.
  ps_quote() { local sq="''" s q; s="${1//\'/$sq}"; for q in $'\xe2\x80\x98' $'\xe2\x80\x99' $'\xe2\x80\x9a' $'\xe2\x80\x9b'; do s="${s//$q/$q$q}"; done; printf "'%s'" "$s"; }
  # It leaves no exit code when it cannot start the program: that must not read as success.
  CLAIMER="\$global:LASTEXITCODE = 1; & $(ps_quote "$(cygpath -m "$PY")") $(ps_quote "$DIR/tmux_pane_keys.py")"
  ORPHAN="$CLAIMER orphan $(ps_quote "$WORK"); exit \$LASTEXITCODE"
  CLAIM="$CLAIMER claim $(ps_quote "$WORK") $GUARD_PID $STARTED; exit \$LASTEXITCODE"
else
STARTED="$(LC_ALL=C TZ=UTC ps -o lstart= -p "$PPID" 2>/dev/null)"; STARTED="${STARTED%"${STARTED##*[! ]}"}"
[ -n "$STARTED" ] || { echo "tmux-pane-keys: cannot read the guard's start time" >&2; exit 1; }
# The server can retain a stale PATH; append the caller's working path for claim utilities.
SERVER_PATH="PATH=\"\$PATH\":$(tmux_quote "$PATH"); export PATH;"
ORPHAN="$SERVER_PATH mv $(tmux_quote "$TICKET.claimed") $(tmux_quote "$TICKET.orphaned")"
CLAIM="$SERVER_PATH mv $(tmux_quote "$TICKET") $(tmux_quote "$TICKET.claimed") && case \"\$(LC_ALL=C TZ=UTC ps -o lstart=,stat= -p $PPID 2>/dev/null)\" in \"$STARTED\"*Z*) $ORPHAN; false ;; \"$STARTED\"*) true ;; *) $ORPHAN; false ;; esac"
fi

# Set by tmux_pane_keys.py for a confirm or cancel key: never sent while the account screen is drawn.
SHOWN="${TMUX_PANE_KEYS_SCREEN_GUARD:-}"
if [ -n "$SHOWN" ] && [ -n "$FENCED" ]; then FENCE_PRED="#{&&:#{==:$SHOWN,0},$FENCE_PRED}"; fi
# The account screen's own answer: the sender, not its caller, makes the screen a condition of it.
REQUIRED="${TMUX_PANE_KEYS_SCREEN_REQUIRED:-}"
if [ -n "$REQUIRED" ]; then FENCE_PRED="#{&&:$REQUIRED,$FENCE_PRED}"; fi

KEYS="send-keys -t $(tmux_quote "$TARGET")"
for key in "$@"; do
  # As argv, a trailing ';' ends the command and a trailing '\;' is a literal ';'.
  case "$key" in *'\;') key="${key%\\;};" ;; *';') key="${key%;}" ;; esac
  KEYS="$KEYS $(tmux_quote "$key")"
done
if [ "$FENCED" = keys ]; then
  # Keys under a fence: nothing touches the pane unless the predicate holds; then leave any mode and
  # send only while the pane is out of one.
  INNER="copy-mode -q -t $(tmux_quote "$TARGET") ; if-shell -F -t $(tmux_quote "$TARGET") '#{pane_in_mode}' $(tmux_quote "run-shell $(tmux_quote "$ORPHAN")") $(tmux_quote "$KEYS")"
  SEND="if-shell -F -t $(tmux_quote "$TARGET") $(tmux_quote "$FENCE_PRED") $(tmux_quote "$INNER") $(tmux_quote "run-shell $(tmux_quote "$ORPHAN")")"
elif [ -n "$FENCED" ]; then
  # The compare and the action are one server command: the predicate is evaluated against the pane
  # -t selects, and a false predicate orphans the ticket and fails, so nothing reaches a replacement.
  SEND="if-shell -F -t $(tmux_quote "$TARGET") $(tmux_quote "$FENCE_PRED") $(tmux_quote "$FENCE_ACTION") $(tmux_quote "run-shell $(tmux_quote "$ORPHAN")")"
else
  # Hooks may run between the commands of a list, so the send is withheld (and its claim orphaned)
  # when the pane is back in a mode at the moment of sending.
  if [ -n "$EXPECTED_PID" ]; then
    SAFE="#{&&:#{==:#{pane_pid},$EXPECTED_PID},#{==:#{pane_in_mode},0}}"
    [ -z "$SHOWN" ] || SAFE="#{&&:#{==:$SHOWN,0},$SAFE}"
    SEND="copy-mode -q -t $(tmux_quote "$TARGET") ; if-shell -F -t $(tmux_quote "$TARGET") $(tmux_quote "$SAFE") $(tmux_quote "$KEYS") $(tmux_quote "run-shell $(tmux_quote "$ORPHAN")")"
  else
    HELD="#{pane_in_mode}"; [ -z "$SHOWN" ] || HELD="#{||:#{pane_in_mode},$SHOWN}"
    SEND="copy-mode -q -t $(tmux_quote "$TARGET") ; if-shell -F -t $(tmux_quote "$TARGET") $(tmux_quote "$HELD") $(tmux_quote "run-shell $(tmux_quote "$ORPHAN")") $(tmux_quote "$KEYS")"
  fi
fi
printf '%s\n' "$SEND" > "$WORK/cmd"
if [ -n "$WINDOWS" ]; then
  # One server per session there: an untargeted command goes to the newest session's server.
  bounded if-shell -t "$TARGET" "$CLAIM" "$SEND"; rc=$?
else
bounded if-shell "$CLAIM" "$SEND"; rc=$?
fi
# Withheld is read from the orphaned ticket: a failing run-shell would put the pane in view mode (tmux < 3.5).
{ [ -z "$FENCED" ] && [ -z "$EXPECTED_PID" ] && [ -z "$SHOWN" ]; } || [ "$rc" != 0 ] || [ ! -e "$TICKET.orphaned" ] || rc=1
cat "$WORK/out"; cat "$WORK/err" >&2
exit "$rc"
