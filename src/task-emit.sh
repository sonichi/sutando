#!/bin/bash
# TASK_FILE emitters — sourceable so a test can invoke them in isolation.
# The caller owns fd 9; sourcing this file defines these functions and nothing else.

# Emit one task filename on the caller's stable stdout duplicate (fd 9).
# Never fatal: a failed shutdown emit must not abort the remaining cleanup — but
# it must not be silent either, or a dropped line leaves no trace anywhere.
# The message reached this device: a `queued` row for the room's card, before any turn has the task.
# Fire-and-forget through the skill's own writer (which decides whether the file names a room);
# it must never delay or fail the emit, and it is inert when TASKS_DIR is unset (tests, probes).
# The scheduler owns the task's lifecycle: QUEUED when the file lands, RUNNING once a live core was
# told, CANCELLED for the task a CANCEL_INSTRUCTION names (a stop request instead, when a skill's
# stop handler takes it and rules it). Through the activity bus (state, then rows),
# fire-and-forget: it can neither delay nor fail the emit, and it is inert when TASKS_DIR is unset.
# `$2` is a basename (joined to TASKS_DIR) or an absolute resolved path: rejoining
# an absolute one to TASKS_DIR would read an existing payload as missing.
_activity_task_file() {
	case "$1" in
		/*|[A-Za-z]:/*) printf '%s\n' "$1" ;;  # C:/x/y is Git Bash's absolute path
		*) [ -n "${TASKS_DIR:-}" ] && printf '%s\n' "$TASKS_DIR/$1" ;;
	esac
}

activity_transition() {
	local to="$1" filename="$2" task_file
	task_file="$(_activity_task_file "$filename")"
	[ -n "$task_file" ] && [ -f "$task_file" ] || return 0
	local bus="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/activity_bus.py"
	[ -f "$bus" ] || return 0
	# Stamped now, so a QUEUED that lands after its RUNNING is reconciled by time, not dropped.
	( "${SUTANDO_PY_BIN:-python3}" "$bus" transition "$to" --task-file "$task_file" --ts "$(date +%s)" >/dev/null 2>&1 & ) 2>/dev/null || true
	return 0
}
# The task a CANCEL_INSTRUCTION names: a stop request when a skill's handler takes it, else CANCELLED.
activity_cancel_target() {
	local filename="$1" target task_file
	task_file="$(_activity_task_file "$filename")"
	[ -n "$task_file" ] && [ -f "$task_file" ] || return 0
	local bus="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/activity_bus.py"
	[ -f "$bus" ] || return 0
	grep -q 'CANCEL_INSTRUCTION' "$task_file" 2>/dev/null || return 0
	# Only a stop from a trusted source (activity_bus.trusted_cancel_target) names a task; a skill's stop
	# handler (src/stop_hooks.py) may take it and rule it, else it is cancelled at once.
	local py="${SUTANDO_PY_BIN:-python3}" hooks="$(dirname "$bus")/stop_hooks.py"
	( target="$("$py" "$bus" stop-target --task-file "$task_file" 2>/dev/null)"
	[ -n "$target" ] || exit 0
	if "$py" "$hooks" "$target" --tasks-dir "${TASKS_DIR_ABS:-$TASKS_DIR}" --control-file "$task_file" >/dev/null; then
		"$py" "$bus" stop-requested --task-id "$target" >/dev/null 2>&1
	else
		"$py" "$bus" transition CANCELLED --task-id "$target" --reason "cancel requested" >/dev/null 2>&1
	fi & ) || true
	return 0
}
queued_activity_row() { activity_transition QUEUED "$1"; activity_cancel_target "$1"; }
# The second line of a dispatch, only when other tasks are waiting: `QUEUE: <n> pending after this`.
# The TASK_FILE line above it is byte-identical either way; the Monitor batches both into one
# notification. Synchronous (the count belongs to this dispatch), but never fatal and never a line
# it cannot vouch for: no counter, no python, a non-number — nothing is printed.
# With `again`, a core task that a session was told about before and that is still open gets a NOTE line first: a
# standby and the session's own watcher both announce it. A worker's router marks a task before the worker hears of it.
queue_line() {
	local filename="$1" task_file n ask=()
	task_file="$(_activity_task_file "$filename")"
	[ -n "$task_file" ] && [ -f "$task_file" ] || return 0
	[ -z "${2:-}" ] || [ -n "${SUTANDO_INSTANCE_ID:-}" ] || ask=(--again)
	local q="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/task_queue.py"
	[ -f "$q" ] || return 0
	# The count is what waits in THIS watcher's inbox: a worker's delivery folder holds its own
	# queue, while the payload it resolved to lives in the core's tasks/ beside everyone's.
	local inbox=()
	[ -z "${TASKS_DIR_ABS:-}" ] || inbox=(--inbox "$TASKS_DIR_ABS")
	n="$("${SUTANDO_PY_BIN:-python3}" "$q" waiting --task-file "$task_file" ${inbox[@]+"${inbox[@]}"} ${ask[@]+"${ask[@]}"} 2>/dev/null)" || return 0
	n="${n%$'\r'}"
	case "$n" in
		*' again')
			# The task-watch Mod passes on exactly this line (AGAIN_LINE in its register.ts).
			printf 'NOTE: you may already be working on this task. If you are, go on and do not start it a second time. If not, do it now.\n'
			n="${n% again}" ;;
	esac
	case "$n" in ''|*[!0-9]*) return 0 ;; esac
	[ "$n" -gt 0 ] && printf 'QUEUE: %s pending after this\n' "$n"
	return 0
}
# SUTANDO_ANNOUNCE_GENERATION=1 (set by the Codex app-server seat for its own watcher child): every
# TASK_FILE line is preceded by `TASK_GENERATION: <name> <dev> <ino> <size> <mtime_ns>`, the file the
# watcher read BEFORE it routed the task, or `<name> -` when it has none. Unset, nothing is printed and
# every line is byte-identical to before. The reader runs only a file that still matches.
task_file_generation() {
	[ "${SUTANDO_ANNOUNCE_GENERATION:-}" = 1 ] || return 0
	"${SUTANDO_PY_BIN:-python3}" -c 'import os, sys
s = os.stat(sys.argv[1])
print(s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns)' "$1" 2>/dev/null || true
}
generation_line() {
	[ "${SUTANDO_ANNOUNCE_GENERATION:-}" = 1 ] || return 0
	local name="${1##*/}" gen="-"
	if [ "${DECISION_GENERATION_NAME:-}" = "$name" ] && [ -n "${DECISION_GENERATION:-}" ]; then gen="$DECISION_GENERATION"; fi
	printf 'TASK_GENERATION: %s %s\n' "$name" "$gen"
}
# SUTANDO_ANNOUNCED_LOG (a notifier sets it for its own watcher) gets every announcement just before it is sent, so that
# the reader can tell which one never reached it. A log that cannot be written stops nothing.
note_announced() {
	[ -z "${SUTANDO_ANNOUNCED_LOG:-}" ] || printf 'TASK_FILE: %s\n' "$1" 2>/dev/null >> "$SUTANDO_ANNOUNCED_LOG" || true
}
emit_task_file() {
	local filename="$1"
	queued_activity_row "$filename"
	{ generation_line "$filename" && note_announced "$filename" && printf 'TASK_FILE: %s\n' "$filename" && queue_line "$filename"; } >&9 && { activity_transition RUNNING "$filename"; return 0; }
	echo "watch-tasks-stream: FAILED to emit TASK_FILE for $filename on fd 9 (rc=$?); the task file is written but the live core was not told" >&2
	return 0
}

# The handler-failed fallback, NOT a shutdown emit: it runs in normal drain on
# real stdout, so it must not borrow the shutdown emitter's fd 9.
# The watcher's ordinary dispatch: QUEUED was marked once by dispatch_task; here the live core is told
# (the printf failing means stdout is gone and the watcher exits, as before) and RUNNING follows.
emit_dispatch_task_file() {
	local filename="$1"
	generation_line "$filename" || exit 0
	note_announced "$filename"
	printf 'TASK_FILE: %s\n' "$filename" || exit 0
	queue_line "$filename" again
	activity_transition RUNNING "$filename"
}

emit_fallback_task_file() {
	local filename="$1"
	queued_activity_row "$filename"
	generation_line "$filename" && note_announced "$filename" && printf 'TASK_FILE: %s\n' "$filename" && { queue_line "$filename"; activity_transition RUNNING "$filename"; return 0; }
	echo "watch-tasks-stream: FAILED to emit TASK_FILE for $filename on stdout after a handler fallback (rc=$?); the fallback file is written but the live core was not told" >&2
	return 0
}
