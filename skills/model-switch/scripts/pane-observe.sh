#!/usr/bin/env bash
# pane-observe.sh <session> --socket PATH --model M [--settings FILE] [--pane ID --expected-pid PID] (--count | --wait --baseline N [--timeout S] [--answer-enter [--only-while CMD]] | --cancel)
# With --pane, every read and key goes to that pane id and only while its process is PID; else CHANGED (exit 13).
# Acceptance = a "Set model to <family> [<version>]" line for the REQUESTED model; any other model's line does not count.
set -u
SESSION="${1:?session}"; shift
SOCK=""; MODE=""; BASE=0; TIMEOUT=20; ANSWER=""; REQ=""; SETTINGS=""; PANE=""; EXPID=""; ONLY_WHILE=""
while [ $# -gt 0 ]; do case "$1" in
  --socket) SOCK="${2:?}"; shift;; --count) MODE=count;; --wait) MODE=wait;; --cancel) MODE=cancel;;
  --baseline) BASE="${2:?}"; shift;; --timeout) TIMEOUT="${2:?}"; shift;; --answer-enter) ANSWER=1;; --only-while) ONLY_WHILE="${2:?}"; shift;; --model) REQ="${2:?}"; shift;; --settings) SETTINGS="${2:?}"; shift;; --expected-pid) EXPID="${2:?}"; shift;; --pane) PANE="${2:?}"; shift;;
  *) echo "pane-observe: unknown arg $1" >&2; exit 2;;
esac; shift; done
{ [ -z "$PANE" ] || [ -n "$EXPID" ]; } || { echo "pane-observe: --pane needs --expected-pid" >&2; exit 2; }
[ -n "$SOCK" ] || { echo "pane-observe: --socket required" >&2; exit 2; }
[ -n "$REQ" ] || [ "$MODE" = cancel ] || { echo "pane-observe: --model required" >&2; exit 2; }
REPO_ROOT="$(cd "$(dirname "$0")/../../.." && pwd)"
PANE_KEYS="$REPO_ROOT/src/tmux-pane-keys.sh"
PY="$(bash "$REPO_ROOT/scripts/sutando-config.sh" python-bin)" || exit 1
. "$REPO_ROOT/src/bounded-wait.sh"
DIALOG="$("$PY" "$REPO_ROOT/src/claude_model_switch.py" confirm-text)" || exit 1
# The CLI echoes display names ("Set model to Fable 5.1"), not ids. The line that is this model's
# is src/claude_model_switch.py's rule, shared with ag2-sparrow's claude-local.
ACCEPT=""
if [ "$MODE" != cancel ]; then ACCEPT="$("$PY" "$REPO_ROOT/src/claude_model_switch.py" accept "$REQ")" || { echo "pane-observe: '$REQ' is not a model" >&2; exit 2; }; fi
# A failed capture is a failed observation, never a zero.
cap() {
  [ -n "$PANE" ] || { tmux -S "$SOCK" capture-pane -p -t "$SESSION" 2>/dev/null || { echo "CAPTURE-FAILED"; return 12; }; return 0; }
  # One tmux command list: the pane's pid before and after the capture must both be the checked one.
  local out; out="$(tmux -S "$SOCK" display-message -p -t "$PANE" '#{pane_pid}' \; capture-pane -p -t "$PANE" \; display-message -p -t "$PANE" '#{pane_pid}' 2>/dev/null)" || { echo "CHANGED"; return 13; }
  [ "$(printf '%s\n' "$out" | sed -n '1p')" = "$EXPID" ] && [ "$(printf '%s\n' "$out" | tail -n 1)" = "$EXPID" ] || { echo "CHANGED"; return 13; }
  printf '%s\n' "$out" | sed '1d;$d'
}
# With --settings (the CLI's settings.json) the baseline is "<strict> <omitted> <mark>": a [1m] line without
# its size counts only after a fresh save of that file naming the model (claude_model_switch.py settled).
COUNT_ARGS=(count "$REQ"); [ -n "$SETTINGS" ] && COUNT_ARGS=(baseline "$REQ" --settings "$SETTINGS")
count() { out="$(cap)" || { rc=$?; echo "$out" | tail -n 1; return "$rc"; }; printf '%s\n' "$out" | "$PY" "$REPO_ROOT/src/claude_model_switch.py" "${COUNT_ARGS[@]}"; return 0; }
# press <Enter|Escape> [--answer --model M]: the caller's condition, then one fresh screen, then at once the key, and only while
# Claude Code's question stands there; tmux checks both choices, the pane and the cursor again as the key goes.
# 14: the condition ended. 17: the question is not there. Nothing was pressed for either.
press() {
  local key="$1" out pid fence rc look; shift
  for look in 1 2 3; do       # a screen may be read while it is drawn
    [ -z "$ONLY_WHILE" ] || run_bounded 5 -- bash -c "$ONLY_WHILE" > /dev/null 2>&1 8>&- 9>&- || return 14
    out="$(tmux -S "$SOCK" display-message -p -t "${PANE:-$SESSION}" '#{pane_id} #{pane_pid} #{cursor_x} #{cursor_y} #{pane_in_mode}' \; capture-pane -p -t "${PANE:-$SESSION}" 2>/dev/null)" || out=""
    read -r _ pid _ <<< "$out"
    [ -z "$EXPID" ] || [ "${pid:-}" = "$EXPID" ] || return 13
    if fence="$(printf '%s\n' "$out" | "$PY" "$REPO_ROOT/skills/model-switch/scripts/switch_question.py" "$@")"; then
      bash "$PANE_KEYS" --python "$PY" -S "$SOCK" -t "${PANE:-$SESSION}" --fence-keys "$fence" -- "$key"; rc=$?
      [ "$rc" = 1 ] || return "$rc"
    fi
    sleep 0.3
  done
  return 17
}
case "$MODE" in
  count) count; exit $?;;
  cancel) press Escape || exit $?; echo CANCELLED; exit 0;;
  wait) ;;
  *) echo "pane-observe: one of --count/--wait/--cancel" >&2; exit 2;;
esac
# The sender's status (17 no such question, 75 busy, 124 revoked, 125 may have applied) is the verdict, not a timeout.
if [ -n "$ANSWER" ]; then press Enter --answer --model "$REQ" || exit $?; fi
# A NEW matching line (count above baseline) is the switch; the dialog means the CLI waits on a human.
deadline=$(( $(date +%s) + TIMEOUT ))
while :; do
  text="$(cap)"; crc=$?
  [ "$crc" = 13 ] && { echo CHANGED; exit 13; }
  if [ "$crc" != 0 ]; then
    # Unobservable pane: keep polling, but never let a blind poll count as acceptance.
    [ "$(date +%s)" -ge "$deadline" ] && { echo TIMEOUT; exit 11; }; sleep 0.5; continue
  fi
  if [ -n "$SETTINGS" ]; then
    n=$(printf '%s\n' "$text" | "$PY" "$REPO_ROOT/src/claude_model_switch.py" settled "$REQ" --settings "$SETTINGS" --baseline "$BASE")
    [ "$n" = 1 ] && { echo ACCEPTED; exit 0; }
  else
    n=$(printf '%s\n' "$text" | "$PY" "$REPO_ROOT/src/claude_model_switch.py" count "$REQ")
    if [ "$n" -gt "$BASE" ]; then echo ACCEPTED; exit 0; fi
  fi
  if [ -z "$ANSWER" ] && printf '%s' "$text" | grep -q -- "$DIALOG"; then echo DIALOG; exit 10; fi
  if [ "$(date +%s)" -ge "$deadline" ]; then
    said="$(printf '%s\n' "$text" | "$PY" "$REPO_ROOT/src/claude_model_switch.py" unavailable "$REQ")"
    [ -n "$said" ] && { echo "UNAVAILABLE $said"; exit 16; }
    echo TIMEOUT; exit 11
  fi
  sleep 0.5
done
