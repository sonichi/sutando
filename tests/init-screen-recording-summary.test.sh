#!/usr/bin/env bash
# Runs the real init.sh --preflight with the permission CLI stubbed, so "unknown"
# cannot pass as "ok" in the summary. Accessibility is stubbed granted to isolate it.
set -uo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
fails=0; total=0
ok()  { total=$((total+1)); printf '  ok   %s\n' "$1"; }
bad() { total=$((total+1)); printf '  FAIL %s %s\n' "$1" "${2:-}"; fails=$((fails+1)); }

echo "init.sh preflight reports Screen Recording verdicts:"

run_preflight() {
  local verdict="$1" S
  S="$(mktemp -d)"; mkdir -p "$S/scripts" "$S/src" "$S/.fake-home"
  printf '#!/bin/sh\necho %s\n' "$verdict" > "$S/fake-python"; chmod +x "$S/fake-python"
  printf 'resolve_python() { echo "%s/fake-python"; }\n' "$S" > "$S/scripts/python-binary.sh"
  printf 'accessibility_probe() { return 0; }\n' > "$S/src/accessibility_probe.sh"
  SUTANDO_REPO="$S" SUTANDO_WORKSPACE="$S/.workspace" SUTANDO_TEST_MODE=1 \
    HOME="$S/.fake-home" CLAUDE_CONFIG_DIR="$S/.fake-home/.claude" \
    bash "$REPO/src/init.sh" --preflight > "$S/out" 2>&1
  OUT="$(cat "$S/out")"; rm -rf "$S"
}

run_preflight granted
grep -q 'perms=ok' <<<"$OUT" && ok "granted -> perms=ok" || bad "granted -> perms=ok" "$(grep Preflight <<<"$OUT")"

run_preflight denied
grep -q 'perms=incomplete' <<<"$OUT" && ok "denied -> perms=incomplete" || bad "denied -> perms=incomplete"
grep -q 'Screen Recording not granted' <<<"$OUT" && ok "denied -> says not granted" || bad "denied -> says not granted"

run_preflight unknown
grep -q 'perms=incomplete' <<<"$OUT" && ok "unknown -> perms=incomplete, not ok" || bad "unknown -> perms=incomplete, not ok" "$(grep Preflight <<<"$OUT")"
grep -q 'Screen Recording UNKNOWN — could not check' <<<"$OUT" && ok "unknown -> says could not check" || bad "unknown -> says could not check"
grep -q 'Screen Recording not granted' <<<"$OUT" && bad "unknown is not reported as denied" || ok "unknown is not reported as denied"

echo "  Total: $total — pass: $((total-fails)), fail: $fails"
[ "$fails" -eq 0 ] || exit 1
