#!/bin/bash
# Process and path queries for scripts that may run under Git Bash on Windows, where a native
# process is not in the shell's own process list.

sutando_host_windows() {
  case "${OSTYPE:-}" in msys*|cygwin*) return 0 ;; esac
  return 1
}

# sutando_native_path <path>: the spelling a native program can open (F:/x/y on Windows), which
# bash accepts too. Unchanged on POSIX and for an empty path.
sutando_native_path() {
  if [ -n "$1" ] && sutando_host_windows; then
    cygpath -m "$1"
  else
    printf '%s\n' "$1"
  fi
}

# One row per process: pid<TAB>ppid<TAB>image name<TAB>command line.
_SUTANDO_PROC_PS='[Console]::OutputEncoding = [Text.Encoding]::UTF8; Get-CimInstance Win32_Process | ForEach-Object { "{0}`t{1}`t{2}`t{3}" -f $_.ProcessId, $_.ParentProcessId, $_.Name, $_.CommandLine }'

# sutando_proc_table: the native process table, read now (a second or two). Windows only.
# Fails when the table cannot be read.
sutando_proc_table() {
  local table
  table="$(powershell -NoProfile -NonInteractive -Command "$_SUTANDO_PROC_PS" 2>/dev/null </dev/null | tr -d '\r')"
  [ -n "$table" ] || return 1
  printf '%s\n' "$table"
}

# sutando_owner_look_in <watcher> <owner> <task shell> <owner began> <shell began>, rows on stdin: which of them is
# gone, and when both began ("-": not said). Windows soon gives a freed number out again, so the start counts too.
sutando_owner_look_in() {
  awk -v me="$1" -v o="$2" -v t="$3" -v ob="${4:--}" -v tb="${5:--}" '
    # After a day ps shows a date instead of a time: "old". What is old now is no newcomer.
    function began(s) { return s ~ /^[0-9][0-9]:[0-9][0-9]:[0-9][0-9]$/ ? s : "old" }
    function same(was, is) { return was == "-" || is == "old" || was == is }
    $4 == me { m = 1 }
    $4 == o && same(ob, began($7)) { ow = 1; if (ob == "-") ob = began($7) }
    t != "" && $4 == t && same(tb, began($7)) { sh = 1; if (tb == "-") tb = began($7) }
    END { print (!m ? "unread" : !ow ? "owner" : (t != "" && !sh) ? "task" : "ok"), ob, tb }'
}

# sutando_proc_rows: native processes, one row each, the Windows pid in column 4. Fails when the list is
# missing or cut short, after printing what came. `ps -W` puts a paused process's status letter in front.
sutando_proc_rows() {
  local rows rc=0
  rows="$(TZ=UTC0 ps -W 2>/dev/null)" || rc=1  # start times that no change of time zone moves
  [ -n "$rows" ] || return 1
  printf '%s\n' "$rows" | awk '{print substr($0, 2)}'
  return "$rc"
}

# Quoted, either one path that may hold spaces (an .exe, or a file here) or a whole command.
_sutando_quoted_program() {
  case "$1" in
    [A-Za-z]:[/\\]*|[/\\]*) case "$1" in *.[eE][xX][eE]\ *) printf '%s.exe' "${1%%.[eE][xX][eE] *}" ;;
      *.[eE][xX][eE]) printf '%s' "$1" ;; *) if [ -f "$1" ]; then printf '%s' "$1"; else printf '%s' "${1%% *}"; fi ;; esac ;;
    *) printf '%s' "${1%% *}" ;;
  esac
}

# sutando_windows_pane_program <pane_start_command>: the program a Windows pane was started as,
# as a POSIX-style name: its path may be quoted either way, hold backslashes and end in .exe.
sutando_windows_pane_program() {
  local rest="$1" word
  while :; do
    case "$rest" in
      \"*) rest="${rest#\"}"; word="$(_sutando_quoted_program "${rest%%\"*}")"; rest="${rest#*\"}" ;;
      \'*) rest="${rest#\'}"; word="$(_sutando_quoted_program "${rest%%\'*}")"; rest="${rest#*\'}" ;;
      *)   word="${rest%% *}"; rest="${rest#"$word"}" ;;
    esac
    rest="${rest#"${rest%%[! ]*}"}"
    word="${word##*[/\\]}"
    case "$word" in *.[eE][xX][eE]) word="${word%.*}" ;; esac
    # env only runs a script's interpreter line; the script after it is the program.
    [ "$word" = env ] && [ -n "$rest" ] || break
  done
  printf '%s' "$word"
}

# sutando_port_listening <port>: 0 while a TCP listener holds the port on this host.
sutando_port_listening() {
  if sutando_host_windows; then
    netstat -ano 2>/dev/null | tr -d '\r' \
      | awk -v p=":$1" '$1 == "TCP" && $4 == "LISTENING" && substr($2, length($2) - length(p) + 1) == p {f = 1} END {exit !f}' \
      && return 0
    # netstat leaves listeners out on some Windows builds; a listener on this host also takes a connection.
    local _host
    for _host in 127.0.0.1 ::1; do
      timeout 1 bash -c 'exec 3<>"/dev/tcp/$0/$1"' "$_host" "$1" 2>/dev/null && return 0
    done
    return 1
  else
    lsof -nP -iTCP:"$1" -sTCP:LISTEN > /dev/null 2>&1
  fi
}
