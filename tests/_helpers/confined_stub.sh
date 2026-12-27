# shellcheck shell=bash
# Sourced by the `codex` and `gh` stand-ins of tests that go through src/policy/confined_codex.py:
# answers what the runner and the PR file copy ask before the turn, and leaves the rest to the stand-in.
case "${0##*/} $1 ${2:-}" in
  "codex features list")
    while [ $# -gt 0 ]; do [ "$1" = "--disable" ] && { echo "$2 stable false"; shift; }; shift; done; exit 0;;
  "codex mcp list") echo '[]'; exit 0;;
  "codex sandbox "*) printf 'own\nend\n'; exit 0;;
  "gh repo view") echo '{"url": "https://github.com/o/r"}'; exit 0;;
  "gh pr view")
    a="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    printf '{"url": "https://%s/pull/%s", "headRefOid": "%s", "baseRefOid": "%s", "files": [], "changedFiles": 0}\n' "$4" "$5" "$a" "$a"; exit 0;;
  "gh api graphql") [ -f "$(dirname "$0")/pr.json" ] || { echo '{}'; exit 0; };;
esac
