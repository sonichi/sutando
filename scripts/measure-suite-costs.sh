#!/usr/bin/env bash
# usage: measure-suite-costs.sh [<runs>] — rewrites tests/{python,shell,sparrow}-suite-costs.txt from the logs of
# CI's last green pull request runs (default 9, one per branch). Needs gh, signed in. Look at the diff, then commit.
set -euo pipefail
cd "$(dirname "$0")/.."
WANT="${1:-9}"
case "$WANT" in ''|*[!0-9]*|0) echo "usage: $0 [<runs>]" >&2; exit 2 ;; esac
DIR="$(mktemp -d)"; trap 'rm -rf "$DIR"' EXIT
API="repos/$(gh repo view --json nameWithOwner --jq .nameWithOwner)/actions"
gh api "$API/workflows/ci.yml/runs?event=pull_request&status=success&per_page=100" \
  --jq '[.workflow_runs[]] | unique_by(.head_branch) | sort_by(.created_at) | reverse | .[].id' > "$DIR/runs"
got=0
while read -r run && [ "$got" -lt "$WANT" ]; do
  gh api --paginate "$API/runs/$run/jobs?per_page=100" \
    --jq '.jobs[] | select(.conclusion == "success") | "\(.id) \(.name)"' < /dev/null > "$DIR/jobs"
  grep -q ' python standalone tests' "$DIR/jobs" || continue     # a change to documents only runs no tests
  got=$((got + 1))
  while read -r job name; do
    case "$name" in
      "python standalone tests"*) table=python ;;
      "shell tests"*) table=shell ;;
      *"publish gate"*) table=sparrow ;;
      *) continue ;;
    esac
    gh api "$API/jobs/$job/logs" < /dev/null > "$DIR/$table.$run.$job.log"
  done < "$DIR/jobs"
  echo "run $run read ($got/$WANT)" >&2
done < "$DIR/runs"
[ "$got" -gt 0 ] || { echo "$0: no green run with test legs found" >&2; exit 1; }
for table in python shell sparrow; do
  set -- "$DIR/$table".*.log
  [ -e "$1" ] || { echo "$0: no logs for the $table table; left as it is" >&2; continue; }
  ids="$(printf '%s\n' "$@" | sed -E 's/.*\.([0-9]+)\.[0-9]+\.log$/\1/' | sort -u | tr '\n' ' ')"
  bash scripts/gen-suite-costs.sh -r "${ids% }" "$@" > "$DIR/$table.txt"
  # A run may have had files that this checkout does not.
  while read -r cost file rest; do
    if [ "$cost" = "#" ] || [ -e "$file" ]; then echo "$cost $file${rest:+ $rest}"; fi
  done < "$DIR/$table.txt" > "tests/$table-suite-costs.txt"
done
