#!/usr/bin/env python3
"""A line is not lost when the read times out in the middle of it: what the watcher announces to a notifier, and what
fswatch tells the watcher.

Both notifiers' own loops, and the watcher's two, with `src/read-event.sh`, in every bash found here. The writer waits until the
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


class CutOnItsWayFromFswatch(unittest.TestCase):
    """The watcher's own two loops, cut out of src/watch-tasks-stream.sh; `>` stands for a path it handles."""
    WATCHER = (REPO / "src" / "watch-tasks-stream.sh").read_text()
    AROUND = (f'set -u\n. "{SHARED}"\ndir=$(mktemp -d); : > "$dir/outs"; WATCH_RUNTIME_DIR="$dir" CATCHUP_NEXT=1000 CATCHUP_INTERVAL=1000\n'
              'retry_held_tasks_if_due() { echo >> "$dir/outs"; }; held_read_timeout() { echo 1; }; proc_is_zombie() { return 1; }\n'
              'time_out() { local n; n=$(wc -l < "$dir/outs"); while [ "$(wc -l < "$dir/outs")" -le "$n" ]; do sleep 0.05; done; }\n'
              'handle_event() { echo "$1"; }; mkfifo "$dir/events"\n')

    def ran(self, bash, script):
        done = subprocess.run([bash, "-c", self.AROUND + script], capture_output=True, text=True, timeout=120)
        self.assertEqual(done.stderr, "")
        return done.stdout.split()

    def test_the_main_loop(self):
        loop = re.search(r"^while :; do\n  # A due deadline.*?^done$", self.WATCHER, re.M | re.S)
        self.assertIsNotNone(loop)
        cases = {
            "in the middle": ("printf '/in/ta'; time_out; printf 'sk-1.txt\\n/in/task-2.txt\\n'", ["/in/task-1.txt", "/in/task-2.txt"]),
            "at its end": ("printf '/in/task-1.txt'; time_out; printf '\\n/in/task-2.txt\\n'", ["/in/task-1.txt", "/in/task-2.txt"]),
            "between two lines": ("printf '/in/task-1.txt\\n'; time_out; printf '/in/task-2.txt\\n'", ["/in/task-1.txt", "/in/task-2.txt"]),
        }
        for (major, bash), (case, (writes, want)) in itertools.product(_bashes().items(), cases.items()):
            with self.subTest(bash=major, time_runs_out=case):
                got = self.ran(bash, 'restart_fswatch() { return 1; }\n'
                                     f'({writes}; sleep 0.3) > "$dir/events" & FSWATCH_PID=$!; exec 3< "$dir/events"\n{loop.group(0)}\n')
                old = {"in the middle": ["sk-1.txt", "/in/task-2.txt"], "at its end": ["/in/task-2.txt"]}      # 3.2 drops the start
                self.assertEqual(got, old.get(case, want) if major < 4 else want)

    def test_what_a_dead_fswatch_left_of_a_line_is_not_put_before_the_next_ones(self):
        loop = re.search(r"^while :; do\n  # A due deadline.*?^done$", self.WATCHER, re.M | re.S).group(0)
        for major, bash in _bashes().items():
            with self.subTest(bash=major):
                got = self.ran(bash, 'restart_fswatch() { [ -z "${again:-}" ] || return 1; again=1\n'
                                     '  (printf "/in/task-2.txt\\n"; sleep 0.3) > "$dir/events" & FSWATCH_PID=$!; exec 3< "$dir/events"; }\n'
                                     f'(printf "/in/ta"; time_out) > "$dir/events" & FSWATCH_PID=$!; exec 3< "$dir/events"\n{loop}\n')
                self.assertEqual(got, ["/in/task-2.txt"])

    def test_while_it_waits_for_its_own_probe(self):
        loop = re.search(r'^  while \[ "\$\(date \+%s\)" -lt "\$READY_DEADLINE" \]; do\n.*?^  done$', self.WATCHER, re.M | re.S)
        self.assertIsNotNone(loop)
        for major, bash in _bashes().items():
            with self.subTest(bash=major):
                # Each time-out writes a fresh probe file, so those tell the writer that time has run out.
                got = self.ran(bash, 'TASKS_DIR="$dir/in"; mkdir "$TASKS_DIR"; READY_DEADLINE=$(( $(date +%s) + 20 )) probe_n=0 ready=0 PRE_READY_EVENTS=""\n'
                                     '(printf "/in/ta"; until ls "$TASKS_DIR"/.ready-* >/dev/null 2>&1; do sleep 0.05; done\n'
                                     ' printf "sk-1.txt\\n/in/task-2.txt\\n/in/.ready-$$-1\\n"; sleep 0.3) > "$dir/events" & FSWATCH_PID=$!; exec 3< "$dir/events"\n'
                                     f'{loop.group(0)}\nprintf "%s" "$PRE_READY_EVENTS"; echo "ready=$ready"\n')
                self.assertEqual(got, (["/in/task-1.txt"] if major >= 4 else ["sk-1.txt"]) + ["/in/task-2.txt", "ready=1"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
