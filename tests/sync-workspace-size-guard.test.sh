#!/usr/bin/env bash
# sync-workspace: the size and SQLite guard, and the push-failure alerts.
# Split from tests/sync-workspace.test.sh to keep each file under the CI per-file time cap.
# Run: bash tests/sync-workspace-size-guard.test.sh
# shellcheck source=lib/sync-workspace-harness.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/sync-workspace-harness.sh"
# shellcheck source=lib/sync-workspace-hosts.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/sync-workspace-hosts.sh"

# ============================================================================
echo
echo "==== Test 29: SIZE-GUARD keeps SQLite and oversized files out of the vault (#5107) ===="
T29_ROOT="$TEST_ROOT/t29"; mkdir -p "$T29_ROOT"
T29_VAULT="$T29_ROOT/vault.git"; git init -q --bare "$T29_VAULT"
T29_WS="$T29_ROOT/ws"; mkdir -p "$T29_WS/notes"; echo "n" > "$T29_WS/notes/t29.md"
t29_env=(SUTANDO_REPO_DIR="$FIXTURE_REPO" SUTANDO_WORKSPACE="$T29_WS" SUTANDO_TEST_MODE=1 SUTANDO_WS_ID_OVERRIDE=t29ws SUTANDO_HOST_OVERRIDE=t29host
  SUTANDO_SYNC_LOCK_DIR="$TEST_ROOT/sync.lock.d" SUTANDO_SYNC_MAX_FILE_MB=1)
T29_BR="host/t29host/t29ws"
env "${t29_env[@]}" bash "$SYNC" --vault-url "$T29_VAULT" --init >/dev/null 2>&1
mkdir -p "$T29_WS/notes/life"
head -c 2097152 /dev/zero > "$T29_WS/notes/life/big.bin"
echo "small db" > "$T29_WS/notes/life/life.sqlite3"
echo "wal" > "$T29_WS/notes/life/life.sqlite3-wal"
echo "keep" > "$T29_WS/notes/life/keep.md"
echo "upper" > "$T29_WS/notes/life/LIFE.DB"
echo "v1" > "$T29_WS/notes/life/tracked.db"
git -C "$T29_WS" add -f notes/life/tracked.db; git -C "$T29_WS" commit -qm "tracked small db"
echo "v2" > "$T29_WS/notes/life/tracked.db"
t29_out=$(env "${t29_env[@]}" bash "$SYNC" --vault-url "$T29_VAULT" --push-only 2>&1) || true
t29_tree=$(git --git-dir="$T29_VAULT" ls-tree -r --name-only "$T29_BR" 2>/dev/null)
case "$t29_tree" in *notes/life/keep.md*) echo "  OK: ordinary file beside the refused ones is pushed"; pass=$((pass+1)) ;;
  *) echo "  FAIL: keep.md not pushed: $t29_out"; fail=$((fail+1)) ;; esac
for _f in big.bin life.sqlite3 life.sqlite3-wal LIFE.DB; do
  case "$t29_tree" in *"notes/life/$_f"*) echo "  FAIL: $_f reached the vault"; fail=$((fail+1)) ;;
    *) echo "  OK: $_f kept out of the vault"; pass=$((pass+1)) ;; esac
done
t29_sha=$(git hash-object "$T29_WS/notes/life/big.bin")
if git -C "$T29_WS" cat-file -e "$t29_sha" 2>/dev/null; then
  echo "  FAIL: oversized file was hashed into the workspace object store"; fail=$((fail+1))
else
  echo "  OK: oversized file never hashed into the object store"; pass=$((pass+1))
fi
assert_file_exists "refused file stays on disk" "$T29_WS/notes/life/big.bin"
assert_eq "an already-tracked small SQLite file keeps syncing" "v2" \
  "$(git --git-dir="$T29_VAULT" show "$T29_BR:notes/life/tracked.db" 2>/dev/null || echo missing)"
case "$t29_out" in *SIZE-GUARD*) echo "  OK: run warns about the refused files"; pass=$((pass+1)) ;;
  *) echo "  FAIL: no SIZE-GUARD warning: $t29_out"; fail=$((fail+1)) ;; esac

# ============================================================================
echo
echo "==== Test 31: the owner is told after N push failures in a row (#5107) ===="
T31_ROOT="$TEST_ROOT/t31"; mkdir -p "$T31_ROOT"
T31_VAULT="$T31_ROOT/vault.git"; git init -q --bare "$T31_VAULT"
T31_WS="$T31_ROOT/ws"; mkdir -p "$T31_WS/notes"; echo "n" > "$T31_WS/notes/t31.md"
T31_REPO="$T31_ROOT/sutando"; cp -R "$FIXTURE_REPO" "$T31_REPO"
# Stand-in publisher: records the alert where the bridges would pick it up.
cat > "$T31_REPO/src/result_publish.py" <<'PY'
import sys
open(sys.argv[1], "w").write(sys.stdin.read())
PY
t31_env=(SUTANDO_REPO_DIR="$T31_REPO" SUTANDO_WORKSPACE="$T31_WS" SUTANDO_TEST_MODE=1 SUTANDO_WS_ID_OVERRIDE=t31ws SUTANDO_HOST_OVERRIDE=t31host
  SUTANDO_SYNC_LOCK_DIR="$TEST_ROOT/sync.lock.d" SUTANDO_SYNC_PUSH_FAIL_ALERT=3)
env "${t31_env[@]}" bash "$SYNC" --vault-url "$T31_VAULT" --init >/dev/null 2>&1
t31_alerts() { ls "$T31_WS/results" 2>/dev/null | grep -c '^proactive-' || true; }
mv "$T31_VAULT" "$T31_VAULT.away"
for _i in 1 2; do
  echo "$_i" > "$T31_WS/notes/fail-$_i.md"
  env "${t31_env[@]}" bash "$SYNC" --vault-url "$T31_VAULT" --push-only >/dev/null 2>&1 || true
done
assert_eq "no alert before the threshold" "0" "$(t31_alerts)"
echo 3 > "$T31_WS/notes/fail-3.md"
env "${t31_env[@]}" bash "$SYNC" --vault-url "$T31_VAULT" --push-only >/dev/null 2>&1 || true
assert_eq "one owner alert at the third failure in a row" "1" "$(t31_alerts)"
case "$(cat "$T31_WS"/results/proactive-* 2>/dev/null)" in *"failed to push 3 times"*) echo "  OK: alert says how many pushes failed"; pass=$((pass+1)) ;;
  *) echo "  FAIL: alert text missing"; fail=$((fail+1)) ;; esac
echo 4 > "$T31_WS/notes/fail-4.md"
env "${t31_env[@]}" bash "$SYNC" --vault-url "$T31_VAULT" --push-only >/dev/null 2>&1 || true
assert_eq "no repeat alert on the fourth failure" "1" "$(t31_alerts)"
mv "$T31_VAULT.away" "$T31_VAULT"
env "${t31_env[@]}" bash "$SYNC" --vault-url "$T31_VAULT" --push-only >/dev/null 2>&1 || true
if [ -e "$T31_WS/.git/sutando-push-failures" ]; then
  echo "  FAIL: failure count not reset by a successful push"; fail=$((fail+1))
else
  echo "  OK: a successful push resets the failure count"; pass=$((pass+1))
fi

# ============================================================================
echo
echo "==== Test 33: a size scan that cannot finish stages nothing (#5107) ===="
T33_ROOT="$TEST_ROOT/t33"; mkdir -p "$T33_ROOT/bin"
T33_VAULT="$T33_ROOT/vault.git"; git init -q --bare "$T33_VAULT"
T33_WS="$T33_ROOT/ws"; mkdir -p "$T33_WS/notes"; echo n > "$T33_WS/notes/t33.md"
t33_env=(SUTANDO_REPO_DIR="$FIXTURE_REPO" SUTANDO_WORKSPACE="$T33_WS" SUTANDO_TEST_MODE=1 SUTANDO_WS_ID_OVERRIDE=t33ws SUTANDO_HOST_OVERRIDE=t33host
  SUTANDO_SYNC_LOCK_DIR="$TEST_ROOT/sync.lock.d" SUTANDO_SYNC_MAX_FILE_MB=1)
env "${t33_env[@]}" bash "$SYNC" --vault-url "$T33_VAULT" --init >/dev/null 2>&1
printf '#!/bin/sh\nexit 1\n' > "$T33_ROOT/bin/find"; chmod +x "$T33_ROOT/bin/find"
head -c 2097152 /dev/zero > "$T33_WS/notes/big.bin"
t33_rc=0
t33_out=$(env "${t33_env[@]}" PATH="$T33_ROOT/bin:$PATH" bash "$SYNC" --vault-url "$T33_VAULT" --push-only 2>&1) || t33_rc=$?
if git -C "$T33_WS" cat-file -e "$(git hash-object "$T33_WS/notes/big.bin")" 2>/dev/null; then
  echo "  FAIL: an interrupted scan still staged the oversized file"; fail=$((fail+1))
else
  echo "  OK: an interrupted scan staged nothing"; pass=$((pass+1))
fi
case "$t33_rc:$t33_out" in 0:*) echo "  FAIL: run reported success: $t33_out"; fail=$((fail+1)) ;;
  *"scan failed"*) echo "  OK: run fails and says the scan failed"; pass=$((pass+1)) ;;
  *) echo "  FAIL: no scan-failure message: $t33_out"; fail=$((fail+1)) ;; esac

# ============================================================================
echo
echo "==== Test 34: unchanged offline ticks keep counting toward the alert (#5107) ===="
T34_ROOT="$TEST_ROOT/t34"; mkdir -p "$T34_ROOT"
T34_VAULT="$T34_ROOT/vault.git"; git init -q --bare "$T34_VAULT"
T34_WS="$T34_ROOT/ws"; mkdir -p "$T34_WS/notes"; echo n > "$T34_WS/notes/t34.md"
t34_env=(SUTANDO_REPO_DIR="$T31_REPO" SUTANDO_WORKSPACE="$T34_WS" SUTANDO_TEST_MODE=1 SUTANDO_WS_ID_OVERRIDE=t34ws SUTANDO_HOST_OVERRIDE=t34host
  SUTANDO_SYNC_LOCK_DIR="$TEST_ROOT/sync.lock.d" SUTANDO_SYNC_PUSH_FAIL_ALERT=3)
env "${t34_env[@]}" bash "$SYNC" --vault-url "$T34_VAULT" --init >/dev/null 2>&1
mv "$T34_VAULT" "$T34_VAULT.away"
echo edit > "$T34_WS/notes/t34-edit.md"
for _i in 1 2 3; do
  env "${t34_env[@]}" bash "$SYNC" --vault-url "$T34_VAULT" --push-only >/dev/null 2>&1 || true
done
assert_eq "one edit then two unchanged offline ticks raise the alert" "1" \
  "$(ls "$T34_WS/results" 2>/dev/null | grep -c '^proactive-' || true)"
mv "$T34_VAULT.away" "$T34_VAULT"

# ============================================================================
echo
echo "==== Test 36: a refused pull keeps local edits the size guard left uncommitted (#5107) ===="
T36_ROOT="$TEST_ROOT/t36"; mkdir -p "$T36_ROOT"
T36_VAULT="$T36_ROOT/vault.git"; git init -q --bare "$T36_VAULT"
T36_A="$T36_ROOT/wsA"; mkdir -p "$T36_A/notes"; echo a > "$T36_A/notes/a.md"
T36_B="$T36_ROOT/wsB"; mkdir -p "$T36_B/notes"
for _i in 1 2 3; do echo "$_i" > "$T36_B/notes/n$_i.md"; done
t36_a=(SUTANDO_REPO_DIR="$FIXTURE_REPO" SUTANDO_WORKSPACE="$T36_A" SUTANDO_TEST_MODE=1 SUTANDO_WS_ID_OVERRIDE=t36a SUTANDO_HOST_OVERRIDE=t36hostA
  SUTANDO_SYNC_LOCK_DIR="$TEST_ROOT/sync.lock.d" SUTANDO_SYNC_MAX_FILE_MB=1)
t36_b=(SUTANDO_REPO_DIR="$FIXTURE_REPO" SUTANDO_WORKSPACE="$T36_B" SUTANDO_TEST_MODE=1 SUTANDO_WS_ID_OVERRIDE=t36b SUTANDO_HOST_OVERRIDE=t36hostB
  SUTANDO_SYNC_LOCK_DIR="$TEST_ROOT/sync.lock.d")
env "${t36_a[@]}" bash "$SYNC" --vault-url "$T36_VAULT" --init >/dev/null 2>&1
env "${t36_b[@]}" bash "$SYNC" --vault-url "$T36_VAULT" --init >/dev/null 2>&1
# Tracked before the guard: a small SQLite file and a small file that will grow past the cap.
echo v1 > "$T36_A/notes/t.db"; echo small > "$T36_A/notes/grow.bin"
git -C "$T36_A" add -f notes/t.db notes/grow.bin; git -C "$T36_A" commit -qm "pre-guard tracked"
env "${t36_a[@]}" bash "$SYNC" --vault-url "$T36_VAULT" --push-only >/dev/null 2>&1 || true
env "${t36_a[@]}" bash "$SYNC" --vault-url "$T36_VAULT" --pull-only >/dev/null 2>&1 || true
rm -f "$T36_B"/notes/n*.md
env "${t36_b[@]}" bash "$SYNC" --vault-url "$T36_VAULT" --push-only >/dev/null 2>&1 || true
echo v2 > "$T36_A/notes/t.db"
head -c 2097152 /dev/urandom > "$T36_A/notes/grow.bin"
t36_grow=$(git hash-object "$T36_A/notes/grow.bin")
t36_out=$(env "${t36_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 bash "$SYNC" --vault-url "$T36_VAULT" --pull-only 2>&1) || true
case "$t36_out" in *"REFUSING pull"*) echo "  OK: the peer's mass deletion is refused"; pass=$((pass+1)) ;;
  *) echo "  FAIL: pull was not refused: $t36_out"; fail=$((fail+1)) ;; esac
assert_eq "local edit to a tracked SQLite file survives the rollback" "v2" "$(cat "$T36_A/notes/t.db")"
assert_eq "local edit that crossed the cap survives the rollback" "$t36_grow" "$(git hash-object "$T36_A/notes/grow.bin")"

# ============================================================================
echo
echo "==== Test 37: a SQLite file staged before the run is unstaged, not committed (#5107) ===="
T37_ROOT="$TEST_ROOT/t37"; mkdir -p "$T37_ROOT"
T37_VAULT="$T37_ROOT/vault.git"; git init -q --bare "$T37_VAULT"
T37_WS="$T37_ROOT/ws"; mkdir -p "$T37_WS/notes"; echo n > "$T37_WS/notes/t37.md"
t37_env=(SUTANDO_REPO_DIR="$FIXTURE_REPO" SUTANDO_WORKSPACE="$T37_WS" SUTANDO_TEST_MODE=1 SUTANDO_WS_ID_OVERRIDE=t37ws SUTANDO_HOST_OVERRIDE=t37host
  SUTANDO_SYNC_LOCK_DIR="$TEST_ROOT/sync.lock.d")
T37_BR="host/t37host/t37ws"
env "${t37_env[@]}" bash "$SYNC" --vault-url "$T37_VAULT" --init >/dev/null 2>&1
echo db > "$T37_WS/notes/staged.sqlite"; echo keep > "$T37_WS/notes/keep.md"
git -C "$T37_WS" add -f notes/staged.sqlite
env "${t37_env[@]}" bash "$SYNC" --vault-url "$T37_VAULT" --push-only >/dev/null 2>&1 || true
t37_tree=$(git --git-dir="$T37_VAULT" ls-tree -r --name-only "$T37_BR" 2>/dev/null)
case "$t37_tree" in *notes/staged.sqlite*) echo "  FAIL: pre-staged SQLite file reached the vault"; fail=$((fail+1)) ;;
  *notes/keep.md*) echo "  OK: pre-staged SQLite file unstaged; the rest pushed"; pass=$((pass+1)) ;;
  *) echo "  FAIL: nothing pushed"; fail=$((fail+1)) ;; esac
assert_file_exists "unstaged SQLite file stays on disk" "$T37_WS/notes/staged.sqlite"
# The opt-in syncs a deliberate SQLite snapshot.
env "${t37_env[@]}" SUTANDO_SYNC_ALLOW_SQLITE=1 bash "$SYNC" --vault-url "$T37_VAULT" --push-only >/dev/null 2>&1 || true
assert_eq "SUTANDO_SYNC_ALLOW_SQLITE=1 syncs a new SQLite file" "db" \
  "$(git --git-dir="$T37_VAULT" show "$T37_BR:notes/staged.sqlite" 2>/dev/null || echo missing)"

# ============================================================================
echo
echo "==== Test 40: a pre-staged SQLite file whose disk copy differs is still unstaged (#5107) ===="
T40_ROOT="$TEST_ROOT/t40"; mkdir -p "$T40_ROOT"
T40_VAULT="$T40_ROOT/vault.git"; git init -q --bare "$T40_VAULT"
T40_WS="$T40_ROOT/ws"; mkdir -p "$T40_WS/notes"; echo n > "$T40_WS/notes/t40.md"
t40_env=(SUTANDO_REPO_DIR="$FIXTURE_REPO" SUTANDO_WORKSPACE="$T40_WS" SUTANDO_TEST_MODE=1 SUTANDO_WS_ID_OVERRIDE=t40ws SUTANDO_HOST_OVERRIDE=t40host
  SUTANDO_SYNC_LOCK_DIR="$TEST_ROOT/sync.lock.d")
T40_BR="host/t40host/t40ws"
env "${t40_env[@]}" bash "$SYNC" --vault-url "$T40_VAULT" --init >/dev/null 2>&1
echo staged > "$T40_WS/notes/x.sqlite"; git -C "$T40_WS" add -f notes/x.sqlite
echo ondisk > "$T40_WS/notes/x.sqlite"; echo keep > "$T40_WS/notes/keep.md"
env "${t40_env[@]}" bash "$SYNC" --vault-url "$T40_VAULT" --push-only >/dev/null 2>&1 || true
t40_tree=$(git --git-dir="$T40_VAULT" ls-tree -r --name-only "$T40_BR" 2>/dev/null)
case "$t40_tree" in *notes/x.sqlite*) echo "  FAIL: refused SQLite entry was committed"; fail=$((fail+1)) ;;
  *notes/keep.md*) echo "  OK: refused entry unstaged; the rest pushed"; pass=$((pass+1)) ;;
  *) echo "  FAIL: nothing pushed"; fail=$((fail+1)) ;; esac
assert_eq "the disk copy is untouched" "ondisk" "$(cat "$T40_WS/notes/x.sqlite")"
# Over-cap on both sides: the add skips it, so the index entry differs from disk too.
head -c 2097152 /dev/urandom > "$T40_WS/notes/big.bin"; git -C "$T40_WS" add -f notes/big.bin
head -c 2097152 /dev/urandom > "$T40_WS/notes/big.bin"; echo more > "$T40_WS/notes/more.md"
t40_disk=$(git hash-object "$T40_WS/notes/big.bin")
env "${t40_env[@]}" SUTANDO_SYNC_MAX_FILE_MB=1 bash "$SYNC" --vault-url "$T40_VAULT" --push-only >/dev/null 2>&1 || true
assert_eq "no commit ever held the refused entry" "" \
  "$(git -C "$T40_WS" log --reflog --format=%H -- notes/big.bin)"
assert_eq "its disk copy is untouched" "$t40_disk" "$(git hash-object "$T40_WS/notes/big.bin")"

# ============================================================================

echo
echo "==== Test 45: a tracked file that grows past the cap alerts the owner once (#5107) ===="
_two_hosts t45 "$T31_REPO"
echo small > "$T_A/notes/grow.bin"; SYNC_MODE=(--push-only); _sync_a
head -c 2097152 /dev/urandom > "$T_A/notes/grow.bin"
_sync_a SUTANDO_SYNC_MAX_FILE_MB=1; _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
assert_eq "one owner alert across two ticks" "1" "$(ls "$T_A/results" 2>/dev/null | grep -c '^proactive-' || true)"

echo
echo "==== Test 46: size alerts in one tick each arrive, and a failed queue write is retried (#5107) ===="
_two_hosts t46 "$PUB_REPO"
echo s > "$T_A/notes/g1.bin"; echo s > "$T_A/notes/g2.bin"; echo s > "$T_A/notes/g3.bin"
SYNC_MODE=(--push-only); _sync_a
head -c 2097152 /dev/urandom > "$T_A/notes/g1.bin"; head -c 2097152 /dev/urandom > "$T_A/notes/g2.bin"
_sync_a SUTANDO_SYNC_MAX_FILE_MB=1
assert_eq "two files over the cap in one tick give two alerts" "2" "$(ls "$T_A/results" 2>/dev/null | grep -c '^proactive-' || true)"
head -c 2097152 /dev/urandom > "$T_A/notes/g3.bin"
_sync_a SUTANDO_SYNC_MAX_FILE_MB=1 T46_PUBLISH_FAIL=1
_sync_a SUTANDO_SYNC_MAX_FILE_MB=1
assert_eq "an alert whose queue write failed is sent on the next tick" "3" "$(ls "$T_A/results" 2>/dev/null | grep -c '^proactive-' || true)"

echo
echo "==== Test 52: a nested git repo does not stop the sync (#5107) ===="
_two_hosts t52 "$PUB_REPO"
mkdir -p "$T_A/notes/inner"; git -C "$T_A/notes/inner" init -q
echo i > "$T_A/notes/inner/i.md"; git -C "$T_A/notes/inner" add i.md
git -C "$T_A/notes/inner" -c user.name=t -c user.email=t@t commit -qm i
echo edit > "$T_A/notes/e.md"
t52_rc=0; env "${t_a[@]}" bash "$SYNC" --vault-url "$T_VAULT" --push-only >/dev/null 2>&1 || t52_rc=$?
assert_eq "the push succeeds" "0" "$t52_rc"
assert_eq "the edit beside the nested repo is pushed" "edit" "$(git --git-dir="$T_VAULT" show "$T_BR_A:notes/e.md" 2>/dev/null || echo missing)"

echo
echo "==== Test 53: a stuck-vault scan that fails blocks the push and counts toward the alert (#5107) ===="
_two_hosts t53 "$PUB_REPO"
mkdir -p "$T_ROOT/bin"
t53_git="$(type -P git)"
printf '#!/bin/sh\nfor a in "$@"; do [ "$a" = --objects ] && exit 1; done\nexec "%s" "$@"\n' "$t53_git" > "$T_ROOT/bin/git"
chmod +x "$T_ROOT/bin/git"
t53_tip=$(git --git-dir="$T_VAULT" rev-parse "$T_BR_A")
echo edit > "$T_A/notes/e.md"
SYNC_MODE=(--push-only); _sync_a PATH="$T_ROOT/bin:$PATH" SUTANDO_SYNC_PUSH_FAIL_ALERT=1
assert_eq "nothing is pushed when the scan fails" "$t53_tip" "$(git --git-dir="$T_VAULT" rev-parse "$T_BR_A")"
assert_eq "the failed tick alerts at a limit of 1" "1" "$(_alerts_a)"

echo
echo "==== Test 54: a stage failure counts toward the push-fail alert (#5107) ===="
_two_hosts t54 "$PUB_REPO"
mkdir -p "$T_ROOT/bin"; printf '#!/bin/sh\nexit 1\n' > "$T_ROOT/bin/find"; chmod +x "$T_ROOT/bin/find"
echo edit > "$T_A/notes/e.md"
SYNC_MODE=(--push-only); _sync_a PATH="$T_ROOT/bin:$PATH" SUTANDO_SYNC_PUSH_FAIL_ALERT=1
assert_eq "a stopped sync alerts at a limit of 1" "1" "$(_alerts_a)"

# ============================================================================
echo
echo "===================="
echo "Total: $((pass+fail)) — pass: $pass, fail: $fail"
SWH_DONE=1
exit $fail
