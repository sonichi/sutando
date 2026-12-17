# shellcheck shell=bash
# Shared setup for the sync-workspace suites: deny-by-default for the real memory repo, a
# private git config, the fixture repo and vault, and the assert helpers. Source it first.
_SWH_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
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
. "$_SWH_DIR/real-clone-guard.sh"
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
SCRIPT_DIR="$(cd "$_SWH_DIR/.." && pwd)"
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
# A suite that stops before its summary (an unset variable under set -u, say) can still exit 0
# from here, so the trap fails it unless the summary set SWH_DONE.
SWH_DONE=0
trap '_assert_real_clone_untouched; rm -rf "$TEST_ROOT" "$_DENIED_SYNC_DIR"; [ "$SWH_DONE" = 1 ] || { echo "suite stopped before its summary" >&2; exit 1; }' EXIT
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

