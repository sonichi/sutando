#!/usr/bin/env bash
# scripts/measure-suite-costs.sh against a stand-in gh, in a copy of the scripts it uses.
set -uo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
T="$(mktemp -d "${TMPDIR:-/tmp}/measure-costs-XXXXXX")"
trap 'rm -rf "$T"' EXIT
fail=0
check() { if [ "$2" = "$3" ]; then echo "  ok   $1"; else echo "  FAIL $1: expected [$3], got [$2]"; fail=1; fi; }

mkdir -p "$T/repo/scripts" "$T/repo/tests" "$T/bin"
cp "$here/scripts/measure-suite-costs.sh" "$here/scripts/gen-suite-costs.sh" "$T/repo/scripts/"
touch "$T/repo/tests/a.test.py" "$T/repo/tests/b.test.py" "$T/repo/tests/c.test.sh"
cat > "$T/bin/gh" <<'EOF'
#!/usr/bin/env bash
line() { echo "2026-01-01T00:00:00.0000000Z → $1 ($2s)"; }
case "$*" in
  "repo view"*) echo owner/name ;;
  *"/workflows/ci.yml/runs?event=pull_request&status=success"*) [ -n "${NO_RUNS:-}" ] || printf '10\n20\n30\n40\n' ;;
  *"/runs/10/jobs"*) echo "1 classify the diff" ;;
  *"/runs/20/jobs"*) printf '21 python standalone tests (1/2)\n22 shell tests (lanes 1/1)\n23 lints + typecheck\n' ;;
  *"/runs/30/jobs"*) echo "31 python standalone tests (1/2)" ;;
  *"/runs/40/jobs"*) echo "41 python standalone tests (1/2)" ;;
  *"/jobs/21/logs"*) line tests/a.test.py 10; line tests/b.test.py 7; line tests/gone.test.py 5 ;;
  *"/jobs/22/logs"*) line tests/c.test.sh 4 ;;
  *"/jobs/31/logs"*) line tests/a.test.py 30 ;;
  *"/jobs/41/logs"*) line tests/a.test.py 90 ;;
  *) echo "unexpected: $*" >&2; exit 1 ;;
esac
EOF
chmod +x "$T/bin/gh"
measure() {
  echo old > "$T/repo/tests/python-suite-costs.txt"; echo old > "$T/repo/tests/shell-suite-costs.txt"; echo old > "$T/repo/tests/sparrow-suite-costs.txt"
  PATH="$T/bin:$PATH" bash "$T/repo/scripts/measure-suite-costs.sh" "$@" > "$T/out" 2>&1
}
rows() { grep -v '^#' "$T/repo/tests/$1-suite-costs.txt" | tr '\n' ';'; }

measure 2; check "two runs are read" $? 0
check "the median of two runs, the lower one; a file this checkout lacks is dropped" "$(rows python)" "10 tests/a.test.py;7 tests/b.test.py;"
check "the header names the runs, without the one that ran no tests" "$(grep -c 'run(s) 20 30 ' "$T/repo/tests/python-suite-costs.txt")" 1
check "the shell table too" "$(rows shell)" "4 tests/c.test.sh;"
check "a table without logs stays as it was" "$(rows sparrow)" "old;"
measure; check "fewer runs than wanted are enough" "$? $(rows python)" "0 30 tests/a.test.py;7 tests/b.test.py;"
NO_RUNS=1 measure; check "no run at all is an error" "$? $(rows python)" "1 old;"
measure many; check "a wrong number is refused" $? 2
exit "$fail"
