#!/usr/bin/env python3
"""A recorded 7-day figure fell from 98% to 61% inside one reset window. An idle session re-renders the
last numbers it holds, and its transcript moves with lines that are no API reply (a queued message, a
hook, a title), so a reading hours or days old was dated as new and replaced the current one.

Pinned here, through the production writer:
- a reading is dated by the session's last API reply, in its transcript or its subagents'; a transcript
  with none in reach files nothing;
- against a window dated by a reply, a lower percentage is refused while that same window is open, and a
  window with another reset is another window; a reading no reply dates between the two changes nothing;
- one refused window keeps its figure, and a newer one beside it is recorded.

Run: python3 tests/quota-statusline-reply-time.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import claude_account as ca
import core_limit_hold as clh
import quota_availability as qa
import quota_record as qr
import quota_status as qs

FX = json.loads((ROOT / "tests" / "fixtures" / "account-identity.parity.json").read_text())
ACCOUNT = next(c for c in FX["cases"] if c["name"] == "org A")["oauth_account"]
T = 1797700000.0
R7 = T + 8.5 * 3600
R5 = T + 3 * 3600


def status(seven, transcript=None, five=10, r7=R7, r5=R5):
    st = {"model": {"id": "claude-fable-5-2"},
          "rate_limits": {"five_hour": {"used_percentage": five, "resets_at": r5},
                          "seven_day": {"used_percentage": seven, "resets_at": r7}}}
    if transcript is not None:
        st["transcript_path"] = str(transcript)
    return st


def reply(at, model="claude-fable-5-2"):
    return {"type": "assistant", "timestamp": qr.iso(at), "message": {"role": "assistant", "model": model}}


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ws = self.root / "ws"
        (self.ws / "state").mkdir(parents=True)
        self.folder = self.root / "core"
        self.folder.mkdir()
        (self.folder / ".claude.json").write_text(json.dumps({"oauthAccount": ACCOUNT}))
        for patch in (mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.folder), "SUTANDO_CORE_SESSION": "1"}),
                      mock.patch.object(ca, "core_config_dir", return_value=str(self.folder))):
            patch.start()
            self.addCleanup(patch.stop)
        self.account = ca.account_digest(ACCOUNT)
        clh.record_launch_account(self.ws, self.account, now=T - 3600)

    def transcript(self, name, lines, mtime=None):
        path = self.root / f"{name}.jsonl"
        path.write_text("".join(json.dumps(line) + "\n" for line in lines))
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def subagent(self, session, name, lines):
        folder = self.root / session / "subagents"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"agent-{name}.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines))

    def write(self, st, now):
        return qr.record_statusline(self.ws, st, now=now, config_dir=str(self.folder), core_dir=str(self.folder))

    def replied(self, seven, at, **kw):
        """A reading of a session that was answered at `at`, rendered a second later."""
        return self.write(status(seven, self.transcript(f"t{at}", [reply(at)]), **kw), now=at + 1)

    def rec(self):
        return json.loads((self.ws / "state" / "quota-state.json").read_text())


class ReplyTime(Base):
    def test_an_idle_sessions_old_reading_does_not_replace_a_newer_one(self):
        self.assertTrue(self.write(status(61, self.transcript("busy", [reply(T)], mtime=T)), now=T + 5))
        idle = self.transcript("idle", [reply(T - 2 * 86400), {"type": "queue-operation", "timestamp": qr.iso(T + 600)}],
                               mtime=T + 600)
        self.assertFalse(self.write(status(98, idle), now=T + 620), "older, though higher")
        rec = self.rec()
        self.assertEqual((rec["utilization_7d"], rec["last_checked"]), (0.61, qr.iso(T)))
        self.assertEqual(rec["accounts"][self.account]["utilization_7d"], 0.61)

    def test_last_checked_is_the_reply_time_not_the_transcripts_last_change(self):
        t = self.transcript("t", [reply(T), {"type": "attachment", "timestamp": qr.iso(T + 900)}], mtime=T + 900)
        self.assertTrue(self.write(status(50, t), now=T + 960))
        self.assertEqual((self.rec()["last_checked"], self.rec()["dated_by"]), (qr.iso(T), "reply"))

    def test_the_newest_reply_of_the_session_or_its_subagents_dates_the_reading(self):
        t = self.transcript("sess", [reply(T)])
        self.subagent("sess", "x", [reply(T + 300)])
        self.subagent("sess", "y", [reply(T - 300)])
        self.assertEqual(qr.observed_at(status(50, t), now=T + 400), T + 300)
        self.transcript("sess", [reply(T + 350)])
        self.assertEqual(qr.observed_at(status(50, t), now=T + 400), T + 350)
        self.transcript("sess", [{"type": "user"}])
        self.assertEqual(qr.observed_at(status(50, t), now=T + 400), T + 300, "none in its own transcript")

    def test_a_transcript_with_no_reply_files_nothing(self):
        cases = {
            "only non-reply lines": [{"type": "attachment", "timestamp": qr.iso(T)}],
            "a synthetic turn": [reply(T, model="<synthetic>")],
            "a failure": [{**reply(T), "isApiErrorMessage": True}],
            "a reply with no readable time": [{**reply(T), "timestamp": "soon"}],
            "lines that are no entries": ["text", 5, None],
        }
        for name, lines in cases.items():
            with self.subTest(name):
                st = status(50, self.transcript("n", lines))
                self.assertIsNone(qr.observed_at(st, now=T + 10))
                self.assertFalse(self.write(st, now=T + 10))
        self.assertFalse((self.ws / "state" / "quota-state.json").exists())

    def test_a_line_cut_off_mid_write_is_skipped(self):
        t = self.transcript("cut", [reply(T)])
        with open(t, "a") as fh:
            fh.write('{"type": "assistant", "timest')
        self.assertEqual(qr.observed_at(status(50, t), now=T + 10), T)

    def test_a_transcript_that_cannot_be_read_files_nothing(self):
        folder = self.root / "folder.jsonl"
        folder.mkdir()
        self.assertFalse(self.write(status(50, folder), now=T + 10))

    def test_a_session_with_no_transcript_is_dated_now_and_not_by_a_reply(self):
        for name, st in {"none named": status(50), "gone": status(50, self.root / "gone.jsonl")}.items():
            with self.subTest(name):
                self.assertEqual(qr.observed_at(st, now=T), T)
                self.assertTrue(self.write(st, now=T))
                self.assertNotIn("dated_by", self.rec())

    def test_the_read_is_bounded_to_the_transcripts_tail(self):
        filler = [{"type": "attachment", "pad": "x" * 1000}] * (clh.TRANSCRIPT_TAIL_BYTES // 1000 + 8)
        t = self.transcript("long", [reply(T)] + filler)
        self.assertIsNone(qr.observed_at(status(50, t), now=T + 10))

    def test_an_unreadable_subagent_folder_leaves_the_sessions_own_reply(self):
        t = self.transcript("u", [reply(T)])
        with mock.patch.object(Path, "glob", side_effect=OSError):
            self.assertEqual(qr.observed_at(status(50, t), now=T + 10), T)

    def test_a_reply_stamped_in_the_future_is_dated_now(self):
        self.assertEqual(qr.observed_at(status(50, self.transcript("f", [reply(T + 3600)])), now=T), T)


class LowerInAnOpenWindow(Base):
    def setUp(self):
        super().setUp()
        self.assertTrue(self.replied(98, T))

    def seven(self):
        return self.rec()["utilization_7d"], self.rec()["resets_at_7d"]

    def test_a_lower_reading_of_the_same_open_window_is_refused(self):
        self.assertFalse(self.replied(61, T + 60))
        self.assertFalse(self.replied(61, T + 120, r7=R7 + clh.RESET_SLACK_S), "the same window, its reset re-read")
        self.assertFalse(self.replied(98, T + 180, five=9), "the five-hour window is held to it too")
        self.assertEqual((self.seven(), self.rec()["last_checked"]), ((0.98, qr.iso(R7)), qr.iso(T)))

    def test_an_equal_or_higher_reading_is_taken(self):
        self.assertTrue(self.replied(98, T + 60))
        self.assertTrue(self.replied(99, T + 120))
        self.assertEqual(self.seven()[0], 0.99)

    def test_a_window_the_provider_reset_early_is_another_window_and_is_taken(self):
        self.assertTrue(self.replied(2, T + 60, r7=T + 7 * 86400))
        self.assertEqual(self.seven(), (0.02, qr.iso(T + 7 * 86400)))
        self.assertTrue(self.replied(3, T + 120, r7=T + 7 * 86400))
        self.assertFalse(self.replied(2, T + 180, r7=T + 7 * 86400), "and held to the rule in its turn")

    def test_a_five_hour_window_the_provider_reset_early_is_taken_beside_an_unchanged_week(self):
        self.assertTrue(self.replied(98, T + 60, five=1, r5=T + 5 * 3600))
        self.assertEqual((self.rec()["utilization_5h"], self.seven()[0]), (0.01, 0.98))

    def test_a_lower_reading_after_the_window_ended_is_not_refused(self):
        self.assertTrue(self.replied(3, R7 + 60, r7=R7 + 7 * 86400, r5=R7 + 3600), "the next window")
        self.assertEqual(self.seven()[0], 0.03)
        self.assertTrue(self.replied(5, R7 + 7 * 86400, r7=R7 + 7 * 86400, r5=R7 + 3600))
        self.assertTrue(self.replied(4, R7 + 7 * 86400 + 5, r7=R7 + 7 * 86400, r5=R7 + 3600), "at or past its reset")

    def test_an_entry_not_dated_by_a_reply_is_not_held_to_it(self):
        path = self.ws / "state" / "quota-state.json"
        rec = self.rec()
        for entry in (rec, rec["accounts"][self.account]):
            del entry["dated_by"]
        path.write_text(json.dumps(rec))
        self.assertTrue(self.replied(61, T + 60), "a wrong high an earlier version left is corrected")
        self.assertFalse(self.replied(40, T + 120), "from then on it is")

    def test_a_window_the_entry_does_not_hold_is_not_compared(self):
        week = {"rate_limits": {"seven_day": {"used_percentage": 98, "resets_at": R7}}}
        self.assertTrue(self.write({**status(98, self.transcript("w", [reply(T + 60)])), **week}, now=T + 61))
        self.assertNotIn("utilization_5h", self.rec())
        self.assertTrue(self.replied(98, T + 120, five=1))
        self.assertEqual(self.rec()["utilization_5h"], 0.01)

    def test_it_holds_after_a_rate_limit_stop_and_a_usage_report(self):
        self.assertTrue(qr.record_rate_limit(self.ws, now=T + 5, config_dir=str(self.folder), core_dir=str(self.folder)))
        self.assertFalse(self.replied(61, T + 60))
        self.assertEqual((self.seven()[0], self.rec()["limit_state"]), (0.98, "rejected"))
        report = {"rate_limits": {"limits": [{"kind": "weekly_all", "percent": 98, "resets_at": qr.iso(R7)}]}}
        self.assertTrue(qr.record_usage_report(self.ws, report, 1800, now=T + 70, config_dir=str(self.folder),
                                               core_dir=str(self.folder)))
        self.assertFalse(self.replied(61, T + 120))


class NoTranscriptBetween(Base):
    def test_a_reading_with_no_transcript_does_not_disarm_the_rule(self):
        for between in (98, 99):
            with self.subTest(between=between):
                (self.ws / "state" / "quota-state.json").unlink(missing_ok=True)
                self.assertTrue(self.replied(98, T))
                self.assertTrue(self.write(status(between), now=T + 60))
                self.assertFalse(self.write(status(61), now=T + 120), "still held to the reply-dated 98")
                self.assertFalse(self.replied(61, T + 180))
                rec = self.rec()
                self.assertEqual((rec["utilization_7d"], rec["last_checked"]), (between / 100, qr.iso(T + 60)))

    def test_a_higher_figure_no_reply_dates_does_not_refuse_a_reply_dated_one(self):
        self.assertTrue(self.replied(98, T))
        self.assertTrue(self.write(status(100), now=T + 60))
        self.assertTrue(self.replied(99, T + 120))
        self.assertEqual(self.rec()["utilization_7d"], 0.99)

    def test_a_window_no_reply_ever_dated_is_not_held_to_it_beside_one_a_reply_did(self):
        self.assertTrue(self.replied(98, T))
        self.assertTrue(self.write(status(98, five=40, r5=T + 5 * 3600), now=T + 60))
        self.assertTrue(self.write(status(98, five=30, r5=T + 5 * 3600), now=T + 120))
        self.assertFalse(self.write(status(97, five=30, r5=T + 5 * 3600), now=T + 180))

    def test_an_entry_whose_windows_name_no_date_reads_as_unknown(self):
        path = self.ws / "state" / "quota-state.json"
        for held in (None, "7d", {"7d": 0.98}, {"7d": {"utilization": "x"}}, {"7d": {"utilization": 0.98}}):
            with self.subTest(held=held):
                path.unlink(missing_ok=True)
                self.assertTrue(self.replied(98, T))
                rec = self.rec()
                for entry in (rec, rec["accounts"][self.account]):
                    del entry["reply_dated"]
                    if held is not None:
                        entry["reply_dated"] = held
                path.write_text(json.dumps(rec))
                self.assertTrue(self.replied(61, T + 60))


class OneDisputedWindow(Base):
    NEW5 = R5 + 5 * 3600

    def decision(self):
        return qa.availability_decision(self.rec(), base_url=None, stale=False, account=self.account)

    def limited(self, at):
        self.assertTrue(qr.record_rate_limit(self.ws, now=at, config_dir=str(self.folder), core_dir=str(self.folder)))

    def test_a_new_five_hour_window_is_recorded_beside_a_refused_week(self):
        self.assertTrue(self.replied(98, T))
        self.assertTrue(self.replied(61, R5 + 60, five=1, r5=self.NEW5))
        rec = self.rec()
        for entry in (rec, rec["accounts"][self.account]):
            self.assertEqual((entry["utilization_5h"], entry["resets_at_5h"]), (0.01, qr.iso(self.NEW5)))
            self.assertEqual((entry["utilization_7d"], entry["resets_at_7d"]), (0.98, qr.iso(R7)))
            self.assertEqual(entry["headers"][f"{qr.P}7d-utilization"], "0.98")
            self.assertEqual({w: at["at"] for w, at in entry["reply_dated"].items()},
                             {"5h": qr.iso(R5 + 60), "7d": qr.iso(T)}, "each window keeps its own date")
        self.assertEqual(qs.project(rec, now=R5 + 60)["seven_day"]["used_pct"], 98.0)
        self.assertFalse(self.replied(61, R5 + 120, five=0, r5=self.NEW5), "both are held from then on")
        self.assertTrue(self.replied(61, R5 + 180, five=2, r5=self.NEW5), "more used in it is news too")
        self.assertEqual((self.rec()["utilization_5h"], self.rec()["utilization_7d"]), (0.02, 0.98))

    def test_a_new_week_is_recorded_beside_a_refused_five_hour_window(self):
        self.assertTrue(self.replied(98, T))
        self.assertTrue(self.replied(2, T + 60, five=4, r7=T + 7 * 86400))
        self.assertEqual((self.rec()["utilization_5h"], self.rec()["utilization_7d"]), (0.1, 0.02))

    def test_a_refused_week_does_not_lift_a_rejection_it_may_carry(self):
        self.assertTrue(self.replied(98, T))
        self.limited(T + 5)
        self.assertFalse(self.decision()["available"])
        self.assertTrue(self.replied(61, R5 + 60, five=1, r5=self.NEW5))
        rec = self.rec()
        self.assertEqual((rec["utilization_5h"], rec["utilization_7d"]), (0.01, 0.98))
        self.assertEqual((rec["available"], rec["limit_state"], rec["rejected_until"]), (False, "rejected", R7))
        self.assertFalse(self.decision()["available"])
        self.assertTrue(self.replied(98, R5 + 120, five=1, r5=self.NEW5))
        self.assertTrue(self.decision()["available"], "a week that is not refused decides it")

    def test_a_rejection_of_the_ended_five_hour_window_is_lifted_beside_a_refused_week(self):
        self.assertTrue(self.replied(98, T, five=100))
        self.limited(T + 5)
        self.assertEqual(self.rec()["rejected_until"], R5)
        self.assertTrue(self.replied(61, R5 + 60, five=1, r5=self.NEW5))
        self.assertEqual((self.rec()["limit_state"], self.rec()["utilization_7d"]), ("allowed", 0.98))

    def test_a_rejection_that_names_no_end_is_held_only_beside_a_refused_window(self):
        self.limited(T - 5)
        self.assertNotIn("rejected_until", self.rec())
        path = self.ws / "state" / "quota-state.json"
        self.assertTrue(self.replied(98, T))
        self.assertTrue(self.decision()["available"], "nothing was refused")
        self.limited(T + 5)
        rec = self.rec()
        for entry in (rec, rec["accounts"][self.account]):
            del entry["rejected_until"]
        path.write_text(json.dumps(rec))
        self.assertTrue(self.replied(61, R5 + 60, five=1, r5=self.NEW5))
        self.assertEqual(self.rec()["limit_state"], "rejected")

    def test_a_full_week_kept_from_a_refused_reading_holds_any_rejection(self):
        self.assertTrue(self.replied(100, T, five=100, r5=R7 + 60))
        self.limited(T + 5)
        self.assertEqual(self.rec()["rejected_until"], R7 + 60)
        self.assertTrue(self.replied(61, T + 60, five=1, r5=R7 + 3600))
        self.assertEqual((self.rec()["limit_state"], self.rec()["utilization_7d"]), ("rejected", 1.0))

    def test_an_older_five_hour_window_beside_a_refused_week_is_not_news(self):
        self.assertTrue(self.replied(98, T))
        for name, r5 in {"ended": T - 60, "ends sooner": R5 - 3600}.items():
            with self.subTest(name):
                self.assertFalse(self.replied(61, T + 60, five=80, r5=r5))
        self.assertEqual((self.rec()["utilization_5h"], self.rec()["last_checked"]), (0.1, qr.iso(T)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
