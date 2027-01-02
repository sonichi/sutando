#!/usr/bin/env bash
# Guard tmux keys for Claude Code and Codex against changes to the pane, cursor or input text.
source "$REPO/src/bounded-wait.sh"
KEY_WORKSPACE=""; KEY_SENDER=notifier_send_keys

# The launch record belongs to the session, even when the keys address a single pane in it.
# ACCOUNT then names it for the last look; "" where nothing asks.
account() {
  local workspace=()
  ACCOUNT=""; [ "$RUNTIME$WINDOWS" = claude1 ] || return 0
  [ -z "$KEY_WORKSPACE" ] || workspace=(--workspace "$KEY_WORKSPACE")
  ACCOUNT="$(run_bounded 10 -- "$PY" "$REPO/src/core_limit_hold.py" on-launch-account --session "$SESSION" ${workspace[@]+"${workspace[@]}"} 2>/dev/null 8>&- 9>&-)" || return 1
  ACCOUNT="${ACCOUNT%$'\r'}"; [ -n "$ACCOUNT" ]
}

notifier_send_keys() {
  bash "$REPO/src/tmux-pane-keys.sh" --python "$PY" -S "$SOCK" -t "$KEY_TARGET" "$@"
}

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
  local out header first said pid width_field="" args=()
  [ -z "$KEY_WORKSPACE" ] || width_field='#{pane_width} '
  [ -z "${3:-}" ] || args=(--limit ${ORSTOP[@]+"${ORSTOP[@]}"})
  [ -z "$BELOW_WAS" ] || args+=(--below-was "$BELOW_WAS")
  SEEN=unread; WHY="the pane did not answer"; COUNT=0; ASKED=""; AT=""; ROW=""
  # One command list, so that the cursor belongs to the screen; bounded, since a server in trouble may not answer.
  out="$(run_bounded 5 -- "$KEY_TMUX" -S "$SOCK" display-message -p -t "$KEY_TARGET" "$width_field"'#{pane_id} #{pane_pid} #{cursor_x} #{cursor_y} #{pane_in_mode}'"$(on_row "$1" ' %s')" \; capture-pane -e -p -t "$KEY_TARGET" 2>/dev/null)" || return 1
  header="${out%%$'\n'*}"; first="$header"
  if [ -n "$KEY_WORKSPACE" ]; then
    WIDTH="${first%% *}"; first="${first#* }"
    [[ "$WIDTH" =~ ^[1-9][0-9]*$ ]] || return 1
  fi
  read -r _ pid _ _ _ ROW <<< "$first"; AT="${first%"${ROW:+ $ROW}"}"
  # Git Bash would rewrite a line such as /clear as a path on its way to a native program.
  said="$(printf '%s%s\n' "$AT" "${out#"$header"}" | MSYS2_ARG_CONV_EXCL=--holds= "$PY" "$REPO/src/delivery/pane_gate.py" may-key --runtime "$RUNTIME" --width "${WIDTH:-0}" "--holds=$1" --below "$2" ${args[@]+"${args[@]}"})"
  [ -n "$said" ] || { AT=""; return 1; }
  read -r SEEN COUNT ASKED WHY <<< "$said"
  [ -z "$KEY_WORKSPACE" ] || [ -n "$ASKED" ] || { SEEN=unread; WHY="the pane check was incomplete"; return 1; }
  [ "${AT%% *}" = "$PANE0" ] || { SEEN=away; WHY="another pane stands in its place"; }
  if [ -n "$KEY_WORKSPACE" ] && [ "$pid" != "${EXPECT[1]}" ]; then
    SEEN=away; WHY="another process runs in the pane"; AT=""
  fi
  [ "$SEEN" = may ] || return 1
  # Kept by every later refusal that has no words of its own.
  WHY="the screen allowed it, but a later check did not"
}
# key_when <held text> <known|dialog|clear> <limit|""> <keys...>. Exit 1 means nothing went.
# The server checks pane, process and cursor again when it applies the key.
key_when() {
  local holds="$1" below="$2" limit="$3" id pid x y mode pred rc again=(); shift 3
  [ -n "$KEY_WORKSPACE" ] || still || no_longer
  look "$holds" "$below" "$limit" || return 1
  if ! account; then
    WHY="the account $SESSION was started with is not the one signed in now, or is not known"
    [ -n "$KEY_WORKSPACE" ] || account_refused
    log_notifier "no key sent: $WHY"
    return 1
  fi
  read -r id pid x y mode <<< "$AT"
  [ -z "${EXPECT[1]:-}" ] || [ "$pid" = "${EXPECT[1]}" ] || { SEEN=away; WHY="another process runs in the pane"; return 1; }
  pred="#{&&:#{==:#{pane_id} #{pane_pid},$id $pid},#{==:#{cursor_x} #{cursor_y},$x $y}}"
  [ -z "$KEY_WORKSPACE" ] || pred="#{&&:$pred,#{==:#{pane_width},$WIDTH}}"
  # The server names only the first such row. An earlier copy of the line scrolls up when the session takes ours.
  [ "${ROW:-0}" = 0 ] || pred="#{&&:$pred,#{==:$(on_row "$holds" %s),$ROW}}"
  # Typing leaves a pane's mode, as it always did; Enter and Backspace are never sent into one.
  if [ "$1" != -l ]; then
    [ "$mode" = 0 ] || { SEEN=away; WHY="the pane is being scrolled"; return 1; }
    pred="#{&&:$pred,#{==:#{pane_in_mode},0}}"
  fi
  if [ -n "$KEY_WORKSPACE" ] && [ "$1" = Enter ] && stop_asked; then WHY="this notifier is being stopped"; return 1; fi
  # Between this look and the key, Windows starts several programs: the same is asked once more right before it.
  [ -z "$WINDOWS" ] || again=(--look-again "$ASKED${ACCOUNT:+.$ACCOUNT}")
  "$KEY_SENDER" ${again[@]+"${again[@]}"} --fence-keys "$pred" -- "$@"; rc=$?
  case "$rc" in
    0) ;;
    1) SEEN=moved; WHY="the pane changed as the key went, or it was not sent" ;;
    75) WHY="another sender or a person has the keyboard" ;;
    124) WHY="tmux did not answer in time" ;;
    *) WHY="the key was refused (exit code $rc)" ;;
  esac
  return "$rc"
}

# 0 once the box itself is seen empty after the Enter, its cursor there or not. A menu that stands there instead may have taken it.
taken() {
  local t0=$SECONDS BELOW_WAS=""
  until look "" dialog || { [ "$SEEN" = away ] && [ "${AT%% *}" = "$PANE0" ]; }; do
    [ $((SECONDS - t0)) -lt "$DRAW_S" ] || return 1
    sleep "$STEP"
  done
}

# The PID comes from the delivery's incarnation. Each screen supplies its own width.
notifier_pane() {
  local info pid
  KEY_TARGET="$1"; KEY_TMUX=tmux; KEY_WORKSPACE="$WORKSPACE_DIR"
  RUNTIME="$CORE_RUNTIME"; PY="$NOTIFIER_PY"; SOCK="$TMUX_SOCKET"
  BELOW_WAS=""; DRAW_S="$SUBMIT_CONFIRM_TIMEOUT"; STEP="$POLL_INTERVAL"
  info="$(tmux -S "$SOCK" display-message -p -t "$KEY_TARGET" '#{pane_id} #{pane_pid}')" || return 1
  read -r PANE0 pid <<< "${info%$'\r'}"
  [[ "$PANE0" =~ ^%[0-9]+$ ]] || return 1
  case "$KEY_TARGET" in %*|*.%*) [ "${KEY_TARGET##*.}" = "$PANE0" ] || return 1 ;; esac
  [[ "$pid" =~ ^[0-9]+$ ]] && [ "$pid" = "${2%%:*}" ] || return 1
  EXPECT=(--expected-pid "$pid")
}

# Recheck under the lock: another notifier may have delivered while this one waited.
notifier_may_submit() {
  local rc=0
  if has_result "$1"; then log_notifier "$1 already has its result"; return 1; fi
  "$NOTIFIER_PY" "$DISPATCH_PY" inflight-live "$INFLIGHT_DIR" "$1" "$2" || rc=$?
  [ "$rc" = 1 ] && return 0
  log_notifier "$1 may already be in flight; awaiting its result without replay"
  return 1
}

codex_below_mark() {
  "$PY" "$REPO/src/delivery/pane_gate.py" below-mark --runtime codex --width "${WIDTH:-0}"
}

notifier_finished() {
  # The record of an unsent line stays until line_without_task has seen the line gone from the box.
  if [ "$CORE_RUNTIME" = claude ] && { [ -z "$IN_BOX" ] || [ "$LINE_FILE" != "$1" ]; }; then rm -f "$PARTIAL_DIR/$1" || true; fi
  "$NOTIFIER_PY" "$DISPATCH_PY" inflight-clear "$INFLIGHT_DIR" "$1"
}

notifier_prompt_marker() {
  printf '%s' "$3" | "$NOTIFIER_PY" "$DISPATCH_PY" "$1" "$INFLIGHT_DIR" "$2" "$4" ${BELOW_WAS:+"$BELOW_WAS"}
}

notifier_staged() {
  local filename="$1" prompt="$2" incarnation="$3" was="" shot
  if [ -f "$INFLIGHT_DIR-staged/$filename" ]; then
    was="$(notifier_prompt_marker staged-match "$filename" "$prompt" "$incarnation")" || return 1
  elif [ "$CORE_RUNTIME" = claude ]; then
    # The last chunk can finish drawing after a partial paste was recorded.
    "$NOTIFIER_PY" "$DISPATCH_PY" inflight-live "$PARTIAL_DIR" "$filename" "$incarnation" || return 1
  else
    return 1
  fi
  BELOW_WAS="${was%$'\r'}"
  if look "$prompt" dialog; then [ "$CORE_RUNTIME$BELOW_WAS" = codex ] || return 0; fi
  [ "$CORE_RUNTIME" = codex ] && [ "$SEEN" != away ] || return 1
  # Something below the box is not as it was at the typing: then only Codex's own rows may stand there, and stay.
  shot="$(tmux -S "$SOCK" capture-pane -e -p -t "$KEY_TARGET")" || return 1
  [ "$(printf '%s\n' "$shot" | "$PY" "$REPO/src/delivery/pane_gate.py" box-holds --staged="$prompt" --width "${WIDTH:-0}" --below="" 2>/dev/null)" = exact ] \
    || { WHY="something else stands in or below the box"; return 1; }
  BELOW_WAS="$(printf '%s\n' "$shot" | codex_below_mark)" && [ -n "$BELOW_WAS" ] && look "$prompt" dialog
}

notifier_overdue() {
  local filename="$1" episode message program=Codex
  [ "$CORE_RUNTIME" != claude ] || program="Claude Code"
  [ -f "$INFLIGHT_DIR/$filename" ] || return 0
  episode="$("$NOTIFIER_PY" "$DISPATCH_PY" inflight-overdue "$INFLIGHT_DIR" "$filename" "$COMPLETION_TIMEOUT")" || return 0
  has_result "$filename" && return 0
  message="I don't know whether $filename reached $program. Check the $program window and its task history before sending it again. I won't retry automatically."
  if [ "$CORE_RUNTIME" = claude ]; then
    alert_composer_block "$filename" 0 "$message" "$episode"
  else
    note_idle_timeout "$SESSION" "$message" "$episode"
  fi
}

notifier_delivery_notice() {
  local key="composer-block-${SUTANDO_INSTANCE_ID:-core}" message="$1" episode="$2" outcome
  outcome="$(run_bounded 10 -- "$NOTIFIER_PY" "$REPO/src/owner_notice.py" --workspace "$WORKSPACE_DIR" --key "$key" \
    --episode "$episode" --message "$message" 2>/dev/null)" || true
  case "$outcome" in
    sent*) run_bounded 10 -- "$NOTIFIER_PY" "$REPO/src/owner_notice.py" --workspace "$WORKSPACE_DIR" --key "$key" \
             --episode "$episode" --ack >/dev/null 2>&1 || true ;;
    pending*) ;;
    *) log_notifier "Could not confirm the owner notice. $message" ;;
  esac
}

# erase_text <text>: takes out what the box holds, as long as it is exactly that. 0 once the box was seen empty.
# One Backspace takes at least one code point, so COUNT of them empty the box; those too many find nothing to take.
erase_text() {
  local text="$1" t0=$SECONDS
  # A box is read without the spaces at its end.
  text="${text%"${text##*[! ]}"}"
  [ -n "$text" ] || return 0
  until look "$text" clear; do
    # Right after a key the box may still be being drawn: a busy program shows it empty until then.
    if [ $((SECONDS - t0)) -ge "$DRAW_S" ]; then
      [ "$SEEN" = empty ] || return 1
      # Empty for one look may only be a box that is drawn anew.
      sleep "$STEP"
      if look "$text" clear; then break; fi
      [ "$SEEN" = empty ]; return
    fi
    sleep "$STEP"
  done
  key_when "$text" clear "" -N "$COUNT" BSpace || return 1
  taken || { WHY="it was erased, but the box was not seen empty"; return 1; }
}

# While a line may be in the box no stop signal ends the notifier. The supervisor repeats it each second, so none is lost.
# IN_BOX: what of the line of LINE_FILE was typed and not sent, kept until another line is typed.
IN_BOX="" LINE_FILE="" UNWANTED=""
line_begin() {
  [ -z "${STOP_TRAPS:-}" ] || return 0
  STOP_TRAPS="$(trap -p HUP INT TERM)"
  trap '' HUP INT TERM
}
line_end() {
  eval "${STOP_TRAPS:-}"
  STOP_TRAPS=""
}

# The supervisor leaves this file before it signals: from then on a session watcher announces the tasks.
stop_asked() { [ -n "${SUTANDO_NOTIFIER_STOP_FILE:-}" ] && [ -f "$SUTANDO_NOTIFIER_STOP_FILE" ]; }

line_unwanted() {
  [ -n "${IN_BOX:-}" ] || return 1
  if stop_asked; then UNWANTED="this notifier is being stopped"; fi
  [ -n "$UNWANTED" ]
}

# An unsent line whose task has its result would stand in the way of the next one. Inside a delivery line_take_back follows.
line_answered() {
  [ -n "${IN_BOX:-}" ] && [ "$LINE_FILE" = "$1" ] || return 0
  UNWANTED="its task has its result"
  line_settle
}
# Asked again at each task while another sender holds the keyboard.
line_settle() { [ -z "${UNWANTED:-}" ] || [ -n "${STOP_TRAPS:-}" ] || line_cleanup; }

# Takes up the unsent line of the newest record again: an earlier notifier may have typed it, and other keys use the same settings.
line_recall() {
  local found incarnation folder name text rc=0 any=""
  for folder in "$INFLIGHT_DIR-staged" ${PARTIAL_DIR:+"$PARTIAL_DIR"}; do
    [ -d "$folder" ] || continue
    # A folder that can't be listed is not an empty one.
    if found="$(ls "$folder" 2>/dev/null)" && [ -z "$found" ]; then continue; fi
    any=1
  done
  [ -n "$any" ] || return 0
  TARGET="$(core_target)" && incarnation="$(pane_incarnation "$TARGET")" && notifier_pane "$TARGET" "$incarnation" || return 0
  found="$("$NOTIFIER_PY" "$DISPATCH_PY" unsent-line "$INFLIGHT_DIR" "$incarnation" ${PARTIAL_DIR:+"$PARTIAL_DIR"})" || rc=$?
  # 3: every record names another program. It may be in the window again later, so its record stays.
  [ "$rc" != 3 ] || IN_BOX=""
  case "$rc" in
    0|3) LINE_UNREAD="" ;;
    *) [ -n "${LINE_UNREAD:-}" ] || log_notifier "the record of a typed line can't be read; if the line is still in the input box, nothing else is typed"
       LINE_UNREAD=1 ;;
  esac
  [ "$rc" = 0 ] || return 0
  found="${found%$'\r'}"
  name="${found%%$'\t'*}"; found="${found#*$'\t'}"; text="${found#*$'\t'}"
  # No text: what landed in the box could not be told. This notifier may still know what it typed.
  if [ -z "$text" ] && [ "$name" = "${LINE_FILE:-}" ]; then return 0; fi
  LINE_FILE="$name"; BELOW_WAS="${found%%$'\t'*}"; IN_BOX="$text"
}

# Whether our unsent line may stand in the box: only an empty one says no, a low window shows just a part of it.
line_stands() { [ -n "${IN_BOX:-}" ] && { look "$IN_BOX" dialog || [ "$SEEN" != empty ]; }; }
line_first() { [ -n "${IN_BOX:-}" ] && [ -e "$queue_dir/$LINE_FILE" ] && line_stands; }

# Before each look at the queue: a line whose task is not in it would stand in the way of all others.
line_without_task() {
  line_recall
  [ -n "${IN_BOX:-}" ] && [ -n "$LINE_FILE" ] && [ ! -e "$queue_dir/$LINE_FILE" ] || return 0
  # A failed try can hold the keyboard for some seconds, so there is one only every half minute.
  [ -z "${LINE_TRIED:-}" ] || [ $((SECONDS - LINE_TRIED)) -ge 30 ] || return 0
  if line_stands; then
    UNWANTED="its task does not wait any more"
    LINE_TRIED=$SECONDS
    line_settle
    [ -n "$IN_BOX" ] || LINE_TRIED=""
  elif core_is_idle; then
    IN_BOX=""
    rm -f "$INFLIGHT_DIR-staged/$LINE_FILE" ${PARTIAL_DIR:+"$PARTIAL_DIR/$LINE_FILE"} || true
  fi
}

# line_resume <submit_task's mode>: the line of line_first goes before any other task. 1 while it is still unsent.
line_resume() {
  local filename="$LINE_FILE" why
  WHY="nothing was tried"
  submit_task "$filename" ${1:+"$1"}
  [ -n "${IN_BOX:-}" ] && [ "$LINE_FILE" = "$filename" ] || { LINE_SAID=""; return 0; }
  why="the typed line of $filename was not sent, and nothing else is typed until the input box is empty: $WHY"
  [ "$why" = "${LINE_SAID:-}" ] || log_notifier "$why"
  LINE_SAID="$why"
  return 1
}

# An unwanted unsent line goes out again, while this notifier still holds the keyboard.
line_take_back() {
  local was="${BELOW_WAS:-}" BELOW_WAS="" DRAW_S="${DRAW_S:-0}" rest="" why="" left=""
  # Only with the keyboard: line_begin comes before it and line_end after it.
  [ -n "${STOP_TRAPS:-}" ] && line_unwanted || return 0
  # The supervisor waits 90 s for all of this.
  [ "$DRAW_S" -le 20 ] || DRAW_S=20
  # Codex can hide its footer: then only what stood below before the typing says that no dialog is there.
  look "$IN_BOX" clear || BELOW_WAS="$was"
  if ! erase_text "$IN_BOX"; then
    left=1; why="$WHY"
    # An earlier Claude notifier may have been killed before it typed the last chunk of its record. Not once all was typed.
    if [ "$CORE_RUNTIME" = claude ] && [ -f "$PARTIAL_DIR/$LINE_FILE" ] && [ ! -f "$INFLIGHT_DIR-staged/$LINE_FILE" ]; then
      rest="$(text_before_last_chunk "$IN_BOX")"
    fi
    if [ -n "$rest" ] && look "$rest" clear; then
      if erase_text "$rest"; then left=""; else why="$WHY"; fi
    fi
  fi
  if [ -z "$left" ]; then
    IN_BOX=""
    [ -z "$LINE_FILE" ] || rm -f "$INFLIGHT_DIR-staged/$LINE_FILE" ${PARTIAL_DIR:+"$PARTIAL_DIR/$LINE_FILE"} || true
    log_notifier "took $LINE_FILE out of the input box again: $UNWANTED"
    UNWANTED=""
  else
    UNWANTED=""
    log_notifier "$LINE_FILE may still be in the input box: $why"
  fi
}

# At the notifier's end: a line whose Enter was refused before the stop came still stands in the box.
line_cleanup() {
  line_unwanted || return 0
  hold_line "$NOTIFIER_PY" "$TMUX_SOCKET" "$SESSION" 2 || return 0
  line_begin
  # The window is as low again as it was: a long line is read only in a taller one.
  local short grown="$WINDOW_GROWN"; short="$(rows_short "$IN_BOX")"
  [ "$short" = 0 ] || grow_window "$short" || true
  line_take_back
  [ "$grown" = 1 ] || restore_window
  drop_line
  line_end
}

# 1 means withheld. 2 keeps the marker without claiming a socket failure (125).
notifier_enter() {
  local label="$1" prompt="$2" incarnation="$3" marker="${4-$1}" rc=0
  IN_BOX="$prompt" LINE_FILE="$marker" UNWANTED=""
  if [ -n "$marker" ]; then
    notifier_prompt_marker begin-enter "$marker" "$prompt" "$incarnation" || { WHY="its record could not be written"; return 1; }
  fi
  key_when "$prompt" dialog "" Enter || rc=$?
  case "$rc" in
    0) IN_BOX=""; taken && return 0 ;;
    1|2|75|124)
      if [ -n "$marker" ]; then
        notifier_prompt_marker withheld "$marker" "$prompt" "$incarnation" || { WHY="$WHY; its record could not be written"; return 1; }
      fi
      log_notifier "Enter withheld for $label (rc $rc): $WHY"
      return 1 ;;
    125) IN_BOX=""; log_notifier "delivery of $label blocked pending socket recovery"; return 125 ;;
  esac
  IN_BOX=""
  log_notifier "$label: not known whether it arrived; no further keys will be sent"
  return 2
}
