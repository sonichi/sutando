# shellcheck shell=bash
# Stop a child that leads its own process group, and reap it: TERM, repeated each second until it is gone.
#
# One TERM is not enough for a bash child: bash 5.2 drops a trapped signal that arrives while it reads a
# `$(...)` ("trap: unexpected EOF while looking for matching `)'"), and a plain `wait` then never returns.
# The child must ignore TERM once its cleanup has begun, or a repeat would cut that cleanup short.
stop_child_group() {
  local pid="$1" sender
  # The leader alone in the short time before it has a group of its own.
  ( while kill -TERM "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null; do sleep 1; done ) &
  sender=$!
  wait "$pid" 2>/dev/null || true
  # KILL: a caller that ignores TERM during its own cleanup has a sender that ignores it too.
  kill -KILL "$sender" 2>/dev/null || true
  wait "$sender" 2>/dev/null || true
}
