#!/usr/bin/env bash
# sync-workspace: credential-shaped files never reach the vault.
# Split from tests/sync-workspace.test.sh to keep each file under the CI per-file time cap.
# Run: bash tests/sync-workspace-credential-guard.test.sh
# shellcheck source=lib/sync-workspace-harness.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/sync-workspace-harness.sh"
# shellcheck source=lib/sync-workspace-hosts.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/sync-workspace-hosts.sh"


echo
echo "==== Test 69: a credential file never committed stays out through a normal sync, and the owner is told once (#5107) ===="
_two_hosts t69 "$PUB_REPO"
SYNC_MODE=(--pull-only); _sync_a; SYNC_MODE=(--push-only); _sync_a
echo '{"k":1}' > "$T_A/notes/credentials.json"
SYNC_MODE=(--default); _sync_a; _sync_a
assert_eq "the vault never gets it" "missing" "$(git --git-dir="$T_VAULT" show "$T_BR_A:notes/credentials.json" 2>/dev/null || echo missing)"
assert_eq "no local commit holds it" "" "$(git -C "$T_A" log --all --format=%H -- notes/credentials.json)"
assert_eq "it stays on disk" '{"k":1}' "$(cat "$T_A/notes/credentials.json")"
assert_eq "one alert across two syncs" "1" "$(ls "$T_A/results" 2>/dev/null | grep -c '^proactive-' || true)"

echo
echo "==== Test 70: a credential-shaped file that becomes a symlink is not staged (#5107) ===="
_two_hosts t70 "$PUB_REPO"
SYNC_MODE=(--pull-only); _sync_a; SYNC_MODE=(--push-only); _sync_a
echo v0 > "$T_A/notes/x-token.json"; git -C "$T_A" add -f notes/x-token.json; git -C "$T_A" commit -qm "pre-guard token"
_sync_a
echo secret > "$T_A/secret.txt"; rm "$T_A/notes/x-token.json"; ln -s ../secret.txt "$T_A/notes/x-token.json"
_sync_a
assert_eq "the vault keeps the old regular file, not the symlink" "100644" \
  "$(git --git-dir="$T_VAULT" ls-tree "$T_BR_A" -- notes/x-token.json | awk '{print $1}')"
assert_eq "the symlink stays on disk" "symlink" "$([ -L "$T_A/notes/x-token.json" ] && echo symlink || echo other)"


echo
echo "==== Test 72: an edit to a credential file the vault already has is not synced, and the peer keeps its copy (#5107) ===="
_two_hosts t72 "$PUB_REPO"
SYNC_MODE=(--pull-only); _sync_a; SYNC_MODE=(--push-only); _sync_a
# Got into the vault before the guard, by a commit made outside the sync.
echo v1 > "$T_A/notes/credentials.json"; git -C "$T_A" add -f notes/credentials.json; git -C "$T_A" commit -qm "pre-guard credentials"
_sync_a
SYNC_MODE=(--default); _sync_b
assert_eq "setup: the peer has the file" "v1" "$(cat "$T_B/notes/credentials.json" 2>/dev/null || echo missing)"
t72_alerts=$(_alerts_a)
echo v2 > "$T_A/notes/credentials.json"
for _i in 1 2; do _sync_a; _sync_b; done
assert_eq "the peer keeps its copy" "v1" "$(cat "$T_B/notes/credentials.json" 2>/dev/null || echo missing)"
assert_eq "the vault keeps the old version" "v1" "$(git --git-dir="$T_VAULT" show "$T_BR_A:notes/credentials.json" 2>/dev/null || echo missing)"
assert_eq "this host keeps its edit on disk" "v2" "$(cat "$T_A/notes/credentials.json")"
assert_eq "one alert" "$((t72_alerts + 1))" "$(_alerts_a)"
case "$(cat "$(ls "$T_A/results"/proactive-*.txt | sort | tail -n 1)")" in *"already in the vault; your edit was not synced"*)
  echo "  OK: the alert says the edit was not synced"; pass=$((pass+1)) ;;
  *) echo "  FAIL: alert wording"; fail=$((fail+1)) ;; esac


echo
echo "==== Test 73: when the credential guard cannot clean up, nothing is committed or pushed (#5107) ===="
_two_hosts t73 "$PUB_REPO"
SYNC_MODE=(--pull-only); _sync_a; SYNC_MODE=(--push-only); _sync_a
mkdir -p "$T_ROOT/fail" "$T_ROOT/noop"
# fail: rm and reset on the credential path exit 1. noop: they exit 0 and do nothing.
for _k in fail noop; do
  if [ "$_k" = fail ]; then _rc=1; else _rc=0; fi
  printf '#!/bin/sh\ncase "$1" in rm|reset) for a in "$@"; do case "$a" in *credentials.json) exit %s ;; esac; done ;; esac\nexec "%s" "$@"\n' \
    "$_rc" "$(type -P git)" > "$T_ROOT/$_k/git"; chmod +x "$T_ROOT/$_k/git"
done
echo '{"k":1}' > "$T_A/notes/credentials.json"
t73_tip=$(git --git-dir="$T_VAULT" rev-parse "$T_BR_A")
for _k in fail noop; do for _m in --push-only --default; do
  t73_rc=0; env "${t_a[@]}" PATH="$T_ROOT/$_k:$PATH" bash "$SYNC" --vault-url "$T_VAULT" "$_m" >/dev/null 2>&1 || t73_rc=$?
  assert_eq "$_k cleanup, $_m: the run fails" "nonzero" "$([ "$t73_rc" -ne 0 ] && echo nonzero || echo zero)"
  assert_eq "$_k cleanup, $_m: no commit holds the file" "" "$(git -C "$T_A" log --all --format=%H -- notes/credentials.json)"
  assert_eq "$_k cleanup, $_m: nothing is pushed" "$t73_tip" "$(git --git-dir="$T_VAULT" rev-parse "$T_BR_A")"
  git -C "$T_A" reset -q
done; done


echo
echo "==== Test 74: a file renamed to a credential-shaped name in the index is still refused (#5107) ===="
_two_hosts t74 "$PUB_REPO"
SYNC_MODE=(--pull-only); _sync_a; SYNC_MODE=(--push-only); _sync_a
git -C "$T_A" config diff.renames true
echo '{"k":1}' > "$T_A/notes/x.txt"; _sync_a
t74_tip=$(git --git-dir="$T_VAULT" rev-parse "$T_BR_A")
git -C "$T_A" mv notes/x.txt notes/credentials.json
_sync_a
assert_eq "the vault never gets the renamed file" "missing" "$(git --git-dir="$T_VAULT" show "$T_BR_A:notes/credentials.json" 2>/dev/null || echo missing)"
assert_eq "no commit holds it" "" "$(git -C "$T_A" log --all --format=%H -- notes/credentials.json)"
assert_eq "it stays on disk" '{"k":1}' "$(cat "$T_A/notes/credentials.json")"

# ============================================================================
echo
echo "===================="
echo "Total: $((pass+fail)) — pass: $pass, fail: $fail"
SWH_DONE=1
exit $fail
