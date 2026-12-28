#!/usr/bin/env python3
"""A choice card's deadline: `expires_at` is optional on the builder and a whole second on the wire."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from hitl import cards  # noqa: E402
from hitl.manager import HitlManager, HitlStore  # noqa: E402

ACTIONS = [("yes", "Yes"), ("no", "No")]


def ask(**kw):
    return cards.choice_request("Move the sessions?", ACTIONS, "guard-1", {}, runtime="claude", **kw)


class BuilderDeadline(unittest.TestCase):
    def test_no_deadline_unless_the_producer_names_one(self):
        req = ask()
        self.assertIsNone(req.expires_at)
        self.assertNotIn("expires_at", req.to_wire())

    def test_a_deadline_is_a_whole_second_on_the_wire_and_never_earlier_than_asked(self):
        for given, wire in ((1_800_000_000, 1_800_000_000), (1_800_000_000.0, 1_800_000_000),
                            (1_800_000_000.25, 1_800_000_001)):
            with self.subTest(given=given):
                got = ask(expires_at=given).to_wire()["expires_at"]
                self.assertEqual((got, type(got)), (wire, int))

    def test_a_deadline_that_is_no_time_is_refused(self):
        for bad in (float("nan"), float("inf")):
            with self.subTest(bad=bad), self.assertRaises((ValueError, OverflowError)):
                ask(expires_at=bad)

    def test_create_choice_stores_the_deadline(self):
        with tempfile.TemporaryDirectory() as td:
            manager = HitlManager(HitlStore(Path(td) / "requirements"))
            made = cards.create_choice("Move the sessions?", ACTIONS, "guard-1", {}, runtime="claude",
                                       manager=manager, expires_at=1_800_000_000.5)
            self.assertEqual(manager.get(made.id).expires_at, 1_800_000_001.0)


if __name__ == "__main__":
    unittest.main()
