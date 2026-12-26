#!/usr/bin/env python3
"""A task the watcher announces is not lost when the notifier's read times out in the middle of the line.

Both notifiers' own loops with `src/read-event.sh`, in every bash found here. The writer waits until the
notifier's time has run out, which stands for the moment a whole line arrives just as it does.

Run: python3 tests/announcement-cut-by-the-timeout.test.py
"""
from __future__ import annotations

import itertools
import re
import shutil
import subprocess
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SHARED = REPO / "src" / "read-event.sh"
NOTIFIERS = {name: REPO / "src" / "agent" / name / "cli" / "task-notifier.sh" for name in ("claude", "codex")}


def _bashes() -> "dict[int, str]":
    """One bash of each major version found here: macOS brings 3.2, everybody else 5."""
    found: "dict[int, str]" = {}
    for path in ("/bin/bash", shutil.which("bash"), "/opt/homebrew/bin/bash", "/usr/local/bin/bash"):
        if path and Path(path).exists():
            major = subprocess.run([path, "-c", "echo ${BASH_VERSINFO[0]}"], capture_output=True, text=True).stdout
            found.setdefault(int(major), path)
    return found


# What the watcher writes, and what must be queued then. `time_out` waits until the notifier's time has run out once more.
CASES = {
    "before a line": ("time_out; printf 'TASK_FILE: task-1.txt\\n'", ["task-1.txt"]),
    "in the middle": ("printf 'TASK_FILE: ta'; time_out; printf 'sk-1.txt\\nTASK_FILE: task-2.txt\\n'", ["task-1.txt", "task-2.txt"]),
    "at its end": ("printf 'TASK_FILE: task-1.txt'; time_out; printf '\\nTASK_FILE: task-2.txt\\n'", ["task-1.txt", "task-2.txt"]),
    "two lines at once": ("time_out; printf 'TASK_FILE: task-1.txt\\nTASK_FILE: task-2.txt\\n'", ["task-1.txt", "task-2.txt"]),
    "the watcher ends in the middle": ("printf 'TASK_FILE: task-1.txt\\nTASK_FILE: ta'; time_out", ["task-1.txt"]),
}
# bash 3.2 does not hand over what it has read, so there these two lose the first task, as before.
CUT = ("in the middle", "at its end")


class Cut(unittest.TestCase):
    def queued(self, bash, loop, writes):
        """The names one notifier's own loop queues, with everything around the loop left out."""
        script = (f'set -euo pipefail\n. "{SHARED}"\nRETRY_POLL_SEC=1 event_dir=$(mktemp -d)\n'
                  'queue_retry_interval() { echo 1; }; process_announced_queue() { :; }; log_notifier() { :; }\n'
                  'queue_lost_announcements() { echo >> "$event_dir/outs"; }; : > "$event_dir/outs"\n'
                  'time_out() { local n; n=$(wc -l < "$event_dir/outs"); while [ "$(wc -l < "$event_dir/outs")" -le "$n" ]; do sleep 0.05; done; }\n'
                  'enqueue_announced_task() { echo "$1"; }\n'
                  f'mkfifo "$event_dir/events"; ({writes}; sleep 0.3) > "$event_dir/events" &\nwatcher_pid=$!\n{loop}\n')
        done = subprocess.run([bash, "-c", script], capture_output=True, text=True, timeout=120)
        self.assertEqual(done.stderr, "")
        return done.stdout.split()

    def test_every_case_in_every_bash_for_both_notifiers(self):
        for name, path in NOTIFIERS.items():
            loop = re.search(r"^while :; do\n(?:(?!^done).*\n)*?.*read_event.*\n(?:(?!^done).*\n)*^done < \"\$event_dir/events\"$",
                             path.read_text(), re.M)
            self.assertIsNotNone(loop, f"the loop of the {name} notifier that reads the announcements")
            for (major, bash), (case, (writes, want)) in itertools.product(_bashes().items(), CASES.items()):
                with self.subTest(notifier=name, bash=major, time_runs_out=case):
                    self.assertEqual(self.queued(bash, loop.group(0), writes), want[1:] if major < 4 and case in CUT else want)


if __name__ == "__main__":
    unittest.main(verbosity=2)
