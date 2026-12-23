#!/bin/bash
# The graceful-restart lock's guard: every read-then-change of that lock, by the orchestrator or a
# launcher, runs whole under one kernel lock, which the kernel frees if the process dies.
# Source it with REPO set.

# Run "$2..." under the guard of lock directory $1 and return its status.
# When nothing ran: 75 = another process holds the guard, 76 = no Python here can take it.
restart_lock_guarded() {
  local guard="${1%.lock}.guard" rc=0 py; shift
  command -v resolve_python >/dev/null 2>&1 || . "$REPO/scripts/python-binary.sh"
  py="$(resolve_python "$REPO")"
  [ -n "$py" ] || return 76
  { exec 9>>"$guard"; } 2>/dev/null || return 76
  # GR_GUARD_WAIT_S: test override; the guarded steps take milliseconds.
  "$py" -c 'import fcntl, sys, time
end = time.monotonic() + float(sys.argv[1])
while True:
    try:
        fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
        break
    except BlockingIOError:
        if time.monotonic() >= end:
            sys.exit(75)
        time.sleep(0.05)' "${GR_GUARD_WAIT_S:-10}" || rc=$?
  case "$rc" in
    0) "$@" || rc=$? ;;
    75) ;;
    *) rc=76 ;;
  esac
  exec 9>&-
  return "$rc"
}

# Remove lock directory $1 only while it still names restart $2. Without the guard it is left
# to age out: deleting another run's lock would allow two restarts. Always returns 0.
release_restart_lock() {
  restart_lock_guarded "$1" _release_restart_lock_if_named "$1" "$2" || true
}
_release_restart_lock_if_named() {
  [ "$(cat "$1/rid" 2>/dev/null)" != "$2" ] || rm -rf "$1"
}
