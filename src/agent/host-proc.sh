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
  table="$(powershell -NoProfile -NonInteractive -Command "$_SUTANDO_PROC_PS" 2>/dev/null </dev/null)" || return 1
  [ -n "$table" ] || return 1
  printf '%s\n' "$table" | tr -d '\r'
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

# sutando_bash_exe: the running bash, spelled for a native launcher; `bash` alone on POSIX.
# A bare `bash` handed to a Windows program can resolve to the WSL launcher in System32.
sutando_bash_exe() {
  if sutando_host_windows; then
    cygpath -m "${BASH:-/usr/bin/bash}"
  else
    printf '%s\n' bash
  fi
}

# sutando_pane_exec <cli>: sets SUTANDO_PANE_EXEC, the leading words of a pane command that runs <cli>. On
# Windows a program goes by its path after `--`, and a script through env, which reads its interpreter line.
sutando_pane_exec() {
  local bin
  SUTANDO_PANE_EXEC=("$1")
  sutando_host_windows || return 0
  bin="$(command -v "$1" 2>/dev/null)" || bin=""
  case "$bin" in */*) ;; *) return 0 ;; esac
  if [ -f "$bin.exe" ]; then bin="$bin.exe"; fi
  case "$bin" in
    *.[eE][xX][eE]) SUTANDO_PANE_EXEC=(-- "$(sutando_native_path "$bin")") ;;
    *) SUTANDO_PANE_EXEC=(-- "$(sutando_native_path /usr/bin/env.exe)" "$(sutando_native_path "$bin")") ;;
  esac
}

# sutando_proc_alive <pid>: 0 while a process with this native pid runs.
sutando_proc_alive() {
  if sutando_host_windows; then
    { sutando_proc_rows || true; } | awk -v p="$1" '$4 == p {f = 1} END {exit !f}'
  else
    kill -0 "$1" 2>/dev/null
  fi
}

# sutando_proc_kill <TERM|KILL> <pid>. Windows has no signals: TERM is a close request, which a
# console program without a window refuses, and KILL ends the process and its children.
sutando_proc_kill() {
  if sutando_host_windows; then
    case "$1" in
      KILL) taskkill //PID "$2" //T //F >/dev/null 2>&1 ;;
      *)    taskkill //PID "$2" >/dev/null 2>&1 ;;
    esac
  else
    kill -"$1" "$2" 2>/dev/null
  fi
}

# sutando_proc_marks <python> <pid>...: `<pid>:<start time>` per process, one word each; the bare
# pid when its start time can't be read. Windows gives the number of an ended process to a new one.
sutando_proc_marks() {
  local py="$1" pid mark
  shift
  for pid in "$@"; do
    mark=""
    [ -z "$py" ] || mark="$("$py" "$(dirname "${BASH_SOURCE[0]}")/../process_incarnation.py" "$pid" 2>/dev/null | tr -d '\r' | tr ' ' _)" || mark=""
    printf '%s\n' "${mark:-$pid}"
  done
}

# sutando_proc_marks_listed <python> <lister>...: marks for the pids each lister prints; fails when a lister does.
# A pid the lister no longer names once the start times are read keeps none, so nothing stops it.
sutando_proc_marks_listed() {
  local py="$1" lister pids mark marks again
  shift
  for lister in "$@"; do
    pids="$("$lister")" || return 1
    marks="$(sutando_proc_marks "$py" $pids)"
    [ -n "$marks" ] || continue
    again="$("$lister")" || return 1
    again=" $(printf '%s' "$again" | tr '\r\n' '  ') "
    for mark in $marks; do
      case "$again" in *" ${mark%%:*} "*) printf '%s\n' "$mark" ;; *) printf '%s\n' "${mark%%:*}" ;; esac
    done
  done
}

# _sutando_proc_seen <pid>: 0 while a process has this number, 1 when none has, 2 when the list can't be read.
_sutando_proc_seen() {
  local rows missing=1
  sutando_host_windows || { sutando_proc_alive "$1"; return; }
  rows="$(sutando_proc_rows)" || missing=2
  printf '%s\n' "$rows" | awk -v p="$1" -v m="$missing" '$4 == p {f = 1} END {exit f ? 0 : m}'
}

# sutando_proc_mark_state <python> <mark>: `same` while that very process runs, `gone` once it
# ended, `unproven` when that can't be told: a start time is missing, or the process list.
sutando_proc_mark_state() {
  local pid="${2%%:*}" now rc=0
  _sutando_proc_seen "$pid" || rc=$?
  case "$rc" in 0) ;; 1) echo gone; return 0 ;; *) echo unproven; return 0 ;; esac
  now="$(sutando_proc_marks "$1" "$pid")"
  case "$now|$2" in
    *:*"|"*:*) if [ "$now" = "$2" ]; then echo same; else echo gone; fi; return 0 ;;
  esac
  rc=0; _sutando_proc_seen "$pid" || rc=$?
  if [ "$rc" = 1 ]; then echo gone; else echo unproven; fi
}

# sutando_proc_marks_left <python> <mark>...: the marks not known to have ended. The caller keeps
# only these, so a number given away after its process ended is not asked about again.
sutando_proc_marks_left() {
  local py="$1" mark
  shift
  for mark in "$@"; do
    [ "$(sutando_proc_mark_state "$py" "$mark")" = gone ] || printf '%s\n' "$mark"
  done
}

# sutando_proc_kill_marked <python> <mark>...: the forced stop, for the very processes marked. All are
# looked at before the first is stopped; it fails, and goes no further, when one can't be verified.
sutando_proc_kill_marked() {
  local py="$1" mark pass left=""
  shift
  for pass in check stop; do
    for mark in "$@"; do
      case "$pass-$(sutando_proc_mark_state "$py" "$mark")" in
        check-same) left="$left $mark" ;;
        stop-same) sutando_proc_kill KILL "${mark%%:*}" || true ;;
        *-unproven)
          echo "  ⚠ process ${mark%%:*} may be the old core, but that can't be verified — not stopping it" >&2
          return 1 ;;
      esac
    done
    set -- $left
  done
}

# sutando_bash_path_list <PATH-style list>: a native ;-separated list respelled for bash.
sutando_bash_path_list() {
  if sutando_host_windows; then
    case "$1" in *\;*|[A-Za-z]:[\\/]*) cygpath -u -p "$1"; return 0 ;; esac
  fi
  printf '%s\n' "$1"
}

# sutando_proc_find <ERE>: pids whose command line matches, as `pgrep -f`.
sutando_proc_find() {
  if sutando_host_windows; then
    sutando_proc_table | SUTANDO_PROC_RE="$1" awk -F '\t' '
      {cmd = $0; sub(/^[^\t]*\t[^\t]*\t[^\t]*\t/, "", cmd)}
      cmd ~ ENVIRON["SUTANDO_PROC_RE"] {print $1}'
  else
    pgrep -f "$1" 2>/dev/null
  fi
  return 0
}

# sutando_proc_table | sutando_proc_named_cli <cli> <name>: Windows pids running <cli> as `--name <name>`: the CLI's
# own image, or a script of that name under the interpreter that runs it.
sutando_proc_named_cli() {
  SUTANDO_PROC_CLI="$1" SUTANDO_PROC_NAME="$2" awk -F '\t' '
    function base(p) {
      gsub(/\\/, "/", p); sub(/.*\//, "", p); p = tolower(p)
      sub(/\.(exe|cmd|bat)$/, "", p); return p
    }
    # Whether s carries --name <name> as arguments of its own, not inside a quoted text.
    function named(s, name,   i, n, c, arg, quoted, any, prev, run) {
      s = s " "; n = length(s); arg = ""; quoted = any = 0; prev = ""
      for (i = 1; i <= n; i++) {
        c = substr(s, i, 1)
        if (c == "\\") {     # before a quote: each pair is one backslash, an odd one makes the quote text
          for (run = 0; substr(s, i + run, 1) == "\\"; run++);
          if (substr(s, i + run, 1) != "\"") { arg = arg substr(s, i, run); i += run - 1 }
          else { arg = arg substr(s, i, int(run / 2)); i += run - 1; if (run % 2) { arg = arg "\""; i++ } }
          any = 1; continue
        }
        if (c == "\"") { quoted = !quoted; any = 1; continue }
        if ((c != " " && c != "\t") || quoted) { arg = arg c; any = 1; continue }
        if (!any) continue
        if (arg == "--") return 0
        if (arg == "--name=" name || (prev == "--name" && arg == name)) return 1
        prev = arg; arg = ""; any = 0
      }
      return 0
    }
    # Sets ARG to the first argument of s and REST to what follows it.
    function shift_arg(s,   i) {
      sub(/^ +/, "", s)
      if (substr(s, 1, 1) == "\"") {
        s = substr(s, 2); i = index(s, "\"")
        if (!i) { ARG = s; REST = ""; return }
        ARG = substr(s, 1, i - 1); REST = substr(s, i + 1); return
      }
      i = index(s, " ")
      if (!i) { ARG = s; REST = ""; return }
      ARG = substr(s, 1, i - 1); REST = substr(s, i + 1)
    }
    {
      cmd = $0; sub(/^[^\t]*\t[^\t]*\t[^\t]*\t/, "", cmd)
      cli = ENVIRON["SUTANDO_PROC_CLI"]; name = ENVIRON["SUTANDO_PROC_NAME"]
      if (base($3) != cli && base($3) !~ /^(env|bash|sh|node|python[0-9.]*)$/) next
      if (!named(cmd, name)) next
      if (base($3) == cli) { print $1; next }
      shift_arg(cmd); shift_arg(REST)
      if (base(ARG) == cli) print $1
    }'
  return 0
}

# sutando_core_pane_pids: the pids of either CLI in $SESSION's panes on $TMUX_SOCKET. The Windows multiplexer
# starts the CLI as the pane's own process. Fails when the panes can't be read.
sutando_core_pane_pids() {
  local rows pid dead cmd
  rows="$(tmux -S "$TMUX_SOCKET" list-panes -s -t "=$SESSION" -F '#{pane_pid} #{pane_dead} #{pane_start_command}' 2>/dev/null)" || return 1
  printf '%s\n' "$rows" | while read -r pid dead cmd; do
    [ "$dead" = 0 ] || continue
    case "$(sutando_windows_pane_program "$cmd")" in codex|claude) ;; *) continue ;; esac
    case "$pid" in ''|*[!0-9]*) continue ;; esac
    echo "$pid"
  done
  return 0
}

# Runs the command after $1 (socket) and $2 (session), which opens that session. On Windows a session
# can end at once (no console left): checked for a moment, opened once more, then a warning.
sutando_open_lasting_session() {
  local socket="$1" name="$2" try i
  shift 2
  if ! sutando_host_windows; then "$@"; return; fi
  for try in 1 2; do
    "$@" || true
    for i in 1 2 3; do
      sleep "${SUTANDO_SESSION_CHECK_S:-0.5}"
      tmux -S "$socket" has-session -t "=$name" 2>/dev/null || continue 2
    done
    return 0
  done
  echo "  ⚠ $name did not stay up; new tasks wait until the next start" >&2
  return 0
}
