#!/usr/bin/env python3
"""A probe never appended to `checks` passes every test in this file and
still reports nothing on a real run — hence the registration test."""

from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

# Before anything reads the environment: no outer credential selector survives.
isolate_os_environ()

import importlib.util
import inspect
import json
import os
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

spec = importlib.util.spec_from_file_location(
    "health_check", REPO / "src" / "health-check.py"
)
hc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hc)

TWO_HOURS = 7200

# The literal claim the bridges produce: with_suffix REPLACES .txt, so the
# claimed name carries no .txt and no pid. Hand-writing it invents a shape.
CLAIMED = Path("proactive-1786480017.txt").with_suffix(".sending").name


class StaleProactiveBacklogTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name)
        (self.ws / "results").mkdir()
        self._saved = hc.WORKSPACE_DIR
        hc.WORKSPACE_DIR = self.ws

    def tearDown(self) -> None:
        hc.WORKSPACE_DIR = self._saved
        self._tmp.cleanup()

    def _write(self, rel: str, age_sec: int = 0) -> Path:
        path = self.ws / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("body")
        if age_sec:
            stamp = time.time() - age_sec
            os.utime(path, (stamp, stamp))
        return path

    # --- positive -------------------------------------------------------

    def test_stale_proactive_body_is_reported(self) -> None:
        self._write("results/proactive-1786480017.txt", TWO_HOURS)
        verdict = hc.check_stale_proactive_backlog()
        self.assertEqual(verdict["status"], "warn")
        self.assertIn("proactive-1786480017.txt", verdict["detail"])

    def test_an_abandoned_claim_is_reported(self) -> None:
        # The shape a *.txt glob cannot see: a consumer took it and died. Not
        # in results/undelivered/, and restored only at the next restart.
        self._write(f"results/{CLAIMED}", TWO_HOURS * 3)
        verdict = hc.check_stale_proactive_backlog()
        self.assertEqual(verdict["status"], "warn")
        self.assertIn(CLAIMED, verdict["detail"])
        self.assertIn("abandoned mid-send", verdict["detail"])

    def test_both_shapes_are_reported_together(self) -> None:
        self._write("results/proactive-unclaimed.txt", TWO_HOURS)
        self._write(f"results/{CLAIMED}", TWO_HOURS * 3)
        detail = hc.check_stale_proactive_backlog()["detail"]
        self.assertIn("proactive-unclaimed.txt", detail)
        self.assertIn(CLAIMED, detail)

    def test_detail_carries_the_remedy_not_only_the_consequence(self) -> None:
        # Nothing auto-clears either shape, so a warn without the remedy is one
        # the reader eventually filters out.
        self._write("results/proactive-unclaimed.txt", TWO_HOURS)
        self._write(f"results/{CLAIMED}", TWO_HOURS * 3)
        detail = hc.check_stale_proactive_backlog()["detail"]
        self.assertIn("deliver or remove them", detail)
        self.assertIn("restart a consumer", detail)

    def test_detail_names_the_count_and_the_oldest(self) -> None:
        self._write("results/proactive-new.txt", TWO_HOURS)
        self._write("results/proactive-old.txt", TWO_HOURS * 12)
        verdict = hc.check_stale_proactive_backlog()
        self.assertIn("2 proactive", verdict["detail"])
        # The oldest is the one that tells the reader how long this has run.
        self.assertIn("proactive-old.txt", verdict["detail"])
        self.assertIn("24h", verdict["detail"])

    # --- negative -------------------------------------------------------

    def test_a_body_whose_time_is_over_is_left_alone_on_purpose(self) -> None:
        self._write("results/proactive-expires-at-1700000000-x.to-ag2space.txt", TWO_HOURS)
        self.assertEqual(hc.check_stale_proactive_backlog()["status"], "ok")
        self._write("results/proactive-until-2026-review.txt", TWO_HOURS)
        self.assertIn("proactive-until-2026-review.txt", hc.check_stale_proactive_backlog()["detail"])

    def test_fresh_body_is_not_reported(self) -> None:
        # Between the write and the consumer's claim the file legitimately sits.
        self._write("results/proactive-fresh.txt")
        self.assertEqual(hc.check_stale_proactive_backlog()["status"], "ok")

    def test_a_fresh_claim_is_a_consumer_mid_send(self) -> None:
        # Seconds old: something is delivering it right now.
        self._write(f"results/{CLAIMED}")
        self.assertEqual(hc.check_stale_proactive_backlog()["status"], "ok")

    def test_a_claim_inside_its_grace_is_not_reported(self) -> None:
        # The startup sweep restores a claim, so its grace is longer: an age
        # that warns for a *.txt must stay quiet for a claim.
        self._write(f"results/{CLAIMED}", TWO_HOURS - 60)
        self.assertEqual(hc.check_stale_proactive_backlog()["status"], "ok")

    def test_an_unknown_suffix_is_not_guessed_at(self) -> None:
        # Neither side of the protocol writes this; reporting it would invent
        # a state, and the glob is now wide enough to see it.
        self._write("results/proactive-notes.md", TWO_HOURS * 12)
        self.assertEqual(hc.check_stale_proactive_backlog()["status"], "ok")

    def test_task_results_are_left_to_their_own_probe(self) -> None:
        self._write("results/task-123.txt", TWO_HOURS)
        self.assertEqual(hc.check_stale_proactive_backlog()["status"], "ok")

    def test_quarantined_body_is_left_to_its_own_probe(self) -> None:
        # results/undelivered/ is check_proactive_quarantine's territory: a
        # consumer already took this one. Counting it here double-reports it.
        self._write("results/undelivered/proactive-rejected.txt", TWO_HOURS)
        self.assertEqual(hc.check_stale_proactive_backlog()["status"], "ok")

    def test_a_directory_named_like_a_body_is_not_reported(self) -> None:
        # stat() succeeds on a directory, so without the is_file guard this is
        # reported as a body — an age, a name, and nothing to deliver.
        (self.ws / "results" / "proactive-adir.txt").mkdir()
        stamp = time.time() - TWO_HOURS
        os.utime(self.ws / "results" / "proactive-adir.txt", (stamp, stamp))
        self.assertEqual(hc.check_stale_proactive_backlog()["status"], "ok")

    def test_missing_results_dir_is_clean(self) -> None:
        hc.WORKSPACE_DIR = self.ws / "nope"
        self.assertEqual(hc.check_stale_proactive_backlog()["status"], "ok")

    # --- coverage honesty ------------------------------------------------

    def test_unreadable_entry_is_not_rounded_down_to_clean(self) -> None:
        path = self._write("results/proactive-unreadable.txt", TWO_HOURS)
        real_stat = Path.stat

        def boom(self, *a, **kw):
            if self.name == path.name:
                raise OSError("EIO")
            return real_stat(self, *a, **kw)

        Path.stat = boom
        try:
            verdict = hc.check_stale_proactive_backlog()
        finally:
            Path.stat = real_stat
        self.assertEqual(verdict["status"], "warn")
        self.assertIn("unreadable", verdict["detail"])

    @unittest.skipIf(
        os.name == "nt" or getattr(os, "geteuid", lambda: 1)() == 0,
        "POSIX directory permission semantics required",
    )
    def test_an_unscannable_results_dir_is_not_read_as_clean(self) -> None:
        # The per-file guard cannot cover this: the failure is on the directory
        # itself, and glob() answers [] there — the same answer as "no backlog".
        self._write("results/proactive-hidden.txt", TWO_HOURS)
        os.chmod(self.ws / "results", 0o000)
        try:
            verdict = hc.check_stale_proactive_backlog()
        finally:
            os.chmod(self.ws / "results", 0o755)
        self.assertEqual(verdict["status"], "warn")
        self.assertIn("could not scan results/", verdict["detail"])

    # --- wiring ----------------------------------------------------------

    def test_probe_is_registered_in_the_check_list(self) -> None:
        # assertIn would echo the whole module into the failure message.
        src = inspect.getsource(hc)
        self.assertTrue(
            "checks.append(check_stale_proactive_backlog())" in src,
            "check_stale_proactive_backlog() is never appended to `checks`, so "
            "it cannot report on a real run",
        )

    def test_the_ok_detail_names_its_window_not_an_absolute_absence(self) -> None:
        # A body younger than the threshold is skipped by the age filter and is
        # still undelivered, so "none undelivered" would be a wrong denominator.
        self._write("results/proactive-1786480017.txt")
        verdict = hc.check_stale_proactive_backlog()
        self.assertEqual(verdict["status"], "ok")
        self.assertNotIn("no undelivered proactive bodies", verdict["detail"])
        self.assertIn("older than 60m", verdict["detail"])
        self.assertIn("no claim older than 120m", verdict["detail"])

    def test_the_ok_detail_tracks_the_thresholds_it_was_given(self) -> None:
        verdict = hc.check_stale_proactive_backlog(threshold_age_sec=1800,
                                                   claim_threshold_age_sec=5400)
        self.assertEqual(verdict["status"], "ok")
        self.assertIn("older than 30m", verdict["detail"])
        self.assertIn("no claim older than 90m", verdict["detail"])

    # --- held owner-private items ----------------------------------------

    def _holds(self, record) -> None:
        (self.ws / "state").mkdir(exist_ok=True)
        (self.ws / "state" / "owner-private-holds.json").write_text(json.dumps(record))

    def test_a_held_proactive_body_is_reported_with_why_it_is_held(self) -> None:
        self._write("results/proactive-1786480017.txt", TWO_HOURS)
        self._holds({"proactive-1786480017.txt": {"reason": "its members could not be read", "since": 1,
                                                  "seen": time.time()},
                     "junk": "not a record"})
        verdict = hc.check_stale_proactive_backlog()
        self.assertEqual(verdict["status"], "warn")
        self.assertIn("held: its members could not be read", verdict["detail"])

    def test_a_card_held_past_the_window_is_reported_and_a_fresh_one_is_not(self) -> None:
        legacy = "a card post to a room has no stored owner and room record; held, not posted"
        self._holds({"hitl:card-1": {"reason": legacy, "since": time.time() - TWO_HOURS, "seen": time.time()},
                     "hitl:card-2": {"reason": "just now", "since": time.time(), "seen": time.time()},
                     "hitl:card-3": {"reason": "resolved long ago", "since": 1, "seen": time.time() - TWO_HOURS}})
        verdict = hc.check_stale_proactive_backlog()
        self.assertEqual(verdict["status"], "warn")
        self.assertIn("1 owner-private item(s) held unsent; oldest hitl:card-1", verdict["detail"])
        self.assertIn("no stored owner and room record", verdict["detail"])

    def test_a_task_folder_that_cannot_be_read_is_said_once_and_at_any_age(self) -> None:
        for n in range(3):
            self._write(f"results/proactive-about-task-{n}.txt", TWO_HOURS)
        self._holds({"the task folder": {"reason": "it cannot be read", "since": time.time() - 60, "seen": time.time()}})
        verdict = hc.check_stale_proactive_backlog()
        self.assertEqual((verdict["status"], verdict["detail"].count("the task folder can't be read")), ("warn", 1))
        self.assertNotIn("owner-private item(s)", verdict["detail"])

    def test_the_list_command_names_each_held_item_and_exits_non_zero(self) -> None:
        import contextlib
        import io
        import sys
        sys.path.insert(0, str(REPO / "src"))
        import owner_private_holds
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = owner_private_holds.main(["--workspace", str(self.ws)])
        self.assertEqual((rc, out.getvalue().strip()), (0, "nothing is held"))
        self._holds({"hitl:card-1": {"reason": "no stored owner and room record", "since": time.time() - TWO_HOURS,
                                     "seen": time.time()},
                     "hitl:card-3": {"reason": "not renewed", "since": 1, "seen": time.time() - TWO_HOURS}})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = owner_private_holds.main(["--workspace", str(self.ws)])
        lines = out.getvalue().strip().splitlines()
        self.assertEqual(rc, 3)
        self.assertEqual(len(lines), 1, "a hold nothing has renewed is no longer listed")
        self._holds({"hitl:card-1": {"reason": "held", "since": time.time() - TWO_HOURS, "seen": time.time()},
                     "+overflow": {"hitl:a": time.time(), "hitl:b": time.time(), "hitl:c": 1}})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = owner_private_holds.main(["--workspace", str(self.ws)])
        self.assertIn("and 2 more held now, not listed", out.getvalue())
        self.assertIn("(and 2 more held now, not listed)", hc.check_stale_proactive_backlog()["detail"])
        self.assertTrue(lines[0].startswith("hitl:card-1\t2h00m\tno stored owner and room record"), lines)

    def test_a_held_owner_notice_and_an_unreadable_ledger_are_reported(self) -> None:
        (self.ws / "state").mkdir(exist_ok=True)
        ledger = self.ws / "state" / "owner-notices.json"
        ledger.write_text(json.dumps({'["k1", ""]': {
            "name": "proactive-owner-notice-x", "state": "queued", "key": "k1", "since": 1,
            "held": "its send has no known outcome"}}))
        verdict = hc.check_stale_proactive_backlog()
        self.assertEqual(verdict["status"], "warn")
        self.assertIn("owner notice k1", verdict["detail"])
        self.assertIn("no known outcome", verdict["detail"])
        ledger.write_text("{not json")
        (self.ws / "state" / "owner-private-holds.lane.json").write_text("{not json")
        self._holds("not a record")
        verdict = hc.check_stale_proactive_backlog()
        self.assertEqual(verdict["status"], "warn")
        self.assertIn("the owner-notice ledger", verdict["detail"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
