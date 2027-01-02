#!/usr/bin/env python3
"""The Codex notifier on Windows asks its questions one by one or in one go, with the same result."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.windows_delivery import TASK, TMUX, DeliverySuite  # noqa: E402
from _helpers.windows_queue import URGENT, Queue  # noqa: E402


@unittest.skipUnless(TMUX, "needs a real tmux")
class Batched(unittest.TestCase):
    runtime, worker, batch = Queue.runtime, False, True
    start, tmux, wait_ready, sign_in = Queue.start, Queue.tmux, Queue.wait_ready, Queue.sign_in
    deliver, got, begin, sent = Queue.deliver, Queue.got, Queue.begin, Queue.sent

    def test_both_ways_to_take_up_an_announcement_do_the_same(self):
        cases = {
            "new": "", "answered": f"answered {TASK}", "gone": 'rm "$TASKS_DIR/%s"' % TASK,
            "held": f'mkdir -p "$DELIVERIES_DIR/w"; touch "$DELIVERIES_DIR/w/{TASK[:-4]}.claimed"',
        }
        for name, step in cases.items():
            said = []
            for self.batch in (False, True):
                self.begin()
                self.deliver("refuse", f"put {TASK} normal", "turn", 'rm "$queue_dir"/*', step, "allow",
                             f"enqueue_announced_task {TASK}", 'echo "queued: $(ls "$queue_dir")" >&2')
                said.append((self.sent(), self.said.split("queued: ")[1]))
            with self.subTest(name):
                self.assertEqual(said[0], said[1])
                self.assertEqual(said[1], (["taken out"] if name == "answered" else ["in the box"],
                                           f"{TASK}\n" if name in ("new", "gone") else "\n"))

    def test_a_sentence_about_earlier_work_that_changes_does_not_hold_the_line(self):
        self.begin()
        source = self.notifier.read_text()
        at = 'prepare_workstream_context() {\n'
        self.assertEqual(source.count(at), 1)
        self.notifier.write_text(source.replace(at, at + '  workstream_context_file=""; [ -z "${EARLIER:-}" ] || '
            '{ workstream_context_file="$(mktemp "$TMPDIR/earlier.XXXXXX")"; echo x > "$workstream_context_file"; }; return 0\n'))
        for before, after in (("EARLIER=1", "EARLIER="), ("EARLIER=", "EARLIER=1")):
            with self.subTest(before=before):
                (self.top / "got").unlink(missing_ok=True)
                for name in (TASK, URGENT):
                    (self.ws / "results" / name).unlink(missing_ok=True)
                self.deliver("refuse", before, f"put {TASK} normal", "turn", after, "allow", "turn", f"answered {TASK}", "turn")
                self.assertEqual(self.sent(), [TASK], self.said)


def load_tests(loader, tests, pattern):
    return DeliverySuite(loader.loadTestsFromTestCase(Batched))


if __name__ == "__main__":
    unittest.main()
