#!/usr/bin/env bash
# On Windows a plugin folder with a space in its path is handed to Claude Code as it is, and nothing is linked.
set -uo pipefail
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
case "${OSTYPE:-}" in msys*|cygwin*) ;; *) echo "skipped: Windows only"; exit 0 ;; esac
pass=0; fail=0
check() { if [ "$1" = "0" ]; then echo "  ok  $2"; pass=$((pass+1)); else echo "  FAIL $2 -- ${3:-}"; fail=$((fail+1)); fi; }
TMP="$(cd "$(mktemp -d)" && pwd -P)"
export HOME="$TMP/home dir"; mkdir -p "$HOME"
# shellcheck source=/dev/null
source "$SRC/src/agent/host-proc.sh"
# shellcheck source=/dev/null
source "$SRC/src/agent/claude/cli/session-launch.sh"
REPO="$TMP/Application Support/engine"
MOD="$REPO/src/agent/claude/task-watch-mod"
mkdir -p "$MOD" "$TMP/plain"
add() { SURFACE_ARGS=(); add_plugin_dir "$1" 2>"$TMP/err"; rc=$?; got="${SURFACE_ARGS[1]-}"; }

add "$TMP/plain"
[ "$rc" = 0 ] && [ "$got" = "$TMP/plain" ]; check $? "a path without spaces is passed as it is" "$got"

add "$MOD"
[ "$rc" = 0 ] && [ "${SURFACE_ARGS[0]-}" = "--plugin-dir" ] && [ "$got" = "$MOD" ]
check $? "a path with a space is passed as it is" "$got"
[ ! -s "$TMP/err" ]; check $? "nothing is reported as not loaded" "$(cat "$TMP/err")"
[ ! -e "$HOME/.cache" ]; check $? "no link folder is made"

echo "$pass passed, $fail failed"
[ "$fail" = 0 ]
