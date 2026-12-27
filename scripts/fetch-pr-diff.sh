#!/usr/bin/env bash
# Save a pull request's diff for the review checks. Exits 1, with gh's own reason shown, when gh gives none.
# usage: fetch-pr-diff.sh <pr-number> <out-file>
set -euo pipefail
PR="$1"; OUT="$2"
# Newer gh refuses a diff with a terminal control character, for the terminal's sake; this goes to a file.
# Older gh has no such flag and prints the diff as it is.
FLAG=()
help="$(gh pr diff --help 2>&1 || true)"
case "$help" in *--allow-escape-sequences*) FLAG=(--allow-escape-sequences) ;; esac
# Invalidate before fetching: a survivor from an earlier run would be
# indistinguishable from a good fetch if a later attempt half-wrote it.
rm -f "$OUT"
for attempt in 1 2 3; do
  if gh pr diff "$PR" ${FLAG[@]+"${FLAG[@]}"} > "$OUT"; then
    exit 0
  fi
  echo "gh pr diff failed (attempt $attempt/3); gh's reason is above" >&2
  [ "$attempt" = 3 ] || sleep "$((attempt * ${FETCH_PR_DIFF_PAUSE_S:-5}))"
done
rm -f "$OUT"
echo "PRECONDITION FAILED: could not fetch the PR diff after 3 attempts." >&2
echo "This is NOT a review-checks finding — nothing was scanned." >&2
exit 1
