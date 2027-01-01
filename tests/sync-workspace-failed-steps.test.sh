#!/usr/bin/env bash
# sync-workspace: a failed copy back, manifest write, commit, vault, git add or lock is reported and retried, never read as success.
# Split from tests/sync-workspace-rollback.test.sh to keep each file under the CI per-file time cap.
# Run: bash tests/sync-workspace-failed-steps.test.sh
# shellcheck source=lib/sync-workspace-harness.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/sync-workspace-harness.sh"
# shellcheck source=lib/sync-workspace-hosts.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/sync-workspace-hosts.sh"

# ============================================================================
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
echo "==== Test 98: a push refused for its deletions counts as failed, and the owner is told ===="
_two_hosts t98 "$PUB_REPO"
SYNC_MODE=(--pull-only); _sync_a; echo keep > "$T_A/notes/two.md"; SYNC_MODE=(--push-only); _sync_a
t98_tip="$(git --git-dir="$T_VAULT" rev-parse "$T_BR_A")"
rm "$T_A/notes/a.md" "$T_A/notes/two.md"
t98_alerts=$(_alerts_a)
t98_push() { t98_rc=0; env "${t_a[@]}" "$@" bash "$SYNC" --vault-url "$T_VAULT" --push-only >/dev/null 2>&1 || t98_rc=$?; }
for t98_i in 1 2; do t98_push SUTANDO_SYNC_MAX_DELETE=1; done
assert_eq "the refused push fails" "1" "$t98_rc"
assert_eq "no alert before the third" "$t98_alerts" "$(_alerts_a)"
t98_push SUTANDO_SYNC_MAX_DELETE=1; t98_push SUTANDO_SYNC_MAX_DELETE=1
assert_eq "one alert at the third, none at the fourth" "$((t98_alerts + 1))" "$(_alerts_a)"
assert_eq "it says how many files are gone" "1" "$(grep -l '2 backed-up files are gone' "$T_A"/results/proactive-* 2>/dev/null | wc -l | tr -d ' ')"
assert_eq "the vault is unchanged" "$t98_tip" "$(git --git-dir="$T_VAULT" rev-parse "$T_BR_A")"
t98_push SUTANDO_SYNC_MAX_DELETE=1 SUTANDO_FORCE_SYNC=1
assert_eq "the override pushes" "0" "$t98_rc"
assert_eq "and clears the count" "absent" "$([ -e "$T_A/.git/sutando-push-failures" ] && echo present || echo absent)"
t98_text="$(cat "$T_A"/results/proactive-*)"
assert_eq "it says to look at the files before the override" "yes" "$([[ "$t98_text" == *"ls-files --deleted"*SUTANDO_FORCE_SYNC=1* ]] && echo yes || echo no)"
# A kept hand-edited exclude file is refused on every run, while the rest is pushed: no failure.
echo '!mine/' >> "$T_A/.git/info/exclude"; t98_alerts=$(_alerts_a); t98_kept=0
for t98_i in 1 2 3; do
  echo "$t98_i" > "$T_A/notes/k$t98_i.md"
  t98_out="$(env "${t_a[@]}" bash "$SYNC" --vault-url "$T_VAULT" --push-only 2>&1)" || true
  [[ "$t98_out" != *"Refusing to overwrite"*"pushed to"* ]] || t98_kept=$((t98_kept + 1))
done
assert_eq "three runs refuse the exclude file and push the rest" "3" "$t98_kept"
assert_eq "none counts as a failed push" "absent" "$([ -e "$T_A/.git/sutando-push-failures" ] && echo present || echo absent)"
assert_eq "and no alert is sent" "$t98_alerts" "$(_alerts_a)"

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
