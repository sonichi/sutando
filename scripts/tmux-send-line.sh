#!/usr/bin/env bash
# tmux-send-line.sh <session> <line> [--socket PATH] [--runtime claude|codex] [--refuse-if-pending] [--skip-if-queued WORD] [--require-limit|--require-stopped] [--expected-pid PID] [--clear-own] [--only-while CMD] [--dry-run]
# --only-while CMD: under the lock, right before each key, CMD is run (bash -c, 5 s at most); once it fails, or cannot answer, no
#   key goes, a line already typed is taken out again, and the exit is 12 (125 when it may still stand there).
# The ONE sender for a line typed into a Sutando core pane: has-session, read
# the current prompt line, apply the queued-input policy, then send-keys -l + Enter.
# 5 and 7 always mean that nothing was typed.
# Exit: 0 sent · 3 no session · 4 no tmux · 5 pending text · 6 WORD already queued · 7 inspection failed, no input box seen, its cursor elsewhere, or the pane changed (refused)
# · 8 pane no longer waits on a usage limit (--require-limit), or on it or a sign-in stop (--require-stopped)
# · 9 line typed, Enter withheld, and it may still stand there: after the write the composer does not hold exactly it, or
#   the pane no longer waits on the limit (or the sign-in stop) with it (--require-limit/--require-stopped, claude)
# · 10 line typed, Enter withheld or not seen taken, the line removed again
# · 11 nothing typed: a question or a menu stands in the composer's place or below it, or with the same flags or
#   --only-while a line that Claude Code is not known to draw there · 12 --only-while failed, and nothing of the line stands there
# --clear-own types nothing: it removes the line when the composer holds exactly it (0, also when it is empty), else leaves
#   all and says why (5).
# · 75 another sender busy, or a person's remote turn left text unsent there: retry; once it has not changed
#   for LEFT_S (src/tmux_pane_keys.py) it is cut and the line sent · 124 send timed out and revoked (both: before the line was typed)
# · 125 send may have applied (fenced), or any failure after the line was typed (Enter not taken).
# On Windows a line goes only into an input box that is seen and empty (else 5, 7 or 11), and 0 means that the box was seen
#   empty after the Enter; without that it is 125.
set -u -o pipefail
WINDOWS=""; case "${OSTYPE:-}" in msys*|cygwin*) WINDOWS=1 ;; esac
SESSION="${1:?session}"; LINE="${2:?line}"; shift 2; RUNTIME=claude
SOCK="${SUTANDO_TMUX_SOCKET:-/tmp/sutando-tmux.sock}"; REFUSE=""; SKIPWORD=""; DRY=""; NEEDLIMIT=""; ORSTOP=(); EXPECT=(); CLEAROWN=""; ONLY_WHILE=""
while [ $# -gt 0 ]; do case "$1" in
  --socket) SOCK="${2:?}"; shift;; --refuse-if-pending) REFUSE=1;; --skip-if-queued) SKIPWORD="${2:?}"; shift;;
  --require-limit) NEEDLIMIT=1;; --require-stopped) NEEDLIMIT=1; ORSTOP=(--or-sign-in-stop);; --expected-pid) EXPECT=(--expected-pid "${2:?}"); shift;;
  --runtime) RUNTIME="${2:?}"; shift;; --dry-run) DRY=1;; --only-while) ONLY_WHILE="${2:?}"; shift;; --clear-own) CLEAROWN=1;; *) echo "tmux-send-line: unknown flag $1" >&2; exit 2;; esac; shift; done
# The plain sends at the end press Enter without a last look at the screen, so on Windows they never go.
[ -z "$WINDOWS" ] || [ -n "$CLEAROWN" ] || REFUSE=1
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
# A question or a menu takes the input box's place, and its caret row reads like typed text: never told as such.
stands() { printf '%s\n' "$CAP" | "$PY" "$REPO/src/delivery/pane_gate.py" what-stands --runtime "$RUNTIME" --width "${WIDTH:-0}"; }
a_question() { echo "tmux-send-line: not sent: a question or a menu is open on the screen" >&2; exit 11; }
# Exit 3 = no prompt line for this runtime: UNKNOWN, not "empty composer". Only a caller
# that asked for the composer guard is refused; a plain delivery to a pane that never had
# a CLI prompt (a shell, a pager) is unaffected and still sends.
if [ "$PRC" = 3 ]; then
  [ -n "$REFUSE" ] && [ "$(stands)" = dialog ] && a_question
  [ -n "$REFUSE" ] && { echo "tmux-send-line: no $RUNTIME prompt line in the pane — composer unknown, not sent" >&2; exit 7; }
  PENDING=""
elif [ "$PRC" != 0 ]; then
  echo "tmux-send-line: prompt unknown or unparseable — not sending" >&2; exit 7
fi
AFTER_BASELINE="$(printf '%s\n' "$CAP" | "$PY" "$REPO/src/delivery/pane_gate.py" after --runtime "$RUNTIME" --width "${WIDTH:-0}")" || { echo "tmux-send-line: prompt unknown or unparseable — not sending" >&2; exit 7; }
if [ -n "$SKIPWORD" ] && [ "$PENDING" = "$SKIPWORD" ]; then echo "tmux-send-line: '$SKIPWORD' already queued at the prompt — not sent" >&2; exit 6; fi
if [ -n "$CLEAROWN" ] && [ "$PRC" = 0 ] && [ -z "$PENDING" ]; then echo "the composer of $SESSION is empty"; exit 0; fi
if [ -n "$CLEAROWN" ] && [ "$PENDING" != "$LINE" ]; then echo "tmux-send-line: the composer does not hold exactly '$LINE' — nothing removed" >&2; exit 5; fi
if [ -z "$CLEAROWN" ] && [ -n "$REFUSE" ] && [ -n "$PENDING" ]; then
  case "$(stands)" in dialog) a_question ;; text) ;; *) echo "tmux-send-line: no input box can be read — not sent" >&2; exit 7 ;; esac
  echo "tmux-send-line: prompt carries pending text (${PENDING:0:60}) — not sent" >&2; exit 5
fi
# Under the lock, from the same capture: the pane must still wait on the limit alone.
if [ -n "$NEEDLIMIT" ] && ! printf '%s\n' "$CAP" | "$PY" "$REPO/src/delivery/pane_gate.py" limit-holds --runtime "$RUNTIME" ${ORSTOP[@]+"${ORSTOP[@]}"} >/dev/null 2>&1; then
  echo "tmux-send-line: pane no longer waits on the usage limit alone — not sent" >&2; exit 8
fi
OUT=dialog; [ -z "$WINDOWS" ] || OUT=clear     # what may stand there as our line is taken out again
TYPED=""; MAYBE=""; SEEN=""; WHY=""; AT=""; BELOW_WAS=""
source "$REPO/src/bounded-wait.sh"
# The lock's descriptor is closed for it: a check that hangs must not keep the line from everybody.
# Claude Code asks about another account only after a sign-in changed, and there an Enter answers. On Windows no last look is
# sure to see that, so no key goes unless the session is still on the account it was started with.
account() {
  ACCOUNT=""; [ "$RUNTIME$WINDOWS" = claude1 ] || return 0
  ACCOUNT="$(run_bounded 10 -- "$PY" "$REPO/src/core_limit_hold.py" on-launch-account --session "$SESSION" 2>/dev/null 8>&- 9>&-)" || ACCOUNT=""
  ACCOUNT="${ACCOUNT%$'\r'}"; [ -z "$ACCOUNT" ] || return 0      # the last look asks about it once more
  echo "tmux-send-line: no key sent: the account $SESSION was started with is not the one signed in now, or is not known" >&2
  [ -z "$MAYBE$TYPED" ] || { echo "tmux-send-line: '$LINE' may still be in the composer" >&2; exit 125; }
  exit 12
}
still() { [ -z "$ONLY_WHILE" ] || run_bounded 5 -- bash -c "$ONLY_WHILE" > /dev/null 2>&1 8>&- 9>&-; }
no_longer() { ONLY_WHILE=""; echo "tmux-send-line: no key sent: the caller's condition no longer holds, or could not be checked" >&2
  [ -z "$MAYBE" ] || { unstage part; echo "tmux-send-line: something of '$LINE' may still be in the composer" >&2; exit 125; }
  [ -n "$TYPED" ] || exit 12
  clear_own && exit 12; echo "tmux-send-line: '$LINE' may still be in the composer" >&2; exit 125; }
PANE0="$("$TMUX" -S "$SOCK" display-message -p -t "$SESSION" '#{pane_id}' 2>/dev/null)"
DRAW_S=10  # how long a program may take to draw a key it was given
STEP=0.25
send_keys() { bash "$REPO/src/tmux-pane-keys.sh" --tmux "$TMUX" --python "$PY" -S "$SOCK" -t "$SESSION" "$@"; }
# on_row <text> <printf format>: the tmux query for the first screen row that reads <text> behind nothing but a prompt glyph.
# Nothing for a text with other characters than these. look keeps its answer in ROW.
on_row() {
  case "$1" in ''|' '*|*' '|*[!A-Za-z0-9\ /_.:~\[\]\$-]*) return ;; esac
  local s="${1//\[/[[]}"; s="${s//\$/[\$]}"
  printf "$2" "#{C/r:^[^A-Za-z0-9/]*${s//./[.]}\$}"
}
# look <text the composer must hold> <known|dialog|clear> [limit]: whether a key may go now, off ONE fresh screen and its cursor
# (pane_gate.py may_key). SEEN is its word, "may" for yes; WHY, COUNT (characters held), ASKED (this question, for a last look) and AT (pane, pid, cursor, mode) go with it.
look() {
  local out first said args=()
  [ -z "${3:-}" ] || args=(--limit ${ORSTOP[@]+"${ORSTOP[@]}"})
  [ -z "$BELOW_WAS" ] || args+=(--below-was "$BELOW_WAS")
  SEEN=unread; WHY="the pane did not answer"; COUNT=0; ASKED=""; AT=""; ROW=""
  # One command list, so that the cursor belongs to the screen; bounded, since a server in trouble may not answer.
  out="$(run_bounded 5 -- "$TMUX" -S "$SOCK" display-message -p -t "$SESSION" '#{pane_id} #{pane_pid} #{cursor_x} #{cursor_y} #{pane_in_mode}'"$(on_row "$1" ' %s')" \; capture-pane -e -p -t "$SESSION" 2>/dev/null)" || return 1
  first="${out%%$'\n'*}"; read -r _ _ _ _ _ ROW <<< "$first"; AT="${first%"${ROW:+ $ROW}"}"
  # Git Bash would rewrite a line such as /clear as a path on its way to a native program.
  said="$(printf '%s%s\n' "$AT" "${out#"$first"}" | MSYS2_ARG_CONV_EXCL=--holds= "$PY" "$REPO/src/delivery/pane_gate.py" may-key --runtime "$RUNTIME" --width "${WIDTH:-0}" "--holds=$1" --below "$2" ${args[@]+"${args[@]}"})"
  [ -n "$said" ] || { AT=""; return 1; }
  read -r SEEN COUNT ASKED WHY <<< "$said"
  [ "${AT%% *}" = "$PANE0" ] || { SEEN=away; WHY="another pane stands in its place"; }
  [ "$SEEN" = may ]
}
# key_when <text> <known|dialog|clear> <limit|""> <key...>: EVERY key of this script goes through here, but for the plain sends at
# its end. The caller's condition, then the look, then at once the key; the server compares pane, process, cursor and the row of
# the text with the look as the key goes: what a person typed in between can end
# where our line ended. 0: sent. 1: nothing went (SEEN and WHY say why; "moved" when the screen did). Else as tmux-pane-keys.sh.
key_when() {
  local holds="$1" below="$2" limit="$3" id pid x y mode pred rc again=(); shift 3
  still || no_longer
  look "$holds" "$below" "$limit" || return 1
  account
  read -r id pid x y mode <<< "$AT"
  [ -z "${EXPECT[1]:-}" ] || [ "$pid" = "${EXPECT[1]}" ] || { SEEN=away; WHY="another process runs in the pane"; return 1; }
  pred="#{&&:#{==:#{pane_id} #{pane_pid},$id $pid},#{==:#{cursor_x} #{cursor_y},$x $y}}"
  # The server names only the first such row. An earlier copy of the line scrolls up when the session takes ours.
  [ "${ROW:-0}" = 0 ] || pred="#{&&:$pred,#{==:$(on_row "$holds" %s),$ROW}}"
  # Typing leaves a pane's mode, as it always did; Enter and Backspace are never sent into one.
  if [ "$1" != -l ]; then
    [ "$mode" = 0 ] || { SEEN=away; WHY="the pane is being scrolled"; return 1; }
    pred="#{&&:$pred,#{==:#{pane_in_mode},0}}"
  fi
  # Between this look and the key, Windows starts several programs: the same is asked once more right before it.
  [ -z "$WINDOWS" ] || again=(--look-again "$ASKED${ACCOUNT:+.$ACCOUNT}")
  send_keys ${again[@]+"${again[@]}"} --fence-keys "$pred" -- "$@"; rc=$?
  [ "$rc" != 1 ] || { SEEN=moved; WHY="the pane changed as the key went, or it was not sent"; }
  return "$rc"
}
# Takes out what stands in a composer: the whole line, or with `part`, only right after this run's own write failed part-way
# in a composer that was empty, a beginning of it too. 1 when nothing was removed, with why in WHY.
unstage() {
  local held="$LINE" n bs=() BELOW_WAS=""
  [ "$PRC" = 0 ] && [ -z "$PENDING" ] || { WHY="it held other text before"; return 1; }
  look "$LINE" "$OUT"
  if [ "$SEEN" = part ] && [ "${1:-}" = part ]; then held="${LINE:0:$COUNT}"; elif [ "$SEEN" != may ]; then return 1; fi
  n="$COUNT"; while [ "${#bs[@]}" -lt "$n" ]; do bs+=(BSpace); done
  key_when "$held" "$OUT" "" "${bs[@]}" || return 1
  echo "tmux-send-line: removed '${held:0:60}' from the composer" >&2
}
# Takes the line out of a composer that holds exactly it: 0 once our keys took it out, 1 with why (WHY) when it does or
# may. Looked at again only while the whole line is there: what else stands in the box, a beginning of it too, is a person's.
clear_own() {
  local t0=$SECONDS went="" last="it could not be read" BELOW_WAS=""
  PRC=0; PENDING=""
  while [ $((SECONDS - t0)) -lt "$DRAW_S" ]; do
    look "$LINE" dialog
    case "$SEEN" in
      # Emptied by our keys, or --clear-own asks no more than that. Else our line may have been sent: never "removed".
      empty) [ -n "$went$CLEAROWN" ] && return 0; WHY="it is empty, but not by our keys"; return 1 ;;
      unread) ;;
      more) WHY="it holds other text"; return 1 ;;
      # Past our keys a beginning of the line may be the box still being drawn; anything else is new text, ours is gone.
      part) [ -n "$went" ] || { WHY="it holds other text"; return 1; } ;;
      other) [ -n "$went" ] && return 0; WHY="it holds other text"; return 1 ;;
      # The whole line. The keys go once; a screen that scrolls between the look and the keys lets none go.
      *) if [ -n "$went" ]; then last="its keys were not taken"; elif unstage; then went=1; t0=$SECONDS; else last="$WHY"; fi ;;
    esac
    sleep "$STEP"
  done
  WHY="'$LINE' may still be in it: $last"; return 1
}
# Strict: Enter only while the box holds exactly the line. Always into Claude Code's empty box, where an Enter alone could
# run a grey suggestion. BELOW is stricter for a line with a condition of its own: nothing unknown, not only no dialog.
# 0 once the box itself is seen empty after the Enter, its cursor there or not. A menu that stands there instead may have taken it.
taken() {
  local t0=$SECONDS BELOW_WAS=""
  until look "" dialog || { [ "$SEEN" = away ] && [ "${AT%% *}" = "$PANE0" ]; }; do
    [ $((SECONDS - t0)) -lt "$DRAW_S" ] || return 1
    sleep "$STEP"
  done
}
STRICT=""; BELOW=dialog; LIMIT=""; [ -z "$NEEDLIMIT" ] || LIMIT=limit
# Codex on Windows too: there the time between a look and its key is long enough for another screen.
{ [ "$RUNTIME" = claude ] || [ -n "$WINDOWS" ]; } && [ "$PRC" = 0 ] && [ -z "$PENDING" ] && STRICT=1
if [ "$RUNTIME$WINDOWS$STRICT" = codex11 ]; then  # nor may anything else have changed below it, as in the plain sends
  BELOW_WAS="$(printf '%s\n' "$CAP" | "$PY" "$REPO/src/delivery/pane_gate.py" below-mark --runtime codex --width "${WIDTH:-0}")"
  [ -n "$BELOW_WAS" ] || { echo "tmux-send-line: prompt unknown or unparseable — not sending" >&2; exit 7; }
fi
[ "$RUNTIME" = claude ] && [ -n "$NEEDLIMIT$ONLY_WHILE" ] && STRICT=1 BELOW=known
refused() {  # nothing was typed: the exit says what stood in the way
  echo "tmux-send-line: not sent: $WHY" >&2
  [ "$RUNTIME$WINDOWS$SEEN" != claude1away ] || echo "tmux-send-line: on Windows, Claude Code keeps its cursor there only when started with CLAUDE_CODE_NATIVE_CURSOR=1" >&2
  case "$SEEN" in other) exit 5 ;; ended) exit 8 ;; unread|away|moved) exit 7 ;; *) exit 11 ;; esac
}
if [ -n "$DRY" ]; then
  if [ -n "$STRICT" ] && [ -z "$CLEAROWN" ]; then look "" "$BELOW" "$LIMIT" || refused; fi
  echo "dry-run: would send '$LINE' + Enter to $SESSION on $SOCK (pending: '${PENDING}')"; exit 0
fi
if [ -n "$CLEAROWN" ]; then
  clear_own && { echo "'$LINE' is out of the composer of $SESSION"; exit 0; }
  echo "tmux-send-line: the composer is left as it is: $WHY" >&2; exit 5
fi
# tmux reads a ';' at the very end as its command separator; '\;' is how one sends it.
TYPE=(-l "$LINE"); case "$LINE" in *';') TYPE=(-l "${LINE%;}\;") ;; esac
case "$LINE" in -*) TYPE=(-l -- "${TYPE[1]}") ;; esac      # else it is read as an option
# A write that failed: what it may have left in a composer that was empty is taken out again.
write_failed() { echo "tmux-send-line: send-keys failed" >&2; MAYBE=1
  case "$1" in 75|124) exit "$1" ;; esac
  unstage part || echo "tmux-send-line: nothing removed from the composer: $WHY" >&2
  [ "$1" = 125 ] && exit 125; exit 1; }
if [ -n "$STRICT" ]; then
  # Looked at anew, in full, for a moment: a screen is read while it is drawn too, and a growing list of helpers moves it.
  # Exit 1 of a fenced write is that nothing went, so what stands in the box then is somebody else's.
  T0=$SECONDS; tries=0
  until key_when "" "$BELOW" "$LIMIT" "${TYPE[@]}"; do
    RC=$?; tries=$((tries + 1))
    [ "$RC" = 1 ] || write_failed "$RC"
    case "$SEEN" in
      moved) [ $((SECONDS - T0)) -lt "$DRAW_S" ] || refused ;;
      below|away|unread) [ "$tries" -lt 3 ] || refused ;;
      *) refused ;;
    esac
    sleep 0.3
  done
  TYPED=1
  [ "$RUNTIME" != codex ] || sleep 0.25  # see the plain sends below
  person() { echo "tmux-send-line: somebody types behind '$LINE': no Enter, and nothing is removed" >&2; exit 9; }
  withheld() {
    # After a look that got no answer too: clear_own looks for itself, and removes only a box that holds exactly the line.
    case "$SEEN" in may|moved|ended|below|unread) W="$WHY"; S="$SEEN"
      clear_own && { echo "tmux-send-line: Enter withheld ($S: $W); '$LINE' was removed again" >&2; exit 10; }; SEEN="$S"; WHY="$W" ;; esac
    echo "tmux-send-line: pane changed after the write ($SEEN: $WHY) — '$LINE' typed, Enter withheld" >&2; exit 9
  }
  # tmux dates a pane's last output to the second: past that second, a later date is output that followed the Enter.
  drawn() { "$TMUX" -S "$SOCK" display-message -p -t "$SESSION" '#{window_activity}' 2>/dev/null | tr -dc '0-9'; }
  settle() { local t0=$SECONDS; while DREW="$(drawn)"; [ -n "$DREW" ] && [ "$(date +%s)" -le "$DREW" ] && [ $((SECONDS - t0)) -lt 2 ]; do sleep "$STEP"; done; }
  # Seconds by the clock, not by count: together they stay inside a caller's 60 s however slow a look is. Claude Code draws
  # what was typed in its own time, late on a busy computer, so it is looked for before the first Enter.
  TAKE_S=3; ENTERS=3; T0=$SECONDS
  while look "$LINE" "$BELOW" "$LIMIT"; [ "$SEEN" != may ]; do
    case "$SEEN" in more) person ;; other) withheld ;; esac
    [ $((SECONDS - T0)) -lt "$DRAW_S" ] || withheld
    sleep "$STEP"
  done
  for ((e = 1; ; e++)); do
    settle
    for ((try = 1; ; try++)); do
      key_when "$LINE" "$BELOW" "$LIMIT" Enter; RC=$?
      [ "$RC" = 1 ] || break
      case "$SEEN" in more) person ;; may|moved|away|unread) ;;
        *) [ "$e" = 1 ] && withheld
           case "$SEEN" in below|ended) break 2 ;; *) echo "sent '$LINE' to $SESSION"; exit 0 ;; esac ;; esac
      [ "$try" -lt 8 ] || { [ "$e" = 1 ] && withheld; break 2; }
      sleep 0.1
    done
    # The first one may have gone or not, and nothing tells: never a "nothing sent" exit. Of a later one the look decides.
    [ "$RC" = 0 ] || [ "$e" -gt 1 ] || { echo "tmux-send-line: send-keys failed" >&2; exit 125; }
    # On Windows no key follows the Enter, a Backspace neither: a program that hangs has it still to read, and may then open a
    # dialog that the next key would answer.
    if [ -n "$WINDOWS" ]; then
      taken && { echo "sent '$LINE' to $SESSION"; exit 0; }
      echo "tmux-send-line: Enter went, but the input box was not seen to take '$LINE' ($SEEN: $WHY): not known whether it arrived" >&2; exit 125
    fi
    # Without a limit to wait on, whoever sent the line looks for what became of it.
    [ -n "$LIMIT" ] || { echo "sent '$LINE' to $SESSION"; exit 0; }
    T0=$SECONDS; REDREW=""; gone=0
    while [ $((SECONDS - T0)) -lt "$DRAW_S" ]; do
      AT_LOOK="$(drawn)"
      look "$LINE" "$BELOW" "$LIMIT"
      case "$SEEN" in
        more) person ;;
        may|below|ended|unread) gone=0 ;;
        # A window that keeps the taken line on screen: its cursor has left the line, and stays away.
        away) gone=$((gone + 1)); [ "$gone" -lt 3 ] || { echo "sent '$LINE' to $SESSION"; exit 0; } ;;
        *) echo "sent '$LINE' to $SESSION"; exit 0 ;;
      esac
      # Another Enter only on proof the window has drawn since the last: one still pending may open a menu this would answer.
      if [ -n "$DREW" ] && [ -n "$AT_LOOK" ] && [ "$AT_LOOK" -gt "$DREW" ]; then REDREW=1; [ $((SECONDS - T0)) -lt "$TAKE_S" ] || [ "$SEEN" != may ] || break; fi
      sleep "$STEP"
    done
    [ -n "$REDREW" ] && [ "$e" -lt "$ENTERS" ] && [ "$SEEN" = may ] || break
  done
  [ "$SEEN" = may ] || echo "tmux-send-line: no further Enter: $WHY" >&2
  if clear_own; then echo "tmux-send-line: Enter was not taken; '$LINE' was removed again" >&2; exit 10; fi
  echo "tmux-send-line: Enter was not taken; '$LINE' may still be in the composer" >&2; exit 125
fi
# The plain sends: Codex, looked at again before its Enter; and for Claude a line behind a text that stands there already,
# or into a pane that shows no input box.
plain() { still || no_longer; send_keys ${EXPECT[@]+"${EXPECT[@]}"} -- "$@"; }
plain "${TYPE[@]}" || write_failed "$?"
TYPED=1
# Codex reads an Enter within 120ms of a typed burst as a pasted newline (PASTE_ENTER_SUPPRESS_WINDOW), not a submit.
[ "$RUNTIME" = codex ] && sleep 0.25
# The lock excludes cooperating senders, not operator keystrokes: a picker or dialog
# can appear in the pane during Codex's delay. Re-read and only Enter if the composer
# still shows exactly the payload THIS invocation staged; otherwise abort without Enter.
# What was typed never stays unsaid: taken out again (10), or it may still stand there (9). 5 and 7 are for before the typing.
enter_withheld() {
  echo "tmux-send-line: $1 — Enter withheld" >&2
  unstage && exit 10
  echo "tmux-send-line: '$LINE' may still be in the composer: $WHY" >&2; exit 9
}
if [ "$RUNTIME" = codex ]; then
  # A busy Codex draws the line late. A box that is still empty is looked at again; once the line stands there, the time for
  # the Enter starts anew, as Codex has only just read it. Anything else in the box is a "no" at once.
  T0=$SECONDS; LATE=""
  while
    RECAP="$("$TMUX" -S "$SOCK" capture-pane -e -p -t "=$SESSION:" 2>/dev/null)" || { enter_withheld "capture-pane failed"; }
    RECHECK="$(printf '%s\n' "$RECAP" | "$PY" "$REPO/src/delivery/pane_gate.py" pending --runtime "$RUNTIME" --width "${WIDTH:-0}" --staged="$LINE")" || { enter_withheld "prompt unknown or unparseable"; }
    [ $((SECONDS - T0)) -lt "$DRAW_S" ] && [ "$LATE$RECHECK" != "$LINE" ]
  do
    case "$RECHECK" in '') LATE=$'\n' ;; "$LINE") LATE="" ;; *) break ;; esac
    sleep 0.25
  done
  if [ "$RECHECK" != "$LINE" ]; then enter_withheld "pane changed during the paste-burst delay (composer now '${RECHECK:0:60}', expected '$LINE')"; fi
  # A matching prompt LINE is not proof the composer is still live: it can be a stale line
  # from before a gate/dialog appeared beneath it. Nothing may have changed below it either.
  AFTER_NOW="$(printf '%s\n' "$RECAP" | "$PY" "$REPO/src/delivery/pane_gate.py" after --runtime "$RUNTIME" --width "${WIDTH:-0}" --staged="$LINE")" || { enter_withheld "prompt unknown or unparseable"; }
  if [ "$AFTER_NOW" != "$AFTER_BASELINE" ]; then enter_withheld "pane state changed below the prompt during the delay (was '${AFTER_BASELINE:0:60}', now '${AFTER_NOW:0:60}')"; fi
fi
# Once the line is in the composer, a failure leaves it there: never a "nothing sent" exit.
plain Enter || { echo "tmux-send-line: send-keys failed" >&2; exit 125; }
echo "sent '$LINE' to $SESSION"
