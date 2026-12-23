#!/usr/bin/env python3
"""A session that shares its Claude folder's sign-in is on whatever account that folder is signed in to.
After the sign-in changes under it, nothing it reports is filed or served until the folder has read the
same for the settle period and the session has finished a request after that. No account is concluded
from the usage windows a reading shows, so nothing kept per session can be wrong about the account.

Covers src/core_limit_hold.py (the rule), src/quota_record.py (what is filed), src/quota_status.py (what
is served) and the usage report fetcher's cadence. Two accounts share one email and differ in organisation.

Run: python3 tests/shared-signin-settle.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import importlib.util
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
SETTLE = int(clh.MOVE_SETTLE_S)
EMAIL = "person@example.com"
OLD = {"accountUuid": "11111111-0000-0000-0000-000000000001", "emailAddress": EMAIL,
       "organizationUuid": "aaaaaaaa-0000-0000-0000-000000000001", "organizationName": "Team Org",
       "organizationType": "claude_team"}
NEW = {**OLD, "organizationUuid": "bbbbbbbb-0000-0000-0000-000000000002", "organizationName": "Own Org",
       "organizationType": "claude_max"}
# `old` is at its weekly limit, `new` barely used; their windows end at their own times.
RESETS = {"old": (T0 + 2 * 3600, T0 + 6 * 3600), "new": (T0 + 4 * 3600, T0 + 3 * 86400)}
USED = {"old": (72, 99), "new": (5, 20)}
CORE = {"SUTANDO_CORE_SESSION": "1"}
BINARY = {"CLAUDE_CODE_EXECPATH": sys.executable}
REASON = {"v": 1, "state": "unconfirmed", "reason": "account_changed"}


def worker(n):
    return {"SUTANDO_WORKER_ID": f"w{n}", "SUTANDO_TMUX_SESSION": f"sutando-w{n}", "SUTANDO_CORE_SESSION": ""}


W1, W2, IDLE = worker(1), worker(2), worker(3)


def _iso(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def _reading(of, spent, five=True):
    (r5, r7), (u5, u7) = RESETS[of], USED[of]
    limits = {"seven_day": {"used_percentage": u7, "resets_at": r7}}
    if five:
        limits["five_hour"] = {"used_percentage": u5, "resets_at": r5}
    status = {"model": {"id": "claude-opus-5-5", "display_name": "Opus"}, "rate_limits": limits}
    if spent is not None:
        status["cost"] = {"total_api_duration_ms": spent}
    return status


def _report(of, fable):
    r5, r7 = RESETS[of]
    return {"rate_limits": {"limits": [
        {"kind": "weekly_all", "percent": USED[of][1], "resets_at": _iso(r7)},
        {"kind": "session", "percent": USED[of][0], "resets_at": _iso(r5)},
        {"kind": "weekly_scoped", "percent": fable, "resets_at": _iso(r7),
         "scope": {"model": {"display_name": "Fable"}}}]}}


class Sessions(unittest.TestCase):
    STORED = False  # no stored sign-in file: every session here shares the folder's sign-in

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.ws = root / "ws"
        (self.ws / "state").mkdir(parents=True)
        self.folder = self.label(OLD, root / "core")
        self.elsewhere = self.label(NEW, root / "elsewhere")
        if self.STORED:
            (Path(self.folder) / clh.STORED_SIGNIN).touch()
        for patch in (mock.patch.object(ca, "core_config_dir", return_value=self.folder),
                      mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": self.folder})):
            patch.start()
            self.addCleanup(patch.stop)
        self.old, self.new = ca.account_digest(OLD), ca.account_digest(NEW)
        self.spent: dict = {}

    def label(self, acct, folder=None):
        """Sign the folder in to `acct`: what its identity reads as from now on."""
        folder = Path(folder or self.folder)
        folder.mkdir(exist_ok=True)
        (folder / ".claude.json").write_text(json.dumps({"oauthAccount": acct}))
        return str(folder)

    def launch(self, *envs, at=T0 - 3600, on=None):
        for env in envs:
            seat = env.get("SUTANDO_TMUX_SESSION")
            clh.record_launch_account(self.ws, on or self.old, now=at, seat=seat,
                                      config_dir=self.folder if seat else None)

    def line(self, env, of, at, request=True, five=True, cost=True):
        """One status line render of a session at `at`, as the hook runs it: True when its reading was
        filed. `request` says a request finished since its last render (its request total grew)."""
        key = env.get("SUTANDO_TMUX_SESSION") or "core"
        self.spent[key] = self.spent.get(key, 1000) + (500 if request else 0)
        status = _reading(of, self.spent[key] if cost else None, five)
        with mock.patch.dict(os.environ, env):
            clh.observe_session_use(self.ws, status, now=at)
            return qr.record_statusline(self.ws, status, now=at, config_dir=self.folder, core_dir=self.folder)

    def rec(self):
        return json.loads((self.ws / "state" / "quota-state.json").read_text())

    def served(self, at):
        return qs.read(self.ws, now=at, scoped=True)

    def change(self, env=CORE):
        with mock.patch.dict(os.environ, env):
            return clh.session_account_change(self.ws)

    def unmixed(self):
        """No entry holds one account's name with the other account's numbers."""
        rec = self.rec()
        for key, of in ((self.old, "old"), (self.new, "new")):
            entry = rec["accounts"].get(key)
            if entry is not None:
                self.assertEqual((entry["utilization_7d"], entry["resets_at_7d"]),
                                 (USED[of][1] / 100, qr.iso(RESETS[of][1])), f"the {of} account's entry")
        top = "old" if rec["account"] == self.old else "new"
        self.assertEqual((rec["utilization_7d"], rec["identity"]["organization"]),
                         (USED[top][1] / 100, (OLD if top == "old" else NEW)["organizationName"]))

    def settled(self, env, at):
        """Past the settle period: the first render keeps the request total, the next finished request files."""
        first = self.line(env, "new", at)
        return first, self.line(env, "new", at + 30)


class TheMoveAsItHappened(Sessions):
    """Three active sessions and an idle one share a folder. It moves to the new account at t0, reads as
    the old one again from +1 s to +179 s, and the sessions are on the new account from their next request."""

    def test_nothing_is_misfiled_and_each_session_files_after_its_next_finished_request(self):
        self.launch(CORE, W1, W2, IDLE)
        for env in (CORE, W1, W2, IDLE):
            self.assertTrue(self.line(env, "old", T0 - 60))
        launched = {p.name: p.read_text() for p in (self.ws / "state").glob("core-launch-account*.json")}
        self.label(NEW)
        clh.observe_session_switch(self.ws, None, T0)                # the move at t0, seen by a session monitor
        self.label(OLD)

        late = self.line(W2, "old", T0 + 1)                          # the folder reads as old again from +1 s
        filed = [self.line(CORE, "new", T0 + 4), self.line(W1, "new", T0 + 17), self.line(W2, "new", T0 + 66),
                 self.line(W1, "new", T0 + 173)]
        self.assertEqual([late] + filed, [False] * 5, "the late reply, and the reading once filed under old")
        self.unmixed()
        self.assertEqual((self.rec()["account"], list(self.rec()["accounts"])), (self.old, [self.old]))
        self.assertIsNone(self.served(T0 + 173))
        self.assertEqual(qs.unknown(self.ws), REASON)
        self.label(NEW)                                              # +179 s: it settles on the new account
        self.assertFalse(self.line(CORE, "new", T0 + 180))
        self.assertFalse(self.line(IDLE, "old", T0 + 187, request=False), "idle: its old numbers, re-rendered")
        steady = T0 + 180 + SETTLE
        for at in range(T0 + 240, steady, 60):
            self.assertEqual([self.line(env, "new", at) for env in (CORE, W1, W2)], [False] * 3)
        self.assertEqual(list(self.rec()["accounts"]), [self.old], "nothing filed until the label held steady")
        self.assertIsNone(self.served(steady - 1))
        self.assertEqual(qs.unknown(self.ws), REASON)
        self.assertEqual(self.settled(W1, steady), (False, True), "a worker first: under the new account")
        self.unmixed()
        self.assertEqual(self.rec()["accounts"][self.new]["utilization_7d"], 0.2)
        self.assertIsNone(self.served(steady + 31), "the core itself is not confirmed yet")
        self.assertEqual(self.settled(CORE, steady + 40), (False, True))
        self.assertEqual(self.settled(W2, steady + 50), (False, True))
        self.unmixed()
        rec = self.rec()
        self.assertEqual((rec["account"], rec["identity"]["organization"]), (self.new, "Own Org"))
        self.assertEqual(self.served(steady + 90)["seven_day"], {"used_pct": 20.0, "resets_at": RESETS["new"][1]})
        self.assertIsNone(qs.unknown(self.ws))
        self.assertFalse(self.line(IDLE, "old", T0 + 1100, request=False), "still idle, still its old numbers")
        self.unmixed()
        self.assertTrue(self.line(IDLE, "new", T0 + 1162), "its first request since the move files, no restart")
        self.unmixed()
        self.assertEqual(rec["accounts"][self.old]["utilization_7d"], 0.99, "the account left keeps its own")
        now = {p.name: p.read_text() for p in (self.ws / "state").glob("core-launch-account*.json")}
        self.assertEqual(now, launched, "no session was restarted")
        for env in (CORE, W1, W2, IDLE):
            self.assertIsNone(self.change(env))

    def test_a_label_that_keeps_flipping_never_files(self):
        self.launch(CORE, W1)
        self.assertTrue(self.line(CORE, "old", T0 - 60))
        at = T0
        for turn in range(12):                                       # two hours, a flip every ten minutes
            self.label(NEW if turn % 2 == 0 else OLD)
            for _ in range(10):
                at += 60
                self.assertEqual((self.line(CORE, "new", at), self.line(W1, "new", at)), (False, False))
            self.assertIsNone(self.served(at))
            self.assertEqual(qs.unknown(self.ws), REASON)
        self.unmixed()
        self.assertEqual(list(self.rec()["accounts"]), [self.old])
        self.assertEqual(self.change()[2], clh.LIKELY)

    def test_a_state_file_left_stuck_by_an_earlier_version_recovers_on_the_next_requests(self):
        """On disk: the folder long on the new account, the session still recorded on the old one with the
        new account's windows kept as the old one's, and an entry under the old key with the new week."""
        self.launch(CORE)
        self.label(NEW)
        state = self.ws / "state"
        moved = T0 + 179
        (state / clh.SWITCH_FILE).write_text(json.dumps({clh._folder_key(self.folder): {
            "account": self.new, "gen": 40, "since": moved}}))
        week = {"seven_day": RESETS["new"][1]}
        (state / clh.SIGNIN_USE_FILE).write_text(json.dumps({
            "launched_at": T0 - 3600, "gen": 40, "to": self.new, "on": self.old, "left": week, "own": week,
            "grown": 54, "requests_ms": 900.0}))
        mixed = qr.record_from_statusline({}, _reading("new", 1, five=False), moved - 6, now=moved - 6)
        mixed["identity"] = ca.account_identity(OLD)
        (state / "quota-state.json").write_text(json.dumps({**mixed, "account": self.old,
                                                             "accounts": {self.old: mixed}}))
        later = moved + 12 * 3600
        self.assertEqual(self.change(), (self.old, self.new, clh.LIKELY))
        self.assertIsNone(self.served(later))
        self.assertEqual(self.settled(CORE, later), (False, True))
        rec = self.rec()
        self.assertEqual((rec["account"], rec["utilization_7d"], rec["identity"]["organization"]),
                         (self.new, 0.2, "Own Org"))
        self.assertIsNone(self.change())
        self.assertEqual(self.served(later + 31)["seven_day"]["used_pct"], 20.0)
        kept = json.loads((state / clh.SIGNIN_USE_FILE).read_text())
        self.assertFalse({"on", "left", "own"} & set(kept), "nothing is kept about which account a reading showed")


class TheRule(Sessions):
    def moved(self, *envs):
        self.launch(*(envs or (CORE,)))
        for env in envs or (CORE,):
            self.assertTrue(self.line(env, "old", T0 - 60))
        self.label(NEW)
        self.assertFalse(self.line((envs or (CORE,))[0], "new", T0))

    def test_the_period_is_one_constant_counted_from_the_labels_last_change(self):
        self.assertEqual(clh.MOVE_SETTLE_S, 15 * 60.0)
        self.moved()
        self.assertEqual(self.settled(CORE, T0 + SETTLE - 40), (False, False))
        self.assertEqual(self.settled(CORE, T0 + SETTLE), (False, True))

    def test_only_a_request_finished_after_the_period_counts(self):
        self.moved()
        self.assertFalse(self.line(CORE, "new", T0 + SETTLE - 1), "finished inside the period")
        for at in (5, 300, 3600):
            self.assertFalse(self.line(CORE, "new", T0 + SETTLE + at, request=False), "re-rendered, no request")
        self.assertEqual(self.change(), (self.old, self.new, clh.PENDING))
        self.assertTrue(self.line(CORE, "new", T0 + SETTLE + 3700))

    def test_a_render_with_no_request_total_confirms_nothing(self):
        self.moved()
        for at in (10, 60, 600):
            self.assertFalse(self.line(CORE, "new", T0 + SETTLE + at, cost=False))
        self.assertEqual(self.change()[2], clh.PENDING)

    def test_a_total_that_starts_over_is_counted_from_there(self):
        self.moved()
        self.assertFalse(self.line(CORE, "new", T0 + SETTLE + 5))
        self.spent["core"] = 0                                       # a new conversation
        self.assertFalse(self.line(CORE, "new", T0 + SETTLE + 10, request=False))
        self.assertTrue(self.line(CORE, "new", T0 + SETTLE + 20))

    def test_a_session_launched_after_the_change_has_nothing_to_wait_for(self):
        self.moved()
        self.launch(W1, at=T0 + 60, on=self.new)
        self.assertTrue(self.line(W1, "new", T0 + 61))
        self.unmixed()
        self.assertEqual(self.rec()["account"], self.new, "the folder's account, with its own numbers")
        self.assertIsNone(self.served(T0 + 62), "the core itself is not confirmed, so it is served nothing")
        self.assertIsNone(self.change(W1))

    def test_a_change_first_read_at_a_launch_did_not_happen_under_that_run(self):
        self.launch(CORE)
        self.assertTrue(self.line(CORE, "old", T0 - 60))
        self.label(NEW)                                              # nothing reads it before the relaunch
        self.launch(CORE, at=T0 + 30, on=self.new)
        clh.observe_session_switch(self.ws, None, T0 + 40)
        self.assertIsNone(self.change())
        self.assertEqual(clh.limit_account(self.ws), self.new)
        self.assertTrue(self.line(CORE, "new", T0 + 41))

    def test_a_sighting_that_cannot_be_stamped_costs_nothing(self):
        self.launch(CORE)
        first = clh.observe_session_switch(self.ws, None, T0)
        with mock.patch.object(clh, "write_status", side_effect=OSError):
            self.assertEqual(clh.observe_session_switch(self.ws, None, T0 + 60), first)
        self.assertEqual(clh.observe_session_switch(self.ws, None, T0 + 120), first, "the stamp is not returned")
        kept = json.loads((self.ws / "state" / clh.SWITCH_FILE).read_text())[clh._folder_key(self.folder)]
        self.assertEqual(kept["seen"], T0 + 120)

    def test_a_change_no_one_has_recorded_yet_files_nothing(self):
        self.launch(CORE)
        self.assertTrue(self.line(CORE, "old", T0 - 60))
        self.label(NEW)
        with mock.patch.dict(os.environ, CORE):
            self.assertFalse(qr.record_statusline(self.ws, _reading("new", 5), now=T0, config_dir=self.folder,
                                                  core_dir=self.folder))
        self.assertEqual(self.change(), (self.old, self.new, clh.PENDING))

    def test_the_account_in_use_is_the_folders_and_a_limit_shown_meanwhile_is_the_account_lefts(self):
        self.moved()
        self.assertEqual(clh.account_in_use(self.ws), self.new)
        self.assertEqual(clh.limit_account(self.ws), self.old, "its banner may predate the change")
        self.assertTrue(clh.between_accounts(self.ws))
        self.assertIsNone(clh.moved_at(self.ws))
        self.line(CORE, "new", T0 + 30)
        self.line(CORE, "new", T0 + 60)
        self.assertEqual((self.change()[2], clh.limit_account(self.ws)), (clh.LIKELY, self.new))
        self.settled(CORE, T0 + SETTLE)
        self.assertEqual((clh.limit_account(self.ws), clh.between_accounts(self.ws)), (self.new, False))
        self.assertEqual(clh.moved_at(self.ws), T0 + SETTLE + 30)

    def test_a_usage_limit_is_filed_under_neither_account_until_the_session_is_confirmed(self):
        self.moved()
        with mock.patch.dict(os.environ, CORE):
            self.assertFalse(qr.record_rate_limit(self.ws, now=T0 + 5, config_dir=self.folder, core_dir=self.folder))
            self.settled(CORE, T0 + SETTLE)
            self.assertTrue(qr.record_rate_limit(self.ws, now=T0 + SETTLE + 60, config_dir=self.folder,
                                                 core_dir=self.folder))
        rec = self.rec()
        self.assertEqual((rec["account"], rec["limit_state"]), (self.new, "rejected"))
        self.assertEqual(rec["accounts"][self.old]["limit_state"], "allowed")

    def test_a_worker_confirmed_before_the_core_files_the_folders_account_with_its_own_numbers(self):
        self.moved(CORE, W1)
        self.assertEqual(self.settled(W1, T0 + SETTLE), (False, True))
        self.unmixed()
        rec = self.rec()
        self.assertEqual((rec["account"], rec["utilization_7d"]), (self.new, 0.2))
        self.assertEqual(rec["accounts"][self.old]["utilization_7d"], 0.99)
        self.assertIsNone(self.served(T0 + SETTLE + 31), "the core's own tab waits for the core")

    def test_a_flip_and_back_that_nothing_observed_is_not_seen(self):
        """The rule's limit: a change is known only once a status line or a monitor has read it."""
        self.launch(CORE)
        self.assertTrue(self.line(CORE, "old", T0 - 60))
        self.label(NEW)
        self.label(OLD)
        self.assertIsNone(self.change())

    def test_the_status_line_names_the_folders_account_once_confirmed(self):
        import statusline_config as cfg
        spec = importlib.util.spec_from_file_location("statusline_record_settle", SCRIPTS / "statusline-record.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.moved()
        with mock.patch.object(cfg, "workspace", return_value=self.ws), mock.patch.dict(os.environ, CORE):
            self.assertEqual(mod._account_label(), f"{EMAIL} · Team Org · next request uses {EMAIL} · Own Org")
            self.settled(CORE, T0 + SETTLE)
            self.assertEqual(mod._account_label(), f"{EMAIL} · Own Org")


class Kept(Sessions):
    """What held before this rule and still does."""

    def test_another_login_never_changes_the_cores_numbers(self):
        self.launch(CORE)
        self.assertTrue(self.line(CORE, "old", T0 - 60))
        self.assertTrue(qr.record_statusline(self.ws, _reading("new", 0), now=T0, config_dir=self.elsewhere,
                                             core_dir=self.folder))
        rec = self.rec()
        self.assertEqual((rec["account"], rec["utilization_7d"]), (self.old, 0.99))
        self.assertEqual(rec["accounts"][self.new]["utilization_7d"], 0.2)

    def test_a_session_whose_folder_never_changed_files_as_before(self):
        self.launch(CORE)
        self.assertTrue(self.line(CORE, "old", T0 - 60))
        self.assertFalse((self.ws / "state" / clh.SIGNIN_USE_FILE).exists(), "nothing is kept for it")
        self.assertIsNone(self.change())
        self.assertEqual(clh.account_in_use(self.ws), self.old)

    def test_a_report_and_a_week_that_end_at_different_times_never_share_an_entry(self):
        self.launch(CORE)
        self.assertTrue(self.line(CORE, "old", T0 - 60))
        with mock.patch.dict(os.environ, CORE):
            self.assertFalse(qr.record_usage_report(self.ws, _report("new", 15), 1800, now=T0 - 50,
                                                    config_dir=self.folder, core_dir=self.folder))
            self.assertTrue(qr.record_usage_report(self.ws, _report("old", 100), 1800, now=T0 - 40,
                                                   config_dir=self.folder, core_dir=self.folder))
        held = self.rec()
        other = qr.record_from_statusline(held, _reading("new", 1), T0, now=T0)
        self.assertNotIn("usage_report", other)
        mixed = {**other, "usage_report": held["usage_report"]}
        self.assertNotIn("weekly_scoped", qs.project(mixed, now=T0 + 5, scoped=True))

    def test_a_report_read_before_the_session_was_confirmed_is_not_served_and_one_is_fetched(self):
        self.assertTrue(qr.record_usage_report(self.ws, _report("new", 15), 1800, now=T0 + SETTLE - 60,
                                               config_dir=self.elsewhere, core_dir=self.folder))
        self.launch(CORE)
        self.assertTrue(self.line(CORE, "old", T0 - 60))
        self.label(NEW)
        self.line(CORE, "new", T0, five=False)
        self.line(CORE, "new", T0 + SETTLE, five=False)
        self.assertTrue(self.line(CORE, "new", T0 + SETTLE + 30, five=False))
        at = T0 + SETTLE + 31
        self.assertIn("usage_report", self.rec(), "kept, and within its own freshness bound")
        block = self.served(at)
        self.assertEqual(block["seven_day"]["used_pct"], 20.0)
        self.assertNotIn("weekly_scoped", block)
        self.assertNotIn("five_hour", block)
        ur._write_state(ur._state_path(self.ws, self.new), {"next_at": at + 500, "failures": 0})
        spawned = []
        with mock.patch.dict(os.environ, CORE):
            self.assertTrue(ur.maybe_spawn(self.ws, self.folder, now=at, environ=BINARY, spawn=spawned.append))
            self.assertEqual(ur.run_once(self.ws, self.folder, "/bin/claude-test", now=at + 1,
                                         fetcher=lambda *_: _report("new", 16), environ={}), "recorded")
            self.assertFalse(ur.maybe_spawn(self.ws, self.folder, now=at + 2, environ=BINARY, spawn=spawned.append))
        block = self.served(at + 3)
        self.assertEqual(block["weekly_scoped"], [{"model": "Fable", "used_pct": 16.0, "resets_at": RESETS["new"][1]}])
        self.assertEqual(block["five_hour"], {"used_pct": 5.0, "resets_at": RESETS["new"][0]})


class Held(Sessions):
    """A folder with a stored sign-in file: a running session keeps the account it launched with."""

    STORED = True

    def test_a_held_session_files_under_its_launch_account_at_once_and_for_good(self):
        self.launch(CORE)
        self.assertTrue(self.line(CORE, "old", T0 - 60))
        self.label(NEW)
        for at in (T0 + 1, T0 + 600, T0 + SETTLE + 600):
            self.assertTrue(self.line(CORE, "old", at))
        rec = self.rec()
        self.assertEqual((rec["account"], list(rec["accounts"]), rec["identity"]["organization"]),
                         (self.old, [self.old], "Team Org"))
        self.assertEqual(self.change(), (self.old, self.new, clh.HELD))
        self.assertEqual((clh.account_in_use(self.ws), clh.limit_account(self.ws)), (self.old, self.old))
        self.assertFalse(clh.between_accounts(self.ws))
        self.assertIsNone(clh.moved_at(self.ws))
        self.assertEqual(self.served(T0 + SETTLE + 601)["seven_day"]["used_pct"], 99.0)
        self.assertIsNone(qs.unknown(self.ws))
        self.assertFalse((self.ws / "state" / clh.SIGNIN_USE_FILE).exists())


if __name__ == "__main__":
    unittest.main()
