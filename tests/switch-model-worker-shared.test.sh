#!/usr/bin/env bash
# A pool worker that runs in the core's Claude folder is switched in place with --shared-folder. Nothing
# of ours writes that folder's settings; the core keeps a pick of its own (state/core-model) to start on.
set -u
HERE="$(cd "$(dirname "$0")/.." && pwd)"; export TMUX_FAKE_UNWRAP="$HERE/tests/lib/tmux-fake-unwrap.sh"
T="$(cd "$(mktemp -d)" && pwd -P)"; trap 'rm -rf "$T"' EXIT
A=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa; B=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb; C=cccccccccccccccccccccccccccccccc
CORE="$T/claude-core"; STATE="$T/ws/state"
mkdir -p "$T/bin" "$T/tmp" "$T/proc" "$T/panes" "$CORE/skills" "$STATE/workers/$A" "$STATE/workers/$B"
cat > "$T/bin/tmux" <<'SH'
#!/usr/bin/env bash
sock=""; prev=""; for a in "$@"; do [ "$prev" = -S ] && sock="$a"; prev="$a"; done; sb="$(basename "$sock")"; panes="$FAKE_ROOT/panes/$sb"
# A pane is "<pane id> <pid>" in its session's file; a target is a session name or a pane id.
pid_of() { case "$1" in %*) cat "$panes"/* 2>/dev/null | awk -v id="$1" '$1==id{print $2}';; *) awk '{print $2}' "$panes/$1" 2>/dev/null;; esac; }
id_of() { case "$1" in %*) echo "$1";; *) awk '{print $1}' "$panes/$1" 2>/dev/null;; esac; }
swap() { [ "${FAKE_SWAP%%:*}" = "$1" ] && { r="${FAKE_SWAP#*:}"; f="$panes/${r%%:*}"; echo "$(awk '{print $1}' "$f") ${r#*:}" > "$f"; }; }
# A send bound to a pane pid is withheld, as tmux withholds it, when the pane now has another process.
want="$(printf '%s' "$*" | sed -n 's/.*#{==:#{pane_pid},\([0-9]*\)}.*/\1/p')"
[ -n "$want" ] || want="$(printf '%s' "$*" | sed -n 's/.*#{==:#{pane_id} #{pane_pid},%[0-9]* \([0-9]*\)}.*/\1/p')"
if [ -n "$want" ]; then
  to="$(printf '%s' "$*" | sed -n "s/.*copy-mode -q -t '\([^']*\)' ; .*/\1/p")"
  [ -n "$to" ] || to="$(printf '%s' "$*" | sed -n "s/.*if-shell -F -t '\([^']*\)' '#{&&:.*/\1/p")"
  [ "$(pid_of "$to")" = "$want" ] || { echo "WITHHELD $to" >> "$TMUX_LOG"; exit 1; }
  echo "BOUND $to $want" >> "$TMUX_LOG"
fi
. "$TMUX_FAKE_UNWRAP"
printf '%s\n' "$*" >> "$TMUX_LOG"
target=""; prev=""; for a in "$@"; do [ "$prev" = -t ] && target="${a#=}"; prev="$a"; done
case " $* " in
  *" list-windows "*) echo 0; exit 0;;
  *" has-session "*) [ -f "$panes/$target" ]; exit $?;;
  *" list-panes "*) [ -f "$panes/$target" ] || exit 1; cat "$panes/$target"; swap "panes$(grep -c ' list-panes ' "$TMUX_LOG")"; exit 0;;
  *" send-keys "*" Enter ") swap enter;;
  *" capture-pane "*) ;;
  *" display-message "*"#{pane_id}"*) id_of "$target"; exit 0;;
esac
case " $* " in *" capture-pane "*)
  bound="" lead=""; case " $* " in *" display-message -p "*" ; capture-pane "*) bound="$(pid_of "$target")"; [ -n "$bound" ] || exit 1
    case "$*" in *cursor_x*) lead="$(id_of "$target") $bound"; bound="";; *) echo "$bound";; esac;; esac
  seen=""; prev=""; for a in "$@"; do [ "$a" = capture-pane ] && seen=1; [ -n "$seen" ] && [ "$prev" = -t ] && { target="$a"; break; }; prev="$a"; done
  # One acceptance line per /model sent, on the pane it was sent to; the pick is saved in the folder that session runs in.
  acc=""; sent="$(grep -- "-l /model" "$TMUX_LOG" | tail -1)"
  # FAKE_DIALOG: the CLI asks to confirm, and accepts only once a second Enter lands.
  dialog=""; [ -n "${FAKE_DIALOG:-}" ] && [ -n "$sent" ] && [ "$(grep -c ' Enter$' "$TMUX_LOG")" = 1 ] && dialog="   ❯ 1. Yes, switch to ${sent##*-l /model }\n     2. No, go back\n"
  if [ -n "$sent" ] && [ -z "${FAKE_NO_ACCEPT:-}" ] && [ -z "$dialog" ]; then
    model="${sent##*-l /model }"; session="$(printf '%s' "$sent" | sed 's/.*send-keys -t \([^ ]*\) .*/\1/')"
    case "$model" in opus) name="Opus 5";; haiku) name="Haiku 4.5";; sonnet) name="Sonnet 5";; *) name="$model";; esac
    if [ "$target" = "$session" ] || [ "$target" = "$(awk '{print $1}' "$panes/$session" 2>/dev/null)" ]; then
      acc="  ⎿  Set model to $name and saved as your default\n"
      folder="$(cat "$FAKE_ROOT/proc/$session.folder" 2>/dev/null)"
      [ -n "$folder" ] && printf '{"model":"%s"}\n' "$model" > "$folder/settings.json"
    fi
  fi
  # What some other pane shows once a /model was sent: text planted for this exact target on this socket.
  [ -n "$sent" ] && acc="$acc$(cat "$FAKE_ROOT/screen/$sb/$target" 2>/dev/null)"
  # A look of the sender's: a typed line stands in the box until its Enter, and the pane and its cursor lead the screen.
  typed="$(awk '/ Enter *$/{t=""} / -l /{t=$0; sub(/.* -l /, "", t)} END{print t}' "$TMUX_LOG")"
  text="$acc${dialog:-────\n❯ $typed\n────\n}"
  [ -z "$lead" ] || echo "$lead 5 $(( $(printf '%b' "$text" | grep -n '❯' | tail -1 | cut -d: -f1) - 1 )) 0"
  printf '%b' "$text"
  [ -n "$bound" ] && echo "$bound"
  [ -n "$dialog" ] && swap dialog;; esac
exit 0
SH
cat > "$T/bin/pgrep" <<'SH'
#!/usr/bin/env bash
[ "${1:-}" = -P ] && cat "$FAKE_ROOT/proc/$2.kids" 2>/dev/null && exit 0
exit 1
SH
cat > "$T/bin/ps" <<'SH'
#!/usr/bin/env bash
pid=""; prev=""; for a in "$@"; do [ "$prev" = -p ] && pid="$a"; prev="$a"; done
[ -f "$FAKE_ROOT/proc/$pid.args" ] || exec /bin/ps "$@"
case " $* " in
  *" eww "*) printf '%s %s\n' "$(cat "$FAKE_ROOT/proc/$pid.args")" "$(cat "$FAKE_ROOT/proc/$pid.env" 2>/dev/null)";;
  *) cat "$FAKE_ROOT/proc/$pid.args";;
esac
SH
chmod +x "$T/bin/tmux" "$T/bin/pgrep" "$T/bin/ps"
# A fake process: its argv and the environment it was started with. pane puts one in a session's pane on a socket.
proc() { # proc PID SESSION FOLDER [ENV-OVERRIDE]
  echo "claude --name $2 --dangerously-skip-permissions" > "$T/proc/$1.args"
  printf '%s' "${4-HOME=$T SUTANDO_TMUX_SESSION=$2 CLAUDE_CONFIG_DIR=$3 PATH=/usr/bin}" > "$T/proc/$1.env"
}
pane() { mkdir -p "$T/panes/$1"; echo "%$3 $3" > "$T/panes/$1/$2"; }   # pane SOCKET SESSION PID
FOLDER="$HERE/skills/worker-pool/scripts/worker_claude_folder.py"
printf '{"model":"claude-opus-5","permissions":{"allow":["Bash"]}}\n' > "$CORE/settings.json"; echo '{}' > "$CORE/.claude.json"
OWN_A="$(python3 "$FOLDER" ensure "$CORE" "$A")"; OWN_B="$(python3 "$FOLDER" ensure "$CORE" "$B")"; OWN_C="$(python3 "$FOLDER" ensure "$CORE" "$C")"
proc 101 sutando-core "$CORE" "HOME=$T CLAUDE_CONFIG_DIR=$CORE PATH=/usr/bin"; pane x.sock sutando-core 101
for w in "102 $A $OWN_A" "103 $B $OWN_B" "104 $C $CORE"; do   # C has a folder of its own, but its running session predates it
  set -- $w; proc "$1" "sutando-worker-$2" "$3"; pane x.sock "sutando-worker-$2" "$1"; echo "$3" > "$T/proc/sutando-worker-$2.folder"
done
echo "$CORE" > "$T/proc/sutando-core.folder"
printf '{"model":"claude-opus-5","previous":null}\n' > "$STATE/model-switch.json"
echo '{"cards":{}}' > "$STATE/model-card-choices.json"; echo '{"attempts":[]}' > "$STATE/model-card-outcome.json"
printf '{"brain":"%s","socket":"%s","session":"sutando-core"}\n' "$CORE" "$T/x.sock" > "$T/desc.json"
export PATH="$T/bin:$PATH" TMUX_LOG="$T/tmux.log" FAKE_ROOT="$T" TMPDIR="$T/tmp" SUTANDO_TMUX_SOCKET="$T/x.sock" SUTANDO_CORE_RUNTIME=claude
unset SUTANDO_TMUX_SESSION SUTANDO_WORKER_ID SUTANDO_INSTANCE_ID
fails=0; ok(){ echo "  ok   $1"; }; fail(){ echo "  FAIL $1 — $2"; fails=$((fails+1)); }
# run [VAR=value ...] -- <switch-model args>: the env a session would run the switch with.
run(){ local envs=(); while [ "$1" != -- ]; do envs+=("$1"); shift; done; shift; : > "$TMUX_LOG"
  env ${envs[@]+"${envs[@]}"} "$HERE/scripts/switch-model.sh" --accept-timeout 3 "$@" --state-dir "$STATE" --descriptor-file "$T/desc.json" > "$T/out" 2> "$T/err"; echo $?; }
# Everything that is the core's or shared: its record, its model-card state, its Claude folder's settings.
core_snapshot(){ { find "$STATE" -maxdepth 1 -type f ! -name '.*' | sort; cat "$STATE/model-switch.json" "$STATE/model-card-choices.json" "$STATE/model-card-outcome.json" "$CORE/settings.json"; } | cksum; }
worker_as(){ echo "SUTANDO_TMUX_SESSION=sutando-worker-$1"; echo "SUTANDO_WORKER_ID=$1"; }
field(){ python3 -c "import json,sys;d=json.load(open(sys.argv[1]));print(*[d.get(k) for k in sys.argv[2:]])" "$@" 2>/dev/null; }
# FAKE_NO_SAVE: the fake CLI saves nothing, so any write to the folder's settings would be ours.
python3 - "$T/bin/tmux" <<'PY'
import sys
p = sys.argv[1]
s = open(p).read()
old = '[ -n "$folder" ] && printf \'{"model":"%s"}\\n\' "$model" > "$folder/settings.json"'
new = '[ -n "$folder" ] && [ -z "${FAKE_NO_SAVE:-}" ] && printf \'{"model":"%s"}\\n\' "$model" > "$folder/settings.json"'
assert old in s, "the fake CLI's save line moved"
open(p, "w").write(s.replace(old, new))
PY
grep -q FAKE_NO_SAVE "$T/bin/tmux" || { echo "FAILED: the fake CLI could not be set up"; exit 1; }
printf '{"model":"claude-opus-5","permissions":{"allow":["Bash"]}}\n' > "$CORE/settings.json"
CORE_SETTINGS="$(cat "$CORE/settings.json")"; WS="$(dirname "$STATE")"
pick(){ cat "$WS/state/core-model" 2>/dev/null; }
model_now(){ field "$CORE/settings.json" model; }

rc=$(run $(worker_as "$C") -- opus)
[ "$rc" = 15 ] && ! grep -q send-keys "$TMUX_LOG" && [ -z "$(pick)" ] \
  && ok "1 without --shared-folder a worker in the core's folder is still refused (exit 15), nothing sent" || fail "1" "rc=$rc $(cat "$T/err")"
rc=$(run $(worker_as "$C") -- opus --shared-folder --dry-run)
[ "$rc" = 0 ] && grep -q "the core starts on its own pick" "$T/out" && ! grep -q send-keys "$TMUX_LOG" && [ -z "$(pick)" ] \
  && ok "2 dry-run sends nothing and keeps nothing" || fail "2" "$(cat "$T/out") $(cat "$T/err")"
rc=$(run FAKE_NO_SAVE=1 $(worker_as "$C") -- haiku --shared-folder)
[ "$rc" = 0 ] && grep -q -- "send-keys -t sutando-worker-$C -l /model haiku" "$TMUX_LOG" && ! grep -q -- "-t sutando-core " "$TMUX_LOG" \
  && ok "3 worker C in the core's folder: /model went to its pane only (rc=0)" || fail "3" "rc=$rc $(cat "$T/err")"
[ "$(cat "$CORE/settings.json")" = "$CORE_SETTINGS" ] && ok "4 our code leaves the folder's settings file untouched" || fail "4" "$(cat "$CORE/settings.json")"
[ "$(pick)" = claude-opus-5 ] && ok "5 the core's own model (the folder's default before the switch) is kept as its pick" || fail "5" "$(pick)"
[ "$(field "$STATE/workers/$C/model-switch.json" model worker accepted)" = "haiku $C True" ] && [ "$(cat "$STATE/workers/$C/model")" = haiku ] \
  && [ "$(field "$STATE/model-switch.json" model)" = claude-opus-5 ] \
  && ok "6 recorded under state/workers/<C>/ with its launch pick; the core's record untouched" || fail "6" "$(cat "$STATE/workers/$C/model-switch.json")"
rc=$(run $(worker_as "$C") -- sonnet --shared-folder)
[ "$rc" = 0 ] && [ "$(model_now)" = sonnet ] && [ "$(pick)" = claude-opus-5 ] \
  && ok "7 the CLI's own save leaves the folder on the worker's pick; the core's pick stays its own" || fail "7" "rc=$rc $(pick)"
rc=$(run -- "sonnet[1m]")
[ "$rc" = 0 ] && [ "$(pick)" = "sonnet[1m]" ] && ok "8 the core's own switch keeps its pick exactly, [1m] included" || fail "8" "rc=$rc $(pick) $(cat "$T/err")"
rc=$(run $(worker_as "$C") -- opus --shared-folder)
[ "$rc" = 0 ] && [ "$(pick)" = "sonnet[1m]" ] && ok "9 a later worker switch never replaces the core's pick" || fail "9" "$(pick)"
rm -f "$WS/state/core-model"; printf '{"permissions":{}}\n' > "$CORE/settings.json"
rc=$(run FAKE_NO_SAVE=1 $(worker_as "$C") -- opus --shared-folder)
[ "$rc" = 0 ] && [ "$(pick)" = default ] && ok "10 a folder with no default keeps 'default' as the core's pick" || fail "10" "rc=$rc $(pick)"
rc=$(run $(worker_as "$A") -- sonnet --shared-folder)
[ "$rc" = 0 ] && [ "$(field "$OWN_A/settings.json" model)" = sonnet ] && [ "$(pick)" = default ] \
  && ok "11 a worker in a folder of its own is switched there as before; the core's pick is untouched" || fail "11" "rc=$rc $(cat "$T/err")"
echo "" > "$T/proc/104.env"; rc=$(run $(worker_as "$C") -- opus --shared-folder)
[ "$rc" = 15 ] && ! grep -q send-keys "$TMUX_LOG" && ok "12 a session whose folder cannot be read is refused even with --shared-folder" || fail "12" "rc=$rc"
proc 104 "sutando-worker-$C" "$CORE"
( exec 7>"$STATE/.model-switch.lock"; python3 -c 'import fcntl,time; fcntl.flock(7, fcntl.LOCK_EX); time.sleep(3)' ) &
sleep 0.5; start=$(date +%s); rc=$(run $(worker_as "$C") -- haiku --shared-folder); took=$(( $(date +%s) - start )); wait
[ "$rc" = 0 ] && [ "$took" -ge 2 ] && ok "13 it waits for the core's own switch lock" || fail "13" "rc=$rc took=${took}s"
[ "$fails" = 0 ] && echo "PASS: switch-model worker in the core's folder" || { echo "FAILED: $fails"; exit 1; }
