#!/usr/bin/env bash
# sync-workspace: a refused pull rolls back without losing local edits, across stopped and retried runs.
# Split from tests/sync-workspace.test.sh to keep each file under the CI per-file time cap.
# Run: bash tests/sync-workspace-rollback.test.sh
# shellcheck source=lib/sync-workspace-harness.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/sync-workspace-harness.sh"
# shellcheck source=lib/sync-workspace-hosts.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/sync-workspace-hosts.sh"

# ============================================================================
echo
echo "==== Test 39: a rollback that cannot save local edits does not reset or push (#5107) ===="
_rollback_fixture t39
T39_ROOT="$R_ROOT"; T39_VAULT="$R_VAULT"; T39_A="$R_A"; T39_BR="$R_BR"; t39_a=("${r_a[@]}"); t39_grow="$r_grow"; t39_tip="$r_tip"
printf '#!/bin/sh\nexit 1\n' > "$T39_ROOT/bin/cp"; chmod +x "$T39_ROOT/bin/cp"
t39_rc=0
t39_out=$(env "${t39_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 PATH="$T39_ROOT/bin:$PATH" bash "$SYNC" --vault-url "$T39_VAULT" 2>&1) || t39_rc=$?
case "$t39_rc:$t39_out" in 0:*) echo "  FAIL: run reported success: $t39_out"; fail=$((fail+1)) ;;
  *"did not finish"*) echo "  OK: run stops and says the rollback did not finish"; pass=$((pass+1)) ;;
  *) echo "  FAIL: no rollback-failure message: $t39_out"; fail=$((fail+1)) ;; esac
assert_eq "the unsaved local edit is not reset away" "$t39_grow" "$(git hash-object "$T39_A/notes/grow.bin")"
assert_eq "nothing is pushed after an unfinished rollback" "$t39_tip" "$(git --git-dir="$T39_VAULT" rev-parse "$T39_BR")"
# The next ordinary run (copy works again) must finish the rollback, not publish the refused merge.
env "${t39_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 bash "$SYNC" --vault-url "$T39_VAULT" >/dev/null 2>&1 || true
assert_eq "the next run does not publish the refused peer deletion" "present" \
  "$(git --git-dir="$T39_VAULT" cat-file -e "$T39_BR:notes/n1.md" 2>/dev/null && echo present || echo gone)"
assert_eq "the local edit survives the finished rollback" "$t39_grow" "$(git hash-object "$T39_A/notes/grow.bin")"

assert_eq "a local deletion survives the finished rollback" "absent" "$([ -e "$T39_A/notes/del.md" ] && echo present || echo absent)"

echo
echo "==== Test 49: --init and a dry run respect a rollback an earlier run left unfinished (#5107) ===="
_rollback_fixture t49
printf '#!/bin/sh\nexit 1\n' > "$R_ROOT/bin/cp"; chmod +x "$R_ROOT/bin/cp"
env "${r_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 PATH="$R_ROOT/bin:$PATH" bash "$SYNC" --vault-url "$R_VAULT" >/dev/null 2>&1 || true
t49_head=$(git -C "$R_A" rev-parse HEAD)
t49_dry=$(env "${r_a[@]}" bash "$SYNC" --vault-url "$R_VAULT" --push-only --dry-run 2>&1) || true
assert_eq "a dry run leaves HEAD alone" "$t49_head" "$(git -C "$R_A" rev-parse HEAD)"
assert_file_exists "a dry run keeps the pending rollback" "$R_A/.git/sutando-rollback/target"
case "$t49_dry" in *"would first finish an earlier pull's rollback"*) echo "  OK: the dry run reports the pending rollback"; pass=$((pass+1)) ;;
  *) echo "  FAIL: dry run does not report it: $t49_dry"; fail=$((fail+1)) ;; esac
env "${r_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 bash "$SYNC" --vault-url "$R_VAULT" --init >/dev/null 2>&1 || true
assert_eq "--init does not publish the refused peer deletion" "present" "$(_vault_has_n1)"
assert_eq "the local edit survives the rollback --init finished" "$r_grow" "$(git hash-object "$R_A/notes/grow.bin")"

echo
echo "==== Test 50: a rollback whose copy-back failed restores the original edits on the next run (#5107) ===="
_rollback_fixture t50
printf '#!/bin/sh\ncase "$*" in *-pR*) exit 1 ;; esac\nexec /bin/cp "$@"\n' > "$R_ROOT/bin/cp"; chmod +x "$R_ROOT/bin/cp"
env "${r_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 PATH="$R_ROOT/bin:$PATH" bash "$SYNC" --vault-url "$R_VAULT" >/dev/null 2>&1 || true
env "${r_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 bash "$SYNC" --vault-url "$R_VAULT" >/dev/null 2>&1 || true
assert_eq "the edit from before the reset is restored" "$r_grow" "$(git hash-object "$R_A/notes/grow.bin" 2>/dev/null || echo missing)"
assert_eq "the refused peer deletion is not published" "present" "$(_vault_has_n1)"

echo
echo "==== Test 56: retrying a rollback whose copy-back failed keeps edits made since (#5107) ===="
_rollback_fixture t56
printf '#!/bin/sh\ncase "$*" in *-pR*) exit 1 ;; esac\nexec /bin/cp "$@"\n' > "$R_ROOT/bin/cp"; chmod +x "$R_ROOT/bin/cp"
env "${r_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 PATH="$R_ROOT/bin:$PATH" bash "$SYNC" --vault-url "$R_VAULT" >/dev/null 2>&1 || true
echo newer > "$R_A/notes/a.md"
env "${r_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 bash "$SYNC" --vault-url "$R_VAULT" >/dev/null 2>&1 || true
assert_eq "an edit made after the reset survives the retry" "newer" "$(cat "$R_A/notes/a.md")"
assert_eq "the saved edit is restored too" "$r_grow" "$(git hash-object "$R_A/notes/grow.bin")"
assert_eq "the refused peer deletion is not published" "present" "$(_vault_has_n1)"

echo
echo "==== Test 57: a retry stops rather than overwrite a saved file edited again since (#5107) ===="
_rollback_fixture t57
printf '#!/bin/sh\ncase "$*" in *-pR*) exit 1 ;; esac\nexec /bin/cp "$@"\n' > "$R_ROOT/bin/cp"; chmod +x "$R_ROOT/bin/cp"
env "${r_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 PATH="$R_ROOT/bin:$PATH" bash "$SYNC" --vault-url "$R_VAULT" >/dev/null 2>&1 || true
echo newer > "$R_A/notes/grow.bin"
t57_rc=0; env "${r_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 bash "$SYNC" --vault-url "$R_VAULT" >/dev/null 2>&1 || t57_rc=$?
assert_eq "the retry stops" "nonzero" "$([ "$t57_rc" -ne 0 ] && echo nonzero || echo zero)"
assert_eq "the newer edit is not overwritten" "newer" "$(cat "$R_A/notes/grow.bin")"
assert_eq "the saved copy is kept" "$r_grow" "$(git hash-object "$R_A/.git/sutando-rollback/keep/notes/grow.bin" 2>/dev/null || echo missing)"
assert_eq "nothing is pushed" "$r_tip" "$(git --git-dir="$R_VAULT" rev-parse "$R_BR")"

echo
echo "==== Test 60: a rollback after a run killed mid-merge does not keep conflict markers (#5107) ===="
_two_hosts t60 "$PUB_REPO"
echo base > "$T_A/notes/c.md"; SYNC_MODE=(--push-only); _sync_a
SYNC_MODE=(--pull-only); _sync_b
echo peer > "$T_B/notes/c.md"; SYNC_MODE=(--push-only); _sync_b
echo mine > "$T_A/notes/c.md"; git -C "$T_A" commit -qam mine
echo local > "$T_A/notes/a.md"
git -C "$T_A" fetch -q origin
t60_pre=$(git -C "$T_A" rev-parse HEAD)
mkdir -p "$T_A/.git/sutando-rollback"; echo "$t60_pre" > "$T_A/.git/sutando-rollback/target"
git -C "$T_A" merge -q --no-edit "origin/host/t60hostB/t60b" >/dev/null 2>&1 || true
SYNC_MODE=(--push-only); _sync_a
assert_eq "the file is back to this host's version, not conflict markers" "mine" "$(cat "$T_A/notes/c.md")"
assert_eq "the uncommitted local edit survives" "local" "$(cat "$T_A/notes/a.md")"
assert_eq "the vault gets this host's version" "mine" "$(git --git-dir="$T_VAULT" show "$T_BR_A:notes/c.md" 2>/dev/null || echo missing)"

# ============================================================================
echo
echo "===================="
echo "Total: $((pass+fail)) — pass: $pass, fail: $fail"
SWH_DONE=1
exit $fail
