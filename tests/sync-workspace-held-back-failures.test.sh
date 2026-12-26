#!/usr/bin/env bash
# sync-workspace: a held-back edit survives a failing copy back or reset.
# Split from tests/sync-workspace-held-back.test.sh to keep each file under the CI per-file time cap.
# Run: bash tests/sync-workspace-held-back-failures.test.sh
# shellcheck source=lib/sync-workspace-harness.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/sync-workspace-harness.sh"
# shellcheck source=lib/sync-workspace-hosts.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/sync-workspace-hosts.sh"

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
