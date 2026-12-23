#!/usr/bin/env bash
# The old skills/claude-codex/scripts/ paths still reach the src/sandbox/ runners, exit codes intact.
# Tasks queued before the move embed those paths. Stubs gh and codex: offline, no model.
#   bash tests/sandbox-runner-shims.test.sh
set -u
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OLD="$ROOT/skills/claude-codex/scripts"
fail=0
check(){ if [ "$2" = "$3" ]; then printf 'ok   - %s\n' "$1"; else printf 'FAIL - %s (want=%q got=%q)\n' "$1" "$2" "$3"; fail=1; fi; }

STUB="$(mktemp -d)"
trap 'rm -rf "$STUB"' EXIT
cat > "$STUB/gh" <<'SH'
#!/usr/bin/env bash
. "$(dirname "$0")/confined_stub.sh"
[ "$1" = "pr" ] && [ "$2" = "diff" ] && { printf 'diff --git a/x b/x\n+added line\n'; exit 0; }
exit 1
SH
# codex: write a verdict to -o, then exit $FAKE_CODEX_RC (sleep first when FAKE_CODEX_SLEEP is set)
cat > "$STUB/codex" <<'SH'
#!/usr/bin/env bash
. "$(dirname "$0")/confined_stub.sh"
out=""
while [ $# -gt 0 ]; do [ "$1" = "-o" ] && { out="$2"; shift 2; continue; }; shift; done
[ -n "${FAKE_CODEX_SLEEP:-}" ] && sleep "$FAKE_CODEX_SLEEP"
[ -n "$out" ] && printf -- '- SHIM STUB VERDICT\n' > "$out"
# The confined runner drops FAKE_CODEX_RC from the environment, hence the file.
[ -f "${0%/*}/rc" ] && exit "$(cat "${0%/*}/rc")"
exit "${FAKE_CODEX_RC:-0}"
SH
chmod +x "$STUB/gh" "$STUB/codex"
PATH="$STUB:$PATH"
cp "$ROOT/tests/_helpers/confined_stub.sh" "$STUB/"
export OPENAI_API_KEY=test-only

# No skill metadata: the installer and the linter must not see a skill here.
[ -e "$ROOT/skills/claude-codex/SKILL.md" ] || [ -e "$ROOT/skills/claude-codex/manifest.json" ] && meta=present || meta=none
check "retired skill has no SKILL.md or manifest.json" none "$meta"

# codex-bounded: the bundle's Stage 1 shape, through the old path
STAGE="$STUB/stage.txt"
bash "$OLD/codex-bounded.sh" --stall 45 --max 240 -- codex exec --sandbox read-only -o "$STAGE" -- hi < /dev/null >/dev/null 2>&1
check "old codex-bounded path: fake codex exit 0 forwarded" 0 "$?"
grep -q "SHIM STUB VERDICT" "$STAGE" 2>/dev/null && v=ok || v=missing
check "old codex-bounded path: codex wrote its staging file" ok "$v"
FAKE_CODEX_RC=7 bash "$OLD/codex-bounded.sh" --stall 45 --max 240 -- codex exec -o "$STAGE" -- hi < /dev/null >/dev/null 2>&1
check "old codex-bounded path: fake codex exit 7 forwarded" 7 "$?"
FAKE_CODEX_SLEEP=30 bash "$OLD/codex-bounded.sh" --stall 0 --max 2 -- codex exec -o "$STAGE" -- hi < /dev/null >/dev/null 2>&1
check "old codex-bounded path: max cap → 124" 124 "$?"
FAKE_CODEX_SLEEP=30 bash "$OLD/codex-bounded.sh" --stall 2 --max 0 -- codex exec -o "$STAGE" -- hi < /dev/null >/dev/null 2>&1
check "old codex-bounded path: stall → 125" 125 "$?"

# review-pr: the team tier's PR-review shape, through the old path
out="$(bash "$OLD/review-pr.sh" 1754 2>/dev/null)"; rc=$?
check "old review-pr path: exit 0" 0 "$rc"
case "$out" in "VERDICT-MARKER: "*"SHIM STUB VERDICT"*) v=ok;; *) v=missing;; esac
check "old review-pr path: marker then verdict" ok "$v"
echo 5 > "$STUB/rc"; bash "$OLD/review-pr.sh" 1754 >/dev/null 2>&1
check "old review-pr path: codex exit 5 forwarded" 5 "$?"
rm -f "$STUB/rc"
bash "$OLD/review-pr.sh" >/dev/null 2>&1
check "old review-pr path: usage error → 2" 2 "$?"

[ "$fail" -eq 0 ] && echo PASS || echo FAILED
exit $fail
