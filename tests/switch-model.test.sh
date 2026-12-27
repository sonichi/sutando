#!/usr/bin/env bash
# switch-model.sh: records the switch, preflights the pane, types /model through
# the shared sender. It NEVER writes settings.json — the CLI persists /model
# itself. tmux is a PATH shim; python is the real resolver.
set -u
HERE="$(cd "$(dirname "$0")/.." && pwd)"; export TMUX_FAKE_UNWRAP="$HERE/tests/lib/tmux-fake-unwrap.sh"; T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
# The unflagged `run` resolves the runtime descriptor, which writes health state to the workspace.
export SUTANDO_TEST_MODE=1 SUTANDO_WORKSPACE="$T/ws"
mkdir -p "$T/bin" "$T/cfg" "$T/state"
cat > "$T/bin/tmux" <<'SH'
#!/usr/bin/env bash
# Hang the Nth Enter before tmux takes its ticket (the sender revokes: 124) or after (125).
if [ "${1:-}" = -u ] && [ "${4:-}" = if-shell ] && case "${6:-}" in *"'Enter'"*) true;; *) false;; esac; then
  n=$(( $(grep -c -- " Enter$" "$TMUX_LOG" 2>/dev/null) + 1 ))
  [ "${TMUX_HANG_UNCLAIMED_ENTER_N:-0}" = "$n" ] && exec sleep 60
  [ "${TMUX_HANG_CLAIMED_ENTER_N:-0}" = "$n" ] && { sh -c "$5"; exec sleep 60; }
fi
. "$TMUX_FAKE_UNWRAP"
printf '%s\n' "$*" >> "$TMUX_LOG"
[ -n "${TMUX_FAIL:-}" ] && exit 1
# The core has one window, index 0: what the shared core-target lookup asks first.
case " $* " in *" list-windows "*) echo 0; exit 0;; esac
# One failed capture, then normal: the first capture-pane call exits 1.
case " $* " in *" capture-pane "*) n=$(( $(cat "$TMUX_LOG.caps" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$TMUX_LOG.caps"; [ "${TMUX_FAIL_CAPTURE_N:-0}" = "$n" ] && exit 1;; esac
case " $* " in *" capture-pane "*)
  [ -n "${TMUX_CAP_DELAY:-}" ] && sleep "$TMUX_CAP_DELAY"
  # A host's hold arriving while the switch runs: at the first pane read, or once /model is in.
  [ -z "${TMUX_HOLD_AT_CAPTURE:-}" ] || : > "$TMUX_HOLD_AT_CAPTURE"
  [ -z "${TMUX_HOLD_AFTER_MODEL:-}" ] || ! grep -q -- " Enter$" "$TMUX_LOG" || : > "$TMUX_HOLD_AFTER_MODEL"
  # State-driven pane: one acceptance line per /model sent; in TMUX_DIALOG mode the
  # newest send shows the confirm dialog from its Enter until a SECOND one lands.
  M=$(grep -c -- "-l /model" "$TMUX_LOG"); E=$(grep -c -- " Enter$" "$TMUX_LOG")
  k=$M; dlg=""
  if [ -n "${TMUX_DIALOG:-}" ] && [ "$M" -gt 0 ] && [ "$E" -eq "$M" ]; then k=$((M-1)); dlg="   ❯ 1. Yes, switch to $(grep -- "-l /model" "$TMUX_LOG" | tail -1 | sed 's/.*-l \/model //')\n     2. No, go back\n"; fi
  [ -n "${TMUX_NO_ACCEPT:-}" ] && { k=0; dlg=""; }
  # Render what the real CLI prints for each ACCEPTED send (display name, not id);
  # TMUX_ACCEPT_AS forces a different model's line; TMUX_PERSIST_SETTINGS mimics the CLI saving the pick.
  disp() { case "$1" in claude-opus-5-1*) echo "Opus 5.1";; opus*|claude-opus-5*) echo "Opus 5";; sonnet*|claude-sonnet-5*) echo "Sonnet 5";; haiku*|claude-haiku-4-5*) echo "Haiku 4.5";; fable*|claude-fable-5-1*) echo "Fable 5.1";; default) echo "Default (recommended)";; *) echo "$1";; esac; }
  acc=""; i=0
  while [ "$i" -lt "$k" ]; do
    i=$((i+1)); sent="$(grep -- "-l /model" "$TMUX_LOG" | sed -n "${i}p" | sed 's/.*-l \/model //')"
    name="${TMUX_ACCEPT_NAME:-$(disp "${TMUX_ACCEPT_AS:-$sent}")}"; case "${TMUX_ACCEPT_AS:-$sent}" in *'[1m]') [ -n "${TMUX_NO_SIZE:-}" ] || name="$name (1M context)";; esac
    acc="$acc  ⎿  Set model to $name and saved as your default\n"
    [ -n "${TMUX_PERSIST_SETTINGS:-}" ] && printf '{"model":"%s"}\n' "${TMUX_ACCEPT_AS:-$sent}" > "$TMUX_PERSIST_SETTINGS"
  done
  # The question takes the place of the input box, as Claude Code draws it.
  text="$acc${dlg:-${TMUX_PANE_TEXT:-────\n❯ \n────\n}}"
  # A look of the sender's: the line stands in the box until its Enter, and the pane, its process and its cursor lead the screen.
  case " $* " in *" display-message "*)
    typed="$(awk '/ Enter *$/{t=""} / -l /{t=$0; sub(/.* -l /, "", t)} END{print t}' "$TMUX_LOG")"
    [ -z "$typed" ] || [ -z "${TMUX_BLIND_ONCE_TYPED:-}" ] || exit 1
    [ -z "$typed" ] || { text="${text/❯ \\n/❯ $typed\\n}"; text="${text/❯\\xc2\\xa0\\n/❯ $typed\\n}"; }
    off=0; [ "$n" -lt "${TMUX_MOVED_FROM_N:-99999}" ] || off=9      # from the Nth look on its cursor stands elsewhere
    printf '%%1 4242 5 %s 0\n' "$(( off + $(printf '%b' "$text" | grep -n '^❯' | tail -1 | cut -d: -f1) - 1 ))";; esac
  printf '%b' "$text";; esac
case " $* " in *" capture-pane "*) ;; *" display-message "*"#{pane_id}"*) echo %1; exit 0;; esac
case " $* " in *" send-keys "*" Escape "*) [ -n "${TMUX_HANG_ESCAPE:-}" ] && exec sleep 60;; esac
case " $* " in *" send-keys "*" Enter ") [ -n "${TMUX_HANG_ENTER:-}" ] && exec sleep 60;; esac
exit 0
SH
chmod +x "$T/bin/tmux"
export PATH="$T/bin:$PATH" TMUX_LOG="$T/tmux.log" SUTANDO_TMUX_SOCKET="$T/default.sock"
printf '{"model":"claude-opus-5","permissions":{"allow":["Bash"]}}\n' > "$T/cfg/settings.json"; SETTINGS_BEFORE="$(cat "$T/cfg/settings.json")"
fails=0; ok(){ echo "  ok   $1"; }; fail(){ echo "  FAIL $1 — $2"; fails=$((fails+1)); }
run(){ : > "$TMUX_LOG"; rm -f "$TMUX_LOG.caps"; "$HERE/scripts/switch-model.sh" --accept-timeout 3 "$@" --state-dir "$T/state" --brain "$T/cfg" > "$T/out" 2> "$T/err"; echo $?; }
settings_untouched(){ [ "$(cat "$T/cfg/settings.json")" = "$SETTINGS_BEFORE" ]; }

rc=$(run 'gpt-5; rm -rf /'); [ "$rc" = 2 ] && ! grep -q send-keys "$TMUX_LOG" && [ ! -e "$T/state/model-switch.json" ] && ok "1 a non-claude name is refused (rc=2), nothing written or sent" || fail "1" "rc=$rc"
rc=$(run 'claude-fable-5-1[1m]'); [ "$rc" = 0 ] && ok "2 a full id with context tag switches (rc=0)" || fail "2" "rc=$rc $(cat "$T/err")"
settings_untouched && ok "3 settings.json is NEVER written (the CLI persists /model itself)" || fail "3 settings written" "$(cat "$T/cfg/settings.json")"
R=$(python3 -c "import json;d=json.load(open('$T/state/model-switch.json'));print(d['model'],d['previous'],d['ts'][:2],d['by'])")
case "$R" in "claude-fable-5-1[1m] claude-opus-5 20 skills/model-switch/scripts/switch-model.sh") ok "4 record carries model, previous (read from settings), a dated ts, the writer";; *) fail "4 record" "$R";; esac
grep -q -- "send-keys -t sutando-core -l /model claude-fable-5-1\[1m\]" "$TMUX_LOG" && grep -q -- "send-keys -t sutando-core Enter" "$TMUX_LOG" && ok "5 the live pane got '/model <id>' then Enter, literal, via the shared sender" || fail "5 tmux argv" "$(cat "$TMUX_LOG")"
grep -Fq -- "-S $SUTANDO_TMUX_SOCKET" "$TMUX_LOG" && ok "6 targets the core's socket (descriptor/env)" || fail "6 socket" ""
rc=$(TMUX_FAIL=1 run opus); [ "$rc" = 3 ] && ! grep -q send-keys "$TMUX_LOG" && [ ! -e "$T/state/.never" ] && ok "7 no live session: exit 3, nothing sent" || fail "7" "rc=$rc"
rc=$(run sonnet --dry-run); [ "$rc" = 0 ] && ! grep -q send-keys "$TMUX_LOG" && ok "8 --dry-run sends nothing" || fail "8" "rc=$rc"
touch "$T/statefile"; rc=$("$HERE/scripts/switch-model.sh" sonnet --state-dir "$T/statefile" --brain "$T/cfg" > "$T/out" 2> "$T/err"; echo $?)
[ "$rc" = 1 ] && grep -q "nothing changed" "$T/err" && settings_untouched && ok "9 unwritable state path: exit 1, 'nothing changed', settings untouched" || fail "9" "rc=$rc $(cat "$T/err")"
rc=$(TMUX_PANE_TEXT='────\n❯ half-typed message\n────\n' run haiku); [ "$rc" = 5 ] && ! grep -q send-keys "$TMUX_LOG" && grep -q "half-typed" "$T/err" && ok "10 pending text in the input box: exit 5, nothing sent, text quoted" || fail "10" "rc=$rc $(cat "$T/err")"
rc=$(TMUX_PANE_TEXT='✽ Thinking… (12s)\n────\n❯\xc2\xa0\n────\n' run haiku); [ "$rc" = 0 ] && grep -q "send-keys -t sutando-core -l /model haiku" "$TMUX_LOG" && ok "11 a clear prompt (nbsp, turn running) still sends — the CLI queues it" || fail "11" "rc=$rc $(cat "$T/err")"
rc=$(SUTANDO_CORE_RUNTIME=codex run opus); [ "$rc" = 2 ] && ! grep -q send-keys "$TMUX_LOG" && grep -q "not a Codex model" "$T/err" && ok "12 codex runtime: a Claude alias is refused (rc=2), nothing sent (tests/switch-model-codex.test.sh covers the Codex switch)" || fail "12" "rc=$rc"
mkdir -p "$T/Brain With Spaces"; printf '{"model":"claude-opus-5"}\n' > "$T/Brain With Spaces/settings.json"
printf '{"brain":"%s","socket":"/private/tmp/socket path/s.sock","session":"core name"}\n' "$T/Brain With Spaces" > "$T/desc.json"
rc=$(env -u SUTANDO_TMUX_SOCKET -u SUTANDO_TMUX_SESSION "$HERE/scripts/switch-model.sh" haiku --dry-run --descriptor-file "$T/desc.json" --state-dir "$T/state" > "$T/out" 2> "$T/err"; echo $?)
grep -q "Brain With Spaces/settings.json" "$T/out" && grep -q -- "-S /private/tmp/socket path/s.sock -t core name" "$T/out" && ok "13 descriptor paths with spaces reach brain/socket/session intact" || fail "13" "$(cat "$T/out")"
! grep -Eq '(^|[^a-z-])python3( |$)' "$HERE/skills/model-switch/scripts/switch-model.sh" && grep -q 'python-bin' "$HERE/skills/model-switch/scripts/switch-model.sh" && ok "14 no bare python3; python via python-bin" || fail "14" ""
! grep -q "capture-pane\|send-keys" "$HERE/skills/model-switch/scripts/switch-model.sh" && ok "15 the script touches no tmux itself — the shared sender does" || fail "15" ""
# overlapping switches linearize: record and last live command agree, sends do not interleave
: > "$TMUX_LOG"; (TMUX_CAP_DELAY=0.5 "$HERE/scripts/switch-model.sh" sonnet --state-dir "$T/state" --brain "$T/cfg" >/dev/null 2>&1) & sleep 0.1
("$HERE/scripts/switch-model.sh" haiku --state-dir "$T/state" --brain "$T/cfg" >/dev/null 2>&1) & wait
REC=$(python3 -c "import json;print(json.load(open('$T/state/model-switch.json'))['model'])"); LASTSEND=$(grep -- "-l /model" "$TMUX_LOG" | tail -1 | sed 's/.*\/model //')
[ "$REC" = "$LASTSEND" ] && ok "16 overlapping switches linearize: record=$REC last-send=$LASTSEND" || fail "16 race" "record=$REC last-send=$LASTSEND"
SEQ="$(grep send-keys "$TMUX_LOG" | sed -E 's/.*-l \/model (sonnet|haiku)$/lit:\1/; s/.*Enter$/enter/' | tr '\n' ' ')"
case "$SEQ" in "lit:sonnet enter lit:haiku enter "|"lit:haiku enter lit:sonnet enter ") ok "17 ...and the live sends do not interleave";; *) fail "17" "$SEQ";; esac
: > "$TMUX_LOG"; (TMUX_CAP_DELAY=0.5 "$HERE/scripts/switch-model.sh" sonnet --state-dir "$T/state" --brain "$T/cfg" --socket "$T/x.sock" >/dev/null 2>&1) & sleep 0.15
(bash "$HERE/scripts/tmux-send-line.sh" sutando-core watcher --socket "$T/x.sock" --skip-if-queued watcher >/dev/null 2>&1) & wait
SEQ="$(grep send-keys "$TMUX_LOG" | sed -E 's/.*-l \/model sonnet$/lit:model/; s/.*-l watcher$/lit:watcher/; s/.*Enter$/enter/' | tr '\n' ' ')"
case "$SEQ" in "lit:model enter lit:watcher enter "|"lit:watcher enter lit:model enter ") ok "18 cross-sender: a switch and an app watcher line serialize through one lock";; *) fail "18" "$SEQ";; esac
settings_untouched && ok "19 after every case above, settings.json is byte-identical to the start" || fail "19 settings" "$(cat "$T/cfg/settings.json")"
# --- the runtime gate fails closed: bogus / empty resolver output refuses before any record
rm -f "$T/state/model-switch.json"; : > "$T/tmux.log"
rc=$(SUTANDO_CORE_RUNTIME=bogus run opus); [ "$rc" = 4 ] && [ ! -e "$T/state/model-switch.json" ] && ! grep -q send-keys "$T/tmux.log" && grep -q "unrecognized\|could not be resolved" "$T/err" \
  && ok "20 unrecognized runtime: exit 4, no record, nothing sent" || fail "20 bogus runtime" "rc=$rc $(cat "$T/err")"
mkdir -p "$T/fakerepo/scripts"; printf '#!/bin/sh\ncase "$1" in core-runtime) exit 1;; *) exec bash "%s/scripts/sutando-config.sh" "$@";; esac\n' "$HERE" > "$T/fakerepo/scripts/sutando-config.sh"; chmod +x "$T/fakerepo/scripts/sutando-config.sh"
ln -sfn "$HERE/skills" "$T/fakerepo/skills"
ln -sfn "$HERE/src" "$T/fakerepo/src"
rc=$(bash "$T/fakerepo/skills/model-switch/scripts/switch-model.sh" opus --state-dir "$T/state" --brain "$T/cfg" > "$T/out" 2> "$T/err"; echo $?)
[ "$rc" = 4 ] && [ ! -e "$T/state/model-switch.json" ] && grep -q "could not be resolved" "$T/err" && ok "21 resolver exits nonzero: exit 4, no record" || fail "21 resolver failure" "rc=$rc $(cat "$T/err")"

# --- acceptance is VERIFIED from the pane, never inferred from the send
rm -f "$T/state/model-switch.json"
rc=$(TMUX_DIALOG=1 run opus); [ "$rc" = 6 ] && [ ! -e "$T/state/model-switch.json" ] && grep -q -- "send-keys -t sutando-core Escape" "$TMUX_LOG" && [ "$(grep -c -- ' Enter$' "$TMUX_LOG")" = 1 ] \
  && ok "22 warm-core confirm dialog without --confirm: exit 6, dialog cancelled (Escape), NO record" || fail "22" "rc=$rc $(cat "$T/err")"
rc=$(TMUX_DIALOG=1 run opus --confirm); R=$(python3 -c "import json;d=json.load(open('$T/state/model-switch.json'));print(d['model'],d['accepted'],d['confirmed'])" 2>/dev/null)
[ "$rc" = 0 ] && [ "$(grep -c -- ' Enter$' "$TMUX_LOG")" = 2 ] && [ "$R" = "opus True True" ] && grep -q "after confirming its dialog" "$T/out" \
  && ok "23 --confirm answers the dialog with ONE Enter, waits for acceptance, records confirmed=true" || fail "23" "rc=$rc R=$R $(cat "$T/err")"
rm -f "$T/state/model-switch.json"
rc=$(TMUX_NO_ACCEPT=1 run sonnet --accept-timeout 1); [ "$rc" = 8 ] && [ ! -e "$T/state/model-switch.json" ] && grep -q "no acceptance" "$T/err" \
  && ok "24 no acceptance line within the timeout: exit 8, NO record — the send is not the switch" || fail "24" "rc=$rc $(cat "$T/err")"
printf '{"permissions":{"allow":["Bash"]}}\n' > "$T/cfg/settings.json"; printf '{"model":"claude-opus-5"}\n' > "$T/state/model-switch.json"
rc=$(run haiku); R=$(python3 -c "import json;d=json.load(open('$T/state/model-switch.json'));print(d['previous'],d['previous_source'])" 2>/dev/null)
[ "$rc" = 0 ] && [ "$R" = "claude-opus-5 last-record" ] && ok "25 settings.json without a model key: previous falls back to the last record and names its source" || fail "25" "rc=$rc R=$R"
printf '%s\n' "$SETTINGS_BEFORE" > "$T/cfg/settings.json"
rc=$(run haiku); R=$(python3 -c "import json;d=json.load(open('$T/state/model-switch.json'));print(d['previous_source'])" 2>/dev/null)
[ "$rc" = 0 ] && [ "$R" = "settings.json" ] && ok "26 with a model key present, previous comes from settings.json" || fail "26" "rc=$rc R=$R"

# --- the accepted MODEL is matched, and previous is snapshotted BEFORE the send
rm -f "$T/state/model-switch.json"
rc=$(TMUX_ACCEPT_AS=haiku run opus --accept-timeout 1); [ "$rc" = 8 ] && [ ! -e "$T/state/model-switch.json" ] && grep -q "OF THAT MODEL" "$T/err" \
  && ok "27 the pane accepts a DIFFERENT model (Haiku while opus was asked): exit 8, NO record" || fail "27 wrong-model acceptance" "rc=$rc $(cat "$T/err")"
rc=$(run 'claude-fable-5-1[1m]'); R=$(python3 -c "import json;d=json.load(open('$T/state/model-switch.json'));print(d['model'])" 2>/dev/null)
[ "$rc" = 0 ] && [ "$R" = "claude-fable-5-1[1m]" ] && ok "28 a full id is matched against the CLI's display name (Fable 5.1)" || fail "28" "rc=$rc R=$R $(cat "$T/err")"
printf '{"model":"claude-fable-5-1[1m]"}\n' > "$T/cfg/settings.json"
rc=$(TMUX_PERSIST_SETTINGS="$T/cfg/settings.json" run opus); R=$(python3 -c "import json;d=json.load(open('$T/state/model-switch.json'));print(d['previous'],d['previous_source'])" 2>/dev/null); NOW=$(python3 -c "import json;print(json.load(open('$T/cfg/settings.json'))['model'])")
[ "$rc" = 0 ] && [ "$R" = "claude-fable-5-1[1m] settings.json" ] && [ "$NOW" = "opus" ] && ok "29 the CLI persisted the NEW model on acceptance; previous still records the model BEFORE the send" || fail "29 previous read after acceptance" "rc=$rc R=$R settings-now=$NOW"
printf '%s\n' "$SETTINGS_BEFORE" > "$T/cfg/settings.json"

# --- exact display name, and a blind pane is never a zero
rm -f "$T/state/model-switch.json"
rc=$(TMUX_ACCEPT_AS=claude-opus-5-1 run claude-opus-5 --accept-timeout 1); [ "$rc" = 8 ] && [ ! -e "$T/state/model-switch.json" ] \
  && ok "30 adjacent version: pane says 'Opus 5.1', claude-opus-5 requested -> exit 8, NO record" || fail "30 adjacent version" "rc=$rc $(cat "$T/err")"
rc=$(run claude-opus-5-1); R=$(python3 -c "import json;print(json.load(open('$T/state/model-switch.json'))['model'])" 2>/dev/null)
[ "$rc" = 0 ] && [ "$R" = "claude-opus-5-1" ] && ok "31 ...and the exact version is accepted (Opus 5.1)" || fail "31" "rc=$rc R=$R $(cat "$T/err")"
rc=$(TMUX_ACCEPT_AS=claude-opus-5-1 run opus); [ "$rc" = 0 ] && ok "32 an alias (opus) accepts whichever version the CLI chose" || fail "32 alias" "rc=$rc $(cat "$T/err")"
rm -f "$T/state/model-switch.json" "$T/tmux.log.caps"
# capture order in a run: the dry run (three, its look the last), BASELINE (4th), the send -- fail the 4th
rc=$(TMUX_FAIL_CAPTURE_N=4 run sonnet); [ "$rc" = 7 ] && ! grep -q -- "-l /model" "$TMUX_LOG" && [ ! -e "$T/state/model-switch.json" ] && grep -q "could not read the core pane" "$T/err" \
  && ok "33 the baseline capture fails: refuse BEFORE sending, nothing recorded (a blind pane is not a zero)" || fail "33 blind baseline" "rc=$rc $(cat "$T/err")"
rm -f "$T/tmux.log.caps"
# The capture counter must reset per run: run() truncates the log, so reset the counter with it.

# --- #4389: a picker the switch may leave on screen is attributed to it, and only while it can be
GREC="$T/state/self-opened-gate.sutando-core.json"; rm -f "$GREC"
rc=$(run haiku); [ "$rc" = 0 ] && [ ! -e "$GREC" ] && ok "34 accepted: the picker attribution is cleared" || fail "34" "rc=$rc $(ls "$T/state")"
rc=$(TMUX_DIALOG=1 run opus); [ "$rc" = 6 ] && [ ! -e "$GREC" ] && ok "35 dialog cancelled by the script itself: attribution cleared" || fail "35" "rc=$rc"
# The claim window must end within the 5s sighting slack of the exit, not run the full 32s.
closed(){ python3 -c "import json,sys,time;d=json.load(open('$GREC'));sys.exit(0 if d['claim_window_s']<32 and d['opened_at']+d['claim_window_s']<=time.time()+0.01+$1 else 1)" 2>/dev/null; }
rc=$(TMUX_NO_ACCEPT=1 run sonnet --accept-timeout 1); R=$(python3 -c "import json;d=json.load(open('$GREC'));print(d['opener'],d['kind'],d['dismiss_after_s'])" 2>/dev/null)
[ "$rc" = 8 ] && [ "$R" = "model-switch selection 300.0" ] && grep -q "dismissed after 300s" "$T/err" && closed 5 \
  && ok "36 no acceptance (picker may remain): attribution kept, delay from the manifest (300s), claim window closed at exit" || fail "36" "rc=$rc R=$R"
rc=$(MODEL_SWITCH_PICKER_DISMISS_AFTER_S=90 TMUX_NO_ACCEPT=1 run sonnet --accept-timeout 1); R=$(python3 -c "import json;print(json.load(open('$GREC'))['dismiss_after_s'])" 2>/dev/null)
[ "$rc" = 8 ] && [ "$R" = "90.0" ] && ok "37 env overrides the manifest delay" || fail "37" "rc=$rc R=$R"
rc=$(MODEL_SWITCH_PICKER_DISMISS_AFTER_S=90 TMUX_NO_ACCEPT=1 run sonnet --accept-timeout 1 --picker-dismiss-after 0); R=$(python3 -c "import json;print(json.load(open('$GREC'))['dismiss_after_s'])" 2>/dev/null)
[ "$rc" = 8 ] && [ "$R" = "0.0" ] && ok "38 --picker-dismiss-after overrides env (0 = never dismiss)" || fail "38" "rc=$rc R=$R"
rm -f "$GREC"; rc=$(run haiku --dry-run); [ "$rc" = 0 ] && [ ! -e "$GREC" ] && ok "39 --dry-run writes no attribution" || fail "39" "rc=$rc"
rm -f "$GREC"; rc=$(TMUX_DIALOG=1 TMUX_ACCEPT_AS=haiku run opus --confirm --accept-timeout 1)
[ "$rc" = 8 ] && [ -e "$GREC" ] && closed 5 && ok "40 confirmed but not accepted: attribution kept, claim window closed at exit" || fail "40" "rc=$rc $(cat "$T/err")"

rm -f "$GREC" "$T/state/model-switch.json"
rc=$(SUTANDO_TMUX_SOCKET="$T/escape.sock" TMUX_DIALOG=1 TMUX_HANG_ESCAPE=1 run opus)
[ "$rc" = 8 ] && [ -e "$GREC" ] && closed 5 && [ ! -e "$T/state/model-switch.json" ] && grep -q 'cancel failed (rc=125)' "$T/err" && ! grep -q 'Dialog cancelled' "$T/err" \
  && ok "41 Escape timeout: failed cancellation keeps attribution with a closed claim window" || fail "41" "rc=$rc $(cat "$T/err")"
: > "$TMUX_LOG"
TMUX_PANE_TEXT='   ❯ 1. Yes, switch to Opus 5\n     2. No, go back\n' TMUX_HANG_ESCAPE=1 bash "$HERE/skills/model-switch/scripts/pane-observe.sh" sutando-core --socket "$T/escape.sock" --model opus --cancel > "$T/out" 2> "$T/err"; rc=$?
[ "$rc" = 125 ] && ! grep -q CANCELLED "$T/out" && ! grep -q "send-keys" "$TMUX_LOG" && ok "42 pane observer refuses cancellation on the retained uncertainty lock" || fail "42" "rc=$rc $(cat "$T/out")"
rm -f "$GREC"; rc=$(SUTANDO_TMUX_SOCKET="$T/enter.sock" TMUX_HANG_ENTER=1 run haiku)
[ "$rc" = 7 ] && [ -e "$GREC" ] && closed 5 && grep -q 'may have applied (rc=125)' "$T/err" && [ ! -e "$T/state/model-switch.json" ] \
  && ok "43 uncertain /model Enter: attribution kept with a closed claim window, nothing recorded" || fail "43" "rc=$rc $(cat "$T/err")"
# --- the menu's version-free family aliases carry the 1M tag
rm -f "$T/state/model-switch.json"
rc=$(run 'sonnet[1m]'); R=$(python3 -c "import json;print(json.load(open('$T/state/model-switch.json'))['model'])" 2>/dev/null)
[ "$rc" = 0 ] && [ "$R" = "sonnet[1m]" ] && grep -q -- "-l /model sonnet\[1m\]" "$TMUX_LOG" && ok "44 a family alias with [1m] (sonnet[1m]) is sent and recorded as typed" || fail "44" "rc=$rc R=$R $(cat "$T/err")"
rc=$(run 'fable[1m]'); [ "$rc" = 0 ] && ok "45 fable[1m] is matched against the CLI's display name (Fable 5.1)" || fail "45" "rc=$rc $(cat "$T/err")"
bad=""; for m in 'sonnet[2m]' 'default[1m]' 'opusx' 'sonnet[1m]; rm -rf /' 'gpt[1m]'; do rc=$(run "$m"); [ "$rc" = 2 ] && ! grep -q send-keys "$TMUX_LOG" || bad="$bad $m:$rc"; done
[ -z "$bad" ] && ok "46 garbage around an alias (sonnet[2m], default[1m], opusx, injected suffix, gpt[1m]) is refused (rc=2), nothing sent" || fail "46" "$bad"
rc=$(TMUX_ACCEPT_NAME='Default (Opus 5 with 1M context)' run default); [ "$rc" = 0 ] && ok "63 default is confirmed by its own line even when that line names a 1M default" || fail "63" "rc=$rc $(cat "$T/err")"
rc=$(TMUX_ACCEPT_NAME='Opus 5 (1M context)' run opus); [ "$rc" != 0 ] && ok "64 an explicit non-1M alias is still not confirmed by a 1M line" || fail "64" "rc=$rc"
# --- the confirming Enter's own send verdict
rm -f "$GREC" "$T/state/model-switch.json"; rc=$(SUTANDO_TMUX_SOCKET="$T/confirm125.sock" TMUX_DIALOG=1 TMUX_HANG_CLAIMED_ENTER_N=2 run opus --confirm --accept-timeout 3)
[ "$rc" = 8 ] && [ -e "$GREC" ] && closed 5 && grep -q 'confirming Enter may have applied (rc=125)' "$T/err" && ! grep -q 'confirmed the dialog' "$T/err" && [ ! -e "$T/state/model-switch.json" ] \
  && ok "47 an uncertain confirming Enter is reported as such: attribution kept, nothing recorded" || fail "47" "rc=$rc $(cat "$T/err")"
rm -f "$GREC"; rc=$(SUTANDO_TMUX_SOCKET="$T/confirm124.sock" TMUX_DIALOG=1 TMUX_HANG_UNCLAIMED_ENTER_N=2 run opus --confirm --accept-timeout 3)
[ "$rc" = 8 ] && [ -e "$GREC" ] && closed 5 && grep -q 'confirming Enter was not sent (rc=124)' "$T/err" && ! grep -q 'confirmed the dialog' "$T/err" && [ ! -e "$T/state/model-switch.json" ] \
  && ok "48 a revoked confirming Enter is not reported as a confirmation" || fail "48" "rc=$rc $(cat "$T/err")"
OBSV="$HERE/skills/model-switch/scripts/pane-observe.sh"
: > "$TMUX_LOG"; TMUX_PANE_TEXT='   ❯ 1. Yes, switch to Opus 5\n     2. No, go back\n' bash "$OBSV" sutando-core --socket "$T/confirm125.sock" --model opus --wait --timeout 1 --answer-enter > "$T/out" 2> "$T/err"; rc=$?
[ "$rc" = 125 ] && [ ! -s "$T/out" ] && ! grep -q send-keys "$TMUX_LOG" && ok "49 the observer's Enter on a fenced socket returns 125, not TIMEOUT" || fail "49" "rc=$rc $(cat "$T/out")"
python3 -c "import sys; sys.path.insert(0, sys.argv[1]); import tmux_pane_keys; tmux_pane_keys.prepare_guard(sys.argv[2])" "$HERE/src" "$T/busy.sock"
python3 -c "import sys,time; sys.path.insert(0, sys.argv[1]); from file_lock import lock_fd; f=open(sys.argv[2],'ab'); lock_fd(f.fileno()); print('held', flush=True); time.sleep(30)" "$HERE/src" "$T/busy.sock.pane-keys-lock/mutex" > "$T/held" & HOLDER=$!
for _ in $(seq 50); do grep -q held "$T/held" && break; sleep 0.1; done
: > "$TMUX_LOG"; TMUX_PANE_TEXT='   ❯ 1. Yes, switch to Opus 5\n     2. No, go back\n' bash "$OBSV" sutando-core --socket "$T/busy.sock" --model opus --wait --timeout 1 --answer-enter > "$T/out" 2> "$T/err"; rc=$?
kill "$HOLDER" 2>/dev/null; wait "$HOLDER" 2>/dev/null
[ "$rc" = 75 ] && [ ! -s "$T/out" ] && ! grep -q send-keys "$TMUX_LOG" && ok "50 the observer's Enter while another sender holds the lock returns 75, not TIMEOUT" || fail "50" "rc=$rc $(cat "$T/out")"

# --- --offline: the core is down, so its settings carry the model to the next launch
# A running core, as the launcher sees one: a process named `claude` whose args name the session.
printf '#!/bin/bash\n[ -n "${PGREP_CORE:-}" ] && { echo "4242 claude"; exit 0; }; exit 1\n' > "$T/bin/pgrep"; chmod +x "$T/bin/pgrep"
printf '#!/bin/bash\n[ "$*" = "-p 4242 -o args=" ] && { echo "claude --name sutando-core --dangerously-skip-permissions"; exit 0; }; exec /bin/ps "$@"\n' > "$T/bin/ps"; chmod +x "$T/bin/ps"
printf '{"permissions":{"allow":["Bash"]}}\n' > "$T/cfg/settings.json"; rm -f "$T/state/model-switch.json"
rc=$(run sonnet --offline); R=$(python3 -c "import json;s=json.load(open('$T/cfg/settings.json'));r=json.load(open('$T/state/model-switch.json'));print(s['model'],s['permissions']['allow'][0],r['model'],r['accepted'])" 2>/dev/null)
[ "$rc" = 0 ] && [ "$R" = "sonnet Bash sonnet False" ] && ! grep -q send-keys "$TMUX_LOG" && grep -q "next launch" "$T/out" \
  && ok "51 --offline with no core writes the model into settings (other keys kept) and records it, nothing typed" || fail "51" "rc=$rc R=$R $(cat "$T/err")"
printf '{"model":"opus"}\n' > "$T/cfg/settings.json"
rc=$(PGREP_CORE=1 run haiku --offline); R=$(python3 -c "import json;print(json.load(open('$T/cfg/settings.json'))['model'])")
[ "$rc" = 9 ] && [ "$R" = "opus" ] && ok "52 --offline is refused while a core runs (rc=9), settings untouched" || fail "52" "rc=$rc R=$R"
printf 'not json' > "$T/cfg/settings.json"; rc=$(run haiku --offline)
[ "$rc" = 1 ] && [ "$(cat "$T/cfg/settings.json")" = "not json" ] && ok "53 --offline never overwrites settings it cannot read" || fail "53" "rc=$rc"


# --- #6291: a tmux server whose argv names the session is not a running core
REALPATH="${PATH#"$T/bin:"}"; REALTMUX="$(PATH="$REALPATH" command -v tmux)"
if [ -n "$REALTMUX" ]; then
  RS="$T/r.sock"; RSESS="smt-$$"
  "$REALTMUX" -S "$RS" new-session -d -s "$RSESS" sh -c 'sleep 60' claude --name "$RSESS"
  "$REALTMUX" -S "$RS" new-window -d -t "$RSESS" sleep 60; "$REALTMUX" -S "$RS" kill-window -t "$RSESS:0"
  printf '{"model":"opus"}\n' > "$T/cfg/settings.json"
  rc=$(PATH="$REALPATH" "$HERE/scripts/switch-model.sh" sonnet --offline --session "$RSESS" --socket "$RS" --state-dir "$T/state" --brain "$T/cfg" > "$T/out" 2> "$T/err"; echo $?)
  R=$(python3 -c "import json;print(json.load(open('$T/cfg/settings.json'))['model'])"); "$REALTMUX" -S "$RS" kill-server 2>/dev/null
  [ "$rc" = 0 ] && [ "$R" = sonnet ] && ok "54 --offline with only the session's tmux server left (its argv names the session) writes the model" || fail "54" "rc=$rc R=$R $(cat "$T/err")"
else
  ok "54 skipped: no real tmux on this host"
fi

# --- #6291: held for a provider limit, the session up but no core: the pick is written and the core started
hold(){ python3 -c "import json,sys,time;json.dump({'status':'held','until':time.time()+3600,'reason':'core paused: usage limit on claude-opus-5-5, resets later'},open(sys.argv[1],'w'))" "$T/state/core-limit-hold.json"; }
cat > "$T/launcher.sh" <<'SH'
#!/bin/bash
python3 -c "import json,sys;print(json.load(open(sys.argv[1]))['model'])" "$LCFG/settings.json" >> "$LCALLS"
python3 -c "import fcntl,sys;f=open(sys.argv[1],'a');fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB);print('lock-free')" "$LSTATE/.model-switch.lock" >> "$LCALLS" 2>/dev/null || echo lock-held >> "$LCALLS"
[ -n "${LAUNCH_HOLD:-}" ] && { echo "  ⏸ sutando-core not launched — core paused: usage limit on claude-sonnet-5, resets later" >&2; exit 75; }
exit 0
SH
chmod +x "$T/launcher.sh"; export LCALLS="$T/launch-calls" LCFG="$T/cfg" LSTATE="$T/state"
GW='gateway-keepalive: starting remote-gateway-bridge.py\n'
printf '{"model":"opus"}\n' > "$T/cfg/settings.json"; rm -f "$LCALLS"; hold
rc=$(TMUX_PANE_TEXT="$GW" run sonnet --confirm --launcher "$T/launcher.sh"); R=$(python3 -c "import json;print(json.load(open('$T/cfg/settings.json'))['model'])")
[ "$rc" = 0 ] && [ "$R" = sonnet ] && [ "$(tr '\n' ' ' < "$LCALLS")" = "sonnet lock-free " ] && ! grep -q -- "-l /model" "$TMUX_LOG" && grep -q "starting on sonnet" "$T/out" \
  && ok "55 a held core with no process: the pick is written, then the core is launched on it with the switch lock released" || fail "55" "rc=$rc R=$R calls=$(cat "$LCALLS" 2>/dev/null) $(cat "$T/err")"
printf '{"model":"opus"}\n' > "$T/cfg/settings.json"; rm -f "$LCALLS"; hold
rc=$(LAUNCH_HOLD=1 TMUX_PANE_TEXT="$GW" run sonnet --confirm --launcher "$T/launcher.sh")
[ "$rc" = 10 ] && grep -q "usage limit on claude-sonnet-5" "$T/err" && ok "56 a launch the gate still holds is reported (rc=10, with its reason), not as started" || fail "56" "rc=$rc $(cat "$T/err")"
printf '{"model":"opus"}\n' > "$T/cfg/settings.json"; rm -f "$LCALLS" "$T/state/core-limit-hold.json"
rc=$(TMUX_PANE_TEXT="$GW" run sonnet --confirm --launcher "$T/launcher.sh"); R=$(python3 -c "import json;print(json.load(open('$T/cfg/settings.json'))['model'])")
[ "$rc" = 7 ] && [ "$R" = opus ] && [ ! -e "$LCALLS" ] && ok "57 no hold: a down core is not started and its settings are untouched (rc=7: no input box is seen)" || fail "57" "rc=$rc R=$R"
hold; rm -f "$LCALLS"
rc=$(PGREP_CORE=1 TMUX_PANE_TEXT="$GW" run sonnet --confirm --launcher "$T/launcher.sh"); R=$(python3 -c "import json;print(json.load(open('$T/cfg/settings.json'))['model'])")
[ "$rc" = 7 ] && [ "$R" = opus ] && [ ! -e "$LCALLS" ] && ok "58 held but a core process runs: no settings write, no launch" || fail "58" "rc=$rc R=$R"
rm -f "$T/state/core-limit-hold.json"

# --- a sibling session's core (`<session>-worker`) is not this session's, in either name form
if command -v cc > /dev/null 2>&1; then
  printf '#include <unistd.h>\nint main(void){sleep(60);return 0;}\n' > "$T/c.c"; mkdir -p "$T/cb"; cc -o "$T/cb/claude" "$T/c.c"
  SS="smt-sib-$$"; n=58
  for form in "--name $SS-worker" "--name=$SS-worker"; do
    # shellcheck disable=SC2086
    "$T/cb/claude" $form < /dev/null > /dev/null 2>&1 & SIB=$!; sleep 0.3
    printf '{"model":"opus"}\n' > "$T/cfg/settings.json"
    rc=$(PATH="$REALPATH" "$HERE/scripts/switch-model.sh" sonnet --offline --session "$SS" --socket "$T/none.sock" --state-dir "$T/state" --brain "$T/cfg" > "$T/out" 2> "$T/err"; echo $?)
    R=$(python3 -c "import json;print(json.load(open('$T/cfg/settings.json'))['model'])"); n=$((n+1))
    [ "$rc" = 0 ] && [ "$R" = sonnet ] && ok "$n --offline is not refused by a sibling core ($form)" || fail "$n" "rc=$rc R=$R $(cat "$T/err")"
    printf '{"model":"opus"}\n' > "$T/cfg/settings.json"; rm -f "$LCALLS"; hold
    rc=$(PATH="$REALPATH" "$HERE/scripts/switch-model.sh" sonnet --confirm --session "$SS" --socket "$T/none.sock" --state-dir "$T/state" --brain "$T/cfg" --launcher "$T/launcher.sh" > "$T/out" 2> "$T/err"; echo $?)
    n=$((n+1))
    [ "$rc" = 0 ] && [ -s "$LCALLS" ] && ok "$n held: a sibling core does not stop the write and relaunch ($form)" || fail "$n" "rc=$rc $(cat "$T/err")"
    rm -f "$T/state/core-limit-hold.json"; kill "$SIB" 2>/dev/null; wait "$SIB" 2>/dev/null
  done
else
  ok "59-62 skipped: no cc to build a process named claude"
fi

# --- Claude Code 2.1.322 answers a [1m] switch without its size ("Set model to Sonnet 5.5 and saved as your
# default for new sessions") and saves the pick: the saved setting is the other half of the evidence.
mkdir -p "$T/cfg1m"; printf '{"model":"opus"}\n' > "$T/cfg1m/settings.json"; : > "$TMUX_LOG"; rm -f "$TMUX_LOG.caps"
rc=$(TMUX_NO_SIZE=1 TMUX_PERSIST_SETTINGS="$T/cfg1m/settings.json" "$HERE/scripts/switch-model.sh" 'sonnet[1m]' --accept-timeout 3 --state-dir "$T/state" --brain "$T/cfg1m" > "$T/out" 2> "$T/err"; echo $?)
R=$(python3 -c "import json;print(json.load(open('$T/state/model-switch.json'))['model'])")
[ "$rc" = 0 ] && [ "$R" = "sonnet[1m]" ] && ok "65 a [1m] switch answered without its size, its pick saved: switched (rc=0)" || fail "65" "rc=$rc R=$R $(cat "$T/err")"
printf '{"model":"opus"}\n' > "$T/cfg1m/settings.json"; : > "$TMUX_LOG"; rm -f "$TMUX_LOG.caps"
rc=$(TMUX_NO_SIZE=1 "$HERE/scripts/switch-model.sh" 'sonnet[1m]' --accept-timeout 2 --state-dir "$T/state" --brain "$T/cfg1m" > "$T/out" 2> "$T/err"; echo $?)
[ "$rc" = 8 ] && ok "66 the same line with the pick NOT saved stays unconfirmed (rc=8)" || fail "66" "rc=$rc $(cat "$T/err")"
printf '{"model":"sonnet[1m]"}\n' > "$T/cfg1m/settings.json"; : > "$TMUX_LOG"; rm -f "$TMUX_LOG.caps"
rc=$(TMUX_NO_SIZE=1 "$HERE/scripts/switch-model.sh" 'sonnet[1m]' --accept-timeout 2 --state-dir "$T/state" --brain "$T/cfg1m" > "$T/out" 2> "$T/err"; echo $?)
[ "$rc" = 8 ] && ok "67 the pick saved BEFORE the send and not saved again confirms nothing (rc=8)" || fail "67" "rc=$rc $(cat "$T/err")"
# --- a host's input hold (SUTANDO_CORE_INPUT_HOLD) set after the switch started stops its keys
printf '%s\n' "$SETTINGS_BEFORE" > "$T/cfg/settings.json"; rm -f "$T/state/model-switch.json" "$T/hold"
rc=$(SUTANDO_CORE_INPUT_HOLD="$T/hold" TMUX_HOLD_AT_CAPTURE="$T/hold" run opus --confirm)
[ "$rc" != 0 ] && ! grep -q send-keys "$TMUX_LOG" && [ ! -e "$T/state/model-switch.json" ] \
  && ok "68 a hold set after the switch started, before its send: no /model, no Enter, exit $rc, no record" || fail "68" "rc=$rc $(grep send-keys "$TMUX_LOG") $(cat "$T/err")"
rm -f "$T/hold" "$T/state/model-switch.json"
rc=$(SUTANDO_CORE_INPUT_HOLD="$T/hold" TMUX_HOLD_AFTER_MODEL="$T/hold" TMUX_DIALOG=1 run opus --confirm)
[ "$rc" != 0 ] && [ "$(grep -c -- ' Enter$' "$TMUX_LOG")" = 1 ] && [ ! -e "$T/state/model-switch.json" ] \
  && ok "69 a hold set once /model was typed: the confirming Enter is never sent, exit $rc, no record" || fail "69" "rc=$rc enters=$(grep -c -- ' Enter$' "$TMUX_LOG") $(cat "$T/err")"
rm -f "$T/hold" "$T/state/model-switch.json"
rc=$(SUTANDO_CORE_INPUT_HOLD="$T/hold" run opus); [ "$rc" = 0 ] && grep -q -- "-l /model opus" "$TMUX_LOG" \
  && ok "70 with the hold named but not set the switch runs as before" || fail "70" "rc=$rc $(cat "$T/err")"
rm -f "$T/state/model-switch.json"
# --- Claude Code echoes an id it does not know as it was typed, with no display name
UNKNOWN="claude-opus-5-6 and saved as your default for new sessions\n     Claude Code doesn't recognize the model \"claude-opus-5-6\", so it assumes a context window of 1m tokens"
rc=$(TMUX_ACCEPT_NAME="$UNKNOWN" run claude-opus-5-6); R=$(python3 -c "import json;print(json.load(open('$T/state/model-switch.json'))['model'])" 2>/dev/null)
[ "$rc" = 0 ] && [ "$R" = "claude-opus-5-6" ] && ok "71 an id the CLI does not know, echoed as typed, is accepted" || fail "71" "rc=$rc R=$R $(cat "$T/err")"
rm -f "$T/state/model-switch.json"
rc=$(TMUX_ACCEPT_NAME="claude-opus-5-65" run claude-opus-5-6 --accept-timeout 1); [ "$rc" = 8 ] && [ ! -e "$T/state/model-switch.json" ] \
  && ok "72 a longer id's line is not this one's: exit 8, NO record" || fail "72" "rc=$rc $(cat "$T/err")"

# --- Claude Code says the model cannot be used: exit 16 with its words, NO record; an older answer for another model is not one
GONE="❯ /model haiku\n  ⎿  Model 'haiku' is not available for your account.\n────\n❯ \n────\n"
rc=$(TMUX_NO_ACCEPT=1 TMUX_PANE_TEXT="$GONE" run haiku --accept-timeout 1); [ "$rc" = 16 ] && [ ! -e "$T/state/model-switch.json" ] && grep -q "cannot use 'haiku' here: Model 'haiku' is not available for your account" "$T/err" \
  && ok "73 a model this account cannot use: exit 16 with the CLI's words, NO record" || fail "73" "rc=$rc $(cat "$T/err")"
rc=$(TMUX_NO_ACCEPT=1 TMUX_PANE_TEXT="$GONE" run opus --accept-timeout 1); [ "$rc" = 8 ] && ok "74 ...and another model's answer says nothing about this one: exit 8" || fail "74" "rc=$rc $(cat "$T/err")"
C="$(SUTANDO_TEST_MODE=1 MODEL_SWITCH_CHOICES='opus=One' "$HERE/scripts/switch-model.sh" --choices)"; D="$(env -u MODEL_SWITCH_CHOICES "$HERE/scripts/switch-model.sh" --choices)"
[ "$C" = "opus=One" ] && case "$D" in *"default="*";"*) true;; *) false;; esac && ok "75 --choices prints the owner's list, or the manifest's" || fail "75" "'$C' '$D'"

rc=$(TMUX_BLIND_ONCE_TYPED=1 run haiku); [ "$rc" = 7 ] && grep -q -- "-l /model haiku" "$TMUX_LOG" && ! grep -q -- " Enter$" "$TMUX_LOG" && [ ! -e "$T/state/model-switch.json" ] \
  && ok "75b the line is typed, and the look before its Enter is not answered: no Enter, NO record" || fail "75b" "rc=$rc $(cat "$T/err")"
# --- --tell-unsent: 17 only while nothing of the switch was typed
rc=$(TMUX_FAIL_CAPTURE_N=3 run opus --tell-unsent); [ "$rc" = 17 ] && ! grep -q send-keys "$TMUX_LOG" && ok "76 --tell-unsent: a pane that could not be read before the send: exit 17, nothing typed" || fail "76" "rc=$rc $(cat "$T/err")"
rc=$(TMUX_FAIL_CAPTURE_N=3 run opus); [ "$rc" = 7 ] && ok "77 ...and without it the exit is 7 as before" || fail "77" "rc=$rc"
rc=$(TMUX_MOVED_FROM_N=5 run opus --tell-unsent); [ "$rc" = 17 ] && grep -q "send failed" "$T/err" && ! grep -q send-keys "$TMUX_LOG" && ok "77b the pane changes after the first check, before the first key: exit 17, nothing typed" || fail "77b" "rc=$rc $(cat "$T/err")"
rc=$(TMUX_NO_ACCEPT=1 run opus --tell-unsent --accept-timeout 1); [ "$rc" = 8 ] && grep -q -- "-l /model opus" "$TMUX_LOG" && ok "78 a switch typed and not accepted keeps its exit" || fail "78" "rc=$rc"
rc=$(TMUX_PANE_TEXT='────\n❯ half-typed message\n────\n' run opus --tell-unsent); [ "$rc" = 5 ] && ok "79 text in the input box stays exit 5" || fail "79" "rc=$rc"
rc=$(SUTANDO_TMUX_SOCKET="$T/enter2.sock" TMUX_HANG_ENTER=1 run opus --tell-unsent); [ "$rc" = 7 ] && grep -q -- "-l /model opus" "$TMUX_LOG" && ok "80 typed, then its Enter cannot be confirmed: exit 7, never 17" || fail "80" "rc=$rc $(cat "$T/err")"
rc=$(TMUX_PANE_TEXT='────\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n\n Esc to cancel · Tab to amend\n' run opus --tell-unsent); [ "$rc" = 19 ] && ! grep -q send-keys "$TMUX_LOG" && grep -q "question or a menu" "$T/err" && ok "80b a question on the screen: exit 19, never told as unsent text, nothing typed into it" || fail "80b" "rc=$rc $(cat "$T/err")"

# --- --auto-on-limit-owner: the owner's own word, or unset (the manifest's default is not his)
O=""; for v in off on 0; do O="$O$(SUTANDO_TEST_MODE=1 MODEL_SWITCH_AUTO_ON_LIMIT="$v" "$HERE/scripts/switch-model.sh" --auto-on-limit-owner) "; done; want="off on off "
[ -e "$HERE/.env" ] || { O="$O$(env -u SUTANDO_TEST_MODE MODEL_SWITCH_AUTO_ON_LIMIT=off "$HERE/scripts/switch-model.sh" --auto-on-limit-owner)"; want="${want}unset"; }
[ "$O" = "$want" ] && ok "81 --auto-on-limit-owner: on, off, or unset when nobody set it" || fail "81" "'$O'"

# --- --expect-account: a switch for one account's limit is not made on another; asked again right before each key
mkdir -p "$T/claude"; signed(){ printf '{"oauthAccount":{"accountUuid":"u-%s","emailAddress":"%s@example.test","organizationUuid":"o-%s"}}' "$1" "$1" "$1" > "$T/claude/.claude.json"; }
export CLAUDE_CONFIG_DIR="$T/claude"; signed a
# The launcher resolves the core's folder as the configured seat of a test-mode workspace.
mkdir -p "$T/seat"; printf '{"core_config_dirs":[{"id":"claude","type":"claude","env_name":"CLAUDE_CONFIG_DIR","synced":false,"value":"%s"}]}' "$T/claude" > "$T/seat/sutando.config.local.json"
export SUTANDO_TEST_MODE=1 SUTANDO_WORKSPACE="$T/seat"
A="$(python3 "$HERE/src/core_limit_hold.py" signed-in --workspace "$T")"
rm -f "$T/state/model-switch.json"
rc=$(run opus --tell-unsent --expect-account "$A"); [ "$rc" = 0 ] && [ -e "$T/state/model-switch.json" ] && ok "82 the account it was asked for: switched as ever" || fail "82" "rc=$rc A=$A $(cat "$T/err")"
rm -f "$T/state/model-switch.json"
for now in b none; do
  if [ "$now" = none ]; then rm -f "$T/claude/.claude.json"; else signed "$now"; fi
  rc=$(run opus --tell-unsent --expect-account "$A"); [ "$rc" = 18 ] && ! grep -q "send-keys" "$TMUX_LOG" && [ ! -e "$T/state/model-switch.json" ] \
    && ok "83 signed in to another account, or unreadable ($now): exit 18, no key, NO record" || fail "83 $now" "rc=$rc $(cat "$T/err")"
done
rc=$(run opus); [ "$rc" = 0 ] && ok "84 a switch by hand asks for no account" || fail "84" "rc=$rc $(cat "$T/err")"
rm -f "$T/state/model-switch.json"; signed a
rc=$(TMUX_DIALOG=1 TMUX_HOLD_AFTER_MODEL="$T/claude/.claude.json" run opus --confirm --expect-account "$A"); E=$(grep -c -- " Enter$" "$TMUX_LOG")
[ "$rc" = 18 ] && [ "$E" = 1 ] && grep -q "Escape" "$TMUX_LOG" && [ ! -e "$T/state/model-switch.json" ] && ok "85 it changes while Claude Code asks to confirm: its question is closed, not confirmed" || fail "85" "rc=$rc E=$E $(cat "$T/err")"
unset CLAUDE_CONFIG_DIR; export SUTANDO_WORKSPACE="$T/ws"

echo; [ $fails -eq 0 ] && echo "switch-model: all 86 checks pass" || { echo "switch-model: $fails FAILED"; exit 1; }
