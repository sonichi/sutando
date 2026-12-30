#!/usr/bin/env python3
"""The policy that folds a flood of old owner notices into one summary (src/proactive_backlog.py).

  a) five old plain notices of a writer fold nothing; six fold, and only those
  b) each writer (its .by- and .to- tags) is counted on its own
  c) the plain list: timestamps and the bridge supervisors' restart notices, nothing else
  d) the summary: one item, one day, two days, more than five, no text, a marker-only first line

Run: python3 tests/proactive-backlog.test.py
"""
from __future__ import annotations

import sys
import time
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import proactive_backlog as pb  # noqa: E402

NOW = time.time()
DAY = 24 * 3600


def old(*names, age=2 * DAY):
    return [(n, NOW - age) for n in names]


def ids(n, tags="", stem="proactive-{}"):
    return [stem.format(1700000000 + i) + tags + ".txt" for i in range(n)]


class Plan(unittest.TestCase):
    def test_five_do_not_fold_and_six_do(self):
        self.assertEqual(pb.plan(old(*ids(5)), NOW), set())
        self.assertEqual(pb.plan(old(*ids(6)), NOW), set(ids(6)))

    def test_a_file_younger_than_a_day_never_folds(self):
        held = old(*ids(6), age=DAY - 60)
        self.assertEqual(pb.plan(held, NOW), set())
        self.assertEqual(pb.plan(old(*ids(6), age=DAY), NOW), set(ids(6)))

    def test_each_writer_is_counted_on_its_own(self):
        core, worker, dest = ids(6), ids(5, ".by-w1"), ids(6, ".by-w1.to-ag2space")
        self.assertEqual(pb.plan(old(*core, *worker, *dest), NOW), set(core) | set(dest))
        self.assertEqual(pb.writer(dest[0]), ".by-w1.to-ag2space")
        self.assertEqual(pb.writer(core[0]), "")
        self.assertEqual(pb.writer("not-a-proactive-name"), "")

    def test_only_the_plain_list_folds(self):
        for service in ("slack", "telegram", "discord", "gateway"):
            names = ids(6, stem=f"proactive-{service}-bridge-restarted-{{}}")
            self.assertEqual(pb.plan(old(*names), NOW), set(names), service)
        for stem in ("proactive-result-task-a-{}", "proactive-about-task-a--{}", "proactive-ask-{}-1-a",
                     "proactive-owner-notice-t-b0123456789abcdef{}", "proactive-refusal-{}", "proactive-watcher-{}",
                     "proactive-slack-bridge-restarting-repeatedly-{}", "proactive-morning-{}"):
            self.assertEqual(pb.plan(old(*ids(9, stem=stem)), NOW), set(), stem)
        self.assertEqual(pb.plan(old(*[f"proactive-{i}.txt.bak" for i in range(9)]), NOW), set())
        self.assertEqual(pb.plan(old(*[f"proactive-{i}.sending.1" for i in range(9)]), NOW), set())


class Summary(unittest.TestCase):
    def items(self, n, days=2, text="Reminder {}\n"):
        return [(f"proactive-{1700000000 + i}.txt", NOW - days * DAY - i, text.format(i)) for i in range(n)]

    def test_one_item(self):
        name, body = pb.summary(self.items(1))
        self.assertTrue(name.startswith("proactive-backlog-") and name.endswith(".txt"))
        self.assertTrue(body.startswith("1 older message from me didn't reach you on "))
        self.assertIn("Here it is:", body)
        self.assertTrue(body.endswith("I kept them all. Ask me if you want to read one.\n"))

    def test_one_day_and_two_days(self):
        items = [(n, NOW - 2 * DAY, t) for n, _, t in self.items(2)]
        _, same = pb.summary(items)
        self.assertIn(" on ", same.splitlines()[0])
        first = datetime.fromtimestamp(NOW - 2 * DAY)
        later = [(items[0][0], items[0][1], items[0][2]), (items[1][0], items[1][1] - 3 * DAY, items[1][2])]
        _, two = pb.summary(later)
        self.assertIn(" between ", two.splitlines()[0])
        self.assertIn(f"{first:%B} {first.day}", pb.summary(items)[1])

    def test_more_than_five_lists_five_and_counts_the_rest(self):
        _, body = pb.summary(self.items(7))
        self.assertEqual(body.count("\n- "), 6)
        self.assertIn("The newest 5:", body)
        self.assertIn("- and 2 earlier ones", body)
        _, six = pb.summary(self.items(6))
        self.assertIn("- and 1 earlier one\n", six)

    def test_no_text_and_a_marker_first_line(self):
        _, body = pb.summary([("proactive-1.txt", NOW - 2 * DAY, "\n\n"), ("proactive-2.txt", NOW - 2 * DAY + 1, "[dm-only]\nreal words\n")])
        self.assertIn("- (no text)", body)
        self.assertIn("- real words", body)

    def test_the_name_follows_the_set_and_keeps_the_writer(self):
        a = pb.summary([(n, NOW - 2 * DAY, "x") for n in ids(3, ".by-w1.to-ag2space")])[0]
        b = pb.summary([(n, NOW - 2 * DAY, "y") for n in reversed(ids(3, ".by-w1.to-ag2space"))])[0]
        self.assertEqual(a, b)
        self.assertTrue(a.endswith(".by-w1.to-ag2space.txt"))
        self.assertNotEqual(a, pb.summary([(n, NOW - 2 * DAY, "x") for n in ids(4, ".by-w1.to-ag2space")])[0])


if __name__ == "__main__":
    unittest.main()
