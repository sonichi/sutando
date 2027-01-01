#!/usr/bin/env bash
# While the standby is active, how often the supervisor asks whether a session watcher took over. Each
# question costs about a second of CPU on Windows, and a session watcher waits only 45 s for the standby.
# Run: bash tests/standby-role-look-windows.test.sh
set -u
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/role-look.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT
mkdir -p "$WORK/ws/tasks" "$WORK/ws/state"
fail=0
check() { if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1: expected [$2], got [$3]"; fail=1; fi; }

export SUTANDO_SUPERVISOR_SOURCE_ONLY=1 SUTANDO_TASKS_DIR="$WORK/ws/tasks" SUTANDO_NOTIFIER_ROLE_POLL=30
unset SUTANDO_WORKSPACE_DIR
. "$REPO/src/agent/codex/cli/task-notifier-supervisor.sh"
trap 'rm -rf "$WORK"' EXIT
trap - HUP INT TERM

: > "$WORK/asked"
VERDICT=no
session_role_verdict() { echo x >> "$WORK/asked"; echo "$VERDICT"; }
asked() { local n; n="$(wc -l < "$WORK/asked")"; echo $((n)); : > "$WORK/asked"; }
minute() { local t; for ((t = 0; t < 60; t += 2)); do SECONDS=$((START + t)); session_watcher_took_over && return 0; done; return 1; }

ROLE_STATE_DIR="$WORK/ws/state"; START=1000; ROLE_LOOK_AT=0
echo 41 > "$ROLE_STATE_DIR/watch-tasks-stream-a.pid"
minute; check "Windows: twice a minute, not at each of 30 looks" 2 "$(asked)"

START=2000; SECONDS=2000; session_watcher_took_over; asked > /dev/null
echo 42 > "$ROLE_STATE_DIR/watch-tasks-stream.pid"; VERDICT=yes; SECONDS=2002
session_watcher_took_over; check "Windows: a new stamp is looked at on the next turn" "0 1" "$? $(asked)"

START=3000; VERDICT=unknown; ROLE_LOOK_AT=0
minute; check "Windows: an unknown answer is asked again each time" 30 "$(asked)"

START=4000; VERDICT=no; ROLE_STATE_DIR=""
minute; check "elsewhere: asked each time" 30 "$(asked)"

# The state folder is set by the script itself, and only on Windows.
want=""; case "$OSTYPE" in msys*|cygwin*) want=set ;; esac
got="$(. "$REPO/src/agent/codex/cli/task-notifier-supervisor.sh"; echo "${ROLE_STATE_DIR:+set}")"
check "the state folder is known exactly on Windows" "$want" "$got"

# How long the session watcher waits for the standby to leave, by the watcher's own lines.
wait_lines="$(sed -n '/^  STANDBY_WAIT=/p' "$REPO/src/watch-tasks-stream.sh")"
waits() { (host="$1"; sutando_host_windows() { return "$host"; }; SUTANDO_STANDBY_STOP_TIMEOUT="$2"; eval "$wait_lines"; echo "$STANDBY_WAIT"); }
check "Windows: the session watcher waits 45 s" 45 "$(waits 0 "")"
check "elsewhere: 15 s" 15 "$(waits 1 "")"
check "the setting wins on both" "7 7" "$(waits 0 7) $(waits 1 7)"
exit "$fail"
