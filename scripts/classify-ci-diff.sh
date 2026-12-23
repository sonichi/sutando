#!/usr/bin/env bash
# usage: classify-ci-diff.sh [<base>] — which CI jobs can the diff <base>...HEAD affect? No base: all of them.
# Prints code=, shell= and product= (true|false); .github/workflows/ci.yml skips a job on its false.
#   code     false: only docs that nothing names                    -> no suite runs
#   shell    false: only those docs and Python suites               -> no shell suite runs either
#   product  false: only those docs, Python suites and shell suites -> no node, Mod or real-tmux suite runs
# A suite named by anything a skipped job runs counts as product. Deleting or renaming anything does too.
set -euo pipefail
cd "$(dirname "$0")/.."
code=true; shell=true; product=true

# Is $1's file name written in any of the given trees? grep's 1 is the only "no": an error (2) is a "yes".
named_in() {
  local name rc=0; name="$(basename "$1")"; shift
  grep -rqF "${SKIP[@]}" -- "$name" "$@" 2>/dev/null || rc=$?
  [ "$rc" -ne 1 ]
}

if [ -n "${1:-}" ]; then
  # --no-renames: a rename is a delete plus an add.
  entries="$(git diff --name-status --no-renames "$1...HEAD")"
  if [ -n "$entries" ]; then
    code=false; shell=false; product=false
    while IFS=$'\t' read -r status f; do
      [ -n "$f" ] || continue
      kind=product
      case "$status:$f" in
        [AM]:docs/*|[AM]:*.md)
          # A suite may pin a doc's wording, so a doc that code, a skill, a test or a workflow names is product.
          SKIP=(--exclude-dir=node_modules); named_in "$f" src scripts skills tests packages .github || kind=doc ;;
        [AM]:tests/*.test.py|[AM]:tests/*.test.sh)
          # The Python suites always run here and tests/*.txt are their lists; everything else must not name it.
          SKIP=(--exclude-dir=node_modules --exclude='*.test.py' --exclude='*.txt'); kind=python
          case "$f" in *.sh) SKIP+=(--exclude='*.test.sh'); kind=shell ;; esac
          ! named_in "$f" src scripts skills tests packages .github package.json || kind=product ;;
      esac
      case "$kind" in
        doc) ;;
        python) code=true ;;
        shell) code=true; shell=true ;;
        *) code=true; shell=true; product=true; break ;;
      esac
    done <<< "$entries"
  fi
fi
printf 'code=%s\nshell=%s\nproduct=%s\n' "$code" "$shell" "$product"
