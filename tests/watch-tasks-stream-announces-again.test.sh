#!/bin/bash
# A task that a session was told about and that is still open gets one more line when it is announced again,
# as at a hand-over from the standby to the session's own watcher. Real watchers, one after the other.
set -uo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
PY="${SUTANDO_PY_BIN:-python3}"
pass=0; fail=0
check() { if [ "$1" = "0" ]; then echo "  ok  $2"; pass=$((pass+1)); else echo "  FAIL $2"; fail=$((fail+1)); fi; }
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
WS="$TMP/ws"; mkdir -p "$WS/tasks" "$WS/results" "$WS/state"
mkdir "$TMP/bin"; cp "$REPO/tests/fixtures/fswatch-poll-stub.sh" "$TMP/bin/fswatch"; chmod +x "$TMP/bin/fswatch"
export PATH="$TMP/bin:$PATH"
# The record goes to this workspace, not to the checkout's.
export SUTANDO_TEST_MODE=1 SUTANDO_WORKSPACE="$WS" SUTANDO_WORKSPACE_DIR="$WS"
NOTE="$("$PY" - "$REPO" <<'PY'
import pathlib, re, sys
ts = (pathlib.Path(sys.argv[1]) / "src/agent/claude/task-watch-mod/hooks/register.ts").read_text(encoding="utf-8")
print(re.search(r"AGAIN_LINE = '([^']+)'", ts).group(1))
PY
)"; NOTE="${NOTE%$'\r'}"
task() { printf 'id: %s\naccess_tier: owner\ntask: write one line\n' "$1" > "$WS/tasks/$1.txt"; }
phase() { "$PY" -c 'import json, sys
print(json.load(open(sys.argv[1]))["phase"])' "$WS/state/activity/$1.json" 2>/dev/null | tr -d '\r'; }
set_phase() { "$PY" "$REPO/src/activity_bus.py" transition "$2" --task-id "$1" --workspace "$WS" >/dev/null; }
# One watcher lifetime: $1 = role, $2 = the task whose lines end the wait, and its output is left in $WS/out.
watch() {
  local pid i
  : > "$WS/out"
  set -m
  SUTANDO_RESULTS_DIR="$WS/results" \
    bash "$REPO/src/watch-tasks-stream.sh" "$WS/tasks" --role "$1" --inbox "$WS/tasks" > "$WS/out" 2> "$WS/err" &
  pid=$!
  set +m
  for i in $(seq 1 80); do grep -q "^TASK_FILE: $2.txt$" "$WS/out" && [ "$(phase "$2")" != QUEUED ] && [ -n "$(phase "$2")" ] && break; sleep 0.25; done
  sleep 1
  kill -TERM -"$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null
  wait "$pid" 2>/dev/null
}
# The lines of one task: its TASK_FILE line and what follows it, up to the next one.
lines_of() { tr -d '\r' < "$WS/out" | awk -v want="TASK_FILE: $1.txt" '/^TASK_FILE: /{on=($0==want)} on'; }

task task-a
watch standby task-a
[ "$(lines_of task-a)" = "TASK_FILE: task-a.txt" ]; check $? "the first announcement is the one line it always was"
[ "$(phase task-a)" = RUNNING ]; check $? "and the record says that a session was told"

task task-b
watch session task-b
[ "$(lines_of task-a)" = "TASK_FILE: task-a.txt
$NOTE
QUEUE: 1 pending after this" ]; check $? "the next watcher adds the note, and the queue line still ends it"
[ "$(lines_of task-b)" = "TASK_FILE: task-b.txt
QUEUE: 1 pending after this" ]; check $? "a task nobody was told about gets no note beside it"

set_phase task-a WAITING; set_phase task-b WAITING
watch session task-b
! grep -q '^NOTE' "$WS/out"; check $? "a task that waited for a person is announced as before"
grep -q '^TASK_FILE: task-a.txt' "$WS/out"; check $? "and it is announced"

# The emitters by themselves, for a task that the record calls RUNNING.
rm "$WS/tasks/task-b.txt"; set_phase task-a RUNNING
emit() { TASKS_DIR="$WS/tasks" SUTANDO_INSTANCE_ID="${2:-}" bash -c 'exec 9>&1; . "$1"; "$2" task-a.txt' _ "$REPO/src/task-emit.sh" "$1" | tr -d '\r'; }
[ "$(emit emit_dispatch_task_file)" = "TASK_FILE: task-a.txt
$NOTE" ]; check $? "alone in the queue: the note and no queue line"
[ "$(emit emit_dispatch_task_file w1)" = "TASK_FILE: task-a.txt" ]; check $? "a worker's watcher gives no note: its router set that mark"
[ "$(emit emit_fallback_task_file)" = "TASK_FILE: task-a.txt" ]; check $? "nor does a handler that failed: it set the mark, no session was told"
[ "$(emit emit_task_file)" = "TASK_FILE: task-a.txt" ]; check $? "nor does the announcement at a watcher's end"

echo "$pass passed, $fail failed"
if [ "$fail" != 0 ]; then sed 's/^/    /' "$WS/out"; tail -5 "$WS/err" | sed 's/^/    /'; fi
[ "$fail" = 0 ]
