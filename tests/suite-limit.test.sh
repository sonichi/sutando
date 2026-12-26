#!/usr/bin/env bash
# scripts/suite-limit.sh: what a file's limit is, and that the command runs within it; and that ci.yml asks it for both.
set -uo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
T="$(mktemp -d "${TMPDIR:-/tmp}/suite-limit-XXXXXX")"
trap 'rm -rf "$T"' EXIT
fail=0
check() { if [ "$2" = "$3" ]; then echo "  ok   $1"; else echo "  FAIL $1: expected [$3], got [$2]"; fail=1; fi; }
limit() { bash "$here/scripts/suite-limit.sh" "$T/costs" "$@"; }

printf '# 400 tests/comment.test.py\n5 tests/quick.test.py\n80 tests/edge.test.py\n81 tests/slow.test.py\n160 tests/top.test.py\n161 tests/over.test.py\n' > "$T/costs"
for row in "quick 240" "edge 240" "slow 243" "top 480" "over 480" "unlisted 240" "comment 240"; do
  check "limit of ${row% *}" "$(limit "tests/${row% *}.test.py")" "${row#* }"
done

# A stand-in timeout: what it is asked to do, and the exit of a file that was stopped.
printf '#!/usr/bin/env bash\necho "$*"\nexit "${STUB_RC:-0}"\n' > "$T/timeout"; chmod +x "$T/timeout"
check "the command runs within the file's limit" "$(PATH="$T:$PATH" limit env A=1 "a b" tests/slow.test.py)" "-k 5 -s ABRT 243 env A=1 a b tests/slow.test.py"
PATH="$T:$PATH" STUB_RC=124 limit env tests/quick.test.py > /dev/null; check "a stopped file keeps timeout's exit" "$?" 124
limit > /dev/null 2>&1; check "no file is a usage error" "$?" 2
limit() { bash "$here/scripts/suite-limit.sh" "$T/gone" "$@"; }
limit env tests/quick.test.py > /dev/null 2>&1; check "no table runs nothing" "$?" 2

ci="$here/.github/workflows/ci.yml"
grep -qF 'bash scripts/suite-limit.sh "$COSTS" python3 -m coverage run --rcfile=.coveragerc' "$ci"; check "the legs run each file within it" "$?" 0
grep -qF 'TIMED OUT (>$(bash scripts/suite-limit.sh "$COSTS" "$f")s): $f' "$ci"; check "and name it when a file is stopped" "$?" 0
minutes="$(awk '/^  python-standalone-tests:/ { on = 1 } on && /timeout-minutes:/ { print $2; exit }' "$ci")"
check "the longest limit is under half of the job's time" "$([ 480 -lt $((minutes * 60 / 2)) ] && echo yes)" yes
[ "$fail" = 0 ] && echo "suite-limit: all passed"
exit "$fail"
