#!/usr/bin/env bash
# usage: check-suites-ran-once.sh <leg-list>... — each file lists the Python suites one CI leg ran.
# Exits 1 unless the lists together hold every discovered suite exactly once.
set -euo pipefail
[ "$#" -ge 1 ] || { echo "usage: $0 <leg-list>..." >&2; exit 2; }
cd "$(dirname "$0")/.."
want="$(bash scripts/discover-python-tests.sh | sort)"
[ -n "$want" ] || { echo "no Python suite discovered" >&2; exit 1; }
got="$(cat "$@" | sort)"
missing="$(comm -23 <(printf '%s\n' "$want") <(printf '%s\n' "$got"))"
extra="$(comm -13 <(printf '%s\n' "$want") <(printf '%s\n' "$got"))"
[ -z "$missing" ] || printf '::error::discovered but run by no leg:\n%s\n' "$missing"
[ -z "$extra" ] || printf '::error::run more than once, or not discovered:\n%s\n' "$extra"
[ -z "$missing$extra" ] || exit 1
echo "$(printf '%s\n' "$want" | wc -l | tr -d ' ') Python suites, each run once, over $# leg(s)"
