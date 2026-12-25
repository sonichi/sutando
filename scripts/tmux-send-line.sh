#!/usr/bin/env bash
# tmux-send-line.sh <session> <line> [--socket PATH] [--runtime claude|codex] [--refuse-if-pending] [--skip-if-queued WORD] [--require-limit|--require-stopped] [--expected-pid PID] [--clear-own] [--only-while CMD] [--dry-run]
# --only-while CMD: under the lock, right before each key, CMD is run (bash -c, 5 s at most); once it fails, or cannot answer, no
#   key goes, a line already typed is taken out again, and the exit is 12 (125 when it may still stand there).
# The ONE sender for a line typed into a Sutando core pane: has-session, read
# the current prompt line, apply the queued-input policy, then send-keys -l + Enter.
# Exit: 0 sent · 3 no session · 4 no tmux · 5 pending text · 6 WORD already queued · 7 inspection failed (refused)
# · 8 pane no longer waits on a usage limit (--require-limit), or on it or a sign-in stop (--require-stopped)
# · 9 line typed, Enter withheld: after the write the composer no longer holds exactly it, or the pane
#   no longer waits on the limit (or the sign-in stop) with it (--require-limit/--require-stopped, claude)
# · 10 line typed, no Enter seen taken, the line removed again (same flags, claude)
# --clear-own types nothing: it removes the line when the composer holds exactly it (0), else leaves all (5).
# · 75 another sender busy, or a person's remote turn left text unsent there: retry; once it has not changed
#   for LEFT_S (src/tmux_pane_keys.py) it is cut and the line sent · 124 send timed out and revoked (both: before the line was typed)
# · 125 send may have applied (fenced), or any failure after the line was typed (Enter not taken).
set -u -o pipefail
SESSION="${1:?session}"; LINE="${2:?line}"; shift 2; RUNTIME=claude
SOCK="${SUTANDO_TMUX_SOCKET:-/tmp/sutando-tmux.sock}"; REFUSE=""; SKIPWORD=""; DRY=""; NEEDLIMIT=""; ORSTOP=(); EXPECT=(); CLEAROWN=""; ONLY_WHILE=""
while [ $# -gt 0 ]; do case "$1" in
  --socket) SOCK="${2:?}"; shift;; --refuse-if-pending) REFUSE=1;; --skip-if-queued) SKIPWORD="${2:?}"; shift;;
  --require-limit) NEEDLIMIT=1;; --require-stopped) NEEDLIMIT=1; ORSTOP=(--or-sign-in-stop);; --expected-pid) EXPECT=(--expected-pid "${2:?}"); shift;;
  --runtime) RUNTIME="${2:?}"; shift;; --dry-run) DRY=1;; --only-while) ONLY_WHILE="${2:?}"; shift;; --clear-own) CLEAROWN=1;; *) echo "tmux-send-line: unknown flag $1" >&2; exit 2;; esac; shift; done
case "$RUNTIME" in claude|codex) ;; *) echo "tmux-send-line: unknown --runtime '$RUNTIME' (claude|codex)" >&2; exit 2;; esac
# A launchd-launched caller (the menu-bar app) has a bare PATH; path_helper
# restores /etc/paths.d, where Homebrew registers itself — no literal prefix.
TMUX="$(command -v tmux 2>/dev/null)"
if [ -z "$TMUX" ] && [ -x /usr/libexec/path_helper ]; then eval "$(/usr/libexec/path_helper -s)"; TMUX="$(command -v tmux 2>/dev/null)"; fi
[ -n "$TMUX" ] || { echo "tmux-send-line: no tmux binary" >&2; exit 4; }
"$TMUX" -S "$SOCK" has-session -t "=$SESSION" 2>/dev/null || { echo "tmux-send-line: no session '$SESSION' on $SOCK" >&2; exit 3; }
REPO="$(cd "$(dirname "$0")/.." && pwd)"
PY="$(bash "$REPO/scripts/sutando-config.sh" python-bin)"
[ -x "$PY" ] || { echo "tmux-send-line: python interpreter not found ($PY) — cannot inspect the prompt, not sending" >&2; exit 7; }
# One sender at a time per socket+session: inspection and both send-keys run
# under a lock, so two callers cannot interleave payloads before either Enter.
# A person taking the keyboard waits for the same lock (src/pane_typist.py).
source "$REPO/src/line-lock.sh"
hold_line "$PY" "$SOCK" "$SESSION" 600; RC=$?
[ -z "$LINE_NOTE" ] || echo "tmux-send-line: $LINE_NOTE" >&2
[ "$RC" != 75 ] || { echo "tmux-send-line: a person's turn at the prompt left text unsent, or cannot be read yet — not sent, retry later" >&2; exit 75; }
[ "$RC" = 0 ] || { echo "tmux-send-line: could not take the send lock" >&2; exit 7; }
# The text pending at the current prompt is read by src/delivery/pane_gate.py, which
# needs attributes on EITHER runtime: Codex draws a dim placeholder, Claude a grey
# ghost suggestion, and pane_gate.py's own prompt_line() strips whichever applies.
# A failed capture or parse is UNKNOWN, never "empty": refuse rather than send.
# One capture, reused for the initial read and Codex's post-delay recheck below.
_capture() {
  "$TMUX" -S "$SOCK" capture-pane -e -p -t "$SESSION" 2>/dev/null
}
# Pane width. A composer line longer than this wraps onto rows with no prompt glyph;
# without it they cannot be told apart from content below the prompt.
_width() {
  "$TMUX" -S "$SOCK" display-message -p -t "$SESSION" '#{pane_width}' 2>/dev/null | tr -dc '0-9'
}
WIDTH="$(_width)"
CAP="$(_capture)" || { echo "tmux-send-line: capture-pane failed — prompt unknown, not sending" >&2; exit 7; }
# pane_gate owns the parse for both runtimes, including rejoining wrapped continuation rows;
# --width 0 simply disables the rejoin, so a missing width still fails closed below.
PENDING="$(printf '%s\n' "$CAP" | "$PY" "$REPO/src/delivery/pane_gate.py" pending --runtime "$RUNTIME" --width "${WIDTH:-0}")"; PRC=$?
# Exit 3 = no prompt line for this runtime: UNKNOWN, not "empty composer". Only a caller
# that asked for the composer guard is refused; a plain delivery to a pane that never had
# a CLI prompt (a shell, a pager) is unaffected and still sends.
if [ "$PRC" = 3 ]; then
  [ -n "$REFUSE" ] && { echo "tmux-send-line: no $RUNTIME prompt line in the pane — composer unknown, not sent" >&2; exit 5; }
  PENDING=""
elif [ "$PRC" != 0 ]; then
  echo "tmux-send-line: prompt unknown or unparseable — not sending" >&2; exit 7
fi
AFTER_BASELINE="$(printf '%s\n' "$CAP" | "$PY" "$REPO/src/delivery/pane_gate.py" after --runtime "$RUNTIME" --width "${WIDTH:-0}")" || { echo "tmux-send-line: prompt unknown or unparseable — not sending" >&2; exit 7; }
if [ -n "$SKIPWORD" ] && [ "$PENDING" = "$SKIPWORD" ]; then echo "tmux-send-line: '$SKIPWORD' already queued at the prompt — not sent" >&2; exit 6; fi
if [ -n "$CLEAROWN" ] && [ "$PENDING" != "$LINE" ]; then echo "tmux-send-line: the composer does not hold exactly '$LINE' — nothing removed" >&2; exit 5; fi
if [ -z "$CLEAROWN" ] && [ -n "$REFUSE" ] && [ -n "$PENDING" ]; then echo "tmux-send-line: prompt carries pending text (${PENDING:0:60}) — not sent" >&2; exit 5; fi
# Under the lock, from the same capture: the pane must still wait on the limit alone.
if [ -n "$NEEDLIMIT" ] && ! printf '%s\n' "$CAP" | "$PY" "$REPO/src/delivery/pane_gate.py" limit-holds --runtime "$RUNTIME" ${ORSTOP[@]+"${ORSTOP[@]}"} >/dev/null 2>&1; then
  echo "tmux-send-line: pane no longer waits on the usage limit alone — not sent" >&2; exit 8
fi
[ -n "$DRY" ] && { echo "dry-run: would send '$LINE' + Enter to $SESSION on $SOCK (pending: '${PENDING}')"; exit 0; }
TYPED=""
source "$REPO/src/bounded-wait.sh"
# The lock's descriptor is closed for it: a check that hangs must not keep the line from everybody.
still() { [ -z "$ONLY_WHILE" ] || run_bounded 5 -- bash -c "$ONLY_WHILE" > /dev/null 2>&1 8>&- 9>&-; }
no_longer() { ONLY_WHILE=""; echo "tmux-send-line: no key sent: the caller's condition no longer holds, or could not be checked" >&2
  [ -n "$TYPED" ] || exit 12
  clear_own && exit 12; echo "tmux-send-line: '$LINE' may still be in the composer" >&2; exit 125; }
pane_keys() { still || no_longer; local g=(${EXPECT[@]+"${EXPECT[@]}"}); [ "$1" = --fence-keys ] && { g=(--fence-keys "$2"); shift 2; }
  bash "$REPO/src/tmux-pane-keys.sh" --tmux "$TMUX" --python "$PY" -S "$SOCK" -t "$SESSION" ${g[@]+"${g[@]}"} -- "$@"; }
# A write that failed part-way can leave some of the line in a composer that was empty. Remove it only
# from the composer still in focus, holding nothing but a prefix of this line; else leave it.
unstage() {
  [ "$PRC" = 0 ] && [ -z "$PENDING" ] && [ -n "$PANE0" ] || return 0
  local cap now at row n bs=() pred
  # Bounded: after an uncertain write the server may not answer, and a read must not hang on it.
  source "$REPO/src/bounded-wait.sh"
  at="$(run_bounded 5 -- "$TMUX" -S "$SOCK" display-message -p -t "$SESSION" '#{pane_id} #{cursor_y} #{pane_in_mode}' 2>/dev/null)" || return 0
  cap="$(run_bounded 5 -- "$TMUX" -S "$SOCK" capture-pane -e -p -t "$SESSION" 2>/dev/null)" || return 0
  now="$(printf '%s\n' "$cap" | "$PY" "$REPO/src/delivery/pane_gate.py" pending --runtime "$RUNTIME" --width "${WIDTH:-0}")" || return 0
  [ -n "$now" ] && [ "${LINE#"$now"}" != "$LINE" ] || return 0
  # Focus: the same pane, out of copy mode, nothing new below the prompt (a picker or dialog), cursor on its row.
  [ "$(printf '%s\n' "$cap" | "$PY" "$REPO/src/delivery/pane_gate.py" after --runtime "$RUNTIME" --width "${WIDTH:-0}")" = "$AFTER_BASELINE" ] || return 0
  row="$(printf '%s\n' "$cap" | "$PY" "$REPO/src/delivery/pane_gate.py" prompt-row --runtime "$RUNTIME")" || return 0
  [ "$at" = "$PANE0 $row 0" ] || { echo "tmux-send-line: the composer is not in focus — partly typed '${now:0:60}' left as it is" >&2; return 0; }
  n="$("$PY" -c 'import sys; print(len(sys.argv[1]))' "$now")" || return 0
  while [ "${#bs[@]}" -lt "$n" ]; do bs+=(BSpace); done
  # Checked again by the server as the keys go; a pane in a mode is left in it, never taken out.
  pred="#{&&:#{&&:#{==:#{pane_id},$PANE0},#{==:#{cursor_y},$row}},#{==:#{pane_in_mode},0}}"
  [ -n "${EXPECT[1]:-}" ] && pred="#{&&:$pred,#{==:#{pane_pid},${EXPECT[1]}}}"
  if pane_keys --fence-keys "$pred" "${bs[@]}"; then
    echo "tmux-send-line: removed the partly typed '${now:0:60}' from the composer" >&2
  else echo "tmux-send-line: could not remove the partly typed '${now:0:60}'" >&2; fi
}
keys() { pane_keys "$@"; local rc=$?
  [ "$rc" = 0 ] && return 0; echo "tmux-send-line: send-keys failed" >&2
  # Once the line is in the composer, any later failure leaves it there: never a "nothing sent" exit.
  [ -n "$TYPED" ] && exit 125
  case "$rc" in 75|124) exit "$rc" ;; esac
  unstage
  [ "$rc" = 125 ] && exit 125; exit 1; }
PANE0="$("$TMUX" -S "$SOCK" display-message -p -t "$SESSION" '#{pane_id}' 2>/dev/null)"
DRAW_S=10  # how long Claude Code may take to draw a key it was given
# What the composer shows of the line this run typed: staged (exactly it, on a pane that still waits), full (exactly
# it, but the pane waits no more), part (nothing or a beginning of it: still being drawn), other, or unread.
composer() {
  local cap now
  cap="$(_capture)" || { echo unread; return; }
  if printf '%s\n' "$cap" | "$PY" "$REPO/src/delivery/pane_gate.py" limit-holds --runtime "$RUNTIME" ${ORSTOP[@]+"${ORSTOP[@]}"} --staged "$LINE" --width "${WIDTH:-0}" >/dev/null 2>&1; then echo staged; return; fi
  now="$(printf '%s\n' "$cap" | "$PY" "$REPO/src/delivery/pane_gate.py" pending --runtime "$RUNTIME" --width "${WIDTH:-0}")" || { echo unread; return; }
  if [ "$now" = "$LINE" ]; then echo full; elif [ "${LINE#"$now"}" != "$LINE" ] || [ -z "$now" ]; then echo part; else echo other; fi
}
# Removes the line from a composer that holds exactly it; 0 only once the composer is seen empty.
clear_own() {
  local t0=$SECONDS cap
  PRC=0; PENDING=""; unstage
  while [ $((SECONDS - t0)) -lt "$DRAW_S" ]; do
    cap="$(_capture)" && [ -z "$(printf '%s\n' "$cap" | "$PY" "$REPO/src/delivery/pane_gate.py" pending --runtime "$RUNTIME" --width "${WIDTH:-0}" || echo unread)" ] && return 0
    sleep 0.25
  done
  return 1
}
if [ -n "$CLEAROWN" ]; then
  clear_own && { echo "removed '$LINE' from $SESSION"; exit 0; }
  echo "tmux-send-line: '$LINE' is still in the composer" >&2; exit 5
fi
keys -l "$LINE"; TYPED=1
# Codex reads an Enter within 120ms of a typed burst as a pasted newline (PASTE_ENTER_SUPPRESS_WINDOW), not a submit.
[ "$RUNTIME" = codex ] && sleep 0.25
# The lock excludes cooperating senders, not operator keystrokes: a picker or dialog
# can appear in the pane during Codex's delay. Re-read and only Enter if the composer
# still shows exactly the payload THIS invocation staged; otherwise abort without Enter.
if [ "$RUNTIME" = codex ]; then
  RECAP="$("$TMUX" -S "$SOCK" capture-pane -e -p -t "$SESSION" 2>/dev/null)" || { echo "tmux-send-line: capture-pane failed — Enter withheld" >&2; exit 7; }
  RECHECK="$(printf '%s\n' "$RECAP" | "$PY" "$REPO/src/delivery/pane_gate.py" pending --runtime "$RUNTIME" --width "${WIDTH:-0}")" || { echo "tmux-send-line: prompt unknown or unparseable — Enter withheld" >&2; exit 7; }
  if [ "$RECHECK" != "$LINE" ]; then echo "tmux-send-line: pane changed during the paste-burst delay (composer now '${RECHECK:0:60}', expected '$LINE') — Enter withheld" >&2; exit 5; fi
  # A matching prompt LINE is not proof the composer is still live: it can be a stale line
  # from before a gate/dialog appeared beneath it. Nothing may have changed below it either.
  AFTER_NOW="$(printf '%s\n' "$RECAP" | "$PY" "$REPO/src/delivery/pane_gate.py" after --runtime "$RUNTIME" --width "${WIDTH:-0}")" || { echo "tmux-send-line: prompt unknown or unparseable — Enter withheld" >&2; exit 7; }
  if [ "$AFTER_NOW" != "$AFTER_BASELINE" ]; then echo "tmux-send-line: pane state changed below the prompt during the delay (was '${AFTER_BASELINE:0:60}', now '${AFTER_NOW:0:60}') — Enter withheld" >&2; exit 5; fi
fi
# Claude has no paste delay, but the lock does not exclude the operator either: press Enter only onto
# exactly this line on a pane that still waits on the limit. Claude Code draws what was typed in its own
# time, late on a busy computer, so it is read again in steps before giving up.
if [ "$RUNTIME" = claude ] && [ -n "$NEEDLIMIT" ]; then
  # Seconds by the clock, not by count: together they stay inside a caller's 60 s however slow a look is.
  STEP=0.25; TAKE_S=3; ENTERS=3; T0=$SECONDS
  while :; do
    SEEN="$(composer)"
    case "$SEEN" in staged|other) break ;; esac
    [ $((SECONDS - T0)) -lt "$DRAW_S" ] || break
    sleep "$STEP"
  done
  if [ "$SEEN" != staged ]; then
    if [ "$SEEN" = full ] && clear_own; then echo "tmux-send-line: pane changed after the write — Enter withheld; '$LINE' was removed again" >&2; exit 10; fi
    echo "tmux-send-line: pane changed after the write (composer or limit: $SEEN) — '$LINE' typed, Enter withheld" >&2; exit 9
  fi
  # A repeated Enter goes only where the line still stands: the server checks the cursor, right behind it, too.
  cursor() { "$TMUX" -S "$SOCK" display-message -p -t "$SESSION" '#{cursor_x} #{cursor_y}' 2>/dev/null; }
  STOOD="$(cursor)"; AT="${STOOD%% *}"; AT="${AT//[!0-9]/}"
  ROW="$(_capture | "$PY" "$REPO/src/delivery/pane_gate.py" prompt-row --runtime "$RUNTIME")" || ROW=""
  STANDS="#{&&:#{&&:#{==:#{pane_id},$PANE0},#{==:#{cursor_x},$AT}},#{&&:#{==:#{cursor_y},$ROW},#{==:#{pane_in_mode},0}}}"
  [ -n "${EXPECT[1]:-}" ] && STANDS="#{&&:$STANDS,#{==:#{pane_pid},${EXPECT[1]}}}"
  # tmux dates a pane's last output to the second: past that second, a later date is output that followed the Enter.
  drawn() { "$TMUX" -S "$SOCK" display-message -p -t "$SESSION" '#{window_activity}' 2>/dev/null | tr -dc '0-9'; }
  settle() { local t0=$SECONDS; while DREW="$(drawn)"; [ -n "$DREW" ] && [ "$(date +%s)" -le "$DREW" ] && [ $((SECONDS - t0)) -lt 2 ]; do sleep "$STEP"; done; }
  settle; keys Enter
  for ((e = 1; ; e++)); do
    T0=$SECONDS; REDREW=""
    while [ $((SECONDS - T0)) -lt "$DRAW_S" ]; do
      AT_LOOK="$(drawn)"
      [ "$(composer)" = staged ] || { echo "sent '$LINE' to $SESSION"; exit 0; }
      # Another Enter only on proof the window has drawn since the last: one still pending may open a menu this would answer.
      if [ -n "$DREW" ] && [ -n "$AT_LOOK" ] && [ "$AT_LOOK" -gt "$DREW" ]; then REDREW=1; [ $((SECONDS - T0)) -lt "$TAKE_S" ] || break; fi
      sleep "$STEP"
    done
    # A window that keeps the taken line on screen: its cursor has left the line.
    NOW="$(cursor)"; if [ -n "$STOOD" ] && [ -n "$NOW" ] && [ "$NOW" != "$STOOD" ]; then echo "sent '$LINE' to $SESSION"; exit 0; fi
    [ -n "$REDREW" ] && [ "$e" -lt "$ENTERS" ] && [ -n "$AT" ] && [ -n "$ROW" ] || break
    settle; [ "$(composer)" = staged ] || { echo "sent '$LINE' to $SESSION"; exit 0; }
    pane_keys --fence-keys "$STANDS" Enter || true  # not sent or not known: the next look decides
  done
  if clear_own; then echo "tmux-send-line: Enter was not taken; '$LINE' was removed again" >&2; exit 10; fi
  echo "tmux-send-line: Enter was not taken; '$LINE' may still be in the composer" >&2; exit 125
fi
keys Enter
echo "sent '$LINE' to $SESSION"
