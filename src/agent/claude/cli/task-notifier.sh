#!/bin/bash
# External task-file-injection notifier for the Claude Code core, matching
# Codex/agy's tmux-injection shape — a standby path alongside self-arm via Monitor.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/../../../.." && pwd)"
TMUX_SOCKET="${SUTANDO_TMUX_SOCKET:-/tmp/sutando-tmux.sock}"
SESSION="${SUTANDO_TMUX_SESSION:-sutando-core}"
# The core's window in that session; a heal may place it off index 0.
CORE_WINDOW="${SUTANDO_TMUX_WINDOW:-0}"
# The pane itself when the launcher named it: an index can be reused, a pane id cannot.
TARGET="${SUTANDO_TMUX_PANE:-$SESSION:$CORE_WINDOW}"
if [ -n "${SUTANDO_TASKS_DIR:-}" ]; then
  TASKS_DIR="${SUTANDO_TASKS_DIR/#\~/$HOME}"
else
  TASKS_DIR="$(bash "$REPO/scripts/sutando-config.sh" workspace)/tasks"
fi
# ONE canonical workspace root for everything workspace-owned (receipts,
# claims): a separate task inbox must never redefine it.
WORKSPACE_DIR="${SUTANDO_WORKSPACE_DIR:-$(dirname "$TASKS_DIR")}"
RESULTS_DIR="${SUTANDO_RESULTS_DIR:-$WORKSPACE_DIR/results}"
# Same base + suffix as watch-tasks-stream.sh's own CLAIMS_DIR; only
# staged_prompt_is_ambiguous() still reads it, to disambiguate a staged prompt.
CLAIMS_DIR="$WORKSPACE_DIR/state/task-event-handler-claims"
# The pool router's hand-off sentinels (task_dispatch.worker_holds); a routed task stays in tasks/.
DELIVERIES_DIR="$WORKSPACE_DIR/deliveries"
# Durable at-most-once record of a submitted prompt, per core incarnation.
INFLIGHT_DIR="$WORKSPACE_DIR/state/task-notifier-inflight"
# Same marker shape: which core incarnation this notifier left a cut-short paste in.
PARTIAL_DIR="$WORKSPACE_DIR/state/task-notifier-partial-paste"
# Windows-only helpers. A tree without the file (macOS, Linux) launches as it always did.
if [ -r "$REPO/src/agent/host-proc.sh" ]; then
  # shellcheck source=../../host-proc.sh
  . "$REPO/src/agent/host-proc.sh"
else
  sutando_host_windows() { return 1; }
fi
WINDOWS=""
if sutando_host_windows; then
  WINDOWS=1
  source "$REPO/src/composer-keys.sh"
  TARGET="${SUTANDO_TMUX_PANE:-=$SESSION:$CORE_WINDOW}"
fi
# shellcheck source=../../../../scripts/python-binary.sh
. "$REPO/scripts/python-binary.sh"
# shellcheck source=../../../line-lock.sh
. "$REPO/src/line-lock.sh"
# shellcheck source=../../../window-rows.sh
. "$REPO/src/window-rows.sh"
. "$REPO/src/stop-child.sh"
. "$REPO/src/bounded-wait.sh"
. "$REPO/src/read-event.sh"
NOTIFIER_PY="$(require_python "$REPO" "resolve task priority and pane state")" || exit 1
DISPATCH_PY="$REPO/src/delivery/task_dispatch.py"
PANE_GATE_PY="$REPO/src/delivery/pane_gate.py"
# A long single-line prompt wraps past the pane's own height, scrolling its
# leading marker into scrollback -- capture-pane -p alone never sees it.
CAPTURE_SCROLLBACK_LINES="${SUTANDO_NOTIFIER_CAPTURE_SCROLLBACK_LINES:-2000}"
POLL_INTERVAL="${SUTANDO_NOTIFIER_POLL_INTERVAL:-0.5}"
# How often a submitted task is checked for its result. Each look starts three processes, which is
# slow on Windows: there the default is 2 s, so the next queued task may wait that much longer.
if sutando_host_windows; then
  RESULT_POLL_INTERVAL="${SUTANDO_NOTIFIER_RESULT_POLL_INTERVAL:-${SUTANDO_NOTIFIER_POLL_INTERVAL:-2}}"
else
  RESULT_POLL_INTERVAL="$POLL_INTERVAL"   # every other host: the one interval, as before
fi
# How long to wait for another sender's line, or a person taking the keyboard, before leaving the task queued.
LINE_WAIT="${SUTANDO_NOTIFIER_LINE_WAIT:-10}"
# One tmux write past ~1 KB reaches the CLI as only its tail (measured: 1022 bytes),
# so a paste goes in chunks well below that, each read back before the next.
PASTE_CHUNK=256
COMPLETION_TIMEOUT="${SUTANDO_NOTIFIER_COMPLETION_TIMEOUT:-3600}"
CORE_READY_TIMEOUT="${SUTANDO_NOTIFIER_CORE_READY_TIMEOUT:-300}"
# Under the Windows multiplexer C-m arrives as a Ctrl+M key event, which a CLI may not take for Enter.
SUBMIT_KEY=C-m
if sutando_host_windows; then SUBMIT_KEY=Enter; fi
# Submit verification: re-press C-m while the prompt is still staged in the
# composer and no result has appeared. See deliver_prompt.
SUBMIT_RETRIES="${SUTANDO_NOTIFIER_SUBMIT_RETRIES:-6}"
SUBMIT_CONFIRM_TIMEOUT="${SUTANDO_NOTIFIER_SUBMIT_CONFIRM_TIMEOUT:-5}"
# A queued task with nothing left to re-trigger it (composer busy, staging
# failed) would otherwise wait forever for an unrelated wake. See the main loop.
RETRY_POLL_SEC="${SUTANDO_NOTIFIER_RETRY_POLL_SEC:-30}"
# Consecutive composer-not-empty refusals before the owner is told; only they can clear it.
COMPOSER_BLOCK_ESCALATE_AFTER="${SUTANDO_NOTIFIER_COMPOSER_BLOCK_ESCALATE_AFTER:-4}"
# Per instance: pool workers share this workspace but each types into its own pane. Owner: util_paths.
# Empty when unresolvable; note_composer_block then alerts from memory instead of counting.
COMPOSER_BLOCK_FILE="$("$NOTIFIER_PY" "$REPO/src/util_paths.py" composer-block-path "$WORKSPACE_DIR/state" 2>/dev/null)" || COMPOSER_BLOCK_FILE=""
# "incarnation filename" already alerted by this process when the record cannot be written.
COMPOSER_BLOCK_ALERTED=""
# What stands in the way: `text` in the input box, or a `window` that shows something else.
BLOCKED_BY=text
watcher_pid=""
event_dir=""
# FIFO of announced-but-unresolved filenames, as marker files (oldest mtime =
# head) -- not a bash array, since bash 3.2's `set -u` errors on an empty one.
queue_dir=""

stop_watcher() {
  [ -n "$watcher_pid" ] || return 0
  # 30 s outlasts the watcher's slowest step, a handler bounded at 10 s.
  stop_child_group "$watcher_pid" 30 log_notifier || true
  watcher_pid=""
}

# The supervisor stops this notifier with TERM once a session watcher is ready;
# say which ending this is, so the log answers "how often was the standby needed".
# The standby watcher yields to a session watcher it sees before that watcher
# has stamped, so "ready" is re-polled briefly before an ending is called a loss.
# $2 = how many times to ask. On a SIGNAL the answer is asked once: the
# supervisor sends TERM precisely because role-present already said yes, and a
# handler that polls for seconds delays cleanup_notifier past its killer's patience.
standby_end_log() {
  local i v="" tries="${2:-10}"
  for i in $(seq 1 "$tries"); do
    # rc 2 is "the process table could not be read", and under `set -e` a bare
    # assignment from it would end the notifier instead of logging its ending.
    v="$("$NOTIFIER_PY" "$REPO/src/watcher_identity.py" role-present session --inbox "$TASKS_DIR" --ready "$WORKSPACE_DIR/state" 2>/dev/null)" || v="unknown"
    [ "$v" = "yes" ] && break
    sleep 0.5
  done
  if [ "$v" = "yes" ]; then
    log_notifier "standby stood down for $TASKS_DIR ($1): a session-role watcher is ready"
  else
    log_notifier "standby ended for $TASKS_DIR ($1) with no session-role watcher ready"
  fi
}
trap 'exit 0' HUP INT TERM

cleanup_notifier() {
  trap '' HUP INT TERM  # the supervisor repeats its TERM until this process is gone
  # Bash leaves the alarm of the `read -t` a signal interrupted armed, and crashes or spins when it fires in here; this ends it.
  IFS= read -r -t 1 _ < /dev/null || true
  # The watcher goes FIRST: the ending is logged from here, and a probe that ran
  # before the watcher was stopped would delay its kill past a caller's patience.
  [ -z "${WINDOWS:-}" ] || line_cleanup
  stop_watcher
  # Only the hand-off waits (the standby yields before the session watcher has
  # stamped); asking once elsewhere keeps this notifier's own exit prompt.
  restore_window
  [ -n "${STANDBY_LOGGED:-}" ] || { STANDBY_LOGGED=1
    standby_end_log "${STANDBY_END_WHY:-notifier exiting}" "${STANDBY_END_TRIES:-1}"; }
  if [ -n "$event_dir" ]; then
    rm -f "$event_dir/events" "$event_dir/announced" "$event_dir/announced.read"
    rm -rf "$event_dir/queue" 2>/dev/null || true
    rmdir "$event_dir" 2>/dev/null || true
  fi
}
trap cleanup_notifier EXIT
trap 'exit 143' TERM
trap 'exit 130' INT
log_notifier() {
  local msg="task-notifier: $*" dir
  dir="$WORKSPACE_DIR/logs"
  [ -d "$dir" ] && printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$msg" >>"$dir/claude-task-notifier.log" 2>/dev/null
  printf '%s\n' "$msg" >&2
}

write_composer_block() {
  local tmp
  [ -n "$COMPOSER_BLOCK_FILE" ] || return 1
  # mv onto a directory moves INTO it and reports success.
  [ ! -d "$COMPOSER_BLOCK_FILE" ] || return 1
  mkdir -p "$(dirname "$COMPOSER_BLOCK_FILE")" 2>/dev/null || true
  tmp="$(mktemp "$COMPOSER_BLOCK_FILE.XXXXXX" 2>/dev/null)" || return 1
  if printf '%s\n' "$1" >"$tmp" 2>/dev/null && mv -f "$tmp" "$COMPOSER_BLOCK_FILE" 2>/dev/null; then
    return 0
  fi
  rm -f "$tmp" 2>/dev/null || true
  return 1
}

clear_composer_block() {
  local _n _incarnation filename _state
  [ -n "$COMPOSER_BLOCK_FILE" ] || return 0
  if read -r _n _incarnation filename _state 2>/dev/null <"$COMPOSER_BLOCK_FILE" && [ -n "$filename" ]; then
    settle_owner_block_notice "$filename"      # no longer true
  fi
  rm -f "$COMPOSER_BLOCK_FILE" 2>/dev/null \
    || log_notifier "could not clear composer-block record $COMPOSER_BLOCK_FILE; continuing"
}

# One line in the owner's DM (src/owner_notice.py), once per task whichever core it waits for; 0 once it is known to have arrived.
owner_block_notice() {
  local episode="$1" whose="my" said; shift
  [ -z "${SUTANDO_INSTANCE_ID:-}" ] || whose="worker ${SUTANDO_INSTANCE_ID:0:8}'s"
  said="There's text in $whose input box that wasn't sent, so a task is waiting. Look at $whose window and send or clear it."
  [ "$BLOCKED_BY" = text ] || said="$whose window shows a question or a menu, so a task is waiting. Have a look at it."
  [ $# -gt 0 ] || set -- --message "$(printf '%s' "${said:0:1}" | tr '[:lower:]' '[:upper:]')${said:1}"
  run_bounded 10 -- "$NOTIFIER_PY" "$REPO/src/owner_notice.py" --workspace "$WORKSPACE_DIR" --key "composer-block-${SUTANDO_INSTANCE_ID:-core}" \
    --episode "$episode" "$@" >/dev/null 2>&1
}

# What has arrived is kept as said, so that the task is never told twice; what has not is taken back.
settle_owner_block_notice() {
  if owner_block_notice "$1" --message ""; then owner_block_notice "$1" --ack || true
  else owner_block_notice "$1" --forget || true; fi
}

alert_composer_block() {
  if [ -n "${3:-}" ]; then notifier_delivery_notice "$3" "$4"; return; fi
  local what="Text in the Sutando ${SUTANDO_INSTANCE_ID:-core} composer is blocking task delivery. Look at it, and clear it to resume."
  if [ "$BLOCKED_BY" = text ]; then
    log_notifier "delivery blocked: text in the ${SUTANDO_INSTANCE_ID:-core} composer has held $1 for $2 consecutive attempts; clear the composer to resume (Enter would submit it as it is)"
  else
    what="A question or a menu in the Sutando ${SUTANDO_INSTANCE_ID:-core} window is blocking task delivery. Have a look at it."
    log_notifier "delivery blocked: a question or a menu in the ${SUTANDO_INSTANCE_ID:-core} window has held $1 for $2 consecutive attempts"
  fi
  command -v osascript >/dev/null 2>&1 || return 0
  # Advisory only: backgrounded, then TERM->KILL so an osascript ignoring TERM cannot outlive it.
  (
    bash "$REPO/src/macos-notify.sh" "$what" &
    op=$!
    (
      trap 'kill "$s" 2>/dev/null || true; exit 0' TERM
      sleep 2 & s=$!
      wait "$s" || true
      kill -TERM "$op" 2>/dev/null || true
      sleep 1
      kill -KILL "$op" 2>/dev/null || true
    ) &
    wd=$!
    wait "$op" 2>/dev/null || true
    kill -TERM "$wd" 2>/dev/null || true
    wait "$wd" 2>/dev/null || true
  ) >/dev/null 2>&1 &
}

# Record "n incarnation filename [alerted|told]", keyed so the count spans --event runs and retries.
# Persist before alerting; at-least-once: a lost "alerted" write may repeat the alert.
note_composer_block() {
  local filename="$1" incarnation="$2" n=0 alerted="" rec_n rec_inc rec_file rec_alerted
  if [ -n "$COMPOSER_BLOCK_FILE" ] \
     && read -r rec_n rec_inc rec_file rec_alerted 2>/dev/null <"$COMPOSER_BLOCK_FILE" \
     && [ "$rec_inc" = "$incarnation" ] && [ "$rec_file" = "$filename" ]; then
    case "$rec_n" in ''|*[!0-9]*) ;; *) n="$rec_n" ;; esac
    case "$rec_alerted" in alerted|told) alerted="$rec_alerted" ;; esac
  elif [ "${rec_file:-$filename}" != "$filename" ]; then
    settle_owner_block_notice "$rec_file"
  fi
  n=$((n + 1))
  if [ "$alerted" = alerted ] && owner_block_notice "$filename"; then
    owner_block_notice "$filename" --ack && alerted=told
  fi
  if write_composer_block "$n $incarnation $filename${alerted:+ $alerted}"; then
    [ -z "$alerted" ] && [ "$n" -ge "$COMPOSER_BLOCK_ESCALATE_AFTER" ] || return 0
    alert_composer_block "$filename" "$n"
    owner_block_notice "$filename" || true
    write_composer_block "$n $incarnation $filename alerted" \
      || log_notifier "could not record the composer-block alert for $filename; it may repeat"
    return 0
  fi
  log_notifier "could not persist composer-block count for $filename (${COMPOSER_BLOCK_FILE:-path unresolved}); alerting now"
  [ "$COMPOSER_BLOCK_ALERTED" = "$incarnation $filename" ] && return 0
  COMPOSER_BLOCK_ALERTED="$incarnation $filename"
  alert_composer_block "$filename" "$n"
  owner_block_notice "$filename" || true
}

# A lost line waits for a draft outside the queue; the owner hears of it as of a queued one. The queue counts its own.
lost_line_meets_draft() {
  local incarnation
  [ -z "$(ls "$queue_dir" 2>/dev/null)" ] || return 0
  incarnation="$(core_incarnation)"
  [ -z "$incarnation" ] || note_composer_block "$1" "$incarnation"
}

# Completion detection is src/delivery/task_dispatch.py's contract, shared
# with Codex and agy.
has_result() {
  local filename="$1"
  "$NOTIFIER_PY" "$DISPATCH_PY" has-result "$RESULTS_DIR" "$filename" || return 1
  if [ -n "${WINDOWS:-}" ]; then
    line_answered "$filename"
    notifier_finished "$filename" || true
  else
    "$NOTIFIER_PY" "$DISPATCH_PY" inflight-clear "$INFLIGHT_DIR" "$filename" || true
  fi
  return 0
}

# Every pane predicate has a TEXT form so one snapshot can be judged for healthy
# and composer-empty at once -- two separate reads are two races.

# core-input-watch.py owns Claude's pane-state patterns; $2 names the predicate.
pane_text_ciw() {
  printf '%s' "$1" | "$NOTIFIER_PY" -c '
import importlib.util, sys
spec = importlib.util.spec_from_file_location("core_input_watch", sys.argv[1])
ciw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ciw)
sys.exit(0 if getattr(ciw, sys.argv[2])(sys.stdin.read()) else 1)
' "$REPO/src/core-input-watch.py" "$2"
}

# Healthy = the pane accepts input. One verdict from src/delivery/pane_gate.py,
# the gate every notifier shares: an abnormal banner (parked or retrying, via
# cli_wedge) or a dialog holds; a running turn still accepts (it queues).
pane_text_is_healthy() {
  [ -n "$1" ] || return 1
  printf '%s' "$1" | "$NOTIFIER_PY" "$PANE_GATE_PY" healthy --runtime claude --workspace "$WORKSPACE_DIR" --socket "$TMUX_SOCKET" --session "$SESSION" --probe >/dev/null 2>&1
}

pane_text_composer_is_empty() {
  [ -n "$1" ] || return 1
  pane_text_ciw "$1" _composer_is_empty
}

core_pane_is_healthy() {
  local pane
  pane="$(tmux -S "$TMUX_SOCKET" capture-pane -p -J -t "$TARGET" 2>/dev/null)" || return 1
  pane_text_is_healthy "$pane"
}

# The pane is the only witness; the core's own status file is a self-report that
# is stale or absent in exactly the moments this path serves.
core_is_healthy() {
  core_pane_is_healthy
}

# The exact pane, not the session: a sibling window can outlive the core. tmux
# answers a dead pane in a live session with rc 0 and a BLANK id, so the id must
# be non-empty and, when a pane was declared, that exact pane.
target_pane_is_live() {
  local id
  id="$(tmux -S "$TMUX_SOCKET" display-message -p -t "$TARGET" '#{pane_id}' 2>/dev/null)" || return 1
  [ -n "$id" ] || return 1
  [ -z "${SUTANDO_TMUX_PANE:-}" ] || [ "$id" = "${SUTANDO_TMUX_PANE##*.}" ]
}

wait_for_core_healthy() {
  local started
  started="$(date +%s)"
  while ! core_is_healthy; do
    settle_left_text
    target_pane_is_live || return 1
    if [ $(( $(date +%s) - started )) -ge "$CORE_READY_TIMEOUT" ]; then
      log_notifier "core did not become healthy within ${CORE_READY_TIMEOUT}s"
      return 1
    fi
    sleep "$POLL_INTERVAL"
  done
}

# The TARGET PANE's own limit/size (#{history_limit} is fixed at pane creation;
# the global option can move without it), never `show-options -g`. Empty on failure.
pane_history_field() {
  local v
  v="$(tmux -S "$TMUX_SOCKET" display-message -p -t "$TARGET" "#{$1}" 2>/dev/null)"
  case "$v" in ''|*[!0-9]*) printf '' ;; *) printf '%s' "$v" ;; esac
}

# min(our env cap, the pane's real retained limit); the env cap alone when unreadable.
effective_scrollback_lines() {
  local limit
  limit="$(pane_history_field history_limit)"
  if [ -n "$limit" ] && [ "$limit" -lt "$CAPTURE_SCROLLBACK_LINES" ]; then printf '%s' "$limit"
  else printf '%s' "$CAPTURE_SCROLLBACK_LINES"; fi
}

# Scrollback (-S), not just the visible screen: a wrapped prompt taller than
# the pane pushes its marker off-screen, past what any `tail` can recover.
capture_raw() {
  tmux -S "$TMUX_SOCKET" capture-pane -p -J -S "-$(effective_scrollback_lines)" -t "$TARGET" 2>/dev/null
}

capture_tail() {
  capture_raw | sed '/^[[:space:]]*$/d'
}

# The visible screen only: a banner is live when it is on screen, and an error
# that scrolled off is history however small the pane.
capture_view_esc() {
  tmux -S "$TMUX_SOCKET" capture-pane -p -e -J -t "$TARGET" 2>/dev/null
}

# What src/read-event.sh reads before it makes a lost line good.
CORE_RUNTIME=claude
core_screen() { capture_view_esc; }

strip_sgr() {
  LC_ALL=C sed $'s#\x1b\\[[0-9;?]*[ -/]*[@-~]##g'
}

# The prompt row's own text, dewrapped -- src/delivery/pane_gate.py's
# composer_text() owns the parse (glyph, box frame, footer/tip rows) so
# exact-equality never sees the status bar or a stale marker.
composer_text() {
  printf '%s' "$1" | "$NOTIFIER_PY" "$PANE_GATE_PY" composer-text --runtime claude 2>/dev/null || true
}

squeeze() { tr -d '[:space:]'; }

# The frame below the box (closing rule, footer) is off screen: the box is cut by the screen.
pane_frame_is_cut() {
  [ "$(printf '%s' "$1" | "$NOTIFIER_PY" "$PANE_GATE_PY" composer-frame --runtime claude 2>/dev/null)" = "cut" ]
}

# Staged = the composer holds EXACTLY our prompt (never our marker as a substring: owner
# text mixed in would match that); whitespace ignored (the box word-wraps and indents).
prompt_is_staged() {
  [ "$(composer_text "$1" | squeeze)" = "$(printf '%s' "$2" | squeeze)" ]
}

# The composer still carries our prompt at all (exactly, or with owner text mixed in).
# False once it left: submitted, or queued behind a running turn.
composer_holds_prompt() {
  case "$(composer_text "$1" | squeeze)" in *"$(printf '%s' "$2" | squeeze)"*) return 0 ;; esac
  return 1
}

# A paste cut short: the composer holds a proper tail of our prompt shorter than one
# chunk. Not ours to submit; typing over it would only append.
composer_is_cut_prompt() {
  local c p
  c="$(composer_text "$1" | squeeze)"; p="$(printf '%s' "$2" | squeeze)"
  [ "${#c}" -ge 12 ] && [ "${#c}" -lt "$PASTE_CHUNK" ] && [ "$c" != "$p" ] || return 1
  case "$p" in *"$c") return 0 ;; esac
  return 1
}

# Byte lengths of the chunks: at most PASTE_CHUNK bytes each, cut only between characters.
chunk_lengths() {
  printf '%s' "$1" | "$NOTIFIER_PY" -c '
import sys
cap = int(sys.argv[1]); out = []; cur = 0
for ch in sys.stdin.buffer.read().decode("utf-8", "surrogateescape"):
    n = len(ch.encode("utf-8", "surrogateescape"))
    if cur and cur + n > cap:
        out.append(cur); cur = 0
    cur += n
if cur:
    out.append(cur)
print(" ".join(map(str, out)))' "$PASTE_CHUNK"
}

# Our text as it stood before its last chunk: a chunk's last spaces are typed with the next one. Empty for a single chunk.
text_before_last_chunk() {
  local n last=0 text LC_ALL=C
  for n in $(chunk_lengths "$1"); do last="$n"; done
  text="${1:0:$((${#1} - last))}"
  printf '%s' "${text%"${text##*[! ]}"}"
}

# The ONE test admitting a non-empty composer: exactly the prompt's first chunks (maybe all),
# AND this notifier recorded a cut-short paste of $1 into this incarnation. Prints the offset.
composer_resume_offset() {
  local filename="$1" prompt="$2" incarnation="$3" raw="$4" c i=0 n prefix
  c="$(composer_text "$raw" | squeeze)"
  [ -n "$c" ] || return 1
  [ -n "$incarnation" ] || return 1
  "$NOTIFIER_PY" "$DISPATCH_PY" inflight-live "$PARTIAL_DIR" "$filename" "$incarnation" || return 1
  for n in $(chunk_lengths "$prompt"); do
    i=$((i + n))
    prefix="$(LC_ALL=C; printf '%s' "${prompt:0:$i}")"
    if [ "$(printf '%s' "$prefix" | squeeze)" = "$c" ]; then printf '%s' "$i"; return 0; fi
  done
  return 1
}

# True only when $1 is an exact prefix of $2 through a verified chunk boundary,
# plus a trailing SUFFIX of the next chunk -- never a match anywhere inside it.
leftover_is_dropped_bytes() {
  "$NOTIFIER_PY" -c '
import sys
leftover_raw, prompt_raw, cap = sys.argv[1], sys.argv[2], int(sys.argv[3])
MIN_TAIL = 8  # a fuzzy tail shorter than this matches almost any chunk by luck (measured: 1-3 chars do)

def squeeze(s):
    return "".join(c for c in s if not c.isspace())

bounds = [0]
cur = 0
for ch in prompt_raw:
    n = len(ch.encode("utf-8", "surrogateescape"))
    if cur and cur + n > cap:
        bounds.append(bounds[-1] + cur)
        cur = 0
    cur += n
bounds.append(bounds[-1] + cur)

leftover = squeeze(leftover_raw)
ok = False
for k in range(len(bounds) - 1):
    a, b = bounds[k], bounds[k + 1]
    exact_prefix = squeeze(prompt_raw[:a])
    if not leftover.startswith(exact_prefix):
        continue
    rest = leftover[len(exact_prefix):]
    if rest == "" or (len(rest) >= MIN_TAIL and squeeze(prompt_raw[a:b]).endswith(rest)):
        if len(sys.argv) > 4:
            tail = prompt_raw[a:b].rstrip(" ")
            start = len(tail)
            while start and len(squeeze(tail[start:])) < len(rest):
                start -= 1
            print((prompt_raw[:a] + tail[start:]).rstrip(" "), end="")
        ok = True
        break
sys.exit(0 if ok else 1)
' "$1" "$2" "$3" ${WINDOWS:+"$WINDOWS"}
}

# $3 = composer text the caller already proved is ours (leftover_is_dropped_bytes);
# never pass through unchecked composer text.
note_partial_paste() {
  printf '%s' "${3-}" | "$NOTIFIER_PY" "$DISPATCH_PY" partial-mark "$PARTIAL_DIR" "$1" "$2" \
    || log_notifier "could not record the cut-short paste of $1; the next attempt will not resume it"
}

clear_partial_paste() {
  "$NOTIFIER_PY" "$DISPATCH_PY" inflight-clear "$PARTIAL_DIR" "$1" || true
}

# True only when the composer's CURRENT content is, whitespace aside, exactly the text
# note_partial_paste recorded for this filename and incarnation -- i.e. this garbled,
# non-boundary leftover is provably this notifier's own failed chunk, not a human draft,
# because nothing else is ever written under this key. A cut box never qualifies: a
# capture that cannot show the whole composer cannot prove what the whole thing is.
composer_matches_own_leftover() {
  local filename="$1" incarnation="$2" raw="$3" c recorded
  pane_frame_is_cut "$raw" && return 1
  c="$(composer_text "$raw")"
  [ -n "$c" ] || return 1
  [ -n "$incarnation" ] || return 1
  recorded="$("$NOTIFIER_PY" "$DISPATCH_PY" partial-leftover "$PARTIAL_DIR" "$filename" "$incarnation")" || return 1
  [ -n "$recorded" ] || return 1
  [ "$(printf '%s' "$c" | squeeze)" = "$(printf '%s' "$recorded" | squeeze)" ] || return 1
  OWN_LEFTOVER="$recorded"
}

# Delete exactly the composer's own current content, one character at a time (never a
# line-kill or select-all: those are terminal-dependent and some would reach past the
# composer). Verifies empty afterward; a caller that got here already proved via
# composer_matches_own_leftover that every one of these characters is this notifier's.
clear_own_leftover() {
  local filename="$1" raw="$2" n text waited=0
  if [ -n "${WINDOWS:-}" ]; then
    text="${OWN_LEFTOVER:-$(composer_text "$raw")}"
    look "$text" clear || return 1
    n="$COUNT"
  else
    text="$(composer_text "$raw")"
    n="$(printf '%s' "$text" | "$NOTIFIER_PY" -c \
      'import sys; sys.stdout.write(str(len(sys.stdin.buffer.read().decode("utf-8", "surrogateescape"))))')"
  fi
  case "$n" in ''|*[!0-9]*) return 1 ;; esac
  [ "$n" -gt 0 ] || return 0
  log_notifier "erasing $n char(s) recorded as $filename's own leftover, about to clear: $text"
  if [ -n "${WINDOWS:-}" ]; then
    erase_text "$text" || return 1
  else
    bash "$REPO/src/tmux-pane-keys.sh" --python "$NOTIFIER_PY" -S "$TMUX_SOCKET" -t "$TARGET" -- -N "$n" BSpace 2>/dev/null || { log_notifier "clearing $filename failed (rc $?)"; return 1; }
  fi
  # A real CLI renders N backspaces over several redraws, not instantly (measured
  # live) -- polls instead of reading once; still fails closed past the budget.
  while [ -n "$(composer_text "$(capture_raw)")" ]; do
    waited=$((waited + 1))
    [ "$waited" -lt "$SUBMIT_CONFIRM_TIMEOUT" ] || return 1
    sleep "$POLL_INTERVAL"
  done
}

# Type the prompt in chunks (bytes under LC_ALL=C: the 1022 limit is bytes), each read back
# EXACTLY before the next; the first chunk that does not read back ends it, and that is final.
# $3 = byte offset already in the composer (a chunk boundary): typing resumes there.
type_prompt() {
  local prompt="$1" filename="$2" start="${3:-0}" i=0 n typed="" chunk arg cap noted="" t0 record="$PARTIAL_DIR/$2" before="$PARTIAL_DIR/.$2.before" LC_ALL=C
  typed="${prompt:0:$start}"
  if [ -n "${WINDOWS:-}" ]; then typed="${typed%"${typed##*[! ]}"}"; fi
  # Nothing new in the box yet: what an earlier try typed may still come.
  if [ -n "${WINDOWS:-}" ] && [ -n "$typed" ]; then
    IN_BOX="$typed"; LINE_FILE="$filename"
    noted="$("$NOTIFIER_PY" "$DISPATCH_PY" partial-leftover "$PARTIAL_DIR" "$filename" "$incarnation")" || noted=""
    case "$noted" in "$typed"*) ;; *) noted="" ;; esac
    t0=$SECONDS
    # The notifier before this one may have been killed right after its key: that chunk is not typed twice.
    while [ "${#noted}" -gt "${#typed}" ] && [ $((SECONDS - t0)) -lt "$DRAW_S" ]; do
      if look "$noted" dialog; then
        IN_BOX="$noted"; WHY="its last chunk was only drawn now"
        return 2
      fi
      sleep "$STEP"
    done
  fi
  for n in $(chunk_lengths "$prompt"); do
    if [ "$i" -lt "$start" ]; then i=$((i + n)); continue; fi
    chunk="${prompt:$i:$n}"; i=$((i + n))
    # Captures omit trailing spaces. Send them with the next chunk so the prefix can be proved exactly.
    if [ -n "${WINDOWS:-}" ]; then
      chunk="${prompt:${#typed}:$((i - ${#typed}))}"
      chunk="${chunk%"${chunk##*[! ]}"}"
      [ -n "$chunk" ] || continue
      if stop_asked; then return 2; fi
    fi
    # tmux reads a trailing ';' as its command separator; '\;' is how one sends it.
    arg="$chunk"; case "$arg" in *';') arg="${arg%;}\;" ;; esac
    if [ -n "${WINDOWS:-}" ]; then
      rm -f "$before" || true
      if [ -z "$typed" ] && [ -f "$record" ]; then cp -p "$record" "$before" || true; fi
      # Recorded before the key: a notifier that is killed right after it can note nothing.
      note_partial_paste "$filename" "$incarnation" "$typed$chunk"
      if ! key_when "$typed" dialog "" -l -- "$arg"; then
        log_notifier "typing $filename withheld: $WHY"
        # Only the prefix read back before the refusal is ours. Never claim a changed box as a dropped chunk.
        # What an earlier try typed may still be on its way, so its record stays as it was.
        if [ "${#noted}" -gt "${#typed}" ]; then
          note_partial_paste "$filename" "$incarnation" "$noted"
        elif [ -n "$typed" ]; then
          note_partial_paste "$filename" "$incarnation" "$typed"
        elif [ ! -f "$before" ] || ! mv -f "$before" "$record"; then
          clear_partial_paste "$filename"
        fi
        return 2
      fi
      rm -f "$before" || true
      IN_BOX="$typed$chunk"; LINE_FILE="$filename"; UNWANTED=""
      if [ "$i" = "${#prompt}" ] && [ "$filename" != "nudge-$SESSION" ]; then
        notifier_prompt_marker staged-mark "$filename" "$prompt" "$incarnation" || return 2
      fi
    else
      bash "$REPO/src/tmux-pane-keys.sh" --python "$NOTIFIER_PY" -S "$TMUX_SOCKET" -t "$TARGET" -- -l -- "$arg" || log_notifier "typing $filename failed (rc $?)"
    fi
    typed="$typed$chunk"
    sleep "$POLL_INTERVAL"
    cap="$(capture_raw)" || cap=""
    if pane_frame_is_cut "$cap"; then
      log_notifier "the composer box runs off the screen for $filename even after growing the window; its end cannot be read (failing closed)"
      return 1
    fi
    prompt_is_staged "$cap" "$typed" || return 1
  done
}

# No marker in a capture whose retained history (#{history_size}, else the RAW row
# count -- blank rows occupy history too) is at the cap: the env var alone cannot fix it.
# A visible empty marker is a marker; "no marker at all" is the only truncation shape.
# pane_gate's "composer-text" exits EXIT_UNSAFE only when no glyph line was found
# at all; an empty-but-present composer still exits 0.
composer_has_marker() {
  printf '%s' "$1" | "$NOTIFIER_PY" "$PANE_GATE_PY" composer-text --runtime claude >/dev/null 2>&1
}

capture_may_be_truncated() {
  local raw="$1" cap used
  composer_has_marker "$raw" && return 1
  cap="$(effective_scrollback_lines)"
  used="$(pane_history_field history_size)"
  [ -n "$used" ] || used="$(printf '%s\n' "$raw" | grep -c '')"
  [ "$used" -ge "$cap" ]
}

# Shared by every give-up site below -- each still logs its OWN reason too.
warn_if_capture_truncated() {
  local raw="$1" filename="$2"
  capture_may_be_truncated "$raw" || return 0
  log_notifier "prompt for $filename may exceed the capture window (effective cap $(effective_scrollback_lines) lines = min(CAPTURE_SCROLLBACK_LINES=$CAPTURE_SCROLLBACK_LINES, the pane's own #{history_limit}); pane #{history_size}=$(pane_history_field history_size)) -- no composer marker found; raising CAPTURE_SCROLLBACK_LINES will not help past the pane's own history-limit"
}

# Type + verify staged, then C-m + verify submitted; both halves retry.
# A running turn is not a gate: the line queues behind it, as the Monitor
# tool's own notification does. Only an unhealthy pane or a draft holds.
# The paste and its confirmation run with the window grown; it is put back before the
# result wait, so the owner sees the resize only for those seconds.
deliver_prompt() {
  local rc=0
  grow_window "$(rows_for "$2")" || log_notifier "could not grow the window for $1; a prompt taller than the box will not verify"
  deliver_prompt_grown "$@" || rc=$?
  line_done
  restore_window
  return $rc
}

# Held from the first byte typed until the prompt has left the composer, so a person's own Enter never sends it.
own_line() {
  local rc=0
  [ -z "${WINDOWS:-}" ] || line_begin
  hold_line "$NOTIFIER_PY" "$TMUX_SOCKET" "$SESSION" "$LINE_WAIT" || rc=$?
  [ -z "$LINE_NOTE" ] || log_notifier "$LINE_NOTE"
  [ "$rc" -ne 0 ] || return 0
  [ -z "${WINDOWS:-}" ] || line_end
  if [ "$rc" -eq 75 ]; then log_notifier "a person left unsent text in the composer; not typing $1 yet"
  else log_notifier "another sender has the composer, or a person is taking it; not typing $1"; fi
  return 1
}

line_done() {
  [ -z "${WINDOWS:-}" ] || line_take_back
  drop_line
  [ -z "${WINDOWS:-}" ] || line_end
}

# Text left in shell mode reads as an unhealthy pane, so it is settled while waiting for a healthy one.
settle_left_text() {
  turn_unsettled "$TMUX_SOCKET" "$SESSION" || return 0
  hold_line "$NOTIFIER_PY" "$TMUX_SOCKET" "$SESSION" 0 && drop_line
  [ -z "$LINE_NOTE" ] || log_notifier "$LINE_NOTE"
}

deliver_prompt_grown() {
  local filename="$1" prompt="$2" type_tries=0 staged=0 resume=0
  local baseline_esc baseline_raw staged_raw="" incarnation="" leftover_now original OWN_LEFTOVER=""
  if ! wait_for_core_healthy; then
    log_notifier "core did not become healthy for $filename; leaving it queued"
    return 1
  fi
  # The wait can outlast the task: another path may have answered it meanwhile.
  if has_result "$filename"; then
    log_notifier "result for $filename appeared while waiting for the core; not delivering"
    return 0
  fi
  own_line "$filename" || return 1
  if [ -n "${WINDOWS:-}" ]; then
    incarnation="$(core_incarnation)" || return 1
    notifier_pane "$TARGET" "$incarnation" && notifier_may_submit "$filename" "$incarnation" || return 1
  fi
  while :; do
    # ONE snapshot is the last read before the paste and is judged whole:
    # healthy (an abnormal banner or a gate fails it) and composer empty
    # (re-checked every retype). Any later read would be a new race.
    baseline_esc="$(capture_view_esc)"
    baseline_raw="$(printf '%s\n' "$baseline_esc" | strip_sgr)"
    # The incarnation the prompt is typed INTO: sampled here, before the paste,
    # never after the Enter, when a restart could already have replaced the pane.
    if [ -z "${WINDOWS:-}" ]; then incarnation="$(core_incarnation)"; fi
    if [ -z "$incarnation" ]; then
      log_notifier "core incarnation unreadable at the paste for $filename; leaving it queued (failing closed)"
      return 1
    fi
    if ! pane_text_is_healthy "$baseline_raw"; then
      log_notifier "core is not healthy at the paste for $filename (abnormal or a gate); leaving it queued (failing closed)"
      return 1
    fi
    resume=0
    if ! pane_text_composer_is_empty "$baseline_esc"; then
      if [ -n "${WINDOWS:-}" ] && clear_nudge_leftover "$baseline_raw" "$incarnation"; then
        continue
      elif resume="$(composer_resume_offset "$filename" "$prompt" "$incarnation" "$baseline_raw")"; then
        log_notifier "composer holds the first $resume bytes of $filename's prompt, a paste this notifier cut short; resuming it there"
      elif composer_matches_own_leftover "$filename" "$incarnation" "$baseline_raw" \
           && clear_own_leftover "$filename" "$baseline_raw"; then
        log_notifier "composer held $filename's own garbled, non-boundary leftover from a failed chunk; cleared it, retyping from the start"
      else
        warn_if_capture_truncated "$baseline_raw" "$filename"
        log_notifier "composer not empty for $filename; leaving it queued (failing closed, not typing over a draft)"
        composer_is_cut_prompt "$baseline_raw" "$prompt" \
          && log_notifier "composer holds only the tail of $filename's prompt (a paste cut short); core may need attention"
        printf '%s\n' "$baseline_esc" | "$NOTIFIER_PY" "$PANE_GATE_PY" in-box --runtime claude && BLOCKED_BY=text || BLOCKED_BY=window
        note_composer_block "$filename" "$incarnation"
        return 1
      fi
    fi
    clear_composer_block
    if type_prompt "$prompt" "$filename" "$resume"; then
      staged_raw="$(capture_raw)"
      if prompt_is_staged "$staged_raw" "$prompt"; then clear_partial_paste "$filename"; staged=1; break; fi
    else
      [ "$?" != 2 ] || return 1
      staged_raw="$(capture_raw)"
      log_notifier "a chunk of $filename's prompt did not read back; what landed is not staged (failing closed)"
      # Record the leftover only when it's unreadable-whole (nothing to check) or every
      # character in it is provably ours; otherwise record nothing (fails closed as before).
      leftover_now="$(composer_text "$staged_raw")"
      if pane_frame_is_cut "$staged_raw" || [ -z "$leftover_now" ] \
         || ! original="$(leftover_is_dropped_bytes "$leftover_now" "$prompt" "$PASTE_CHUNK")"; then
        note_partial_paste "$filename" "$incarnation"
      else
        note_partial_paste "$filename" "$incarnation" "${original:-$leftover_now}"
      fi
    fi
    type_tries=$((type_tries + 1))
    [ "$type_tries" -ge 2 ] && break
    log_notifier "typed prompt for $filename did not stage; re-typing (2/2)"
    sleep "$POLL_INTERVAL"
  done
  # Nothing observably staged: never press Enter blind into a live session.
  # Enter never sent -> the caller must leave this queued, not wait on a result.
  if [ "$staged" != 1 ]; then
    warn_if_capture_truncated "$staged_raw" "$filename"
    log_notifier "prompt for $filename never verifiably staged after $((type_tries + 1)) attempts; not pressing Enter (failing closed)"
    return 1
  fi
  [ "$type_tries" -gt 0 ] \
    && log_notifier "prompt staged for $filename after $((type_tries + 1)) attempts"
  # The composer must hold EXACTLY our prompt at this Enter; the rest of the
  # pane may move. Owner text mixed in means this Enter would not be ours.
  if ! prompt_is_staged "$(capture_raw)" "$prompt"; then
    log_notifier "composer changed since $filename staged; not pressing Enter (failing closed, core may need attention)"
    return 1
  fi
  press_enter_and_confirm "$filename" "$prompt" "$incarnation"
}

# Which core is running: a marker from another incarnation is stale, and the
# turn it recorded died with that core.
core_incarnation() {
  pane_history_field pane_pid
}
# What src/composer-keys.sh asks each notifier for its queue.
core_target() { printf '%s' "$TARGET"; }
pane_incarnation() { core_incarnation; }
# Claude Code may be at work here: a box that is empty for one look may only be drawn anew.
core_is_idle() { core_is_healthy && sleep "$POLL_INTERVAL" && ! line_stands && [ "$SEEN" = empty ]; }

# Marker first, then C-m, then confirm the prompt LEFT the composer (submitted, or
# queued behind a running turn); re-press while it is still exactly ours. The marker
# precedes the Enter so no crash window exists in which the prompt was submitted
# and nothing recorded it; a marker beside a still-staged prompt means resume.
press_enter_and_confirm() {
  local filename="$1" prompt="$2" incarnation="$3" attempt=0 waited cap
  has_result "$filename" && return 0
  if [ -n "${WINDOWS:-}" ]; then
    notifier_enter "$filename" "$prompt" "$incarnation"
    return
  fi
  if ! "$NOTIFIER_PY" "$DISPATCH_PY" inflight-mark "$INFLIGHT_DIR" "$filename" "$incarnation"; then
    log_notifier "could not record the in-flight marker for $filename; not pressing Enter (failing closed)"
    return 1
  fi
  bash "$REPO/src/tmux-pane-keys.sh" --python "$NOTIFIER_PY" -S "$TMUX_SOCKET" -t "$TARGET" -- "$SUBMIT_KEY" || log_notifier "C-m failed (rc $?)"
  while :; do
    waited=0
    while [ "$waited" -lt "$SUBMIT_CONFIRM_TIMEOUT" ]; do
      # Confirmed when the prompt has LEFT the composer: submitted, or queued
      # behind a running turn. A busy footer proves nothing about our line.
      if has_result "$filename"; then
        return 0
      fi
      # A failed capture says nothing about the composer; only a read that
      # shows the prompt gone confirms.
      if cap="$(capture_raw)" && ! composer_holds_prompt "$cap" "$prompt"; then
        [ "$attempt" -gt 0 ] && log_notifier "submit confirmed for $filename after $((attempt + 1)) attempts"
        return 0
      fi
      sleep 1
      waited=$((waited + 1))
    done
    attempt=$((attempt + 1))
    if [ "$attempt" -ge "$SUBMIT_RETRIES" ]; then
      log_notifier "submit NOT confirmed for $filename after $attempt attempts; prompt still staged, the next pick resumes it (core may need attention)"
      return 1
    fi
    # Re-press only while the composer is STILL exactly our prompt -- with
    # owner text mixed in, this Enter would not be ours.
    if ! prompt_is_staged "$(capture_raw)" "$prompt"; then
      log_notifier "composer changed since $filename staged; not re-pressing C-m (failing closed, core may need attention)"
      return 1
    fi
    log_notifier "prompt still staged after C-m for $filename; re-pressing (attempt $((attempt + 1))/$SUBMIT_RETRIES)"
    bash "$REPO/src/tmux-pane-keys.sh" --python "$NOTIFIER_PY" -S "$TMUX_SOCKET" -t "$TARGET" -- "$SUBMIT_KEY" || log_notifier "C-m failed (rc $?)"
  done
}

# What the prompt tells the session to read: the payload a resolver-backed
# announcement named, else the inbox entry itself (the core's tasks/ case).
task_payload() {
  local p=""
  [ -n "${PAYLOAD_DIR:-}" ] && p="$(cat "$PAYLOAD_DIR/$1" 2>/dev/null)"
  printf '%s' "${p:-$TASKS_DIR/$1}"
}

# The notifier only ever delivers as the STANDBY (a session watcher stands it
# down), so the prompt says so and names the re-arm: the session reading it is
# looking at exactly the problem the Stop hook would otherwise block on later.
task_prompt() {
  printf 'Sutando task ready: %s. Read %s, follow CLAUDE.md, complete the task, and write the result to %s/%s. Delivered by the standby: no session-role watcher holds %s. Re-arm yours via the Monitor tool: bash "%s/src/watch-tasks-stream.sh" "%s" --role session --inbox "%s"' \
    "$1" "$(task_payload "$1")" "$RESULTS_DIR" "$1" "$TASKS_DIR" "$REPO" "$TASKS_DIR" "$TASKS_DIR"
}

# The nudge (supervisor --nudge): restore the session's OWN watcher instead of
# running the external standby. No task is delivered, so the prompt asks it to
# drain any backlog and re-arm the same watcher the standby would otherwise be.
nudge_prompt() {
  printf 'No session-role watcher holds %s and your Monitor task watcher is not running. Check for any pending deliveries in %s, then re-arm your watcher via the Monitor tool: bash "%s/src/watch-tasks-stream.sh" "%s" --role session --inbox "%s"' \
    "$TASKS_DIR" "$TASKS_DIR" "$REPO" "$TASKS_DIR" "$TASKS_DIR"
}

# One nudge injection into an idle, healthy, clean-composer session, reusing the
# same paste safety as a task delivery: core healthy, composer empty, prompt
# verifiably staged before Enter, never typed over a draft. A nudge has no result
# file, so "done" is the prompt LEAVING the composer (submitted or queued behind a
# turn), not a result appearing. Returns 0 when submitted, 1 when it could not be
# delivered (unhealthy, dirty composer, or an unverifiable paste); on 1 the
# supervisor arms the standby instead.
nudge_deliver() {
  local rc=0
  grow_window "$(rows_for "$(nudge_prompt)")" || log_notifier "nudge: could not grow the window"
  nudge_deliver_grown || rc=$?
  # Nobody would send it later, and it would stand in the way of the tasks.
  [ "$rc" = 0 ] || [ -z "${WINDOWS:-}" ] || [ "${LINE_FILE:-}" != "nudge-$SESSION" ] || UNWANTED="the nudge was not sent"
  line_done
  restore_window
  return $rc
}

clear_nudge_leftover() {
  local marker="nudge-$SESSION" OWN_LEFTOVER=""
  [ -f "$PARTIAL_DIR/$marker" ] || return 1
  composer_matches_own_leftover "$marker" "$2" "$1" && clear_own_leftover "$marker" "$1" || return 1
  clear_partial_paste "$marker"
  IN_BOX=""
}

nudge_deliver_grown() {
  local label=nudge prompt incarnation nudge_marker="nudge-$SESSION" type_tries=0 staged=0 baseline_esc baseline_raw staged_raw="" waited=0 cap
  prompt="$(nudge_prompt)"
  if ! wait_for_core_healthy; then
    log_notifier "nudge: core did not become healthy; not nudging"
    return 1
  fi
  own_line nudge || return 1
  if [ -n "${WINDOWS:-}" ]; then
    incarnation="$(core_incarnation)" || return 1
    label="$nudge_marker"
    notifier_pane "$TARGET" "$incarnation" && notifier_may_submit "$nudge_marker" "$incarnation" || return 1
  fi
  baseline_esc="$(capture_view_esc)"
  baseline_raw="$(printf '%s\n' "$baseline_esc" | strip_sgr)"
  if ! pane_text_is_healthy "$baseline_raw"; then
    log_notifier "nudge: core not healthy at the paste; not nudging (failing closed)"
    return 1
  fi
  if ! pane_text_composer_is_empty "$baseline_esc" && { [ -z "${WINDOWS:-}" ] || ! clear_nudge_leftover "$baseline_raw" "$incarnation"; }; then
    log_notifier "nudge: composer not empty; not nudging (the supervisor arms the standby instead)"
    return 1
  fi
  while :; do
    if type_prompt "$prompt" "$label"; then
      staged_raw="$(capture_raw)"
      if prompt_is_staged "$staged_raw" "$prompt"; then staged=1; break; fi
    elif [ -n "${WINDOWS:-}" ]; then
      clear_nudge_leftover "$(capture_raw)" "$incarnation" || true
      return 1
    fi
    type_tries=$((type_tries + 1))
    [ "$type_tries" -ge 2 ] && break
    log_notifier "nudge: typed prompt did not stage; re-typing (2/2)"
    sleep "$POLL_INTERVAL"
  done
  if [ "$staged" != 1 ]; then
    log_notifier "nudge: prompt never verifiably staged after $((type_tries + 1)) attempts; not pressing Enter (failing closed)"
    return 1
  fi
  # Same guard as a task paste: the composer must hold EXACTLY the nudge at Enter.
  if ! prompt_is_staged "$(capture_raw)" "$prompt"; then
    log_notifier "nudge: composer changed since staged; not pressing Enter (failing closed)"
    return 1
  fi
  if [ -n "${WINDOWS:-}" ]; then
    clear_partial_paste "$nudge_marker"
    notifier_enter nudge "$prompt" "$incarnation" "$nudge_marker" || return 1
    "$NOTIFIER_PY" "$DISPATCH_PY" inflight-clear "$INFLIGHT_DIR" "$nudge_marker" || return 1
    log_notifier "nudge submitted for $TASKS_DIR"
    return 0
  fi
  bash "$REPO/src/tmux-pane-keys.sh" --python "$NOTIFIER_PY" -S "$TMUX_SOCKET" -t "$TARGET" -- "$SUBMIT_KEY" || log_notifier "C-m failed (rc $?)"
  while [ "$waited" -lt "$SUBMIT_CONFIRM_TIMEOUT" ]; do
    if cap="$(capture_raw)" && ! composer_holds_prompt "$cap" "$prompt"; then
      log_notifier "nudge submitted for $TASKS_DIR"
      return 0
    fi
    sleep 1
    waited=$((waited + 1))
  done
  log_notifier "nudge: submit not confirmed; prompt may still be staged (core may need attention)"
  return 1
}

# Whitespace is not identity in a wrapped composer: when another pending task's
# prompt also reads as staged, the composer cannot say whose it is.
staged_prompt_is_ambiguous() {
  local raw="$1" filename="$2" other
  while IFS= read -r other; do
    [ "$other" = "$filename" ] && continue
    prompt_is_staged "$raw" "$(task_prompt "$other")" && return 0
  done < <("$NOTIFIER_PY" "$DISPATCH_PY" pending-candidates "$TASKS_DIR" "$RESULTS_DIR" --claims-dir "$CLAIMS_DIR" --deliveries-dir "$DELIVERIES_DIR" 2>/dev/null || true)
  return 1
}

submit_task() {
  local rc=0
  submit_task_grown "$@" || rc=$?
  restore_window
  return $rc
}

submit_task_grown() {
  local filename="$1" prompt started raw incarnation live_rc
  [ -z "${WINDOWS:-}" ] || line_settle
  case "$filename" in
    ""|*/*|*..*) return 0 ;;
  esac
  has_result "$filename" && return 0
  prompt="$(task_prompt "$filename")"
  # A whole line already typed is sent as it was typed: its file may have moved meanwhile.
  if [ -n "${WINDOWS:-}" ] && [ -n "${IN_BOX:-}" ] && [ "$LINE_FILE" = "$filename" ] \
     && notifier_prompt_marker staged-match "$filename" "$IN_BOX" "$(core_incarnation)" >/dev/null; then
    prompt="$IN_BOX"
  fi
  if ! tmux -S "$TMUX_SOCKET" has-session -t "=$SESSION" 2>/dev/null; then
    log_notifier "no session $SESSION — dropping $filename"
    return 0
  fi
  log_notifier "delivering $filename as the standby: no session-role watcher holds $TASKS_DIR"
  # A capture can fail (the pane is gone); the liveness wait below is what decides that.
  grow_window "$(rows_for "$prompt")" || log_notifier "could not grow the window for $filename; a staged prompt taller than the box will not verify"
  raw="$(capture_raw)" || raw=""
  incarnation="$(core_incarnation)"
  # 0 live, 1 not live, anything else undecidable (an unreadable marker): a
  # marker that cannot be read is not evidence the prompt was never submitted.
  live_rc=0
  "$NOTIFIER_PY" "$DISPATCH_PY" inflight-live "$INFLIGHT_DIR" "$filename" "$incarnation" || live_rc=$?
  if [ "$live_rc" -ne 0 ] && [ "$live_rc" -ne 1 ]; then
    log_notifier "cannot decide whether $filename is already in flight (marker read failed, rc $live_rc); leaving it queued (failing closed)"
    return 0
  fi
  if [ -n "${WINDOWS:-}" ] && [ "$live_rc" = 0 ]; then
    log_notifier "$filename may already be in flight; awaiting its result without replay"
    notifier_overdue "$filename"
    return 0
  elif prompt_is_staged "$raw" "$prompt"; then
    # Typed but never confirmed sent (a swallowed Enter, a crash or restart between
    # the paste and C-m): the composer is exactly ours, so resume at the Enter. This
    # precedes the marker: a marker beside a staged prompt records an Enter that never landed.
    if staged_prompt_is_ambiguous "$raw" "$filename"; then
      log_notifier "composer holds a prompt that reads as $filename's and another pending task's; leaving it queued (failing closed, core may need attention)"
      return 0
    fi
    if [ -z "$incarnation" ]; then
      log_notifier "core incarnation unreadable while $filename is staged; not pressing Enter (failing closed)"
      return 0
    fi
    [ -n "${WINDOWS:-}" ] || log_notifier "prompt for $filename is staged but unsent; resuming its submission"
    own_line "$filename" || return 0
    if [ -n "${WINDOWS:-}" ]; then
      notifier_pane "$TARGET" "$incarnation" && notifier_may_submit "$filename" "$incarnation" || { line_done; return 0; }
      notifier_staged "$filename" "$prompt" "$incarnation" || { line_done; return 0; }
      log_notifier "prompt for $filename is staged but unsent; resuming its submission"
      clear_partial_paste "$filename"
    fi
    if ! press_enter_and_confirm "$filename" "$prompt" "$incarnation"; then
      line_done
      return 0
    fi
    line_done
  elif [ "$live_rc" -eq 0 ]; then
    log_notifier "prompt for $filename was already submitted to this core; awaiting its result, not re-typing"
  elif composer_is_cut_prompt "$raw" "$prompt"; then
    log_notifier "composer holds only the tail of $filename's prompt (a paste cut short); leaving it queued (failing closed, core may need attention)"
    return 0
  elif composer_holds_prompt "$raw" "$prompt"; then
    log_notifier "composer holds $filename's prompt with other text; leaving it queued (failing closed, core may need attention)"
    return 0
  else
    deliver_prompt "$filename" "$prompt" || return 0
  fi
  restore_window
  started="$(date +%s)"
  while ! has_result "$filename"; do
    tmux -S "$TMUX_SOCKET" has-session -t "=$SESSION" 2>/dev/null || return 0
    # A payload removed with no findable result can never be answered; the queue head drop releases it.
    if "$NOTIFIER_PY" "$DISPATCH_PY" head-abandoned "$RESULTS_DIR" "$filename" "$(task_payload "$filename")"; then
      if [ -n "${WINDOWS:-}" ]; then
        notifier_finished "$filename" || true
      fi
      SUBMIT_ABANDONED=1
      return 0
    fi
    if [ $(( $(date +%s) - started )) -ge "$COMPLETION_TIMEOUT" ]; then
      [ -z "${WINDOWS:-}" ] || notifier_overdue "$filename"
      log_notifier "timed out waiting for result: $filename"
      return 0
    fi
    # Windows: the result look has its own interval; everywhere else it is the one below.
    if [ "${RESULT_POLL_INTERVAL:-$POLL_INTERVAL}" != "$POLL_INTERVAL" ]; then sleep "$RESULT_POLL_INTERVAL"; continue; fi
    sleep "$POLL_INTERVAL"
  done
}

if [ "${1:-}" = "--event" ]; then
  [ -n "${2:-}" ] || { echo "task-notifier: --event requires a filename" >&2; exit 2; }
  submit_task "$2"
  exit 0
fi

# One-shot: nudge the session to re-arm its own watcher, then exit with the
# delivery outcome (0 submitted, 1 could-not-deliver). The supervisor calls this
# in place of arming when the pane is idle-ready and the session is live.
if [ "${1:-}" = "--nudge" ]; then
  nudge_deliver
  exit $?
fi

# A new notifier starts a new episode; a record left by the previous one is not its history.
clear_composer_block
event_dir="$(mktemp -d "${TMPDIR:-/tmp}/sutando-claude-task-notifier.XXXXXX")"
mkfifo "$event_dir/events"
queue_dir="$event_dir/queue"
PAYLOAD_DIR="$event_dir/payload"
mkdir -p "$queue_dir" "$PAYLOAD_DIR"
ANNOUNCED_LOG="$event_dir/announced"
: > "$ANNOUNCED_LOG"; : > "$ANNOUNCED_LOG.read"
if sutando_host_windows; then
  # No setsid or /bin/bash there: under job control a background job leads its own group.
  set -m; SUTANDO_ANNOUNCED_LOG="$ANNOUNCED_LOG" "$BASH" "$REPO/src/watch-tasks-stream.sh" "$TASKS_DIR" --role standby --inbox "$TASKS_DIR" > "$event_dir/events" & set +m
else
SUTANDO_ANNOUNCED_LOG="$ANNOUNCED_LOG" "$NOTIFIER_PY" -c \
  'import os, sys; os.setsid(); os.execv("/bin/bash", ["bash", *sys.argv[1:]])' \
  "$REPO/src/watch-tasks-stream.sh" "$TASKS_DIR" --role standby --inbox "$TASKS_DIR" > "$event_dir/events" &
fi
watcher_pid=$!
log_notifier "standby armed for $TASKS_DIR (standby watcher pid $watcher_pid)"

# A narrower net than the watcher's own routing, for a worker claim that
# outlives its handler declaration (the pool de-registers mid-flight).
# The core's question: on a delivery inbox the sentinel IS this instance's assignment.
filename_is_worker_held() {
  local filename="$1" rc=0
  "$NOTIFIER_PY" "$DISPATCH_PY" worker-holds "$DELIVERIES_DIR" "$filename" || rc=$?
  [ "$rc" -ne 1 ]
}

# Same narrower net, for a watcher-owned claim (CLAIMS_DIR); staleness
# stays the watcher's own call (acquire_task_claim), never re-derived here.
filename_is_claimed() {
  [ -e "$CLAIMS_DIR/$1" ]
}

# The watcher is the sole decider of ROUTING: enqueue exactly the filename
# it announced. No re-pick, no handler probe here -- the tier read below is
# not a routing decision (the watcher already decided this task is this
# instance's); it only orders what the notifier was handed, by the one
# shared priority policy (task_priority.py), read once and stored on the
# marker so it is never re-scanned.
# Checked once, here, not on every retry: a held/claimed filename never
# occupies the queue at all, so it can never head-of-line-block a later
# announced task behind it -- the next restart's sweep re-announces it if
# the hold ever clears, matching this design's no-durable-log recovery.
enqueue_announced_task() {
  local announced="$1" entry filename payload tier rc=0 resolved=()
  # One reading of the announcement (task_dispatch.py): a bare name, or the absolute
  # payload path a resolver-backed watcher announces, which must sit in the workspace's
  # task store. A refusal (rc 1) types nothing quietly; any other failure is a broken
  # reader and is logged, never a silent drop.
  [ -z "${SUTANDO_INBOX_RESOLVER:-}" ] || resolved=(--resolved "$WORKSPACE_DIR/tasks")
  entry="$("$NOTIFIER_PY" "$DISPATCH_PY" announced-entry "$TASKS_DIR" "$announced" ${resolved[@]+"${resolved[@]}"} 2>/dev/null)" || rc=$?
  if [ "$rc" -ne 0 ]; then
    [ "$rc" -eq 1 ] || log_notifier "announcement not read: $announced (announced-entry rc $rc); not queuing"
    return 0
  fi
  filename="${entry%%$'\t'*}"; payload="${entry#*$'\t'}"
  has_result "$filename" && return 0
  [ -e "$queue_dir/$filename" ] && return 0
  if [ "${SUTANDO_INBOX_KIND:-}" != "deliveries" ] && filename_is_worker_held "$filename"; then
    log_notifier "$filename is worker-held per deliveries/; not queuing, not typing into the core"
    return 0
  fi
  if filename_is_claimed "$filename"; then
    log_notifier "$filename has a live task-event-handler claim; not queuing, not typing into the core"
    return 0
  fi
  printf '%s' "$payload" > "$PAYLOAD_DIR/$filename"
  # `|| tier=""`: under set -e, a bare `tier="$(...)"` on a failing
  # subprocess exits the whole notifier before the case below ever runs.
  tier="$("$NOTIFIER_PY" "$DISPATCH_PY" priority-tier "$payload" 2>/dev/null)" || tier=""
  case "$tier" in
    urgent|normal|low) ;;
    *)
      if [ -z "${_TIER_READ_WARNED:-}" ]; then
        log_notifier "priority-tier read failed for $filename; defaulting to normal (further failures this run are not logged again)"
        _TIER_READ_WARNED=1
      fi
      tier=normal
      ;;
  esac
  printf '%s' "$tier" > "$queue_dir/$filename"
}

# Highest tier first, oldest marker within a tier (mtime order == announce
# order: each marker is created once and never touched again). Scans the
# announce-ordered list once per tier rather than sorting, since every
# marker's tier is fixed at enqueue and the tier set is exactly three values.
queue_head() {
  local ordered tier f
  if [ -n "${WINDOWS:-}" ] && line_first; then printf '%s\n' "$LINE_FILE"; return 0; fi
  ordered="$(ls -1tr "$queue_dir" 2>/dev/null)"
  [ -n "$ordered" ] || return 0
  for tier in urgent normal low; do
    while IFS= read -r f; do
      [ -n "$f" ] || continue
      if [ "$(cat "$queue_dir/$f" 2>/dev/null)" = "$tier" ]; then
        printf '%s\n' "$f"
        return 0
      fi
    done <<< "$ordered"
  done
}

# Retry the SAME head task on every wake until it resolves; never re-pick.
process_announced_queue() {
  local filename
  while :; do
    [ -z "${WINDOWS:-}" ] || line_without_task
    filename="$(queue_head)"
    [ -n "$filename" ] || return 0
    if has_result "$filename"; then
      rm -f "$queue_dir/$filename" "$PAYLOAD_DIR/$filename"
      continue
    fi
    if { [ -z "${WINDOWS:-}" ] || [ ! -f "$INFLIGHT_DIR/$filename" ]; } && ! wait_for_core_healthy; then
      # A busy core is not a dead one: the task stays queued for the next poll.
      tmux -S "$TMUX_SOCKET" has-session -t "=$SESSION" 2>/dev/null || exit 1
      return 0
    fi
    # Checked after the healthy wait so a file archived during that wait is never typed.
    if "$NOTIFIER_PY" "$DISPATCH_PY" head-abandoned "$RESULTS_DIR" "$filename" "$(task_payload "$filename")"; then
      log_notifier "dropped $filename from the queue: its task file is gone and no result was found"
      if [ -n "${WINDOWS:-}" ]; then
        notifier_finished "$filename" || true
      else
        "$NOTIFIER_PY" "$DISPATCH_PY" inflight-clear "$INFLIGHT_DIR" "$filename" || true
      fi
      rm -f "$queue_dir/$filename" "$PAYLOAD_DIR/$filename"
      continue
    fi
    SUBMIT_ABANDONED=0
    if [ -n "${WINDOWS:-}" ] && [ "${LINE_FILE:-}" = "$filename" ] && line_stands; then
      line_resume || return 0
    else
      submit_task "$filename"
    fi
    if has_result "$filename"; then
      rm -f "$queue_dir/$filename" "$PAYLOAD_DIR/$filename"
      continue
    fi
    [ "$SUBMIT_ABANDONED" = 1 ] && continue
    return 0
  done
}

[ -z "${WINDOWS:-}" ] || line_recall

# `read || rc=$?`, NOT `if read; then ...; fi; rc=$?` -- the latter's own
# exit status is 0 whenever the then-branch never ran, erasing read's real one.
while :; do
  rc=0
  read_event "$RETRY_POLL_SEC" || rc=$?
  if [ "$rc" -eq 0 ]; then
    case "$event" in
      "TASK_FILE: "*)
        enqueue_announced_task "${event#TASK_FILE: }"
        process_announced_queue
        ;;
    esac
    continue
  fi
  # macOS's own /bin/bash (3.2) returns 1 for a read TIMEOUT too, same as EOF
  # (unlike a modern bash's >128) -- ask if the watcher's alive instead.
  if kill -0 "$watcher_pid" 2>/dev/null; then
    queue_lost_announcements
    process_announced_queue  # retry the same announced task; never rescans
    continue
  fi
  STANDBY_END_WHY="standby watcher exited"; STANDBY_END_TRIES=10
  break   # the watcher died -- genuine EOF, stop the notifier
done < "$event_dir/events"
