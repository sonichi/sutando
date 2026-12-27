#!/bin/bash
# graceful-restart.sh writes the caller's GR_HANDOFF_MARK just before it execs the launcher, on both
# paths (prep READY and a dead core whose prep failed), and never when it stops on its own exit code.
# The runtime card reads the mark to tell the launcher's exit 3 from this script's "prep failed" 3.
set -u
REPO="$(cd "$(dirname "$0")/.." && pwd)"
GR="$REPO/src/agent/graceful-restart.sh"
HOST="$(bash "$REPO/scripts/sutando-config.sh" host-label)"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
fails=0; ok() { echo "ok - $1"; }; fail() { echo "FAIL - $1: $2"; fails=$((fails + 1)); }

mkws() {  # $1 workspace; $2 live|dead core
  mkdir -p "$1/state/cores" "$1/tasks"
  [ "$2" = live ] && touch "$1/state/cores/$HOST.alive"
  printf '{"status":"idle","ts":%s}\n' "$(date +%s)" > "$1/state/core-status.json"
}
# The launcher stub: says whether it inherited the mark, then refuses as the Codex launcher did (exit 3).
STUB="$TMP/start-cli.sh"
printf '#!/bin/bash\necho "launcher ran; mark=${GR_HANDOFF_MARK:-unset}" > "$STUB_OUT"\nexit 3\n' > "$STUB"
chmod +x "$STUB"
run() {  # $1 workspace, $2 sync command, rest: graceful-restart.sh args
  local ws="$1" sync="$2"; shift 2
  STUB_OUT="$ws.launcher" GR_HANDOFF_MARK="$ws.mark" GR_START_CLI="$STUB" GR_WS="$ws" GR_SYNC_CMD="$sync" \
    GR_POLL_S=1 bash "$GR" "$@" > "$ws.out" 2>&1
}

W="$TMP/ready"; mkws "$W" live; run "$W" true; rc=$?
[ "$rc" = 3 ] && grep -q "launcher ran" "$W.launcher" && ok "1 prep READY: the launcher ran and its 3 came back" \
  || fail "1" "rc=$rc $(cat "$W.out")"
grep -Eq '^grp-[0-9]+-[0-9]+ prep-ready$' "$W.mark" 2>/dev/null && ok "2 the mark names this run and its path" \
  || fail "2" "$(cat "$W.mark" 2>&1)"
grep -q "mark=unset" "$W.launcher" && ok "3 the launcher does not inherit the mark" || fail "3" "$(cat "$W.launcher")"

W="$TMP/dead"; mkws "$W" dead; run "$W" false; rc=$?
[ "$rc" = 3 ] && [ ! -f "$W/state/restart-ready.json" ] && ok "4 dead core, prep failed: no READY, launcher's 3" \
  || fail "4" "rc=$rc $(cat "$W.out")"
grep -Eq '^grp-[0-9]+-[0-9]+ agent-dead-abrupt$' "$W.mark" 2>/dev/null && ok "5 the dead-core hand-off is marked too" \
  || fail "5" "$(cat "$W.mark" 2>&1)"

W="$TMP/failed"; mkws "$W" live; run "$W" false; rc=$?
[ "$rc" = 3 ] && [ ! -e "$W.mark" ] && [ ! -e "$W.launcher" ] && ok "6 prep failed on a live core: its own 3, no mark" \
  || fail "6" "rc=$rc $(cat "$W.out")"

W="$TMP/dry"; mkws "$W" live; run "$W" true --dry-run; rc=$?
[ "$rc" = 5 ] && [ ! -e "$W.mark" ] && ok "7 a dry run hands nothing off and writes no mark" || fail "7" "rc=$rc"

W="$TMP/nomark"; mkws "$W" live
STUB_OUT="$W.launcher" GR_START_CLI="$STUB" GR_WS="$W" GR_SYNC_CMD=true GR_POLL_S=1 bash "$GR" > "$W.out" 2>&1; rc=$?
[ "$rc" = 3 ] && grep -q "mark=unset" "$W.launcher" && ok "8 without a mark asked for, nothing changes" || fail "8" "rc=$rc"

W="$TMP/unwritable"; mkws "$W" live
STUB_OUT="$W.launcher" GR_HANDOFF_MARK="$TMP/no/such/dir/mark" GR_START_CLI="$STUB" GR_WS="$W" GR_SYNC_CMD=true \
  GR_POLL_S=1 bash "$GR" > "$W.out" 2>&1; rc=$?
[ "$rc" = 3 ] && grep -q "launcher ran" "$W.launcher" && grep -q "could not write the hand-off mark" "$W.out" \
  && ok "9 a mark that cannot be written is logged and the restart still goes ahead" || fail "9" "rc=$rc $(cat "$W.out")"

echo; [ $fails -eq 0 ] && echo "graceful-restart-handoff-mark: all 9 checks pass" || { echo "graceful-restart-handoff-mark: $fails FAILED"; exit 1; }
