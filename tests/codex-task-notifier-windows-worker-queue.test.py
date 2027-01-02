#!/usr/bin/env python3
"""A worker's Codex notifier on Windows: an unsent line goes before every other task, or out of the box."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.windows_delivery import TASK, TMUX, DeliverySuite  # noqa: E402
from _helpers.windows_queue import Queue  # noqa: E402


@unittest.skipUnless(TMUX, "needs a real tmux")
class Worker(Queue, unittest.TestCase):
    worker = True

    def test_a_sent_task_whose_file_is_away_for_a_while_is_not_sent_twice(self):
        self.begin()
        (self.top / "writer.py").write_text("import sys\nsys.exit('abandon' in sys.argv)\n")
        file = f"{self.ws}/tasks/{TASK}"
        self.deliver(f"put {TASK} normal", "turn", f'mv "{file}" "{file}.away"', "turn", f'mv "{file}.away" "{file}"', "turn")
        self.assertIn("could not withdraw its worker hold", self.said)
        self.assertEqual(self.sent(), [TASK], self.said)
        self.assertTrue(self.marker.exists())

    def test_a_finished_task_keeps_no_marker_when_the_pool_cannot_be_told(self):
        self.begin()
        (self.top / "writer.py").write_text("import sys\nsys.exit('done' in sys.argv)\n")
        self.deliver(f"put {TASK} normal", "turn", f'[ -f "$INFLIGHT_DIR/{TASK}" ] && echo sent >&2',
                     f"answered {TASK}", f"mark_worker_stage {TASK} done")
        self.assertIn("sent\n", self.said)
        self.assertIn("could not record done", self.said)
        self.assertFalse(self.marker.exists(), self.said)


def load_tests(loader, tests, pattern):
    return DeliverySuite(loader.loadTestsFromTestCase(Worker))


if __name__ == "__main__":
    unittest.main()
