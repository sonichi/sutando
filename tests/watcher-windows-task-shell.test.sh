#!/bin/bash
# Windows: a session watcher must end when the tool call that started it ends, and the
# next watcher must recognise one that has not left yet (2026-11-12: ending a tool call
# on Windows ended only its top shell; the watcher lived on unread and held the inbox).
#
# These are the two table lookups that decision rests on, fed process tables by hand, plus
# the script-level wiring. The live behaviour (two real watchers handing over) is in the
# port's status doc. All but the first part is Windows only: those helpers are defined nowhere else.
set -u
cd "$(dirname "$0")/.." || exit 1
. src/agent/host-proc.sh

fails=0
check() { # name, got, want
  if [ "$2" = "$3" ]; then echo "  ok   $1"; else echo "  FAIL $1: got [$2] want [$3]"; fails=$((fails + 1)); fi
}

echo "one look at the watcher (7), its owner (20) and the tool call's shell (30)"
rows() { # <owner start> <shell start>, as `ps -W` prints them; "" leaves the row out
  printf '      PID    PPID    PGID     WINPID   TTY         UID    STIME COMMAND\n'
  printf '      501       1     501          7  ?         197609 10:00:03 /usr/bin/bash\n'
  [ -z "$1" ] || printf '    65556       0       0         20  ?              0 %s C:\\Users\\A B\\claude.exe\n' "$1"
  [ -z "$2" ] || printf '    65566       0       0         30  ?              0 %s C:\\Program Files\\Git\\bin\\bash.exe\n' "$2"
}
look() { rows "$1" "$2" | sutando_owner_look_in 7 20 "${5-30}" "$3" "$4"; }
check "the first look remembers when both began" "$(look 09:58:01 10:00:02 "" "")" "ok 09:58:01 10:00:02"
check "the same two are still there" "$(look 09:58:01 10:00:02 09:58:01 10:00:02)" "ok 09:58:01 10:00:02"
check "the shell is gone" "$(look 09:58:01 "" 09:58:01 10:00:02)" "task 09:58:01 10:00:02"
check "another process has the shell's number" "$(look 09:58:01 10:07:44 09:58:01 10:00:02)" "task 09:58:01 10:00:02"
check "another process has the owner's number" "$(look 10:09:12 10:00:02 09:58:01 10:00:02)" "owner 09:58:01 10:00:02"
check "one exactly an hour younger is another process too" "$(look 09:58:01 11:00:02 09:58:01 10:00:02)" "task 09:58:01 10:00:02"
check "an owner that was days old at the first look" "$(look 'Dec 30' 10:00:02 "" "")" "ok old 10:00:02"
check "and is still there" "$(look 'Dec 30' 10:00:02 old 10:00:02)" "ok old 10:00:02"
check "and whose number then went to another process" "$(look 10:09:12 10:00:02 old 10:00:02)" "owner old 10:00:02"
check "after a day ps shows a date" "$(look 'Dec 30' 'Dec 30' 09:58:01 10:00:02)" "ok 09:58:01 10:00:02"
check "without a tool call's shell only the owner counts" "$(look 09:58:01 "" 09:58:01 - "")" "ok 09:58:01 -"
check "a list without this watcher proves nothing" "$(printf 'x\n' | sutando_owner_look_in 7 20 30 09:58:01 10:00:02)" "unread 09:58:01 10:00:02"

if ! sutando_host_windows; then
  [ "$fails" -eq 0 ] || { echo "watcher-windows-task-shell: $fails FAILED"; exit 1; }
  echo "watcher-windows-task-shell: ok; the rest is skipped (not Windows)"
  exit 0
fi
. src/agent/host-posix-tools.sh

# pid, parent, image, command line
table() {
  printf '%s\t%s\t%s\t%s\n' \
    10 1 tmux.exe x \
    20 10 claude.exe x \
    30 20 bash.exe "tool shell" \
    40 30 bash.exe "msys top" \
    60 20 bash.exe "direct child" \
    70 999 bash.exe "parent gone" \
    80 70 bash.exe "grandparent gone" \
    90 5 bash.exe "under the system" \
    5 5 System x \
    100 1 codex.exe x \
    110 100 cmd.exe x \
    130 998 node.exe "a reader whose own parent has left" \
    140 130 bash.exe x \
    120 110 powershell.exe x
}

echo "the owner and the tool call's shell"
check "below a claude ancestor, two levels down" "$(table | sutando_task_shell_in 40 claude codex)" "20 30"
check "a direct child of the owner is that shell itself" "$(table | sutando_task_shell_in 60 claude codex)" "20 60"
check "a codex owner is found the same way" "$(table | sutando_task_shell_in 120 claude codex)" "100 110"
check "no named ancestor: nothing" "$(table | sutando_task_shell_in 90 claude codex)" ""
check "an unlisted process: nothing" "$(table | sutando_task_shell_in 555 claude codex)" ""

echo "whether a holder's tool call still runs"
check "every link up to the owner runs" "$(table | sutando_launcher_state_in 40 claude codex)" "alive"
check "its parent is gone" "$(table | sutando_launcher_state_in 70 claude codex)" "gone"
check "a link further up is gone" "$(table | sutando_launcher_state_in 80 claude codex)" "gone"
check "not in the table: no verdict" "$(table | sutando_launcher_state_in 555 claude codex)" "unknown"
check "a live program with no parent is not a finished call" "$(table | sutando_launcher_state_in 140 claude codex)" "unknown"
check "no owner above it: no verdict" "$(table | sutando_launcher_state_in 90 claude codex)" "unknown"

echo "the watcher is wired to both"
w=src/watch-tasks-stream.sh
grep -q 'sutando_native_owner_and_task_shell claude codex' "$w"; check "it reads its owner and tool-call shell at start" "$?" "0"
grep -q 'the tool call that started this watcher' "$w"; check "it exits when that shell is gone" "$?" "0"
grep -q 'sutando_msys_launcher_state "\$__hpid" claude codex' "$w"; check "a starter judges a holder by its tool call" "$?" "0"
grep -q 'if \[ -z "\$FORCE_RESTART" \] && \[ -z "\$__htakeover" \]; then' "$w"; check "an orphaned holder is not reported as covering the inbox" "$?" "0"
# Off Windows nothing changes: the takeover flag is only ever set under sutando_host_windows.
n="$(grep -c '__htakeover=1' "$w")"; check "the takeover flag is set in one place" "$n" "1"
grep -B40 '__htakeover=1' "$w" | grep -q 'sutando_host_windows'; check "and that place is Windows-only" "$?" "0"
grep -q 'left while this one was starting; taking the inbox' "$w"; check "a holder that leaves during the start is not reported as covering" "$?" "0"
grep -B14 '__hstate="left"' "$w" | grep -q 'sutando_host_windows'; check "and that second look is Windows-only" "$?" "0"

echo "the MSYS climb"
check "this shell has a Windows pid at the top of its MSYS tree" "$([ -n "$(sutando_msys_top_winpid)" ] && echo yes)" "yes"

if [ "$fails" -eq 0 ]; then echo "watcher-windows-task-shell: ok"; else echo "watcher-windows-task-shell: $fails FAILED"; exit 1; fi
