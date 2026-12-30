#!/usr/bin/env bash
# sync-workspace: a stuck vault (unpushed commits over the size cap) alerts once, and --recover-oversize fixes it safely.
# Split from tests/sync-workspace.test.sh to keep each file under the CI per-file time cap.
# Run: bash tests/sync-workspace-recover.test.sh
# shellcheck source=lib/sync-workspace-harness.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/sync-workspace-harness.sh"
# shellcheck source=lib/sync-workspace-hosts.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/sync-workspace-hosts.sh"

echo
echo "==== Test 47: a stuck vault alerts once, pushes nothing, and the alerted command recovers it (#5107) ===="
_two_hosts t47 "$PUB_REPO"
SYNC_MODE=(--push-only); _sync_a
echo v1 > "$T_B/notes/p.md"; _sync_b
SYNC_MODE=(--pull-only); _sync_a
_precommit_big_a notes/huge.bin
t47_big=$(git -C "$T_A" rev-parse HEAD:notes/huge.bin)
t47_head=$(git -C "$T_A" rev-parse HEAD); t47_index=$(git -C "$T_A" write-tree)
t47_tip=$(git --git-dir="$T_VAULT" rev-parse "$T_BR_A")
SYNC_MODE=(--push-only)
_sync_a SUTANDO_SYNC_MAX_FILE_MB=1 T46_PUBLISH_FAIL=1
assert_eq "an alert whose queue write failed is not marked sent" "0" "$(_alerts_a)"
_sync_a SUTANDO_SYNC_MAX_FILE_MB=1; _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
assert_eq "a stuck vault alerts the owner once" "1" "$(_alerts_a)"
assert_eq "a stuck vault pushes nothing" "$t47_tip" "$(git --git-dir="$T_VAULT" rev-parse "$T_BR_A")"
assert_eq "HEAD is unchanged" "$t47_head" "$(git -C "$T_A" rev-parse HEAD)"
assert_eq "the index is unchanged" "$t47_index" "$(git -C "$T_A" write-tree)"
case "$(tail -n 1 "$(ls "$T_A/results"/proactive-*.txt | tail -n 1)")" in
  "bash "*"/scripts/sync-workspace.sh --recover-oversize") echo "  OK: the alert gives the recovery command"; pass=$((pass+1)) ;;
  *) echo "  FAIL: unexpected recovery command"; fail=$((fail+1)) ;; esac
SYNC_MODE=(--recover-oversize --dry-run); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
assert_eq "a recovery dry run changes nothing" "$t47_head" "$(git -C "$T_A" rev-parse HEAD)"
# Staged but not committed, and different on disk: recovery must refuse rather than drop it.
echo staged > "$T_A/notes/s.md"; git -C "$T_A" add -f notes/s.md; echo disk > "$T_A/notes/s.md"
SYNC_MODE=(--recover-oversize); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
assert_eq "recovery refuses with staged changes: HEAD unchanged" "$t47_head" "$(git -C "$T_A" rev-parse HEAD)"
assert_eq "recovery refuses with staged changes: the staged version is kept" "staged" "$(git -C "$T_A" show :notes/s.md)"
git -C "$T_A" commit -qm "local commit"
_sync_a SUTANDO_SYNC_MAX_FILE_MB=1
SYNC_MODE=(--pull-only); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
SYNC_MODE=(--push-only); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
assert_eq "after recovery the small edit reaches the vault" "edit" \
  "$(git --git-dir="$T_VAULT" show "$T_BR_A:notes/e.md" 2>/dev/null || echo missing)"
assert_eq "after recovery the merged peer file is still there" "v1" \
  "$(git --git-dir="$T_VAULT" show "$T_BR_A:notes/p.md" 2>/dev/null || echo missing)"
assert_eq "the push is a fast-forward" "yes" \
  "$(git --git-dir="$T_VAULT" merge-base --is-ancestor "$t47_tip" "$T_BR_A" && echo yes || echo no)"
assert_eq "the over-cap blob never reaches the vault" "absent" \
  "$(git --git-dir="$T_VAULT" cat-file -e "$t47_big" 2>/dev/null && echo present || echo absent)"
assert_eq "the over-cap file stays on disk" "$t47_big" "$(git hash-object "$T_A/notes/huge.bin")"

echo
echo "==== Test 48: a stuck vault with no host branch yet alerts, and its command recovers it (#5107) ===="
_two_hosts t48 "$PUB_REPO"
git --git-dir="$T_VAULT" update-ref -d "refs/heads/$T_BR_A"
git -C "$T_A" for-each-ref --format='%(refname)' refs/remotes/ | xargs -n1 git -C "$T_A" update-ref -d 2>/dev/null || true
_precommit_big_a notes/huge.bin
t48_big=$(git -C "$T_A" rev-parse HEAD:notes/huge.bin); t48_head=$(git -C "$T_A" rev-parse HEAD)
SYNC_MODE=(--push-only); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1; _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
assert_eq "a stuck first push alerts once" "1" "$(_alerts_a)"
assert_eq "no host branch is created" "none" \
  "$(git --git-dir="$T_VAULT" rev-parse -q --verify "refs/heads/$T_BR_A" >/dev/null && echo some || echo none)"
assert_eq "HEAD is unchanged" "$t48_head" "$(git -C "$T_A" rev-parse HEAD)"
SYNC_MODE=(--recover-oversize); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
SYNC_MODE=(--pull-only); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
SYNC_MODE=(--push-only); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
assert_eq "after recovery the small edit reaches the vault" "edit" \
  "$(git --git-dir="$T_VAULT" show "$T_BR_A:notes/e.md" 2>/dev/null || echo missing)"
assert_eq "the over-cap blob never reaches the vault" "absent" \
  "$(git --git-dir="$T_VAULT" cat-file -e "$t48_big" 2>/dev/null && echo present || echo absent)"
assert_eq "the over-cap file stays on disk" "$t48_big" "$(git hash-object "$T_A/notes/huge.bin")"

echo
echo "==== Test 51: recovery leaves a peer change merged while stuck to the next pull, so the peer's newer edit wins (#5107) ===="
_two_hosts t51 "$PUB_REPO"
echo v1 > "$T_B/notes/my x.md"; SYNC_MODE=(--push-only); _sync_b
SYNC_MODE=(--pull-only); _sync_a; SYNC_MODE=(--push-only); _sync_a
_precommit_big_a notes/huge.bin
echo v2 > "$T_B/notes/my x.md"; SYNC_MODE=(--push-only); _sync_b
SYNC_MODE=(--pull-only); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1; SYNC_MODE=(--push-only); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
echo v3 > "$T_B/notes/my x.md"; SYNC_MODE=(--push-only); _sync_b
SYNC_MODE=(--recover-oversize); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
SYNC_MODE=(--pull-only); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1; SYNC_MODE=(--push-only); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
SYNC_MODE=(--pull-only); _sync_b
assert_eq "this host ends on the peer's newer edit" "v3" "$(cat "$T_A/notes/my x.md")"
assert_eq "the vault holds the peer's newer edit" "v3" "$(git --git-dir="$T_VAULT" show "$T_BR_A:notes/my x.md" 2>/dev/null || echo missing)"
assert_eq "the peer keeps its own newer edit" "v3" "$(cat "$T_B/notes/my x.md")"
assert_eq "this host's own edit is pushed" "edit" "$(git --git-dir="$T_VAULT" show "$T_BR_A:notes/e.md" 2>/dev/null || echo missing)"

echo
echo "==== Test 55: the stuck alert fires again for a later stuck state after the vault caught up (#5107) ===="
_two_hosts t55 "$PUB_REPO"
t55_tip=$(git -C "$T_A" rev-parse HEAD)
_big_only_a() { head -c 2097152 /dev/urandom > "$T_A/$1"; git -C "$T_A" add -f "$1"; git -C "$T_A" commit -qm big; }
_big_only_a notes/huge.bin
SYNC_MODE=(--push-only); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
# The owner fixes it by hand; the next tick finds the vault up to date and pushes nothing.
git -C "$T_A" reset -q "$t55_tip"
_sync_a SUTANDO_SYNC_MAX_FILE_MB=1
_big_only_a notes/huge2.bin
_sync_a SUTANDO_SYNC_MAX_FILE_MB=1
assert_eq "a second stuck state alerts again" "2" "$(_alerts_a)"

echo
echo "==== Test 58: a recovery that stopped part way finishes on the next run, and a normal sync waits for it (#5107) ===="
_two_hosts t58 "$PUB_REPO"
echo v1 > "$T_B/notes/p.md"; SYNC_MODE=(--push-only); _sync_b
SYNC_MODE=(--pull-only); _sync_a; SYNC_MODE=(--push-only); _sync_a
_precommit_big_a notes/huge.bin
t58_big=$(git -C "$T_A" rev-parse HEAD:notes/huge.bin)
echo v2 > "$T_B/notes/p.md"; SYNC_MODE=(--push-only); _sync_b
SYNC_MODE=(--pull-only); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1; SYNC_MODE=(--push-only); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
t58_tip=$(git --git-dir="$T_VAULT" rev-parse "$T_BR_A")
mkdir -p "$T_ROOT/bin"
printf '#!/bin/sh\ncase "$*" in *recover-oversize*) exit 1 ;; esac\nexec "%s" "$@"\n' "$(type -P git)" > "$T_ROOT/bin/git"; chmod +x "$T_ROOT/bin/git"
SYNC_MODE=(--recover-oversize); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1 PATH="$T_ROOT/bin:$PATH"
assert_file_exists "the stopped recovery is recorded" "$T_A/.git/sutando-recover/old"
t58_head=$(git -C "$T_A" rev-parse HEAD)
for _m in --push-only --pull-only; do
  SYNC_MODE=("$_m"); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
  assert_eq "$_m commits nothing over a half-built recovery" "$t58_head" "$(git -C "$T_A" rev-parse HEAD)"
done
SYNC_MODE=(--default); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
assert_eq "a normal sync does not push a half-built recovery" "$t58_tip" "$(git --git-dir="$T_VAULT" rev-parse "$T_BR_A")"
SYNC_MODE=(--recover-oversize); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
SYNC_MODE=(--default); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
assert_eq "the peer change merged while stuck is not undone" "v2" \
  "$(git --git-dir="$T_VAULT" show "$T_BR_A:notes/p.md" 2>/dev/null || echo missing)"
assert_eq "the retry pushes this host's edit" "edit" "$(git --git-dir="$T_VAULT" show "$T_BR_A:notes/e.md" 2>/dev/null || echo missing)"
assert_eq "the over-cap blob never reaches the vault" "absent" \
  "$(git --git-dir="$T_VAULT" cat-file -e "$t58_big" 2>/dev/null && echo present || echo absent)"
assert_eq "the over-cap file stays on disk" "$t58_big" "$(git hash-object "$T_A/notes/huge.bin")"

echo
echo "==== Test 59: both hosts edit one file while stuck; recovery keeps the peer's newer edit (#5107) ===="
_two_hosts t59 "$PUB_REPO"
printf 'L%s\n' 1 2 3 4 5 6 7 8 > "$T_B/notes/shared.md"; SYNC_MODE=(--push-only); _sync_b
SYNC_MODE=(--pull-only); _sync_a; SYNC_MODE=(--push-only); _sync_a
sed 's/^L1$/A1/' "$T_A/notes/shared.md" > "$T_A/s.tmp" && mv "$T_A/s.tmp" "$T_A/notes/shared.md"
git -C "$T_A" add notes/shared.md; _precommit_big_a notes/huge.bin
sed 's/^L8$/B2/' "$T_B/notes/shared.md" > "$T_B/s.tmp" && mv "$T_B/s.tmp" "$T_B/notes/shared.md"; SYNC_MODE=(--push-only); _sync_b
SYNC_MODE=(--pull-only); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1; SYNC_MODE=(--push-only); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
sed 's/^B2$/B3/' "$T_B/notes/shared.md" > "$T_B/s.tmp" && mv "$T_B/s.tmp" "$T_B/notes/shared.md"; SYNC_MODE=(--push-only); _sync_b
SYNC_MODE=(--recover-oversize); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
SYNC_MODE=(--pull-only); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1; SYNC_MODE=(--push-only); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
SYNC_MODE=(--pull-only); _sync_b
t59_want="$(printf 'A1\nL2\nL3\nL4\nL5\nL6\nL7\nB3')"
assert_eq "this host has its own line and the peer's newer line" "$t59_want" "$(cat "$T_A/notes/shared.md")"
assert_eq "the vault has both" "$t59_want" "$(git --git-dir="$T_VAULT" show "$T_BR_A:notes/shared.md" 2>/dev/null || echo missing)"
assert_eq "the peer has both" "$t59_want" "$(cat "$T_B/notes/shared.md")"
assert_eq "the over-cap file stays on disk" "present" "$([ -f "$T_A/notes/huge.bin" ] && echo present || echo absent)"

echo
echo "==== Test 62: recovery keeps an uncommitted edit to a file it would otherwise update (#5107) ===="
_two_hosts t62 "$PUB_REPO"
SYNC_MODE=(--pull-only); _sync_a; SYNC_MODE=(--push-only); _sync_a
echo v1 > "$T_B/notes/p.md"; _sync_b
SYNC_MODE=(--pull-only); _sync_a
_precommit_big_a notes/huge.bin
SYNC_MODE=(--push-only); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
echo local > "$T_A/notes/p.md"
SYNC_MODE=(--recover-oversize); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
assert_eq "the uncommitted edit is kept" "local" "$(cat "$T_A/notes/p.md" 2>/dev/null || echo missing)"

echo
echo "==== Test 63: recovery refuses when the vault branch moved on elsewhere (#5107) ===="
_two_hosts t63 "$PUB_REPO"
SYNC_MODE=(--pull-only); _sync_a; SYNC_MODE=(--push-only); _sync_a
_precommit_big_a notes/huge.bin
SYNC_MODE=(--push-only); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
t63_clone="$T_ROOT/clone"; git clone -q "$T_VAULT" "$t63_clone" 2>/dev/null
git -C "$t63_clone" checkout -q -b adv "origin/$T_BR_A"
echo other > "$t63_clone/other.md"; git -C "$t63_clone" add other.md
git -C "$t63_clone" -c user.name=t -c user.email=t@t commit -qm other
git -C "$t63_clone" push -q origin "HEAD:refs/heads/$T_BR_A"
t63_tip=$(git --git-dir="$T_VAULT" rev-parse "$T_BR_A"); t63_head=$(git -C "$T_A" rev-parse HEAD)
SYNC_MODE=(--recover-oversize); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
assert_eq "the vault branch is left alone" "$t63_tip" "$(git --git-dir="$T_VAULT" rev-parse "$T_BR_A")"
assert_eq "HEAD is unchanged" "$t63_head" "$(git -C "$T_A" rev-parse HEAD)"

echo
echo "==== Test 64: recovery never deletes another host's file (#5107) ===="
T64_REPO="$TEST_ROOT/t64-repo"; cp -R "$PUB_REPO" "$T64_REPO"
python3 - "$T64_REPO/sutando.config.json" <<'PY'
import json, sys
c = json.load(open(sys.argv[1])); c["vault"]["sync"]["include"].append("hosts/*/")
json.dump(c, open(sys.argv[1], "w"))
PY
# The config is read beside the script, so run this repo's copy.
T64_SYNC_SAVED="$SYNC"; SYNC="$T64_REPO/scripts/sync-workspace.sh"
_two_hosts t64 "$T64_REPO"
mkdir -p "$T_B/hosts/t64hostB"; echo f > "$T_B/hosts/t64hostB/f.md"; SYNC_MODE=(--push-only); _sync_b
SYNC_MODE=(--pull-only); _sync_a; SYNC_MODE=(--push-only); _sync_a
_precommit_big_a notes/huge.bin
git -C "$T_A" rm -q hosts/t64hostB/f.md; git -C "$T_A" commit -qm "delete a peer's file"
SYNC_MODE=(--push-only); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
t64_head=$(git -C "$T_A" rev-parse HEAD)
SYNC_MODE=(--recover-oversize); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
assert_eq "the vault keeps the other host's file" "f" "$(git --git-dir="$T_VAULT" show "$T_BR_A:hosts/t64hostB/f.md" 2>/dev/null || echo missing)"
assert_eq "HEAD is unchanged" "$t64_head" "$(git -C "$T_A" rev-parse HEAD)"
SYNC="$T64_SYNC_SAVED"

echo
echo "==== Test 65: recovery refuses to publish a credential file an unpushed commit holds (#5107) ===="
_two_hosts t65 "$PUB_REPO"
SYNC_MODE=(--pull-only); _sync_a; SYNC_MODE=(--push-only); _sync_a
echo '{"k":1}' > "$T_A/notes/credentials.json"; git -C "$T_A" add -f notes/credentials.json
_precommit_big_a notes/huge.bin
t65_head=$(git -C "$T_A" rev-parse HEAD); t65_tip=$(git --git-dir="$T_VAULT" rev-parse "$T_BR_A")
t65_rc=0; t65_out=$(env "${t_a[@]}" SUTANDO_SYNC_MAX_FILE_MB=1 bash "$SYNC" --vault-url "$T_VAULT" --recover-oversize 2>&1) || t65_rc=$?
assert_eq "recovery stops" "nonzero" "$([ "$t65_rc" -ne 0 ] && echo nonzero || echo zero)"
case "$t65_out" in *notes/credentials.json*) echo "  OK: it names the file"; pass=$((pass+1)) ;;
  *) echo "  FAIL: file not named: $t65_out"; fail=$((fail+1)) ;; esac
assert_eq "and changes nothing" "$t65_head" "$(git -C "$T_A" rev-parse HEAD)"
assert_eq "the vault is untouched" "$t65_tip" "$(git --git-dir="$T_VAULT" rev-parse "$T_BR_A")"
# The route the alert gives: untrack, commit, recover again.
git -C "$T_A" rm -q --cached -- notes/credentials.json && git -C "$T_A" commit -qm 'untrack credentials'
t65_rc=0; env "${t_a[@]}" SUTANDO_SYNC_MAX_FILE_MB=1 bash "$SYNC" --vault-url "$T_VAULT" --recover-oversize >/dev/null 2>&1 || t65_rc=$?
assert_eq "after untracking, recovery succeeds" "0" "$t65_rc"
assert_eq "the vault never gets the credential file" "missing" "$(git --git-dir="$T_VAULT" show "$T_BR_A:notes/credentials.json" 2>/dev/null || echo missing)"
assert_eq "this host's other edit reaches the vault" "edit" "$(git --git-dir="$T_VAULT" show "$T_BR_A:notes/e.md" 2>/dev/null || echo missing)"
assert_eq "the credential file stays on disk" '{"k":1}' "$(cat "$T_A/notes/credentials.json" 2>/dev/null || echo missing)"
for _i in 1 2; do
  SYNC_MODE=(--default); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
  assert_eq "later sync $_i keeps the credential file out of the vault" "missing" \
    "$(git --git-dir="$T_VAULT" show "$T_BR_A:notes/credentials.json" 2>/dev/null || echo missing)"
done

echo
echo "==== Test 66: a replay conflict names the path, and --set-aside gets through (#5107) ===="
_two_hosts t66 "$PUB_REPO"
printf 'v0\0' > "$T_B/notes/b.bin"; SYNC_MODE=(--push-only); _sync_b
SYNC_MODE=(--pull-only); _sync_a; SYNC_MODE=(--push-only); _sync_a
_precommit_big_a notes/huge.bin
SYNC_MODE=(--push-only); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
printf 'v1\0' > "$T_B/notes/b.bin"; _sync_b
SYNC_MODE=(--pull-only); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
printf 'v2\0' > "$T_A/notes/b.bin"; SYNC_MODE=(--push-only); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
t66_head=$(git -C "$T_A" rev-parse HEAD)
t66_rc=0; t66_out=$(env "${t_a[@]}" SUTANDO_SYNC_MAX_FILE_MB=1 bash "$SYNC" --vault-url "$T_VAULT" --recover-oversize 2>&1) || t66_rc=$?
assert_eq "recovery stops" "nonzero" "$([ "$t66_rc" -ne 0 ] && echo nonzero || echo zero)"
assert_eq "and changes nothing" "$t66_head" "$(git -C "$T_A" rev-parse HEAD)"
case "$t66_out" in *"conflict"*notes/b.bin*) echo "  OK: it names the conflicting file"; pass=$((pass+1)) ;;
  *) echo "  FAIL: conflicting file not named: $t66_out"; fail=$((fail+1)) ;; esac
t66_rc=0; env "${t_a[@]}" SUTANDO_SYNC_MAX_FILE_MB=1 bash "$SYNC" --vault-url "$T_VAULT" --recover-oversize --set-aside >/dev/null 2>&1 || t66_rc=$?
assert_eq "--set-aside recovers" "0" "$t66_rc"
_sync_order "A B"; _sync_order "A B"
assert_eq "the peer keeps its version" "$(printf 'v1\0' | git hash-object --stdin)" "$(git hash-object "$T_B/notes/b.bin")"
assert_eq "this host gets the peer's version" "$(printf 'v1\0' | git hash-object --stdin)" "$(git hash-object "$T_A/notes/b.bin")"
assert_eq "this host's version is set aside" "$(printf 'v2\0' | git hash-object --stdin)" "$(git hash-object "$T_A"/.git/sutando-set-aside/*/notes/b.bin 2>/dev/null || echo missing)"
assert_eq "this host's other edit reaches the vault" "edit" "$(git --git-dir="$T_VAULT" show "$T_BR_A:notes/e.md" 2>/dev/null || echo missing)"

echo
echo "==== Test 67: --set-aside never loses an uncommitted edit, even with an earlier copy at the same path (#5107) ===="
_t61_scenario t67 yes
mkdir -p "$T_A/.git/sutando-set-aside/earlier/notes" "$T_A/.git/sutando-set-aside/notes"
echo old-copy > "$T_A/.git/sutando-set-aside/earlier/notes/n.md"; echo old-copy > "$T_A/.git/sutando-set-aside/notes/n.md"
printf 'newer\nmid\nbot0\n' > "$T_A/notes/n.md"
t67_head=$(git -C "$T_A" rev-parse HEAD)
t67_rc=0; t67_out=$(env "${t_a[@]}" SUTANDO_SYNC_MAX_FILE_MB=1 bash "$SYNC" --vault-url "$T_VAULT" --recover-oversize --set-aside 2>&1) || t67_rc=$?
assert_eq "--set-aside stops on an uncommitted edit to a named file" "nonzero" "$([ "$t67_rc" -ne 0 ] && echo nonzero || echo zero)"
case "$t67_out" in *"uncommitted"*notes/n.md*) echo "  OK: it names the file"; pass=$((pass+1)) ;;
  *) echo "  FAIL: not named: $t67_out"; fail=$((fail+1)) ;; esac
assert_eq "the edit is still on disk" "newer" "$(head -n 1 "$T_A/notes/n.md")"
assert_eq "and nothing changed" "$t67_head" "$(git -C "$T_A" rev-parse HEAD)"
# As told: a normal sync commits it, then --set-aside again.
SYNC_MODE=(--push-only); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
t67_rc=0; env "${t_a[@]}" SUTANDO_SYNC_MAX_FILE_MB=1 bash "$SYNC" --vault-url "$T_VAULT" --recover-oversize --set-aside >/dev/null 2>&1 || t67_rc=$?
assert_eq "then --set-aside recovers" "0" "$t67_rc"
t67_saved=$(grep -rlx newer "$T_A/.git/sutando-set-aside" 2>/dev/null | grep -v '/earlier/' | grep -c 'notes/n.md$' || true)
assert_eq "this run's copy holds the edit" "1" "$t67_saved"
assert_eq "the earlier copies are untouched" "old-copy old-copy" \
  "$(cat "$T_A/.git/sutando-set-aside/earlier/notes/n.md") $(cat "$T_A/.git/sutando-set-aside/notes/n.md")"


echo
echo "==== Test 71: recovery refuses a credential-shaped file that became a symlink (#5107) ===="
_two_hosts t71 "$PUB_REPO"
SYNC_MODE=(--pull-only); _sync_a; SYNC_MODE=(--push-only); _sync_a
echo v0 > "$T_A/notes/x-token.json"; git -C "$T_A" add -f notes/x-token.json; git -C "$T_A" commit -qm "pre-guard token"
SYNC_MODE=(--push-only); _sync_a
echo secret > "$T_A/secret.txt"; rm "$T_A/notes/x-token.json"; ln -s ../secret.txt "$T_A/notes/x-token.json"
git -C "$T_A" add -f notes/x-token.json; _precommit_big_a notes/huge.bin
t71_rc=0; t71_out=$(env "${t_a[@]}" SUTANDO_SYNC_MAX_FILE_MB=1 bash "$SYNC" --vault-url "$T_VAULT" --recover-oversize 2>&1) || t71_rc=$?
assert_eq "recovery stops" "nonzero" "$([ "$t71_rc" -ne 0 ] && echo nonzero || echo zero)"
case "$t71_out" in *credential*notes/x-token.json*) echo "  OK: it names the file"; pass=$((pass+1)) ;;
  *) echo "  FAIL: not named: $t71_out"; fail=$((fail+1)) ;; esac

# ============================================================================
echo
echo "===================="
echo "Total: $((pass+fail)) — pass: $pass, fail: $fail"
SWH_DONE=1
exit $fail
