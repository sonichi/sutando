#!/usr/bin/env python3
"""A task the watcher announces is not lost when the notifier's read times out in the middle of the line.

`src/read-event.sh` alone, and both notifiers' own loops with it. A writer here pauses inside the line for longer than the
time limit, which stands for the moment a whole line arrives just as the time runs out.

Run: python3 tests/announcement-cut-by-the-timeout.test.py
"""
from __future__ import annotations

import re
import shutil
import subprocess
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SHARED = REPO / "src" / "read-event.sh"
NOTIFIERS = {name: REPO / "src" / "agent" / name / "cli" / "task-notifier.sh" for name in ("claude", "codex")}


def _bash() -> "str | None":
    """One that hands over the part it has read; macOS's own is 3.2 and does not."""
    for path in ("/bin/bash", shutil.which("bash"), "/opt/homebrew/bin/bash", "/usr/local/bin/bash"):
        if path and Path(path).exists() and int(subprocess.run(
                [path, "-c", "echo ${BASH_VERSINFO[0]}"], capture_output=True, text=True).stdout) >= 4:
            return path
    return None


BASH = _bash()
WRITER = "(printf 'TASK_FILE: ta'; sleep 1.6; printf 'sk-1.txt\\nTASK_FILE: task-2.txt\\n'; sleep 1.4)"


def _run(script: str) -> "list[str]":
    done = subprocess.run([BASH, "-c", script], capture_output=True, text=True, timeout=120)
    return done.stdout.split("\n")[:-1]


@unittest.skipIf(BASH is None, "no bash 4 or newer here")
class Cut(unittest.TestCase):
    def test_the_shared_read_puts_the_line_together(self):
        said = _run(f'set -euo pipefail\n. "{SHARED}"\n{WRITER} | while :; do rc=0; read_event 1 || rc=$?\n'
                    'echo "$([ "$rc" -eq 0 ] && echo line || { [ "$rc" -gt 128 ] && echo time || echo end; }):$event"\n'
                    '[ "$rc" -eq 0 ] || [ "$rc" -gt 128 ] || break; done')
        self.assertEqual([s for s in said if s != "time:"], ["line:TASK_FILE: task-1.txt", "line:TASK_FILE: task-2.txt", "end:"])
        self.assertIn("time:", said, "the time ran out in the middle of the line, and nothing was handed over then")

    def test_both_notifiers_queue_the_whole_name(self):
        for name, path in NOTIFIERS.items():
            with self.subTest(name):
                loop = re.search(r"^while :; do\n(?:(?!^done).*\n)*?.*read_event.*\n(?:(?!^done).*\n)*^done < \"\$event_dir/events\"$",
                                 path.read_text(), re.M)
                self.assertIsNotNone(loop, "the loop that reads the announcements")
                said = _run(f'set -euo pipefail\n. "{SHARED}"\nRETRY_POLL_SEC=1 watcher_pid=$$ event_dir=$(mktemp -d)\n'
                            'queue_retry_interval() { echo 1; }; process_announced_queue() { :; }; log_notifier() { echo "log:$*"; }\n'
                            'enqueue_announced_task() { echo "queued:$1"; [ "$1" != task-2.txt ] || exit 0; }\n'
                            f'mkfifo "$event_dir/events"; {WRITER} > "$event_dir/events" &\n' + loop.group(0))
                self.assertEqual(said, ["queued:task-1.txt", "queued:task-2.txt"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
