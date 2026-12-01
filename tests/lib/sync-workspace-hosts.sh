# shellcheck shell=bash
# Multi-host helpers for the sync-workspace suites. Source after sync-workspace-harness.sh.

# A fixture repo whose result publisher records alerts, and fails when T46_PUBLISH_FAIL is set.
PUB_REPO="$TEST_ROOT/pub-repo"; cp -R "$FIXTURE_REPO" "$PUB_REPO"
cat > "$PUB_REPO/src/result_publish.py" <<'PY'
import os, sys
if os.environ.get("T46_PUBLISH_FAIL"):
    sys.exit(1)
open(sys.argv[1], "w").write(sys.stdin.read())
PY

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

# Over-cap commit made before the guard; $1 = path under the workspace.
_precommit_big_a() {
  head -c 2097152 /dev/urandom > "$T_A/$1"; echo edit > "$T_A/notes/e.md"
  git -C "$T_A" add -f "$1" notes/e.md; git -C "$T_A" commit -qm "pre-guard sync"
}
_alerts_a() { ls "$T_A/results" 2>/dev/null | grep -c '^proactive-' || true; }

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

# A is stuck; B creates n.md and d.md; A merges them, edits n.md, deletes d.md; B edits n.md.
_t61_scenario() {
  _two_hosts "$1" "$PUB_REPO"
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
