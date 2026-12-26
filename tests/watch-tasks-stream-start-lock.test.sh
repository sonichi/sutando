#!/usr/bin/env bash
# Two session starters on one fresh inbox at the same instant end as exactly one
# announcer, whichever interleaving; the per-inbox start lock serializes the scan
# through the sentinel stamp, and a lock left by a dead pid is taken over.
set -u
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SCRIPT_DIR/.." && pwd)"
WATCHER="$REPO/src/watch-tasks-stream.sh"
fail=0
WORK="$(mktemp -d "${TMPDIR:-/tmp}/sut-startlock.XXXXXX")"
mkdir -p "$WORK/stubbin"
cp "$REPO/tests/fixtures/fswatch-poll-stub.sh" "$WORK/stubbin/fswatch"; chmod +x "$WORK/stubbin/fswatch"
# A mv that holds the FIRST takeover rename ($SUTANDO_TEST_MV_ONCE names the
# once-flag) until the test creates <flag>.go, and logs every takeover rename.
printf '%s\n' '#!/bin/bash' \
  'case "$*" in *.dead.*)' \
  '  if [ -n "${SUTANDO_TEST_MV_ONCE:-}" ] && mkdir "$SUTANDO_TEST_MV_ONCE" 2>/dev/null; then' \
  '    until [ -e "$SUTANDO_TEST_MV_ONCE.go" ] || [ "$SECONDS" -ge 60 ]; do /bin/sleep 0.05; done' \
  '  fi' \
  '  [ -n "${SUTANDO_TEST_LOCK_LOG:-}" ] && printf "%s -> %s (pid in source: %s)\n" "$1" "$2" "$(cat "$1/pid" 2>/dev/null)" >> "$SUTANDO_TEST_LOCK_LOG" ;;' \
  'esac' \
  'exec /bin/mv "$@"' > "$WORK/stubbin/mv"
# A sleep that logs the start lock's 0.1 s poll into the same file, so "waited
# before taking over" is read from the order of the lines, not from a stopwatch.
printf '%s\n' '#!/bin/bash' \
  '[ "${1:-}" = 0.1 ] && [ -n "${SUTANDO_TEST_LOCK_LOG:-}" ] && echo poll >> "$SUTANDO_TEST_LOCK_LOG"' \
  'exec /bin/sleep "$@"' > "$WORK/stubbin/sleep"
# A mkdir that stamps each attempt on the start lock: first to last attempt is the
# takeover window, which leaves the watcher's startup out of the time.
printf '%s\n' '#!/bin/bash' \
  'case "$*" in */watch-tasks-stream.start-*.lock) [ -n "${SUTANDO_TEST_LOCK_LOG:-}" ] && date +%s >> "$SUTANDO_TEST_LOCK_LOG.tries" ;; esac' \
  'exec /bin/mkdir "$@"' > "$WORK/stubbin/mkdir"
chmod +x "$WORK/stubbin/mv" "$WORK/stubbin/sleep" "$WORK/stubbin/mkdir"
PIDS=()
WAIT_S=60
TAKEOVER_MAX_S=10   # well over the handful of commands a takeover runs, far under the 30 s lock timeout
cleanup() {
  for p in "${PIDS[@]:-}"; do [ -n "$p" ] && kill -TERM -- "-$p" 2>/dev/null; [ -n "$p" ] && kill -TERM "$p" 2>/dev/null; done
  sleep 0.5
  for p in "${PIDS[@]:-}"; do [ -n "$p" ] && kill -KILL "$p" 2>/dev/null; done
  rm -rf "$WORK"
}
trap cleanup EXIT
check() { if [ "$2" = 0 ]; then echo "  PASS $1"; else echo "  FAIL $1${3:+ — $3}"; fail=1; fi; }
alive() { kill -0 "$1" 2>/dev/null; }
# Each watcher in its own session (its cleanup runs `kill 0`), identity stripped.
start() {  # start <ws> <name> [extra args]; prints the pid
  local ws="$1" name="$2"; shift 2
  env -u SUTANDO_INSTANCE_ID -u SUTANDO_AGENT_ID -u AGENT_ID -u AGENT_MXID -u SUTANDO_TASKS_DIR -u SUTANDO_WORKSPACE -u SUTANDO_CORE_SESSION \
      SUTANDO_WORKSPACE_DIR="$ws" PATH="$WORK/stubbin:$PATH" \
      SUTANDO_WATCHER_READY_TIMEOUT="$WAIT_S" SUTANDO_WATCHER_START_LOCK_TIMEOUT_S="${LOCK_TIMEOUT_S:-600}" \
      python3 -c 'import os, sys; os.setsid(); os.execvp(sys.argv[1], sys.argv[1:])' \
      bash "$WATCHER" "$ws/tasks" --role session --inbox "$ws/tasks" "$@" > "$ws/$name.out" 2> "$ws/$name.err" &
  echo $!
}
wait_for() {  # wait_for <command...>: until it succeeds; WAIT_S bounds a real hang
  local end=$((SECONDS + WAIT_S))
  until "$@"; do [ "$SECONDS" -lt "$end" ] || return 1; /bin/sleep 0.1; done
}
stamped() { [ "$(cat "$1"/state/*.pid 2>/dev/null | head -1)" = "$2" ]; }
exited() { ! alive "$1"; }
settled() {  # settled <ws> <pid...>: each is either exited or has stamped
  local ws="$1" p; shift
  for p in "$@"; do ! alive "$p" || stamped "$ws" "$p" || return 1; done
}
polled_after_give_back() {  # the starter is back in its wait, on the lock it returned
  awk -v dead=".dead.$2 -> " 'index($0, dead) { back = 1; next } back && $0 == "poll" { n++ } END { exit n < 3 }' "$1" 2>/dev/null
}
first_line_takes_over() { head -1 "$1" 2>/dev/null | grep -q "\.lock -> .*\.dead\.$2 "; }
takeover_s() {  # seconds from the first lock attempt to the last; -1 if it never retried
  awk 'NR == 1 { a = $1 } { b = $1 } END { print (NR > 1 ? b - a : -1) }' "$1/lock.log.tries" 2>/dev/null || echo -1
}
log_of() { sed "s#$1/state/##g" "$1/lock.log" 2>/dev/null | head -20 | tr '\n' '|'; }
lock_of() { printf '%s/state/watch-tasks-stream.start-%s.lock' "$1" "$(printf '%s' "$(cd "$1/tasks" && pwd -P)" | cksum | cut -d' ' -f1)"; }
mtime_stamp() {  # mtime_stamp <-1M|+1H>: a `touch -t` stamp that far from now
  local unit=minutes; case "$1" in *H) unit=hours ;; esac
  date -v"$1" +%Y%m%d%H%M.%S 2>/dev/null || date -d "${1%?} $unit" +%Y%m%d%H%M.%S
}

echo "watch-tasks-stream start lock:"
N=6; both_ran=0; none_ran=0; one_ran=0; unsettled=0
for round in $(seq 1 $N); do
  WS="$WORK/r$round"; mkdir -p "$WS/tasks" "$WS/state"
  a="$(start "$WS" a)"; b="$(start "$WS" b)"; PIDS+=("$a" "$b")
  wait_for settled "$WS" "$a" "$b" || unsettled=$((unsettled+1))
  live=0; alive "$a" && live=$((live+1)); alive "$b" && live=$((live+1))
  sentinels="$(ls "$WS"/state/*.pid 2>/dev/null | wc -l | tr -d ' ')"
  held="$(cat "$WS"/a.out "$WS"/b.out 2>/dev/null | grep -c '^WATCHER_HELD:')"
  case "$live" in 2) both_ran=$((both_ran+1)) ;; 0) none_ran=$((none_ran+1)) ;; 1) one_ran=$((one_ran+1)) ;; esac
  echo "  round $round: live=$live sentinels=$sentinels held-lines=$held"
  [ "$live" = 1 ] && [ "$sentinels" = 1 ] && [ "$held" = 1 ] || { echo "    a.err: $(tail -2 "$WS/a.err" | tr '\n' '|')"; echo "    b.err: $(tail -2 "$WS/b.err" | tr '\n' '|')"; }
  for p in "$a" "$b"; do kill -TERM -- "-$p" 2>/dev/null; kill -TERM "$p" 2>/dev/null; done
  sleep 0.3
done
check "(a) $N simultaneous pairs: one announcer every time (both ran: $both_ran, none ran: $none_ran, never settled: $unsettled)" "$([ "$one_ran" = "$N" ] && [ "$unsettled" = 0 ] && echo 0 || echo 1)"

# (b) A lock dir left by a dead pid is taken over, not waited out. Its mtime is in
#     the future and the timeout is 600 s, so only the dead-pid rule can free it.
WS="$WORK/stale"; mkdir -p "$WS/tasks" "$WS/state"
LOCK="$(lock_of "$WS")"
mkdir -p "$LOCK"; echo 999999 > "$LOCK/pid"; touch -t "$(mtime_stamp +1H)" "$LOCK"
t0=$SECONDS
p="$(SUTANDO_TEST_LOCK_LOG="$WS/lock.log" start "$WS" c)"; PIDS+=("$p")
wait_for stamped "$WS" "$p"
check "(b) a lock left by a dead pid is taken over: watcher stamped in $((SECONDS - t0))s" "$(stamped "$WS" "$p" && echo 0 || echo 1)" "$(tail -2 "$WS/c.err" | tr '\n' '|')"
first_line_takes_over "$WS/lock.log" "$p"; check "(b) ...without polling the lock first" $? "$(log_of "$WS")"
t="$(takeover_s "$WS")"
check "(b) ...and the takeover itself took ${t}s (at most ${TAKEOVER_MAX_S}s)" "$([ "$t" -ge 0 ] && [ "$t" -le "$TAKEOVER_MAX_S" ] && echo 0 || echo 1)"
grep -q 'left by dead pid 999999; taking it over' "$WS/c.err"; check "(b) ...and says so on stderr" $?
[ ! -d "$LOCK" ]; check "(b) ...and the lock is released after the stamp" $?
kill -TERM -- "-$p" 2>/dev/null; kill -TERM "$p" 2>/dev/null; sleep 0.3

# (b2) The steal window, forced: a starter judges the lock dead, and before its
#      rename lands (the mv shim holds it) the TEST takes the lock over as a
#      live holder. The delayed rename then moves a LIVE lock, which must be given
#      back by rename, and the starter must not stamp while the test holds it.
WS="$WORK/steal"; mkdir -p "$WS/tasks" "$WS/state"
LOCK="$(lock_of "$WS")"
mkdir -p "$LOCK"; echo 999999 > "$LOCK/pid"
p="$(SUTANDO_TEST_MV_ONCE="$WS/mv-once" SUTANDO_TEST_LOCK_LOG="$WS/lock.log" start "$WS" g)"; PIDS+=("$p")
wait_for test -d "$WS/mv-once"
[ -d "$WS/mv-once" ]; check "(b2) the starter judged the lock dead and its rename is held" $?
# The other taker: replace the dead lock with this test's own live lock.
/bin/mv "$LOCK" "$LOCK.gone" && rm -rf "$LOCK.gone"; mkdir "$LOCK"; echo $$ > "$LOCK/pid"
: > "$WS/mv-once.go"
wait_for polled_after_give_back "$WS/lock.log" "$p"; check "(b2) the starter is polling the lock it gave back" $? "$(log_of "$WS")"
grep -E "\.lock -> .*\.dead\.$p \(pid in source: $$\)" "$WS/lock.log" >/dev/null; check "(b2) ...the delayed rename moved the test's LIVE lock" $? "$(log_of "$WS")"
grep -E "\.dead\.$p -> .*\.lock \(pid in source: $$\)" "$WS/lock.log" >/dev/null; check "(b2) ...and gave it back by rename (a mutant that deletes it fails here)" $? "$(log_of "$WS")"
[ "$(cat "$LOCK/pid" 2>/dev/null)" = "$$" ]; check "(b2) ...so the test still holds the lock" $?
[ -z "$(ls "$WS"/state/*.pid 2>/dev/null)" ] && alive "$p"; check "(b2) ...and the starter has not stamped while the lock is held (waiting, alive)" $?
rm -rf "$LOCK"
wait_for stamped "$WS" "$p"; check "(b2) ...and stamps once the lock is released" $?
kill -TERM -- "-$p" 2>/dev/null; kill -TERM "$p" 2>/dev/null; sleep 0.3

# (b3) A lock with no pid file (a winner died between mkdir and its pid write)
#      is reclaimed once a few seconds old, not waited out for the full timeout.
WS="$WORK/nopid"; mkdir -p "$WS/tasks" "$WS/state"
LOCK="$(lock_of "$WS")"
mkdir -p "$LOCK"; touch -t "$(mtime_stamp -1M)" "$LOCK"
t0=$SECONDS
p="$(SUTANDO_TEST_LOCK_LOG="$WS/lock.log" start "$WS" i)"; PIDS+=("$p")
wait_for stamped "$WS" "$p"
check "(b3) a pid-less lock older than a few seconds is reclaimed (stamped in $((SECONDS - t0))s)" "$(stamped "$WS" "$p" && echo 0 || echo 1)" "$(tail -2 "$WS/i.err" | tr '\n' '|')"
first_line_takes_over "$WS/lock.log" "$p"; check "(b3) ...without polling the lock first" $? "$(log_of "$WS")"
t="$(takeover_s "$WS")"
check "(b3) ...and the takeover itself took ${t}s (at most ${TAKEOVER_MAX_S}s)" "$([ "$t" -ge 0 ] && [ "$t" -le "$TAKEOVER_MAX_S" ] && echo 0 || echo 1)"
kill -TERM -- "-$p" 2>/dev/null; kill -TERM "$p" 2>/dev/null; sleep 0.3

# (b4) A brand-new pid-less lock (a winner between mkdir and its pid write) is
#      NOT reclaimed: with the takeover rename held, the test plants a fresh
#      pid-less lock in the window; the moved dir is young, so it is given back.
WS="$WORK/fresh"; mkdir -p "$WS/tasks" "$WS/state"
LOCK="$(lock_of "$WS")"
# The starter judges an OLD pid-less lock (so its "dead pid" is the empty string).
mkdir -p "$LOCK"; touch -t "$(mtime_stamp -1M)" "$LOCK"
p="$(SUTANDO_TEST_MV_ONCE="$WS/mv-once" SUTANDO_TEST_LOCK_LOG="$WS/lock.log" start "$WS" j)"; PIDS+=("$p")
wait_for test -d "$WS/mv-once"; check "(b4) the starter judged the old lock dead and its rename is held" $?
# A winner in its pid gap; the future mtime keeps it young however slow the host is.
/bin/mv "$LOCK" "$LOCK.gone" && rm -rf "$LOCK.gone"; mkdir "$LOCK"; touch -t "$(mtime_stamp +1H)" "$LOCK"
: > "$WS/mv-once.go"
wait_for polled_after_give_back "$WS/lock.log" "$p"; check "(b4) the starter is polling the lock it gave back" $? "$(log_of "$WS")"
grep -E "\.dead\.$p -> .*\.lock \(pid in source: \)" "$WS/lock.log" >/dev/null; check "(b4) a young pid-less lock moved in the window is given back, not reclaimed" $? "$(log_of "$WS")"
[ -d "$LOCK" ] && [ -z "$(ls "$WS"/state/*.pid 2>/dev/null)" ] && alive "$p"; check "(b4) ...the lock stands and the starter waits" $?
rm -rf "$LOCK"
wait_for stamped "$WS" "$p"; check "(b4) ...and stamps once it is released" $?
kill -TERM -- "-$p" 2>/dev/null; kill -TERM "$p" 2>/dev/null; sleep 0.3

# (c) A lock held by a LIVE pid past the timeout does not strand the inbox: the
#     start proceeds without the lock and says so.
WS="$WORK/timeout"; mkdir -p "$WS/tasks" "$WS/state"
LOCK="$(lock_of "$WS")"
mkdir -p "$LOCK"; echo $$ > "$LOCK/pid"
p="$(LOCK_TIMEOUT_S=1 start "$WS" d)"; PIDS+=("$p")
wait_for stamped "$WS" "$p"
check "(c) a lock held by a live pid past the timeout: the start proceeds without it" "$([ "$(cat "$WS"/state/*.pid 2>/dev/null | head -1)" = "$p" ] && echo 0 || echo 1)" "$(tail -2 "$WS/d.err" | tr '\n' '|')"
grep -q 'held by pid .* for 1s; starting without it' "$WS/d.err"; check "(c) ...and says so on stderr" $?
[ -d "$LOCK" ] && [ "$(cat "$LOCK/pid")" = "$$" ]; check "(c) ...and leaves the other holder's lock alone" $?
kill -TERM -- "-$p" 2>/dev/null; kill -TERM "$p" 2>/dev/null; sleep 0.3
rm -rf "$LOCK"

# (d) A covered exit (second start over a stamped holder) leaves no lock behind.
WS="$WORK/covered"; mkdir -p "$WS/tasks" "$WS/state"
p="$(start "$WS" e)"; PIDS+=("$p")
wait_for stamped "$WS" "$p"; check "(d) the first start has stamped" $?
q="$(start "$WS" f)"; PIDS+=("$q")
wait_for exited "$q"
check "(d) a second start over a stamped holder exits 0 as covered" "$(alive "$q" && echo 1 || echo 0)"
[ -z "$(ls -d "$WS"/state/watch-tasks-stream.start-*.lock 2>/dev/null)" ]; check "(d) ...and leaves no start lock behind" $?
alive "$p"; check "(d) ...and the holder is untouched" $?
kill -TERM -- "-$p" 2>/dev/null; kill -TERM "$p" 2>/dev/null; sleep 0.3

echo
if [ "$fail" = 0 ]; then echo "ALL TESTS PASS"; else echo "TESTS FAILED"; exit 1; fi
