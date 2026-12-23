# shellcheck shell=bash
# Stop a process that may miss a TERM: ask again, each time only while it is provably the same process.
#
# One TERM is not enough for a bash process: bash 5.2 drops a trapped signal that arrives while it reads a
# `$(...)` ("trap: unexpected EOF while looking for matching `)'"), and a plain `wait` then never returns.
# The target must ignore TERM once its cleanup has begun, or a repeat would cut that cleanup short.

# live_start <pid>: when the process started; "zombie" for one that has ended; nothing if gone or ps cannot say.
# No `read`: when a signal has interrupted the caller's own, a second one in its cleanup crashes bash 3.2.
live_start() {
  local out
  out="$(LC_ALL=C ps -o stat= -o lstart= -p "$1" 2>/dev/null)" || true
  out="${out#"${out%%[![:space:]]*}"}"
  case "$out" in '') return 0 ;; Z*) echo zombie; return 0 ;; esac
  out="${out#"${out%%[[:space:]]*}"}"; out="${out#"${out%%[![:space:]]*}"}"
  printf '%s\n' "${out%"${out##*[![:space:]]}"}"
}

# same_process <pid> <start>: a pid can be reused, so its start time is compared; an unknown one is "no".
same_process() { [ -n "$2" ] && [ "$(live_start "$1")" = "$2" ]; }

# term_until_gone <pid> <start> <tries> <pause>: for a process that is not our child; gives up after <tries>.
term_until_gone() {
  local try now
  for ((try = 0; try < $3; try++)); do
    now="$(live_start "$1")"
    if [ -n "$now" ] && [ "$now" != "$2" ]; then return 0; fi
    # No answer about a pid that still exists is ps failing: nothing is sent, and it is asked again.
    if [ -n "$now" ]; then kill -TERM "$1" 2>/dev/null || true; else kill -0 "$1" 2>/dev/null || return 0; fi
    sleep "$4"
  done
}

# child_unreaped <pid>: bash's own job table still holds it, so the kernel cannot have given its pid away.
child_unreaped() {
  case $'\n'"$(jobs -rp; jobs -sp)"$'\n' in *$'\n'"$1"$'\n'*) return 0 ;; esac
  return 1
}

# stop_child_group <pid>: TERM each second to a child of this shell and the group it leads, until it is reaped.
# One loop here, not a sender beside `wait`: a second process could still signal the pid after bash reaped it.
stop_child_group() {
  local pid="$1" start="" pass=0
  while child_unreaped "$pid"; do
    if [ $((pass % 10)) -eq 0 ]; then
      [ -n "$start" ] || start="$(live_start "$pid")"
      # The leader alone in the short time before it has a group of its own.
      if same_process "$pid" "$start"; then kill -TERM "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true; fi
    fi
    pass=$((pass + 1))
    sleep 0.1
  done
  wait "$pid" 2>/dev/null || true
}
