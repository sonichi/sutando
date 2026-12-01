#!/usr/bin/env bash
# Integration tests for scripts/sync-workspace.sh — PR-1 (Phase 4, post 05:13Z simplification).
#
# Post-simplification design (owner directive 05:11Z + 05:15Z): no canonical_id
# translation layer; each host's Claude Code memory dir is tracked under its
# OWN slug at `.claude-sutando/projects/<local_slug>/memory/`. After pull,
# peer slug subdirs are visible-not-merged. Only the `memory/` subdir within
# each slug is tracked — transcripts + file_history stay gitignored.
#
# Hermetic: never touches the operator's real workspace or vault.
#
# Run: bash tests/sync-workspace.test.sh

set -euo pipefail

# HERMETICITY: 9 fixtures below drive the host segment with the TEST-ONLY shim
# $SUTANDO_HOST_OVERRIDE, but `_host()` resolves
# ${SUTANDO_HOST_LABEL:-${SUTANDO_HOST_OVERRIDE:-}} — the LABEL wins. On any host
# that exports SUTANDO_HOST_LABEL (Sutando cores do), every one of those fixtures
# is silently defeated: branches are created under the REAL host segment while the
# assertions look for the simulated one, so Test 28 "deletes" a ref that never
# existed and then reads the surviving real branch as "remote up to date".
#
# Observed on a core host: 87/89 with the variable set, 89/89 with it cleared.
# The tests were not wrong about the product — they were reading someone else's
# environment. Clear it once here so the shim can actually take effect.
unset SUTANDO_HOST_LABEL

# ── REAL-REPO DENY-BY-DEFAULT + TRIPWIRE (incident 2026-07-30, Mini second-host) ──
# This suite drives the REAL sync scripts 17 times. Neutralising ONE case (Test 18)
# was not enough — another path also resolved the operator's real memory repo.
#
# Capture the real target FIRST, from the INHERITED env, resolved the way the scripts
# resolve it. That capture is what the tripwire checks.
#
# Two things the first fix got wrong, both surfaced only by running on a second host:
#   * GIT_ALLOW_PROTOCOL=none does NOT stop a FILE-PATH remote, and a core can carry
#     SUTANDO_MEMORY_REPO=/Users/.../.sutando/memory-sync — a path, not a URL.
#   * The leak is TWO-HOP: test -> real LOCAL CLONE -> origin on the next legit sync.
#     "origin unchanged" therefore proves nothing. The first hop is the harm, so the
#     tripwire watches the LOCAL CLONE.
#   * HEAD ALONE IS NOT THE HARM. A reached clone can be left dirty without HEAD
#     moving at all — an untracked probe file, a staged-but-uncommitted write, or a
#     commit that failed after `git add`. Each leaves `rev-parse HEAD` identical and
#     the guard green, and an untracked file in the operator's clone is carried by
#     the next legitimate sync: exactly the two-hop leak this suite exists to stop.
#     So snapshot the index/worktree too. Compare BEFORE vs AFTER rather than
#     asserting clean — the operator's clone may legitimately be dirty already.
_REAL_SYNC_DIR="${SUTANDO_MEMORY_SYNC_DIR:-$HOME/.sutando/memory-sync}"
# The guard lives in tests/lib/real-clone-guard.sh so it is itself testable —
# see tests/real-clone-guard.test.sh. Keeping it inline is why its HEAD-only
# blind spot survived review: the only way to exercise it was to dirty the
# operator's own clone by hand.
# shellcheck source=lib/real-clone-guard.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/real-clone-guard.sh"
# rcg_snapshot comes below, under the private git config: the guard digests
# `ls-files --exclude-standard`, so an inherited core.excludesFile alone trips it.

# Deny by default. Per-test fixtures still set these explicitly per invocation.
_DENIED_SYNC_DIR="$(mktemp -d -t sync-ws-denied.XXXXXX)"
export SUTANDO_MEMORY_REPO=
export SUTANDO_MEMORY_SYNC_DIR="$_DENIED_SYNC_DIR"

_assert_real_clone_untouched() {
  # Runs on EXIT regardless of pass/fail. The suite can be 89/89 green and still
  # have written to the operator's clone — that is precisely what happened.
  rcg_assert || exit 1
}

# Same class, second inheritance: the suite makes real git commits in its
# fixtures, so it also depends on the CALLER having a git identity. On a dev box
# that is set globally and the dependency is invisible; on the ubuntu-latest
# runner it is not, and every commit dies with
#   Author identity unknown / *** Please tell me who you are.
# Pin an identity here so the suite carries its own, rather than borrowing one.
export GIT_AUTHOR_NAME="${GIT_AUTHOR_NAME:-sync-workspace-test}"
export GIT_AUTHOR_EMAIL="${GIT_AUTHOR_EMAIL:-sync-workspace-test@invalid}"
export GIT_COMMITTER_NAME="${GIT_COMMITTER_NAME:-sync-workspace-test}"
export GIT_COMMITTER_EMAIL="${GIT_COMMITTER_EMAIL:-sync-workspace-test@invalid}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SCRIPT_DIR/.." && pwd)"

TEST_ROOT="$(mktemp -d -t sync-workspace-test.XXXXXX)"
# Every git in this run reads ONE config, written here: the operator's global
# config (gpgsign, hooksPath, defaultBranch, rerere) never reaches a fixture.
export GIT_CONFIG_NOSYSTEM=1
export GIT_CONFIG_GLOBAL="$TEST_ROOT/gitconfig"
printf '[user]\n\tname = %s\n\temail = %s\n' "$GIT_AUTHOR_NAME" "$GIT_AUTHOR_EMAIL" > "$GIT_CONFIG_GLOBAL"
# Under the same config the EXIT trap's rcg_assert reads (see above).
rcg_snapshot "$_REAL_SYNC_DIR"
# bash traps REPLACE rather than stack, so the tripwire must run from the SAME EXIT
# trap as the cleanup or a later trap silently discards it.
trap '_assert_real_clone_untouched; rm -rf "$TEST_ROOT" "$_DENIED_SYNC_DIR"' EXIT
# The script's log defaults to ONE file under $TMPDIR, shared by every suite in a lane.
export SYNC_WORKSPACE_LOG="$TEST_ROOT/sync-workspace.log"
# The fixtures below that start from a bare environment (`env -i`) must carry the
# identity and the config too, or on a runner with no global git config their
# commits die with 128 ("Author identity unknown"); and the lock, or they take the
# script's host-global default and a sibling suite's run makes theirs skip (exit 0).
BARE_ENV=(env -i HOME="$HOME" PATH="$PATH"
  GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL="$GIT_CONFIG_GLOBAL"
  SYNC_WORKSPACE_LOG="$SYNC_WORKSPACE_LOG"
  SUTANDO_SYNC_LOCK_DIR="$TEST_ROOT/sync.lock.d"
  GIT_AUTHOR_NAME="$GIT_AUTHOR_NAME" GIT_AUTHOR_EMAIL="$GIT_AUTHOR_EMAIL"
  GIT_COMMITTER_NAME="$GIT_COMMITTER_NAME" GIT_COMMITTER_EMAIL="$GIT_COMMITTER_EMAIL")

fail=0
pass=0
assert_eq() {
  local desc="$1" expected="$2" actual="$3"
  if [ "$expected" = "$actual" ]; then
    echo "  OK: $desc"; pass=$((pass+1))
  else
    echo "  FAIL: $desc — expected '$expected', got '$actual'"; fail=$((fail+1))
  fi
}
assert_file_exists() {
  local desc="$1" path="$2"
  if [ -f "$path" ]; then
    echo "  OK: $desc"; pass=$((pass+1))
  else
    echo "  FAIL: $desc — '$path' missing"; fail=$((fail+1))
  fi
}
assert_dir_exists() {
  local desc="$1" path="$2"
  if [ -d "$path" ]; then
    echo "  OK: $desc"; pass=$((pass+1))
  else
    echo "  FAIL: $desc — '$path' missing"; fail=$((fail+1))
  fi
}
assert_contains() {
  local desc="$1" needle="$2" haystack="$3"
  if grep -qF "$needle" <<<"$haystack" 2>/dev/null || [ -f "$haystack" -a -n "$(grep -F "$needle" "$haystack" 2>/dev/null)" ]; then
    echo "  OK: $desc"; pass=$((pass+1))
  else
    echo "  FAIL: $desc — '$needle' not in haystack"; fail=$((fail+1))
  fi
}
assert_not_in_vault() {
  local desc="$1" branch="$2" path="$3"
  if git --git-dir="$FIXTURE_VAULT" show "${branch}:${path}" >/dev/null 2>&1; then
    echo "  FAIL: $desc — '$path' SHOULD NOT be in vault $branch but IS"; fail=$((fail+1))
  else
    echo "  OK: $desc"; pass=$((pass+1))
  fi
}
assert_in_vault() {
  local desc="$1" branch="$2" path="$3"
  if git --git-dir="$FIXTURE_VAULT" show "${branch}:${path}" >/dev/null 2>&1; then
    echo "  OK: $desc"; pass=$((pass+1))
  else
    echo "  FAIL: $desc — '$path' NOT in vault $branch"; fail=$((fail+1))
  fi
}

# ---- Fixture setup ----
FIXTURE_REPO="$TEST_ROOT/sutando"
mkdir -p "$FIXTURE_REPO/scripts" "$FIXTURE_REPO/src" "$FIXTURE_REPO/skills"
touch "$FIXTURE_REPO/CLAUDE.md"
git init -q "$FIXTURE_REPO"
cp "$REPO/scripts/sync-workspace.sh" "$FIXTURE_REPO/scripts/"
cp "$REPO/scripts/sutando-config.sh" "$FIXTURE_REPO/scripts/"
# sutando-config.sh sources this helper (#2599)
cp "$REPO/scripts/python-binary.sh" "$FIXTURE_REPO/scripts/"
cp "$REPO/src/sutando_config.py" "$FIXTURE_REPO/src/"
cat > "$FIXTURE_REPO/sutando.config.json" <<'JSON'
{
  "workspace": {"path": "${REPO_DIR}/workspace"},
  "vault": {
    "enabled": false,
    "sync": {
      "include": [
        "notes/",
        "pending-questions.md",
        "build_log.md",
        ".claude-sutando/projects/*/memory/"
      ],
      "exclude": []
    }
  }
}
JSON

FIXTURE_WS_RAW="$TEST_ROOT/workspace"
mkdir -p "$FIXTURE_WS_RAW"
if command -v realpath >/dev/null 2>&1; then
  FIXTURE_WS="$(realpath "$FIXTURE_WS_RAW")"
else
  FIXTURE_WS="$FIXTURE_WS_RAW"
fi

FIXTURE_VAULT="$TEST_ROOT/vault.git"
git init -q --bare "$FIXTURE_VAULT"

COMMON_ENV=(
  SUTANDO_REPO_DIR="$FIXTURE_REPO"
  SUTANDO_WORKSPACE="$FIXTURE_WS"
  SUTANDO_TEST_MODE=1
  SUTANDO_WS_ID_OVERRIDE=t01ws1
  SUTANDO_SYNC_LOCK_DIR="$TEST_ROOT/sync.lock.d"
)

SYNC="$FIXTURE_REPO/scripts/sync-workspace.sh"
# Must match sync-workspace.sh's own _host() precedence (scutil LocalHostName
# before raw `hostname`, #1745) — not the naive `hostname | sed` recipe, which
# can diverge from it on this exact machine and make this assertion fail
# against a script that's actually behaving correctly. Resolved via the real
# repo (not $FIXTURE_REPO, which doesn't carry src/util_paths.py) since this
# is a fact about the machine, not the fixture.
HOST=$(bash "$REPO/scripts/sutando-config.sh" host-label)
# Post-wsId branch shape (`host/<hostname>/<wsId>`). WS_ID matches the override
# set in COMMON_ENV above, so test assertions know the exact ref.
WS_ID=t01ws1
HOST_BRANCH="refs/heads/host/${HOST}/${WS_ID}"

# local_slug = REPO_DIR with / replaced by - (mirror script + Claude Code)
LOCAL_SLUG=$(printf '%s' "$FIXTURE_REPO" | sed 's|/|-|g')
LOCAL_MEM_DIR="$FIXTURE_WS/.claude-sutando/projects/${LOCAL_SLUG}/memory"

# PR-2: SUTANDO_VAULT env var removed; tests pass vault via --vault-url flag.
run_sync() {
  env "${COMMON_ENV[@]}" bash "$SYNC" --vault-url "$FIXTURE_VAULT" "$@"
}

# ============================================================================
echo "==== Test 1: --status before init ===="
out_status=$(run_sync --status 2>&1)
case "$out_status" in
  *"WORKSPACE_DIR: $FIXTURE_WS"*)
    echo "  OK: --status shows correct WORKSPACE_DIR"; pass=$((pass+1)) ;;
  *) echo "  FAIL: --status WORKSPACE_DIR missing or wrong: $out_status"; fail=$((fail+1)) ;;
esac
case "$out_status" in
  *"VAULT_URL:     $FIXTURE_VAULT"*)
    echo "  OK: --status shows correct VAULT_URL"; pass=$((pass+1)) ;;
  *) echo "  FAIL: --status VAULT_URL missing"; fail=$((fail+1)) ;;
esac
case "$out_status" in
  *"NOT a git repo"*)
    echo "  OK: --status reports not-yet-a-git-repo before init"; pass=$((pass+1)) ;;
  *) echo "  FAIL: --status didn't note workspace isn't a git repo: $out_status"; fail=$((fail+1)) ;;
esac
# Verify the OLD translation-layer fields are GONE from --status
case "$out_status" in
  *"canonical_id"*|*"projects.map.json"*)
    echo "  FAIL: --status still mentions removed translation-layer fields: $out_status"; fail=$((fail+1)) ;;
  *) echo "  OK: --status no longer mentions canonical_id / projects.map.json"; pass=$((pass+1)) ;;
esac

# ============================================================================
echo
echo "==== Test 2: --init creates .git/info/exclude + .git + first push ===="
run_sync --init 2>&1 | head -10

assert_dir_exists ".git exists in workspace"  "$FIXTURE_WS/.git"
assert_file_exists ".git/info/exclude created"  "$FIXTURE_WS/.git/info/exclude"

# Post-leak-fix: carrier-set whitelist (deny-all + un-ignore allowlist +
# hard-deny credentials) lives at .git/info/exclude — inside .git/ which
# the OUTER sutando repo treats as opaque. Identical un-ignore (`!notes/`)
# rules in .git/info/exclude cannot leak across the inner/outer boundary
# the way an in-tree workspace/.gitignore did (2026-06-04 leak repro).
EXCLUDE_FILE="$FIXTURE_WS/.git/info/exclude"

# No in-tree workspace/.gitignore — that file was the leak source. Sync
# engine deletes it on init if a legacy one exists.
if [ -f "$FIXTURE_WS/.gitignore" ]; then
  echo "  FAIL: workspace/.gitignore exists — option (6) requires rules in .git/info/exclude only"; fail=$((fail+1))
else
  echo "  OK: no in-tree workspace/.gitignore (leak source removed)"; pass=$((pass+1))
fi

# Exclude file declares deny-all + un-ignore allowlist.
if grep -qE '^\*$' "$EXCLUDE_FILE"; then
  echo "  OK: .git/info/exclude declares deny-all (\`*\`) at top level"; pass=$((pass+1))
else
  echo "  FAIL: .git/info/exclude missing top-level \`*\` deny-all"; fail=$((fail+1))
fi
if grep -qE '^!notes/' "$EXCLUDE_FILE"; then
  echo "  OK: .git/info/exclude un-ignores carrier set (e.g. !notes/)"; pass=$((pass+1))
else
  echo "  FAIL: .git/info/exclude missing carrier-set un-ignore rules"; fail=$((fail+1))
fi

# M3: secret material hard-deny (SSH private keys + cert/key extensions).
for _deny in "id_rsa" "id_ed25519" "*.pem" "*.key" "*.p12"; do
  if grep -qxF "$_deny" "$EXCLUDE_FILE"; then
    echo "  OK: .git/info/exclude hard-denies secret pattern '$_deny' (M3)"; pass=$((pass+1))
  else
    echo "  FAIL: .git/info/exclude missing secret deny '$_deny' (M3)"; fail=$((fail+1))
  fi
done
# Public keys must remain syncable — *.pub is NOT denied.
if grep -qxF '*.pub' "$EXCLUDE_FILE"; then
  echo "  FAIL: .git/info/exclude wrongly denies *.pub (public keys should sync)"; fail=$((fail+1))
else
  echo "  OK: .git/info/exclude does not deny *.pub (public keys still sync)"; pass=$((pass+1))
fi

# Verify the OLD canonical-specific pattern is GONE
if grep -qE 'projects/[a-f0-9]{8}/memory' "$EXCLUDE_FILE"; then
  echo "  FAIL: .git/info/exclude still has canonical-id-specific pattern"; fail=$((fail+1))
else
  echo "  OK: .git/info/exclude has no canonical-id-specific pattern"; pass=$((pass+1))
fi

# .sutando-vault/projects.map.json should NOT be created
if [ -f "$FIXTURE_WS/.sutando-vault/projects.map.json" ]; then
  echo "  FAIL: .sutando-vault/projects.map.json should NOT be created (translation layer removed)"; fail=$((fail+1))
else
  echo "  OK: .sutando-vault/projects.map.json correctly NOT created"; pass=$((pass+1))
fi

# Vault remote configured
REMOTE_URL=$(cd "$FIXTURE_WS" && git remote get-url origin)
assert_eq "git remote origin = vault"  "$FIXTURE_VAULT"  "$REMOTE_URL"

# host/<hostname> branch exists in bare repo
if git --git-dir="$FIXTURE_VAULT" rev-parse "$HOST_BRANCH" >/dev/null 2>&1; then
  echo "  OK: host/${HOST}/${WS_ID} branch pushed to vault"; pass=$((pass+1))
else
  echo "  FAIL: host/${HOST}/${WS_ID} branch NOT in vault"; fail=$((fail+1))
fi

# Regression: launchd/cron does not inherit CLAUDE_CONFIG_DIR. The snapshot
# must still read the workspace-scoped Claude config used by startup, not a
# stale legacy ~/.claude tree.
echo
echo "==== Test 2b: per-host config snapshot resolves canonical Claude config without env ===="
SNAPSHOT_HOME="$TEST_ROOT/snapshot-home"
LIVE_CCD="$FIXTURE_WS/.claude-sutando"
mkdir -p "$SNAPSHOT_HOME/.claude/channels/discord" "$LIVE_CCD/channels/discord"
printf '%s\n' '{"allowFrom":["owner-live"],"tierMap":{"owner-live":"owner"}}' \
  > "$LIVE_CCD/channels/discord/access.json"
printf '%s\n' '{"allowFrom":["member-stale"],"tierMap":{"member-stale":"team"}}' \
  > "$SNAPSHOT_HOME/.claude/channels/discord/access.json"
snapshot_out=$(env -u CLAUDE_CONFIG_DIR -u CLAUDE_HOME \
  HOME="$SNAPSHOT_HOME" "${COMMON_ENV[@]}" \
  bash "$SYNC" --vault-url "$FIXTURE_VAULT" --push-only 2>&1)
SNAPSHOT_BACKUP="$FIXTURE_WS/hosts/$HOST/channels/discord/access.json"
if cmp -s "$LIVE_CCD/channels/discord/access.json" "$SNAPSHOT_BACKUP"; then
  echo "  OK: snapshot preserved live owner tierMap without CLAUDE_CONFIG_DIR"; pass=$((pass+1))
else
  echo "  FAIL: snapshot used legacy HOME instead of canonical Claude config"
  [ -f "$SNAPSHOT_BACKUP" ] && sed -n '1p' "$SNAPSHOT_BACKUP"
  echo "  INFO: push-only output: $snapshot_out"
  fail=$((fail+1))
fi

# ============================================================================
echo
echo "==== Test 3: idempotent re-init ===="
out_reinit=$(run_sync --init 2>&1)
if echo "$out_reinit" | grep -q "already a git repo"; then
  echo "  OK: re-init detects existing repo"; pass=$((pass+1))
else
  echo "  INFO: re-init output: $out_reinit"
fi

# ============================================================================
echo
echo "==== Test 4: --push-only with no changes is a no-op ===="
out_noop=$(run_sync --push-only 2>&1)
case "$out_noop" in
  *"nothing to push"*) echo "  OK: --push-only no-op when clean"; pass=$((pass+1)) ;;
  *) echo "  FAIL: --push-only didn't detect clean tree: $out_noop"; fail=$((fail+1)) ;;
esac

# ============================================================================
echo
echo "==== Test 5: write memory to local-slug, push, verify in vault under SAME slug (no translation) ===="
mkdir -p "$LOCAL_MEM_DIR"
echo "test memory content from $HOST" > "$LOCAL_MEM_DIR/feedback_test.md"

run_sync --push-only 2>&1 | head -5

# Memory file should appear in vault under the local_slug path (NOT under any canonical)
assert_in_vault "feedback_test.md present in vault under local_slug path" \
                "$HOST_BRANCH" \
                ".claude-sutando/projects/${LOCAL_SLUG}/memory/feedback_test.md"

# ============================================================================
echo
echo "==== Test 6: write a fake transcript to local-slug — must NOT be pushed (only memory/ tracked) ===="
mkdir -p "$FIXTURE_WS/.claude-sutando/projects/${LOCAL_SLUG}/transcripts"
echo "this is a fake transcript line" > "$FIXTURE_WS/.claude-sutando/projects/${LOCAL_SLUG}/transcripts/session-1.jsonl"

# Run sync — transcript should be ignored by .gitignore
run_sync --push-only 2>&1 | head -3

assert_not_in_vault "transcript file NOT pushed (gitignored — only memory/ tracked)" \
                    "$HOST_BRANCH" \
                    ".claude-sutando/projects/${LOCAL_SLUG}/transcripts/session-1.jsonl"

# ============================================================================
echo
echo "==== Test 7: peer host pushes to its own slug, pull, verify peer slug visible ===="
PEER_WS="$TEST_ROOT/peer-workspace"
git clone -q "$FIXTURE_VAULT" "$PEER_WS" 2>/dev/null
PEER_SLUG="-Users-peer-sutando"
(
    cd "$PEER_WS"
    git checkout -B "host/peerhost" "origin/host/${HOST}/${WS_ID}" >/dev/null 2>&1
    mkdir -p ".claude-sutando/projects/${PEER_SLUG}/memory"
    echo "from peer" > ".claude-sutando/projects/${PEER_SLUG}/memory/feedback_peer.md"
    git add -A
    git -c user.email=peer@test -c user.name=peer commit -q -m "peer write" >/dev/null 2>&1
    git push -q origin "host/peerhost" 2>/dev/null
)

# Pull on host 1
run_sync --pull-only 2>&1 | head -5

# Verify peer's slug subdir is visible in host 1's workspace
PEER_MEM_FILE="$FIXTURE_WS/.claude-sutando/projects/${PEER_SLUG}/memory/feedback_peer.md"
assert_file_exists "peer's memory visible in host 1's workspace under peer slug" "$PEER_MEM_FILE"

# Verify host 1's OWN memory still present (peer pull didn't clobber it)
assert_file_exists "host 1's own memory still present after pull" \
                   "$LOCAL_MEM_DIR/feedback_test.md"

# ============================================================================
echo
echo "==== Test 8: mass-deletion tripwire ===="
cd "$FIXTURE_WS"
mkdir -p notes
for i in $(seq 1 60); do echo "n$i" > "notes/note-$i.md"; done
git add notes/
git -c user.email=test@test -c user.name=test commit -q -m "60 notes"
rm -f notes/note-*.md
cd - >/dev/null

out_tripwire=$(run_sync --push-only 2>&1 || true)
case "$out_tripwire" in
  *"refusing push"*|*"tripwire"*|*"would delete"*)
    echo "  OK: mass-deletion tripwire fired"; pass=$((pass+1)) ;;
  *) echo "  FAIL: tripwire didn't fire on 60 deletions: $out_tripwire"; fail=$((fail+1)) ;;
esac

cd "$FIXTURE_WS"
if [ -z "$(git diff --cached --name-only)" ]; then
  echo "  OK: tripwire reset staged changes"; pass=$((pass+1))
else
  echo "  FAIL: tripwire didn't reset staged changes"; fail=$((fail+1))
fi
cd - >/dev/null

# ============================================================================
echo
echo "==== Test 9: .git/info/exclude overwrite warning (Pro #1445 review fix #3) ===="
# Modify .git/info/exclude in place with a non-comment line, then run
# --init without --force-gitignore. Expected: refuse + print diff.
# (Stock-comments-only exclude file is auto-overwritten without prompt;
# the warning fires only when an operator added real content.)
echo "my-custom-rule.txt" >> "$FIXTURE_WS/.git/info/exclude"
out_overwrite=$(run_sync --init 2>&1 || true)
case "$out_overwrite" in
  *"Refusing to overwrite"*)
    echo "  OK: --init refuses to overwrite user-edited .git/info/exclude"; pass=$((pass+1)) ;;
  *) echo "  FAIL: --init silently overwrote user-edited .git/info/exclude: $out_overwrite"; fail=$((fail+1)) ;;
esac
# Verify the user's edit survived
if grep -q "my-custom-rule.txt" "$FIXTURE_WS/.git/info/exclude"; then
  echo "  OK: user's custom exclude line preserved (not overwritten)"; pass=$((pass+1))
else
  echo "  FAIL: user's custom exclude line was lost"; fail=$((fail+1))
fi

# Now with --force-gitignore → should overwrite (flag retains its name
# for back-compat with the pre-(6) in-tree .gitignore world).
out_force=$(env "${COMMON_ENV[@]}" bash "$SYNC" --vault-url "$FIXTURE_VAULT" --init --force-gitignore 2>&1 || true)
if grep -q "my-custom-rule.txt" "$FIXTURE_WS/.git/info/exclude"; then
  echo "  FAIL: --force-gitignore didn't overwrite (user edit still there)"; fail=$((fail+1))
else
  echo "  OK: --force-gitignore did overwrite"; pass=$((pass+1))
fi

# ============================================================================
echo
echo "==== Test 10: pull-side mass-deletion tripwire (Pro #1445 review fix #2) ===="
# Setup: host 1 has many notes pushed. Peer creates a branch, deletes them all,
# pushes. Host 1 --pull-only should detect the mass-delete via merge + reset.

# First, make sure host 1 has the 60 notes pushed (they were committed in Test 8
# but the tripwire reset prevented push; let's force-push them now via SUTANDO_FORCE_SYNC).
cd "$FIXTURE_WS"
for i in $(seq 1 60); do echo "n$i" > "notes/note-$i.md"; done
SUTANDO_FORCE_SYNC=1 env "${COMMON_ENV[@]}" bash "$SYNC" --vault-url "$FIXTURE_VAULT" --push-only 2>&1 | head -3
cd - >/dev/null

# Peer: clone, delete all 60 notes, push to host/peerhost2
PEER2_WS="$TEST_ROOT/peer2-workspace"
git clone -q "$FIXTURE_VAULT" "$PEER2_WS" 2>/dev/null
(
    cd "$PEER2_WS"
    git checkout -B "host/peerhost2" "origin/host/${HOST}/${WS_ID}" >/dev/null 2>&1
    rm -f notes/note-*.md
    git add -A
    git -c user.email=peer2@test -c user.name=peer2 commit -q -m "peer2 deletes all notes" >/dev/null 2>&1
    git push -q origin "host/peerhost2" 2>/dev/null
)

# Host 1: pull → should detect mass-delete + reset
# `find` (not `ls`) so a degenerate fixture (zero matches) reports a clean
# FAIL instead of aborting under set -euo pipefail. Mini #1445 v6.
PRE_NOTE_COUNT=$(find "$FIXTURE_WS/notes" -maxdepth 1 -name 'note-*.md' 2>/dev/null | wc -l | tr -d ' ')
out_pull_trip=$(run_sync --pull-only 2>&1 || true)
case "$out_pull_trip" in
  *"REFUSING pull"*|*"tripwire"*|*"deleted"*)
    echo "  OK: pull-side tripwire fired on peer mass-deletion"; pass=$((pass+1)) ;;
  *) echo "  FAIL: pull-side tripwire did NOT fire on peer's 60-file deletion: $out_pull_trip"; fail=$((fail+1)) ;;
esac

POST_NOTE_COUNT=$(find "$FIXTURE_WS/notes" -maxdepth 1 -name 'note-*.md' 2>/dev/null | wc -l | tr -d ' ')
if [ "$POST_NOTE_COUNT" -ge "$PRE_NOTE_COUNT" ]; then
  echo "  OK: working tree restored after tripwire (had $PRE_NOTE_COUNT, now $POST_NOTE_COUNT)"; pass=$((pass+1))
else
  echo "  FAIL: tripwire didn't restore working tree ($PRE_NOTE_COUNT → $POST_NOTE_COUNT)"; fail=$((fail+1))
fi
# Retire the mass-deleting peer: every later pull would merge it first, and
# Test 12's peer would then land as 60 rename/delete conflicts on an already
# emptied notes/, not as the delete-and-add it stages.
git --git-dir="$FIXTURE_VAULT" branch -q -D "host/peerhost2"

# ============================================================================
echo
echo "==== Test 11: --dry-run for --migrate-from-legacy (Pro #1445 review fix #1) ===="
# Setup a fake legacy ~/.sutando/memory-sync/-style clone with notes + memory
LEGACY_FIXTURE="$TEST_ROOT/fake-legacy-memory-sync"
git init -q "$LEGACY_FIXTURE"
mkdir -p "$LEGACY_FIXTURE/notes" "$LEGACY_FIXTURE/memory"
echo "legacy note" > "$LEGACY_FIXTURE/notes/legacy-note.md"
echo "legacy memory" > "$LEGACY_FIXTURE/memory/feedback_legacy.md"
echo "legacy pending" > "$LEGACY_FIXTURE/pending-questions.md"
echo "legacy build" > "$LEGACY_FIXTURE/build_log.md"
(cd "$LEGACY_FIXTURE" && git add -A && git -c user.email=test@test -c user.name=test commit -q -m "legacy fixture")

# Snapshot workspace state pre-migrate
PRE_NOTES_COUNT=$(find "$FIXTURE_WS/notes" -type f 2>/dev/null | wc -l | tr -d ' ')
PRE_LEGACY_NOTE_EXISTS="$([ -f "$FIXTURE_WS/notes/legacy-note.md" ] && echo yes || echo no)"

# Run --dry-run; should NOT mutate fs
out_dryrun=$(SUTANDO_MEMORY_SYNC_DIR="$LEGACY_FIXTURE" \
             env "${COMMON_ENV[@]}" bash "$SYNC" --vault-url "$FIXTURE_VAULT" --migrate-from-legacy --dry-run 2>&1 || true)
case "$out_dryrun" in
  *"DRY-RUN"*)
    echo "  OK: --dry-run output contains DRY-RUN markers"; pass=$((pass+1)) ;;
  *) echo "  FAIL: --dry-run didn't produce DRY-RUN markers: $out_dryrun"; fail=$((fail+1)) ;;
esac

# Verify legacy note was NOT copied to workspace
if [ -f "$FIXTURE_WS/notes/legacy-note.md" ] && [ "$PRE_LEGACY_NOTE_EXISTS" = "no" ]; then
  echo "  FAIL: --dry-run copied legacy-note.md anyway"; fail=$((fail+1))
else
  echo "  OK: --dry-run did NOT copy legacy-note.md"; pass=$((pass+1))
fi

# Note count unchanged
POST_NOTES_COUNT=$(find "$FIXTURE_WS/notes" -type f 2>/dev/null | wc -l | tr -d ' ')
if [ "$POST_NOTES_COUNT" = "$PRE_NOTES_COUNT" ]; then
  echo "  OK: --dry-run kept workspace notes count unchanged ($PRE_NOTES_COUNT → $POST_NOTES_COUNT)"; pass=$((pass+1))
else
  echo "  FAIL: --dry-run changed notes count ($PRE_NOTES_COUNT → $POST_NOTES_COUNT)"; fail=$((fail+1))
fi

# I1: per-host destinations are hostname-qualified under hosts/<host>/.
if grep -qE 'hosts/[^/]+/build_log\.md' <<<"$out_dryrun"; then
  echo "  OK: --migrate targets hosts/<host>/build_log.md (I1, per-host)"; pass=$((pass+1))
else
  echo "  FAIL: --migrate build_log not targeted at hosts/<host>/ (I1): $out_dryrun"; fail=$((fail+1))
fi
if grep -qE 'hosts/[^/]+/pending-questions\.md' <<<"$out_dryrun"; then
  echo "  OK: --migrate targets hosts/<host>/pending-questions.md (I1, per-host)"; pass=$((pass+1))
else
  echo "  FAIL: --migrate pending-questions not targeted at hosts/<host>/ (I1): $out_dryrun"; fail=$((fail+1))
fi
# Old interim layout must be gone — no build_log/<host>.md dir-split, no root pending-questions.
if grep -qE 'build_log/[^/]+\.md' <<<"$out_dryrun"; then
  echo "  FAIL: --migrate still uses interim build_log/<host>.md layout (I1 regression)"; fail=$((fail+1))
else
  echo "  OK: --migrate no longer uses interim build_log/<host>.md layout (I1)"; pass=$((pass+1))
fi

# ============================================================================
echo
echo "==== Test 12: pull-side delete-AND-add bypass (Mini #1445 v3 Medium fix) ===="
# Setup: host 1 has 60 notes pushed (from Test 10 cleanup). Peer's branch deletes
# all 60 + adds 60 new files → net tracked-file count is unchanged, but actual
# deletions = 60. Pre-fix tripwire (which used pre_count - post_count = 0) would
# bypass; post-fix tripwire counts actual diff-D deletions and fires.

# Reset host 1 to have the 60 notes pushed
cd "$FIXTURE_WS"
for i in $(seq 1 60); do echo "n$i" > "notes/note-$i.md"; done
SUTANDO_FORCE_SYNC=1 env "${COMMON_ENV[@]}" bash "$SYNC" --vault-url "$FIXTURE_VAULT" --push-only 2>&1 | head -3
cd - >/dev/null

# Peer3: clone, delete all 60 notes, add 60 NEW files (net zero), push
PEER3_WS="$TEST_ROOT/peer3-workspace"
git clone -q "$FIXTURE_VAULT" "$PEER3_WS" 2>/dev/null
(
    cd "$PEER3_WS"
    git checkout -B "host/peerhost3" "origin/host/${HOST}/${WS_ID}" >/dev/null 2>&1
    rm -f notes/note-*.md
    # New bytes, not the deleted note's: an identical body is a rename to git,
    # and the tripwire exempts renames (-M) by design.
    for i in $(seq 1 60); do echo "replacement $i" > "notes/replacement-$i.md"; done
    git add -A
    git -c user.email=peer3@test -c user.name=peer3 commit -q -m "peer3 deletes 60 + adds 60 (net zero)" >/dev/null 2>&1
    git push -q origin "host/peerhost3" 2>/dev/null
)

# Host 1: pull — should detect actual 60-file deletion + reset (NOT bypass on net=0)
out_bypass=$(run_sync --pull-only 2>&1 || true)
case "$out_bypass" in
  *"REFUSING pull"*|*"deleted 60"*|*"tripwire"*)
    echo "  OK: actual-deletion-count tripwire fired on delete-and-add bypass attempt"; pass=$((pass+1)) ;;
  *) echo "  FAIL: delete-and-add bypass succeeded — tripwire missed: $out_bypass"; fail=$((fail+1)) ;;
esac

# Snapshot HEAD before pull was attempted (from earlier in test setup)
PRE_BYPASS_SHA=$(cd "$FIXTURE_WS" && git rev-parse HEAD 2>/dev/null)

# Verify host 1's note-*.md files survived
RESTORED_COUNT=$(find "$FIXTURE_WS/notes" -maxdepth 1 -name 'note-*.md' 2>/dev/null | wc -l | tr -d ' ')
if [ "$RESTORED_COUNT" -ge 60 ]; then
  echo "  OK: original notes restored after bypass-attempt tripwire ($RESTORED_COUNT files)"; pass=$((pass+1))
else
  echo "  FAIL: notes were lost ($RESTORED_COUNT remain, expected ≥60)"; fail=$((fail+1))
fi

# Mini #1445 v4 test gap: assert peer's replacement-*.md files NOT present
# NB: `find` (not `ls`) — ls of non-matching glob exits 2 + pipefail trips set-e
REPLACEMENT_COUNT=$(find "$FIXTURE_WS/notes" -maxdepth 1 -name 'replacement-*.md' 2>/dev/null | wc -l | tr -d ' ')
if [ "$REPLACEMENT_COUNT" = "0" ]; then
  echo "  OK: peer's replacement-*.md NOT pulled in (rolled back)"; pass=$((pass+1))
else
  echo "  FAIL: $REPLACEMENT_COUNT replacement-*.md files leaked into workspace"; fail=$((fail+1))
fi

# Mini #1445 v4+v6 test gap: assert HEAD restored to pre-pull SHA across
# N=10 repeated pull attempts (proves idempotency, not just one re-fire).
PRE_HEAD2=$(cd "$FIXTURE_WS" && git rev-parse HEAD 2>/dev/null)
N_ITER=10
drift_count=0
drift_heads=""
for i in $(seq 1 "$N_ITER"); do
    run_sync --pull-only >/dev/null 2>&1 || true
    cur_head=$(cd "$FIXTURE_WS" && git rev-parse HEAD 2>/dev/null)
    [ "$cur_head" = "$PRE_HEAD2" ] || { drift_count=$((drift_count + 1)); drift_heads="$drift_heads $cur_head"; }
done
if [ "$drift_count" = "0" ]; then
  echo "  OK: HEAD unchanged across $N_ITER repeated tripwire pulls ($PRE_HEAD2)"; pass=$((pass+1))
else
  echo "  FAIL: HEAD drifted in $drift_count of $N_ITER pulls: expected $PRE_HEAD2, saw$drift_heads"; fail=$((fail+1))
fi

# Mini #1445 v4 test gap: assert git status is clean (no leftover staged/unmerged)
WS_STATUS=$(cd "$FIXTURE_WS" && git status --porcelain 2>/dev/null)
if [ -z "$WS_STATUS" ]; then
  echo "  OK: git status clean after tripwire (no leftover staged/unmerged paths)"; pass=$((pass+1))
else
  echo "  FAIL: git status not clean after tripwire:"; printf '%s\n' "$WS_STATUS" | head -5; fail=$((fail+1))
fi

# ============================================================================
echo
echo "==== Test 13: .env SUTANDO_MEMORY_REPO legacy alias (PR-2 — deprecated but honored) ===="
# PR-2 dropped SUTANDO_VAULT env-var support. The .env legacy alias
# SUTANDO_MEMORY_REPO is still warn-and-honored for one release. Test:
# write .env with SUTANDO_MEMORY_REPO + no --vault-url + no config field →
# script resolves vault from .env legacy + prints deprecation warning.

echo "SUTANDO_MEMORY_REPO=$FIXTURE_VAULT" > "$FIXTURE_REPO/.env"

out_legacy_alias=$(env \
    SUTANDO_REPO_DIR="$FIXTURE_REPO" \
    SUTANDO_WORKSPACE="$FIXTURE_WS" \
    SUTANDO_TEST_MODE=1 \
    bash "$SYNC" --status 2>&1; echo "EXIT=$?")
legacy_exit=$(printf '%s' "$out_legacy_alias" | sed -n 's/^EXIT=//p' | tail -1)

if [ "$legacy_exit" = "0" ]; then
  echo "  OK: --status exits 0 with only SUTANDO_MEMORY_REPO in .env"; pass=$((pass+1))
else
  echo "  FAIL: --status exited $legacy_exit on legacy-alias .env: $out_legacy_alias"; fail=$((fail+1))
fi

case "$out_legacy_alias" in
  *"SUTANDO_MEMORY_REPO is deprecated"*)
    echo "  OK: legacy-alias deprecation warning surfaced"; pass=$((pass+1)) ;;
  *) echo "  FAIL: legacy-alias deprecation warning missing: $out_legacy_alias"; fail=$((fail+1)) ;;
esac

case "$out_legacy_alias" in
  *"$FIXTURE_VAULT"*)
    echo "  OK: vault URL resolved from .env legacy alias"; pass=$((pass+1)) ;;
  *) echo "  FAIL: vault URL not resolved from legacy .env: $out_legacy_alias"; fail=$((fail+1)) ;;
esac

rm -f "$FIXTURE_REPO/.env"

# ============================================================================
echo
echo "==== Test 14: --vault-url CLI flag (PR-2 — canonical explicit) ===="
# Run --status WITHOUT any .env, WITHOUT SUTANDO_VAULT (removed in PR-2),
# WITHOUT vault.remote_url in config — only --vault-url flag. Should resolve.

out_flag=$(env \
    SUTANDO_REPO_DIR="$FIXTURE_REPO" \
    SUTANDO_WORKSPACE="$FIXTURE_WS" \
    SUTANDO_TEST_MODE=1 \
    bash "$SYNC" --vault-url "$FIXTURE_VAULT" --status 2>&1; echo "EXIT=$?")
flag_exit=$(printf '%s' "$out_flag" | sed -n 's/^EXIT=//p' | tail -1)

if [ "$flag_exit" = "0" ]; then
  echo "  OK: --status exits 0 with --vault-url flag"; pass=$((pass+1))
else
  echo "  FAIL: --status exited $flag_exit on --vault-url: $out_flag"; fail=$((fail+1))
fi

case "$out_flag" in
  *"$FIXTURE_VAULT"*)
    echo "  OK: vault URL resolved from --vault-url flag"; pass=$((pass+1)) ;;
  *) echo "  FAIL: vault URL not resolved from flag: $out_flag"; fail=$((fail+1)) ;;
esac

# Flag must NOT trigger legacy-alias deprecation warning
case "$out_flag" in
  *"SUTANDO_MEMORY_REPO is deprecated"*)
    echo "  FAIL: --vault-url spuriously triggered legacy-alias warning"; fail=$((fail+1)) ;;
  *)
    echo "  OK: --vault-url does NOT trigger legacy-alias warning"; pass=$((pass+1)) ;;
esac

# ============================================================================
echo
echo "==== Test 15: vault.remote_url from sutando.config.local.json (PR-2 — canonical config) ===="
# Write vault.remote_url into sutando.config.local.json + run with NO --vault-url
# flag + NO .env → should resolve via config file (the recommended path).

cat > "$FIXTURE_REPO/sutando.config.local.json" <<JSON
{"vault": {"remote_url": "$FIXTURE_VAULT"}}
JSON

out_config=$(env \
    SUTANDO_REPO_DIR="$FIXTURE_REPO" \
    SUTANDO_WORKSPACE="$FIXTURE_WS" \
    SUTANDO_TEST_MODE=1 \
    bash "$SYNC" --status 2>&1; echo "EXIT=$?")
config_exit=$(printf '%s' "$out_config" | sed -n 's/^EXIT=//p' | tail -1)

if [ "$config_exit" = "0" ]; then
  echo "  OK: --status exits 0 with vault.remote_url from local config"; pass=$((pass+1))
else
  echo "  FAIL: --status exited $config_exit on config-driven vault: $out_config"; fail=$((fail+1))
fi

case "$out_config" in
  *"$FIXTURE_VAULT"*)
    echo "  OK: vault URL resolved from sutando.config.local.json"; pass=$((pass+1)) ;;
  *) echo "  FAIL: vault URL not resolved from config: $out_config"; fail=$((fail+1)) ;;
esac

# Config-driven path must NOT trigger legacy deprecation warning
case "$out_config" in
  *"SUTANDO_MEMORY_REPO is deprecated"*)
    echo "  FAIL: config-driven path spuriously triggered legacy warning"; fail=$((fail+1)) ;;
  *)
    echo "  OK: config-driven path does NOT trigger legacy warning"; pass=$((pass+1)) ;;
esac

# Cleanup: restore original empty local config
echo '{}' > "$FIXTURE_REPO/sutando.config.local.json"

# ============================================================================
echo
echo "==== Test 16: SUTANDO_VAULT env var is NO LONGER honored (PR-2 — removed) ===="
# Pre-PR-2, SUTANDO_VAULT was the canonical env var. PR-2 removed it because
# config-file + --vault-url cover both canonical and override cases. Setting
# the env var alone (no flag, no config, no .env) should NOT resolve vault.

ENV_ONLY_VAULT="$FIXTURE_VAULT-env-var-only"
# Not $FIXTURE_VAULT: this workspace was --init'd against it, so its `origin`
# supplies the same URL and a match would not say which source produced it.

out_removed=$(env \
    SUTANDO_REPO_DIR="$FIXTURE_REPO" \
    SUTANDO_WORKSPACE="$FIXTURE_WS" \
    SUTANDO_TEST_MODE=1 \
    SUTANDO_VAULT="$ENV_ONLY_VAULT" \
    bash "$SYNC" --status 2>&1; echo "EXIT=$?")

# Status should still exit 0 (it doesn't require vault to be resolved),
# but VAULT_URL must NOT match the env-var-only URL
case "$out_removed" in
  *"$ENV_ONLY_VAULT"*)
    echo "  FAIL: SUTANDO_VAULT env var was still honored (should be removed)"; fail=$((fail+1)) ;;
  *)
    echo "  OK: SUTANDO_VAULT env var ignored as expected"; pass=$((pass+1)) ;;
esac

# ============================================================================
echo
echo "==== Test 17: --vault-url priority over legacy .env (PR-2) ===="
# Set BOTH --vault-url AND .env SUTANDO_MEMORY_REPO. Flag must win.

OTHER_VAULT="$TEST_ROOT/other-vault.git"
git init -q --bare "$OTHER_VAULT"
echo "SUTANDO_MEMORY_REPO=$OTHER_VAULT" > "$FIXTURE_REPO/.env"

out_pri=$(env \
    SUTANDO_REPO_DIR="$FIXTURE_REPO" \
    SUTANDO_WORKSPACE="$FIXTURE_WS" \
    SUTANDO_TEST_MODE=1 \
    bash "$SYNC" --vault-url "$FIXTURE_VAULT" --status 2>&1)

# Flag value must be present
case "$out_pri" in
  *"$FIXTURE_VAULT"*)
    echo "  OK: --vault-url wins over .env legacy"; pass=$((pass+1)) ;;
  *) echo "  FAIL: --vault-url did not win over .env: $out_pri"; fail=$((fail+1)) ;;
esac

# .env value must NOT be the resolved vault (flag wins). Check that the
# OTHER_VAULT path doesn't appear in the VAULT_URL line specifically — it may
# appear elsewhere in status output but not as the resolved value.
if printf '%s' "$out_pri" | grep -E "^VAULT_URL:" | grep -qF "$OTHER_VAULT"; then
  echo "  FAIL: .env value used as VAULT_URL despite --vault-url flag"; fail=$((fail+1))
else
  echo "  OK: .env legacy value NOT picked when --vault-url present"; pass=$((pass+1))
fi

rm -f "$FIXTURE_REPO/.env"

# ============================================================================
echo
echo "==== Test 18: sync-memory.sh deprecation banner (PR-2) ===="
# sync-memory.sh stays functional but emits a one-line deprecation banner
# pointing at sync-workspace.sh.

# Copy the (real, modified) sync-memory.sh into the fixture
cp "$REPO/scripts/sync-memory.sh" "$FIXTURE_REPO/scripts/"
SYNC_MEM="$FIXTURE_REPO/scripts/sync-memory.sh"

# Invoke with a flag that triggers early exit (e.g. SUTANDO_MEMORY_REPO unset
# → script bails). We just want to see if the banner emits.
# NEUTRALISE the REAL memory-repo resolution before invoking (incident 2026-07-30).
# The comment above assumed "SUTANDO_MEMORY_REPO unset -> script bails". On a host
# where it IS set (from .env or sutando.config.local.json) the script does NOT bail:
# it rsyncs the operator's real memory tree into ~/.sutando/memory-sync and PUSHES
# to the real remote. That happened — commit 8de3582 landed on
# github.com/sonichi/sutando-memory authored `sync-workspace-test@invalid`, 360
# files, while this suite reported 89/89 PASS.
#
# It was previously masked: the push died on "Author identity unknown". Pinning a git
# identity for CI (#2438) removed that accidental brake and turned a hard failure into
# a silent successful push. The identity pin is correct; relying on its ABSENCE as a
# safety net was the latent bug.
#
# So: override every input the script uses to find a real repo — the URL, the local
# clone dir, and HOME (which the default clone path is derived from). A test must not
# be able to reach a real remote even when the host is fully configured.
_t18_home="$(mktemp -d)"
out_banner=$(env \
    SUTANDO_REPO_DIR="$FIXTURE_REPO" \
    SUTANDO_WORKSPACE="$FIXTURE_WS" \
    HOME="$_t18_home" \
    SUTANDO_MEMORY_REPO= \
    SUTANDO_MEMORY_SYNC_DIR="$_t18_home/memory-sync" \
    GIT_ALLOW_PROTOCOL=none \
    bash "$SYNC_MEM" 2>&1 || true)

case "$out_banner" in
  *"DEPRECATED"*"sync-workspace.sh"*)
    echo "  OK: sync-memory.sh prints deprecation banner pointing at sync-workspace.sh"; pass=$((pass+1)) ;;
  *) echo "  FAIL: sync-memory.sh missing deprecation banner: $out_banner" | head -5; fail=$((fail+1)) ;;
esac

# Suppress flag should silence it
out_silent=$(env \
    SUTANDO_REPO_DIR="$FIXTURE_REPO" \
    SUTANDO_WORKSPACE="$FIXTURE_WS" \
    SUTANDO_SYNC_MEMORY_SUPPRESS_DEPRECATION=1 \
    bash "$SYNC_MEM" 2>&1 || true)

case "$out_silent" in
  *"DEPRECATED"*) echo "  FAIL: SUPPRESS flag did not silence deprecation banner"; fail=$((fail+1)) ;;
  *) echo "  OK: SUTANDO_SYNC_MEMORY_SUPPRESS_DEPRECATION=1 silences banner"; pass=$((pass+1)) ;;
esac

# ============================================================================
echo
echo "==== Test 19: graceful fall-through when sutando-config.sh vault-url returns empty (Pro #1446) ===="
# Pro's hold flag: "is sutando-config.sh vault-url implemented, or does the
# helper silently return empty and fall through to deprecated .env?"
# This test stages the explicit fall-through path:
#   - config has NO vault.remote_url (helper returns empty)
#   - NO --vault-url flag
#   - .env HAS SUTANDO_MEMORY_REPO
# Expected: script resolves URL via .env legacy + emits deprecation warning.
# Proves the silent-no-op DOES gracefully degrade (config helper empty → .env
# fallback fires, not a crash, not a loop).

# Verify the helper itself returns empty when no remote_url in config
helper_out="$(SUTANDO_REPO_DIR="$FIXTURE_REPO" \
              SUTANDO_WORKSPACE="$FIXTURE_WS" \
              SUTANDO_TEST_MODE=1 \
              bash "$FIXTURE_REPO/scripts/sutando-config.sh" vault-url 2>/dev/null)"
if [ -z "$helper_out" ]; then
  echo "  OK: sutando-config.sh vault-url returns empty when config has no remote_url"; pass=$((pass+1))
else
  echo "  FAIL: helper returned non-empty for config-without-remote_url: $helper_out"; fail=$((fail+1))
fi

# Stage the fall-through path: config empty + .env has legacy alias
echo "SUTANDO_MEMORY_REPO=$FIXTURE_VAULT" > "$FIXTURE_REPO/.env"

out_fallthru=$(env \
    SUTANDO_REPO_DIR="$FIXTURE_REPO" \
    SUTANDO_WORKSPACE="$FIXTURE_WS" \
    SUTANDO_TEST_MODE=1 \
    bash "$SYNC" --status 2>&1; echo "EXIT=$?")
fallthru_exit=$(printf '%s' "$out_fallthru" | sed -n 's/^EXIT=//p' | tail -1)

if [ "$fallthru_exit" = "0" ]; then
  echo "  OK: --status exits 0 with empty config + legacy .env (graceful fall-through)"; pass=$((pass+1))
else
  echo "  FAIL: --status crashed/exited $fallthru_exit on fall-through: $out_fallthru"; fail=$((fail+1))
fi

case "$out_fallthru" in
  *"SUTANDO_MEMORY_REPO is deprecated"*)
    echo "  OK: deprecation warning fired (correct fall-through path used)"; pass=$((pass+1)) ;;
  *) echo "  FAIL: no deprecation warning on fall-through — config-path might be silently winning"; fail=$((fail+1)) ;;
esac

case "$out_fallthru" in
  *"$FIXTURE_VAULT"*)
    echo "  OK: vault URL resolved via .env legacy after empty config"; pass=$((pass+1)) ;;
  *) echo "  FAIL: vault URL not resolved at all: $out_fallthru"; fail=$((fail+1)) ;;
esac

rm -f "$FIXTURE_REPO/.env"

# ============================================================================
echo
echo "==== Test 20: vault.sync.include from config drives carrier set (PR-3 + leak fix) ===="
# Post-leak-fix: vault.sync.include drives the un-ignore allowlist baked
# into .git/info/exclude (per-clone, opaque to outer sutando repo). Verify
# behavior end-to-end: files under each include path get pushed to vault.

rm -rf "$FIXTURE_WS"
mkdir -p "$FIXTURE_WS"
rm -rf "$FIXTURE_VAULT" && git init -q --bare "$FIXTURE_VAULT"

cat > "$FIXTURE_REPO/sutando.config.local.json" <<'JSON'
{
  "vault": {
    "sync": {
      "include": [
        "notes/",
        "pending-questions.md",
        "build_log.md",
        ".claude-sutando/projects/*/memory/",
        "custom-dir/"
      ]
    }
  }
}
JSON

# Create files under each include path
mkdir -p "$FIXTURE_WS/notes" "$FIXTURE_WS/custom-dir"
echo "n" > "$FIXTURE_WS/notes/n.md"
echo "c" > "$FIXTURE_WS/custom-dir/c.md"
echo "bl" > "$FIXTURE_WS/build_log.md"
echo "pq" > "$FIXTURE_WS/pending-questions.md"

run_sync --init 2>&1 | head -5 >/dev/null || true

# All carrier-path files must be in the vault under the host branch
all_in_vault=1
for path in "notes/n.md" "custom-dir/c.md" "build_log.md" "pending-questions.md"; do
  git --git-dir="$FIXTURE_VAULT" show "${HOST_BRANCH}:${path}" >/dev/null 2>&1 || all_in_vault=0
done
if [ "$all_in_vault" = "1" ]; then
  echo "  OK: defaults + custom include all pushed to vault"; pass=$((pass+1))
else
  echo "  FAIL: some carrier files missing from vault"; fail=$((fail+1))
fi

if git --git-dir="$FIXTURE_VAULT" show "${HOST_BRANCH}:custom-dir/c.md" >/dev/null 2>&1; then
  echo "  OK: custom include 'custom-dir/' from sutando.config.local.json pushed"; pass=$((pass+1))
else
  echo "  FAIL: custom include NOT pushed"; fail=$((fail+1))
fi

rm -rf "$FIXTURE_WS/notes" "$FIXTURE_WS/custom-dir" "$FIXTURE_WS/build_log.md" "$FIXTURE_WS/pending-questions.md"
echo '{}' > "$FIXTURE_REPO/sutando.config.local.json"

# ============================================================================
echo
echo "==== Test 21: vault.sync.exclude carves out from include (PR-3 + leak fix) ===="
# Post-leak-fix: exclude is emitted into .git/info/exclude AFTER the
# include un-ignores so gitignore last-match wins on the carve-out path.
# Verify behavioral end: data/foo.md IS in vault, while data/secret/key.txt
# is NOT.

cat > "$FIXTURE_REPO/sutando.config.local.json" <<'JSON'
{
  "vault": {
    "sync": {
      "include": ["data/"],
      "exclude": ["data/secret/"]
    }
  }
}
JSON

rm -rf "$FIXTURE_WS"
rm -rf "$FIXTURE_VAULT" && git init -q --bare "$FIXTURE_VAULT"
mkdir -p "$FIXTURE_WS/data/secret"
echo "ok" > "$FIXTURE_WS/data/foo.md"
echo "shh" > "$FIXTURE_WS/data/secret/key.txt"

run_sync --init 2>&1 | head -5 >/dev/null || true

if git --git-dir="$FIXTURE_VAULT" show "${HOST_BRANCH}:data/foo.md" >/dev/null 2>&1; then
  echo "  OK: data/foo.md pushed (included via 'data/')"; pass=$((pass+1))
else
  echo "  FAIL: data/foo.md NOT pushed"; fail=$((fail+1))
fi

if git --git-dir="$FIXTURE_VAULT" show "${HOST_BRANCH}:data/secret/key.txt" >/dev/null 2>&1; then
  echo "  FAIL: data/secret/key.txt was pushed (exclude didn't carve out)"; fail=$((fail+1))
else
  echo "  OK: data/secret/key.txt NOT pushed (exclude carved it out)"; pass=$((pass+1))
fi

rm -rf "$FIXTURE_WS/data"
echo '{}' > "$FIXTURE_REPO/sutando.config.local.json"

# ============================================================================
echo
echo "==== Test 22: nested include path is tracked end-to-end (PR-3 + leak fix) ===="
# Post-leak-fix: ancestor-chain un-ignore rules live in .git/info/exclude
# (opaque to outer sutando repo) so a nested include like `a/b/c/` walks
# its ancestors safely. Verify behavioral end: a deeply-nested include
# results in tracked files in the vault.

cat > "$FIXTURE_REPO/sutando.config.local.json" <<'JSON'
{
  "vault": {
    "sync": {
      "include": ["a/b/c/"]
    }
  }
}
JSON

rm -rf "$FIXTURE_WS"
rm -rf "$FIXTURE_VAULT" && git init -q --bare "$FIXTURE_VAULT"
mkdir -p "$FIXTURE_WS/a/b/c"
echo "nested" > "$FIXTURE_WS/a/b/c/leaf.md"

run_sync --init 2>&1 | head -5 >/dev/null || true

if git --git-dir="$FIXTURE_VAULT" show "${HOST_BRANCH}:a/b/c/leaf.md" >/dev/null 2>&1; then
  echo '  OK: nested a/b/c/leaf.md pushed (ancestor-chain un-ignore in .git/info/exclude)'; pass=$((pass+1))
else
  echo "  FAIL: nested file NOT pushed"; fail=$((fail+1))
fi

rm -rf "$FIXTURE_WS/a"
echo '{}' > "$FIXTURE_REPO/sutando.config.local.json"

# ============================================================================
echo
echo "==== Test 24: two workspaces on same host → distinct branches (wsId scheme) ===="
# When two Sutando installs run on the same machine (same hostname) but
# different workspaces (different paths), they MUST push to distinct
# vault branches. Before wsId: both would clobber `host/<hostname>`.
# After wsId: `host/<hostname>/<wsIdA>` vs `host/<hostname>/<wsIdB>`.
TEST24_VAULT="$TEST_ROOT/vault-24.git"
git init -q --bare "$TEST24_VAULT"

# Workspace A
WSA_WS="$TEST_ROOT/ws-A"
WSA_REPO="$TEST_ROOT/ws-A-repo"
mkdir -p "$WSA_WS" "$WSA_REPO/scripts" "$WSA_REPO/src"
touch "$WSA_REPO/CLAUDE.md"
git init -q "$WSA_REPO"
cp "$REPO/scripts/sync-workspace.sh" "$WSA_REPO/scripts/"
cp "$REPO/scripts/sutando-config.sh" "$WSA_REPO/scripts/"
# sutando-config.sh sources this helper (#2599)
cp "$REPO/scripts/python-binary.sh" "$WSA_REPO/scripts/"
cp "$REPO/src/sutando_config.py" "$WSA_REPO/src/"
cp "$FIXTURE_REPO/sutando.config.json" "$WSA_REPO/"
WSA_SLUG=$(printf '%s' "$WSA_REPO" | sed 's|/|-|g')
mkdir -p "$WSA_WS/.claude-sutando/projects/${WSA_SLUG}/memory"
mkdir -p "$WSA_WS/notes"
echo "from workspace A" > "$WSA_WS/.claude-sutando/projects/${WSA_SLUG}/memory/feedback_wsA.md"

"${BARE_ENV[@]}" \
    SUTANDO_REPO_DIR="$WSA_REPO" \
    SUTANDO_WORKSPACE="$WSA_WS" \
    SUTANDO_TEST_MODE=1 \
    SUTANDO_HOST_OVERRIDE=samehost \
    SUTANDO_WS_ID_OVERRIDE=t24wsa \
    bash "$WSA_REPO/scripts/sync-workspace.sh" --vault-url "$TEST24_VAULT" --init 2>&1 | tail -3 >/dev/null

# Workspace B — SAME host (samehost) but different workspace path → different wsId
WSB_WS="$TEST_ROOT/ws-B"
WSB_REPO="$TEST_ROOT/ws-B-repo"
mkdir -p "$WSB_WS" "$WSB_REPO/scripts" "$WSB_REPO/src"
touch "$WSB_REPO/CLAUDE.md"
git init -q "$WSB_REPO"
cp "$REPO/scripts/sync-workspace.sh" "$WSB_REPO/scripts/"
cp "$REPO/scripts/sutando-config.sh" "$WSB_REPO/scripts/"
# sutando-config.sh sources this helper (#2599)
cp "$REPO/scripts/python-binary.sh" "$WSB_REPO/scripts/"
cp "$REPO/src/sutando_config.py" "$WSB_REPO/src/"
cp "$FIXTURE_REPO/sutando.config.json" "$WSB_REPO/"
WSB_SLUG=$(printf '%s' "$WSB_REPO" | sed 's|/|-|g')
mkdir -p "$WSB_WS/.claude-sutando/projects/${WSB_SLUG}/memory"
mkdir -p "$WSB_WS/notes"
echo "from workspace B" > "$WSB_WS/.claude-sutando/projects/${WSB_SLUG}/memory/feedback_wsB.md"

"${BARE_ENV[@]}" \
    SUTANDO_REPO_DIR="$WSB_REPO" \
    SUTANDO_WORKSPACE="$WSB_WS" \
    SUTANDO_TEST_MODE=1 \
    SUTANDO_HOST_OVERRIDE=samehost \
    SUTANDO_WS_ID_OVERRIDE=t24wsb \
    bash "$WSB_REPO/scripts/sync-workspace.sh" --vault-url "$TEST24_VAULT" --init 2>&1 | tail -3 >/dev/null

# Both branches present in vault, side-by-side
WSA_SHA=$(git --git-dir="$TEST24_VAULT" rev-parse refs/heads/host/samehost/t24wsa 2>/dev/null || echo "")
WSB_SHA=$(git --git-dir="$TEST24_VAULT" rev-parse refs/heads/host/samehost/t24wsb 2>/dev/null || echo "")
if [ -n "$WSA_SHA" ] && [ -n "$WSB_SHA" ]; then
  echo "  OK: host/samehost/t24wsa AND host/samehost/t24wsb both present in vault"; pass=$((pass+1))
else
  echo "  FAIL: branches missing (A=$WSA_SHA B=$WSB_SHA)"; fail=$((fail+1))
fi

# WSA's content NOT in WSB's branch, and vice-versa (siloed)
if git --git-dir="$TEST24_VAULT" cat-file -e "refs/heads/host/samehost/t24wsa:.claude-sutando/projects/${WSA_SLUG}/memory/feedback_wsA.md" 2>/dev/null \
   && ! git --git-dir="$TEST24_VAULT" cat-file -e "refs/heads/host/samehost/t24wsa:.claude-sutando/projects/${WSB_SLUG}/memory/feedback_wsB.md" 2>/dev/null; then
  echo "  OK: wsA branch contains wsA's content and NOT wsB's"; pass=$((pass+1))
else
  echo "  FAIL: wsA branch siloing broken"; fail=$((fail+1))
fi

# Persistence: re-run --init on wsA without override → reads existing wsId from file
WSA_PERSISTED_ID=$(tr -d '[:space:]' < "$WSA_WS/.sutando-vault/ws-id" 2>/dev/null || echo "")
if [ "$WSA_PERSISTED_ID" = "t24wsa" ]; then
  echo "  OK: wsId t24wsa persisted to $WSA_WS/.sutando-vault/ws-id"; pass=$((pass+1))
else
  echo "  FAIL: wsId not persisted (got '$WSA_PERSISTED_ID', expected 't24wsa')"; fail=$((fail+1))
fi

# Re-run --init on wsA WITHOUT override → must NOT regenerate, reads persisted
RERUN_OUT=$("${BARE_ENV[@]}" \
    SUTANDO_REPO_DIR="$WSA_REPO" \
    SUTANDO_WORKSPACE="$WSA_WS" \
    SUTANDO_TEST_MODE=1 \
    SUTANDO_HOST_OVERRIDE=samehost \
    bash "$WSA_REPO/scripts/sync-workspace.sh" --vault-url "$TEST24_VAULT" --status 2>&1)
case "$RERUN_OUT" in
  *"WS_ID:         t24wsa"*)
    echo "  OK: --status reads persisted wsId without regenerating"; pass=$((pass+1)) ;;
  *)
    echo "  FAIL: --status did not surface persisted wsId. Output: $RERUN_OUT"; fail=$((fail+1)) ;;
esac

# ============================================================================
echo
echo "==== Test 23: --pull-only handles unrelated histories across fresh hosts (Codex P1.3) ===="
# Two hosts that each run `--init` from scratch against the SAME bare vault
# produce TWO unrelated initial commits — no common ancestor. Pre-fix, the
# first cross-host `git merge` died with "refusing to merge unrelated
# histories" and `--pull-only` silently "succeeded" with 0 peers merged.
# This test sets up that exact topology and verifies the second host's
# pull-only succeeds AND surfaces the peer's content into the local
# workspace.
TEST23_VAULT="$TEST_ROOT/vault-23.git"
git init -q --bare "$TEST23_VAULT"

# Host A: fresh workspace + --init against the shared vault
HOSTA_WS="$TEST_ROOT/hostA-ws"
HOSTA_REPO="$TEST_ROOT/hostA-repo"
mkdir -p "$HOSTA_WS" "$HOSTA_REPO/scripts" "$HOSTA_REPO/src"
touch "$HOSTA_REPO/CLAUDE.md"
git init -q "$HOSTA_REPO"
cp "$REPO/scripts/sync-workspace.sh" "$HOSTA_REPO/scripts/"
cp "$REPO/scripts/sutando-config.sh" "$HOSTA_REPO/scripts/"
# sutando-config.sh sources this helper (#2599)
cp "$REPO/scripts/python-binary.sh" "$HOSTA_REPO/scripts/"
cp "$REPO/src/sutando_config.py" "$HOSTA_REPO/src/"
cp "$FIXTURE_REPO/sutando.config.json" "$HOSTA_REPO/"
HOSTA_SLUG=$(printf '%s' "$HOSTA_REPO" | sed 's|/|-|g')
mkdir -p "$HOSTA_WS/.claude-sutando/projects/${HOSTA_SLUG}/memory"
mkdir -p "$HOSTA_WS/notes"
echo "from hostA" > "$HOSTA_WS/.claude-sutando/projects/${HOSTA_SLUG}/memory/feedback_hostA.md"
echo "hostA note" > "$HOSTA_WS/notes/hostA-note.md"

# Run --init on host A — hostname is the same across both hosts (same machine
# running the test), so we override HOST per-invocation via the
# SUTANDO_HOST_OVERRIDE test-only shim in the script.
"${BARE_ENV[@]}" \
    SUTANDO_REPO_DIR="$HOSTA_REPO" \
    SUTANDO_WORKSPACE="$HOSTA_WS" \
    SUTANDO_TEST_MODE=1 \
    SUTANDO_HOST_OVERRIDE=hostA \
    SUTANDO_WS_ID_OVERRIDE=t23wsa \
    bash "$HOSTA_REPO/scripts/sync-workspace.sh" --vault-url "$TEST23_VAULT" --init 2>&1 | tail -3 >/dev/null

# Host B: ALSO fresh, ALSO --init, ALSO pushes to the SAME vault — but with
# a DIFFERENT hostname → different host branch, independent root commit.
HOSTB_WS="$TEST_ROOT/hostB-ws"
HOSTB_REPO="$TEST_ROOT/hostB-repo"
mkdir -p "$HOSTB_WS" "$HOSTB_REPO/scripts" "$HOSTB_REPO/src"
touch "$HOSTB_REPO/CLAUDE.md"
git init -q "$HOSTB_REPO"
cp "$REPO/scripts/sync-workspace.sh" "$HOSTB_REPO/scripts/"
cp "$REPO/scripts/sutando-config.sh" "$HOSTB_REPO/scripts/"
# sutando-config.sh sources this helper (#2599)
cp "$REPO/scripts/python-binary.sh" "$HOSTB_REPO/scripts/"
cp "$REPO/src/sutando_config.py" "$HOSTB_REPO/src/"
cp "$FIXTURE_REPO/sutando.config.json" "$HOSTB_REPO/"
HOSTB_SLUG=$(printf '%s' "$HOSTB_REPO" | sed 's|/|-|g')
mkdir -p "$HOSTB_WS/.claude-sutando/projects/${HOSTB_SLUG}/memory"
mkdir -p "$HOSTB_WS/notes"
echo "from hostB" > "$HOSTB_WS/.claude-sutando/projects/${HOSTB_SLUG}/memory/feedback_hostB.md"
echo "hostB note" > "$HOSTB_WS/notes/hostB-note.md"

"${BARE_ENV[@]}" \
    SUTANDO_REPO_DIR="$HOSTB_REPO" \
    SUTANDO_WORKSPACE="$HOSTB_WS" \
    SUTANDO_TEST_MODE=1 \
    SUTANDO_HOST_OVERRIDE=hostB \
    SUTANDO_WS_ID_OVERRIDE=t23wsb \
    bash "$HOSTB_REPO/scripts/sync-workspace.sh" --vault-url "$TEST23_VAULT" --init 2>&1 | tail -3 >/dev/null

# Verify two unrelated host branches exist in the vault (post-wsId shape)
HOSTA_SHA=$(git --git-dir="$TEST23_VAULT" rev-parse refs/heads/host/hostA/t23wsa 2>/dev/null || echo "")
HOSTB_SHA=$(git --git-dir="$TEST23_VAULT" rev-parse refs/heads/host/hostB/t23wsb 2>/dev/null || echo "")
if [ -n "$HOSTA_SHA" ] && [ -n "$HOSTB_SHA" ]; then
  echo "  OK: host/hostA/t23wsa and host/hostB/t23wsb both pushed to vault"; pass=$((pass+1))
else
  echo "  FAIL: one or both host branches missing from vault (A=$HOSTA_SHA B=$HOSTB_SHA)"; fail=$((fail+1))
fi

# Confirm unrelated histories (the pre-condition that triggered the bug)
MERGE_BASE=$(git --git-dir="$TEST23_VAULT" merge-base "$HOSTA_SHA" "$HOSTB_SHA" 2>/dev/null || echo "")
if [ -z "$MERGE_BASE" ]; then
  echo "  OK: hostA and hostB have NO common ancestor (unrelated histories — bug pre-condition)"; pass=$((pass+1))
else
  echo "  FAIL: hostA and hostB share ancestor $MERGE_BASE — test setup wrong"; fail=$((fail+1))
fi

# Now run --pull-only on host B → should merge hostA in via --allow-unrelated-histories
PULL_OUT=$("${BARE_ENV[@]}" \
    SUTANDO_REPO_DIR="$HOSTB_REPO" \
    SUTANDO_WORKSPACE="$HOSTB_WS" \
    SUTANDO_TEST_MODE=1 \
    SUTANDO_HOST_OVERRIDE=hostB \
    SUTANDO_WS_ID_OVERRIDE=t23wsb \
    bash "$HOSTB_REPO/scripts/sync-workspace.sh" --vault-url "$TEST23_VAULT" --pull-only 2>&1)

# Verify hostA's content surfaced into hostB's workspace
HOSTA_VISIBLE_FILE="$HOSTB_WS/.claude-sutando/projects/${HOSTA_SLUG}/memory/feedback_hostA.md"
assert_file_exists "hostA's memory file visible in hostB workspace after pull-only" "$HOSTA_VISIBLE_FILE"
HOSTA_VISIBLE_NOTE="$HOSTB_WS/notes/hostA-note.md"
assert_file_exists "hostA's note visible in hostB workspace after pull-only" "$HOSTA_VISIBLE_NOTE"

# Verify hostB's OWN content still present (merge didn't wipe local)
HOSTB_OWN_FILE="$HOSTB_WS/.claude-sutando/projects/${HOSTB_SLUG}/memory/feedback_hostB.md"
assert_file_exists "hostB's own memory still present after pull-only" "$HOSTB_OWN_FILE"

# Verify hostB's local git head is now a merge commit with 2 parents
cd "$HOSTB_WS"
PARENT_COUNT=$(git cat-file -p HEAD 2>/dev/null | grep -c "^parent " || echo 0)
if [ "$PARENT_COUNT" -ge 2 ]; then
  echo "  OK: hostB HEAD is a merge commit (2+ parents)"; pass=$((pass+1))
else
  echo "  FAIL: hostB HEAD has $PARENT_COUNT parents — expected merge commit"; fail=$((fail+1))
fi
cd "$REPO"

# Confirm the new --allow-unrelated-histories log line fired (visible in stderr)
if echo "$PULL_OUT" | grep -q "unrelated history"; then
  echo "  OK: --pull-only logged 'unrelated history' detection"; pass=$((pass+1))
else
  echo "  FAIL: --pull-only did not log unrelated-history detection; output: $PULL_OUT"; fail=$((fail+1))
fi

# ============================================================================
echo
echo "==== Test 25: --status pairs WS_ID with local workspace path (wsId↔folder discovery) ===="
# After --init, --status output should include a line that pairs the WS_ID
# with the workspace's absolute path on the local host. This is the
# same-host discovery half of the wsId UX work.

rm -rf "$FIXTURE_WS"
mkdir -p "$FIXTURE_WS"
rm -rf "$FIXTURE_VAULT" && git init -q --bare "$FIXTURE_VAULT"
run_sync --init 2>&1 | head -3 >/dev/null || true

status_out=$(run_sync --status 2>&1 || true)
if echo "$status_out" | grep -E '^WS_ID:' | grep -q "$FIXTURE_WS"; then
  echo "  OK: --status WS_ID line pairs the wsId with its local workspace path"; pass=$((pass+1))
else
  echo "  FAIL: --status WS_ID line missing local workspace path; output: $status_out"; fail=$((fail+1))
fi

# ============================================================================
echo
echo "==== Test 26: commit messages carry path= for cross-host wsId↔folder discovery ===="
# Both init and push commit messages should include `path=<workspace_path>`
# so a peer host browsing the vault can map host/<host>/<wsId> back to a
# local folder via `git log host/<host>/<wsId>`.

rm -rf "$FIXTURE_WS"
mkdir -p "$FIXTURE_WS"
rm -rf "$FIXTURE_VAULT" && git init -q --bare "$FIXTURE_VAULT"
run_sync --init 2>&1 | head -3 >/dev/null || true

# Verify the init bootstrap commit carries path=
init_msg=$(git --git-dir="$FIXTURE_VAULT" log -1 --pretty=%s "$HOST_BRANCH" 2>/dev/null || echo "")
case "$init_msg" in
  *"path=$FIXTURE_WS"*)
    echo "  OK: init commit message includes path=$FIXTURE_WS"; pass=$((pass+1)) ;;
  *)
    echo "  FAIL: init commit missing path=; msg: $init_msg"; fail=$((fail+1)) ;;
esac

# Trigger a push by writing a tracked-path file, then verify the push commit
mkdir -p "$FIXTURE_WS/notes"
echo "n" > "$FIXTURE_WS/notes/push-msg-test.md"
run_sync --push-only 2>&1 | head -3 >/dev/null || true

push_msg=$(git --git-dir="$FIXTURE_VAULT" log -1 --pretty=%s "$HOST_BRANCH" 2>/dev/null || echo "")
case "$push_msg" in
  *"path=$FIXTURE_WS"*)
    echo "  OK: push commit message includes path=$FIXTURE_WS"; pass=$((pass+1)) ;;
  *)
    echo "  FAIL: push commit missing path=; msg: $push_msg"; fail=$((fail+1)) ;;
esac

# ============================================================================
echo
echo "==== Test 27: pre-wsId flat branch migrates to wsId scheme (no D/F collision) ===="
# Regression for the #1459 follow-up. A leftover flat `host/<host>` branch
# (local + on the vault) is a leaf ref that D/F-conflicts with the nested
# `host/<host>/<wsId>` ref. Pre-fix the pull-side `checkout -B` failed silently
# (error swallowed by `| tee >/dev/null`), stranding HEAD on the flat branch and
# pushing nothing while reporting success. The migration helper must: carry flat
# history into the wsId branch, push the wsId branch to the vault, retire the
# flat branch (local + remote), and leave HEAD on the wsId branch.
T27_VAULT="$TEST_ROOT/vault-27.git"
git init -q --bare "$T27_VAULT"

T27_WS="$TEST_ROOT/ws-27"
T27_REPO="$TEST_ROOT/ws-27-repo"
mkdir -p "$T27_WS/notes" "$T27_REPO/scripts" "$T27_REPO/src"
touch "$T27_REPO/CLAUDE.md"
git init -q "$T27_REPO"
cp "$REPO/scripts/sync-workspace.sh" "$T27_REPO/scripts/"
cp "$REPO/scripts/sutando-config.sh" "$T27_REPO/scripts/"
# sutando-config.sh sources this helper (#2599)
cp "$REPO/scripts/python-binary.sh" "$T27_REPO/scripts/"
cp "$REPO/src/sutando_config.py" "$T27_REPO/src/"
cp "$FIXTURE_REPO/sutando.config.json" "$T27_REPO/"

# Simulate the PRE-wsId on-disk + vault state: a flat `host/mighost` branch.
# A real pre-wsId workspace would have been initialized by sync-workspace.sh,
# which writes the "Generated by sync-workspace.sh" marker to .git/info/exclude.
# Without that marker the modern init guard fires and exits 1. Write it here to
# simulate a legitimately-initialized-but-old workspace.
echo "pre-wsId content" > "$T27_WS/notes/legacy-note.md"
(
  cd "$T27_WS"
  git init -q
  git symbolic-ref HEAD refs/heads/host/mighost     # begin directly on the flat branch
  git remote add origin "$T27_VAULT"
  mkdir -p .git/info
  printf '# Generated by sync-workspace.sh — do not edit by hand.\n*\n!notes/\n!notes/**\n' > .git/info/exclude
  git add -A
  git -c user.email=t27@test -c user.name=t27 commit -q -m "legacy flat-branch commit"
  git push -q origin refs/heads/host/mighost:refs/heads/host/mighost
)

# Sanity: vault starts with the flat branch.
if git --git-dir="$T27_VAULT" rev-parse refs/heads/host/mighost >/dev/null 2>&1; then
  echo "  OK: vault starts with flat branch host/mighost"; pass=$((pass+1))
else
  echo "  FAIL: test setup — flat branch not in vault"; fail=$((fail+1))
fi

# Run the NEW sync (default bidirectional). Migration should fire.
T27_OUT=$("${BARE_ENV[@]}" \
    SUTANDO_REPO_DIR="$T27_REPO" \
    SUTANDO_WORKSPACE="$T27_WS" \
    SUTANDO_TEST_MODE=1 \
    SUTANDO_HOST_OVERRIDE=mighost \
    SUTANDO_WS_ID_OVERRIDE=t27mig \
    bash "$T27_REPO/scripts/sync-workspace.sh" --vault-url "$T27_VAULT" 2>&1)

if echo "$T27_OUT" | grep -q "migrating local flat branch host/mighost"; then
  echo "  OK: migration message surfaced"; pass=$((pass+1))
else
  echo "  FAIL: no migration message. Output: $T27_OUT"; fail=$((fail+1))
fi

# Vault flat branch retired.
if ! git --git-dir="$T27_VAULT" rev-parse refs/heads/host/mighost >/dev/null 2>&1; then
  echo "  OK: vault flat branch host/mighost retired"; pass=$((pass+1))
else
  echo "  FAIL: vault flat branch host/mighost still present"; fail=$((fail+1))
fi

# Vault wsId branch present, carrying the migrated content.
if git --git-dir="$T27_VAULT" cat-file -e refs/heads/host/mighost/t27mig:notes/legacy-note.md 2>/dev/null; then
  echo "  OK: vault wsId branch host/mighost/t27mig carries migrated content"; pass=$((pass+1))
else
  echo "  FAIL: wsId branch missing or content not migrated"; fail=$((fail+1))
fi

# Local HEAD on the wsId branch; flat branch gone locally.
T27_HEAD=$(cd "$T27_WS" && git symbolic-ref --short HEAD 2>/dev/null || echo "")
assert_eq "local HEAD on wsId branch after migration" "host/mighost/t27mig" "$T27_HEAD"
if ( cd "$T27_WS" && ! git show-ref --quiet refs/heads/host/mighost ); then
  echo "  OK: local flat branch host/mighost deleted"; pass=$((pass+1))
else
  echo "  FAIL: local flat branch host/mighost still present"; fail=$((fail+1))
fi

# ============================================================================
echo
echo "==== Test 28: clean tree re-pushes a commit the remote never received (push-retry gap) ===="
# Regression: a failed/lost initial push left the host branch stale because
# _push_only_impl returned early on a clean tree without checking whether the
# remote actually has HEAD. Authoritative ls-remote check now recovers it.
T28_ROOT="$TEST_ROOT/t28"; mkdir -p "$T28_ROOT"
T28_VAULT="$T28_ROOT/vault.git"; git init -q --bare "$T28_VAULT"
T28_WS="$T28_ROOT/ws"; mkdir -p "$T28_WS/notes"; echo "n" > "$T28_WS/notes/t28.md"
t28_env=(SUTANDO_REPO_DIR="$FIXTURE_REPO" SUTANDO_WORKSPACE="$T28_WS" SUTANDO_TEST_MODE=1 SUTANDO_WS_ID_OVERRIDE=t28ws SUTANDO_HOST_OVERRIDE=t28host
  SUTANDO_SYNC_LOCK_DIR="$TEST_ROOT/sync.lock.d")
T28_BR="refs/heads/host/t28host/t28ws"
env "${t28_env[@]}" bash "$SYNC" --vault-url "$T28_VAULT" --init >/dev/null 2>&1
# Simulate a lost / never-completed push: branch gone from the vault, tree clean.
git --git-dir="$T28_VAULT" update-ref -d "$T28_BR" 2>/dev/null
t28_out=$(env "${t28_env[@]}" bash "$SYNC" --vault-url "$T28_VAULT" --push-only 2>&1)
if git --git-dir="$T28_VAULT" show-ref --quiet "$T28_BR"; then
  echo "  OK: clean-tree --push-only restored the unpushed branch to the vault"; pass=$((pass+1))
else
  echo "  FAIL: branch not restored; push-only output: $t28_out"; fail=$((fail+1))
fi
case "$t28_out" in
  *"previously-unpushed"*) echo "  OK: push-only reported the recovery push"; pass=$((pass+1)) ;;
  *) echo "  FAIL: no recovery-push message: $t28_out"; fail=$((fail+1)) ;;
esac
# A subsequent clean tick, remote now up to date, must stay a no-op (not re-push forever).
t28_noop=$(env "${t28_env[@]}" bash "$SYNC" --vault-url "$T28_VAULT" --push-only 2>&1)
case "$t28_noop" in
  *"remote up to date"*) echo "  OK: subsequent clean tick is a no-op (remote up to date)"; pass=$((pass+1)) ;;
  *"previously-unpushed"*) echo "  FAIL: re-pushed when remote already up to date: $t28_noop"; fail=$((fail+1)) ;;
  *) echo "  FAIL: unexpected no-op output: $t28_noop"; fail=$((fail+1)) ;;
esac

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
echo "==== Test 39: a rollback that cannot save local edits does not reset or push (#5107) ===="
# Host A with a tracked file grown past the cap (an uncommitted edit) and a local deletion,
# about to pull a peer's refused mass deletion. $1 = id. Sets R_* and r_*.
_rollback_fixture() {
  R_ROOT="$TEST_ROOT/$1"; mkdir -p "$R_ROOT/bin"
  R_VAULT="$R_ROOT/vault.git"; git init -q --bare "$R_VAULT"
  R_A="$R_ROOT/wsA"; mkdir -p "$R_A/notes"; echo a > "$R_A/notes/a.md"
  R_B="$R_ROOT/wsB"; mkdir -p "$R_B/notes"
  for _i in 1 2 3; do echo "$_i" > "$R_B/notes/n$_i.md"; done
  r_a=(SUTANDO_REPO_DIR="$FIXTURE_REPO" SUTANDO_WORKSPACE="$R_A" SUTANDO_TEST_MODE=1 SUTANDO_WS_ID_OVERRIDE="${1}a" SUTANDO_HOST_OVERRIDE="${1}hostA"
    SUTANDO_SYNC_LOCK_DIR="$TEST_ROOT/sync.lock.d" SUTANDO_SYNC_MAX_FILE_MB=1)
  r_b=(SUTANDO_REPO_DIR="$FIXTURE_REPO" SUTANDO_WORKSPACE="$R_B" SUTANDO_TEST_MODE=1 SUTANDO_WS_ID_OVERRIDE="${1}b" SUTANDO_HOST_OVERRIDE="${1}hostB"
    SUTANDO_SYNC_LOCK_DIR="$TEST_ROOT/sync.lock.d")
  R_BR="host/${1}hostA/${1}a"
  env "${r_a[@]}" bash "$SYNC" --vault-url "$R_VAULT" --init >/dev/null 2>&1
  env "${r_b[@]}" bash "$SYNC" --vault-url "$R_VAULT" --init >/dev/null 2>&1
  echo small > "$R_A/notes/grow.bin"; echo gone > "$R_A/notes/del.md"
  env "${r_a[@]}" bash "$SYNC" --vault-url "$R_VAULT" --push-only >/dev/null 2>&1 || true
  env "${r_a[@]}" bash "$SYNC" --vault-url "$R_VAULT" --pull-only >/dev/null 2>&1 || true
  rm -f "$R_B"/notes/n*.md
  env "${r_b[@]}" bash "$SYNC" --vault-url "$R_VAULT" --push-only >/dev/null 2>&1 || true
  head -c 2097152 /dev/urandom > "$R_A/notes/grow.bin"; rm -f "$R_A/notes/del.md"
  r_grow=$(git hash-object "$R_A/notes/grow.bin")
  r_tip=$(git --git-dir="$R_VAULT" rev-parse "$R_BR")
}
_vault_has_n1() { git --git-dir="$R_VAULT" cat-file -e "$R_BR:notes/n1.md" 2>/dev/null && echo present || echo gone; }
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
# Two hosts on one vault; $1 = test id. Sets T_VAULT, T_A, T_B, t_a, t_b, T_BR_A.
_two_hosts() {
  local id="$1" repo="${2:-$FIXTURE_REPO}"
  T_ROOT="$TEST_ROOT/$id"; mkdir -p "$T_ROOT"
  T_VAULT="$T_ROOT/vault.git"; git init -q --bare "$T_VAULT"
  T_A="$T_ROOT/wsA"; mkdir -p "$T_A/notes"; echo a > "$T_A/notes/a.md"
  T_B="$T_ROOT/wsB"; mkdir -p "$T_B/notes"; echo b > "$T_B/notes/b.md"
  t_a=(SUTANDO_REPO_DIR="$repo" SUTANDO_WORKSPACE="$T_A" SUTANDO_TEST_MODE=1 SUTANDO_WS_ID_OVERRIDE="${id}a" SUTANDO_HOST_OVERRIDE="${id}hostA"
    SUTANDO_SYNC_LOCK_DIR="$TEST_ROOT/sync.lock.d")
  t_b=(SUTANDO_REPO_DIR="$repo" SUTANDO_WORKSPACE="$T_B" SUTANDO_TEST_MODE=1 SUTANDO_WS_ID_OVERRIDE="${id}b" SUTANDO_HOST_OVERRIDE="${id}hostB"
    SUTANDO_SYNC_LOCK_DIR="$TEST_ROOT/sync.lock.d")
  T_BR_A="host/${id}hostA/${id}a"
  env "${t_a[@]}" bash "$SYNC" --vault-url "$T_VAULT" --init >/dev/null 2>&1
  env "${t_b[@]}" bash "$SYNC" --vault-url "$T_VAULT" --init >/dev/null 2>&1
}
_sync_a() { env "${t_a[@]}" "$@" bash "$SYNC" --vault-url "$T_VAULT" "${SYNC_MODE[@]}" >/dev/null 2>&1 || true; }
_sync_b() { env "${t_b[@]}" "$@" bash "$SYNC" --vault-url "$T_VAULT" "${SYNC_MODE[@]}" >/dev/null 2>&1 || true; }

echo
echo "==== Test 45: a tracked file that grows past the cap alerts the owner once (#5107) ===="
_two_hosts t45 "$T31_REPO"
echo small > "$T_A/notes/grow.bin"; SYNC_MODE=(--push-only); _sync_a
head -c 2097152 /dev/urandom > "$T_A/notes/grow.bin"
_sync_a SUTANDO_SYNC_MAX_FILE_MB=1; _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
assert_eq "one owner alert across two ticks" "1" "$(ls "$T_A/results" 2>/dev/null | grep -c '^proactive-' || true)"

echo
echo "==== Test 46: size alerts in one tick each arrive, and a failed queue write is retried (#5107) ===="
T46_REPO="$TEST_ROOT/t46-repo"; cp -R "$T31_REPO" "$T46_REPO"
cat > "$T46_REPO/src/result_publish.py" <<'PY'
import os, sys
if os.environ.get("T46_PUBLISH_FAIL"):
    sys.exit(1)
open(sys.argv[1], "w").write(sys.stdin.read())
PY
_two_hosts t46 "$T46_REPO"
echo s > "$T_A/notes/g1.bin"; echo s > "$T_A/notes/g2.bin"; echo s > "$T_A/notes/g3.bin"
SYNC_MODE=(--push-only); _sync_a
head -c 2097152 /dev/urandom > "$T_A/notes/g1.bin"; head -c 2097152 /dev/urandom > "$T_A/notes/g2.bin"
_sync_a SUTANDO_SYNC_MAX_FILE_MB=1
assert_eq "two files over the cap in one tick give two alerts" "2" "$(ls "$T_A/results" 2>/dev/null | grep -c '^proactive-' || true)"
head -c 2097152 /dev/urandom > "$T_A/notes/g3.bin"
_sync_a SUTANDO_SYNC_MAX_FILE_MB=1 T46_PUBLISH_FAIL=1
_sync_a SUTANDO_SYNC_MAX_FILE_MB=1
assert_eq "an alert whose queue write failed is sent on the next tick" "3" "$(ls "$T_A/results" 2>/dev/null | grep -c '^proactive-' || true)"

# Over-cap commit made before the guard; $1 = path under the workspace.
_precommit_big_a() {
  head -c 2097152 /dev/urandom > "$T_A/$1"; echo edit > "$T_A/notes/e.md"
  git -C "$T_A" add -f "$1" notes/e.md; git -C "$T_A" commit -qm "pre-guard sync"
}
_alerts_a() { ls "$T_A/results" 2>/dev/null | grep -c '^proactive-' || true; }
echo
echo "==== Test 47: a stuck vault alerts once, pushes nothing, and the alerted command recovers it (#5107) ===="
_two_hosts t47 "$T46_REPO"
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
_two_hosts t48 "$T46_REPO"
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
_two_hosts t51 "$T46_REPO"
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
echo "==== Test 52: a nested git repo does not stop the sync (#5107) ===="
_two_hosts t52 "$T46_REPO"
mkdir -p "$T_A/notes/inner"; git -C "$T_A/notes/inner" init -q
echo i > "$T_A/notes/inner/i.md"; git -C "$T_A/notes/inner" add i.md
git -C "$T_A/notes/inner" -c user.name=t -c user.email=t@t commit -qm i
echo edit > "$T_A/notes/e.md"
t52_rc=0; env "${t_a[@]}" bash "$SYNC" --vault-url "$T_VAULT" --push-only >/dev/null 2>&1 || t52_rc=$?
assert_eq "the push succeeds" "0" "$t52_rc"
assert_eq "the edit beside the nested repo is pushed" "edit" "$(git --git-dir="$T_VAULT" show "$T_BR_A:notes/e.md" 2>/dev/null || echo missing)"

echo
echo "==== Test 53: a stuck-vault scan that fails blocks the push and counts toward the alert (#5107) ===="
_two_hosts t53 "$T46_REPO"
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
_two_hosts t54 "$T46_REPO"
mkdir -p "$T_ROOT/bin"; printf '#!/bin/sh\nexit 1\n' > "$T_ROOT/bin/find"; chmod +x "$T_ROOT/bin/find"
echo edit > "$T_A/notes/e.md"
SYNC_MODE=(--push-only); _sync_a PATH="$T_ROOT/bin:$PATH" SUTANDO_SYNC_PUSH_FAIL_ALERT=1
assert_eq "a stopped sync alerts at a limit of 1" "1" "$(_alerts_a)"

echo
echo "==== Test 55: the stuck alert fires again for a later stuck state after the vault caught up (#5107) ===="
_two_hosts t55 "$T46_REPO"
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
echo "==== Test 58: a recovery that stopped part way finishes on the next run, and a normal sync waits for it (#5107) ===="
_two_hosts t58 "$T46_REPO"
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
_two_hosts t59 "$T46_REPO"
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
echo "==== Test 60: a rollback after a run killed mid-merge does not keep conflict markers (#5107) ===="
_two_hosts t60 "$T46_REPO"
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


# A is stuck; B creates n.md and d.md; A merges them, edits n.md, deletes d.md; B edits n.md.
_t61_scenario() {
  _two_hosts "$1" "$T46_REPO"
  SYNC_MODE=(--pull-only); _sync_a; SYNC_MODE=(--push-only); _sync_a
  _precommit_big_a notes/huge.bin; t61_big=$(git -C "$T_A" rev-parse HEAD:notes/huge.bin)
  SYNC_MODE=(--push-only); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
  printf 'top0\nmid\nbot0\n' > "$T_B/notes/n.md"; echo d > "$T_B/notes/d.md"; _sync_b
  SYNC_MODE=(--pull-only); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
  printf 'topA\nmid\nbot0\n' > "$T_A/notes/n.md"; rm "$T_A/notes/d.md"
  SYNC_MODE=(--push-only); _sync_a SUTANDO_SYNC_MAX_FILE_MB=1
  if [ "$2" = yes ]; then printf 'top0\nmid\nbotB3\n' > "$T_B/notes/n.md"; _sync_b; fi
}
# One sync each, in the order given ("A B" or "B A").
_sync_order() { local h; for h in $1; do SYNC_MODE=(--default); if [ "$h" = A ]; then _sync_a SUTANDO_SYNC_MAX_FILE_MB=1; else _sync_b; fi; done; }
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
_sync_order "$_order"
assert_eq "(a) after a later sync, the peer keeps its version" "$(printf 'top0\nmid\n%s' "$t61_peer")" "$(cat "$T_B/notes/n.md")"
assert_eq "(a) this host's vault branch is untouched" "$t61_tipA" "$(git --git-dir="$T_VAULT" rev-parse "$T_BR_A")"
# (b) The documented route: --set-aside, one sync each, the owner redoes the set-aside
# changes from the copies, then each host syncs twice.
t61_rc=0; env "${t_a[@]}" SUTANDO_SYNC_MAX_FILE_MB=1 bash "$SYNC" --vault-url "$T_VAULT" --recover-oversize --set-aside >/dev/null 2>&1 || t61_rc=$?
assert_eq "(b) --set-aside recovers" "0" "$t61_rc"
case "$(cat "$T_A/.git/sutando-set-aside/notes/n.md" 2>/dev/null)" in topA*) echo "  OK: (b) this host's version is set aside"; pass=$((pass+1)) ;;
  *) echo "  FAIL: (b) no set-aside copy"; fail=$((fail+1)) ;; esac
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

echo
echo "==== Test 62: recovery keeps an uncommitted edit to a file it would otherwise update (#5107) ===="
_two_hosts t62 "$T46_REPO"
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
_two_hosts t63 "$T46_REPO"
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
T64_REPO="$TEST_ROOT/t64-repo"; cp -R "$T46_REPO" "$T64_REPO"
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
_two_hosts t65 "$T46_REPO"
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

echo
echo "==== Test 66: a replay conflict names the path, and --set-aside gets through (#5107) ===="
_two_hosts t66 "$T46_REPO"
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
assert_eq "this host's version is set aside" "$(printf 'v2\0' | git hash-object --stdin)" "$(git hash-object "$T_A/.git/sutando-set-aside/notes/b.bin" 2>/dev/null || echo missing)"
assert_eq "this host's other edit reaches the vault" "edit" "$(git --git-dir="$T_VAULT" show "$T_BR_A:notes/e.md" 2>/dev/null || echo missing)"

# ============================================================================
echo
echo "===================="
echo "Total: $((pass+fail)) — pass: $pass, fail: $fail"
exit $fail
