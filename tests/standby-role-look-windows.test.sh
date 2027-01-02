#!/usr/bin/env bash
# How often the supervisor asks whether a session watcher took over. Each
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

unset SECONDS; SECONDS=0             # a plain variable from here on: the clock no longer moves it
: > "$WORK/asked"
VERDICT=no
STAMPS_NOW=""
session_role_verdict() { echo x >> "$WORK/asked"; [ -z "$STAMPS_NOW" ] || echo "$$" > "$STAMPS_NOW"; echo "$VERDICT"; }
# Git Bash's `ln -s` copies, so a junction there.
link_to() { case "$OSTYPE" in msys*|cygwin*) cmd //c mklink //J "$(cygpath -w "$2")" "$(cygpath -w "$1")" > /dev/null ;; *) ln -s "$1" "$2" ;; esac; }
asked() { local n; n="$(wc -l < "$WORK/asked")"; echo $((n)); : > "$WORK/asked"; }
minute() { local t; for ((t = 0; t < 60; t += 2)); do SECONDS=$((START + t)); session_watcher_took_over && return 0; done; return 1; }

ROLE_STATE_DIR="$WORK/ws/state"; S="$ROLE_STATE_DIR"; ROLE_INBOX="$WORK/ws/tasks"; START=1000; ROLE_LOOK_AT=0
( trap - EXIT; set -e; look_at_role ); check "Windows: no stamp at all, under set -e" "0 1" "$? $(asked)"
sleep 0 & gone=$!; wait "$gone"      # a number no process has
echo "$gone" > "$S/watch-tasks-stream-a.pid"
SECONDS=1000; look_at_role; SECONDS=1299; look_at_role; check "Windows: no stays no for 5 minutes while no stamp changes" "no 1" "$ROLE_NOW $(asked)"
SECONDS=1300; look_at_role; check "Windows: then it is asked again" 1 "$(asked)"
echo "0$gone" > "$S/watch-tasks-stream-a.pid"; look_at_role; check "Windows: another stamp of a dead process is asked about at once" 1 "$(asked)"
link_to "$WORK/ws/tasks" "$WORK/inbox"; TASKS_DIR="$WORK/inbox"; look_at_role; check "Windows: the same inbox through a link" 0 "$(asked)"
TASKS_DIR="$WORK"; look_at_role; look_at_role; check "Windows: the link leads elsewhere now: asked each time" 2 "$(asked)"
TASKS_DIR="$WORK/ws/tasks"; look_at_role; look_at_role; check "Windows: the link is back: that answer was not kept" 1 "$(asked)"

sleep 100 & helper=$!; echo "$helper" > "$S/watch-tasks-stream.pid"
START=1400; minute; check "Windows: no beside a live stamp: twice a minute, not at each of 30 looks" 2 "$(asked)"
rm "$S/watch-tasks-stream.pid"; SECONDS=1500; look_at_role; asked > /dev/null
echo "$helper" > "$S/watch-tasks-stream.pid"; VERDICT=unknown; SECONDS=1502; look_at_role
VERDICT=no; SECONDS=1504; look_at_role; VERDICT=yes; SECONDS=1534
session_watcher_took_over; check "Windows: a new watcher that first is unknown, then not seen, counts after 30 s" "0 3" "$? $(asked)"
SECONDS=1653; look_at_role; check "Windows: yes stays yes for 2 minutes while its watcher lives" "yes 0" "$ROLE_NOW $(asked)"
SECONDS=1654; look_at_role; check "Windows: then it is asked again" 1 "$(asked)"
echo "$$" > "$S/watch-tasks-stream-b.pid"; look_at_role; SECONDS=1684; look_at_role; check "Windows: yes with two live stamps: asked again after 30 s" 2 "$(asked)"
rm "$S/watch-tasks-stream-b.pid"; look_at_role; asked > /dev/null
VERDICT=no; kill "$helper"; wait "$helper" 2>/dev/null
look_at_role; check "Windows: its watcher gone, the stamp left behind: asked at once" "no 1" "$ROLE_NOW $(asked)"
rm "$S"/*.pid

# A watcher that stamps itself while the question is asked, beside another inbox's, and is gone at the next look.
sleep 100 & helper=$!; echo "$helper" > "$S/watch-tasks-stream-b.pid"
VERDICT=yes; SECONDS=2000; ROLE_LOOK_AT=0; STAMPS_NOW="$S/watch-tasks-stream.pid"
look_at_role; STAMPS_NOW=""; rm "$S/watch-tasks-stream.pid"
VERDICT=no; SECONDS=2002; look_at_role; check "Windows: a yes from a watcher that came and went is not kept" "no 2" "$ROLE_NOW $(asked)"
kill "$helper"; wait "$helper" 2>/dev/null; rm "$S"/*.pid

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
