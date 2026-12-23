# shellcheck shell=bash
# Sourced by the `codex` and `gh` stand-ins of tests that go through src/policy/confined_codex.py:
# answers what the runner and the PR file copy ask before the turn, and leaves the rest to the stand-in.
case "${0##*/} $1 ${2:-}" in
  "codex features list")
    while [ $# -gt 0 ]; do [ "$1" = "--disable" ] && { echo "$2 stable false"; shift; }; shift; done; exit 0;;
  "codex mcp list") echo '[]'; exit 0;;
  "codex sandbox "*) printf 'own\nend\n'; exit 0;;
  "gh pr view")
    case "$*" in *headRefOid*) echo '{"url": "https://github.com/o/r/pull/1", "headRefOid": "abc", "files": []}'; exit 0;; esac;;
esac
