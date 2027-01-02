#!/usr/bin/env bash
# On Windows a process is told from one that reused its pid by /proc, since Git Bash's ps has no -o.
set -uo pipefail
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
case "${OSTYPE:-}" in msys*|cygwin*) ;; *) echo "skipped: Windows only"; exit 0 ;; esac
pass=0; fail=0
check() { if [ "$1" = "0" ]; then echo "  ok  $2"; pass=$((pass+1)); else echo "  FAIL $2 -- ${3:-}"; fail=$((fail+1)); fi; }
# shellcheck source=/dev/null
source "$SRC/src/stop-child.sh"

sleep 60 & a=$!
mark="$(process_mark "$a")"
[ -n "$mark" ]; check $? "a running process has a mark"
[ "$(process_mark "$a")" = "$mark" ]; check $? "asked twice, the mark is the same" "$mark"
case "$mark" in *"sleep 60") true ;; *) false ;; esac; check $? "the mark ends with its command" "$mark"
sleep 60 & b=$!
[ "$(process_mark "$b")" != "$mark" ]; check $? "another process with the same command has another mark"
[ -z "$(process_mark 999999)" ]; check $? "a pid nobody has gives nothing"

term_until_gone "$b" "not its mark" 2 0.2; check $? "a wrong mark reads as another process"
kill -0 "$b" 2>/dev/null; check $? "and that process is sent nothing"
term_until_gone "$a" "$mark" 10 0.3; check $? "the right mark stops it"
! kill -0 "$a" 2>/dev/null; check $? "and it is gone"
[ -z "$(process_mark "$a")" ]; check $? "a process that ended has no mark"
kill "$b" 2>/dev/null; wait 2>/dev/null

w="$SRC/src/watch-tasks-stream.sh"
grep -q '^WATCHER_MARK="\$(process_mark "\$WATCHER_PID")"$' "$w"; check $? "the watcher marks itself for its owner check"
n="$(grep -c 'term_until_gone "\$WATCHER_PID" "\$WATCHER_MARK" 20 3' "$w")"
[ "$n" = 2 ]; check $? "owner gone and tool call ended both stop it by that mark" "$n"

echo "process-mark-windows: $pass passed, $fail failed"
[ "$fail" = 0 ]
