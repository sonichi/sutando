#!/usr/bin/env python3
"""A recorded 7-day figure fell from 98% to 61% inside one reset window. An idle session re-renders the
last numbers it holds, and its transcript moves with lines that are no API reply (a queued message, a
hook, a title), so a reading hours or days old was dated as new and replaced the current one.

Pinned here, through the production writer:
- a reading is dated by the session's last API reply, in its transcript or its subagents'; a transcript
  with none in reach files nothing;
- against a window dated by a reply, a lower percentage is refused while that same window is open, and a
  window with another reset is another window; a reading no reply dates between the two changes nothing;
- one refused window keeps its figure, its time and any standing rejection, and a newer one beside it is recorded.

Run: python3 tests/quota-statusline-reply-time.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import claude_account as ca
import core_limit_hold as clh
import quota_availability as qa
import quota_projection as qp
import quota_record as qr
import quota_status as qs
import workspace_default as wd

FX = json.loads((ROOT / "tests" / "fixtures" / "account-identity.parity.json").read_text())
ACCOUNT = next(c for c in FX["cases"] if c["name"] == "org A")["oauth_account"]
T = 1797700000.0
R7 = T + 8.5 * 3600
R5 = T + 3 * 3600


def load(path, **names):
    spec = importlib.util.spec_from_file_location("under_test", ROOT / path)
    mod = importlib.util.module_from_spec(spec)
    where = names.get("QUOTA_FILE")
    with mock.patch.object(wd, "status_read_path", return_value=where) if where else contextlib.nullcontext():
        spec.loader.exec_module(mod)
    for name, value in names.items():
        setattr(mod, name, value)
    return mod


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

    def test_a_rejection_of_the_ended_five_hour_window_stays_beside_a_refused_week(self):
        for five in (99, 100):
            with self.subTest(five=five):
                (self.ws / "state" / "quota-state.json").unlink(missing_ok=True)
                self.assertTrue(self.replied(98, T, five=five))
                self.limited(T + 5)
                self.assertEqual(self.rec()["rejected_until"], R5, "the stop was put down to the five-hour window")
                self.assertTrue(self.replied(61, R5 + 60, five=1, r5=self.NEW5))
                rec = self.rec()
                self.assertEqual((rec["utilization_5h"], rec["resets_at_5h"]), (0.01, qr.iso(self.NEW5)))
                self.assertEqual((rec["utilization_7d"], rec["limit_state"], rec["available"]), (0.98, "rejected", False))
                self.assertFalse(self.decision()["available"])
                self.assertTrue(self.replied(98, R5 + 120, five=1, r5=self.NEW5))
                self.assertTrue(self.decision()["available"], "a reading with nothing refused lifts it")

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


class KeptWindowTime(Base):
    """What readers take a window's reading time to be, once it was kept beside a newer one."""
    NEW5 = R5 + 5 * 3600
    AT = R5 + 60

    def setUp(self):
        super().setUp()
        self.assertTrue(self.replied(98, T))
        self.assertTrue(self.replied(61, self.AT, five=1, r5=self.NEW5))

    def test_the_kept_window_keeps_its_time_until_it_is_read_again(self):
        self.assertEqual((self.rec()["last_checked"], self.rec()["checked_at"]), (qr.iso(self.AT), {"7d": qr.iso(T)}))
        self.assertTrue(self.replied(61, self.AT + 60, five=2, r5=self.NEW5))
        self.assertEqual(self.rec()["checked_at"], {"7d": qr.iso(T)}, "kept again, no newer")
        self.assertEqual(qa.window_lags(self.rec()), {"7d": self.AT + 60 - T})
        self.assertTrue(self.replied(98, self.AT + 120, five=2, r5=self.NEW5))
        self.assertNotIn("checked_at", self.rec())
        self.assertEqual(qa.observed_at(self.rec()), self.AT + 120)

    def test_a_kept_figure_no_reply_dated_keeps_its_own_time(self):
        self.assertTrue(self.write(status(99, five=1, r5=self.NEW5), now=self.AT + 60))
        self.assertTrue(self.write(status(61, five=2, r5=self.NEW5), now=self.AT + 120))
        self.assertEqual((self.rec()["utilization_7d"], self.rec()["checked_at"]), (0.99, {"7d": qr.iso(self.AT + 60)}))

    def test_the_record_is_as_old_as_its_oldest_window(self):
        rec = qa.read_quota_record(self.ws, now=self.AT + 5)
        self.assertEqual((rec.age_s, rec.lag_s, rec.fresh()), (self.AT + 5 - T, self.AT - T, False))
        self.assertEqual(qs.project(self.rec(), now=self.AT + 5)["last_checked"], int(T))

    def test_a_time_that_is_absent_or_unreadable_or_later_falls_back(self):
        for held in (None, "x", {}, {"7d": 5}, {"7d": "soon"}, {"7d": qr.iso(self.AT + 60)}):
            with self.subTest(held=held):
                rec = {**self.rec(), "checked_at": held}
                self.assertEqual((qa.window_lags(rec), qa.observed_at(rec)), ({}, self.AT))
        self.assertIsNone(qa.observed_at({"checked_at": {"7d": qr.iso(T)}}))

    def test_a_limit_after_the_kept_reading_is_not_shown_served_by_the_newer_window(self):
        rec = {**self.rec(), "recent_rejections": [{"ts": qr.iso(T + 5), "status": 429}]}
        self.assertTrue(qa._rejected_since_observed(rec))
        self.assertFalse(qa._rejected_since_observed({**rec, "checked_at": None}))
        with mock.patch.object(clh, "EVIDENCE_WINDOW_S", 86400):
            self.assertIsNotNone(clh.record_evidence(rec, self.AT + 5, self.account))
            self.assertIsNone(clh.record_evidence({**rec, "checked_at": None}, self.AT + 5, self.account))
        hold = {"released_at": T + 60, "released_numbers": {"x": "1"}}
        self.assertFalse(clh._served_after(self.rec(), hold, self.account))
        self.assertTrue(clh._served_after({**self.rec(), "checked_at": None}, hold, self.account))

    def test_the_chart_history_takes_only_the_window_that_was_read(self):
        sample = qp._sample_from_state(self.rec(), self.AT + 5)
        self.assertEqual(sample, {"ts": self.AT, "u5": 0.01, "r5": int(self.NEW5)})

    def test_the_cadence_reads_a_long_kept_week_as_stale(self):
        cadence = load("skills/proactive-loop/scripts/claude-quota-cadence.py")
        crons = [{"name": "main-loop", "cron": "*/5 * * * *"}]
        (self.root / "crons.json").write_text(json.dumps(crons))
        quota = self.root / "low.json"
        low = {**self.rec(), "utilization_7d": 0.5}
        for held, reason in ((low["checked_at"], "quota-unavailable"), (None, "below-threshold")):
            quota.write_text(json.dumps({**low, "checked_at": held}))
            os.utime(quota, (self.AT, self.AT))
            got = cadence.evaluate_paths(quota, self.root / "crons.json", now=self.AT + 5)
            self.assertEqual(got["reason"], reason)

    def test_the_dashboard_and_health_check_age_it_by_the_kept_window(self):
        dash = load("src/dashboard.py")
        fresh = dash._quota_freshness({"last_checked": qr.iso(time.time()),
                                       "checked_at": {"7d": qr.iso(time.time() - 7 * 3600)}}, Path("/none"))
        self.assertEqual(fresh, {"age_h": 7.0, "stale": True})
        hc = load("src/health-check.py")
        os.utime(self.ws / "state" / "quota-state.json", (self.AT, self.AT))
        with mock.patch.object(hc, "WORKSPACE_DIR", self.ws), mock.patch.object(hc.time, "time", return_value=self.AT):
            self.assertIn("but the reading is 181m old", hc.check_core_quota_exhausted()["detail"])
        now = self.AT + 30
        with mock.patch.object(hc, "WORKSPACE_DIR", self.ws), mock.patch.object(qa.time, "time", return_value=now), \
                mock.patch.object(hc, "_agent_activity_age", return_value=1.0):
            self.assertEqual(hc._statusline_quota_freshness({"status": "ok"})["status"], "ok", "the recorder is writing")

    def test_read_quota_marks_it_and_refuses_the_gate(self):
        reader = load("skills/quota-tracker/scripts/read-quota.py", QUOTA_FILE=self.ws / "state" / "quota-state.json",
                      BURN_HISTORY_FILE=self.root / "burn.json")

        def run(*argv):
            out = io.StringIO()
            with mock.patch.object(reader, "_current_account", return_value=self.account), \
                    mock.patch.object(reader, "core_on_api_key", return_value=False), \
                    mock.patch.object(sys, "argv", ["read-quota.py", *argv]), contextlib.redirect_stdout(out):
                try:
                    reader.main()
                except SystemExit as e:
                    return e.code
            return out.getvalue()
        got = json.loads(run("--json"))
        self.assertEqual((got["available"], got["unavailable_reason"], got["window_lag_seconds"]),
                         (False, "stale", {"7d": int(self.AT - T)}))
        self.assertEqual(run("--gate"), 1)
        self.assertRegex(run(), r"7d window: 98% used, 2% remaining \(read 181m before the rest\)")
        self.assertIn(f"7d read {qr.iso(T)}", reader._row_line("x", self.rec(), True))

    def test_the_burn_rate_does_not_count_a_kept_figure_as_a_reading(self):
        reader = load("skills/quota-tracker/scripts/read-quota.py", QUOTA_FILE=self.ws / "state" / "quota-state.json",
                      BURN_HISTORY_FILE=self.root / "burn.json")
        before = {"last_util_5h": 0.0, "last_util_7d": 0.98, "last_ts_5h": time.time() - 300,
                  "last_ts_7d": time.time() - 300, "burn_rate_7d_ewma": 0.01, "burn_samples_7d": 3}
        (self.root / "burn.json").write_text(json.dumps(before))
        reader._update_burn_rate(0.01, 0.98, None, None, kept=("7d",))
        after = json.loads((self.root / "burn.json").read_text())
        for key in ("last_ts_7d", "burn_rate_7d_ewma", "burn_samples_7d"):
            self.assertEqual(after[key], before[key])
        self.assertEqual(after["burn_samples"], 1)


class AgeOfAFreshlyWrittenRecord(Base):
    """A write moves the file's time whatever the age of the reading it holds: the older of the two counts."""
    # name: (minutes since `last_checked`, since the week's `checked_at`, since the file's write, the age)
    CASES = {
        "an old reply": (34, None, 0, 34),
        "a reply 29 minutes old, the week 5 older": (29, 34, 0, 34),
        "a recent reply": (29, None, 0, 29),
        "a file not written since": (1, None, 40, 40),
        "no reading time": (None, None, 5, 5),
        "a reading time that is no time": ("soon", 34, 5, 5),
    }

    def setUp(self):
        super().setUp()
        self.path = self.ws / "state" / "quota-state.json"
        self.now = time.time()

    def record(self, last, week, written, seven=50):
        ago = lambda m: qr.iso(self.now - m * 60) if isinstance(m, int) else m  # noqa: E731
        rec = qr.record_from_statusline({}, status(seven, r7=self.now + 86400, r5=self.now + 3600), self.now)
        rec.update({"account": self.account, "last_checked": ago(last), "checked_at": {"7d": ago(week)}})
        self.path.write_text(json.dumps({k: v for k, v in rec.items() if v not in (None, {"7d": None})}))
        os.utime(self.path, (self.now - written * 60,) * 2)

    def test_read_quota(self):
        self.record(0, None, 0)  # the script reads its path at import
        reader = load("skills/quota-tracker/scripts/read-quota.py", QUOTA_FILE=self.path,
                      BURN_HISTORY_FILE=self.root / "burn.json")
        for name, (last, week, written, age) in self.CASES.items():
            with self.subTest(name):
                self.record(last, week, written)
                out = io.StringIO()
                with mock.patch.object(reader, "_current_account", return_value=self.account), \
                        mock.patch.object(reader, "core_on_api_key", return_value=False), \
                        mock.patch.object(reader.time, "time", return_value=self.now), \
                        mock.patch.object(sys, "argv", ["read-quota.py", "--json"]), contextlib.redirect_stdout(out):
                    reader.main()
                got = json.loads(out.getvalue())
                self.assertAlmostEqual(got["state_age_seconds"], age * 60, delta=1)
                self.assertEqual((got["stale"], got["available"]), (age > 30, age <= 30))

    def test_the_cadence(self):
        cadence = load("skills/proactive-loop/scripts/claude-quota-cadence.py")
        crons = self.root / "crons.json"
        crons.write_text(json.dumps([{"name": "main-loop", "cron": "*/5 * * * *"}]))
        # name: (as in CASES, the reading's age, whether it is stale): its limit is wider than the file's
        cases = {
            **{name: (*case[:3], None if name.startswith(("no ", "a reading time")) else max(case[0], case[1] or 0),
                      name == "a file not written since") for name, case in self.CASES.items()},
            "a reply 44 minutes old": (44, None, 0, 44, False),
            "a reply 46 minutes old": (46, None, 0, 46, True),
            "a recent reply, the week 46 minutes old": (1, 46, 0, 46, True),
            "a file 31 minutes old, a reply 1": (1, None, 31, 1, True),
        }
        for name, (last, week, written, age, stale) in cases.items():
            with self.subTest(name):
                self.record(last, week, written)
                with mock.patch.object(cadence, "choose_cadence", wraps=cadence.choose_cadence) as chosen:
                    got = cadence.evaluate_paths(self.path, crons, now=self.now)
                ages = chosen.call_args.kwargs
                self.assertAlmostEqual(ages["quota_age_seconds"], written * 60, delta=1)
                if age is None:
                    self.assertIsNone(ages["reading_age_seconds"])
                else:
                    self.assertAlmostEqual(ages["reading_age_seconds"], age * 60, delta=1)
                self.assertEqual(got["reason"], "quota-unavailable" if stale else "below-threshold")

    def test_the_health_check_note(self):
        """Read half a minute later: at a full minute, rounding decides which minute the note names."""
        hc = load("src/health-check.py")
        for name, (last, week, written, age) in self.CASES.items():
            with self.subTest(name):
                self.record(last, week, written)
                with mock.patch.object(hc, "WORKSPACE_DIR", self.ws), \
                        mock.patch.object(hc.time, "time", return_value=self.now + 30):
                    detail = hc.check_core_quota_exhausted()["detail"]
                self.assertEqual(f"but the reading is {age}m old" in detail, age > 30, detail)

    def test_the_shared_record_and_the_dashboard(self):
        dash = load("src/dashboard.py")
        for name, (last, week, written, age) in self.CASES.items():
            if name == "a file not written since":
                continue  # both go by the reading's own time
            with self.subTest(name):
                self.record(last, week, written)
                self.assertAlmostEqual(qa.read_quota_record(self.ws, now=self.now).age_s, age * 60, delta=1)
                self.assertEqual(dash._quota_freshness(json.loads(self.path.read_text()), self.path)["age_h"],
                                 round(age / 60, 1))


class PaceAfterAGap(Base):
    """A pass reads the record before its own first reply is written, so what it sees is as old as the gap
    before it. A slow pass must not make the next one slow."""
    NORMAL, SLOW = "*/10 * * * *", "*/30 * * * *"

    def setUp(self):
        super().setUp()
        self.cadence = load("skills/proactive-loop/scripts/claude-quota-cadence.py")
        self.path = self.ws / "state" / "quota-state.json"
        self.crons = self.root / "crons.json"
        self.crons.write_text(json.dumps([{"name": "main-loop", "cron": self.NORMAL}]))

    def replied_at(self, at):
        self.assertTrue(self.replied(50, at, r7=at + 86400, r5=at + 3 * 3600))

    def pace(self, now, written):
        os.utime(self.path, (written, written))
        return self.cadence.evaluate_paths(self.path, self.crons, now=now)["effective_cron"]

    def test_a_pass_after_a_31_minute_gap(self):
        self.replied_at(T)
        now = T + 31 * 60
        self.assertEqual(self.pace(now, written=now - 30), self.NORMAL, "the status line kept rewriting the file")
        self.assertEqual(self.pace(now, written=T), self.SLOW, "nothing wrote the file")

    def test_a_loop_already_slow_returns_to_its_pace_on_the_next_pass(self):
        self.replied_at(T)
        for late in (0, 1, 60, 120):
            with self.subTest(late=late):
                now = T + 30 * 60 + late
                self.assertEqual(self.pace(now, written=now - 30), self.NORMAL)

    def test_a_long_gap_slows_one_pass_only(self):
        self.replied_at(T)
        first = T + 46 * 60
        self.assertEqual(self.pace(first, written=first - 30), self.SLOW)
        second = first + 30 * 60
        for ago in (29, 30, 31, 32):
            with self.subTest(ago=ago):
                self.path.unlink()
                self.replied_at(second - ago * 60)
                self.assertEqual(self.pace(second, written=second - 30), self.NORMAL)

    def test_a_slow_pass_then_one_30_minutes_later_that_reads_the_old_record_is_at_the_normal_pace(self):
        self.replied_at(T)
        first = T + 46 * 60
        self.assertEqual(self.pace(first, written=first - 30), self.SLOW, "pass 1 sees a reading past the limit")
        during = first + 20
        self.replied_at(during)  # pass 1's own reply; nothing of pass 2 is written yet
        for late in (0, 120, 180):
            with self.subTest(late=late):
                second = first + 30 * 60 + late
                self.assertEqual(self.pace(second, written=second - 30), self.NORMAL)
                self.assertEqual(self.rec()["last_checked"], qr.iso(during), "pass 2 read the old record")

    def test_a_reading_goes_stale_only_after_more_than_the_slow_interval(self):
        slow = self.cadence.THROTTLED_MINUTES * 60
        self.assertGreater(self.cadence.READING_STALE_AFTER_SECONDS, slow)

    def test_an_idle_session_keeps_the_file_written_and_the_reading_old(self):
        idle = status(50, self.transcript("idle", [reply(T)]))
        self.assertTrue(self.write(idle, now=T + 1))
        os.utime(self.path, (T, T))
        self.assertTrue(self.write(idle, now=T + 31 * 60))
        self.assertGreater(self.path.stat().st_mtime, T + 60, "the file moved")
        self.assertEqual(self.rec()["last_checked"], qr.iso(T), "the reading did not")


if __name__ == "__main__":
    unittest.main(verbosity=2)
