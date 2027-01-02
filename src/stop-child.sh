# shellcheck shell=bash
# Stop a process that may miss a TERM: ask again, each time only while it is provably the same process.
#
# One TERM is not enough for a bash process: bash 5.2 drops a trapped signal that arrives while it reads a
# `$(...)` ("trap: unexpected EOF while looking for matching `)'"), and a plain `wait` then never returns.
# The target must ignore TERM once its cleanup has begun, or a repeat would cut that cleanup short.

# process_mark <pid>: start time, process group and command; "zombie" once it has ended; nothing if gone or ps
# cannot say. The start is in whole seconds, so the other two tell apart a pid reused within the same one.
# No `read`: when a signal has interrupted the caller's own, a second one in its cleanup crashes bash 3.2.
process_mark() {
  local out
  case "${OSTYPE:-}" in msys*|cygwin*) _process_mark_proc "$1"; return 0 ;; esac
  out="$(LC_ALL=C ps -o stat= -o lstart= -o pgid= -o command= -p "$1" -ww 2>/dev/null)" || true
  out="${out#"${out%%[![:space:]]*}"}"
  case "$out" in '') return 0 ;; Z*) echo zombie; return 0 ;; esac
  out="${out#"${out%%[[:space:]]*}"}"; out="${out#"${out%%[![:space:]]*}"}"
  printf '%s\n' "${out%"${out##*[![:space:]]}"}"
}

# Git Bash: its ps has no -o, so the same facts come from /proc, with the Windows pid.
# The fields follow "pid (name) ": state is the 1st, process group the 3rd, start time the 20th.
_process_mark_proc() {
  local st cmd
  local -a f
  st="$(cat "/proc/$1/stat" 2>/dev/null)" || true
  [ -n "$st" ] || return 0
  f=(${st##*) })
  case "${f[0]:-}" in Z*) echo zombie; return 0 ;; esac
  cmd="$({ tr '\0' ' ' < "/proc/$1/cmdline"; } 2>/dev/null)" || true
  [ -n "${f[19]:-}" ] || return 0
  printf '%s %s %s %s\n' "${f[19]}" "${f[2]}" "$(cat "/proc/$1/winpid" 2>/dev/null)" "${cmd% }"
}

# term_until_gone <pid> <mark> <tries> <pause>: for a process that is not our child, so its mark is all that
# identifies it, and without one nothing is sent. 1: it may still be there after <tries>.
term_until_gone() {
  local try now
  for ((try = 0; try < $3; try++)); do
    now="$(process_mark "$1")"
    if [ -n "$now" ] && [ "$now" != "$2" ]; then return 0; fi
    # No answer about a pid that still exists is ps failing: it is asked again.
    if [ -n "$now" ]; then kill -TERM "$1" 2>/dev/null || true; else kill -0 "$1" 2>/dev/null || return 0; fi
    sleep "$4"
  done
  now="$(process_mark "$1")"
  if [ -n "$now" ]; then [ "$now" != "$2" ]; else ! kill -0 "$1" 2>/dev/null; fi
}

# child_unreaped <pid>: bash's own job table still holds it. That is exact, and needs no ps: the kernel cannot
# give a pid to another process before this shell has reaped the child.
child_unreaped() {
  case $'\n'"$(jobs -rp; jobs -sp)"$'\n' in *$'\n'"$1"$'\n'*) return 0 ;; esac
  return 1
}

stop_child_say() { printf '%s\n' "$*" >&2; }

# stop_child_group <pid> [<seconds>] [<log function>]: TERM each second to a child of this shell and the group it
# leads until it is reaped; KILL after <seconds> (30), which must outlast its slowest cleanup. 1: still there.
# With STOP_LEADER_ONLY set the child alone gets the TERMs, and its group only the KILL.
# One loop here, not a sender beside `wait`: a second process could still signal the pid after bash reaped it.
stop_child_group() {
  local pid="$1" limit=$((${2:-30} * 10)) say="${3:-stop_child_say}" pass=0 sig=TERM
  while child_unreaped "$pid"; do
    if [ "$pass" -eq "$limit" ]; then
      sig=KILL
      "$say" "stop-child: pid $pid did not stop within ${2:-30}s of TERM; sending KILL" || true
    elif [ "$pass" -ge $((limit + 50)) ]; then
      "$say" "stop-child: pid $pid is still there 5s after KILL; NOT stopped" || true
      return 1
    fi
    # The leader alone in the short time before it has a group of its own.
    if [ $((pass % 10)) -ne 0 ]; then :
    elif [ -n "${STOP_LEADER_ONLY:-}" ] && [ "$sig" = TERM ]; then kill -TERM "$pid" 2>/dev/null || true
    else kill "-$sig" "-$pid" 2>/dev/null || kill "-$sig" "$pid" 2>/dev/null || true; fi
    pass=$((pass + 1))
    sleep 0.1
  done
  wait "$pid" 2>/dev/null || true
}
