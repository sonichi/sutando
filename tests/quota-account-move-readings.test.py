#!/usr/bin/env python3
"""After a Claude folder signs in to another account, what is filed and served for a running session is
one account's name with that account's numbers, or nothing: never a reading or a usage report of the
account left under the other's key. Two accounts here share one email and differ in organisation.

Covers src/core_limit_hold.py (which account a session's requests are on), src/quota_record.py (what is
filed), src/quota_status.py (what is served) and the usage report fetcher's cadence.

Run: python3 tests/quota-account-move-readings.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ
from _helpers.launch_seat import seat_env

isolate_os_environ()

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "quota-tracker" / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ROOT / "src"))

import claude_account as ca
import core_limit_hold as clh
import quota_record as qr
import quota_status as qs
import usage_report as ur

T0 = 1_795_176_000
EMAIL = "person@example.com"
TEAM = {"accountUuid": "11111111-0000-0000-0000-000000000001", "emailAddress": EMAIL,
        "organizationUuid": "aaaaaaaa-0000-0000-0000-000000000001", "organizationName": "Team Org",
        "organizationType": "claude_team"}
OWN = {"accountUuid": "11111111-0000-0000-0000-000000000001", "emailAddress": EMAIL,
       "organizationUuid": "bbbbbbbb-0000-0000-0000-000000000002", "organizationName": "Own Org",
       "organizationType": "claude_max"}
# Each account's windows end at their own times; `team` is at its weekly limit, `own` is barely used.
RESETS = {"team": (T0 + 2 * 3600, T0 + 6 * 3600), "own": (T0 + 4 * 3600, T0 + 3 * 86400)}
USED = {"team": (72, 99), "own": (5, 20)}
CORE_ENV = {"SUTANDO_CORE_SESSION": "1"}
SEAT = "sutando-w1"
WORKER_ENV = {"SUTANDO_WORKER_ID": "w1", "SUTANDO_TMUX_SESSION": SEAT, "SUTANDO_CORE_SESSION": ""}
BINARY = {"CLAUDE_CODE_EXECPATH": sys.executable}


def _iso(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def _reading(of, spent, five=True, seven=True):
    (r5, r7), (u5, u7) = RESETS[of], USED[of]
    limits = {"seven_day": {"used_percentage": u7, "resets_at": r7}} if seven else {}
    if five:
        limits["five_hour"] = {"used_percentage": u5, "resets_at": r5}
    return {"model": {"id": "claude-opus-5-5", "display_name": "Opus"},
            "cost": {"total_api_duration_ms": spent}, "rate_limits": limits}


def _report(of, fable):
    r5, r7 = RESETS[of]
    return {"rate_limits": {"limits": [
        {"kind": "weekly_all", "percent": USED[of][1], "resets_at": _iso(r7)},
        {"kind": "session", "percent": USED[of][0], "resets_at": _iso(r5)},
        {"kind": "weekly_scoped", "percent": fable, "resets_at": _iso(r7),
         "scope": {"model": {"display_name": "Fable"}}}]}}


class Moves(unittest.TestCase):
    STORED = False  # no stored sign-in file: a running session takes its folder's new sign-in

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.ws = root / "ws"
        (self.ws / "state").mkdir(parents=True)
        self.folder = self.sign_in(root / "core", TEAM)
        self.elsewhere = self.sign_in(root / "elsewhere", OWN)
        if self.STORED:
            (Path(self.folder) / clh.STORED_SIGNIN).touch()
        for patch in (mock.patch.object(ca, "core_config_dir", return_value=self.folder),
                      mock.patch.dict(os.environ, seat_env(self.folder, self.ws))):
            patch.start()
            self.addCleanup(patch.stop)
        self.team, self.own = ca.account_digest(TEAM), ca.account_digest(OWN)
        self.clock = T0

    @staticmethod
    def sign_in(folder, acct):
        Path(folder).mkdir(exist_ok=True)
        (Path(folder) / ".claude.json").write_text(json.dumps({"oauthAccount": acct}))
        return str(folder)

    def launch(self, env=CORE_ENV):
        seat = SEAT if env is WORKER_ENV else None
        clh.record_launch_account(self.ws, self.team, now=T0 - 10, seat=seat,
                                  config_dir=self.folder if seat else None)

    def line(self, of, env=CORE_ENV, five=True, seven=True):
        """One status line render of the session `env` describes, as the hook runs it: True when filed."""
        self.clock += 10
        status = _reading(of, self.clock, five, seven)
        with mock.patch.dict(os.environ, env):
            clh.observe_session_use(self.ws, status, now=self.clock)
            return qr.record_statusline(self.ws, status, now=self.clock, config_dir=self.folder,
                                        core_dir=self.folder)

    def report(self, of, fable, folder=None):
        self.clock += 10
        with mock.patch.dict(os.environ, CORE_ENV):
            return qr.record_usage_report(self.ws, _report(of, fable), 1800, now=self.clock,
                                          config_dir=folder or self.folder, core_dir=self.folder)

    def rec(self):
        return json.loads((self.ws / "state" / "quota-state.json").read_text())

    def served(self):
        return qs.read(self.ws, now=self.clock + 1, scoped=True)

    def on_team_with_its_report(self):
        self.launch()
        self.assertTrue(self.line("team"))
        self.assertTrue(self.report("team", fable=100))
        self.assertEqual(self.served()["weekly_scoped"][0]["used_pct"], 100.0)


class FolderSignsBack(Moves):
    """The folder moves to the other account, a running session takes it, and the folder's identity
    then reads as the first account again for a while before it settles on the new one."""

    def test_a_reading_of_the_new_account_is_never_filed_under_the_account_left(self):
        self.on_team_with_its_report()
        self.sign_in(self.folder, OWN)
        self.assertFalse(self.line("team"), "between the two, nothing is filed")
        self.assertIsNone(self.served(), "and nothing is served: not known yet")
        self.sign_in(self.folder, TEAM)                      # the folder reads as the account left again
        self.assertFalse(self.line("own", five=False), "the new account's windows, the old account's key")
        rec = self.rec()
        self.assertEqual((rec["account"], list(rec["accounts"])), (self.team, [self.team]))
        self.assertEqual((rec["utilization_7d"], rec["resets_at_7d"]), (0.99, qr.iso(RESETS["team"][1])))
        self.assertEqual(clh.account_in_use(self.ws), self.own)
        self.assertIsNone(self.served(), "the core is on another account than its folder names")
        self.sign_in(self.folder, OWN)
        self.assertTrue(self.line("own", five=False))
        rec = self.rec()
        self.assertEqual((rec["account"], rec["utilization_7d"]), (self.own, 0.2))
        self.assertEqual(rec["identity"]["organization"], "Own Org")
        self.assertNotIn("usage_report", rec, "the account left keeps its report; the new one has none yet")
        self.assertEqual(rec["accounts"][self.team]["utilization_7d"], 0.99)
        self.assertEqual(rec["accounts"][self.team]["usage_report"]["weekly_scoped"][0]["used_pct"], 100.0)
        block = self.served()
        self.assertEqual(block["seven_day"], {"used_pct": 20.0, "resets_at": RESETS["own"][1]})
        self.assertNotIn("weekly_scoped", block)
        self.assertNotIn("five_hour", block)

    def test_a_worker_on_the_same_folder_follows_the_same_rule(self):
        self.launch()
        self.launch(WORKER_ENV)
        self.assertTrue(self.line("team", WORKER_ENV))
        self.sign_in(self.folder, OWN)
        self.assertFalse(self.line("team", WORKER_ENV))
        self.sign_in(self.folder, TEAM)
        self.assertFalse(self.line("own", WORKER_ENV))
        self.assertEqual(list(self.rec()["accounts"]), [self.team])
        self.assertEqual(self.rec()["utilization_7d"], 0.99)
        self.assertEqual(clh.account_in_use(self.ws, SEAT), self.own)

    def test_a_session_that_never_took_the_other_sign_in_files_under_its_own_again(self):
        self.on_team_with_its_report()
        self.sign_in(self.folder, OWN)
        self.assertFalse(self.line("team"))
        self.sign_in(self.folder, TEAM)
        self.assertTrue(self.line("team"), "its own windows: it never left")
        self.assertEqual((self.rec()["account"], list(self.rec()["accounts"])), (self.team, [self.team]))
        self.assertEqual(self.served()["weekly_scoped"][0]["used_pct"], 100.0)

    def test_a_late_answer_from_the_account_left_is_filed_under_neither(self):
        self.on_team_with_its_report()
        self.sign_in(self.folder, OWN)
        self.line("team")
        self.sign_in(self.folder, TEAM)
        self.line("own")
        self.sign_in(self.folder, OWN)
        self.assertTrue(self.line("own"))
        self.assertFalse(self.line("team"), "sent before the move, answered after")
        rec = self.rec()
        self.assertEqual((rec["account"], rec["utilization_7d"]), (self.own, 0.2))
        self.assertEqual(rec["accounts"][self.team]["utilization_7d"], 0.99)


class Adoption(Moves):
    def test_a_reading_of_other_windows_proves_the_move_and_the_top_level_follows(self):
        self.on_team_with_its_report()
        self.sign_in(self.folder, OWN)
        self.assertFalse(self.line("team"))
        self.assertEqual(self.rec()["account"], self.team)
        self.assertTrue(self.line("own"))
        rec = self.rec()
        self.assertEqual((rec["account"], rec["utilization_5h"], rec["utilization_7d"]), (self.own, 0.05, 0.2))
        self.assertEqual(rec["identity"]["organization"], "Own Org")
        self.assertNotIn("usage_report", rec)

    def test_a_late_answer_to_a_request_sent_before_the_move_is_still_dropped(self):
        self.on_team_with_its_report()
        self.sign_in(self.folder, OWN)
        self.line("team")
        self.assertTrue(self.line("own"))
        self.assertFalse(self.line("team"))
        self.assertEqual(self.rec()["utilization_7d"], 0.2)

    def test_readings_that_match_the_new_accounts_record_end_the_likely_state(self):
        self.assertTrue(qr.record_statusline(self.ws, _reading("own", 0), now=T0, config_dir=self.elsewhere,
                                             core_dir=self.folder), "the other account's own earlier reading")
        self.launch()
        self.sign_in(self.folder, OWN)                       # every line since already shows the new account
        self.assertEqual([self.line("own") for _ in range(4)], [False] * 4)
        with mock.patch.dict(os.environ, CORE_ENV):
            self.assertEqual(clh.session_account_change(self.ws), (self.team, self.own, clh.LIKELY))
        self.assertIsNone(self.served())
        self.clock += int(clh.MOVE_SETTLE_S)                 # no answer of the account left is due any more
        self.assertTrue(self.line("own"), "requests finished, on the week the record knows as that account's")
        with mock.patch.dict(os.environ, CORE_ENV):
            self.assertIsNone(clh.session_account_change(self.ws))
        self.assertEqual(clh.account_in_use(self.ws), self.own)
        self.assertEqual(self.rec()["account"], self.own)
        self.assertTrue(self.line("own"), "and its next readings are not taken for the account left")
        self.assertEqual(self.served()["seven_day"]["used_pct"], 20.0)

    def adopted_by_matching_the_record(self):
        """No window of the account left is kept: every line since the launch already shows the new one."""
        self.assertTrue(qr.record_statusline(self.ws, _reading("own", 0), now=T0, config_dir=self.elsewhere,
                                             core_dir=self.folder))
        self.launch()
        self.sign_in(self.folder, OWN)
        self.assertEqual([self.line("own") for _ in range(3)], [False] * 3, "the account left's may still arrive")
        self.clock += int(clh.MOVE_SETTLE_S)
        self.assertTrue(self.line("own"))
        self.assertEqual(clh.account_in_use(self.ws), self.own)

    def test_a_late_reading_after_a_move_proved_by_a_match_is_not_filed_under_the_new_account(self):
        self.adopted_by_matching_the_record()
        self.assertFalse(self.line("team"), "sent before the move, answered after")
        self.assertFalse(self.line("team", five=False), "whichever windows it carries")
        rec = self.rec()
        self.assertEqual((rec["account"], rec["utilization_7d"], rec["resets_at_7d"]),
                         (self.own, 0.2, qr.iso(RESETS["own"][1])))
        self.assertEqual(list(rec["accounts"]), [self.own], "and under no other key either")
        self.assertEqual(clh.account_in_use(self.ws), self.own, "the move stays proved")
        self.assertTrue(self.line("own"), "its own readings are still filed")
        self.sign_in(self.folder, TEAM)                      # its kept windows are still the new account's
        self.assertFalse(self.line("own"))
        self.assertTrue(self.line("team"), "so a real move back is proved by a reading that differs")
        self.assertEqual(self.rec()["account"], self.team)

    def test_long_after_such_a_move_other_windows_are_the_sessions_own_as_on_the_ordinary_path(self):
        self.adopted_by_matching_the_record()
        self.clock += int(clh.MOVE_SETTLE_S) + 60
        self.assertTrue(self.line("team"))

    def test_a_window_of_the_account_left_that_the_matching_reading_lacks_is_kept(self):
        self.assertTrue(qr.record_statusline(self.ws, _reading("own", 0), now=T0, config_dir=self.elsewhere,
                                             core_dir=self.folder))
        self.launch()
        with mock.patch.dict(os.environ, CORE_ENV):
            only_five = _reading("team", 1)
            del only_five["rate_limits"]["seven_day"]
            clh.observe_session_use(self.ws, only_five, now=self.clock)
        self.sign_in(self.folder, OWN)
        self.assertEqual([self.line("own", five=False) for _ in range(3)], [False, False, True],
                         "no window shared with the account left: nothing to wait for")
        use = json.loads((self.ws / "state" / clh.SIGNIN_USE_FILE).read_text())
        self.assertEqual(use["left"], {"five_hour": RESETS["team"][0]})
        self.assertFalse(self.line("team"))

    def test_a_five_hour_window_alone_never_proves_a_move(self):
        """Both accounts' 5-hour windows end together; the session stays on the first account."""
        together = {"own": (RESETS["team"][0], RESETS["own"][1])}
        with mock.patch.dict(RESETS, together):
            self.assertTrue(qr.record_statusline(self.ws, _reading("own", 0), now=T0, config_dir=self.elsewhere,
                                                 core_dir=self.folder))
            self.launch()
            self.sign_in(self.folder, OWN)
            self.assertEqual([self.line("team", seven=False) for _ in range(5)], [False] * 5)
        self.assertEqual(clh.account_in_use(self.ws), self.team)
        with mock.patch.dict(os.environ, CORE_ENV):
            self.assertEqual(clh.session_account_change(self.ws), (self.team, self.own, clh.LIKELY))
        self.assertEqual(self.rec()["accounts"][self.own]["utilization_5h"], 0.05, "the new account keeps its own")

    def test_a_week_both_accounts_share_never_proves_a_move(self):
        """Both accounts' weeks end together and no 5-hour window is read; the session stays on the first."""
        together = {"own": (RESETS["own"][0], RESETS["team"][1])}
        with mock.patch.dict(RESETS, together):
            self.assertTrue(qr.record_statusline(self.ws, _reading("own", 0), now=T0, config_dir=self.elsewhere,
                                                 core_dir=self.folder))
            self.launch()
            self.assertTrue(self.line("team", five=False))
            self.sign_in(self.folder, OWN)
            self.assertEqual([self.line("team", five=False) for _ in range(5)], [False] * 5)
            self.clock += int(clh.MOVE_SETTLE_S) + 60        # long after: still nothing tells the two apart
            self.assertEqual([self.line("team", five=False) for _ in range(3)], [False] * 3)
        self.assertEqual(clh.account_in_use(self.ws), self.team)
        with mock.patch.dict(os.environ, CORE_ENV):
            self.assertEqual(clh.session_account_change(self.ws), (self.team, self.own, clh.LIKELY))
        self.assertEqual(self.rec()["accounts"][self.own]["utilization_7d"], 0.2, "the new account keeps its own")
        self.assertEqual((self.rec()["account"], self.rec()["utilization_7d"]), (self.team, 0.99))

    def test_a_week_the_record_keeps_for_both_accounts_never_proves_a_move(self):
        """No reading of this session before the switch, but the record knows both accounts' weeks end together."""
        together = {"own": (RESETS["own"][0], RESETS["team"][1])}
        with mock.patch.dict(RESETS, together):
            self.assertTrue(qr.record_statusline(self.ws, _reading("own", 0), now=T0, config_dir=self.elsewhere,
                                                 core_dir=self.folder))
            self.assertTrue(qr.record_statusline(self.ws, _reading("team", 0), now=T0, config_dir=self.folder,
                                                 core_dir=self.folder))
            self.launch()
            self.sign_in(self.folder, OWN)
            self.assertEqual([self.line("team", five=False) for _ in range(3)], [False] * 3)
            self.clock += int(clh.MOVE_SETTLE_S) + 60
            self.assertEqual([self.line("team", five=False) for _ in range(3)], [False] * 3)
        self.assertEqual(clh.account_in_use(self.ws), self.team)
        self.assertEqual(self.rec()["accounts"][self.own]["utilization_7d"], 0.2)

    def test_a_record_that_keeps_no_week_for_the_new_account_proves_nothing(self):
        self.assertTrue(qr.record_statusline(self.ws, _reading("own", 0, seven=False), now=T0,
                                             config_dir=self.elsewhere, core_dir=self.folder))
        self.launch()
        self.sign_in(self.folder, OWN)
        self.assertEqual([self.line("own") for _ in range(4)], [False] * 4)
        self.assertEqual(clh.account_in_use(self.ws), self.team)

    def test_finished_requests_on_the_old_windows_stay_likely(self):
        self.assertTrue(qr.record_statusline(self.ws, _reading("own", 0), now=T0, config_dir=self.elsewhere,
                                             core_dir=self.folder))
        self.launch()
        self.assertTrue(self.line("team"))
        self.sign_in(self.folder, OWN)
        for _ in range(4):
            self.assertFalse(self.line("team"))
        with mock.patch.dict(os.environ, CORE_ENV):
            self.assertEqual(clh.session_account_change(self.ws), (self.team, self.own, clh.LIKELY))


    def test_a_record_that_cannot_be_read_proves_nothing(self):
        self.launch()
        self.sign_in(self.folder, OWN)
        (self.ws / "state" / "quota-state.json").write_text("not json")
        for _ in range(4):
            self.assertFalse(self.line("own"))
        with mock.patch.dict(os.environ, CORE_ENV):
            self.assertEqual(clh.session_account_change(self.ws), (self.team, self.own, clh.LIKELY))
        (self.ws / "state" / "quota-state.json").write_text(json.dumps({"accounts": []}))
        self.assertFalse(self.line("own"), "a record that names no such account says nothing either")


class Unread(Moves):
    """What cannot be read changes nothing: each reader answers as it did before it asked."""

    def test_the_block_is_served_as_before_when_the_cores_move_cannot_be_read(self):
        self.on_team_with_its_report()
        with mock.patch.object(clh, "between_accounts", side_effect=OSError):
            self.assertEqual(self.served()["weekly_scoped"][0]["used_pct"], 100.0)

    def test_no_fetch_is_owed_when_the_move_cannot_be_read(self):
        with mock.patch.object(clh, "session_moved_at", side_effect=OSError):
            self.assertIsNone(qr.moved_at(self.ws))
            self.assertIsNone(ur.owed(self.ws, {}))

    def test_a_report_is_kept_when_its_windows_cannot_be_compared(self):
        held = qr.record_from_usage_report({"source": "statusline"}, qr.lanes_from_usage_report(_report("team", 100)),
                                           T0, 1800)
        with mock.patch.object(clh, "windows_apart", side_effect=OSError):
            out = qr.record_from_statusline(held, _reading("own", 1), T0 + 10, now=T0 + 10)
        self.assertEqual(out["usage_report"], held["usage_report"])
        self.assertFalse(qr.report_of_another_account(held["usage_report"], None, T0))
        self.assertFalse(qr.report_of_another_account(None, RESETS["own"][1], T0))


class StaysOnItsLaunchAccount(Moves):
    STORED = True

    def test_a_session_held_on_its_launch_account_still_files_under_it(self):
        self.on_team_with_its_report()
        self.sign_in(self.folder, OWN)
        self.assertTrue(self.line("team"))
        rec = self.rec()
        self.assertEqual((rec["account"], list(rec["accounts"])), (self.team, [self.team]))
        self.assertEqual(rec["identity"]["organization"], "Team Org")
        self.assertEqual(self.served()["weekly_scoped"][0]["used_pct"], 100.0)

    def test_another_login_never_changes_the_cores_numbers(self):
        self.on_team_with_its_report()
        self.assertTrue(qr.record_statusline(self.ws, _reading("own", 0), now=self.clock + 5,
                                             config_dir=self.elsewhere, core_dir=self.folder))
        rec = self.rec()
        self.assertEqual((rec["account"], rec["utilization_7d"]), (self.team, 0.99))
        self.assertEqual(rec["accounts"][self.own]["utilization_7d"], 0.2)


class UsageReport(Moves):
    def moved_to_own(self):
        """`own` holds a fresh report of its own, read while the session was still on `team`."""
        self.assertTrue(self.report("own", fable=15, folder=self.elsewhere))
        self.on_team_with_its_report()
        self.sign_in(self.folder, OWN)
        self.line("team")
        self.assertTrue(self.line("own", five=False))

    def test_a_report_read_before_the_move_is_not_served(self):
        self.moved_to_own()
        self.assertIn("usage_report", self.rec(), "kept, and still within its own freshness bound")
        block = self.served()
        self.assertEqual(block["seven_day"]["used_pct"], 20.0)
        self.assertNotIn("weekly_scoped", block)
        self.assertNotIn("five_hour", block, "its session row is not served either")

    def test_one_is_fetched_at_the_move_whatever_the_interval_and_then_served(self):
        self.moved_to_own()
        path = ur._state_path(self.ws, self.own)
        ur._write_state(path, {"next_at": self.clock + 500, "failures": 0})   # fetched a moment ago
        spawned, fetched = [], []

        def fetcher(binary, config_dir):
            fetched.append(config_dir)
            return _report("own", fable=16)

        with mock.patch.dict(os.environ, CORE_ENV):
            self.assertTrue(ur.maybe_spawn(self.ws, self.folder, now=self.clock + 1, environ=BINARY,
                                           spawn=spawned.append))
            self.assertEqual(ur.run_once(self.ws, self.folder, "/bin/claude-test", now=self.clock + 2,
                                         fetcher=fetcher, environ={}), "recorded")
            self.assertFalse(ur.maybe_spawn(self.ws, self.folder, now=self.clock + 3, environ=BINARY,
                                            spawn=spawned.append), "once per move")
            self.assertEqual(ur.run_once(self.ws, self.folder, "/bin/claude-test", now=self.clock + 4,
                                         fetcher=fetcher, environ={}), "not_due")
        self.assertEqual((len(spawned), fetched), (1, [self.folder]))
        self.clock += 2
        block = self.served()
        self.assertEqual(block["weekly_scoped"], [{"model": "Fable", "used_pct": 16.0,
                                                   "resets_at": RESETS["own"][1]}])
        self.assertEqual(block["five_hour"], {"used_pct": 5.0, "resets_at": RESETS["own"][0]})

    def test_a_failed_fetch_at_the_move_is_not_tried_again_before_its_backoff(self):
        self.moved_to_own()
        ur._write_state(ur._state_path(self.ws, self.own), {"next_at": self.clock + 500, "failures": 0})
        with mock.patch.dict(os.environ, CORE_ENV):
            self.assertEqual(ur.run_once(self.ws, self.folder, "/bin/claude-test", now=self.clock + 2,
                                         fetcher=lambda *_: None, environ={}), "failed")
            self.assertFalse(ur.maybe_spawn(self.ws, self.folder, now=self.clock + 3, environ=BINARY,
                                            spawn=lambda cmd: self.fail("spawned again")))

    def test_no_session_that_stayed_put_fetches_early(self):
        self.on_team_with_its_report()
        ur._write_state(ur._state_path(self.ws, self.team), {"next_at": self.clock + 500, "failures": 0})
        with mock.patch.dict(os.environ, CORE_ENV):
            self.assertFalse(ur.maybe_spawn(self.ws, self.folder, now=self.clock + 1, environ=BINARY,
                                            spawn=lambda cmd: self.fail("spawned")))

    def test_a_report_of_another_accounts_week_is_not_filed_beside_this_ones_window(self):
        self.on_team_with_its_report()
        self.assertFalse(self.report("own", fable=15), "read on a sign-in the folder does not name")
        self.assertEqual(self.rec()["usage_report"]["weekly_scoped"][0]["used_pct"], 100.0)

    def test_a_status_line_write_does_not_carry_another_accounts_report_across(self):
        held = qr.record_from_usage_report({"source": "statusline"}, qr.lanes_from_usage_report(_report("team", 100)),
                                           T0, 1800)
        same = qr.record_from_statusline(held, _reading("team", 1), T0 + 10, now=T0 + 10)
        self.assertEqual(same["usage_report"], held["usage_report"])
        other = qr.record_from_statusline(held, _reading("own", 1), T0 + 10, now=T0 + 10)
        self.assertNotIn("usage_report", other)

    def test_a_record_already_holding_two_accounts_numbers_serves_no_report_rows(self):
        mixed = qr.record_from_statusline({}, _reading("own", 1, five=False), T0 + 10, now=T0 + 10)
        mixed["usage_report"] = {**qr.lanes_from_usage_report(_report("team", 100)),
                                 "read_at": qr.iso(T0), "stale_after_s": 1800}
        block = qs.project(mixed, now=T0 + 20, scoped=True)
        self.assertEqual(block["seven_day"]["used_pct"], 20.0)
        self.assertNotIn("weekly_scoped", block)
        self.assertNotIn("five_hour", block)
        self.assertEqual(qs.scoped_lanes(mixed, now=T0 + 20), [])
        after = T0 + 20 + (RESETS["team"][1] - T0)           # that week over: nothing tells them apart
        mixed["usage_report"]["read_at"] = qr.iso(after - 5)
        self.assertEqual(qs.scoped_lanes(mixed, now=after), [], "its lanes have reset by then anyway")


if __name__ == "__main__":
    unittest.main()
