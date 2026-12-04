#!/usr/bin/env bash
# A pool worker that runs in the core's Claude folder is switched in place with --shared-restore: its
# session takes the model, and the core's saved default is put back. Same PATH shims as switch-model-worker.test.sh.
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
swap() { [ "${FAKE_SWAP%%:*}" = "$1" ] && { r="${FAKE_SWAP#*:}"; f="$panes/${r%%:*}"; echo "$(awk '{print $1}' "$f") ${r#*:}" > "$f"; }; }
# A send bound to a pane pid is withheld, as tmux withholds it, when the pane now has another process.
want="$(printf '%s' "$*" | sed -n 's/.*#{==:#{pane_pid},\([0-9]*\)}.*/\1/p')"
if [ -n "$want" ]; then
  to="$(printf '%s' "$*" | sed -n "s/.*copy-mode -q -t '\([^']*\)' ; .*/\1/p")"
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
esac
case " $* " in *" capture-pane "*)
  bound=""; case " $* " in *" display-message -p "*" ; capture-pane "*) bound="$(pid_of "$target")"; [ -n "$bound" ] || exit 1; echo "$bound";; esac
  seen=""; prev=""; for a in "$@"; do [ "$a" = capture-pane ] && seen=1; [ -n "$seen" ] && [ "$prev" = -t ] && { target="$a"; break; }; prev="$a"; done
  # One acceptance line per /model sent, on the pane it was sent to; the pick is saved in the folder that session runs in.
  acc=""; sent="$(grep -- "-l /model" "$TMUX_LOG" | tail -1)"
  # FAKE_DIALOG: the CLI asks to confirm, and accepts only once a second Enter lands.
  dialog=""; [ -n "${FAKE_DIALOG:-}" ] && [ -n "$sent" ] && [ "$(grep -c ' Enter$' "$TMUX_LOG")" -le 1 ] && dialog="   ❯ 1. Yes, switch to X\n     2. No, go back\n"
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
  printf '%b' "$acc$dialog────\n❯ \n────\n"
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
# FAKE_SAVE_RAW: the fake CLI saves this text instead, so the default cannot be read back.
python3 - "$T/bin/tmux" <<'PY'
import sys
p = sys.argv[1]
s = open(p).read()
old = '[ -n "$folder" ] && printf \'{"model":"%s"}\\n\' "$model" > "$folder/settings.json"'
new = ('[ -n "$folder" ] && { if [ -n "${FAKE_SAVE_RAW:-}" ]; then printf "%s" "$FAKE_SAVE_RAW" > "$folder/settings.json"; '
       'else printf \'{"model":"%s"}\\n\' "$model" > "$folder/settings.json"; fi; }')
assert old in s, "the fake CLI's save line moved"
open(p, "w").write(s.replace(old, new))
PY
grep -q FAKE_SAVE_RAW "$T/bin/tmux" || { echo "FAILED: the fake CLI could not be set up"; exit 1; }
printf '{"model":"claude-opus-5","permissions":{"allow":["Bash"]}}\n' > "$CORE/settings.json"
CORE_SETTINGS="$(cat "$CORE/settings.json")"
model_now(){ field "$CORE/settings.json" model; }

rc=$(run $(worker_as "$C") -- opus)
[ "$rc" = 15 ] && ! grep -q send-keys "$TMUX_LOG" && [ "$(model_now)" = claude-opus-5 ] \
  && ok "1 without --shared-restore a worker in the core's folder is still refused (exit 15), nothing sent" || fail "1" "rc=$rc $(cat "$T/err")"
rc=$(run $(worker_as "$C") -- opus --shared-restore --dry-run)
[ "$rc" = 0 ] && grep -q "core's saved default in $CORE/settings.json is put back" "$T/out" && ! grep -q send-keys "$TMUX_LOG" \
  && ok "2 dry-run says the core's default is put back, sends nothing" || fail "2" "$(cat "$T/out") $(cat "$T/err")"
rc=$(run $(worker_as "$C") -- haiku --shared-restore)
[ "$rc" = 0 ] && grep -q -- "send-keys -t sutando-worker-$C -l /model haiku" "$TMUX_LOG" && ! grep -q -- "-t sutando-core " "$TMUX_LOG" \
  && ok "3 worker C in the core's folder: /model went to its pane only (rc=0)" || fail "3" "rc=$rc $(cat "$T/err")"
[ "$(model_now)" = claude-opus-5 ] && ok "4 the core's saved default is back to what it was" || fail "4" "$(cat "$CORE/settings.json")"
[ "$(field "$STATE/workers/$C/model-switch.json" model worker accepted)" = "haiku $C True" ] && [ "$(cat "$STATE/workers/$C/model")" = haiku ] \
  && [ "$(field "$STATE/model-switch.json" model)" = claude-opus-5 ] \
  && ok "5 recorded under state/workers/<C>/ with its launch pick; the core's record untouched" || fail "5" "$(cat "$STATE/workers/$C/model-switch.json")"
grep -q "the core's saved default was put back" "$T/out" && ok "6 it says the core's default was put back" || fail "6" "$(cat "$T/out")"
printf '%s\n' "$CORE_SETTINGS" > "$CORE/settings.json"
printf '{"permissions":{"allow":["Bash"]}}\n' > "$CORE/settings.json"
rc=$(run $(worker_as "$C") -- sonnet --shared-restore)
[ "$rc" = 0 ] && [ "$(python3 -c "import json;print('model' in json.load(open('$CORE/settings.json')))")" = False ] \
  && ok "7 a core folder that saved no default is left with none" || fail "7" "rc=$rc $(cat "$CORE/settings.json")"
printf '%s\n' "$CORE_SETTINGS" > "$CORE/settings.json"
rc=$(run FAKE_SAVE_RAW='not json' $(worker_as "$C") -- opus --shared-restore)
[ "$rc" = 16 ] && grep -q "could not be put back" "$T/err" && ok "8 a default that cannot be put back is exit 16, said plainly" || fail "8" "rc=$rc $(cat "$T/err")"
printf '%s\n' "$CORE_SETTINGS" > "$CORE/settings.json"
rc=$(run $(worker_as "$A") -- sonnet --shared-restore)
[ "$rc" = 0 ] && [ "$(field "$OWN_A/settings.json" model)" = sonnet ] && [ "$(model_now)" = claude-opus-5 ] \
  && ok "9 a worker in a folder of its own is switched there as before; the flag changes nothing for it" || fail "9" "rc=$rc $(cat "$T/err")"
echo "" > "$T/proc/104.env"; rc=$(run $(worker_as "$C") -- opus --shared-restore)
[ "$rc" = 15 ] && ! grep -q send-keys "$TMUX_LOG" && [ "$(model_now)" = claude-opus-5 ] \
  && ok "10 a session whose folder cannot be read is refused even with --shared-restore" || fail "10" "rc=$rc $(cat "$T/err")"
proc 104 "sutando-worker-$C" "$CORE"
( exec 7>"$STATE/.model-switch.lock"; python3 -c 'import fcntl,time; fcntl.flock(7, fcntl.LOCK_EX); time.sleep(3)' ) &
sleep 0.5; start=$(date +%s); rc=$(run $(worker_as "$C") -- haiku --shared-restore); took=$(( $(date +%s) - start )); wait
[ "$rc" = 0 ] && [ "$took" -ge 2 ] && [ "$(model_now)" = claude-opus-5 ] \
  && ok "11 it waits for the core's own switch lock" || fail "11" "rc=$rc took=${took}s"
[ "$fails" = 0 ] && echo "PASS: switch-model worker in the core's folder" || { echo "FAILED: $fails"; exit 1; }
