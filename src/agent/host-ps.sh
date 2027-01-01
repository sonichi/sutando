#!/bin/bash
# host-ps.sh <ps arguments> | --argv <pid>: what a native Windows program cannot ask about an MSYS pid itself.
# --argv prints one NUL-ended argument per element.
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=host-proc.sh
. "$DIR/host-proc.sh"
# shellcheck source=host-posix-tools.sh
. "$DIR/host-posix-tools.sh"
if [ "${1:-}" = --argv ]; then
  case "${2:-}" in ''|*[!0-9]*) exit 2 ;; esac
  exec cat "/proc/$2/cmdline"
fi
ps "$@"
