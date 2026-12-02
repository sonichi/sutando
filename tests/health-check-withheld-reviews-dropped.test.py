#!/usr/bin/env python3
"""The withheld-reviews-dropped probe lists every review no private room took, from its own record,
by task id and never with its content; a review delivered later, or never dropped, is not listed.

Run: python3 tests/health-check-withheld-reviews-dropped.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import importlib.util
import json
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from policy.egress import result as guard  # noqa: E402


def _load_health_check():
    spec = importlib.util.spec_from_file_location(
        "health_check_withheld_dropped_test", REPO / "src" / "health-check.py")
    hc = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(hc)
    except SystemExit:
        pass
    return hc


class WithheldReviewsDropped(unittest.TestCase):
    def setUp(self):
        self.hc = _load_health_check()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = Path(self.tmp.name)
        self.state = self.ws / "state"

    def _review(self, task_id: str, body: str = "the secret body") -> Path:
        verdict = guard.TeamResultVerdict(guard.VERDICT_LEAK, guard.TEAM_LEAK_RESULT, "control marker")
        guard.materialize_withheld_verdict(verdict, body, self.state, task_id, now=1_800_000_000)
        return guard.withheld_review_artifact(self.state, task_id, body)

    def test_none_is_ok(self):
        self.assertEqual(self.hc.check_withheld_reviews_dropped(self.ws)["status"], "ok")
        self._review("task-pending")
        self.assertEqual(self.hc.check_withheld_reviews_dropped(self.ws)["status"], "ok")

    def test_a_dropped_review_is_named_once_without_its_content(self):
        path = self._review("task-dropped")
        self.assertTrue(guard.mark_review_dropped(path, "both rooms refused", now=1_800_000_100))
        self.assertFalse(guard.mark_review_dropped(path, "both rooms refused"), "marked only once")
        r = self.hc.check_withheld_reviews_dropped(self.ws)
        self.assertEqual(r["status"], "warn")
        self.assertIn("task task-dropped", r["detail"])
        self.assertIn("both rooms refused", r["detail"])
        self.assertNotIn("secret", r["detail"])
        self.assertEqual(json.loads(path.read_text())["withheld_body"], "the secret body", "the record keeps it")

    def test_a_review_delivered_after_its_drop_is_not_listed(self):
        path = self._review("task-later")
        guard.mark_review_dropped(path, "refused")
        record = json.loads(path.read_text())
        moved = {**record, "status": "awaiting_owner"}
        self.assertTrue(guard.update_record(path, moved, expect=guard.record_version(record)))
        self.assertEqual(self.hc.check_withheld_reviews_dropped(self.ws)["status"], "ok")
        self.assertFalse(guard.mark_review_dropped(path, "refused"), "a delivered review is never marked")

    def test_an_unreadable_record_is_skipped_and_many_are_bounded(self):
        for n in range(6):
            guard.mark_review_dropped(self._review(f"task-{n}", f"body {n}"), f"why {n}")
        (self.state / guard.WITHHELD_RESULT_DIR / "wr_ffffffffffffffff.json").write_text("{")
        with self.assertRaises(ValueError):
            guard.mark_review_dropped(self.state / guard.WITHHELD_RESULT_DIR / "wr_ffffffffffffffff.json", "x")
        r = self.hc.check_withheld_reviews_dropped(self.ws)
        self.assertEqual(r["status"], "warn")
        self.assertTrue(r["detail"].startswith("6 withheld"))
        self.assertIn("(+2 more)", r["detail"])

    def test_a_mark_that_cannot_be_written_is_told_apart_from_nothing_to_mark(self):
        path = self._review("task-refused")
        with unittest.mock.patch.object(guard, "update_record", return_value=False):
            self.assertIsNone(guard.mark_review_dropped(path, "why"), "a refused write is not 'nothing to mark'")
        moved = {**json.loads(path.read_text()), "status": "awaiting_owner"}

        def another_writer(p, record, **_kw):
            p.write_text(json.dumps(moved))
            return False

        with unittest.mock.patch.object(guard, "update_record", side_effect=another_writer):
            self.assertFalse(guard.mark_review_dropped(path, "why"), "moved on meanwhile: nothing to mark")
        odd = self.state / guard.WITHHELD_RESULT_DIR / "wr_eeeeeeeeeeeeeeee.json"
        odd.write_text("[]")
        with self.assertRaises(ValueError):
            guard.mark_review_dropped(odd, "why")

    def test_a_directory_that_cannot_be_read_warns(self):
        with unittest.mock.patch.object(guard, "entries", side_effect=OSError("no access")):
            r = self.hc.check_withheld_reviews_dropped(self.ws)
        self.assertEqual(r["status"], "warn")
        self.assertIn("cannot read", r["detail"])

    def test_the_notice_names_the_task_and_reason_only(self):
        text = guard.dropped_review_notice("task-x", "both rooms\nrefused")
        self.assertIn("task task-x", text)
        self.assertIn("both rooms refused", text)
        self.assertNotIn("\n", text)

    def test_registered(self):
        src = (REPO / "src" / "health-check.py").read_text()
        self.assertIn("checks.append(check_withheld_reviews_dropped())", src)


if __name__ == "__main__":
    unittest.main()
