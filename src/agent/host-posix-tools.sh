#!/bin/bash
# ps, pgrep, pkill and fswatch under Git Bash, which has only a ps without -o; nothing elsewhere.
# Sourced after host-proc.sh. They answer for MSYS pids only (the script's own tree), read from /proc.

if sutando_host_windows; then

# _sutando_ps_field <pid> <name>: one `ps -o` column for an MSYS pid.
_sutando_ps_field() {
  local pid="$1" started now s stat
  case "$2" in
    pid) printf '%s' "$pid" ;;
    ppid|pgid) cat "/proc/$pid/$2" 2>/dev/null ;;
    # The third field; the name before it is parenthesised and may hold spaces.
    stat|state) stat="$(cat "/proc/$pid/stat" 2>/dev/null)"; stat="${stat##*) }"; printf '%s' "${stat%% *}" ;;
    comm) s="$(cat "/proc/$pid/exename" 2>/dev/null)"; printf '%s' "${s##*/}" ;;
    args|command) tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | sed 's/ $//' ;;
    # /proc/<pid> carries the process start as its modification time.
    lstart) started="$(stat -c %Y "/proc/$pid" 2>/dev/null)" && LC_ALL=C date -u -d "@$started" '+%a %b %e %H:%M:%S %Y' ;;
    etime)
      started="$(stat -c %Y "/proc/$pid" 2>/dev/null)" || return 1
      now="$(date +%s)"; s=$(( now - started )); [ "$s" -ge 0 ] || s=0
      if [ "$s" -ge 86400 ]; then printf '%d-%02d:%02d:%02d' $((s / 86400)) $((s % 86400 / 3600)) $((s % 3600 / 60)) $((s % 60))
      elif [ "$s" -ge 3600 ]; then printf '%02d:%02d:%02d' $((s / 3600)) $((s % 3600 / 60)) $((s % 60))
      else printf '%02d:%02d' $((s / 60)) $((s % 60)); fi ;;
    *) return 1 ;;
  esac
}

# _sutando_ps_all: the `ps -Ao pid,ppid,args` table of MSYS processes, without a fork per row.
_sutando_ps_all() {
  local d pid ppid args
  printf '%s\n' "PID PPID ARGS"
  for d in /proc/[0-9]*; do
    pid="${d#/proc/}"
    { read -r ppid < "$d/ppid" && mapfile -d '' -t args < "$d/cmdline"; } 2>/dev/null || continue
    [ "${#args[@]}" -gt 0 ] || continue
    args="${args[*]}"
    printf '%s %s %s\n' "$pid" "$ppid" "${args//$'\n'/ }"
  done
}

# ps -o <name=[,name=...]> -p <pid>, in either order, and ps -Ao pid,ppid,args; any other form
# is the host's own ps.
ps() {
  local fmt="" pid="" a out="" name
  local argv=("$@")
  if [ "$*" = "-Ao pid,ppid,args" ]; then _sutando_ps_all; return; fi
  while [ $# -gt 0 ]; do
    case "$1" in
      -o) fmt="${fmt:+$fmt,}${2:-}"; shift 2 || break ;;
      -p) pid="${2:-}"; shift 2 || break ;;
      *) command ps "${argv[@]}"; return ;;
    esac
  done
  case "$pid" in ''|*[!0-9]*) return 1 ;; esac
  [ -n "$fmt" ] && [ -d "/proc/$pid" ] || return 1
  local IFS=,
  for name in $fmt; do
    a="$(_sutando_ps_field "$pid" "${name%=}")" || return 1
    out="${out:+$out }$a"
  done
  printf '%s\n' "$out"
}

# _sutando_pids <-P ppid | -f ERE>: matching MSYS pids, one per line.
_sutando_pids() {
  local mode="$1" want="$2" d pid parent
  for d in /proc/[0-9]*; do
    pid="${d#/proc/}"
    [ "$pid" != "$$" ] && [ "$pid" != "$BASHPID" ] || continue
    case "$mode" in
      -P) { read -r parent < "$d/ppid"; } 2>/dev/null && [ "$parent" = "$want" ] && printf '%s\n' "$pid" ;;
      -f) tr '\0' ' ' < "$d/cmdline" 2>/dev/null | grep -Eq -- "$want" && printf '%s\n' "$pid" ;;
    esac
  done
  return 0
}

# pgrep -P <pid> | pgrep -f <ERE>. 1 when nothing matches. A pgrep on PATH is used instead.
command -v pgrep > /dev/null 2>&1 || pgrep() {
  local found
  case "${1:-}" in -P|-f) found="$(_sutando_pids "$1" "${2:-}")" ;; *) return 2 ;; esac
  [ -n "$found" ] || return 1
  printf '%s\n' "$found"
}

# pkill [-<SIGNAL>] -P <pid> | -f <ERE>. A pkill on PATH is used instead.
command -v pkill > /dev/null 2>&1 || pkill() {
  local sig=TERM found pid
  case "${1:-}" in -P|-f) ;; -*) sig="${1#-}"; shift ;; esac
  case "${1:-}" in -P|-f) found="$(_sutando_pids "$1" "${2:-}")" ;; *) return 2 ;; esac
  [ -n "$found" ] || return 1
  for pid in $found; do kill -"$sig" "$pid" 2>/dev/null || true; done
}

# _sutando_dir_sigs <dir>: "<mtime>:<size> <path>" for every entry of the directory.
_sutando_dir_sigs() {
  local files=("$1"/*)
  [ "${#files[@]}" -gt 0 ] || return 0
  stat -c '%.9Y:%s %n' -- "${files[@]}" 2>/dev/null
}

_SUTANDO_FSWATCH_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
_SUTANDO_FSWATCH_PY="$_SUTANDO_FSWATCH_DIR/windows_fswatch.py"

# _sutando_fswatch_python: the interpreter the calling script resolved (SUTANDO_PY_BIN), else the one
# scripts/python-binary.sh finds.
_sutando_fswatch_python() {
  local py="${SUTANDO_PY_BIN:-}" resolver="$_SUTANDO_FSWATCH_DIR/../../scripts/python-binary.sh"
  if [ -n "$py" ] && [ -x "$py" ]; then printf '%s' "$py"; return 0; fi
  [ -r "$resolver" ] || return 1
  # shellcheck source=../../scripts/python-binary.sh
  . "$resolver"
  py="$(resolve_python "$_SUTANDO_FSWATCH_DIR/../.." 2>/dev/null)" || return 1
  [ -n "$py" ] && [ -x "$py" ] || return 1
  printf '%s' "$py"
}

# _sutando_fswatch_native <dir>...: one path per change, from windows_fswatch.py. 0: its reader went away;
# 1: it could not run, so the caller polls; 128 and up: a signal ended it. SUTANDO_FSWATCH_NATIVE=0 skips it.
_sutando_fswatch_native() {
  local py d phys win specs=() self owner rc
  [ "${SUTANDO_FSWATCH_NATIVE:-1}" != "0" ] && [ -f "$_SUTANDO_FSWATCH_PY" ] || return 1
  py="$(_sutando_fswatch_python)" || return 1
  [ -n "$py" ] || return 1
  for d in "$@"; do
    phys="$(cd "$d" 2>/dev/null && pwd -P)" || return 1
    win="$(cygpath -w "$phys" 2>/dev/null)" || return 1
    [ -n "$win" ] || return 1
    specs+=("$win|$phys")
  done
  [ "${#specs[@]}" -gt 0 ] || return 1
  # The watcher ends with either of these: the script, and this (sub)shell. Read in place, because inside
  # $( ) $BASHPID would name the substitution's own shell.
  owner=""; self=""
  { read -r owner < "/proc/$$/winpid"; } 2>/dev/null || owner=""
  { read -r self < "/proc/$BASHPID/winpid"; } 2>/dev/null || self=""
  case "$owner" in ''|*[!0-9]*) return 1 ;; esac
  case "$self" in *[!0-9]*) self="" ;; esac
  [ "$self" != "$owner" ] || self=""
  # No path conversion: a spec carries an MSYS path that must arrive as written.
  # -I -S: no site or user packages; the watcher needs the standard library alone.
  MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*' "$py" -I -S "$(cygpath -w "$_SUTANDO_FSWATCH_PY")" \
    --watch "$owner${self:+,$self}" "${specs[@]}" < /dev/null
  rc=$?
  [ "$rc" -eq 0 ] && return 0
  [ "$rc" -ge 128 ] && return "$rc"
  return 1
}

# fswatch [-l <seconds>] [--event <name>]... <dir>...: one physical path per new or changed entry. When
# the native watcher cannot start it polls, and two changes inside one interval are one line.
command -v fswatch > /dev/null 2>&1 || fswatch() {
  local interval=0.5 dirs=() d f sig phys rc
  local -A seen now
  while [ $# -gt 0 ]; do
    case "$1" in
      -l) interval="${2:-0.5}"; shift 2 || break ;;
      --event) shift 2 || break ;;
      -*) shift ;;
      *) dirs+=("$1"); shift ;;
    esac
  done
  _sutando_fswatch_native "${dirs[@]}"; rc=$?
  [ "$rc" -eq 1 ] || return "$rc"
  shopt -s nullglob dotglob
  for d in "${dirs[@]}"; do
    while read -r sig f; do seen["$f"]="$sig"; done < <(_sutando_dir_sigs "$d")
  done
  while :; do
    sleep "$interval"
    # $$ is the script that started this poller; without it nobody reads these lines.
    kill -0 "$$" 2>/dev/null || return 0
    now=()
    for d in "${dirs[@]}"; do
      phys=""
      while read -r sig f; do
        now["$f"]="$sig"
        [ "${seen["$f"]:-}" != "$sig" ] || continue
        [ -n "$phys" ] || phys="$(cd "$d" 2>/dev/null && pwd -P)" || continue
        printf '%s/%s\n' "$phys" "${f##*/}" || return 0
      done < <(_sutando_dir_sigs "$d")
    done
    seen=()
    for f in "${!now[@]}"; do seen["$f"]="${now["$f"]}"; done
  done
}

# sutando_task_shell_in <self winpid> <name>...: from a process table on stdin, "<owner> <task shell>": the
# nearest ancestor with one of the names, and the process below it (<self> itself when it is a direct child).
sutando_task_shell_in() {
  local self="$1"; shift
  SUTANDO_ANC_SELF="$self" SUTANDO_ANC_NAMES=" $* " awk -F '\t' '
    { parent[$1] = $2; name[$1] = tolower($3); sub(/\.exe$/, "", name[$1]) }
    END {
      p = below = ENVIRON["SUTANDO_ANC_SELF"]
      for (i = 0; i < 64 && (p in parent); i++) {
        up = parent[p]
        if (index(ENVIRON["SUTANDO_ANC_NAMES"], " " name[up] " ")) { print up " " below; exit }
        below = up; p = up
      }
    }'
}

# sutando_msys_top_winpid [pid]: the Windows pid of the topmost MSYS process above <pid>. A forked MSYS
# child's Windows parent has already exited, so only /proc links lead up to a process with a whole chain.
sutando_msys_top_winpid() {
  local p="${1:-$$}" up i
  for i in $(seq 1 64); do
    up="$(cat "/proc/$p/ppid" 2>/dev/null)" || break
    case "$up" in ''|0|1|*[!0-9]*) break ;; esac
    [ -r "/proc/$up/winpid" ] || break
    p="$up"
  done
  cat "/proc/$p/winpid" 2>/dev/null
}

# sutando_launcher_state_in <top winpid> <name>...: "alive" when every link up to an ancestor with one of the
# names runs, "gone" when the chain breaks above a shell, "unknown" otherwise (Explorer has no parent either).
sutando_launcher_state_in() {
  local top="$1"; shift
  SUTANDO_ANC_NAMES=" $* " awk -F '\t' -v top="$top" '
    { parent[$1] = $2; name[$1] = tolower($3); sub(/\.exe$/, "", name[$1]) }
    END {
      if (!(top in parent)) { print "unknown"; exit }
      p = top
      for (i = 0; i < 64; i++) {
        up = parent[p]
        if (!(up in parent)) { print (name[p] == "bash" || name[p] == "sh") ? "gone" : "unknown"; exit }
        if (index(ENVIRON["SUTANDO_ANC_NAMES"], " " name[up] " ")) { print "alive"; exit }
        p = up
      }
      print "unknown"
    }'
}

# sutando_msys_launcher_state <msys pid> <name>...: the same for the tool call an MSYS process runs in,
# from the live process table.
sutando_msys_launcher_state() {
  local pid="$1" top table; shift
  top="$(sutando_msys_top_winpid "$pid")"
  [ -n "$top" ] || { echo unknown; return 0; }
  table="$(sutando_proc_table 2>/dev/null)" || { echo unknown; return 0; }
  printf '%s\n' "$table" | sutando_launcher_state_in "$top" "$@"
}

# sutando_native_owner_and_task_shell <name>...: `sutando_task_shell_in` for this shell,
# on the live process table. One table read answers both.
sutando_native_owner_and_task_shell() {
  local top
  top="$(sutando_msys_top_winpid)"
  [ -n "$top" ] || return 0
  sutando_proc_table 2>/dev/null | sutando_task_shell_in "$top" "$@"
}

fi
