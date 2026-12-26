#!/usr/bin/env bash
# sync-workspace: --recover-oversize on files a peer created while stuck, in every sync order (refusal and --set-aside).
# Split from tests/sync-workspace.test.sh to keep each file under the CI per-file time cap.
# Run: bash tests/sync-workspace-recover-matrix.test.sh
# shellcheck source=lib/sync-workspace-harness.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/sync-workspace-harness.sh"
# shellcheck source=lib/sync-workspace-hosts.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/sync-workspace-hosts.sh"

for _order in "A B" "B A"; do for _bedit in yes no; do
t61_id="t61${_order// /}$_bedit"
if [ "$_bedit" = yes ]; then t61_peer=botB3; else t61_peer=bot0; fi
echo
echo "==== Test 61 (sync order $_order, later peer edit: $_bedit): recovery stops on files a peer created while stuck, and the documented route reaches the right result (#5107) ===="
_t61_scenario "$t61_id" "$_bedit"
t61_head=$(git -C "$T_A" rev-parse HEAD); t61_alerts=$(_alerts_a); t61_tipA=$(git --git-dir="$T_VAULT" rev-parse "$T_BR_A")
t61_rc=0; t61_out=$(env "${t_a[@]}" SUTANDO_SYNC_MAX_FILE_MB=1 bash "$SYNC" --vault-url "$T_VAULT" --recover-oversize 2>&1) || t61_rc=$?
assert_eq "(a) recovery stops" "nonzero" "$([ "$t61_rc" -ne 0 ] && echo nonzero || echo zero)"
assert_eq "(a) and changes nothing" "$t61_head" "$(git -C "$T_A" rev-parse HEAD)"
case "$t61_out" in *notes/n.md*notes/d.md*|*notes/d.md*notes/n.md*) echo "  OK: (a) it names both files"; pass=$((pass+1)) ;;
  *) echo "  FAIL: (a) files not named: $t61_out"; fail=$((fail+1)) ;; esac
assert_eq "(a) the owner gets an alert" "$((t61_alerts + 1))" "$(_alerts_a)"
assert_eq "(a) the refusal leaves no scratch folder" "absent" "$([ -e "$T_A/.git/sutando-recover.build" ] && echo present || echo absent)"
_sync_order "$_order"
assert_eq "(a) after a later sync, the peer keeps its version" "$(printf 'top0\nmid\n%s' "$t61_peer")" "$(cat "$T_B/notes/n.md")"
assert_eq "(a) this host's vault branch is untouched" "$t61_tipA" "$(git --git-dir="$T_VAULT" rev-parse "$T_BR_A")"
# (b) The documented route: --set-aside, one sync each, the owner redoes the set-aside
# changes from the copies, then each host syncs twice.
# An earlier incident left set-aside folders holding an older copy of the same path.
mkdir -p "$T_A/.git/sutando-set-aside/notes" "$T_A/.git/sutando-set-aside/earlier-incident/notes"
echo stale > "$T_A/.git/sutando-set-aside/notes/n.md"; echo stale > "$T_A/.git/sutando-set-aside/earlier-incident/notes/n.md"
t61_rc=0; t61_out=$(env "${t_a[@]}" SUTANDO_SYNC_MAX_FILE_MB=1 bash "$SYNC" --vault-url "$T_VAULT" --recover-oversize --set-aside 2>&1) || t61_rc=$?
assert_eq "(b) --set-aside recovers" "0" "$t61_rc"
assert_eq "(b) this run keeps its own copy of this host's version" "1" \
  "$(grep -l '^topA' "$T_A"/.git/sutando-set-aside/*/notes/n.md 2>/dev/null | wc -l | tr -d ' ')"
assert_eq "(b) the earlier incident's copies are untouched" "stale stale" \
  "$(cat "$T_A/.git/sutando-set-aside/notes/n.md") $(cat "$T_A/.git/sutando-set-aside/earlier-incident/notes/n.md")"
case "$t61_out" in *"edit again:   notes/n.md"*"delete again: notes/d.md"*|*"delete again: notes/d.md"*"edit again:   notes/n.md"*)
  echo "  OK: (b) the closing message lists each file to edit or delete again"; pass=$((pass+1)) ;;
  *) echo "  FAIL: (b) closing message: $t61_out"; fail=$((fail+1)) ;; esac
_sync_order "$_order"
sed 's/^top0$/topA/' "$T_A/notes/n.md" > "$T_A/n.tmp" && mv "$T_A/n.tmp" "$T_A/notes/n.md"; rm -f "$T_A/notes/d.md"
_sync_order "$_order"; _sync_order "$_order"
t61_want="$(printf 'topA\nmid\n%s' "$t61_peer")"
assert_eq "(b) this host ends on the control result" "$t61_want" "$(cat "$T_A/notes/n.md")"
assert_eq "(b) the vault holds the control result" "$t61_want" "$(git --git-dir="$T_VAULT" show "$T_BR_A:notes/n.md" 2>/dev/null || echo missing)"
assert_eq "(b) the peer ends on the control result" "$t61_want" "$(cat "$T_B/notes/n.md")"
assert_eq "(b) the redone deletion holds here" "absent" "$([ -e "$T_A/notes/d.md" ] && echo present || echo absent)"
assert_eq "(b) and in the vault" "absent" "$(git --git-dir="$T_VAULT" cat-file -e "$T_BR_A:notes/d.md" 2>/dev/null && echo present || echo absent)"
assert_eq "(b) and on the peer" "absent" "$([ -e "$T_B/notes/d.md" ] && echo present || echo absent)"
assert_eq "(b) this host's other edit reaches the vault" "edit" "$(git --git-dir="$T_VAULT" show "$T_BR_A:notes/e.md" 2>/dev/null || echo missing)"
assert_eq "(b) the over-cap blob never reaches the vault" "absent" \
  "$(git --git-dir="$T_VAULT" cat-file -e "$t61_big" 2>/dev/null && echo present || echo absent)"
done; done

# ============================================================================
echo
echo "===================="
echo "Total: $((pass+fail)) — pass: $pass, fail: $fail"
SWH_DONE=1
exit $fail
