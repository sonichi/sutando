#!/usr/bin/env python3
"""The watcher's launch_fswatch never waits for fswatch to open the event pipe.

Opening a FIFO for reading waits for a writer. The watcher used to wait there for fswatch, so an fswatch that
died before its own open left the watcher stuck. Here fswatch never starts at all, which is that case for certain.

Run: python3 tests/watch-tasks-stream-fswatch-never-opens-pipe.test.py
"""
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
if sys.platform == "win32":  # a bare `bash` there can be the WSL launcher
    from host_bash import bash_exe  # noqa: E402
else:
    def bash_exe():
        return "bash"
BASH = os.environ.get("SUTANDO_TEST_BASH") or bash_exe()
TEXT = (REPO / "src" / "watch-tasks-stream.sh").read_text(encoding="utf-8")
LAUNCH = re.search(r"^open_event_reader\(\) \{.*?\}\nlaunch_fswatch\(\) \{\n.*?^\}\n", TEXT, re.M | re.S).group(0)
# With extdebug, a DEBUG trap that fails skips the command it precedes.
SKIP_FSWATCH = """
sleep 0 & wait $!; exec 8>&1
skip() { case "$1" in 'fswatch -l'*) echo skipped >&8; return 1 ;; esac; }
shopt -s extdebug; set -T; trap 'skip "$BASH_COMMAND"' DEBUG
"""
# Git for Windows 2.24: the reader's open is refused while the same process holds a read-write one.
REFUSED = "open_event_reader() { tries=$((tries + 1)); echo busy >&2; return 1; }\n"
# The stand-in runs until its launch has been looked at, however slow the computer is (30 s at most).
LAUNCHING = """
stay() { local i; for ((i = 0; i < 300; i++)); do [ -e "$WATCH_RUNTIME_DIR/looked" ] && return; sleep 0.1; done; }
launched() { rm -f "$WATCH_RUNTIME_DIR/looked"; launch_fswatch; echo "rc=$?"; : > "$WATCH_RUNTIME_DIR/looked"; }
"""


class LaunchFswatch(unittest.TestCase):
    def launch(self, before, after=""):
        with tempfile.TemporaryDirectory() as folder:
            td = Path(folder).as_posix()
            script = (f'WATCH_RUNTIME_DIR="{td}"; fswatch_paths=("{td}"); FSWATCH_READER_OPEN=""\n'
                      f'mkfifo "{td}/events"\n{LAUNCH}{LAUNCHING}{before}\nlaunched\n{after}\n')
            r = subprocess.run([BASH, "-c", script], capture_output=True, text=True, timeout=90)
            self.assertEqual(r.stderr, "")
            return r.stdout.splitlines()

    def test_an_fswatch_that_never_opens_the_pipe_is_reported_not_waited_for(self):
        self.assertEqual(self.launch(SKIP_FSWATCH), ["skipped", "rc=1"])

    def test_events_arrive_and_its_end_reads_as_eof_across_a_relaunch(self):
        fake = 'fswatch() { echo "event $n"; stay; }\nn=1\n'
        drain = "while IFS= read -r line <&3; do echo \"$line\"; done; echo eof"
        self.assertEqual(self.launch(fake, f"{drain}\nn=2; launched\n{drain}"),
                         ["rc=0", "event 1", "eof", "rc=0", "event 2", "eof"])

    def test_a_refused_second_open_still_gets_events_eof_and_a_relaunch(self):
        fake = REFUSED + 'fswatch() { echo "event $n"; stay; }\nn=1\n'
        drain = "while IFS= read -r line <&3; do echo \"$line\"; done; echo eof"
        self.assertEqual(self.launch(fake, f"{drain}\nn=2; launched\n{drain}\necho \"tries=$tries\""),
                         ["rc=0", "event 1", "eof", "rc=0", "event 2", "eof", "tries=1"])

    def test_after_a_refused_open_an_fswatch_that_never_starts_is_reported_too(self):
        fake = REFUSED + "fswatch() { return 7; }\n"
        self.assertEqual(self.launch(fake, "IFS= read -r line <&3 || echo eof"), ["rc=1", "eof"])

    def test_fswatch_holds_no_read_end_so_it_ends_with_the_watcher(self):
        # A write with no reader left must fail; fd 3 or a read-write fd kept open in fswatch would hide that.
        fake = "fswatch() { { : <&3; } 2>/dev/null && echo 'has fd 3'; { : <&4; } 2>/dev/null && echo 'has fd 4'; stay; }\n"
        drain = "while IFS= read -r line <&3; do echo \"$line\"; done"
        for before in ("", REFUSED):
            self.assertEqual(self.launch(before + fake, f"{drain}\nlaunched\n{drain}"), ["rc=0", "rc=0"])


if __name__ == "__main__":
    unittest.main()
