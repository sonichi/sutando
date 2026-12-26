#!/usr/bin/env bash
# A suite that leaves a Claude folder or a .env in its checkout fails, and the
# next suite on that worker finds neither. Drives the SHIPPED scheduler, not a copy.
set -uo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LANE="$here/scripts/parallel-suite-lane.sh"
T="$(mktemp -d "${TMPDIR:-/tmp}/lane-home-XXXXXX")"
trap 'rm -rf "$T"' EXIT
fail=0
check() { if [ "$2" = "$3" ]; then echo "  ok   $1"; else echo "  FAIL $1: expected [$3], got [$2]"; fail=1; fi; }

echo 'mkdir -p workspace/.claude-sutando && echo x > workspace/.claude-sutando/settings.json && echo K=v > .env; echo ran' > "$T/both.sh"
echo '[ -e workspace/.claude-sutando ] || [ -e .env ] || echo clean' > "$T/after.sh"
echo 'echo K=v > .env; exit 7' > "$T/red.sh"
echo 'mkdir -p workspace/state && echo x > workspace/state/other.json' > "$T/state.sh"
printf '%s\n' "$T/both.sh" "$T/after.sh" "$T/red.sh" "$T/state.sh" > "$T/files"
mkdir -p "$T/rec" "$T/home"
( cd "$here" && HOME="$T/home" GITHUB_ACTIONS=true bash "$LANE" 1 "$T/files" "$T/rec" bash )

check "both copies make a green suite fail" "$(cat "$T/rec/1.rc")" 1
case "$(cat "$T/rec/1.out")" in
  ran*"$T/both.sh put workspace/.claude-sutando and .env into its checkout"*) echo "  ok   and its output says which" ;;
  *) echo "  FAIL its output does not name them: $(cat "$T/rec/1.out")"; fail=1 ;;
esac
check "the next suite finds neither" "$(cat "$T/rec/2.rc") $(cat "$T/rec/2.out")" "0 clean"
check "a suite that failed by itself keeps its status" "$(cat "$T/rec/3.rc")" 7
check "other workspace files are not this check's business" "$(cat "$T/rec/4.rc")" 0
check "a CI home without them gets markers an import would copy" \
  "$([ -f "$T/home/.claude/settings.json" ] && grep -c GEMINI_API_KEY= "$T/home/.sutando/.env")" 1
exit "$fail"
