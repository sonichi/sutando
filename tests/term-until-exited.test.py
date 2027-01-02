#!/usr/bin/env python3
"""A test's stop of a TERM-trapping child must survive one dropped TERM, and still have a limit."""
import os
import signal
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.process_group import group_members, popen_bound, term_until_exited  # noqa: E402

# Exits on TERM number argv[1]; the ones before it are dropped.
CHILD = """
import signal, sys, time
seen = []
def on_term(*_):
    seen.append(1)
    if len(seen) >= int(sys.argv[1]):
        sys.exit(0)
signal.signal(signal.SIGTERM, on_term)
print("ready", flush=True)
while True:
    time.sleep(0.05)
"""


@unittest.skipIf(os.name == "nt", "POSIX signals")
class TermUntilExited(unittest.TestCase):
    def child(self, exits_on: int) -> subprocess.Popen:
        p = popen_bound([sys.executable, "-c", CHILD, str(exits_on)], stdout=subprocess.PIPE)
        self.addCleanup(p.stdout.close)
        self.assertEqual(p.stdout.readline().strip(), b"ready")
        return p

    def test_a_dropped_first_term_is_asked_again(self):
        self.assertEqual(term_until_exited(self.child(2), wait_s=10, every=0.5), 0)

    def test_a_child_that_never_exits_fails_at_the_limit_and_is_killed(self):
        p = self.child(10 ** 6)
        with self.assertRaises(subprocess.TimeoutExpired):
            term_until_exited(p, wait_s=1, every=0.25)
        self.assertEqual((p.returncode, group_members(p.pid)), (-signal.SIGKILL, []))


if __name__ == "__main__":
    unittest.main()
