#!/usr/bin/env bash
# sync-workspace: a killed or refused merge, and held-back credential edits that must not block a peer.
# Split from tests/sync-workspace-rollback.test.sh to keep each file under the CI per-file time cap.
# Run: bash tests/sync-workspace-rollback-merge.test.sh
# shellcheck source=lib/sync-workspace-harness.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/sync-workspace-harness.sh"
# shellcheck source=lib/sync-workspace-hosts.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/sync-workspace-hosts.sh"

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

echo
echo "==== Test 75: a held-back credential edit does not block a peer that removed the file (#5107) ===="
_held_cred_scenario t75
mv "$T_B/notes/credentials.json" "$T_ROOT/moved-out.json"; git -C "$T_B" rm -q --cached notes/credentials.json
echo other > "$T_B/notes/other.md"; SYNC_MODE=(--default); _sync_b
t75_alerts=$(_alerts_a); _sync_a
assert_eq "this host gets the peer's other changes on the first sync" "other" "$(cat "$T_A/notes/other.md" 2>/dev/null || echo missing)"
assert_eq "the local edit is kept in the held-back folder" "v2-local" "$(_held_copy)"
case "$(cat "$(ls "$T_A/results"/proactive-*.txt | sort | tail -n 1)")" in *"changed while your local edit was held back"*)
  echo "  OK: the owner is told where the edit is"; pass=$((pass+1)) ;; *) echo "  FAIL: no held-back alert"; fail=$((fail+1)) ;; esac
assert_eq "the vault never gets the local edit" "absent" "$(_vault_has_v2)"

echo
echo "==== Test 76: a held-back credential edit does not block a peer that edited the file (#5107) ===="
_held_cred_scenario t76
# A peer on an older version commits its edit.
echo v3-peer > "$T_B/notes/credentials.json"; git -C "$T_B" commit -qam "older peer edits credentials"
echo other > "$T_B/notes/other.md"; SYNC_MODE=(--default); _sync_b
_sync_a
assert_eq "this host gets the peer's other changes" "other" "$(cat "$T_A/notes/other.md" 2>/dev/null || echo missing)"
assert_eq "the peer's version is on disk" "v3-peer" "$(cat "$T_A/notes/credentials.json")"
assert_eq "the local edit is kept in the held-back folder" "v2-local" "$(_held_copy)"
assert_eq "the vault never gets the local edit" "absent" "$(_vault_has_v2)"

echo
echo "==== Test 77: a held-back edit to a file the peer did not touch stays on disk (#5107) ===="
_held_cred_scenario t77
echo other > "$T_B/notes/other.md"; SYNC_MODE=(--default); _sync_b
_sync_a
assert_eq "this host gets the peer's change" "other" "$(cat "$T_A/notes/other.md" 2>/dev/null || echo missing)"
assert_eq "the local edit is still on disk" "v2-local" "$(cat "$T_A/notes/credentials.json")"
assert_eq "the vault never gets the local edit" "absent" "$(_vault_has_v2)"

echo
echo "==== Test 78: a merge git refuses is reported as a failure, with one alert (#5107) ===="
_two_hosts t78 "$PUB_REPO"
SYNC_MODE=(--pull-only); _sync_a; SYNC_MODE=(--push-only); _sync_a
# A file this host never committed (over the cap) sits where the peer adds one.
head -c 2097152 /dev/urandom > "$T_A/notes/clash.bin"
echo small > "$T_B/notes/clash.bin"; echo other > "$T_B/notes/other.md"; SYNC_MODE=(--push-only); _sync_b
t78_alerts=$(_alerts_a)
t78_rc=0; t78_out=$(env "${t_a[@]}" SUTANDO_SYNC_MAX_FILE_MB=1 bash "$SYNC" --vault-url "$T_VAULT" --pull-only 2>&1) || t78_rc=$?
assert_eq "the pull reports failure" "nonzero" "$([ "$t78_rc" -ne 0 ] && echo nonzero || echo zero)"
case "$t78_out" in *"could not merge"*) echo "  OK: it says which merge failed"; pass=$((pass+1)) ;;
  *) echo "  FAIL: no failure message: $t78_out"; fail=$((fail+1)) ;; esac
env "${t_a[@]}" SUTANDO_SYNC_MAX_FILE_MB=1 bash "$SYNC" --vault-url "$T_VAULT" --pull-only >/dev/null 2>&1 || true
assert_eq "one alert across two pulls" "$((t78_alerts + 1))" "$(_alerts_a)"
t78_rc=0; env "${t_a[@]}" SUTANDO_SYNC_MAX_FILE_MB=1 bash "$SYNC" --vault-url "$T_VAULT" >/dev/null 2>&1 || t78_rc=$?
assert_eq "the default sync exits 4: pushed, pull incomplete" "4" "$t78_rc"
case "$(cat "$(ls "$T_A/results"/proactive-*.txt | sort | tail -n 1)")" in *"a local file is in the way"*)
  echo "  OK: the alert names the cause"; pass=$((pass+1)) ;; *) echo "  FAIL: alert cause"; fail=$((fail+1)) ;; esac

# ============================================================================
echo
echo "===================="
echo "Total: $((pass+fail)) — pass: $pass, fail: $fail"
SWH_DONE=1
exit $fail
