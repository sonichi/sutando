#!/usr/bin/env bash
# scripts/fetch-pr-diff.sh against a stand-in gh: the newer one that refuses a diff with a terminal
# control character unless told otherwise, the older one that does not know that flag, and one that is down.
set -uo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
T="$(mktemp -d "${TMPDIR:-/tmp}/fetch-pr-diff-XXXXXX")"
trap 'rm -rf "$T"' EXIT
fail=0
check() { if [ "$2" = "$3" ]; then echo "  ok   $1"; else echo "  FAIL $1: expected [$3], got [$2]"; fail=1; fi; }

mkdir "$T/bin"
cat > "$T/bin/gh" <<'EOF'
#!/usr/bin/env bash
case "$GH_KIND $*" in
  "new pr diff --help") echo "  --allow-escape-sequences   Allow escape sequences"; exit 0 ;;
  *" pr diff --help") echo "  --name-only"; exit 0 ;;
esac
echo "$*" >> "$T/asked"
case "$GH_KIND $*" in
  "new pr diff 7 --allow-escape-sequences"|"old pr diff 7") printf '+a \302\200 line\n' ;;
  new*) echo "the diff contains terminal escape sequences" >&2; exit 1 ;;
  old*) echo "unknown flag" >&2; exit 1 ;;
  down*) printf 'half'; echo "HTTP 502" >&2; exit 1 ;;
esac
EOF
chmod +x "$T/bin/gh"
run() {
  : > "$T/asked"; echo stale > "$T/out"
  T="$T" GH_KIND="$1" FETCH_PR_DIFF_PAUSE_S=0 PATH="$T/bin:$PATH" bash "$here/scripts/fetch-pr-diff.sh" 7 "$T/out" 2> "$T/err"
}

for kind in new old; do
  run "$kind"; rc=$?
  check "$kind gh: the diff is saved as it is" "$rc $(od -An -tx1 "$T/out" | tr -d ' \n')" "0 2b6120c280206c696e650a"
  check "$kind gh: at the first try" "$(wc -l < "$T/asked" | tr -d ' ')" 1
done
run down; rc=$?
check "gh down: fails after three tries" "$rc $(wc -l < "$T/asked" | tr -d ' ')" "1 3"
check "gh down: gh's own reason is shown" "$(grep -c 'HTTP 502' "$T/err")" 3
check "gh down: nothing half-fetched or old is left to scan" "$([ -e "$T/out" ] && echo there || echo gone)" gone
check "the workflow fetches the diff with this script" \
  "$(grep -c 'bash scripts/fetch-pr-diff.sh .* /tmp/review-pr.diff' "$here/.github/workflows/ci.yml")" 1
exit "$fail"
