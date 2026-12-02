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


# Both hosts and the vault have notes/credentials.json (it got in before the guard); A then
# edits it, and the guard keeps that edit local. $1 = test id.
_held_cred_scenario() {
  _two_hosts "$1" "$PUB_REPO"
  SYNC_MODE=(--pull-only); _sync_a; SYNC_MODE=(--push-only); _sync_a
  echo v1 > "$T_A/notes/credentials.json"; git -C "$T_A" add -f notes/credentials.json; git -C "$T_A" commit -qm "pre-guard credentials"
  _sync_a
  SYNC_MODE=(--default); _sync_b
  echo v2-local > "$T_A/notes/credentials.json"; _sync_a
  t_v2=$(echo v2-local | git hash-object --stdin)
}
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
_held_copy() { cat "$T_A"/.git/sutando-held-back/*/notes/credentials.json 2>/dev/null || echo none; }
_vault_has_v2() { git --git-dir="$T_VAULT" cat-file -e "$t_v2" 2>/dev/null && echo present || echo absent; }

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


# Peer edits the held file and deletes two notes, so A's pull trips the deletion tripwire.
_held_cred_tripwire() {
  _held_cred_scenario "$1"
  echo v3-peer > "$T_B/notes/credentials.json"; git -C "$T_B" rm -q notes/a.md notes/b.md
  git -C "$T_B" commit -qam "older peer edits credentials, deletes notes"; SYNC_MODE=(--push-only); _sync_b
  mkdir -p "$T_ROOT/bin"
}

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

echo
echo "==== Test 88: --push-only with a held-back edit still not back exits 4 and alerts once (#5107) ===="
_held_cred_tripwire t88
cat > "$T_ROOT/bin/cp" <<'CP'
#!/bin/sh
for a in "$@"; do src="$dst"; dst="$a"; done
case "$src" in */sutando-held-back/*) exit 1 ;; esac
exec /bin/cp "$@"
CP
chmod +x "$T_ROOT/bin/cp"
env "${t_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 PATH="$T_ROOT/bin:$PATH" bash "$SYNC" --vault-url "$T_VAULT" --pull-only >/dev/null 2>&1 || true
t88_rc=0; env "${t_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 PATH="$T_ROOT/bin:$PATH" bash "$SYNC" --vault-url "$T_VAULT" --push-only >/dev/null 2>&1 || t88_rc=$?
assert_eq "--push-only exits 4 while the edit is pending" "4" "$t88_rc"
assert_eq "the edit is still pending" "v1" "$(cat "$T_A/notes/credentials.json")"
assert_eq "one alert across both runs" "1" "$(grep -l 'not back on disk yet' "$T_A"/results/proactive-* 2>/dev/null | wc -l | tr -d ' ')"
t88_rc=0; env "${t_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 bash "$SYNC" --vault-url "$T_VAULT" --push-only >/dev/null 2>&1 || t88_rc=$?
assert_eq "once the copy back works, --push-only exits 0" "0" "$t88_rc"
assert_eq "and the edit is back" "v2-local" "$(cat "$T_A/notes/credentials.json")"

echo
echo "==== Test 89: a failed manifest write keeps the copy of an edit that did go back (#5107) ===="
_two_hosts t89 "$PUB_REPO"
SYNC_MODE=(--pull-only); _sync_a; SYNC_MODE=(--push-only); _sync_a
for _f in credentials.json token.json; do echo v1 > "$T_A/notes/$_f"; git -C "$T_A" add -f "notes/$_f"; done
git -C "$T_A" commit -qm "pre-guard credentials"; _sync_a
SYNC_MODE=(--default); _sync_b
for _f in credentials.json token.json; do echo v2-local > "$T_A/notes/$_f"; done; _sync_a
for _f in credentials.json token.json; do echo v3-peer > "$T_B/notes/$_f"; done
git -C "$T_B" rm -q notes/a.md notes/b.md; git -C "$T_B" commit -qam "peer edits both, deletes notes"; SYNC_MODE=(--push-only); _sync_b
mkdir -p "$T_ROOT/bin"
# Only credentials.json fails to go back, and the retry list then points nowhere.
cat > "$T_ROOT/bin/cp" <<'CP'
#!/bin/sh
for a in "$@"; do src="$dst"; dst="$a"; done
case "$src" in */sutando-held-back/*/credentials.json)
  rest="${src#*/sutando-held-back/}"; h="${src%%/sutando-held-back/*}/sutando-held-back/${rest%%/*}"
  rm -f "$h.list.retry"; ln -s /nonexistent-dir/retry "$h.list.retry"; exit 1 ;;
esac
exec /bin/cp "$@"
CP
chmod +x "$T_ROOT/bin/cp"
env "${t_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 PATH="$T_ROOT/bin:$PATH" bash "$SYNC" --vault-url "$T_VAULT" --pull-only >/dev/null 2>&1 || true
assert_eq "the edit whose copy back worked is on disk" "v2-local" "$(cat "$T_A/notes/token.json")"
env "${t_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 bash "$SYNC" --vault-url "$T_VAULT" --push-only >/dev/null 2>&1 || true
assert_eq "the next healthy run puts the other edit back" "v2-local" "$(cat "$T_A/notes/credentials.json")"
assert_eq "the first edit is still there" "v2-local" "$(cat "$T_A/notes/token.json")"
assert_eq "no false 'changed while held back' alert" "0" "$(grep -l 'changed while your local edit was held back' "$T_A"/results/proactive-* 2>/dev/null | wc -l | tr -d ' ')"
assert_eq "and the manifest is cleared" "0" "$(ls "$T_A"/.git/sutando-held-back/*.list 2>/dev/null | wc -l | tr -d ' ')"

echo
echo "==== Test 90: a commit that fails pushes nothing, from --push-only and the default sync (#5107) ===="
_two_hosts t90 "$PUB_REPO"
SYNC_MODE=(--pull-only); _sync_a; SYNC_MODE=(--push-only); _sync_a
t90_tip="$(git --git-dir="$T_VAULT" rev-parse "$T_BR_A")"
mkdir -p "$T_ROOT/hooks"; printf '#!/bin/sh\nexit 1\n' > "$T_ROOT/hooks/pre-commit"; chmod +x "$T_ROOT/hooks/pre-commit"
git -C "$T_A" config core.hooksPath "$T_ROOT/hooks"
# A deletion only: the pre-pull commit skips removals, so only the push-side commit meets the hook.
rm "$T_A/notes/b.md"
t90_fails() { tr -dc '0-9' < "$T_A/.git/sutando-push-failures" 2>/dev/null || true; }
t90_n=0
for t90_mode in --push-only default; do
  t90_args=(--vault-url "$T_VAULT"); [ "$t90_mode" = default ] || t90_args+=("$t90_mode")
  t90_rc=0; t90_out="$(env "${t_a[@]}" bash "$SYNC" "${t90_args[@]}" 2>&1)" || t90_rc=$?
  t90_n=$((t90_n + 1))
  assert_eq "$t90_mode: a failed commit exits nonzero" "nonzero" "$([ "$t90_rc" -ne 0 ] && echo nonzero || echo zero)"
  assert_eq "$t90_mode: nothing is pushed" "$t90_tip" "$(git --git-dir="$T_VAULT" rev-parse "$T_BR_A")"
  assert_eq "$t90_mode: no 'pushed' line" "0" "$(grep -c 'sync-workspace: pushed' <<<"$t90_out" || true)"
  assert_eq "$t90_mode: counted as a failed push" "$t90_n" "$(t90_fails)"
done
git -C "$T_A" config --unset core.hooksPath
t90_rc=0; env "${t_a[@]}" bash "$SYNC" --vault-url "$T_VAULT" --push-only >/dev/null 2>&1 || t90_rc=$?
assert_eq "once the commit works, the deletion is pushed" "gone" "$(git --git-dir="$T_VAULT" cat-file -e "$T_BR_A:notes/b.md" 2>/dev/null && echo present || echo gone)"

echo
echo "==== Test 91: when every held edit went back and only the manifest update fails, the run is not incomplete (#5107) ===="
_held_cred_tripwire t91
cat > "$T_ROOT/bin/cp" <<'CP'
#!/bin/sh
for a in "$@"; do src="$dst"; dst="$a"; done
case "$src" in */sutando-held-back/*) exit 1 ;; esac
exec /bin/cp "$@"
CP
chmod +x "$T_ROOT/bin/cp"
env "${t_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 PATH="$T_ROOT/bin:$PATH" bash "$SYNC" --vault-url "$T_VAULT" --pull-only >/dev/null 2>&1 || true
# The copy back now works, but the retry list cannot be created.
t91_m="$(ls "$T_A"/.git/sutando-held-back/*.list)"; ln -s /nonexistent-dir/retry "$t91_m.retry"
t91_rc=0; env "${t_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 bash "$SYNC" --vault-url "$T_VAULT" --push-only >/dev/null 2>&1 || t91_rc=$?
assert_eq "the edit is back" "v2-local" "$(cat "$T_A/notes/credentials.json")"
assert_eq "--push-only exits 0" "0" "$t91_rc"
assert_eq "no second 'not back on disk' alert" "1" "$(grep -l 'not back on disk yet' "$T_A"/results/proactive-* 2>/dev/null | wc -l | tr -d ' ')"
env "${t_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 bash "$SYNC" --vault-url "$T_VAULT" --push-only >/dev/null 2>&1 || true
assert_eq "the next run tidies the manifest" "0" "$(ls "$T_A"/.git/sutando-held-back/*.list 2>/dev/null | wc -l | tr -d ' ')"
assert_eq "and the edit is still there" "v2-local" "$(cat "$T_A/notes/credentials.json")"

echo
echo "==== Test 92: a changed held file alerts once while its manifest cannot be updated (#5107) ===="
_held_cred_tripwire t92
cat > "$T_ROOT/bin/cp" <<'CP'
#!/bin/sh
for a in "$@"; do src="$dst"; dst="$a"; done
case "$src" in */sutando-held-back/*) exit 1 ;; esac
exec /bin/cp "$@"
CP
chmod +x "$T_ROOT/bin/cp"
env "${t_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 PATH="$T_ROOT/bin:$PATH" bash "$SYNC" --vault-url "$T_VAULT" --pull-only >/dev/null 2>&1 || true
echo v4-later > "$T_A/notes/credentials.json"
t92_m="$(ls "$T_A"/.git/sutando-held-back/*.list)"
for t92_i in 1 2; do
  ln -sf /nonexistent-dir/retry "$t92_m.retry"
  env "${t_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 bash "$SYNC" --vault-url "$T_VAULT" --push-only >/dev/null 2>&1 || true
done
assert_eq "the manifest is still kept" "1" "$(ls "$T_A"/.git/sutando-held-back/*.list 2>/dev/null | wc -l | tr -d ' ')"
assert_eq "one 'changed while held back' alert across both runs" "1" "$(grep -l 'changed while your local edit was held back' "$T_A"/results/proactive-* 2>/dev/null | wc -l | tr -d ' ')"
assert_eq "the later edit is untouched" "v4-later" "$(cat "$T_A/notes/credentials.json")"

echo
echo "==== Test 93: an edit already back on disk keeps its copy when the manifest update fails (#5107) ===="
_held_cred_tripwire t93
cat > "$T_ROOT/bin/cp" <<'CP'
#!/bin/sh
for a in "$@"; do src="$dst"; dst="$a"; done
case "$src" in */sutando-held-back/*) exit 1 ;; esac
exec /bin/cp "$@"
CP
chmod +x "$T_ROOT/bin/cp"
env "${t_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 PATH="$T_ROOT/bin:$PATH" bash "$SYNC" --vault-url "$T_VAULT" --pull-only >/dev/null 2>&1 || true
# The edit is put back by hand, so the next run finds it already on disk; its manifest update fails.
cp "$(ls -d "$T_A"/.git/sutando-held-back/*/)notes/credentials.json" "$T_A/notes/credentials.json"
ln -s /nonexistent-dir/retry "$(ls "$T_A"/.git/sutando-held-back/*.list).retry"
env "${t_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 bash "$SYNC" --vault-url "$T_VAULT" --push-only >/dev/null 2>&1 || true
env "${t_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 bash "$SYNC" --vault-url "$T_VAULT" --push-only >/dev/null 2>&1 || true
assert_eq "no false 'changed while held back' alert" "0" "$(grep -l 'changed while your local edit was held back' "$T_A"/results/proactive-* 2>/dev/null | wc -l | tr -d ' ')"
assert_eq "the manifest is cleared" "0" "$(ls "$T_A"/.git/sutando-held-back/*.list 2>/dev/null | wc -l | tr -d ' ')"
assert_eq "the edit is on disk" "v2-local" "$(cat "$T_A/notes/credentials.json")"

# A cp that fails its first $T_ROOT/cp-fails copies out of the held folder.
_cp_fail_first_stub() {
  echo "$1" > "$T_ROOT/cp-fails"
  cat > "$T_ROOT/bin/cp" <<CP
#!/bin/sh
for a in "\$@"; do src="\$dst"; dst="\$a"; done
case "\$src" in */sutando-held-back/*)
  n=\$(cat "$T_ROOT/cp-fails")
  if [ "\$n" -gt 0 ]; then echo \$((n - 1)) > "$T_ROOT/cp-fails"; exit 1; fi ;;
esac
exec /bin/cp "\$@"
CP
  chmod +x "$T_ROOT/bin/cp"
}

echo
echo "==== Test 94: a restore that fails, then succeeds later in the same run, does not leave the run incomplete (#5107) ===="
for t94_mode in --push-only default; do
  _held_cred_tripwire "t94${t94_mode#--}"
  printf '#!/bin/sh\n[ "$1" = reset ] && [ "$2" = --hard ] && exit 1\nexec "%s" "$@"\n' "$(type -P git)" > "$T_ROOT/bin/git"; chmod +x "$T_ROOT/bin/git"
  env "${t_a[@]}" SUTANDO_SYNC_MAX_DELETE=1 PATH="$T_ROOT/bin:$PATH" bash "$SYNC" --vault-url "$T_VAULT" --pull-only >/dev/null 2>&1 || true
  rm -f "$T_ROOT/bin/git"
  t94_args=(--vault-url "$T_VAULT")
  if [ "$t94_mode" = default ]; then
    # The pull's two reconciles fail; the push's reconcile clears the manifest.
    _cp_fail_first_stub 2
  else
    # The finished rollback's reconcile fails; the push's own reconcile succeeds.
    _cp_fail_first_stub 1; t94_args+=(--push-only)
  fi
  t94_rc=0; env "${t_a[@]}" SUTANDO_SYNC_MAX_DELETE_PCT=100 PATH="$T_ROOT/bin:$PATH" bash "$SYNC" "${t94_args[@]}" >/dev/null 2>&1 || t94_rc=$?
  assert_eq "$t94_mode: the manifest is cleared" "0" "$(ls "$T_A"/.git/sutando-held-back/*.list 2>/dev/null | wc -l | tr -d ' ')"
  assert_eq "$t94_mode: the run exits 0" "0" "$t94_rc"
done

echo
echo "==== Test 95: with the vault unreachable, unpushed commits are a failed push, not 'nothing to push' (#5107) ===="
_two_hosts t95 "$PUB_REPO"
SYNC_MODE=(--pull-only); _sync_a; SYNC_MODE=(--push-only); _sync_a
# The vault is unreachable: every network git command fails.
mkdir -p "$T_ROOT/offline"
printf '#!/bin/sh\ncase "$1" in fetch|ls-remote|push) echo "fatal: unable to access the vault" >&2; exit 128 ;; esac\nexec "%s" "$@"\n' "$(type -P git)" > "$T_ROOT/offline/git"; chmod +x "$T_ROOT/offline/git"
t95_rc=0; env "${t_a[@]}" PATH="$T_ROOT/offline:$PATH" bash "$SYNC" --vault-url "$T_VAULT" --push-only >/dev/null 2>&1 || t95_rc=$?
assert_eq "control: nothing unpushed, so an unreachable vault is not a failure" "0" "$t95_rc"
# A local commit the vault never got: --pull-only commits before it merges, and never pushes.
echo new > "$T_A/notes/new.md"; SYNC_MODE=(--pull-only); _sync_a
t95_tip="$(git --git-dir="$T_VAULT" rev-parse "$T_BR_A")"
t95_alerts=$(_alerts_a)
t95_rc=0; t95_out="$(env "${t_a[@]}" PATH="$T_ROOT/offline:$PATH" bash "$SYNC" --vault-url "$T_VAULT" --push-only 2>&1)" || t95_rc=$?
assert_eq "--push-only fails" "1" "$t95_rc"
assert_eq "it does not say 'nothing to push'" "0" "$(grep -c 'nothing to push' <<<"$t95_out" || true)"
for t95_i in 1 2; do
  t95_rc=0; env "${t_a[@]}" PATH="$T_ROOT/offline:$PATH" bash "$SYNC" --vault-url "$T_VAULT" >/dev/null 2>&1 || t95_rc=$?
  assert_eq "default sync $t95_i fails, and not with 4 (pushed)" "1" "$t95_rc"
done
assert_eq "each run counts a failed push" "3" "$(tr -dc '0-9' < "$T_A/.git/sutando-push-failures" 2>/dev/null)"
assert_eq "the owner is alerted at the third" "$((t95_alerts + 1))" "$(_alerts_a)"
assert_eq "the vault is unchanged" "$t95_tip" "$(git --git-dir="$T_VAULT" rev-parse "$T_BR_A")"
t95_rc=0; env "${t_a[@]}" bash "$SYNC" --vault-url "$T_VAULT" --push-only >/dev/null 2>&1 || t95_rc=$?
assert_eq "once the vault is back, the commit is pushed" "new" "$(git --git-dir="$T_VAULT" show "$T_BR_A:notes/new.md" 2>/dev/null)"

echo
echo "==== Test 96: a failed git add stops the pre-pull commit and init, and says so (#5107) ===="
_two_hosts t96 "$PUB_REPO"
SYNC_MODE=(--pull-only); _sync_a; SYNC_MODE=(--push-only); _sync_a
mkdir -p "$T_ROOT/bin"
printf '#!/bin/sh\n[ "$1" = add ] && exit 1\nexec "%s" "$@"\n' "$(type -P git)" > "$T_ROOT/bin/git"; chmod +x "$T_ROOT/bin/git"
echo edit > "$T_A/notes/a.md"
t96_rc=0; t96_out="$(env "${t_a[@]}" PATH="$T_ROOT/bin:$PATH" bash "$SYNC" --vault-url "$T_VAULT" --pull-only 2>&1)" || t96_rc=$?
assert_eq "--pull-only fails" "nonzero" "$([ "$t96_rc" -ne 0 ] && echo nonzero || echo zero)"
assert_eq "it does not say the pull completed" "0" "$(grep -c 'pull-only complete' <<<"$t96_out" || true)"
T96_C="$T_ROOT/wsC"; mkdir -p "$T96_C/notes"; echo c > "$T96_C/notes/c.md"
t96_rc=0; t96_out="$(env "${t_a[@]}" SUTANDO_WORKSPACE="$T96_C" SUTANDO_WS_ID_OVERRIDE=t96c PATH="$T_ROOT/bin:$PATH" bash "$SYNC" --vault-url "$T_VAULT" --init 2>&1)" || t96_rc=$?
assert_eq "--init fails" "nonzero" "$([ "$t96_rc" -ne 0 ] && echo nonzero || echo zero)"
assert_eq "it pushes no branch" "absent" "$(git --git-dir="$T_VAULT" rev-parse -q --verify "refs/heads/host/t96hostA/t96c" >/dev/null && echo present || echo absent)"

echo
echo "==== Test 97: a lock that cannot be created is an error, not 'another instance' (#5107) ===="
_two_hosts t97 "$PUB_REPO"
t97_rc=0; t97_out="$(env "${t_a[@]}" SUTANDO_SYNC_LOCK_DIR=/nonexistent-parent/lock.d bash "$SYNC" --vault-url "$T_VAULT" --push-only 2>&1)" || t97_rc=$?
assert_eq "it exits nonzero" "nonzero" "$([ "$t97_rc" -ne 0 ] && echo nonzero || echo zero)"
assert_eq "it does not say another instance is running" "0" "$(grep -c 'another instance' <<<"$t97_out" || true)"

# ============================================================================
echo
echo "===================="
echo "Total: $((pass+fail)) — pass: $pass, fail: $fail"
SWH_DONE=1
exit $fail
