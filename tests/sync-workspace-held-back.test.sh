#!/usr/bin/env bash
# sync-workspace: a held-back edit survives a stopped run, a stopped or failed rollback and a failed copy back.
# Split from tests/sync-workspace-rollback.test.sh to keep each file under the CI per-file time cap.
# Run: bash tests/sync-workspace-held-back.test.sh
# shellcheck source=lib/sync-workspace-harness.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/sync-workspace-harness.sh"
# shellcheck source=lib/sync-workspace-hosts.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/sync-workspace-hosts.sh"

# ============================================================================
# A git stub that kills the sync run (its nearest sync-workspace.sh ancestor) at its first merge.
_stop_at_merge_stub() {
  mkdir -p "$T_ROOT/bin"
  cat > "$T_ROOT/bin/git" <<STUB
#!/bin/sh
if [ "\$1" = merge ]; then
  p=\$PPID
  while [ "\${p:-1}" -gt 1 ]; do
    case "\$(ps -o args= -p "\$p")" in *"sync-workspace.sh --vault-url"*) kill -9 "\$p"; exit 1 ;; esac
    p=\$(ps -o ppid= -p "\$p" | tr -d ' ')
  done
  exit 1
fi
exec "$(type -P git)" "\$@"
STUB
  chmod +x "$T_ROOT/bin/git"
}

echo
echo "==== Test 79: a sync stopped while an edit is held back puts it back on the next run (#5107) ===="
_held_cred_scenario t79
echo v3-peer > "$T_B/notes/credentials.json"; git -C "$T_B" commit -qam "older peer edits credentials"
SYNC_MODE=(--push-only); _sync_b
# Stop the run during the merge, after the held file was reset to HEAD's version.
_stop_at_merge_stub
SYNC_MODE=(--pull-only); _sync_a PATH="$T_ROOT/bin:$PATH"
assert_eq "setup: the stopped run left the held file at HEAD's version" "v1" "$(cat "$T_A/notes/credentials.json")"
assert_eq "setup: the edit is only in the held folder" "v2-local" "$(_held_copy)"
echo newer-other > "$T_A/notes/a.md"
# The next run puts the edit back before it merges again: an ordinary push, which does not merge.
SYNC_MODE=(--push-only); _sync_a
assert_eq "the held edit is back on disk" "v2-local" "$(cat "$T_A/notes/credentials.json")"
assert_eq "the edit made after the stop is untouched" "newer-other" "$(cat "$T_A/notes/a.md")"
assert_eq "the old manifest is cleared" "0" "$(ls "$T_A"/.git/sutando-held-back/*.list 2>/dev/null | wc -l | tr -d ' ')"
assert_eq "the vault never gets the local edit" "absent" "$(_vault_has_v2)"

echo
echo "==== Test 80: reconciling never overwrites a held file edited after the stop (#5107) ===="
_held_cred_scenario t80
echo v3-peer > "$T_B/notes/credentials.json"; git -C "$T_B" commit -qam "older peer edits credentials"
SYNC_MODE=(--push-only); _sync_b
_stop_at_merge_stub
SYNC_MODE=(--pull-only); _sync_a PATH="$T_ROOT/bin:$PATH"
echo newest > "$T_A/notes/credentials.json"
t80_alerts=$(_alerts_a)
SYNC_MODE=(--push-only); _sync_a
assert_eq "the newer edit stays on disk" "newest" "$(cat "$T_A/notes/credentials.json")"
assert_eq "the earlier edit stays in the held folder" "v2-local" "$(_held_copy)"
case "$(cat "$(ls "$T_A/results"/proactive-*.txt | sort | tail -n 1)")" in *"credentials.json"*"changed while your local edit was held back"*)
  echo "  OK: the owner is told where the earlier edit is"; pass=$((pass+1)) ;; *) echo "  FAIL: no alert naming the held file"; fail=$((fail+1)) ;; esac


echo
echo "==== Test 81: a rollback that stops after holding an edit back puts it back first (#5107) ===="
_held_cred_scenario t81
# An older peer edits the file and deletes two others: the pull's deletion tripwire refuses it.
echo v3-peer > "$T_B/notes/credentials.json"; git -C "$T_B" rm -q notes/a.md notes/b.md
git -C "$T_B" commit -qam "older peer edits credentials, deletes notes"; SYNC_MODE=(--push-only); _sync_b
mkdir -p "$T_ROOT/bin"
printf '#!/bin/sh\ncase "$*" in *-pR*) exit 1 ;; esac\nexec /bin/cp "$@"\n' > "$T_ROOT/bin/cp"; chmod +x "$T_ROOT/bin/cp"
t81_out=$(env "${t_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 PATH="$T_ROOT/bin:$PATH" bash "$SYNC" --vault-url "$T_VAULT" --pull-only 2>&1) || true
assert_eq "the stopped rollback put the held edit back before stopping" "v2-local" "$(cat "$T_A/notes/credentials.json")"
case "$t81_out" in *"did not finish"*"held-back edits under"*) echo "  OK: the stop names the held folder"; pass=$((pass+1)) ;;
  *) echo "  FAIL: stop message: $t81_out"; fail=$((fail+1)) ;; esac
env "${t_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 bash "$SYNC" --vault-url "$T_VAULT" --push-only >/dev/null 2>&1 || true
assert_eq "the held edit is back on disk" "v2-local" "$(cat "$T_A/notes/credentials.json")"
assert_eq "the vault never gets the local edit" "absent" "$(_vault_has_v2)"

echo
echo "==== Test 82: a held-back edit to a file with a non-ASCII name is set aside too (#5107) ===="
_two_hosts t82 "$PUB_REPO"
SYNC_MODE=(--pull-only); _sync_a; SYNC_MODE=(--push-only); _sync_a
echo v1 > "$T_A/notes/café-token.json"; git -C "$T_A" add -f "notes/café-token.json"; git -C "$T_A" commit -qm "pre-guard token"
_sync_a; SYNC_MODE=(--default); _sync_b
echo v2-local > "$T_A/notes/café-token.json"; _sync_a
echo v3-peer > "$T_B/notes/café-token.json"; git -C "$T_B" commit -qam "older peer edits token"
echo other > "$T_B/notes/other.md"; _sync_b
_sync_a
assert_eq "this host gets the peer's other changes" "other" "$(cat "$T_A/notes/other.md" 2>/dev/null || echo missing)"
assert_eq "the local edit is kept in the held-back folder" "v2-local" "$(cat "$T_A"/.git/sutando-held-back/*/notes/café-token.json 2>/dev/null || echo none)"


echo
echo "==== Test 83: holding edits back that fails part way leaves the edit on disk and merges nothing (#5107) ===="
_held_cred_scenario t83
echo v3-peer > "$T_B/notes/credentials.json"; git -C "$T_B" commit -qam "older peer edits credentials"
echo other > "$T_B/notes/other.md"; SYNC_MODE=(--push-only); _sync_b
mkdir -p "$T_ROOT/bin"
printf '#!/bin/sh\nif [ "$1" = checkout ]; then for a in "$@"; do case "$a" in *credentials.json) exit 1 ;; esac; done; fi\nexec "%s" "$@"\n' "$(type -P git)" > "$T_ROOT/bin/git"; chmod +x "$T_ROOT/bin/git"
t83_rc=0; env "${t_a[@]}" PATH="$T_ROOT/bin:$PATH" bash "$SYNC" --vault-url "$T_VAULT" --pull-only >/dev/null 2>&1 || t83_rc=$?
assert_eq "the pull stops" "nonzero" "$([ "$t83_rc" -ne 0 ] && echo nonzero || echo zero)"
assert_eq "the edit is still on disk" "v2-local" "$(cat "$T_A/notes/credentials.json")"
assert_eq "nothing was merged" "missing" "$(cat "$T_A/notes/other.md" 2>/dev/null || echo missing)"
assert_eq "no manifest is left behind" "0" "$(ls "$T_A"/.git/sutando-held-back/*.list 2>/dev/null | wc -l | tr -d ' ')"
SYNC_MODE=(--default); _sync_a
assert_eq "the next sync gets the peer's changes" "other" "$(cat "$T_A/notes/other.md" 2>/dev/null || echo missing)"
assert_eq "and keeps the local edit in the held folder" "v2-local" "$(_held_copy)"

echo
echo "==== Test 84: a held-back edit whose copy back fails leaves the file whole and is retried (#5107) ===="
_held_cred_tripwire t84
# cp out of the held folder writes 2 bytes and fails.
cat > "$T_ROOT/bin/cp" <<'CP'
#!/bin/sh
for a in "$@"; do src="$dst"; dst="$a"; done
case "$src" in */sutando-held-back/*) head -c 2 "$src" > "$dst"; exit 1 ;; esac
exec /bin/cp "$@"
CP
chmod +x "$T_ROOT/bin/cp"
t84_rc=0; env "${t_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 PATH="$T_ROOT/bin:$PATH" bash "$SYNC" --vault-url "$T_VAULT" --pull-only >/dev/null 2>&1 || t84_rc=$?
assert_eq "the pull reports failure" "nonzero" "$([ "$t84_rc" -ne 0 ] && echo nonzero || echo zero)"
assert_eq "the working file is whole (HEAD's version), not truncated" "v1" "$(cat "$T_A/notes/credentials.json")"
assert_eq "the manifest is kept for a retry" "1" "$(ls "$T_A"/.git/sutando-held-back/*.list 2>/dev/null | wc -l | tr -d ' ')"
env "${t_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 bash "$SYNC" --vault-url "$T_VAULT" --push-only >/dev/null 2>&1 || true
assert_eq "the retry puts the edit back" "v2-local" "$(cat "$T_A/notes/credentials.json")"
assert_eq "and clears the manifest" "0" "$(ls "$T_A"/.git/sutando-held-back/*.list 2>/dev/null | wc -l | tr -d ' ')"

echo
echo "==== Test 85: a rollback whose reset fails keeps held edits for after the rollback finishes (#5107) ===="
_held_cred_tripwire t85
printf '#!/bin/sh\n[ "$1" = reset ] && [ "$2" = --hard ] && exit 1\nexec "%s" "$@"\n' "$(type -P git)" > "$T_ROOT/bin/git"; chmod +x "$T_ROOT/bin/git"
env "${t_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 PATH="$T_ROOT/bin:$PATH" bash "$SYNC" --vault-url "$T_VAULT" --pull-only >/dev/null 2>&1 || true
assert_eq "the manifest is kept while HEAD is still on the refused merge" "1" "$(ls "$T_A"/.git/sutando-held-back/*.list 2>/dev/null | wc -l | tr -d ' ')"
env "${t_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 bash "$SYNC" --vault-url "$T_VAULT" --push-only >/dev/null 2>&1 || true
assert_eq "once the rollback finishes, the edit is back" "v2-local" "$(cat "$T_A/notes/credentials.json")"
assert_eq "the refused peer deletion is not published" "present" \
  "$(git --git-dir="$T_VAULT" cat-file -e "$T_BR_A:notes/a.md" 2>/dev/null && echo present || echo gone)"


echo
echo "==== Test 86: held files named like each other's temp names all survive (#5107) ===="
_two_hosts t86 "$PUB_REPO"
SYNC_MODE=(--pull-only); _sync_a; SYNC_MODE=(--push-only); _sync_a
for _f in a.bin a.bin.restore a.bin.tmp; do echo s > "$T_A/notes/$_f"; done
_sync_a; SYNC_MODE=(--default); _sync_b
# Grown past the cap on A, so the size guard holds each edit back.
for _f in a.bin a.bin.restore a.bin.tmp; do head -c 2097152 /dev/urandom > "$T_A/notes/$_f"; done
t86_want="$(cd "$T_A/notes" && git hash-object a.bin a.bin.restore a.bin.tmp | tr '\n' ' ')"
_sync_a SUTANDO_SYNC_MAX_FILE_MB=1
# The peer edits all three and deletes two notes, so the pull is rolled back and each edit put back.
for _f in a.bin a.bin.restore a.bin.tmp; do echo p > "$T_B/notes/$_f"; done
git -C "$T_B" rm -q notes/a.md notes/b.md; git -C "$T_B" commit -qam "peer edits"; SYNC_MODE=(--push-only); _sync_b
env "${t_a[@]}" SUTANDO_SYNC_MAX_FILE_MB=1 SUTANDO_SYNC_MAX_DELETE=1 bash "$SYNC" --vault-url "$T_VAULT" --pull-only >/dev/null 2>&1 || true
assert_eq "all three edits are back on disk" "$t86_want" "$(cd "$T_A/notes" && git hash-object a.bin a.bin.restore a.bin.tmp | tr '\n' ' ')"

echo
echo "==== Test 87: a copy back and its retry list both failing keep the manifest for the next run (#5107) ===="
_held_cred_tripwire t87
# cp out of the held folder fails, and the retry list then points nowhere, so each write to it fails.
cat > "$T_ROOT/bin/cp" <<'CP'
#!/bin/sh
for a in "$@"; do src="$dst"; dst="$a"; done
case "$src" in */sutando-held-back/*)
  rest="${src#*/sutando-held-back/}"; h="${src%%/sutando-held-back/*}/sutando-held-back/${rest%%/*}"
  rm -f "$h.list.retry"; ln -s /nonexistent-dir/retry "$h.list.retry"; exit 1 ;;
esac
exec /bin/cp "$@"
CP
chmod +x "$T_ROOT/bin/cp"
t87_rc=0; env "${t_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 PATH="$T_ROOT/bin:$PATH" bash "$SYNC" --vault-url "$T_VAULT" >/dev/null 2>&1 || t87_rc=$?
assert_eq "the default sync exits 4" "4" "$t87_rc"
assert_eq "the manifest survives" "1" "$(ls "$T_A"/.git/sutando-held-back/*.list 2>/dev/null | wc -l | tr -d ' ')"
assert_eq "the held copy survives" "v2-local" "$(_held_copy)"
assert_eq "the owner is alerted, naming the held folder" "1" "$(grep -l 'not back on disk yet; it is safe in .*sutando-held-back/' "$T_A"/results/proactive-* 2>/dev/null | wc -l | tr -d ' ')"
t87_rc=0; env "${t_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 bash "$SYNC" --vault-url "$T_VAULT" --push-only >/dev/null 2>&1 || t87_rc=$?
assert_eq "the next healthy run puts the edit back" "v2-local" "$(cat "$T_A/notes/credentials.json")"
assert_eq "and exits 0" "0" "$t87_rc"
assert_eq "and clears the manifest" "0" "$(ls "$T_A"/.git/sutando-held-back/*.list 2>/dev/null | wc -l | tr -d ' ')"

# ============================================================================
echo
echo "===================="
echo "Total: $((pass+fail)) — pass: $pass, fail: $fail"
SWH_DONE=1
exit $fail
