#!/usr/bin/env python3
"""The watcher's launch_fswatch never waits for fswatch to open the event pipe.

Opening a FIFO for reading waits for a writer. The watcher used to wait there for fswatch, so an fswatch that
died before its own open left the watcher stuck. Here fswatch never starts at all, which is that case for certain.

Run: python3 tests/watch-tasks-stream-fswatch-never-opens-pipe.test.py
"""
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TEXT = (REPO / "src" / "watch-tasks-stream.sh").read_text()
LAUNCH = re.search(r"^launch_fswatch\(\) \{\n.*?^\}\n", TEXT, re.M | re.S).group(0)
# With extdebug, a DEBUG trap that fails skips the command it precedes.
SKIP_FSWATCH = """
sleep 0 & wait $!
skip() { case "$1" in 'fswatch -l'*) echo skipped; return 1 ;; esac; }
shopt -s extdebug; set -T; trap 'skip "$BASH_COMMAND"' DEBUG
"""


class LaunchFswatch(unittest.TestCase):
    def launch(self, before, after=""):
        with tempfile.TemporaryDirectory() as td:
            script = (f'WATCH_RUNTIME_DIR="{td}"; fswatch_paths=("{td}"); FSWATCH_READER_OPEN=""\n'
                      f'mkfifo "{td}/events"\n{LAUNCH}{before}\nlaunch_fswatch; echo "rc=$?"\n{after}\n')
            r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=20)
            self.assertEqual(r.stderr, "")
            return r.stdout.splitlines()

    def test_an_fswatch_that_never_opens_the_pipe_is_reported_not_waited_for(self):
        self.assertEqual(self.launch(SKIP_FSWATCH), ["skipped", "rc=1"])

    def test_events_arrive_and_its_end_reads_as_eof_across_a_relaunch(self):
        fake = 'fswatch() { echo "event $n"; sleep 1; }\nn=1\n'
        drain = "while IFS= read -r line <&3; do echo \"$line\"; done; echo eof"
        self.assertEqual(self.launch(fake, f"{drain}\nn=2; launch_fswatch; echo \"rc=$?\"\n{drain}"),
                         ["rc=0", "event 1", "eof", "rc=0", "event 2", "eof"])

    def test_fswatch_holds_no_read_end_so_it_ends_with_the_watcher(self):
        # A write with no reader left must fail; fd 3 or a read-write fd kept open in fswatch would hide that.
        fake = "fswatch() { { : <&3; } 2>/dev/null && echo 'has fd 3'; { : <&4; } 2>/dev/null && echo 'has fd 4'; sleep 1; }\n"
        drain = "while IFS= read -r line <&3; do echo \"$line\"; done"
        self.assertEqual(self.launch(fake, f"{drain}\nlaunch_fswatch; echo \"rc=$?\"\n{drain}"), ["rc=0", "rc=0"])


if __name__ == "__main__":
    unittest.main()
