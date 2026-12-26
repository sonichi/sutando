#!/usr/bin/env bash
# switch-model.sh <model> [--dry-run] [--confirm] [--offline] [--accept-timeout S] [--picker-dismiss-after S] [--state-dir DIR] [--brain DIR] [--session NAME] [--target core|worker] [--socket PATH] [--launcher PATH] [--shared-folder]
# switch-model.sh --auto-on-limit-setting: prints on|off, the owner's MODEL_SWITCH_AUTO_ON_LIMIT (host .env > env > manifest; default off).
# switch-model.sh --auto-on-limit-owner: prints on|off when the owner set it, else unset (the manifest's value, copied into the session or not).
# switch-model.sh --choices: prints the owner's MODEL_SWITCH_CHOICES (same order of sources), `id=Title;...`.
# Exit 19: a question or a menu is open on the screen, so nothing was typed.
# --tell-unsent: a failure (1, 7 or 15) before anything of the switch was typed exits 17 instead.
# --expect-account FINGERPRINT (core_limit_hold.py signed-in): no key goes once the session's folder is signed in to another; exit 18.
# Claude core: sends /model through the shared sender and records only after the CLI accepts THAT model; settings.json is the CLI's to write.
# Codex core: records the pick core-only (src/codex_core_model.py) for the seat's next turn or the TUI's next start; pool workers keep theirs.
# A pool worker's session: switched only while it runs in a Claude folder of its own (worker_target.py), recorded under state/workers/<id>/.
# --shared-folder: a worker in the core's folder too; the core starts on its own pick (src/core_model_pick.py), not that folder's default.
set -u
MODEL=""; DRY=""; OFFLINE=""; STATE_DIR=""; BRAIN=""; DESCF=""; SESSION="${SUTANDO_TMUX_SESSION:-}"; SOCK="${SUTANDO_TMUX_SOCKET:-}"; CONFIRM=""; ACCEPT_TIMEOUT=20; DISMISS_AFTER=""; LAUNCHER=""; RELAUNCH=""; TARGET=""; SHARED_OK=""; SHARED=""; SETTING=""; TELL=""; TYPED=""; ACCOUNT=""
SESSION_SRC=descriptor; [ -n "$SESSION" ] && SESSION_SRC=env
while [ $# -gt 0 ]; do case "$1" in
  --dry-run) DRY=1;; --offline) OFFLINE=1;; --state-dir) STATE_DIR="${2:?}"; shift;; --confirm) CONFIRM=1;; --accept-timeout) ACCEPT_TIMEOUT="${2:?}"; shift;;
  --picker-dismiss-after) DISMISS_AFTER="${2:?}"; shift;;
  --shared-folder) SHARED_OK=1;; --auto-on-limit-setting) SETTING=1;; --choices) SETTING=choices;; --auto-on-limit-owner) SETTING=owner;; --tell-unsent) TELL=1;;
  --expect-account) ACCOUNT="${2:?}"; shift;;
  --session) SESSION="${2:?}"; SESSION_SRC=flag; shift;; --target) TARGET="${2:?}"; shift;; --launcher) LAUNCHER="${2:?}"; shift;; --socket) SOCK="${2:?}"; shift;; --brain) BRAIN="${2:?}"; shift;; --descriptor-file) DESCF="${2:?}"; shift;;
  -*) echo "switch-model: unknown flag $1" >&2; exit 2;;
  *) [ -z "$MODEL" ] && MODEL="$1" || { echo "switch-model: one model, got '$1' too" >&2; exit 2; };;
esac; shift; done
if [ -n "$TELL" ]; then trap 'RC=$?; case "$TYPED$RC" in 1|7|15) exit 17;; esac' EXIT; fi
REPO="$(cd "$(dirname "$0")/../../.." && pwd)"
PY="$(bash "$REPO/scripts/sutando-config.sh" python-bin)"
# The owner's value of $1 now: the host's .env, then this environment, then the manifest. The launcher copies every
# manifest value into the session when it starts, so an environment that says otherwise is an old copy: it never hides
# the .env, and stderr names it. Under SUTANDO_TEST_MODE=1 the environment comes first. OWN is "" when only the manifest says it.
owner_value() {
  local env="${!1:-}" file manifest
  file="$("$PY" "$REPO/src/skill_config.py" dotenv "$1" "$REPO" 2>/dev/null)"
  manifest="$(env -u "$1" "$PY" "$REPO/src/skill_config.py" value "$1" "$REPO/skills/model-switch/manifest.json" "$REPO" 2>/dev/null)"
  if [ "${SUTANDO_TEST_MODE:-}" = 1 ] && [ -n "$env" ]; then OWN="$env"; VALUE="$env"; return; fi
  OWN="$file"; VALUE="${file:-$manifest}"
  [ -n "$env" ] && [ "$env" != "$VALUE" ] || return 0
  if [ -n "$file" ]; then echo "switch-model: $1 is read from the host's .env; this session still holds an older copy: $env" >&2
  else OWN="$env"; VALUE="$env"; echo "switch-model: $1 is read from this session's environment; the manifest says: $manifest" >&2; fi
}
word() { case "$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')" in 1|true|yes|on) echo on;; *) echo off;; esac; }
case "$SETTING" in
  choices) owner_value MODEL_SWITCH_CHOICES; printf '%s\n' "$VALUE"; exit 0;;
  owner) owner_value MODEL_SWITCH_AUTO_ON_LIMIT; [ -n "$OWN" ] && word "$OWN" || echo unset; exit 0;;
  ?*) owner_value MODEL_SWITCH_AUTO_ON_LIMIT; word "$VALUE"; exit 0;;
esac
[ -n "$MODEL" ] || { echo "usage: switch-model.sh <model> [--dry-run]" >&2; exit 2; }
# The runtime decides which names are models. Fail closed: a resolver that errors, prints
# nothing or names a runtime this script does not know is neither — refuse before any record
# or pane action.
RUNTIME="$(bash "$REPO/scripts/sutando-config.sh" core-runtime 2>/dev/null)"; RRC=$?
if [ $RRC -ne 0 ] || [ -z "$RUNTIME" ]; then echo "switch-model: refused — core runtime could not be resolved (rc=$RRC, value='$RUNTIME'); nothing changed" >&2; exit 4; fi
case "$RUNTIME" in claude|codex) ;; *) echo "switch-model: refused — unrecognized core runtime '$RUNTIME'; nothing changed" >&2; exit 4;; esac
# Defaults come from the configured core's runtime descriptor (brain, socket,
# session — runtime-authored, foreign-caller safe), never from ambient env.
if [ -n "$DESCF" ]; then DESC="$(cat "$DESCF")"; else DESC="$(bash "$REPO/scripts/sutando-config.sh" runtime 2>/dev/null)"; fi
# One field per line, read whole-line: a brain under "Application Support" or a
# spaced socket/session must survive the hop from JSON into shell variables.
{ IFS= read -r DBRAIN; IFS= read -r DSOCK; IFS= read -r DSESSION; } <<EOF_DESC
$(printf '%s' "$DESC" | "$PY" -c 'import json,sys
try: d=json.load(sys.stdin)
except Exception: d={}
for k in ("brain","socket","session"): print(str(d.get(k) or "").replace("\n"," "))')
EOF_DESC
[ -n "$BRAIN" ] || BRAIN="${DBRAIN:-$(bash "$REPO/scripts/sutando-config.sh" claude-sutando-config-dir)}"
CFG="$BRAIN/settings.json"
[ -n "$SOCK" ] || SOCK="${DSOCK:-/tmp/sutando-tmux.sock}"
[ -n "$SESSION" ] || SESSION="${DSESSION:-sutando-core}"
[ -n "$STATE_DIR" ] || STATE_DIR="$(bash "$REPO/scripts/sutando-config.sh" workspace)/state"
[ -n "$LAUNCHER" ] || LAUNCHER="$REPO/src/agent/start-cli.sh"
# Whose session this is: the core's, or one pool worker's. One that cannot be told is refused
# (exit 14), never switched as the core.
HERE="$REPO/skills/model-switch/scripts"; KIND=core; WORKER=""
WHO="$("$PY" "$HERE/worker_target.py" resolve --session "$SESSION" --session-source "$SESSION_SRC" --target "$TARGET" --caller-worker "${SUTANDO_WORKER_ID:-}" 2>&1)"; WRC=$?
case "$WRC:$WHO" in
  0:core) ;;
  0:worker\ ?*) KIND=worker; WORKER="${WHO#worker }";;
  *) if [ -n "$DRY" ]; then echo "dry-run: session kind=unidentified (tmux -S $SOCK -t $SESSION); no record; would refuse (exit 14): ${WHO:-the target could not be checked}"; exit 0; fi
     echo "switch-model: refused — ${WHO:-the target could not be checked}; nothing sent, nothing recorded" >&2; exit 14;;
esac
if [ "$RUNTIME" = codex ] && [ "$KIND" = core ]; then
  # A Codex model slug, never a Claude alias or id: src/codex_core_model.py's rule.
  if ! "$PY" "$REPO/src/codex_core_model.py" check "$MODEL"; then
    echo "switch-model: refused '$MODEL' — not a Codex model name (the core runtime is codex)" >&2; exit 2
  fi
else
  # The names /model may be given are src/claude_model_switch.py's, shared with ag2-sparrow's claude-local.
  NAMES="$("$PY" "$REPO/src/claude_model_switch.py" model-pattern)" || { echo "switch-model: the model rules could not be read" >&2; exit 2; }
  if ! printf '%s' "$MODEL" | grep -Eq -- "$NAMES"; then
    echo "switch-model: refused '$MODEL' — not a model alias or claude-* id" >&2; exit 2
  fi
fi
# A worker: the pane this send reaches, on this socket, must run in a Claude folder of its own.
# In the core's (or one that cannot be read) it is refused (exit 15): nothing sent, nothing recorded.
REC_DIR="$STATE_DIR"; EXPECT=(); PANE=(); CHECKED=""
worker_check() { "$PY" "$HERE/worker_target.py" "$([ -n "$SHARED" ] && echo shared || echo folder)" --core-folder "$BRAIN" --worker "$WORKER" --session "$SESSION" --socket "$SOCK" 2>&1; }
# The same pane, process and folder as first checked; the core's switch has no such check.
same_pane() { [ "$KIND" = core ] || [ "$(worker_check)" = "$CHECKED" ]; }
pane_changed() { echo "switch-model: refused — worker $WORKER's pane or its Claude folder changed $1; nothing recorded" >&2; exit 15; }
if [ "$KIND" = worker ]; then
  REC_DIR="$STATE_DIR/workers/$WORKER"
  if [ -n "$OFFLINE" ]; then echo "switch-model: refused — --offline writes the core's settings; worker $WORKER is switched while it runs. Nothing changed." >&2; exit 2; fi
  CHECKED="$(worker_check)"; ORC=$?
  if [ "$ORC" != 0 ] && [ -n "$SHARED_OK" ]; then
    SHARED=1; OWN_WHY="$CHECKED"; CHECKED="$(worker_check)"; ORC=$?
    [ "$ORC" = 0 ] || { SHARED=""; CHECKED="$OWN_WHY; $CHECKED"; }
  fi
  { IFS= read -r OWN; IFS= read -r PANE_ID; IFS= read -r PANE_PID; } <<EOF_PANE
$CHECKED
EOF_PANE
  case "$PANE_ID:$PANE_PID" in %*:*[!0-9]*|%*:|[!%]*|:*) ORC=1;; esac
  if [ "$ORC" != 0 ] || [ ! -d "$OWN" ]; then
    OWN="$CHECKED"
    if [ -n "$DRY" ]; then echo "dry-run: session kind=worker ($WORKER, tmux -S $SOCK -t $SESSION); record $REC_DIR/model-switch.json; would refuse (exit 15): ${OWN:-its Claude folder could not be checked}"; exit 0; fi
    echo "switch-model: refused — ${OWN:-its Claude folder could not be checked}; nothing sent, nothing recorded" >&2; exit 15
  fi
  CFG="$OWN/settings.json"; EXPECT=(--expected-pid "$PANE_PID"); PANE=(--pane "$PANE_ID" --expected-pid "$PANE_PID")
  if [ -n "$DRY" ] && [ -n "$SHARED" ]; then
    echo "dry-run: session kind=worker ($WORKER, tmux -S $SOCK -t $SESSION); would record $REC_DIR/model-switch.json and send '/model $MODEL' under the core's switch lock; the session uses the core's Claude folder, whose default the CLI saves it as; the core starts on its own pick, kept first if none is"; exit 0
  fi
  if [ -n "$DRY" ]; then
    echo "dry-run: session kind=worker ($WORKER, tmux -S $SOCK -t $SESSION); would record $REC_DIR/model-switch.json (previous read from $CFG) and send '/model $MODEL'; would not refuse: the running session uses its own Claude folder; the core's record and default are untouched"; exit 0
  fi
fi
if [ -n "$DRY" ] && [ "$RUNTIME" = codex ]; then
  echo "dry-run: would record model=$MODEL for the Codex core in $STATE_DIR/model-switch.json (core-only; the shared Codex home and the pool workers are untouched), seat/TUI looked up as tmux -S $SOCK -t $SESSION"
  echo "dry-run: session kind=core; record $STATE_DIR/model-switch.json; no worker check applies"; exit 0
fi
if [ -n "$DRY" ]; then
  echo "dry-run: would record $STATE_DIR/model-switch.json (previous read from $CFG), send '/model $MODEL' to tmux -S $SOCK -t $SESSION (python: $PY)"
  echo "dry-run: session kind=core; record $STATE_DIR/model-switch.json; no worker check applies"; exit 0
fi
# One switch at a time per brain: the lock spans preflight, the settings/record
# transaction and the live send, so two invocations cannot interleave.
LOCK="$REC_DIR/.model-switch.lock"; mkdir -p "$REC_DIR" 2>/dev/null
if ! { exec 9>"$LOCK"; } 2>/dev/null; then echo "switch-model: could not open the switch lock ($LOCK) — nothing changed" >&2; exit 1; fi
"$PY" -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_EX)' || { echo "switch-model: could not take the switch lock — nothing changed" >&2; exit 1; }
# A worker in the core's folder: the CLI saves its pick as that folder's default, so the core's own pick is
# kept first (the folder's default as it is now) when it has none; never a write to the folder's settings.
if [ -n "$SHARED" ]; then
  if ! { exec 8>"$STATE_DIR/.model-switch.lock"; } 2>/dev/null \
     || ! "$PY" -c 'import fcntl; fcntl.flock(8, fcntl.LOCK_EX)'; then
    echo "switch-model: could not take the core's switch lock — nothing changed" >&2; exit 1
  fi
  "$PY" "$REPO/src/core_model_pick.py" seed "$(dirname "$STATE_DIR")" --settings "$CFG" > /dev/null \
    || { echo "switch-model: the core's own model could not be kept first — nothing sent" >&2; exit 1; }
fi
# A Codex core: its pick is core-only, kept in the switch record (src/codex_core_model.py), never in
# the shared CODEX_HOME's config.toml, which the pool's Codex workers read too. Who applies it:
# - the core's app-server seat: passes it as `model` on its next turn/start (seat.py), so it holds
#   from the next task; recorded pending until Codex runs that turn (exit 12: pending, not switched);
# - the Codex TUI: nothing typed into it; its launcher starts it with `-m` from the record, so it
#   holds from the core's next start (exit 11: saved, the running core keeps its model until then);
# - no core running: the same, from its next launch (exit 13: saved, pending the next core start).
if [ "$RUNTIME" = "codex" ] && [ "$KIND" = core ]; then
  # shellcheck source=../../../src/agent/core-window.sh
  . "$REPO/src/agent/core-window.sh"
  WHERE=down
  if _ids="$(sutando_core_window_ids "$SOCK" "$SESSION" live codex-seat)" && [ -n "$_ids" ]; then WHERE=seat
  elif _ids="$(sutando_core_window_ids "$SOCK" "$SESSION" live codex)" && [ -n "$_ids" ]; then WHERE=tui
  fi
  if [ "$WHERE" = seat ]; then
    OUT="$("$PY" "$REPO/src/codex_core_model.py" save --state-dir "$STATE_DIR" --model "$MODEL" --applied next-turn)"
  else
    OUT="$("$PY" "$REPO/src/codex_core_model.py" save --state-dir "$STATE_DIR" --model "$MODEL" --applied next-start)"
  fi
  case "$OUT" in OK*) ;; *) echo "switch-model: could not record the Codex core's model ($STATE_DIR): ${OUT#FAILED }; nothing changed" >&2; exit 1;; esac
  # What the core is on: the model of the task a seat is running now (a pick under trial), else the last
  # model Codex took. Never the last pick saved, which Codex may not have taken.
  ON="$("$PY" "$REPO/src/codex_core_model.py" in-use --state-dir "$STATE_DIR" 2>/dev/null)"; ON="${ON:-its launch model}"
  case "$WHERE" in
    seat) echo "switch-model: pending model=$MODEL (the core is on $ON now): saved, not switched yet; the Codex core's app-server seat tries it on its next task and says when Codex has taken or refused it; a task already running is not changed; pool workers keep their own model; record: $STATE_DIR/model-switch.json" >&2; exit 12;;
    tui) echo "switch-model: saved model=$MODEL (the core is on $ON) for the Codex core's next start; the running Codex TUI keeps its model until then (owner-gated restart: bash src/agent/codex/cli/start-cli.sh --restart); pool workers keep their own model; record: $STATE_DIR/model-switch.json" >&2; exit 11;;
    *) echo "switch-model: saved model=$MODEL (the core was last on $ON); applies at the next core start (no Codex core is running), not switched yet; pool workers keep their own model; record: $STATE_DIR/model-switch.json" >&2; exit 13;;
  esac
fi
# The launcher's own test for a running core: a `claude` process named for the session. A `pgrep -f`
# also matched the tmux server, whose argv keeps the command that created the session.
TMUX_SOCKET="$SOCK"; . "$REPO/src/agent/claude/cli/session-launch.sh"
# Held for a provider limit with no core to type into: the pick goes to settings and the core is started.
if [ "$KIND" = core ] && [ -z "$OFFLINE" ] && ! claude_named_process_running \
   && "$PY" "$REPO/src/core_limit_hold.py" held --workspace "$(dirname "$STATE_DIR")" > /dev/null 2>&1; then
  OFFLINE=1; RELAUNCH=1
fi
# --offline: the core is down, so no CLI can take /model; write its settings for the next launch.
# Refused while any core process for this session runs, which then owns its settings.
if [ -n "$OFFLINE" ]; then
  if claude_named_process_running; then
    echo "switch-model: refused --offline — a core is running for '$SESSION'; switch it live instead. Nothing changed." >&2; exit 9
  fi
  OUT="$("$PY" - "$CFG" "$MODEL" "$STATE_DIR" <<'PYEOF'
import json, os, sys, time, tempfile
cfg, model, state_dir = sys.argv[1:4]
try:
    data = json.load(open(cfg))
    if not isinstance(data, dict): raise ValueError("settings is not an object")
except FileNotFoundError:
    data = {}
except (OSError, ValueError) as e:
    print(f"FAILED settings unreadable: {e}"); sys.exit(1)
prev = data.get("model")
def put(path, obj):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=".model-switch.staged.")
    with os.fdopen(fd, "w") as f: json.dump(obj, f, indent=2); f.write("\n")
    os.replace(tmp, path)
try:
    put(cfg, dict(data, model=model))
    put(os.path.join(state_dir, "model-switch.json"), {"model": model, "previous": prev, "previous_source": "settings.json" if prev else "none",
        "accepted": False, "applied": "settings (core down)", "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "by": "skills/model-switch/scripts/switch-model.sh --offline", "settings_read": cfg})
except OSError as e:
    print(f"FAILED {e}"); sys.exit(1)
print(f"OK {prev or '-'}")
PYEOF
)"
  case "$OUT" in OK*) ;; *) echo "switch-model: --offline could not write ($CFG): ${OUT#FAILED }" >&2; exit 1;; esac
  "$PY" "$REPO/src/core_model_pick.py" set "$(dirname "$STATE_DIR")" "$MODEL" > /dev/null \
    || echo "switch-model: the core's launch pick could not be kept; its next start uses the Claude folder's default" >&2
  if [ -z "$RELAUNCH" ]; then
    echo "switched: model=$MODEL (was ${OUT#OK }); the core is down, so it takes effect at its next launch; record: $STATE_DIR/model-switch.json"
    exit 0
  fi
  # The launcher's limit gate may run this script again for an owner's reply, so the lock goes first.
  exec 9>&-
  [ "${SUTANDO_TMUX_SOCKET:-/tmp/sutando-tmux.sock}" = "$SOCK" ] || export SUTANDO_TMUX_SOCKET="$SOCK"
  [ "${SUTANDO_TMUX_SESSION:-sutando-core}" = "$SESSION" ] || export SUTANDO_TMUX_SESSION="$SESSION"
  LOG="$STATE_DIR/.model-switch-launch.log"
  bash "$LAUNCHER" < /dev/null > "$LOG" 2>&1; LRC=$?
  if [ "$LRC" = 0 ]; then
    echo "switched: model=$MODEL (was ${OUT#OK }); the core was paused for a provider limit, so it is starting on $MODEL now; record: $STATE_DIR/model-switch.json"
    exit 0
  fi
  WHY="$(grep -m1 'not launched' "$LOG" 2>/dev/null | sed 's/.*not launched — //')"
  echo "switch-model: set model=$MODEL for the next launch, but the core did not start (launcher rc=$LRC${WHY:+: $WHY}); log: $LOG" >&2
  exit 10
fi
# Preflight the live pane before any write through the ONE sender
# (scripts/tmux-send-line.sh): its --dry-run inspects the prompt under the
# socket lock and refuses (5) on pending text, (7) on a failed inspection.
SENDER="$REPO/scripts/tmux-send-line.sh"
# A switch for one account's limit is not made on another: whoever sends a key for it asks this right before the key,
# after its own waits (the sender may wait minutes for its lock).
STILL=()
[ -z "$ACCOUNT" ] || STILL=(--only-while "$(printf '[ "$(%q %q signed-in --workspace %q --seat %q)" = %q ]' "$PY" "$REPO/src/core_limit_hold.py" "$(dirname "$STATE_DIR")" "$([ "$KIND" = worker ] && printf %s "$SESSION")" "$ACCOUNT")")
. "$REPO/src/bounded-wait.sh"
same_account() { [ -z "$ACCOUNT" ] || run_bounded 5 -- bash -c "${STILL[1]}" > /dev/null 2>&1 8>&- 9>&-; }
account_changed() { echo "switch-model: refused — the account changed $1; nothing recorded" >&2; exit 18; }
LIVE=""
preflight() { bash "$SENDER" "$SESSION" "/model $MODEL" --socket "$SOCK" --refuse-if-pending --dry-run > /dev/null 2> "$REC_DIR/.send-preflight.err"; }
# The account switch's own "continue", recorded as never seen taken, may still stand there. The sender removes it only
# from a box that holds exactly it; any other text refuses the switch as before.
left_continue() { "$PY" "$REPO/src/core_limit_hold.py" left-continue --workspace "$(dirname "$STATE_DIR")" --seat "$([ "$KIND" = worker ] && printf %s "$SESSION")" "$@"; }
if [ -x "$SENDER" ] || [ -f "$SENDER" ]; then
  preflight; PRC=$?
  if [ "$PRC" = 5 ] && left_continue \
     && bash "$SENDER" "$SESSION" continue --socket "$SOCK" --clear-own ${EXPECT[@]+"${EXPECT[@]}"} ${STILL[@]+"${STILL[@]}"} > /dev/null 2>&1; then
    left_continue --removed; echo "switch-model: removed the account switch's unsent 'continue' from the input box first" >&2
    preflight; PRC=$?
  fi
  [ "$PRC" != 5 ] || same_account || account_changed "before the input box was cleared; nothing sent"
  case $PRC in
    0) LIVE=1;;
    3) LIVE="";;
    5) echo "switch-model: refused — $(cat "$REC_DIR/.send-preflight.err"); nothing changed" >&2; exit 5;;
    11) echo "switch-model: refused — $(cat "$REC_DIR/.send-preflight.err"); nothing changed" >&2; exit 19;;
    *) echo "switch-model: refused — $(cat "$REC_DIR/.send-preflight.err"); nothing changed" >&2; exit 7;;
  esac
else
  echo "switch-model: shared sender missing ($SENDER) — nothing changed" >&2; exit 7
fi
OBS="$REPO/skills/model-switch/scripts/pane-observe.sh"
if [ -z "$LIVE" ]; then echo "live: NOT sent — no tmux session '$SESSION' on $SOCK; nothing switched, nothing recorded" >&2; exit 3; fi
# Snapshot `previous` BEFORE the send: the CLI persists the new model on
# acceptance, so a read afterwards would return the model being switched to.
PREVLINE="$("$PY" - "$CFG" "$REC_DIR" "$SHARED" <<'PYEOF'
import json, os, sys
cfg, state_dir, shared = sys.argv[1], sys.argv[2], sys.argv[3]
try: prev = None if shared else json.load(open(cfg)).get("model")
except (OSError, ValueError): prev = None
src = "settings.json" if prev else "none"
if shared:
    try: prev, src = open(os.path.join(state_dir, "model")).read().strip() or None, "worker-pick"
    except OSError: prev = None
if not prev:
    try: prev, src = json.load(open(os.path.join(state_dir, "model-switch.json"))).get("model"), "last-record"
    except (OSError, ValueError): prev, src = None, "none"
print(f"{prev or ''}\t{src}")
PYEOF
)"; PREV="${PREVLINE%%	*}"; PREV_SRC="${PREVLINE#*	}"
# Baseline the acceptance lines for THIS model already on screen, so a stale one cannot pass as new.
BASE="$(bash "$OBS" "$SESSION" --socket "$SOCK" --model "$MODEL" --settings "$CFG" --count ${PANE[@]+"${PANE[@]}"})"; BRC=$?
[ "$BRC" = 13 ] && pane_changed "before the send; nothing sent"
case "$BRC:$BASE" in 0:[0-9]*) ;; *) echo "switch-model: could not read the core pane before sending (rc=$BRC, '$BASE'); nothing sent, nothing recorded" >&2; exit 7;; esac
same_pane || pane_changed "before the send; nothing sent"
same_account || account_changed "before the send; nothing sent"
# Attribute any picker this send leaves on screen to us, so the supervisor may Esc it later (CLI > env > manifest).
[ -n "$DISMISS_AFTER" ] || DISMISS_AFTER="${MODEL_SWITCH_PICKER_DISMISS_AFTER_S:-$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1]))["config"]["MODEL_SWITCH_PICKER_DISMISS_AFTER_S"])' "$REPO/skills/model-switch/manifest.json" 2>/dev/null)}"
GATE="$REPO/src/self_opened_gate.py"
"$PY" "$GATE" record --state-dir "$REC_DIR" --session "$SESSION" --opener model-switch \
  --dismiss-after "${DISMISS_AFTER:-0}" --claim-window "$((ACCEPT_TIMEOUT * 2 + 30))" || echo "switch-model: could not write the picker attribution; a picker left behind will wait for a human" >&2
TYPED=typed
bash "$SENDER" "$SESSION" "/model $MODEL" --socket "$SOCK" --refuse-if-pending ${EXPECT[@]+"${EXPECT[@]}"} ${STILL[@]+"${STILL[@]}"} > /dev/null; SEND_RC=$?
# The sender's own exits for "refused before typing" (pane_gate.REFUSED_BEFORE_TYPING).
case "$SEND_RC" in 3|4|5|6|7|8|10|11) TYPED="";; esac
if [ "$SEND_RC" = 12 ]; then
  "$PY" "$GATE" clear --state-dir "$REC_DIR" --session "$SESSION"; account_changed "while its turn to type was awaited; nothing sent"
elif [ "$SEND_RC" = 125 ]; then
  "$PY" "$GATE" close --state-dir "$REC_DIR" --session "$SESSION"
  echo "switch-model: send may have applied (rc=125); picker attribution retained, nothing recorded" >&2; exit 7
elif [ "$SEND_RC" = 11 ]; then
  "$PY" "$GATE" clear --state-dir "$REC_DIR" --session "$SESSION"; echo "switch-model: a question or a menu came up on the screen; nothing sent, nothing recorded" >&2; exit 19
elif [ "$SEND_RC" != 0 ]; then
  "$PY" "$GATE" clear --state-dir "$REC_DIR" --session "$SESSION"; echo "switch-model: send failed; nothing recorded" >&2; exit 7
fi
CONFIRMED=false
# Claude Code itself said this account cannot use the model: its words are the reason, and trying again changes nothing.
unavailable() { "$PY" "$GATE" clear --state-dir "$REC_DIR" --session "$SESSION"; echo "switch-model: Claude Code cannot use '$MODEL' here: ${VERDICT#UNAVAILABLE }; nothing recorded" >&2; exit 16; }
VERDICT="$(bash "$OBS" "$SESSION" --socket "$SOCK" --model "$MODEL" --settings "$CFG" --wait --baseline "$BASE" --timeout "$ACCEPT_TIMEOUT" ${PANE[@]+"${PANE[@]}"})"
case "$VERDICT" in
  CHANGED) "$PY" "$GATE" close --state-dir "$REC_DIR" --session "$SESSION"; pane_changed "while waiting for acceptance";;
  ACCEPTED) "$PY" "$GATE" clear --state-dir "$REC_DIR" --session "$SESSION";;
  UNAVAILABLE*) unavailable;;
  DIALOG)
    MOVED=""
    if [ -n "$CONFIRM" ]; then
      same_pane || { "$PY" "$GATE" close --state-dir "$REC_DIR" --session "$SESSION"; pane_changed "before the confirming Enter; not confirmed"; }
      VERDICT="$(bash "$OBS" "$SESSION" --socket "$SOCK" --model "$MODEL" --settings "$CFG" --wait --baseline "$BASE" --timeout "$ACCEPT_TIMEOUT" --answer-enter ${STILL[@]+"${STILL[@]}"} ${PANE[@]+"${PANE[@]}"})"; ANSWER_RC=$?
      [ "$ANSWER_RC" != 14 ] || MOVED=1
    fi
    if [ -n "$CONFIRM" ] && [ -z "$MOVED" ]; then
      case "$ANSWER_RC" in
        13) "$PY" "$GATE" close --state-dir "$REC_DIR" --session "$SESSION"; pane_changed "while waiting for acceptance";;
        0|11|16) CONFIRMED=true;;
        125) "$PY" "$GATE" close --state-dir "$REC_DIR" --session "$SESSION"
             echo "switch-model: the confirming Enter may have applied (rc=125); picker attribution retained, nothing recorded" >&2; exit 8;;
        *) "$PY" "$GATE" close --state-dir "$REC_DIR" --session "$SESSION"
           echo "switch-model: the confirming Enter was not sent (rc=$ANSWER_RC); picker attribution retained, nothing recorded" >&2; exit 8;;
      esac
      case "$VERDICT" in UNAVAILABLE*) unavailable;; esac
      [ "$VERDICT" = ACCEPTED ] || { "$PY" "$GATE" close --state-dir "$REC_DIR" --session "$SESSION"; echo "switch-model: confirmed the dialog but no acceptance within ${ACCEPT_TIMEOUT}s; nothing recorded" >&2; exit 8; }
      "$PY" "$GATE" clear --state-dir "$REC_DIR" --session "$SESSION"
    else
      bash "$OBS" "$SESSION" --socket "$SOCK" --model "$MODEL" --cancel ${PANE[@]+"${PANE[@]}"} > /dev/null; CANCEL_RC=$?
      GONE=""; [ "$CANCEL_RC" != 17 ] || { CANCEL_RC=0; GONE=1; }
      if [ "$CANCEL_RC" != 0 ]; then
        "$PY" "$GATE" close --state-dir "$REC_DIR" --session "$SESSION"
        echo "switch-model: dialog cancel failed (rc=$CANCEL_RC); picker attribution retained, nothing recorded" >&2
        exit 8
      fi
      "$PY" "$GATE" clear --state-dir "$REC_DIR" --session "$SESSION"
      [ -z "$MOVED" ] || account_changed "while Claude Code asked to confirm; $([ -n "$GONE" ] && echo "its question had gone, nothing was pressed" || echo "its question was closed")"
      [ -z "$GONE" ] || { echo "switch-model: Claude Code's question was gone before it could be closed; nothing pressed, nothing recorded" >&2; exit 6; }
      echo "switch-model: the core asked to confirm the switch (warm conversation cache); not confirmed — pass --confirm on an owner instruction. Dialog cancelled, nothing recorded" >&2; exit 6
    fi;;
  *) "$PY" "$GATE" close --state-dir "$REC_DIR" --session "$SESSION"
     echo "switch-model: sent '/model $MODEL' but saw no acceptance OF THAT MODEL within ${ACCEPT_TIMEOUT}s; nothing recorded. A picker it left on screen is dismissed after ${DISMISS_AFTER:-0}s unless someone answers it (0 = never)" >&2; exit 8;;
esac
same_pane || pane_changed "after the send, so the session that took it is gone"
# Record only now, with the previous model snapshotted before the send.
OUT="$("$PY" - "$CFG" "$MODEL" "$REC_DIR" "$CONFIRMED" "$PREV" "$PREV_SRC" "$WORKER" <<'PYEOF'
import json, os, sys, time, tempfile
cfg, model, state_dir, confirmed, prev, src, worker = sys.argv[1:8]
rec = {"model": model, "previous": prev or None, "previous_source": src, "accepted": True, "confirmed": confirmed == "true",
       "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
       "by": "skills/model-switch/scripts/switch-model.sh", "settings_read": cfg}
if worker: rec["worker"] = worker
try:
    os.makedirs(state_dir, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=state_dir, prefix=".model-switch.staged.")
    with os.fdopen(fd, "w") as f: json.dump(rec, f, indent=2); f.write("\n")
    os.replace(tmp, os.path.join(state_dir, "model-switch.json"))
except OSError as e:
    print(f"RECORD-FAILED {e}"); sys.exit(1)
print(f"OK {prev if prev else '-'}")
PYEOF
)"; RC=$?
case "$OUT" in
  RECORD-FAILED*) echo "switch-model: switched, but could not write the record ($REC_DIR): ${OUT#RECORD-FAILED }" >&2; exit 1;;
  OK*) ;;
  *) echo "switch-model: unexpected python outcome (rc=$RC): $OUT" >&2; exit 1;;
esac
if [ "$KIND" = worker ]; then
  # The pick the worker's launch passes as --model follows the switch, or its next start would undo it.
  PICK="$MODEL"; [ "$MODEL" = default ] && PICK=""
  "$PY" "$REPO/skills/worker-pool/scripts/worker_model.py" set "$(dirname "$STATE_DIR")" "$WORKER" "$PICK" > /dev/null \
    || echo "switch-model: worker $WORKER switched, but its launch pick could not be updated; its next start may use the earlier pick" >&2
  if [ -n "$SHARED" ]; then
    echo "switched: worker $WORKER model=$MODEL (was ${OUT#OK }); accepted by the CLI$([ "$CONFIRMED" = true ] && echo ' after confirming its dialog') ; it shares the core's Claude folder, whose default now names it, and the core starts on its own pick; record: $REC_DIR/model-switch.json"
    exit 0
  fi
  echo "switched: worker $WORKER model=$MODEL (was ${OUT#OK }); accepted by the CLI$([ "$CONFIRMED" = true ] && echo ' after confirming its dialog') and saved in its own Claude folder; record: $REC_DIR/model-switch.json (the core's record and default are untouched)"
  exit 0
fi
"$PY" "$REPO/src/core_model_pick.py" set "$(dirname "$STATE_DIR")" "$MODEL" > /dev/null \
  || echo "switch-model: switched, but the core's launch pick could not be kept; its next start may use the Claude folder's default" >&2
echo "switched: model=$MODEL (was ${OUT#OK }); accepted by the CLI$([ "$CONFIRMED" = true ] && echo ' after confirming its dialog'); record: $STATE_DIR/model-switch.json"
exit 0
