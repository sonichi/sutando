#!/usr/bin/env bash
# One sender for lines typed into a core pane: session check, current-prompt
# read, queued-input policy, literal send + Enter. tmux is a PATH shim.
set -u
HERE="$(cd "$(dirname "$0")/.." && pwd)"; export TMUX_FAKE_UNWRAP="$HERE/tests/lib/tmux-fake-unwrap.sh"; T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
mkdir -p "$T/bin"; cat > "$T/bin/tmux" <<'SH'
#!/usr/bin/env bash
. "$TMUX_FAKE_UNWRAP"
printf '%s\n' "$*" >> "$TMUX_LOG"
case " $* " in *" has-session "*) [ -n "${TMUX_NO_SESSION:-}" ] && exit 1;; *" capture-pane "*) printf '%b' "${TMUX_PANE_TEXT:-────\n❯ \n────\n}";; esac
exit 0
SH
chmod +x "$T/bin/tmux"; export TMUX_LOG="$T/log"
# the script prefers the Homebrew path; make the shim win by shadowing lookup via PATH only when those are absent —
# so test the resolver through a private HOME-less environment: point both fixed paths away.
SEND="bash $HERE/scripts/tmux-send-line.sh"; fails=0
ok(){ echo "  ok   $1"; }; fail(){ echo "  FAIL $1 — $2"; fails=$((fails+1)); }
run(){ : > "$TMUX_LOG"; rm -f "$TMUX_LOG.n"; PATH="$T/bin:$PATH" $SEND "$@" > "$T/out" 2> "$T/err"; echo $?; }
# --- shim leg (always runs): policy and failure paths through the PATH shim, which the resolver finds first
cat > "$T/bin/tmux" <<'SH'
#!/usr/bin/env bash
. "$TMUX_FAKE_UNWRAP"
printf '%s\n' "$*" >> "$TMUX_LOG"
case " $* " in
  *" has-session "*) [ -n "${TMUX_NO_SESSION:-}" ] && exit 1;;
  *" capture-pane "*)
    [ -n "${TMUX_CAP_FAIL:-}" ] && exit 1
    [ -n "${TMUX_CAP_DELAY:-}" ] && sleep "$TMUX_CAP_DELAY"
    # TMUX_PANE_TEXT_AFTER, when set, is what the pane shows once a line was typed.
    n=$(( $(cat "$TMUX_LOG.n" 2>/dev/null || echo 0) + 1 )); printf %s "$n" > "$TMUX_LOG.n"
    [ -n "${TMUX_HANG_LATER_CAPTURE:-}" ] && grep -q -- " -l " "$TMUX_LOG" && exec sleep 60
    # Once Enter went out, a real composer is empty again.
    if [ -n "${TMUX_PANE_TEXT_SENT:-}" ] && grep -qE -- " Enter( |$)" "$TMUX_LOG"; then text="$TMUX_PANE_TEXT_SENT"
    elif [ -n "${TMUX_PANE_TEXT_AFTER+x}" ] && grep -q -- " -l " "$TMUX_LOG"; then text="$TMUX_PANE_TEXT_AFTER"
    else
      text="${TMUX_PANE_TEXT:-────\n❯ \n────\n}"
      # Unless a test says so, a line typed into Claude Code's empty box shows there.
      typed="$(awk '/ Enter *$/{t=""} / -l /{t=$0; sub(/.* -l /, "", t)} END{print t}' "$TMUX_LOG")"
      [ -z "$typed" ] || text="$(printf '%b' "$text" | awk -v line="$typed" '{r[NR]=$0; if ($0 ~ /^(\033\[[0-9;]*m)*❯/) at=NR} END{for(i=1;i<=NR;i++) print (i==at ? "❯ " line : r[i])}')"
    fi
    # The pane, its process and its cursor come with the screen when asked: in the last prompt row, unless a test says so.
    case " $* " in *"display-message"*"cursor_y"*)
      row="$(printf '%b' "$text" | grep -n '❯' | tail -1 | cut -d: -f1)"; row="${TMUX_CURSOR_Y:-$(( ${row:-1} - 1 ))}"
      printf '%s 4242 5 %s %s\n' "${TMUX_PANE_ID_AFTER:-%1}" "$row" "${TMUX_IN_MODE:-0}" ;; esac
    printf '%b' "$text" ;;
  *" display-message "*"session_name"*) printf '%s\n' "${TMUX_PANE_SESSION:-probe}";;
  *" display-message "*"pane_id"*) printf '%s\n' "${TMUX_PANE_ID-%1}";;
  *" display-message "*) printf '%s\n' "${TMUX_PANE_WIDTH:-80}";;
  *" send-keys "*" -l "*) [ -n "${TMUX_HANG_LITERAL:-}" ] && exec sleep 60;;
  *" send-keys "*" Enter ") [ -n "${TMUX_HANG_ENTER:-}" ] && exec sleep 60;;
esac
case " $* " in *" send-keys "*) [ -n "${TMUX_SEND_DELAY:-}" ] && sleep "$TMUX_SEND_DELAY";; esac
exit 0
SH
chmod +x "$T/bin/tmux"
rc=$(run probe hello --socket "$T/s.sock"); [ "$rc" = 0 ] && grep -q -- "send-keys -t probe -l hello" "$TMUX_LOG" && grep -q -- "send-keys -t probe Enter" "$TMUX_LOG" && ok "S1 shim: clear prompt → literal line then Enter" || fail "S1" "rc=$rc $(cat "$TMUX_LOG")"
# A claimed send that times out may have applied: its 125 reaches the caller, never a plain 1.
rc=$(TMUX_HANG_LITERAL=1 run probe hello --socket "$T/u1.sock"); [ "$rc" = 125 ] && ! grep -q -- "send-keys -t probe Enter" "$TMUX_LOG" && ok "S11 uncertain literal → 125, no Enter" || fail "S11" "rc=$rc $(cat "$T/err")"
rc=$(TMUX_HANG_ENTER=1 run probe hello --socket "$T/u2.sock"); [ "$rc" = 125 ] && ok "S12 uncertain Enter → 125" || fail "S12" "rc=$rc $(cat "$T/err")"
# --require-stopped: the account-switch continue. Typed only into an empty composer that waits on the
# limit alone or shows the CLI's stopped-continue line; Claude Code's limit menu is never typed into.
R=$'────────────────────────────────────────\n'
STOPPED_PANE="● done.\n✻ Worked for 27s · done 6:54 PM\n  ⎿  Automatic continue stopped · your login changed or ended · send a prompt to continue\n${R}❯ \n${R}  ⏵⏵ bypass permissions on\n"
BANNER_PANE="❯ task-9\n  ⎿  You've hit your usage limit · resets 3pm\n✻ Cooked for 1s\n${R}❯ \n${R}  ⚠ Usage limit reached · Continuing automatically at 8:40pm · esc to cancel\n"
SENT_PANE="● Working.\n${R}❯ \n${R}  ⏵⏵ bypass permissions on\n"
LIMIT_MENU="$(cat "$HERE/tests/fixtures/core_recovery/seat-rate-limit-options.txt")"
# After the write the pane shows the staged line in the composer (a real terminal echoes it).
STOPPED_TYPED="${STOPPED_PANE/❯ \\n/❯ continue\\n}"; BANNER_TYPED="${BANNER_PANE/${R}❯ \\n/${R}❯ continue\\n}"
rc=$(TMUX_PANE_TEXT_SENT="$SENT_PANE" TMUX_PANE_TEXT="$STOPPED_PANE" TMUX_PANE_TEXT_AFTER="$STOPPED_TYPED" run probe continue --socket "$T/rs.sock" --refuse-if-pending --require-stopped); [ "$rc" = 0 ] && grep -q -- "send-keys -t probe -l continue" "$TMUX_LOG" && grep -q -- "send-keys -t probe Enter" "$TMUX_LOG" && ok "RS1 stopped-continue line at an empty composer → typed, re-read, Enter" || fail "RS1" "rc=$rc $(cat "$T/err")"
rc=$(TMUX_PANE_TEXT_SENT="$SENT_PANE" TMUX_PANE_TEXT="$BANNER_PANE" TMUX_PANE_TEXT_AFTER="$BANNER_TYPED" run probe continue --socket "$T/rs.sock" --refuse-if-pending --require-stopped); [ "$rc" = 0 ] && ok "RS2 the wait banner alone → sent" || fail "RS2" "rc=$rc $(cat "$T/err")"
rc=$(TMUX_PANE_TEXT="$STOPPED_PANE" TMUX_PANE_TEXT_AFTER="${STOPPED_PANE/❯ \\n/❯ continue and my own words\\n}" run probe continue --socket "$T/rs.sock" --refuse-if-pending --require-stopped); [ "$rc" = 9 ] && grep -q -- "send-keys -t probe -l continue" "$TMUX_LOG" && ! grep -q -- "send-keys -t probe Enter" "$TMUX_LOG" && ok "RS6 the operator typed after the write → 9, Enter withheld" || fail "RS6" "rc=$rc $(cat "$T/err")"
rc=$(TMUX_PANE_TEXT="$STOPPED_PANE" TMUX_PANE_TEXT_AFTER="● Working.\n✳ Thinking… (2s · esc to interrupt)\n${R}❯ continue\n${R}" run probe continue --socket "$T/rs.sock" --refuse-if-pending --require-stopped); [ "$rc" = 9 ] && ! grep -q -- "send-keys -t probe Enter" "$TMUX_LOG" && ok "RS7 the stop is gone after the write (a turn runs) → 9, Enter withheld" || fail "RS7" "rc=$rc $(cat "$T/err")"
rc=$(TMUX_PANE_TEXT="$STOPPED_PANE" TMUX_PANE_TEXT_AFTER="$STOPPED_PANE" run probe continue --socket "$T/rs.sock" --refuse-if-pending --require-stopped); [ "$rc" = 9 ] && ! grep -q -- "send-keys -t probe Enter" "$TMUX_LOG" && ok "RS8 the staged line is not in the composer after the write → 9" || fail "RS8" "rc=$rc $(cat "$T/err")"
# Only the Enter step fails, with each code the key sender can give: the copy of the sender runs
# beside a stub tmux-pane-keys.sh (the rest of src/ linked), so the typed line is real and Enter is not.
FK="$T/fk"; mkdir -p "$FK/scripts" "$FK/src"; cp "$HERE/scripts/tmux-send-line.sh" "$FK/scripts/"
for f in "$HERE"/scripts/*; do [ "${f##*/}" = tmux-send-line.sh ] || ln -s "$f" "$FK/scripts/${f##*/}"; done
for f in "$HERE"/src/*; do [ "${f##*/}" = tmux-pane-keys.sh ] || ln -s "$f" "$FK/src/${f##*/}"; done
cat > "$FK/src/tmux-pane-keys.sh" <<'SH'
#!/usr/bin/env bash
for a in "$@"; do last="$a"; done; printf 'pane-keys %s\n' "$*" >> "$TMUX_LOG"
[ "$last" = Enter ] && exit "${PANEKEYS_ENTER_RC:-0}"
case " $* " in *" -l "*) exit "${PANEKEYS_LITERAL_RC:-0}";; esac; exit 0
SH
for erc in 75 124 1 125; do
  : > "$TMUX_LOG"; rm -f "$TMUX_LOG.n"
  PATH="$T/bin:$PATH" PANEKEYS_ENTER_RC=$erc TMUX_PANE_TEXT="$STOPPED_PANE" TMUX_PANE_TEXT_AFTER="$STOPPED_TYPED" bash "$FK/scripts/tmux-send-line.sh" probe continue --socket "$T/rs.sock" --refuse-if-pending --require-stopped > "$T/out" 2> "$T/err"; rc=$?
  [ "$rc" = "$([ $erc = 1 ] && echo 9 || echo 125)" ] && grep -q -- "-l continue" "$TMUX_LOG" && ok "RS9 Enter step fails ($erc) after the line was typed → $rc (unknown), never a refusal" || fail "RS9 Enter $erc" "rc=$rc $(cat "$T/err")"
done
# The line's own write fails: what it may have left in a composer that was empty is removed, and only that.
fk(){ : > "$TMUX_LOG"; rm -f "$TMUX_LOG.n"; local e=(); while [ "$1" != -- ]; do e+=("$1"); shift; done; shift
  env PATH="$T/bin:$PATH" "${e[@]}" bash "$FK/scripts/tmux-send-line.sh" probe continue --socket "$T/rs.sock" "$@" > "$T/out" 2> "$T/err"; echo $?; }
bspaces(){ grep -o BSpace "$TMUX_LOG" | wc -l | tr -d ' '; }
for c in "125 cont 4" "125 continue 8" "125 contin 6"; do set -- $c
  rc=$(fk PANEKEYS_LITERAL_RC=$1 TMUX_PANE_TEXT="$STOPPED_PANE" TMUX_PANE_TEXT_AFTER="${STOPPED_PANE/❯ \\n/❯ $2\\n}" -- --refuse-if-pending --require-stopped)
  [ "$rc" = "$1" ] && [ "$(bspaces)" = "$3" ] && ! grep -q -- "-- Enter" "$TMUX_LOG" && grep -q "removed '$2' from the composer" "$T/err" && grep -qF -- '--fence-keys #{&&:#{&&:#{==:#{pane_id} #{pane_pid},%1 4242},#{==:#{cursor_x} #{cursor_y},5 4}},#{==:#{pane_in_mode},0}}' "$TMUX_LOG" && ok "U1 the write fails ($1) leaving '$2' → $3 backspaces, no Enter, exit $1" || fail "U1 $c" "rc=$rc bs=$(bspaces) $(cat "$T/err")"
done
for after in "cont and mine" "my own words" ""; do
  rc=$(fk PANEKEYS_LITERAL_RC=125 TMUX_PANE_TEXT="$STOPPED_PANE" TMUX_PANE_TEXT_AFTER="${STOPPED_PANE/❯ \\n/❯ $after\\n}" -- --refuse-if-pending --require-stopped)
  [ "$rc" = 125 ] && [ "$(bspaces)" = 0 ] && ok "U2 the composer holds '$after', not a prefix of the line → left as it is" || fail "U2 '$after'" "rc=$rc bs=$(bspaces)"
done
# The write may have gone in part and the caller's condition ends right after: never exit 12, which says that nothing stands there.
for left in cont ""; do
  rc=$(fk PANEKEYS_LITERAL_RC=125 TMUX_PANE_TEXT="$STOPPED_PANE" TMUX_PANE_TEXT_AFTER="${STOPPED_PANE/❯ \\n/❯ $left\\n}" -- --refuse-if-pending --require-stopped --only-while '! grep -q -- " -l " "$TMUX_LOG"')
  [ "$rc" = 125 ] && [ "$(bspaces)" = "${#left}" ] && ok "U9 a write that left '$left', then the condition ends → 125, what is ours taken out" || fail "U9 '$left'" "rc=$rc bs=$(bspaces) $(cat "$T/err")"
done
# Exit 1 of a write behind a fence: nothing went, so a beginning of the line that stands there is a person's.
rc=$(fk PANEKEYS_LITERAL_RC=1 TMUX_PANE_TEXT="$STOPPED_PANE" TMUX_PANE_TEXT_AFTER="${STOPPED_PANE/❯ \\n/❯ co\\n}" -- --refuse-if-pending --require-stopped)
[ "$rc" = 5 ] && [ "$(bspaces)" = 0 ] && ok "U8 the fence let nothing through and somebody types 'co' → left as it is, 5" || fail "U8" "rc=$rc bs=$(bspaces) $(cat "$T/err")"
for erc in 75 124; do
  rc=$(fk PANEKEYS_LITERAL_RC=$erc TMUX_PANE_TEXT="$STOPPED_PANE" TMUX_PANE_TEXT_AFTER="${STOPPED_PANE/❯ \\n/❯ cont\\n}" -- --refuse-if-pending --require-stopped)
  [ "$rc" = "$erc" ] && [ "$(bspaces)" = 0 ] && [ "$(cat "$TMUX_LOG.n")" = 2 ] && ok "U3 exit $erc typed nothing → the pane is not read again or touched" || fail "U3 $erc" "rc=$rc bs=$(bspaces)"
done
# Focus moved off the composer: its old prompt line still matches, but it is not where keys go now.
for f in "TMUX_PANE_TEXT_AFTER=${STOPPED_PANE/❯ \\n/❯ cont\\n}  ╭ Select a model ╮\n  › 1. Opus\n|dialog below the prompt" \
         "TMUX_CURSOR_Y=6|cursor off the prompt row" "TMUX_IN_MODE=1|the operator is in copy mode" "TMUX_PANE_ID_AFTER=%9|another pane in front" "TMUX_PANE_ID=|pane unknown before the write"; do
  rc=$(fk PANEKEYS_LITERAL_RC=125 TMUX_PANE_TEXT="$STOPPED_PANE" TMUX_PANE_TEXT_AFTER="${STOPPED_PANE/❯ \\n/❯ cont\\n}" "${f%%|*}" -- --refuse-if-pending --require-stopped)
  case "$rc" in 7|11|125) true ;; *) false ;; esac && [ "$(bspaces)" = 0 ] && ok "U7 ${f##*|} → the partial draft is left, nothing sent ($rc)" || fail "U7 ${f##*|}" "rc=$rc bs=$(bspaces) $(cat "$T/err")"
done
start=$SECONDS; rc=$(fk PANEKEYS_LITERAL_RC=125 TMUX_HANG_LATER_CAPTURE=1 TMUX_PANE_TEXT="$STOPPED_PANE" -- --refuse-if-pending --require-stopped)
[ "$rc" = 125 ] && [ "$(bspaces)" = 0 ] && [ $((SECONDS - start)) -lt 20 ] && ok "U6 a server that does not answer the re-read → bounded, nothing touched, 125" || fail "U6" "rc=$rc bs=$(bspaces) took $((SECONDS - start))s"
rc=$(fk PANEKEYS_LITERAL_RC=1 TMUX_PANE_TEXT='────\n❯ co\n────\n' TMUX_PANE_TEXT_AFTER='────\n❯ co\n────\n' --)
[ "$rc" = 1 ] && [ "$(bspaces)" = 0 ] && ok "U4 text already in the composer is never cleared, even a prefix of the line" || fail "U4" "rc=$rc bs=$(bspaces)"
rc=$(fk PANEKEYS_LITERAL_RC=1 TMUX_PANE_TEXT='some build output\n' TMUX_PANE_TEXT_AFTER='some build output\n❯ cont\n' --)
[ "$rc" = 1 ] && [ "$(bspaces)" = 0 ] && ok "U5 a pane with no prompt line before the write is never cleared" || fail "U5" "rc=$rc bs=$(bspaces)"
rc=$(TMUX_PANE_TEXT="$LIMIT_MENU" run probe continue --socket "$T/rs.sock" --refuse-if-pending --require-stopped); [ "$rc" = 11 ] && ! grep -q send-keys "$TMUX_LOG" && ok "RS3 Claude Code's limit menu → refused, nothing typed into it" || fail "RS3" "rc=$rc $(cat "$T/err")"
rc=$(TMUX_PANE_TEXT='────\n❯ \n────\n' run probe continue --socket "$T/rs.sock" --refuse-if-pending --require-stopped); [ "$rc" = 8 ] && ! grep -q send-keys "$TMUX_LOG" && ok "RS4 an idle prompt is not stopped → 8" || fail "RS4" "rc=$rc $(cat "$T/err")"
rc=$(TMUX_PANE_TEXT="$STOPPED_PANE" run probe continue --socket "$T/rs.sock" --refuse-if-pending --require-limit); [ "$rc" = 8 ] && ok "RS5 --require-limit alone still refuses the stopped line" || fail "RS5" "rc=$rc"
rc=$(TMUX_PANE_TEXT='────\n❯ half typed\n────\n' run probe x --socket "$T/s.sock" --refuse-if-pending); [ "$rc" = 5 ] && ! grep -q send-keys "$TMUX_LOG" && ok "S2 shim: pending text → 5, nothing sent" || fail "S2" "rc=$rc"
rc=$(TMUX_PANE_TEXT='❯ watcher\n' run probe watcher --socket "$T/s.sock" --skip-if-queued watcher); [ "$rc" = 6 ] && ! grep -q send-keys "$TMUX_LOG" && ok "S3 shim: queued word → 6" || fail "S3" "rc=$rc"
rc=$(TMUX_NO_SESSION=1 run probe x --socket "$T/s.sock"); [ "$rc" = 3 ] && ok "S4 shim: no session → 3" || fail "S4" "rc=$rc"
rc=$(TMUX_CAP_FAIL=1 run probe x --socket "$T/s.sock" --refuse-if-pending); [ "$rc" = 7 ] && ! grep -q send-keys "$TMUX_LOG" && ok "S5 capture-pane fails → 7, NOT sent (fail-closed)" || fail "S5 capture fail" "rc=$rc $(cat "$T/err")"
# S8: a capture that SUCCEEDS but carries no prompt line at all. `pending` used to print
# "" for this exactly as it does for an empty composer, so `[ -n "$PENDING" ]` was false
# and --refuse-if-pending sent into a pane nobody could parse. Measured before the fix:
# rc=0 with send-keys present. An unreadable pane may hold an unsent draft.
rc=$(TMUX_PANE_TEXT='some build output\nno prompt glyph anywhere\n' run probe x --socket "$T/s.sock" --refuse-if-pending); [ "$rc" = 7 ] && ! grep -q send-keys "$TMUX_LOG" && ok "S8 --refuse-if-pending + NO prompt line → 7, NOT sent (unknown ≠ empty)" || fail "S8 unknown pane fail-open" "rc=$rc $(cat "$T/err")"
rc=$(TMUX_PANE_TEXT='────\n❯ \n────\n' run probe x --socket "$T/s.sock" --refuse-if-pending); [ "$rc" = 0 ] && grep -q send-keys "$TMUX_LOG" && ok "S9 control: a genuinely EMPTY composer still sends (S8 is not a blanket refusal)" || fail "S9 empty composer regressed" "rc=$rc $(cat "$T/err")"
# S10: the guard is opt-in. WITHOUT --refuse-if-pending an unreadable pane still delivers --
# a shell or pager pane never has a CLI prompt, and R1 below delivers to exactly that.
rc=$(TMUX_PANE_TEXT='some build output\nno prompt glyph anywhere\n' run probe x --socket "$T/s.sock"); [ "$rc" = 0 ] && grep -q send-keys "$TMUX_LOG" && ok "S10 no guard requested → unknown pane still sends (refusal is opt-in)" || fail "S10 unknown refused without the flag" "rc=$rc $(cat "$T/err")"
# --- per-runtime prompt glyph: Codex draws › and a DIM placeholder on the empty composer
rc=$(TMUX_PANE_TEXT='\033[1m›\033[0m \033[2mImprove documentation in @filename\033[0m\n' TMUX_PANE_TEXT_AFTER='› hello\n' run probe hello --socket "$T/s.sock" --runtime codex --refuse-if-pending); [ "$rc" = 0 ] && grep -q -- "capture-pane -e -p" "$TMUX_LOG" && grep -q -- "send-keys -t probe -l hello" "$TMUX_LOG" && ok "C1 codex: dim placeholder is NOT pending → sent (pane read with -e)" || fail "C1 codex placeholder" "rc=$rc $(cat "$T/err")"
rc=$(TMUX_PANE_TEXT='\033[1m›\033[0m half typed\n' run probe x --socket "$T/s.sock" --runtime codex --refuse-if-pending); [ "$rc" = 5 ] && ! grep -q send-keys "$TMUX_LOG" && grep -q "half typed" "$T/err" && ok "C2 codex: typed text after › → 5, quoted, nothing sent" || fail "C2 codex pending" "rc=$rc $(cat "$T/err")"
rc=$(TMUX_PANE_TEXT='  Select Model and Effort\n› 4. gpt-5.5 (current)  Proven previous-generation model\n' run probe x --socket "$T/s.sock" --runtime codex --refuse-if-pending); [ "$rc" = 11 ] && ! grep -q send-keys "$TMUX_LOG" && ok "C3 codex: an open picker's selected › row reads as pending → 11" || fail "C3 codex picker" "rc=$rc"
# C4 RETARGETED (was: rc=0, "a Claude ❯ line is not the Codex prompt → send"). That asserted
# exactly the fail-open keweichen blocked: under --refuse-if-pending, a pane where THIS runtime's
# prompt cannot be found is unknown, and a wrong-runtime glyph carrying text is more suspicious,
# not less. The glyph IS still per-runtime -- C4b pins that without the flag.
rc=$(TMUX_PANE_TEXT='❯ half typed\n' TMUX_PANE_TEXT_AFTER='› x\n' run probe x --socket "$T/s.sock" --runtime codex --refuse-if-pending); [ "$rc" = 7 ] && ! grep -q send-keys "$TMUX_LOG" && ok "C4 codex: --refuse-if-pending + no Codex prompt line → 7, NOT sent" || fail "C4 glyph is per-runtime" "rc=$rc"
rc=$(TMUX_PANE_TEXT='❯ half typed\n' TMUX_PANE_TEXT_AFTER='› x\n' run probe x --socket "$T/s.sock" --runtime codex); [ "$rc" = 0 ] && ok "C4b codex: a Claude ❯ line is still not the Codex prompt (runtime picks the glyph)" || fail "C4b glyph is per-runtime" "rc=$rc"
rc=$(run probe hello --socket "$T/s.sock"); grep -q -- "capture-pane -e -p -t probe" "$TMUX_LOG" && ok "C5 claude: pane is read WITH escapes too (ghost text is styled)" || fail "C5" "$(cat "$TMUX_LOG")"

rc=$(TMUX_PANE_TEXT='────\n\033[38;5;246m❯\302\240\033[39m\033[38;5;246mmerge 4269\033[39m\n────\n' run probe hello --socket "$T/s.sock" --refuse-if-pending); [ "$rc" = 0 ] && grep -q -- "send-keys -t probe -l hello" "$TMUX_LOG" && ok "C9 claude: a grey ghost suggestion is not pending text (the 02:22Z model-switch refusal)" || fail "C9" "rc=$rc $(cat "$T/err")"
rc=$(TMUX_PANE_TEXT='────\n\033[38;5;246m❯\302\240\033[39mmerge\033[38;5;246m 4269\033[39m\n────\n' run probe x --socket "$T/s.sock" --refuse-if-pending); [ "$rc" = 5 ] && grep -q "pending text (merge)" "$T/err" && ! grep -q send-keys "$TMUX_LOG" && ok "C10 claude: typed text survives, only the ghost completion is dropped" || fail "C10" "rc=$rc $(cat "$T/err")"
# the delay between the literal line and Enter: a PATH-shimmed `sleep` logs its argument in sequence with the
# tmux calls instead of sleeping, so the check reads the script's own pause, not process-launch latency
cat > "$T/bin/sleep" <<'SH'
#!/bin/sh
printf 'sleep %s\n' "$*" >> "$TMUX_LOG"
SH
chmod +x "$T/bin/sleep"
# Exclude bounded-wait's polls so the log measures the sender's Enter delay.
seq(){ grep -E '^sleep |send-keys' "$TMUX_LOG" | grep -Ev '^sleep 0\.(01|02|04|05)$' | sed -E 's/^-S [^ ]+ //' | tr '\n' '|'; }
rc=$(TMUX_PANE_TEXT_AFTER='› hello\n' run probe hello --socket "$T/s.sock" --runtime codex); SEQ="$(seq)"
[ "$rc" = 0 ] && [ "$SEQ" = "send-keys -t probe -l hello|sleep 0.25|send-keys -t probe Enter|" ] && ok "C7 codex: literal line, sleep 0.25, then Enter (an Enter inside Codex's 120ms paste-burst window reads as a newline)" || fail "C7 codex enter delay" "rc=$rc seq=$SEQ"

# --- TOCTOU: the pane can change during Codex's 250ms delay before Enter (keweichen, 03:13Z) ---
rc=$(TMUX_PANE_TEXT='\033[1m›\033[0m \033[2mAsk Codex to do anything\033[0m\n' TMUX_PANE_TEXT_AFTER='  Select Model and Effort\n› 4. gpt-5.5 (current)\n' run probe hello --socket "$T/s.sock" --runtime codex --refuse-if-pending); [ "$rc" = 9 ] && grep -q "pane changed during the paste-burst delay" "$T/err" && ! grep -q "send-keys -t probe Enter" "$TMUX_LOG" && grep -q -- "send-keys -t probe -l hello" "$TMUX_LOG" && ok "C12 codex: a picker appearing during the delay withholds Enter (composer no longer shows the staged line)" || fail "C12" "rc=$rc $(cat "$T/err")"
rc=$(TMUX_PANE_TEXT='\033[1m›\033[0m \033[2mAsk Codex to do anything\033[0m\n' TMUX_PANE_TEXT_AFTER='› hello\n' run probe hello --socket "$T/s.sock" --runtime codex --refuse-if-pending); [ "$rc" = 0 ] && grep -q -- "send-keys -t probe Enter" "$TMUX_LOG" && ok "C13 codex CONTROL: composer still shows the staged line after the delay — Enter proceeds" || fail "C13" "rc=$rc $(cat "$T/err")"
rc=$(TMUX_PANE_TEXT='\033[1m›\033[0m \033[2mAsk Codex to do anything\033[0m\n' TMUX_PANE_TEXT_AFTER='› hello\nLogin successful. Press Enter to continue…\n' run probe hello --socket "$T/s.sock" --runtime codex --refuse-if-pending); [ "$rc" = 9 ] && grep -q "pane state changed below the prompt" "$T/err" && ! grep -q "send-keys -t probe Enter" "$TMUX_LOG" && ok "C14 codex: a stale matching prompt line with a NEW gate below it still withholds Enter (keweichen/qingyun-wu, 04:40-04:44Z)" || fail "C14" "rc=$rc $(cat "$T/err")"
rc=$(run probe hello --socket "$T/s.sock"); SEQ="$(seq)"
[ "$rc" = 0 ] && case "$SEQ" in *"send-keys -t probe -l hello|sleep 0.25|send-keys -t probe Enter|"*) false;; "send-keys -t probe -l hello|"*"send-keys -t probe Enter|") true;; esac && ok "C8 claude: the line, a look, then Enter, with no wait for a paste burst" || fail "C8 claude no delay" "rc=$rc seq=$SEQ"
rm -f "$T/bin/sleep"
rc=$(TMUX_PANE_TEXT='────\n\033[38;5;246m❯\302\240\033[39m\n────\n' run probe hello --socket "$T/s.sock" --refuse-if-pending); [ "$rc" = 0 ] && grep -q -- "send-keys -t probe -l hello" "$TMUX_LOG" && ok "C9b claude: the live idle prompt (grey glyph + nbsp + reset, captured 2026-09-17) is empty" || fail "C9b" "rc=$rc $(cat "$T/err")"
rc=$(TMUX_PANE_TEXT='────\n\033[38;5;246m❯\302\240\033[39m\033[38;5;208mdeploy\033[39m\n────\n' run probe x --socket "$T/s.sock" --refuse-if-pending); [ "$rc" = 5 ] && grep -q "pending text (deploy)" "$T/err" && ! grep -q send-keys "$TMUX_LOG" && ok "C15 claude: a 256-colour-CUBE draft (208) is real input, not ghost — only 232-255 is grey" || fail "C15" "rc=$rc $(cat "$T/err")"
rc=$(TMUX_PANE_TEXT='────\n\033[38;5;246m❯\302\240\033[39m\033[38;5;255mghost tail\033[39m\n────\n' run probe hello --socket "$T/s.sock" --refuse-if-pending); [ "$rc" = 0 ] && grep -q -- "send-keys -t probe -l hello" "$TMUX_LOG" && ok "C16 claude: 255 is still the grey ramp → ghost (upper-edge control for C15)" || fail "C16" "rc=$rc $(cat "$T/err")"
rc=$(TMUX_PANE_WIDTH=24 TMUX_PANE_TEXT='\033[1m\342\200\272\033[0m \033[2mAsk Codex to do anythi\ning in @filename\033[0m\n' TMUX_PANE_TEXT_AFTER='\342\200\272 hello\n' run probe hello --socket "$T/s.sock" --runtime codex --refuse-if-pending); [ "$rc" = 0 ] && grep -q -- "send-keys -t probe -l hello" "$TMUX_LOG" && ok "C17 codex: a dim placeholder WRAPPED on a narrow pane is still ghost (empty composer, not pending)" || fail "C17" "rc=$rc $(cat "$T/err")"
W1="abcdefghijklmnopqrstuvwxyz"
[ ${#W1} -gt 22 ] || fail "C18 precondition" "payload must exceed the first row so it wraps"
rc=$(TMUX_PANE_WIDTH=24 TMUX_PANE_TEXT='\342\200\272 \n' TMUX_PANE_TEXT_AFTER='\342\200\272 abcdefghijklmnopqrstuv\nwxyz\n' run probe "$W1" --socket "$T/s.sock" --runtime codex); [ "$rc" = 0 ] && grep -q -- "send-keys -t probe Enter" "$TMUX_LOG" && ok "C18 codex: a WRAPPED payload survives the post-delay recheck — Enter sent (recheck must pass --width like the baseline)" || fail "C18" "rc=$rc $(cat "$T/err")"
rc=$(run probe x --socket "$T/s.sock" --runtime bogus); [ "$rc" = 2 ] && ! grep -q -- "capture-pane\|send-keys" "$TMUX_LOG" && ok "C6 unknown --runtime → 2 before any tmux call" || fail "C6 bogus runtime" "rc=$rc"
# the runtime is chosen by --runtime only: an ambient RUNTIME variable (callers that pass no flag inherit whatever
# the environment holds) must not switch the glyph, or a Claude draft reads as empty and gets written into
rc=$(RUNTIME=codex TMUX_PANE_TEXT='────\n❯ half typed\n────\n' run probe x --socket "$T/s.sock" --refuse-if-pending); [ "$rc" = 5 ] && ! grep -q send-keys "$TMUX_LOG" && ok "A1 ambient RUNTIME=codex is ignored: Claude ❯ pending text → 5, nothing sent" || fail "A1 ambient RUNTIME=codex" "rc=$rc $(cat "$T/err")"
rc=$(RUNTIME=bogus TMUX_PANE_TEXT='────\n❯ half typed\n────\n' run probe x --socket "$T/s.sock" --refuse-if-pending); [ "$rc" = 5 ] && ! grep -q send-keys "$TMUX_LOG" && ok "A2 ambient RUNTIME=bogus is ignored: still the Claude default → 5, not 2" || fail "A2 ambient RUNTIME=bogus" "rc=$rc $(cat "$T/err")"
printf '#!/bin/sh\nexit 1\n' > "$T/bin/python3"; chmod +x "$T/bin/python3"
rc=$(PATH="$T/bin:$PATH" SUTANDO_PY="$T/bin/python3" bash "$HERE/scripts/tmux-send-line.sh" probe x --socket "$T/s.sock" --refuse-if-pending > "$T/out" 2> "$T/err"; echo $?)
rm -f "$T/bin/python3"
[ "$rc" = 7 ] && ! grep -q send-keys "$TMUX_LOG" && ok "S6 parser interpreter fails → 7, NOT sent" || fail "S6 parser fail" "rc=$rc $(cat "$T/err")"
# overlapping callers: the lock must serialize inspect+send so payloads never interleave
: > "$TMUX_LOG"; (TMUX_CAP_DELAY=0.4 TMUX_SEND_DELAY=0.2 PATH="$T/bin:$PATH" bash "$HERE/scripts/tmux-send-line.sh" probe alpha --socket "$T/s.sock" >/dev/null 2>&1) & sleep 0.1; (PATH="$T/bin:$PATH" bash "$HERE/scripts/tmux-send-line.sh" probe beta --socket "$T/s.sock" >/dev/null 2>&1) & wait
SEQ="$(grep send-keys "$TMUX_LOG" | sed -E 's/.*-l (alpha|beta)$/lit:\1/; s/.*Enter$/enter/' | tr '\n' ' ')"
case "$SEQ" in "lit:alpha enter lit:beta enter "|"lit:beta enter lit:alpha enter ") ok "S7 two overlapping callers are serialized: $SEQ";; *) fail "S7 interleave" "$SEQ";; esac
# --pane: the composer capture and every keystroke name that pane, never the session (its selected pane).
rc=$(TMUX_PANE_ID=%7 TMUX_PANE_ID_AFTER=%7 run probe hello --socket "$T/s.sock" --pane %7 --refuse-if-pending)
caps=$(grep -c 'capture-pane .*-t %7' "$TMUX_LOG"); keys=$(grep -c 'send-keys .*-t %7' "$TMUX_LOG")
[ "$rc" = 0 ] && [ "$caps" -ge 1 ] && [ "$keys" -ge 2 ] && ! grep -Eq '(capture-pane|send-keys|display-message).*-t probe( |$)' "$TMUX_LOG" \
  && ok "P1 --pane %7: capture-pane ($caps) and send-keys ($keys) all target %7" || fail "P1 --pane targets" "rc=$rc $(cat "$TMUX_LOG") $(cat "$T/err")"
rc=$(TMUX_PANE_SESSION=other run probe hello --socket "$T/s.sock" --pane %7 --refuse-if-pending); [ "$rc" = 3 ] && ! grep -q send-keys "$TMUX_LOG" && ok "P2 --pane of another session: exit 3, nothing typed" || fail "P2" "rc=$rc"
# --- real-tmux leg (optional): the same policy against a real server on a throwaway socket
if command -v tmux >/dev/null 2>&1 && [ "$(command -v tmux)" != "$T/bin/tmux" ]; then
  SOCKW="$T/w.sock"; OUTW="$T/pane.out"
  # kill-server only signals the server; a new-session that reaches it before it has
  # exited is turned away ("server exited unexpectedly"), so wait for its pid to go.
  stop_server() {
    local _srv _t=0
    _srv="$(tmux -S "$SOCKW" display-message -p '#{pid}' 2>/dev/null)"
    tmux -S "$SOCKW" kill-server 2>/dev/null
    while [ -n "$_srv" ] && kill -0 "$_srv" 2>/dev/null && [ "$_t" -lt 100 ]; do sleep 0.05; _t=$((_t + 1)); done
  }
  tmux -S "$SOCKW" new-session -d -s probe "cat > $OUTW"; sleep 0.4
  rc=$(bash "$HERE/scripts/tmux-send-line.sh" probe "hello world" --socket "$SOCKW" > "$T/out" 2> "$T/err"; echo $?); sleep 0.4
  [ "$rc" = 0 ] && [ "$(tr -d '\r' < "$OUTW")" = "hello world" ] && ok "R1 real pane: literal line + Enter delivered" || fail "R1 real pane" "rc=$rc [$(cat "$OUTW")] $(cat "$T/err")"
  rc=$(bash "$HERE/scripts/tmux-send-line.sh" nosuch x --socket "$SOCKW" > /dev/null 2> "$T/err"; echo $?)
  [ "$rc" = 3 ] && ok "R2 real tmux: missing session → exit 3" || fail "R2 no session" "rc=$rc"
  stop_server
  tmux -S "$SOCKW" new-session -d -s probe 'printf "────\n\xe2\x9d\xaf half typed\n────\n"; sleep 30'; sleep 0.5
  rc=$(bash "$HERE/scripts/tmux-send-line.sh" probe x --socket "$SOCKW" --refuse-if-pending > /dev/null 2> "$T/err"; echo $?)
  [ "$rc" = 5 ] && grep -q "half typed" "$T/err" && ok "R3 real pane with text after ❯: --refuse-if-pending exits 5 quoting it" || fail "R3 refuse" "rc=$rc $(cat "$T/err")"
  rc=$(bash "$HERE/scripts/tmux-send-line.sh" probe x --socket "$SOCKW" --skip-if-queued "half typed" > /dev/null 2>&1; echo $?)
  [ "$rc" = 6 ] && ok "R4 --skip-if-queued matches the queued word: exit 6, nothing typed" || fail "R4 skip" "rc=$rc"
  stop_server
  tmux -S "$SOCKW" new-session -d -s probe 'printf "\033[1m\xe2\x80\xba\033[0m \033[2mImprove documentation in @filename\033[0m"; sleep 30'; sleep 0.5
  rc=$(bash "$HERE/scripts/tmux-send-line.sh" probe x --socket "$SOCKW" --runtime codex --refuse-if-pending --dry-run > "$T/out" 2> "$T/err"; echo $?)
  [ "$rc" = 0 ] && grep -q "pending: ''" "$T/out" && ok "R5 real Codex-shaped pane: dim placeholder after › reads as EMPTY" || fail "R5 real placeholder" "rc=$rc $(cat "$T/out" "$T/err")"
  stop_server
  tmux -S "$SOCKW" new-session -d -s probe 'printf "\xe2\x80\xba half typed"; sleep 30'; sleep 0.5
  rc=$(bash "$HERE/scripts/tmux-send-line.sh" probe x --socket "$SOCKW" --runtime codex --refuse-if-pending > /dev/null 2> "$T/err"; echo $?)
  [ "$rc" = 5 ] && grep -q "half typed" "$T/err" && ok "R6 real Codex-shaped pane with text after ›: --refuse-if-pending exits 5" || fail "R6 real codex refuse" "rc=$rc $(cat "$T/err")"
  # R7 RETARGETED. It used to assert rc=0 here and its own label called that "the pre-flag
  # defect": the same live pane holding '› half typed', read as claude, saw no prompt and
  # proceeded under --refuse-if-pending. That is the fail-open, on a REAL pane with REAL
  # unsent text. It now refuses; R7b keeps the runtime-contrast this was really pinning.
  rc=$(bash "$HERE/scripts/tmux-send-line.sh" probe x --socket "$SOCKW" --refuse-if-pending --dry-run > "$T/out" 2>&1; echo $?)
  [ "$rc" = 7 ] && ok "R7 real pane with unsent text, read as the WRONG runtime: --refuse-if-pending now exits 7 (was 0 — the fail-open)" || fail "R7 default-runtime contrast" "rc=$rc $(cat "$T/out")"
  rc=$(bash "$HERE/scripts/tmux-send-line.sh" probe x --socket "$SOCKW" --dry-run > "$T/out" 2>&1; echo $?)
  [ "$rc" = 0 ] && grep -q "pending: ''" "$T/out" && ok "R7b without the guard, the same pane still reads as no-prompt for claude (glyph is per-runtime)" || fail "R7b runtime contrast" "rc=$rc $(cat "$T/out")"
  stop_server
  # A REAL tmux server, no shim. The transition is driven by an OBSERVED staged payload, never a
  # sleep: a fixed delay can beat the sender's first capture, and the run then refuses before it
  # reaches the withheld-Enter branch and still passes (keweichen 2026-09-19: 1 pass / 3 fails).
  run_toctou() {
    rm -f "$T/trig" "$T/rc"
    tmux -S "$SOCKW" new-session -d -s probe "printf '\033[1m\xe2\x80\xba\033[0m \033[2mAsk Codex to do anything\033[0m'; while [ ! -f $T/trig ]; do sleep 0.02; done; printf '$1'; sleep 30"
    ( bash "$HERE/scripts/tmux-send-line.sh" probe hello --socket "$SOCKW" --runtime codex --refuse-if-pending > "$T/out" 2> "$T/err"; echo $? > "$T/rc" ) &
    local sp=$! end=$((SECONDS + 30)); STAGED=0
    # A wall-clock bound: on a loaded runner the bounded, locked send can take seconds to stage.
    while [ "$SECONDS" -lt "$end" ]; do
      tmux -S "$SOCKW" capture-pane -p -t probe 2>/dev/null | grep -q hello && { STAGED=1; break; }
      sleep 0.02
    done
    touch "$T/trig"; wait "$sp" 2>/dev/null; RC="$(cat "$T/rc" 2>/dev/null)"
    # A withheld Enter is 9 now. The checks below keep saying 5: a line beside them holds a broken character that no PR diff may carry.
    [ "$RC" != 9 ] || RC=5
  }
  run_toctou "\r\033[2K  Select Model and Effort\r\n\xe2\x80\xba 4. gpt-5.5 (current)"
  [ "$STAGED" = 1 ] && [ "$RC" = 5 ] && grep -q "pane changed during the paste-burst delay" "$T/err" && ok "R8 real tmux: payload staged FIRST (observed), then a picker appears -> Enter withheld" || fail "R8 real TOCTOU" "staged=$STAGED rc=$RC $(cat "$T/err")"
  stop_server
  # Real tmux, real timing: the composer keeps showing the SAME typed line (stale, matching
  # the staged payload) but a gate appears BELOW it 300ms in -- must still withhold Enter.
  run_toctou "\r\033[2K\xe2\x80\xba hello\r\nLogin successful. Press Enter to continue…"
  [ "$STAGED" = 1 ] && [ "$RC" = 5 ] && grep -q "pane state changed below the prompt" "$T/err" && ok "R9 real tmux: payload staged FIRST (observed), then a gate appears below -> Enter withheld" || fail "R9 real stale-gate" "staged=$STAGED rc=$RC $(cat "$T/err")"
  stop_server
  stop_server
  # Two panes, the second one selected and holding typed text: --pane must inspect (an empty composer, so
  # --refuse-if-pending passes) and type into the named pane only.
  # A Claude-shaped box (with $2 already typed in it, the cursor after it) that writes the line it then gets to $1.
  mkpane() { local j="${2:-}" r='\\342\\224\\200\\342\\224\\200\\342\\224\\200\\342\\224\\200\\342\\224\\200\\342\\224\\200\\342\\224\\200\\342\\224\\200'
    printf "printf '$r\\\\n\\\\342\\\\235\\\\257 %s\\\\n$r\\\\033[1A\\\\r\\\\033[%dC'; IFS= read -r l; printf '%%s' \"\$l\" > %s; sleep 30" "$j" "$((2 + ${#j}))" "$1"; }
  rm -f "$T/core.out" "$T/other.out"
  tmux -S "$SOCKW" new-session -d -s probe "$(mkpane "$T/core.out")"
  CORE="$(tmux -S "$SOCKW" display-message -p -t '=probe:' '#{pane_id}')"
  tmux -S "$SOCKW" split-window -t '=probe:' "$(mkpane "$T/other.out" junk)"; sleep 0.5
  SEL="$(tmux -S "$SOCKW" display-message -p -t '=probe:' '#{pane_id}')"
  rc=$(bash "$HERE/scripts/tmux-send-line.sh" probe "to the core" --socket "$SOCKW" --pane "$CORE" --refuse-if-pending > "$T/out" 2> "$T/err"; echo $?); sleep 0.5
  [ "$SEL" != "$CORE" ] && [ "$rc" = 0 ] && [ "$(cat "$T/core.out" 2>/dev/null)" = "to the core" ] && [ ! -e "$T/other.out" ] \
    && ok "R10 real tmux, another pane selected: --pane types into that pane only" || fail "R10 --pane" "sel=$SEL core=$CORE rc=$rc core=[$(cat "$T/core.out" 2>/dev/null)] other=[$(cat "$T/other.out" 2>/dev/null)] $(cat "$T/err")"
  rc=$(bash "$HERE/scripts/tmux-send-line.sh" probe x --socket "$SOCKW" --pane '%9999' > /dev/null 2> "$T/err"; echo $?)
  [ "$rc" = 3 ] && ok "R11 --pane that is not in the session: exit 3, nothing typed" || fail "R11 foreign pane" "rc=$rc $(cat "$T/err")"
  rc=$(bash "$HERE/scripts/tmux-send-line.sh" probe x --socket "$SOCKW" --pane probe > /dev/null 2> "$T/err"; echo $?)
  [ "$rc" = 2 ] && ok "R12 --pane takes a pane id only" || fail "R12 pane id" "rc=$rc"
  stop_server
  # The task-watch Mod's own release command, run as the core pane would run it, with another pane selected.
  PANE_SEND_SH="$(python3 -c 'import re,sys; m=re.search(r"^const PANE_SEND_SH = \x27(.*)\x27$", open(sys.argv[1]).read(), re.M); print(m.group(1).replace("\\\x27", "\x27"))' "$HERE/src/agent/claude/task-watch-mod/hooks/register.ts")"
  rm -f "$T/core.out" "$T/other.out"
  tmux -S "$SOCKW" new-session -d -s probe "$(mkpane "$T/core.out")"
  CORE="$(tmux -S "$SOCKW" display-message -p -t '=probe:' '#{pane_id}')"
  tmux -S "$SOCKW" split-window -t '=probe:' "$(mkpane "$T/other.out" junk)"; sleep 0.5
  out=$(TMUX="$SOCKW,1,0" TMUX_PANE="$CORE" bash -c "$PANE_SEND_SH" bash "$HERE/scripts/tmux-send-line.sh" "release line" 2> "$T/err"); sleep 0.5
  [ -n "$PANE_SEND_SH" ] && [ "${out##*$'\n'}" = "rc=0" ] && [ "$(cat "$T/core.out" 2>/dev/null)" = "release line" ] && [ ! -e "$T/other.out" ] \
    && ok "R13 the Mod's release reaches the core's own pane, not the selected one" || fail "R13 Mod release pane" "out=[$out] core=[$(cat "$T/core.out" 2>/dev/null)] other=[$(cat "$T/other.out" 2>/dev/null)] $(cat "$T/err")"
  stop_server
  # #4318's R10 (keweichen 5232068159) not ported: pane_gate.py:_read_stdin() already
  # reconfigures UTF-8 errors="replace" and every call here is `||`-checked -- verified rc=0.
else
  echo "  skip real-tmux leg: no real tmux on this host"
fi
echo; [ $fails -eq 0 ] && echo "tmux-send-line: all checks pass" || { echo "tmux-send-line: $fails FAILED"; exit 1; }
