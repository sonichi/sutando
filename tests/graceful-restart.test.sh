#!/bin/bash
# Regression tests for the deterministic graceful-restart flow. Unless a case
# says otherwise, runs are --dry-run: the flow executes, the kill is skipped.
set -u

REPO="$(cd "$(dirname "$0")/.." && pwd)"
GR="$REPO/src/agent/graceful-restart.sh"
HOST="$(bash "$REPO/scripts/sutando-config.sh" host-label)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

fails=0
say() {
  if [ "$1" = ok ]; then
    echo "  ok: $2"
  else
    echo "  FAIL: $2"
    fails=$((fails + 1))
  fi
  return 0
}

mkws() {  # fresh workspace with a live heartbeat + idle status
  local ws="$1"
  mkdir -p "$ws/state/cores" "$ws/tasks"
  touch "$ws/state/cores/$HOST.alive"
  printf '{"status":"idle","ts":%s}\n' "$(date +%s)" > "$ws/state/core-status.json"
}

keep_busy() {  # $1 workspace, $2 file that turns it idle: a live, busy core until killed
  # Renamed into place: a slow run can read a truncated status as "not busy".
  local st
  while kill -0 $$ 2>/dev/null; do
    st=running; [ -f "$2" ] && st=idle
    touch "$1/state/cores/$HOST.alive"
    printf '{"status":"%s","ts":%s}\n' "$st" "$(date +%s)" > "$1/state/.busy.tmp"
    mv "$1/state/.busy.tmp" "$1/state/core-status.json"
    sleep 1
  done
}
wait_for() {  # $1 = condition, up to 60 s; a condition that never holds returns 1
  local _
  for _ in $(seq 1 600); do eval "$1" && return 0; sleep 0.1; done
  return 1
}

echo "0. CONCURRENT double-click → EXACTLY ONE restart decision"
# Asserts the INVARIANT (exactly one decision), not timing. Iterated: one pair
# can pass against the broken script by luck, so a 1-shot check proves nothing.
N_CONC="${GR_TEST_CONC_ITERS:-10}"
doubles=0; deferrals=0; reaped=0; bad_sentinel=0; rc_bad=0
for _i in $(seq 1 "$N_CONC"); do
  # DEAD core (no .alive) is where the double-restart races. A live+idle fixture
  # fails by STARVATION instead and reports "exactly one" against a broken script.
  WS0="$TMP/ws0-$_i"; mkdir -p "$WS0/state/cores" "$WS0/tasks"
  printf '{"status":"idle","ts":%s}\n' "$(date +%s)" > "$WS0/state/core-status.json"
  a_out="$TMP/conc-a-$_i.log"; b_out="$TMP/conc-b-$_i.log"
  ( GR_WS="$WS0" GR_SYNC_CMD="true" GR_POLL_S=0 GR_RETAIN_LOCK_ON_DECISION=1 bash "$GR" --dry-run >"$a_out" 2>&1 ) &
  pa=$!
  ( GR_WS="$WS0" GR_SYNC_CMD="true" GR_POLL_S=0 GR_RETAIN_LOCK_ON_DECISION=1 bash "$GR" --dry-run >"$b_out" 2>&1 ) &
  pb=$!
  ra=0; rb=0
  wait "$pa" || ra=$?
  wait "$pb" || rb=$?
  # Check exit codes too: a peer that CRASHES also fails to restart, so the
  # decision count alone cannot tell a correct deferral from a dead process.
  case "$ra:$rb" in
    5:4|4:5) : ;;
    *) rc_bad=$((${rc_bad:-0} + 1)) ;;
  esac
  d=0
  grep -q "would exec" "$a_out" && d=$((d + 1))
  grep -q "would exec" "$b_out" && d=$((d + 1))
  [ "$d" -ge 2 ] && doubles=$((doubles + 1))
  cat "$a_out" "$b_out" | grep -q "another restart is in progress" && deferrals=$((deferrals + 1))
  cat "$a_out" "$b_out" | grep -q "reaping stale restart lock" && reaped=$((reaped + 1))
  if [ ! -f "$WS0/state/restart-ready.json" ] || \
     ! grep -q '"restart_id":"grp-' "$WS0/state/restart-ready.json" 2>/dev/null; then
    bad_sentinel=$((bad_sentinel + 1))
  fi
done
[ "$doubles" = 0 ] \
  && say ok "exactly one restart decision in all $N_CONC concurrent pairs" \
  || say FAIL "$doubles/$N_CONC pairs BOTH restarted — the serialization race"
[ "$deferrals" = "$N_CONC" ] \
  && say ok "the losing peer deferred with a reason every time" \
  || say FAIL "peer deferred with a reason in only $deferrals/$N_CONC pairs"
[ "$rc_bad" = 0 ] \
  && say ok "winner exited 5 (dry run) and loser exited 4 in every pair" \
  || say FAIL "$rc_bad/$N_CONC pairs had an unexpected exit-code pair (a CRASHED peer is indistinguishable from a deferring one by count alone)"
# A LIVE lock must never be reaped, so an unreadable age fails CLOSED. Age comes
# from the lock dir's own mtime, which mkdir sets atomically with the claim.
[ "$reaped" = 0 ] \
  && say ok "no live lock was reaped in $N_CONC pairs" \
  || say FAIL "$reaped/$N_CONC pairs reaped a LIVE lock (ts-written-after-mkdir race)"
# One run must not be able to delete or overwrite the other's terminal state.
[ "$bad_sentinel" = 0 ] \
  && say ok "surviving sentinel intact + rid-stamped in all $N_CONC pairs" \
  || say FAIL "$bad_sentinel/$N_CONC pairs lost or corrupted the terminal sentinel"

# A dry run reaches the restart decision and exits 5, not 0: the menu-bar app
# maps the status to a notification and every 0 read as "Core restarted".
DRY_OK=5

echo "1. quiet core → prep runs directly → ready sentinel → dry-run restart"
WS1="$TMP/ws1"; mkws "$WS1"
out="$(GR_WS="$WS1" GR_SYNC_CMD="true" GR_POLL_S=1 bash "$GR" --dry-run 2>&1)"; rc=$?
[ "$rc" = "$DRY_OK" ] && say ok "exit $DRY_OK (dry run)" || say FAIL "exit $DRY_OK (got $rc): $out"
echo "$out" | grep -q "DRY-RUN — would exec" && say ok "reached restart" || say FAIL "reached restart: $out"
echo "$out" | grep -q "prep-ready" && say ok "prep-ready reason" || say FAIL "prep-ready reason: $out"
[ -f "$WS1/state/restart-ready.json" ] && say ok "ready sentinel written" || say FAIL "ready sentinel written"
grep -q '"restart_id":"grp-' "$WS1/state/restart-ready.json" 2>/dev/null \
  && say ok "sentinel carries restart_id" || say FAIL "sentinel carries restart_id"
echo "$out" | grep -q "orchestrator-side" && say ok "orchestrator-side prep logged" || say FAIL "orchestrator-side prep logged"

echo "2. busy core (fresh running status) → orchestrator WAITS, proceeds after idle flip"
WS2="$TMP/ws2"; mkws "$WS2"
printf '{"status":"running","step":"x","ts":%s}\n' "$(date +%s)" > "$WS2/state/core-status.json"
( sleep 3; printf '{"status":"idle","ts":%s}\n' "$(date +%s)" > "$WS2/state/core-status.json"
  touch "$WS2/state/cores/$HOST.alive" ) &
flip=$!
start=$(date +%s)
out="$(GR_WS="$WS2" GR_SYNC_CMD="true" GR_POLL_S=1 bash "$GR" --dry-run 2>&1)"; rc=$?
took=$(( $(date +%s) - start ))
wait "$flip" 2>/dev/null
[ "$rc" = "$DRY_OK" ] && say ok "exit $DRY_OK (dry run)" || say FAIL "exit $DRY_OK (got $rc): $out"
[ "$took" -ge 2 ] && say ok "waited for the idle flip (${took}s)" || say FAIL "waited for the idle flip (took ${took}s — gate did not hold)"
echo "$out" | grep -q "prep-ready" && say ok "graceful after wait" || say FAIL "graceful after wait: $out"

echo "3. wedged core (running status with STALE ts) → does NOT wait forever"
WS3="$TMP/ws3"; mkws "$WS3"
printf '{"status":"running","step":"wedged","ts":%s}\n' "$(( $(date +%s) - 100 ))" > "$WS3/state/core-status.json"
start=$(date +%s)
out="$(GR_WS="$WS3" GR_SYNC_CMD="true" GR_POLL_S=1 GR_STATUS_TTL_S=5 bash "$GR" --dry-run 2>&1)"; rc=$?
took=$(( $(date +%s) - start ))
[ "$rc" = "$DRY_OK" ] && say ok "exit $DRY_OK (dry run)" || say FAIL "exit $DRY_OK (got $rc): $out"
[ "$took" -le 10 ] && say ok "proceeded promptly (${took}s)" || say FAIL "proceeded promptly (took ${took}s)"
echo "$out" | grep -q "DRY-RUN — would exec" && say ok "restarted despite wedged status" || say FAIL "restarted despite wedged status: $out"

echo "4. prep FAILURE on a live core → exit 3, NO restart, failed sentinel"
WS4="$TMP/ws4"; mkws "$WS4"
out="$(GR_WS="$WS4" GR_SYNC_CMD="false" GR_POLL_S=1 bash "$GR" --dry-run 2>&1)"; rc=$?
[ "$rc" = 3 ] && say ok "exit 3" || say FAIL "exit 3 (got $rc): $out"
echo "$out" | grep -q "DRY-RUN — would exec" && say FAIL "must NOT restart" || say ok "did not restart"
[ -f "$WS4/state/restart-prep-failed.json" ] && say ok "failed sentinel written" || say FAIL "failed sentinel written"

echo "4a. a sync that pushed but could not finish its pull (exit 4) → the restart goes ahead"
WS4A="$TMP/ws4a"; mkws "$WS4A"
out="$(GR_WS="$WS4A" GR_SYNC_CMD="exit 4" GR_POLL_S=1 bash "$GR" --dry-run 2>&1)"; rc=$?
[ "$rc" = "$DRY_OK" ] && say ok "exit $DRY_OK (dry run)" || say FAIL "exit $DRY_OK (got $rc): $out"
echo "$out" | grep -q "DRY-RUN — would exec" && say ok "restarted despite the incomplete pull" || say FAIL "restarted despite the incomplete pull: $out"
[ -f "$WS4A/state/restart-prep-failed.json" ] && say FAIL "no failed sentinel" || say ok "no failed sentinel"

echo "4b. prep sync FAILURE is diagnosable: nonzero exit vs timeout, with command output"
WS4B="$TMP/ws4b"; mkws "$WS4B"
GR_WS="$WS4B" GR_STEP_TIMEOUT=2 GR_SYNC_CMD="printf 'boom-detail\n' >&2; exit 7" \
  bash "$REPO/src/agent/restart-prep.sh" t4b >/dev/null 2>&1
r4b="$(cat "$WS4B/state/restart-prep-failed.json" 2>/dev/null || echo '')"
case "$r4b" in
  *"exited 7"*)     say ok "fast failure reports its exit status" ;;
  *)                say FAIL "fast failure reports its exit status: $r4b" ;;
esac
case "$r4b" in
  *boom-detail*)    say ok "fast failure preserves command output" ;;
  *)                say FAIL "fast failure preserves command output: $r4b" ;;
esac
case "$r4b" in
  *"timed out"*)    say FAIL "fast failure must NOT claim a timeout: $r4b" ;;
  *)                say ok "fast failure does not claim a timeout" ;;
esac

WS4C="$TMP/ws4c"; mkws "$WS4C"
GR_WS="$WS4C" GR_STEP_TIMEOUT=1 GR_SYNC_CMD="sleep 5" bash "$REPO/src/agent/restart-prep.sh" t4c >/dev/null 2>&1
r4c="$(cat "$WS4C/state/restart-prep-failed.json" 2>/dev/null || echo '')"
case "$r4c" in
  *"timed out after 1s"*) say ok "timeout says so, with the bound" ;;
  *)                      say FAIL "timeout says so, with the bound: $r4c" ;;
esac
case "$r4c" in
  *"exited "*)      say FAIL "timeout must NOT be reported as an ordinary exit: $r4c" ;;
  *)                say ok "timeout is not reported as an ordinary exit" ;;
esac

echo "5. DEAD core (stale .alive) → no wait; restart even if prep fails"
WS5="$TMP/ws5"; mkws "$WS5"
rm -f "$WS5/state/cores/$HOST.alive"
printf '{"status":"running","step":"ghost","ts":%s}\n' "$(date +%s)" > "$WS5/state/core-status.json"
out="$(GR_WS="$WS5" GR_SYNC_CMD="false" GR_POLL_S=1 bash "$GR" --dry-run 2>&1)"; rc=$?
[ "$rc" = "$DRY_OK" ] && say ok "exit $DRY_OK (dry run)" || say FAIL "exit $DRY_OK (got $rc): $out"
echo "$out" | grep -q "agent-dead-abrupt" && say ok "dead-abrupt path" || say FAIL "dead-abrupt path: $out"
echo "$out" | grep -q "DRY-RUN — would exec" && say ok "restarted" || say FAIL "restarted: $out"

echo "6. SPACE-PATH regression: restart-prep.sh from a checkout path with spaces (production argv path)"
SP="$TMP/repo with space"
mkdir -p "$SP/src/agent" "$SP/scripts"
cp "$REPO/src/agent/restart-prep.sh" "$SP/src/agent/"
printf '#!/bin/bash\ntouch "%s/sync-ran.marker"\n' "$TMP" > "$SP/scripts/sync-workspace.sh"
WS6="$TMP/ws6"; mkdir -p "$WS6/state" "$WS6/tasks"
out="$(GR_WS="$WS6" bash "$SP/src/agent/restart-prep.sh" test-space-rid 2>&1)"; rc=$?
[ "$rc" = 0 ] && say ok "prep exit 0 from spaced path" || say FAIL "prep exit 0 from spaced path (got $rc): $out"
[ -f "$TMP/sync-ran.marker" ] && say ok "spaced-path sync script actually ran" || say FAIL "spaced-path sync script actually ran"
grep -q '"restart_id":"test-space-rid"' "$WS6/state/restart-ready.json" 2>/dev/null \
  && say ok "ready sentinel from spaced path" || say FAIL "ready sentinel from spaced path"

echo "7. GR_SYNC_CMD seam is argv-safe for space-containing paths"
SPD="$TMP/dir with space"
mkdir -p "$SPD"
printf '#!/bin/bash\nexit 0\n' > "$SPD/ok.sh"
WS7="$TMP/ws7"; mkdir -p "$WS7/state" "$WS7/tasks"
out="$(GR_WS="$WS7" GR_SYNC_CMD="bash '$SPD/ok.sh'" bash "$REPO/src/agent/restart-prep.sh" seam-rid 2>&1)"; rc=$?
[ "$rc" = 0 ] && say ok "seam exit 0 with spaced path" || say FAIL "seam exit 0 with spaced path (got $rc): $out"
grep -q '"restart_id":"seam-rid"' "$WS7/state/restart-ready.json" 2>/dev/null \
  && say ok "seam ready sentinel" || say FAIL "seam ready sentinel"

echo "7b. a TERM-IGNORING sync is still bounded, and reports a timeout"
# TERM alone never reaps this child; without the KILL escalation the bound is
# advertised only and prep reports an on-time success after the full runtime.
WS7B="$TMP/ws7b"; mkdir -p "$WS7B/state" "$WS7B/tasks"
t0=$(date +%s)
GR_WS="$WS7B" GR_STEP_TIMEOUT=1 GR_KILL_GRACE_S=2 \
  GR_SYNC_CMD='trap "" TERM; sleep 30' \
  bash "$REPO/src/agent/restart-prep.sh" termignore-rid >/dev/null 2>&1; rc=$?
elapsed=$(( $(date +%s) - t0 ))
[ "$elapsed" -le 8 ] \
  && say ok "TERM-ignoring sync bounded in ${elapsed}s (bound 1 + grace 2)" \
  || say FAIL "TERM-ignoring sync ran ${elapsed}s — the bound is advertised, not enforced"
[ "$rc" != 0 ] && say ok "prep reports failure (exit $rc), not an on-time success" \
  || say FAIL "prep exited 0 after ignoring its own timeout"
[ ! -f "$WS7B/state/restart-ready.json" ] \
  && say ok "no ready sentinel written for a timed-out sync" \
  || say FAIL "ready sentinel written despite the sync never completing"
grep -q 'timed out after' "$WS7B/state/restart-prep-failed.json" 2>/dev/null \
  && say ok "failed sentinel names the timeout" \
  || say FAIL "failed sentinel missing or does not name the timeout"

echo "7c. a timed-out sync's DESCENDANTS are reaped, not just the direct child"
# A pid-only kill leaves the grandchild running, so prep reports "timed out" and the
# restart proceeds while that process is still writing to the workspace.
WS7C="$TMP/ws7c"; mkdir -p "$WS7C/state" "$WS7C/tasks"
GR_WS="$WS7C" GR_STEP_TIMEOUT=1 GR_KILL_GRACE_S=2 \
  GR_SYNC_CMD='trap "" TERM; sleep 41 & echo $! >"'"$WS7C"'/gchild.pid"; wait' \
  bash "$REPO/src/agent/restart-prep.sh" pgroup-rid >/dev/null 2>&1
gpid="$(cat "$WS7C/gchild.pid" 2>/dev/null)"
# Fixture control: with no grandchild the survival check below passes vacuously.
[ -n "$gpid" ] && say ok "fixture spawned a grandchild (pid $gpid)" \
  || say FAIL "no grandchild pid recorded — fixture is unrepresentative, not passing"
sleep 1
if [ -n "$gpid" ] && kill -0 "$gpid" 2>/dev/null; then
  kill -KILL "$gpid" 2>/dev/null
  say FAIL "grandchild $gpid SURVIVED — signals went to the pid, not the process group"
else
  say ok "grandchild reaped with its process group"
fi

echo

# --- GNU-style `stat -f` must not break alive_age() ------------------------------------

# GNU `stat -f` is --file-system: it dumps and EXITS 0, so selecting on exit
# status never reaches `stat -c` and every core reads DEAD.
echo "8. GNU-style stat -f: a FRESH .alive must still read fresh (not DEAD)"
WS7="$TMP/ws7"; mkws "$WS7"                       # mkws touches a live .alive
printf '{"status":"running","step":"busy","ts":%s}\n' "$(date +%s)" > "$WS7/state/core-status.json"
FAKEBIN="$TMP/fakebin7"; mkdir -p "$FAKEBIN"
cat > "$FAKEBIN/stat" <<'STATEOF'
#!/bin/bash
# Mimic GNU coreutils: -f is --file-system (multi-line dump, exit 0); -c is format.
if [ "${1:-}" = "-f" ]; then
  printf '  File: "%s"\n    ID: 0 Namelen: 255 Type: apfs\n' "${3:-${2:-}}"
  exit 0
fi
if [ "${1:-}" = "-c" ]; then
  # Return the REAL mtime without hardcoding either syntax: the host's own stat
  # may be GNU or BSD, so a hardcoded flag yields nothing on the other.
  _f="${3:-}"
  for _real in "-c %Y" "-f %m"; do
    _o="$(/usr/bin/stat $_real "$_f" 2>/dev/null || true)"
    case "$_o" in ""|*[!0-9]*) ;; *) printf "%s\n" "$_o"; exit 0 ;; esac
  done
  exit 1
fi
exec /usr/bin/stat "$@"
STATEOF
chmod +x "$FAKEBIN/stat"
out="$(PATH="$FAKEBIN:$PATH" GR_WS="$WS7" GR_SYNC_CMD="true" GR_POLL_S=1 GR_STATUS_TTL_S=30 \
       GR_BUSY_MAX_S=3 bash "$GR" --dry-run 2>&1)"; rc=$?
# Load-bearing: a seconds-old heartbeat must not read as dead. Only output-shape
# selection passes; BSD-only and digit-guard-only both fail here.
echo "$out" | grep -q "core is DEAD" \
  && say FAIL "fresh .alive must NOT read as DEAD under GNU-shaped stat: $out" \
  || say ok "fresh .alive still reads fresh under GNU-shaped stat"
echo "$out" | grep -qiE 'integer expression|unbound variable|File:' \
  && say FAIL "no arithmetic/unbound diagnostic leaked: $out" \
  || say ok "no arithmetic/unbound diagnostic"
[ "$rc" = "$DRY_OK" ] && say ok "exit $DRY_OK under GNU-style stat" || say FAIL "exit $DRY_OK under GNU-style stat (got $rc): $out"

echo "9. A LIVE holder waiting longer than LOCK_STALE_S must NOT be reaped"
# The lock is aged by hand once the holder is in the gate; only the holder's own
# renewal can make it fresh again, so machine speed decides nothing here.
WS9="$TMP/ws9"; mkws "$WS9"; LOCK9="$WS9/state/locks/graceful-restart.lock"
printf '{"status":"running","ts":%s}\n' "$(date +%s)" > "$WS9/state/core-status.json"
keep_busy "$WS9" "$TMP/ws9_never" >/dev/null 2>&1 &
keeper=$!
GR_WS="$WS9" GR_SYNC_CMD="true" GR_POLL_S=1 GR_LOCK_STALE_S=300 bash "$GR" --dry-run >"$TMP/ws9_holder.out" 2>&1 &
holder=$!
if ! wait_for 'grep -q "quiet gate" "$TMP/ws9_holder.out"'; then
  say FAIL "case 9 SETUP: the holder never reached the gate (not a concurrency bug)"
fi
rid_9="$(cat "$LOCK9/rid" 2>/dev/null)"
touch -t 202001010000 "$LOCK9"
wait_for '[ -n "$(find "$LOCK9" -maxdepth 0 -mmin -4)" ]' \
  && say ok "the waiting holder renewed a lock older than LOCK_STALE_S" || say FAIL "the waiting holder never renewed its lock"
GR_WS="$WS9" GR_SYNC_CMD="true" GR_POLL_S=1 GR_LOCK_STALE_S=300 bash "$GR" --dry-run >"$TMP/ws9_peer.out" 2>&1 &
peer=$!
# A peer that wrongly took the lock waits in the gate for good, so end it there.
wait_for '! kill -0 "$peer" 2>/dev/null || grep -q "quiet gate" "$TMP/ws9_peer.out"'
kill "$peer" 2>/dev/null || true
b_rc=0; wait "$peer" 2>/dev/null || b_rc=$?
b_out="$(cat "$TMP/ws9_peer.out")"
if [ "$b_rc" = 4 ] && printf '%s' "$b_out" | grep -q 'deferring' && [ "$(cat "$LOCK9/rid" 2>/dev/null)" = "$rid_9" ] && kill -0 "$holder" 2>/dev/null; then
  say ok "live holder waiting past LOCK_STALE_S was NOT reaped (peer deferred, rc=4)"
else
  say FAIL "peer did not defer to a live holder (rc=$b_rc): $(printf '%s' "$b_out" | tail -1) | holder: $(tail -1 "$TMP/ws9_holder.out")"
fi
kill "$holder" "$keeper" 2>/dev/null || true
wait "$holder" "$keeper" 2>/dev/null || true

echo "10. A holder that LOSES its lease must defer, not restart alongside the reaper"
# A is held at its own pause between polls and its lock aged, B reaps and acquires,
# A resumes. Exactly one may decide.
WS10="$TMP/ws10"; mkws "$WS10"; LOCK10="$WS10/state/locks/graceful-restart.lock"
printf '{"status":"running","ts":%s}\n' "$(date +%s)" > "$WS10/state/core-status.json"
keep_busy "$WS10" "$TMP/ws10_goidle" >/dev/null 2>&1 &
keeper10=$!
# Not SIGSTOP: that can freeze A while a helper takes the kernel lock for it, and then
# B can never get in. A's 1 s poll sleep is always outside the guarded step.
mkdir -p "$TMP/bin10"
printf '#!/bin/bash\n[ "$1" = 1 ] || exec /bin/sleep "$@"\ntouch "%s/ws10_held"\nwhile [ ! -e "%s/ws10_go" ]; do /bin/sleep 0.05; done\nexec /bin/sleep "$@"\n' "$TMP" "$TMP" > "$TMP/bin10/sleep"
chmod +x "$TMP/bin10/sleep"
PATH="$TMP/bin10:$PATH" GR_WS="$WS10" GR_SYNC_CMD="true" GR_POLL_S=1 GR_LOCK_STALE_S=300 bash "$GR" --dry-run >"$TMP/ws10_A.out" 2>&1 &
A=$!
B=""   # set -u: the setup-failure path still reaches `wait "$B"`
# Every step waits for its effect: a step that never happened must not read as
# a concurrent restart.
if ! wait_for '[ -e "$TMP/ws10_held" ]'; then
  say FAIL "case 10 SETUP: A never reached the gate — scenario not exercised (not a concurrency bug)"
else
  rid_A="$(cat "$LOCK10/rid" 2>/dev/null)"
  touch -t 202001010000 "$LOCK10"
  GR_WS="$WS10" GR_SYNC_CMD="true" GR_POLL_S=1 GR_LOCK_STALE_S=300 bash "$GR" --dry-run >"$TMP/ws10_B.out" 2>&1 &
  B=$!
  wait_for 'grep -q "quiet gate" "$TMP/ws10_B.out"' && [ "$(cat "$LOCK10/rid" 2>/dev/null)" != "$rid_A" ] \
    || say FAIL "case 10 SETUP: B never took the lease from A — scenario not exercised (not a concurrency bug)"
fi
touch "$TMP/ws10_go"         # A resumes holding a lease it no longer owns
touch "$TMP/ws10_goidle"     # release both from the busy gate
ra10=0; rb10=0; wait "$A" 2>/dev/null || ra10=$?; wait "$B" 2>/dev/null || rb10=$?
kill "$keeper10" 2>/dev/null || true; wait "$keeper10" 2>/dev/null || true
decisions=$(cat "$TMP/ws10_A.out" "$TMP/ws10_B.out" 2>/dev/null | grep -c "would exec" || true)
if [ "$decisions" = 1 ]; then
  say ok "exactly ONE restart decision after a lease loss (the resumed holder deferred)"
  # A crashed holder also decides nothing, so its exit code and reason are checked too.
  [ "$ra10:$rb10" = "4:$DRY_OK" ] && grep -q "lost the restart lease" "$TMP/ws10_A.out" && grep -q "would exec" "$TMP/ws10_B.out" \
    && say ok "the resumed holder exited 4 for the lost lease; the reaper made the decision" \
    || say FAIL "case 10: A rc=$ra10, B rc=$rb10: $(tail -1 "$TMP/ws10_A.out")"
else
  say FAIL "$decisions restart decisions after a lease loss — concurrent destructive restart: $(grep -h 'would exec\|lost the restart lease' "$TMP/ws10_A.out" "$TMP/ws10_B.out" 2>/dev/null | tr '\n' ' ' | cut -c1-160)"
fi

echo "11. lost-lease holder → exit 4 (NOT 1), and the foreign lock is PRESERVED"
# cleanup_lock's own status must not become the script's: on lease-loss the lock
# is not ours, so a bare `own_lock && rm -rf` turns a documented exit 4 into 1.
WS11="$TMP/ws11"; mkws "$WS11"
printf '{"status":"running","step":"busy","ts":%s}\n' "$(date +%s)" > "$WS11/state/core-status.json"
( GR_WS="$WS11" GR_SYNC_CMD="true" GR_POLL_S=1 bash "$GR" --dry-run > "$TMP/ws11.out" 2>&1; echo $? > "$TMP/ws11.rc" ) &
gr11=$!
LOCK11="$WS11/state/locks/graceful-restart.lock"
for _ in $(seq 1 60); do [ -f "$LOCK11/rid" ] && break; sleep 0.2; done
echo "some-other-holder" > "$LOCK11/rid"        # reaper took the lease out from under us
wait "$gr11" 2>/dev/null || true
rc11="$(cat "$TMP/ws11.rc" 2>/dev/null || echo missing)"
[ "$rc11" = 4 ] && say ok "lease-loss exits 4" \
  || say FAIL "lease-loss exits 4 (got $rc11) — the EXIT trap replaced the explicit status"
grep -q "lost the restart lease" "$TMP/ws11.out" \
  && say ok "lease-loss logged its reason" || say FAIL "lease-loss logged its reason: $(cat "$TMP/ws11.out" | tr '\n' ' ' | cut -c1-160)"
[ -d "$LOCK11" ] && say ok "the foreign lock is left alone" \
  || say FAIL "the foreign lock was deleted — a run that lost the lease must not free the new holder's lock"

echo "12. direct TERM → exit 143 (NOT 1), while still removing our OWN lock"
# Two failures meet here: set -e aborts the TERM trap before `exit 143`, and the
# re-fired EXIT trap runs cleanup_lock again and overrides 143 with 1.
WS12="$TMP/ws12"; mkws "$WS12"
printf '{"status":"running","step":"busy","ts":%s}\n' "$(date +%s)" > "$WS12/state/core-status.json"
( GR_WS="$WS12" GR_SYNC_CMD="true" GR_POLL_S=1 bash "$GR" --dry-run > "$TMP/ws12.out" 2>&1; echo $? > "$TMP/ws12.rc" ) &
gr12=$!
LOCK12="$WS12/state/locks/graceful-restart.lock"
for _ in $(seq 1 60); do [ -f "$LOCK12/rid" ] && break; sleep 0.2; done
# TERM the script itself, not the subshell wrapper.
gr12_pid="$(pgrep -P "$gr12" -f "graceful-restart.sh" | head -1)"
[ -n "$gr12_pid" ] && kill -TERM "$gr12_pid" 2>/dev/null
wait "$gr12" 2>/dev/null || true
rc12="$(cat "$TMP/ws12.rc" 2>/dev/null || echo missing)"
[ "$rc12" = 143 ] && say ok "TERM exits 143" \
  || say FAIL "TERM exits 143 (got $rc12) — set -e aborted the trap, or the re-fired EXIT trap overrode it"
[ ! -d "$LOCK12" ] && say ok "our own lock is released on TERM" \
  || say FAIL "our own lock survived TERM — cleanup must not be skipped to make the exit code right"

echo "13. a normal --dry-run must NOT self-block the next real run"
# Verify-then-fire is the natural operator sequence, so a dry-run that keeps the
# lock blocks the real run. The concurrency model opts into retention explicitly.
WS13="$TMP/ws13"; mkws "$WS13"
out13a="$(GR_WS="$WS13" GR_SYNC_CMD="true" GR_POLL_S=1 bash "$GR" --dry-run 2>&1 || true)"
echo "$out13a" | grep -q "DRY-RUN — would exec" || say FAIL "dry-run did not reach a restart decision: $out13a"
LOCK13="$WS13/state/locks/graceful-restart.lock"
[ ! -d "$LOCK13" ] && say ok "a decided dry-run released its own lock" \
  || say FAIL "dry-run retained the lock — the next real run self-blocks for LOCK_STALE_S"

# The load-bearing assertion: the FOLLOWING run must not defer.
out13b="$(GR_WS="$WS13" GR_SYNC_CMD="true" GR_POLL_S=1 bash "$GR" --dry-run 2>&1)"; rc13b=$?
[ "$rc13b" = "$DRY_OK" ] && say ok "the run immediately after a dry-run proceeds (rc $DRY_OK)" \
  || say FAIL "the run after a dry-run exited $rc13b (4 = self-deferred on its own stale lock)"
echo "$out13b" | grep -q "another restart is in progress" \
  && say FAIL "the following run deferred to its own predecessor's lock" \
  || say ok "no self-deferral in the following run"

# ...and the retain mode still works, or the concurrency case above is hollow.
WS13c="$TMP/ws13c"; mkws "$WS13c"
GR_WS="$WS13c" GR_SYNC_CMD="true" GR_POLL_S=1 GR_RETAIN_LOCK_ON_DECISION=1 bash "$GR" --dry-run >/dev/null 2>&1 || true
[ -d "$WS13c/state/locks/graceful-restart.lock" ] \
  && say ok "GR_RETAIN_LOCK_ON_DECISION=1 still retains (models production exec)" \
  || say FAIL "retain mode did not retain — the concurrency test no longer models production"

echo "14. trailing args are forwarded into the exec argv (menu-bar --visible)"
# Reads the argv back rather than asserting the flag was "passed". The negative
# control matters: a script that hardcoded --visible would pass without it.
WS14x="$TMP/ws13"; mkws "$WS14x"
out14="$(GR_WS="$WS14x" GR_SYNC_CMD="true" GR_POLL_S=1 bash "$GR" --dry-run -- --visible 2>&1 || true)"
echo "$out14" | grep -q "would exec 'start-cli.sh --restart --visible'" \
  && say ok "--visible forwarded through to the exec argv" \
  || say FAIL "--visible was NOT forwarded: $(echo "$out14" | grep 'would exec' | cut -c1-160)"

WS15b="$TMP/ws13b"; mkws "$WS15b"
out14b="$(GR_WS="$WS15b" GR_SYNC_CMD="true" GR_POLL_S=1 bash "$GR" --dry-run 2>&1 || true)"
echo "$out14b" | grep -q "would exec 'start-cli.sh --restart'" \
  && say ok "no trailing args → bare --restart (negative control)" \
  || say FAIL "bare invocation did not produce a bare --restart argv: $(echo "$out14b" | grep 'would exec' | cut -c1-160)"

echo "14b. a dry run must NOT exit 0 — the caller cannot tell it from a real restart"
# The menu-bar app maps the status to a user-facing notification, and every
# exit 0 read as "Core restarted". A rehearsal killed nothing, so it needs
# its own code. Real-restart control below keeps this from passing vacuously.
WS14c="$TMP/ws14c"; mkws "$WS14c"
GR_WS="$WS14c" GR_SYNC_CMD="true" GR_POLL_S=1 bash "$GR" --dry-run -- --visible >/dev/null 2>&1
rc14c=$?
[ "$rc14c" = 5 ] \
  && say ok "dry run exits 5 (nothing killed or restarted)" \
  || say FAIL "dry run exited $rc14c, want 5 — a caller cannot distinguish it from a real restart"

WS14d="$TMP/ws14d"; mkws "$WS14d"
stub14d="$TMP/stub-start-cli-14d.sh"
printf '#!/bin/bash\nexit 0\n' > "$stub14d"; chmod +x "$stub14d"
GR_WS="$WS14d" GR_SYNC_CMD="true" GR_POLL_S=1 GR_START_CLI="$stub14d" bash "$GR" -- --visible >/dev/null 2>&1
rc14d=$?
[ "$rc14d" = 0 ] \
  && say ok "a REAL restart still exits 0 (control: 5 is not simply the new always)" \
  || say FAIL "real restart exited $rc14d, want 0"

echo "15. the REAL exec argv forwards the flag (not just the dry-run echo)"
# Case 14 reads the dry-run log, and dry-run returns BEFORE the exec, so it
# cannot see the production argv. This stubs GR_START_CLI and asserts that.
WS15="$TMP/ws15"; mkws "$WS15"
stub15="$TMP/stub-start-cli.sh"
cat > "$stub15" <<'STUB'
#!/bin/bash
printf '%s\n' "$@" > "$STUB_ARGV_OUT"
STUB
chmod +x "$stub15"
STUB_ARGV_OUT="$TMP/ws15.argv" GR_START_CLI="$stub15" GR_WS="$WS15" GR_SYNC_CMD="true" \
  GR_POLL_S=1 bash "$GR" -- --visible > "$TMP/ws15.out" 2>&1 || true
argv15="$(tr '\n' ' ' < "$TMP/ws15.argv" 2>/dev/null || echo MISSING)"
case "$argv15" in
  *"--restart"*"--visible"*) say ok "real exec argv carried --restart --visible ($argv15)" ;;
  *)                         say FAIL "real exec argv lost the flag: '$argv15'" ;;
esac

WS15b="$TMP/ws15b"; mkws "$WS15b"
STUB_ARGV_OUT="$TMP/ws15b.argv" GR_START_CLI="$stub15" GR_WS="$WS15b" GR_SYNC_CMD="true" \
  GR_POLL_S=1 bash "$GR" > "$TMP/ws15b.out" 2>&1 || true
argv15b="$(tr -d '\n' < "$TMP/ws15b.argv" 2>/dev/null || echo MISSING)"
[ "$argv15b" = "--restart" ] && say ok "bare invocation execs exactly --restart (negative control)" \
  || say FAIL "bare invocation argv was '$argv15b', expected exactly '--restart'"

echo "16. TERM during the wait must produce ZERO restart decisions (nudge->force = exactly one)"
# The nudge points at Force Restart while a waiter is still in the gate: if TERM
# leaves it able to reach the exec, force and waiter both restart the core.
WS16="$TMP/ws16"; mkws "$WS16"
printf '{"status":"running","step":"busy","ts":%s}\n' "$(date +%s)" > "$WS16/state/core-status.json"
stub16="$TMP/stub16.sh"
cat > "$stub16" <<'STUB'
#!/bin/bash
printf '%s\n' "$@" >> "$STUB_ARGV_OUT"
STUB
chmod +x "$stub16"
: > "$TMP/ws16.argv"
( STUB_ARGV_OUT="$TMP/ws16.argv" GR_START_CLI="$stub16" GR_WS="$WS16" GR_SYNC_CMD="true" \
    GR_POLL_S=1 bash "$GR" -- --visible > "$TMP/ws16.out" 2>&1; echo $? > "$TMP/ws16.rc" ) &
w16=$!
LOCK16="$WS16/state/locks/graceful-restart.lock"
for _ in $(seq 1 60); do [ -f "$LOCK16/rid" ] && break; sleep 0.2; done
gr16="$(pgrep -P "$w16" -f "graceful-restart.sh" | head -1)"
[ -n "$gr16" ] && kill -TERM "$gr16" 2>/dev/null
# Simulate the force making the core un-busy, which is what used to let the
# surviving waiter proceed.
mv "$WS16/state/core-status.json" "$WS16/state/core-status.json.aside" 2>/dev/null
wait "$w16" 2>/dev/null || true
sleep 1
# Count via wc, not `grep -c || echo 0`: grep -c on an empty file prints 0 AND
# exits 1, so the fallback also fires and the value becomes "0\n0".
decisions16=$(grep -- "--restart" "$TMP/ws16.argv" 2>/dev/null | wc -l | tr -d ' ')
[ "$decisions16" = 0 ] \
  && say ok "TERM'd waiter reached NO exec (0 restart decisions), so force+waiter cannot double" \
  || say FAIL "$decisions16 restart decision(s) survived TERM — force + waiter would restart twice"
[ ! -d "$LOCK16" ] && say ok "TERM'd waiter released the lock, so the forced replacement won't defer" \
  || say FAIL "lock survived TERM — a forced restart would hit exit 4"
echo "17. an EMPTY core-status.json is the truncate WINDOW, not idle — re-read, do not kill through it"
# Every writer is a `>` truncate-then-write, so a poll can land between the two.
# Modelled deterministically: empty now, "running" well inside the re-read budget.
# Write well inside the 5x50ms re-read budget. A loaded runner can stretch
# either side, so keep the margin visible and overridable rather than implicit.
GR_T17_WRITE_DELAY="${GR_T17_WRITE_DELAY:-0.10}"
WS17="$TMP/ws17"; mkws "$WS17"
: > "$WS17/state/core-status.json"          # the window: readable, empty
( for _ in $(seq 1 40); do touch "$WS17/state/cores/$HOST.alive"; sleep 0.5; done ) &
keeper17=$!
( sleep "$GR_T17_WRITE_DELAY"
  printf '{"status":"running","ts":%s}\n' "$(date +%s)" > "$WS17/state/core-status.json" ) &
writer17=$!
( GR_WS="$WS17" GR_SYNC_CMD="true" GR_POLL_S=1 GR_STATUS_REREADS=5 bash "$GR" --dry-run \
    > "$TMP/ws17.out" 2>&1 ) &
gr17=$!
wait "$writer17" 2>/dev/null
sleep 3
if kill -0 "$gr17" 2>/dev/null; then
  say ok "the gate re-read the window and stayed in the busy wait"
else
  say FAIL "the gate decided through the truncate window: $(grep -h 'would exec' "$TMP/ws17.out" | head -1)"
fi
printf '{"status":"idle","ts":%s}\n' "$(date +%s)" > "$WS17/state/core-status.json"
# Bounded, not `wait`: a gate that never returns must fail AS case 17, not as an
# anonymous job timeout — the attribution defect case 10 exists to prevent.
gr17_done=0
for _ in $(seq 1 60); do
  kill -0 "$gr17" 2>/dev/null || { gr17_done=1; break; }
  sleep 0.5
done
if [ "$gr17_done" = 0 ]; then
  kill -9 "$gr17" 2>/dev/null || true
  say FAIL "case 17: the gate never returned within 30s of a readable idle status — hung, not merely slow"
fi
wait "$gr17" 2>/dev/null
kill "$keeper17" 2>/dev/null || true; wait "$keeper17" 2>/dev/null || true
grep -q "would exec" "$TMP/ws17.out" \
  && say ok "and it proceeded once the core reported idle" \
  || say FAIL "the gate never proceeded on a readable idle status — over-corrected into a hang"

echo "18. an ABSENT core-status.json still reads as not-busy (no regression)"
WS18="$TMP/ws18"; mkws "$WS18"
rm -f "$WS18/state/core-status.json"
touch "$WS18/state/cores/$HOST.alive"
( for _ in $(seq 1 20); do touch "$WS18/state/cores/$HOST.alive"; sleep 0.5; done ) &
k18=$!
GR_WS="$WS18" GR_SYNC_CMD="true" GR_POLL_S=1 bash "$GR" --dry-run > "$TMP/ws18.out" 2>&1 || true
kill "$k18" 2>/dev/null || true; wait "$k18" 2>/dev/null || true
grep -q "would exec" "$TMP/ws18.out" \
  && say ok "absent status = nothing running = proceed" \
  || say FAIL "absent status now blocks the restart — the empty-read fix over-reached"

echo "19. the phase stream is PERSISTED to logs/graceful-restart.log (the app pipes stdout only into itself)"
WS19="$TMP/ws19"; mkws "$WS19"
out="$(GR_WS="$WS19" GR_SYNC_CMD="true" GR_POLL_S=1 bash "$GR" --dry-run 2>&1)"
rid="$(printf '%s\n' "$out" | sed -n 's/^graceful-restart\[\(grp-[0-9]*-[0-9]*\)\].*/\1/p' | head -1)"
LOG19="$WS19/logs/graceful-restart.log"
[ -f "$LOG19" ] \
  && say ok "log file created under the workspace" \
  || say FAIL "no $LOG19 — the stream still lives only in the caller's pipe"
[ -n "$rid" ] && grep -q "graceful-restart\[$rid\]: DRY-RUN — would exec" "$LOG19" 2>/dev/null \
  && say ok "the decision line landed on disk, scoped to this run's RID ($rid)" \
  || say FAIL "decision line for rid='$rid' missing from the log"
grep -Eq '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z graceful-restart\[' "$LOG19" 2>/dev/null \
  && say ok "persisted lines are UTC-timestamped" \
  || say FAIL "persisted lines carry no timestamp"
# stdout is a contract with main.swift's phase matcher: no timestamp may leak into it.
if printf '%s\n' "$out" | grep -q '^graceful-restart\[' && ! printf '%s\n' "$out" | grep -q '^[0-9]\{4\}-[0-9]\{2\}-'; then
  say ok "stdout shape unchanged (no timestamp prefix in the app's phase stream)"
else
  say FAIL "stdout shape changed — main.swift's restartPhaseMessage matcher may break"
fi
n_out="$(printf '%s\n' "$out" | grep -c '^graceful-restart\[')"
n_log="$(grep -c "graceful-restart\[$rid\]" "$LOG19" 2>/dev/null || echo 0)"
[ "$n_out" -gt 0 ] && [ "$n_out" = "$n_log" ] \
  && say ok "every stdout phase line ($n_out) has a disk twin" \
  || say FAIL "stdout has $n_out phase lines, disk has $n_log — one side is missing a line"
GR_WS="$WS19" GR_SYNC_CMD="true" GR_POLL_S=1 bash "$GR" --dry-run >/dev/null 2>&1
grep -q "graceful-restart\[$rid\]" "$LOG19" \
  && say ok "a later run APPENDS — the earlier run's trace survives" \
  || say FAIL "the second run truncated the first run's trace"
echo "20. a LIVE core is handed a drain TASK before the gate; it is retired before the exec"
# Owner rule 2026-09-03: "a busy core may never read the task" justifies the .alive
# fallback, not skipping the task. A real run (stub launcher) so the write is visible.
WS20="$TMP/ws20"; mkws "$WS20"
printf '{"status":"running","step":"x","ts":%s}\n' "$(date +%s)" > "$WS20/state/core-status.json"
stub20="$TMP/stub20-start-cli.sh"
cat > "$stub20" <<'STUB'
#!/bin/bash
printf '%s\n' "$@" > "$STUB_ARGV_OUT"
STUB
chmod +x "$stub20"
# A fake core: stays busy until the drain task appears, keeps a copy, then goes idle.
( for _ in $(seq 1 40); do
    f="$(ls "$WS20"/tasks/task-restart-prep-*.txt 2>/dev/null | head -1)"
    if [ -n "$f" ]; then
      cp "$f" "$TMP/ws20.task"
      # The core-side half of the contract: answer the drain task in results/.
      mkdir -p "$WS20/results"
      printf 'nothing in flight (test)\n' > "$WS20/results/$(basename "$f")"
      break
    fi
    touch "$WS20/state/cores/$HOST.alive"; sleep 0.5
  done
  printf '{"status":"idle","ts":%s}\n' "$(date +%s)" > "$WS20/state/core-status.json" ) &
core20=$!
STUB_ARGV_OUT="$TMP/ws20.argv" GR_START_CLI="$stub20" GR_WS="$WS20" GR_SYNC_CMD="true" \
  GR_POLL_S=1 bash "$GR" > "$TMP/ws20.out" 2>&1 || true
wait "$core20" 2>/dev/null
rid20="$(sed -n 's/^graceful-restart\[\(grp-[0-9]*-[0-9]*\)\].*/\1/p' "$TMP/ws20.out" | head -1)"
[ -s "$TMP/ws20.task" ] \
  && say ok "the core received a drain task while the gate was waiting" \
  || say FAIL "no drain task reached the core (gate waited on status alone)"
grep -q "^id: task-restart-prep-$rid20$" "$TMP/ws20.task" 2>/dev/null \
  && say ok "task id is scoped to this run's RID ($rid20)" \
  || say FAIL "task id not scoped to $rid20: $(head -1 "$TMP/ws20.task" 2>/dev/null)"
grep -q "^priority: urgent$" "$TMP/ws20.task" 2>/dev/null && grep -q "^access_tier: owner$" "$TMP/ws20.task" 2>/dev/null \
  && say ok "urgent + owner-tier, so the queue serves it first with full capability" \
  || say FAIL "task headers wrong: $(grep -E '^(priority|access_tier):' "$TMP/ws20.task" 2>/dev/null | tr '\n' ' ')"
grep -q "^task: RESTART_PREP: $rid20" "$TMP/ws20.task" 2>/dev/null && grep -q "task:.*core-status.sh idle" "$TMP/ws20.task" \
  && say ok "the body tells the core the one action that opens the gate (status idle)" \
  || say FAIL "task body does not carry the RESTART_PREP contract"
grep -q "restart" "$TMP/ws20.argv" 2>/dev/null \
  && say ok "and the restart proceeded once the core went idle" \
  || say FAIL "the launcher stub was never exec'd"
[ -f "$WS20/tasks/archive/task-restart-prep-$rid20.txt" ] && [ ! -f "$WS20/tasks/task-restart-prep-$rid20.txt" ] \
  && say ok "the drain task was retired to tasks/archive/ before the exec (no orphan for the next boot)" \
  || say FAIL "drain task not retired: live=$(ls "$WS20"/tasks/task-restart-prep-* 2>/dev/null) archive=$(ls "$WS20"/tasks/archive/ 2>/dev/null)"
[ -f "$WS20/results/archive/$(date +%Y-%m)/task-restart-prep-$rid20.txt" ] && [ ! -f "$WS20/results/task-restart-prep-$rid20.txt" ] \
  && grep -q "drain result: nothing in flight (test)" "$TMP/ws20.out" \
  && say ok "the core's drain RESULT is logged and archived with the task (no bridge would ever collect it)" \
  || say FAIL "drain result stranded: live=$(ls "$WS20"/results/task-restart-prep-* 2>/dev/null) archive=$(ls -R "$WS20"/results/archive/ 2>/dev/null) logged=$(grep -c 'drain result:' "$TMP/ws20.out")"

WS20b="$TMP/ws20b"; mkws "$WS20b"; rm -f "$WS20b/state/cores/$HOST.alive"   # DEAD core
STUB_ARGV_OUT="$TMP/ws20b.argv" GR_START_CLI="$stub20" GR_WS="$WS20b" GR_SYNC_CMD="true" \
  GR_POLL_S=1 bash "$GR" > "$TMP/ws20b.out" 2>&1 || true
[ -z "$(ls "$WS20b"/tasks/task-restart-prep-* "$WS20b"/tasks/archive/task-restart-prep-* 2>/dev/null)" ] \
  && say ok "CONTROL: a DEAD core gets no drain task (nobody would read it)" \
  || say FAIL "a drain task was written for a dead core"

WS20c="$TMP/ws20c"; mkws "$WS20c"
out20c="$(GR_WS="$WS20c" GR_SYNC_CMD="true" GR_POLL_S=1 bash "$GR" --dry-run 2>&1)"
[ -z "$(ls "$WS20c"/tasks/task-restart-prep-* 2>/dev/null)" ] && echo "$out20c" | grep -q "would write the drain task" \
  && say ok "CONTROL: a dry run names the task it would write and writes nothing (a rehearsal must not drain a live core)" \
  || say FAIL "dry run wrote a task or did not say so"

WS20d="$TMP/ws20d"; mkws "$WS20d"
printf '{"status":"running","step":"x","ts":%s}\n' "$(date +%s)" > "$WS20d/state/core-status.json"
( sleep 2; printf '{"status":"idle","ts":%s}\n' "$(date +%s)" > "$WS20d/state/core-status.json" ) &
flip20d=$!
GR_WS="$WS20d" GR_SYNC_CMD="false" GR_POLL_S=1 bash "$GR" > "$TMP/ws20d.out" 2>&1; rc20d=$?
wait "$flip20d" 2>/dev/null
if [ "$rc20d" = 3 ] && [ -z "$(ls "$WS20d"/tasks/task-restart-prep-* 2>/dev/null)" ]; then
  say ok "prep FAILURE (exit 3) still retires the drain task — the core is not left told to stay idle"
else
  say FAIL "exit $rc20d and live task(s): $(ls "$WS20d"/tasks/ 2>/dev/null | tr '\n' ' ')"
fi

echo "20e. everything cleanup_lock calls is DEFINED before the traps that call it are armed"
# yixuan-ag2 on #3823: retire_prep_task was defined 60 lines after `trap cleanup_lock EXIT`,
# so a TERM in that window exited 127 (command not found) instead of 143.
def_line="$(grep -n '^retire_prep_task()' "$GR" | head -1 | cut -d: -f1)"
trap_line="$(grep -n '^trap cleanup_lock EXIT' "$GR" | head -1 | cut -d: -f1)"
pt_line="$(grep -n '^PREP_TASK=' "$GR" | head -1 | cut -d: -f1)"
if [ -n "$def_line" ] && [ -n "$trap_line" ] && [ "$def_line" -lt "$trap_line" ] && [ "$pt_line" -lt "$trap_line" ]; then
  say ok "retire_prep_task (line $def_line) and PREP_TASK (line $pt_line) precede the EXIT trap (line $trap_line)"
else
  say FAIL "ordering: retire_prep_task=$def_line PREP_TASK=$pt_line trap=$trap_line — a TERM before the definition exits 127"
fi
# behavioural control: a TERM delivered as early as bash allows still exits 143 and leaves no task behind
WS20e="$TMP/ws20e"; mkws "$WS20e"
printf '{"status":"running","step":"x","ts":%s}\n' "$(date +%s)" > "$WS20e/state/core-status.json"
GR_WS="$WS20e" GR_SYNC_CMD="true" GR_POLL_S=1 bash "$GR" > "$TMP/ws20e.out" 2>&1 &
gr20e=$!
sleep 0.3; kill -TERM "$gr20e" 2>/dev/null; wait "$gr20e" 2>/dev/null; rc20e=$?
[ "$rc20e" = 143 ] && ! grep -q "command not found" "$TMP/ws20e.out" \
  && say ok "TERM 0.3s in -> exit 143, no 'command not found'" \
  || say FAIL "early TERM -> exit $rc20e: $(grep -i 'not found' "$TMP/ws20e.out" | head -1)"

echo "21. a run held up past the lock's age never restarts beside another"
# REAL restarts into a stub launcher. Run A is parked at a named step until released,
# and the lock is aged by hand, so no step depends on how fast the machine is.
cat > "$TMP/launch21.sh" <<'LAUNCH'
#!/bin/bash
echo "$GR_RID" >> "$RESTARTS21"
LAUNCH
park21='touch "$PARK21/held"; while [ ! -e "$PARK21/go" ]; do sleep 0.05; done'
mkdir -p "$TMP/bin21"
for tool in mv rm; do
  { echo '#!/bin/bash'; echo 'case "$*" in *"$PARK_AT21"*) '"$park21"' ;; esac'; echo "exec /bin/$tool "'"$@"'; } > "$TMP/bin21/$tool"
  chmod +x "$TMP/bin21/$tool"
done
{ echo '#!/bin/bash'; echo '/bin/mkdir "$@" || exit 1'; echo 'case "$*" in *"$PARK_AT21") '"$park21"' ;; esac'; } > "$TMP/bin21/mkdir"
chmod +x "$TMP/bin21/mkdir"
run21() {  # $1 workspace, $2 sync command, $3 PATH prefix; output on stdout
  GR_WS="$1" GR_SYNC_CMD="$2" GR_POLL_S=1 GR_GUARD_WAIT_S="${GUARD21:-60}" GR_START_CLI="$TMP/launch21.sh" PATH="$3$PATH" bash "$GR" 2>&1
}
case21() {  # $1 label, $2 live|dead core, $3 sync command of A, $4 step A parks at ("" = in its sync), $5 before|after: when the lock is aged, $6 who restarts
  local ws="$TMP/ws21-$1" a_rc=0 b_rc=0 a_pid lock n b_rid
  mkws "$ws"; lock="$ws/state/locks/graceful-restart.lock"
  [ "$2" = dead ] && rm -f "$ws/state/cores/$HOST.alive"
  export PARK21="$TMP/park21-$1" RESTARTS21="$TMP/restarts21-$1" PARK_AT21="$4"
  mkdir -p "$PARK21"; : > "$RESTARTS21"
  if [ "$5" = before ]; then mkdir -p "$lock"; echo crashed-run > "$lock/rid"; touch -t 202001010000 "$lock"; fi
  run21 "$ws" "$3" "${4:+$TMP/bin21:}" > "$TMP/a21-$1.out" & a_pid=$!
  while [ ! -e "$PARK21/held" ] && kill -0 "$a_pid" 2>/dev/null; do sleep 0.05; done
  [ -e "$PARK21/held" ] || { say FAIL "$1 SETUP: A never reached the step it parks at"; return; }
  [ "$5" = after ] && touch -t 202001010000 "$lock"
  GUARD21=1 run21 "$ws" true "" > "$TMP/b21-$1.out" || b_rc=$?
  touch "$PARK21/go"; wait "$a_pid" || a_rc=$?
  n="$(wc -l < "$RESTARTS21" | tr -d ' ')"
  [ "$n:$a_rc:$b_rc" = "$( [ "$6" = A ] && echo 1:0:4 || echo 1:4:0 )" ] \
    && say ok "$1: one restart, by $6; the other run deferred (4)" \
    || say FAIL "$1: $n restarts (A rc=$a_rc, B rc=$b_rc), want one by $6: $(tail -1 "$TMP/a21-$1.out")"
  [ -s "$RESTARTS21" ] && [ "$(cat "$lock/rid" 2>/dev/null)" = "$(cat "$RESTARTS21")" ] \
    && say ok "$1: the lock names the run that restarted" || say FAIL "$1: the lock does not name the run that restarted"
  [ "$(cat "$TMP/a21-$1.out" "$TMP/b21-$1.out" | grep -c "restarting core (")" = 1 ] \
    && say ok "$1: only that run announced a restart" || say FAIL "$1: both runs announced a restart"
}
case21 in-prep dead "$park21" "" after B
case21 just-before-the-restart live true tasks/archive after B
case21 while-taking-a-stale-lock dead true graceful-restart.lock before A
case21 before-naming-its-lock dead true graceful-restart.lock after A

# A holder reaching its last check while a peer is halfway through reaping its lock.
WS21M="$TMP/ws21-mid"; mkws "$WS21M"; rm -f "$WS21M/state/cores/$HOST.alive"; LOCK21M="$WS21M/state/locks/graceful-restart.lock"
export RESTARTS21="$TMP/restarts21-mid" PARK_AT21=graceful-restart.lock; : > "$RESTARTS21"; mkdir -p "$TMP/park21-midA" "$TMP/park21-midB"
PARK21="$TMP/park21-midA" run21 "$WS21M" "$park21" "" > "$TMP/a21-mid.out" & a21=$!
wait_for '[ -e "$TMP/park21-midA/held" ]' || say FAIL "mid-reap SETUP: A never reached prep"
touch -t 202001010000 "$LOCK21M"
PARK21="$TMP/park21-midB" run21 "$WS21M" true "$TMP/bin21:" > "$TMP/b21-mid.out" & b21=$!
wait_for '[ -e "$TMP/park21-midB/held" ]' || say FAIL "mid-reap SETUP: B never began to reap"
touch "$TMP/park21-midA/go"
wait_for 'grep -q "prep READY" "$TMP/a21-mid.out"' || say FAIL "mid-reap SETUP: A never got to its last check"
sleep 1; [ ! -s "$RESTARTS21" ] && kill -0 "$a21" 2>/dev/null \
  && say ok "mid-reap: the holder's last check waits for the reap to finish" || say FAIL "mid-reap: the holder did not wait"
touch "$TMP/park21-midB/go"; ra21=0; rb21=0; wait "$a21" || ra21=$?; wait "$b21" || rb21=$?
[ "$ra21:$rb21:$(wc -l < "$RESTARTS21" | tr -d ' ')" = 4:0:1 ] \
  && say ok "mid-reap: one restart, by the reaper; the old holder deferred (4)" || say FAIL "mid-reap: A rc=$ra21 B rc=$rb21, $(wc -l < "$RESTARTS21" | tr -d ' ') restarts"

# A run killed inside the guarded step must not block restarts for good.
WS21K="$TMP/ws21-killed"; mkws "$WS21K"; export PARK21="$TMP/park21-killed" RESTARTS21="$TMP/restarts21-killed"; : > "$RESTARTS21"; mkdir -p "$PARK21"
GR_WS="$WS21K" GR_SYNC_CMD=true PATH="$TMP/bin21:$PATH" bash "$GR" >/dev/null 2>&1 & k21=$!
wait_for '[ -e "$PARK21/held" ]' || say FAIL "killed SETUP: the run never reached the guarded step"
kill -KILL "$k21"; wait "$k21" 2>/dev/null; touch "$PARK21/go"
touch -t 202001010000 "$WS21K/state/locks/graceful-restart.lock"
run21 "$WS21K" true "" > "$TMP/killed21.out"; rc21=$?
[ "$rc21" = 0 ] && [ "$(wc -l < "$RESTARTS21" | tr -d ' ')" = 1 ] \
  && say ok "after a run is killed inside the guarded step, the next one can restart" || say FAIL "after a kill: rc=$rc21: $(tail -1 "$TMP/killed21.out")"

# A launcher held up halfway through releasing its lock: nobody may take that lock meanwhile.
WS21L="$TMP/ws21-launcher"; mkws "$WS21L"; LOCK21L="$WS21L/state/locks/graceful-restart.lock"; mkdir -p "$LOCK21L"
echo launched-run > "$LOCK21L/rid"; touch -t 202001010000 "$LOCK21L"
export PARK21="$TMP/park21-launcher" RESTARTS21="$TMP/restarts21-launcher"; mkdir -p "$PARK21"; : > "$RESTARTS21"
PATH="$TMP/bin21:$PATH" bash -c 'REPO="$1"; . "$REPO/src/agent/restart-lock.sh"; release_restart_lock "$2" launched-run' _ "$REPO" "$LOCK21L" & l21=$!
wait_for '[ -e "$PARK21/held" ]' || say FAIL "launcher SETUP: the release never began"
rb21=0; GUARD21=1 run21 "$WS21L" true "" >/dev/null || rb21=$?
[ "$rb21" = 4 ] && [ ! -s "$RESTARTS21" ] && say ok "launcher release: a run arriving meanwhile deferred (4)" || say FAIL "launcher release: peer rc=$rb21"
touch "$PARK21/go"; wait "$l21"; rb21=0; run21 "$WS21L" true "" >/dev/null || rb21=$?
[ "$rb21" = 0 ] && say ok "launcher release: the next run restarts" || say FAIL "launcher release: next run rc=$rb21"
( . "$REPO/src/agent/restart-lock.sh"; release_restart_lock "$LOCK21L" launched-run )
[ "$(cat "$LOCK21L/rid" 2>/dev/null)" = "$(cat "$RESTARTS21")" ] \
  && say ok "launcher release: another run's lock is left alone" || say FAIL "launcher release: another run's lock was removed"

# The other side: a run held up just as long whose lock nobody took still restarts.
WS21="$TMP/ws21-kept"; mkws "$WS21"
export PARK21="$TMP/park21-kept" RESTARTS21="$TMP/restarts21-kept"; : > "$RESTARTS21"; mkdir -p "$PARK21"; touch "$PARK21/go"
run21 "$WS21" "touch -t 202001010000 '$WS21/state/locks/graceful-restart.lock'" "" > "$TMP/a21-kept.out"; rc21=$?
[ "$rc21" = 0 ] && [ "$(wc -l < "$RESTARTS21" | tr -d ' ')" = 1 ] \
  && say ok "an old lock that is still ours does not stop the restart" || say FAIL "own aged lock: rc=$rc21"
[ -n "$(find "$WS21/state/locks/graceful-restart.lock" -maxdepth 0 -mmin -5)" ] \
  && say ok "the lock is renewed before the hand-off, so the launcher starts with a fresh one" || say FAIL "the lock was handed over stale"

# A lock that still names us but cannot be renewed may expire during the restart.
mkdir -p "$TMP/bin21-touch"
printf '#!/bin/bash\ncase "$*" in *graceful-restart.lock) exit 1;; esac\nexec "%s" "$@"\n' "$(command -v touch)" > "$TMP/bin21-touch/touch"
chmod +x "$TMP/bin21-touch/touch"
WS21R="$TMP/ws21-norenew"; mkws "$WS21R"; : > "$RESTARTS21"
run21 "$WS21R" true "$TMP/bin21-touch:" > "$TMP/a21-norenew.out"; rc21=$?
[ "$rc21" = 4 ] && [ ! -s "$RESTARTS21" ] && grep -q "could not renew" "$TMP/a21-norenew.out" \
  && say ok "a lock that cannot be renewed stops the restart (4)" || say FAIL "failed renewal: rc=$rc21, $(wc -l < "$RESTARTS21" | tr -d ' ') restarts"

echo "22. the desktop bundle on a Mac without developer tools: the bundled Python is used"
# engine/sutando beside engine/runtime/python, and a PATH python3 that is Apple's stub.
ENG="$TMP/bundle dir/engine"; mkdir -p "$ENG/sutando" "$ENG/runtime/python/bin" "$TMP/bin22"
ln -s "$REPO/src" "$REPO/scripts" "$REPO"/*.json "$ENG/sutando/"
printf '#!/bin/bash\necho bundled >> "$USED22"\nexec "%s" "$@"\n' "$(python3 -c 'import sys; print(sys.executable)')" > "$ENG/runtime/python/bin/python3"
printf '#!/bin/bash\necho STUB >> "$USED22"\nexit 1\n' > "$TMP/bin22/python3"
chmod +x "$ENG/runtime/python/bin/python3" "$TMP/bin22/python3"
run22() {  # $1 workspace name, $2 SUTANDO_PY
  mkws "$TMP/$1"; export USED22="$TMP/used-$1" RESTARTS21="$TMP/restarts-$1"; : > "$USED22"; : > "$RESTARTS21"
  env ${2:+SUTANDO_PY="$2"} PATH="$TMP/bin22:/usr/bin:/bin" GR_WS="$TMP/$1" GR_SYNC_CMD=true GR_POLL_S=1 \
    GR_START_CLI="$TMP/launch21.sh" bash "$ENG/sutando/src/agent/graceful-restart.sh" 2>"$TMP/err-$1"
}
for case22 in "unset:" "stale:/gone/python3" "set:$ENG/runtime/python/bin/python3"; do
  rc22=0; run22 "ws22-${case22%%:*}" "${case22#*:}" > "$TMP/out22" || rc22=$?
  [ "$rc22" = 0 ] && [ "$(wc -l < "$RESTARTS21" | tr -d ' ')" = 1 ] && grep -q bundled "$USED22" && ! grep -q STUB "$USED22" \
    && say ok "SUTANDO_PY ${case22%%:*}: restarted with the bundled Python, never the stub" \
    || say FAIL "SUTANDO_PY ${case22%%:*}: rc=$rc22, used: $(sort -u "$USED22" | tr '\n' ' '): $(tail -1 "$TMP/out22")"
done
printf '#!/bin/bash\ncase "$*" in *fcntl*) exit 1 ;; esac\nexec "%s" "$@"\n' "$ENG/runtime/python/bin/python3" > "$TMP/bin22/nolock"
chmod +x "$TMP/bin22/nolock"
rc22=0; run22 ws22-nolock "$TMP/bin22/nolock" > "$TMP/out22" || rc22=$?
[ "$rc22" = 3 ] && [ ! -s "$RESTARTS21" ] && grep -q "Python could not take" "$TMP/err-ws22-nolock" && ! grep -q "another restart" "$TMP/out22" \
  && say ok "a Python that cannot lock: no restart, exit 3, and the reason is not 'another restart'" || say FAIL "no-lock Python: rc=$rc22: $(tail -1 "$TMP/out22")"

if [ "$fails" = 0 ]; then
  echo "ALL PASS"
else
  echo "$fails FAILURE(S)"
  exit 1
fi
