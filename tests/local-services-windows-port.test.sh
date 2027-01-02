#!/usr/bin/env bash
# src/local_services.sh under Git Bash on Windows, where there is no lsof.
#
# Every `lsof -i :PORT` there used to read "nothing listens", so ensure_agent_api started a
# second agent API beside the running one on every Codex core start. On Windows the helpers
# now ask sutando_port_listening (src/agent/host-proc.sh), and a wedged listener is reported,
# not killed (its process cannot be named there).
#
#   bash tests/local-services-windows-port.test.sh
set -u
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
fail=0
check(){ if [ "$2" = "$3" ]; then printf 'ok   - %s\n' "$1"; else printf 'FAIL - %s (want=%q got=%q)\n' "$1" "$2" "$3"; fail=1; fi; }
has(){ case "$2" in *"$1"*) echo yes ;; *) echo no ;; esac; }

# --- the Windows branch, on any runner: the platform and the port probe are stand-ins ----
out="$(
  . "$REPO/src/local_services.sh"
  sutando_host_windows() { return 0; }
  lsof() { echo "LSOF-CALLED"; return 1; }
  curl() { return 0; }
  sutando_port_listening() { [ "$1" = 7843 ]; }
  ensure_agent_api "$REPO" "" /nonexistent-logs 2>&1
)"
check "a listening agent API is seen without lsof" yes "$(has 'agent API (already running)' "$out")"
check "lsof is never run on Windows" no "$(has LSOF-CALLED "$out")"
check "nothing is started beside it" no "$(has 'Starting agent API' "$out")"

out="$(
  . "$REPO/src/local_services.sh"
  sutando_host_windows() { return 0; }
  lsof() { echo "LSOF-CALLED"; return 1; }
  sutando_port_listening() { return 1; }
  ensure_agent_api "$REPO" "" /nonexistent-logs 2>&1
)"
check "a free port goes on to the start path (skipped here: no python given)" yes "$(has 'agent API skipped' "$out")"
check "lsof is not run on that path either" no "$(has LSOF-CALLED "$out")"

out="$(
  . "$REPO/src/local_services.sh"
  sutando_host_windows() { return 0; }
  sutando_port_listening() { return 0; }
  curl() { return 28; }            # the liveness probe timed out: a wedged listener
  kill() { echo "KILL-CALLED"; }
  xargs() { echo "KILL-CALLED"; }
  reap_wedged_listener 7843 agent-api 2>&1
)"
check "a wedged listener is reported" yes "$(has 'listening but unresponsive' "$out")"
check "and is not killed on Windows" no "$(has KILL-CALLED "$out")"
check "the report says it was not killed" yes "$(has 'not killed' "$out")"

out="$(
  . "$REPO/src/local_services.sh"
  sutando_host_windows() { return 0; }
  sutando_port_listening() { return 0; }
  curl() { return 22; }            # answered (an HTTP error is still an answer)
  reap_wedged_listener 7843 agent-api 2>&1
)"
check "a listener that answers is left alone, silently" "" "$out"

# --- macOS and Linux still ask lsof, exactly as before --------------------------------
out="$(
  . "$REPO/src/local_services.sh"
  sutando_host_windows() { return 1; }
  sutando_port_listening() { echo "HELPER-CALLED"; return 1; }
  lsof() { return 0; }
  curl() { return 0; }
  ensure_agent_api "$REPO" "" /nonexistent-logs 2>&1
)"
check "POSIX: lsof answers, the Windows helper is not asked" no "$(has HELPER-CALLED "$out")"
check "POSIX: an lsof hit is 'already running'" yes "$(has 'agent API (already running)' "$out")"

# --- Git Bash for real: a listener this test opens, and a port nothing holds -----------
case "${OSTYPE:-}" in msys*|cygwin*)
  PY="${SUTANDO_PY:-python}"
  if "$PY" -c 'import sys' >/dev/null 2>&1; then
    PORT_FILE="$(mktemp)"
    "$PY" -c '
import socket, sys, time
s = socket.socket(); s.bind(("127.0.0.1", 0)); s.listen(5)
open(sys.argv[1], "w").write(str(s.getsockname()[1]))
time.sleep(30)' "$(cygpath -m "$PORT_FILE")" &
    listener=$!
    for _ in 1 2 3 4 5 6 7 8 9 10; do [ -s "$PORT_FILE" ] && break; sleep 0.5; done
    port="$(tr -d '\r\n' < "$PORT_FILE")"
    real="$( . "$REPO/src/local_services.sh"; _local_port_in_use "$port" && echo used || echo free )"
    check "real: a port with a listener reads as in use" used "$real"
    kill "$listener" 2>/dev/null; wait "$listener" 2>/dev/null
    sleep 1
    real="$( . "$REPO/src/local_services.sh"; _local_port_in_use "$port" && echo used || echo free )"
    check "real: the same port reads as free once the listener is gone" free "$real"
    rm -f "$PORT_FILE"
  else
    echo "skip - no python on PATH for the real-listener check (set SUTANDO_PY)"
  fi ;;
esac

[ "$fail" -eq 0 ] && echo PASS || echo FAILED
exit $fail
