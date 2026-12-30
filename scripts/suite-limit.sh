#!/usr/bin/env bash
# How long one test file may run in CI: three times its known cost, at least 240 s and at most 480 s.
# usage: suite-limit.sh <cost-table> <file>             prints the seconds
#        suite-limit.sh <cost-table> <command...> <file>  runs the command within them; `timeout`'s exit when it is stopped
# Three times: one file's time varies by up to 2.6 times between runs. 480 s leave a hung file room in the leg's 20 minutes.
set -uo pipefail
[ "$#" -ge 2 ] || { echo "usage: $0 <cost-table> [<command...>] <file>" >&2; exit 2; }
TABLE="$1"; shift
LIMIT="$(awk -v file="${!#}" '$1 != "#" && $2 == file { cost = $1 }
  END { limit = 3 * cost; print (limit < 240 ? 240 : limit > 480 ? 480 : limit) }' "$TABLE")" || exit 2
[ "$#" -gt 1 ] || { echo "$LIMIT"; exit 0; }
exec timeout -k 5 -s ABRT "$LIMIT" "$@"
