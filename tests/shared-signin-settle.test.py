#!/usr/bin/env python3
"""A session that shares its Claude folder's sign-in is on whatever account that folder is signed in to.
After the sign-in changes under it, nothing it reports is filed or served until it is confirmed there:
the folder has read the same for the settle period, and the session's transcript records a served reply
to the newest request it started, and that one started after that. The settle period only withholds; a
finished request proves no account, and neither does a window. What cannot be tied to its own request, a
limit included, is withheld, and so is a reading whose windows contradict the folder's account.

Covers src/core_limit_hold.py (the rule), src/quota_record.py (what is filed), src/quota_status.py (what
is served) and the usage report fetcher's cadence. Two accounts share one email and differ in organisation.

Run: python3 tests/shared-signin-settle.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ
from _helpers.launch_seat import seat_env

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
    STARTS = True   # the CLI's transcript records when each request started

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ws = self.root / "ws"
        (self.ws / "state").mkdir(parents=True)
        self.folder = self.label(OLD, self.root / "core")
        self.elsewhere = self.label(NEW, self.root / "elsewhere")
        if self.STORED:
            (Path(self.folder) / clh.STORED_SIGNIN).touch()
        for patch in (mock.patch.object(ca, "core_config_dir", return_value=self.folder),
                      mock.patch.dict(os.environ, seat_env(self.folder))):
            patch.start()
            self.addCleanup(patch.stop)
        self.old, self.new = ca.account_digest(OLD), ca.account_digest(NEW)
        self.spent, self.asked, self.tip = {}, 0, {}

    def label(self, acct, folder=None):
        """Sign the folder in to `acct`: what its identity reads as from now on."""
        folder = Path(folder or self.folder)
        folder.mkdir(exist_ok=True)
        (folder / ".claude.json").write_text(json.dumps({"oauthAccount": acct}))
        return str(folder)

    def launch(self, *envs, at=T0 - 3600, on=None, read_first=True):
        """A session is launched. As on a host in use, the folder's sign-in has been read before
        (`read_first`): the switch record exists, and the launch finds its history."""
        for env in envs:
            seat = env.get("SUTANDO_TMUX_SESSION")
            if read_first:
                clh.observe_switch(self.ws, self.folder, None, at - 1)
            clh.record_launch_account(self.ws, on or self.old, now=at, seat=seat,
                                      config_dir=self.folder if seat else None)

    def transcript(self, env):
        return self.root / f"transcript-{env.get('SUTANDO_TMUX_SESSION') or env.get('NAME') or 'core'}.jsonl"

    def asks(self, env, at, answered=None, error=False):
        """The session starts a request at `at` and returns its id; it is answered at `answered`."""
        self.asked += 1
        rid = f"req-{self.asked}"
        if self.STARTS:
            self.write(env, {"type": "api-request", "id": rid, "timestamp": _iso(at)})
        if answered is not None:
            self.answer(env, rid, answered, error)
        return rid

    def answer(self, env, rid, at, error=False):
        """A served reply names its request; a failure, as the CLI writes it, names none."""
        row = {"type": "assistant", "timestamp": _iso(at), "isApiErrorMessage": error,
               "message": {"model": "<synthetic>" if error else "claude-opus-5-5", "content": []}}
        self.write(env, row if error else {**row, "requestRef": rid})

    def write(self, env, row):
        with open(self.transcript(env), "a") as fh:
            fh.write(json.dumps(row) + "\n")

    def chained(self, env, row):
        """A conversation entry as the CLI writes it: its own id, and its parent's."""
        key = str(self.transcript(env))
        self.asked += 1
        row = {**row, "uuid": f"entry-{self.asked}", "parentUuid": self.tip.get(key)}
        self.tip[key] = row["uuid"]
        self.write(env, row)
        return row["uuid"]

    def prompts(self, env, at):
        """A turn begins at `at`."""
        return self.chained(env, {"type": "user", "timestamp": _iso(at), "message": {"content": "carry on"}})

    def fails(self, env, at, text="You've hit your weekly limit · resets 10pm (America/Los_Angeles)"):
        """The turn under way ends at `at` on a usage limit."""
        return self.chained(env, {"type": "assistant", "timestamp": _iso(at), "isApiErrorMessage": True,
                                  "error": "rate_limit", "message": {"model": "<synthetic>",
                                                                     "content": [{"type": "text", "text": text}]}})

    def line(self, env, of, at, request=True, five=True, cost=True, started=None):
        """One status line render of a session at `at`, as the hook runs it: True when its reading was
        filed. `request`: a request it started at `started` (default: a second ago) was just answered."""
        key = env.get("SUTANDO_TMUX_SESSION") or env.get("NAME") or "core"
        if request:
            self.asks(env, at - 1 if started is None else started, answered=at)
        self.spent[key] = self.spent.get(key, 1000) + (500 if request else 0)
        status = {**_reading(of, self.spent[key] if cost else None, five), "transcript_path": str(self.transcript(env))}
        with mock.patch.dict(os.environ, env):
            clh.observe_session_use(self.ws, status, now=at)
            return qr.record_statusline(self.ws, status, now=at, config_dir=self.folder, core_dir=self.folder)

    def limit(self, env, at):
        with mock.patch.dict(os.environ, env):
            return qr.record_rate_limit(self.ws, now=at, config_dir=self.folder, core_dir=self.folder,
                                        transcript=str(self.transcript(env)))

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
                self.assertEqual(entry["limit_state"], "allowed", f"the {of} account's entry")
        top = "old" if rec["account"] == self.old else "new"
        self.assertEqual((rec["utilization_7d"], rec["identity"]["organization"]),
                         (USED[top][1] / 100, (OLD if top == "old" else NEW)["organizationName"]))

    def moved(self, *envs, at=T0):
        """Sessions on the old account; the folder then signs in to the new one, which the first one reads."""
        envs = envs or (CORE,)
        self.launch(*envs)
        for env in envs:
            self.assertTrue(self.line(env, "old", at - 60))
        self.label(NEW)
        self.assertFalse(self.line(envs[0], "new", at))


class TheMoveAsItHappened(Sessions):
    """Three active sessions and an idle one share a folder. It moves to the new account at t0, reads as
    the old one again from +1 s to +179 s, and the sessions are on the new account from their next request."""

    def test_nothing_is_misfiled_and_each_session_files_after_a_request_started_once_it_settled(self):
        self.launch(CORE, W1, W2, IDLE)
        for env in (CORE, W1, W2, IDLE):
            self.assertTrue(self.line(env, "old", T0 - 60))
        launched = {p.name: p.read_text() for p in (self.ws / "state").glob("core-launch-account*.json")}
        self.label(NEW)
        clh.observe_session_switch(self.ws, None, T0)                # the move at t0, seen by a session monitor
        self.label(OLD)

        late = self.line(W2, "old", T0 + 1, started=T0 - 5)          # the folder reads as old again from +1 s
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
        self.assertTrue(self.line(W1, "new", steady + 5), "a worker first: a request started after the period")
        self.unmixed()
        self.assertEqual(self.rec()["account"], self.old, "the core is not confirmed: the top level stays")
        self.assertIsNone(self.served(steady + 6))
        self.assertEqual(qs.unknown(self.ws), REASON)
        self.assertTrue(self.line(CORE, "new", steady + 40))
        self.assertTrue(self.line(W2, "new", steady + 50))
        self.unmixed()
        rec = self.rec()
        self.assertEqual((rec["account"], rec["identity"]["organization"]), (self.new, "Own Org"))
        self.assertEqual(self.served(steady + 90)["seven_day"], {"used_pct": 20.0, "resets_at": RESETS["new"][1]})
        self.assertIsNone(qs.unknown(self.ws))
        self.assertFalse(self.line(IDLE, "old", T0 + 1100, request=False), "still idle, still its old numbers")
        self.assertTrue(self.line(IDLE, "new", T0 + 1162), "its first request since the move files, no restart")
        self.unmixed()
        self.assertEqual(self.rec()["accounts"][self.old]["utilization_7d"], 0.99, "the account left keeps its own")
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

    def stuck(self):
        """On disk: the folder long on the new account, the session still recorded on the old one with the
        new account's windows kept as the old one's, and an entry under the old key with the new week."""
        self.launch(CORE, read_first=False)                          # launched before records kept a history id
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
        return moved + 12 * 3600

    def test_a_session_left_stuck_by_an_earlier_version_files_nothing_wrong_and_recovers_with_no_relaunch(self):
        """Its launch found no history id: it is adopted, and confirmed by a request of its own after the
        wait. The week the mixed entry holds cannot be told from the account left's, and stays out."""
        later = self.stuck()
        self.assertEqual(self.change(), (self.old, self.new, clh.PENDING), "what it kept names no change of now")
        self.assertIsNone(self.served(later))
        before = self.rec()
        self.assertFalse(self.line(CORE, "new", later))
        self.assertFalse(self.line(CORE, "new", later + SETTLE + 5, request=False))
        self.assertEqual(self.rec(), before, "the mixed entry is left as it is, and never served")
        self.assertIsNone(self.served(later + SETTLE + 6))
        self.assertEqual(qs.unknown(self.ws), REASON)
        self.assertTrue(self.line(CORE, "new", later + SETTLE + 60))
        rec = self.rec()
        self.assertEqual((rec["account"], rec["resets_at_5h"]), (self.new, qr.iso(RESETS["new"][0])))
        self.assertNotIn("resets_at_7d", rec["accounts"][self.new], "left out: it is what the old entry shows")
        self.assertIsNone(self.change())
        self.launch(CORE, at=later + 11 * SETTLE, on=self.new)       # a launch files the week too
        self.assertTrue(self.line(CORE, "new", later + 11 * SETTLE + 5))
        rec = self.rec()
        self.assertEqual((rec["account"], rec["utilization_7d"], rec["identity"]["organization"]),
                         (self.new, 0.2, "Own Org"))
        self.assertIsNone(self.change())
        self.assertEqual(self.served(later + 11 * SETTLE + 6)["seven_day"]["used_pct"], 20.0)
        kept = json.loads((self.ws / "state" / clh.SIGNIN_USE_FILE).read_text())
        self.assertFalse({"on", "left", "own"} & set(kept), "nothing an earlier version concluded is kept")


class NoRequestStarts(Sessions):
    """A transcript that records no request starts: nothing ties a reading to when it was asked."""

    STARTS = False

    def test_such_a_session_stays_unconfirmed_and_is_told_why(self):
        self.moved()
        for at in (SETTLE + 5, SETTLE + 60, 3 * SETTLE):
            self.assertFalse(self.line(CORE, "new", T0 + at))
        self.assertEqual(self.change()[2], clh.LIKELY)
        self.assertEqual(list(self.rec()["accounts"]), [self.old])
        self.assertIsNone(self.served(T0 + 3 * SETTLE))
        self.assertEqual(qs.unknown(self.ws), REASON)
        self.assertFalse(self.limit(CORE, T0 + 3 * SETTLE + 5))

    def test_one_nothing_changed_under_files_as_before(self):
        self.launch(CORE)
        self.assertTrue(self.line(CORE, "old", T0 - 60))
        self.assertTrue(self.limit(CORE, T0 - 50))


class NotProofOfAnAccount(Sessions):
    """What a finished request, a settled label and a window do not prove."""

    def test_a_request_started_on_the_old_account_that_finishes_after_the_period_is_not_filed(self):
        self.moved()
        early = self.asks(CORE, T0 - 30)                             # in flight across the move
        self.assertFalse(self.line(CORE, "new", T0 + SETTLE + 5, request=False))
        self.answer(CORE, early, T0 + SETTLE + 60)                   # and answered only now
        self.spent["core"] += 500
        self.assertFalse(self.line(CORE, "old", T0 + SETTLE + 61, request=False), "the old account's answer")
        self.assertEqual(self.change()[2], clh.PENDING)
        self.unmixed()
        self.assertEqual(list(self.rec()["accounts"]), [self.old])
        self.assertIsNone(self.served(T0 + SETTLE + 62))
        self.assertTrue(self.line(CORE, "new", T0 + SETTLE + 90), "a request started after the period does")

    def test_a_late_limit_error_of_the_old_account_after_the_period_marks_no_account(self):
        self.moved()
        self.asks(CORE, T0 - 30, answered=T0 + SETTLE + 60)          # the old account's reply, late
        self.spent["core"] += 500
        self.assertFalse(self.line(CORE, "old", T0 + SETTLE + 61, request=False))
        self.asks(CORE, T0 - 20, answered=T0 + SETTLE + 70, error=True)
        self.assertFalse(self.limit(CORE, T0 + SETTLE + 70), "the session is not confirmed")
        self.unmixed()

    def test_a_delayed_failure_of_the_old_account_after_a_new_request_started_marks_no_account(self):
        """Confirmed on the new account, a new request under way, then the old account's failure arrives."""
        self.moved()
        early = self.asks(CORE, T0 - 20)                             # the old account's, in flight across the move
        self.assertTrue(self.line(CORE, "new", T0 + SETTLE + 5))
        self.assertIsNone(self.change(), "confirmed")
        self.asks(CORE, T0 + SETTLE + 20)                            # the newest start is the new account's
        self.answer(CORE, early, T0 + SETTLE + 25, error=True)
        self.assertFalse(self.limit(CORE, T0 + SETTLE + 25), "a failure names no request: it is filed nowhere")
        self.unmixed()
        self.assertEqual((self.rec()["account"], self.rec()["limit_state"]), (self.new, "allowed"))

    def test_a_run_launched_after_the_change_files_its_limit_at_once(self):
        self.moved()
        self.assertTrue(self.line(CORE, "new", T0 + SETTLE + 5))
        self.assertFalse(self.limit(CORE, T0 + SETTLE + 60), "nothing ties it to a request of this account")
        self.launch(CORE, at=T0 + SETTLE + 100, on=self.new)
        self.assertTrue(self.line(CORE, "new", T0 + SETTLE + 110))
        self.assertTrue(self.limit(CORE, T0 + SETTLE + 120))
        self.assertEqual((self.rec()["account"], self.rec()["limit_state"]), (self.new, "rejected"))
        self.assertEqual(self.rec()["accounts"][self.old]["limit_state"], "allowed")

    def test_a_reading_while_the_newest_request_is_unanswered_is_not_filed(self):
        self.moved()
        self.assertTrue(self.line(CORE, "new", T0 + SETTLE + 5))
        self.asks(CORE, T0 + SETTLE + 20)                            # under way
        self.assertFalse(self.line(CORE, "new", T0 + SETTLE + 21, request=False))
        self.assertTrue(self.line(CORE, "new", T0 + SETTLE + 40), "the newest one, answered")

    def test_an_older_request_that_answers_last_ties_no_reading_to_the_newest(self):
        self.moved()
        early = self.asks(CORE, T0 - 30)                             # in flight across the move
        self.asks(CORE, T0 + SETTLE + 5)
        self.answer(CORE, early, T0 + SETTLE + 10)                   # answers after a later one started
        self.assertFalse(self.line(CORE, "new", T0 + SETTLE + 11, request=False))
        self.assertIsNotNone(self.change())

    def test_with_two_sessions_one_late_old_answer_touches_neither_entry(self):
        self.moved(CORE, W1)
        self.assertTrue(self.line(W1, "new", T0 + SETTLE + 5))
        self.asks(CORE, T0 - 30, answered=T0 + SETTLE + 60)
        self.spent["core"] += 500
        self.assertFalse(self.line(CORE, "old", T0 + SETTLE + 61, request=False))
        self.asks(CORE, T0 - 20, answered=T0 + SETTLE + 70, error=True)
        self.assertFalse(self.limit(CORE, T0 + SETTLE + 70))
        self.unmixed()
        rec = self.rec()
        self.assertEqual((rec["account"], rec["accounts"][self.new]["utilization_7d"]), (self.old, 0.2))
        self.assertIsNone(self.served(T0 + SETTLE + 71), "the core is still unconfirmed")

    def test_a_flip_back_after_the_other_account_was_read_since_the_launch_is_a_change(self):
        """The other account is read twice around a launch on this one, then this one again."""
        self.launch(W1)
        self.assertTrue(self.line(W1, "old", T0 - 60))
        self.label(NEW)
        clh.observe_session_switch(self.ws, None, T0)
        self.label(OLD)
        self.launch(CORE, at=T0 + 10, read_first=False)              # launched while it read as old
        self.label(NEW)
        with mock.patch.object(clh, "write_status", side_effect=OSError):
            clh.observe_session_switch(self.ws, None, T0 + 15)       # read after the launch; nothing could be kept
        self.label(OLD)
        self.assertFalse(self.line(CORE, "new", T0 + 20), "it may have taken the other sign-in")
        self.assertIsNotNone(self.change())
        self.assertEqual(list(self.rec()["accounts"]), [self.old])
        self.unmixed()

    def test_a_reading_that_still_shows_the_windows_from_before_the_change_confirms_nothing(self):
        """A request started after the period is answered, but the numbers on screen are the old ones."""
        self.moved()
        for at in (5, 60, 600):
            self.assertFalse(self.line(CORE, "old", T0 + SETTLE + at), "served, yet still the old windows")
        self.assertIsNotNone(self.change())
        self.assertEqual(list(self.rec()["accounts"]), [self.old])
        self.assertIsNone(self.served(T0 + SETTLE + 601))
        self.assertTrue(self.line(CORE, "new", T0 + SETTLE + 700))

    def test_a_total_that_grows_with_no_request_started_after_the_period_confirms_nothing(self):
        """A failed request, or a resumed conversation with a larger total."""
        self.moved()
        self.assertFalse(self.line(CORE, "old", T0 + SETTLE + 5, request=False))
        self.asks(CORE, T0 + SETTLE + 10, answered=T0 + SETTLE + 11, error=True)
        for at in (12, 60):
            self.spent["core"] += 5000
            self.assertFalse(self.line(CORE, "old", T0 + SETTLE + at, request=False))
        self.assertIsNone(self.served(T0 + SETTLE + 61))
        self.assertEqual(list(self.rec()["accounts"]), [self.old])

    def test_a_confirmed_sessions_reading_that_contradicts_the_folders_account_is_not_filed(self):
        self.moved()
        self.assertTrue(self.line(CORE, "new", T0 + SETTLE + 5))
        self.assertFalse(self.line(CORE, "old", T0 + SETTLE + 20, request=False), "the old windows again")
        third = {"old": (RESETS["old"][0] + 7200, RESETS["old"][1] + 7200)}
        with mock.patch.dict(RESETS, third):
            self.assertFalse(self.line(CORE, "old", T0 + SETTLE + 30), "not the windows on record for it")
        self.unmixed()
        self.assertTrue(self.line(CORE, "new", T0 + SETTLE + 40))


class ReactingToALimit(Sessions):
    """Which account a limit belongs to, and that a session just hit one, are two things. After a
    change the first is not known, so nothing is written under either account; the host still reacts."""

    BANNER = "You've hit your weekly limit · resets 10pm (America/Los_Angeles)"

    def hits_its_limit(self, env, at, turn=None):
        """A turn begun at `turn` (default: two seconds before) ends at `at` on a usage limit."""
        self.prompts(env, at - 2 if turn is None else turn)
        self.asks(env, at - 1)
        self.fails(env, at, self.BANNER)
        return self.limit(env, at)

    def untouched(self):
        self.unmixed()
        self.assertEqual({k: v["limit_state"] for k, v in self.rec()["accounts"].items()},
                         {k: "allowed" for k in self.rec()["accounts"]}, "no account is marked limited")
        self.assertFalse(any(v.get("recent_rejections") for v in self.rec()["accounts"].values()))

    def held(self, at):
        """The launch gate's own decision, from the core's transcript alone, as its launcher asks it."""
        for name in ("tasks", "results"):
            (self.ws / name).mkdir(exist_ok=True)
        return clh.decide(self.ws, at, projects_dir=self.root, launch_account=clh.launch_identity(self.ws)[1])

    def test_a_confirmed_core_that_hits_a_limit_is_held_and_its_limit_is_the_folders_for_the_switch(self):
        self.moved()
        self.assertTrue(self.line(CORE, "new", T0 + SETTLE + 5))
        self.assertFalse(self.hits_its_limit(CORE, T0 + SETTLE + 60, turn=T0 - 30), "written under neither account")
        self.untouched()
        decision = self.held(T0 + SETTLE + 61)
        self.assertEqual((decision.launch, decision.hold["status"], decision.hold["kind"]), (False, "held", "usage-limit"))
        self.assertTrue(decision.hold["notice"] and "limit" in decision.line, "and the owner is told")
        self.assertEqual(clh.limit_account(self.ws), self.new, "what the automatic switch moves away from")
        self.untouched()

    def test_a_core_that_can_never_be_confirmed_is_held_too(self):
        with mock.patch.object(type(self), "STARTS", False):
            self.moved()
            for at in (10, 20, 30):
                self.assertFalse(self.line(CORE, "new", T0 + SETTLE + at))
            self.assertFalse(self.hits_its_limit(CORE, T0 + SETTLE + 60, turn=T0 - 30))
        self.untouched()
        self.assertFalse(self.held(T0 + SETTLE + 61).launch)
        self.assertEqual(clh.limit_account(self.ws), self.new, "two requests have finished since the change")

    def test_a_worker_at_its_limit_screen_is_held_from_the_screen_alone(self):
        self.moved(CORE, W1)
        self.assertTrue(self.line(W1, "new", T0 + SETTLE + 5))
        self.assertFalse(self.hits_its_limit(W1, T0 + SETTLE + 60, turn=T0 - 30))
        for name in ("tasks", "results"):
            (self.ws / name).mkdir(exist_ok=True)
        seat = W1["SUTANDO_TMUX_SESSION"]
        hold = clh.hold_while_wedged(self.ws, self.BANNER, T0 + SETTLE + 61, seat=seat, seat_label="one")
        self.assertEqual((hold["status"], hold["kind"], hold["seat"]), ("held", "usage-limit", seat))
        self.assertEqual(clh.limit_account(self.ws, seat), self.new)
        self.untouched()

    def test_after_a_change_no_limit_is_attributable_and_before_one_it_is(self):
        self.launch(CORE)
        self.assertTrue(self.line(CORE, "old", T0 - 60))
        self.assertTrue(clh.limit_attributable(self.ws), "nothing changed under it")
        self.label(NEW)
        self.assertFalse(self.line(CORE, "new", T0))
        self.assertFalse(clh.limit_attributable(self.ws), "unconfirmed")
        self.assertTrue(self.line(CORE, "new", T0 + SETTLE + 5))
        self.assertFalse(clh.limit_attributable(self.ws), "confirmed, and still: no failure tied to a turn stands")
        self.launch(CORE, at=T0 + SETTLE + 100, on=self.new)
        self.assertTrue(clh.limit_attributable(self.ws), "a run launched after the change")

    def test_a_turn_begun_after_the_change_settled_that_hits_a_limit_is_the_folders_accounts(self):
        """Every request of that turn started under the folder's present sign-in: filed, and the switch may act."""
        self.moved()
        self.assertTrue(self.hits_its_limit(CORE, T0 + SETTLE + 60, turn=T0 + SETTLE + 5), "though never confirmed")
        self.assertTrue(clh.limit_attributable(self.ws))
        self.assertEqual(clh.limit_account(self.ws), self.new, "what the automatic switch moves away from")
        rec = self.rec()
        self.assertEqual(rec["accounts"][self.new]["limit_state"], "rejected")
        self.assertEqual(rec["accounts"][self.old]["limit_state"], "allowed")
        self.assertFalse(self.held(T0 + SETTLE + 61).launch, "and the core is held")

    def test_the_same_old_failure_is_never_attributed_however_late_it_is_looked_at(self):
        """A failure from a turn begun before the change stays on the screen and at the transcript's end."""
        self.moved()
        self.assertFalse(self.hits_its_limit(CORE, T0 + 5, turn=T0 - 30))
        self.assertFalse(self.held(T0 + 6).launch, "the core is held")
        for later in (T0 + 6, T0 + SETTLE - 1, T0 + SETTLE + 1, T0 + 3600 + 1, T0 + 30 * 86400):
            self.assertFalse(self.limit(CORE, later), later)
            self.assertFalse(clh.limit_attributable(self.ws), later)
            self.assertEqual(clh.limit_account(self.ws), self.old, later)
        self.untouched()

    def test_a_failure_that_lands_late_in_a_turn_begun_before_the_change_is_withheld(self):
        self.moved()
        self.assertFalse(self.hits_its_limit(CORE, T0 + SETTLE + 600, turn=T0 - 30), "a long turn across the move")
        self.assertFalse(clh.limit_attributable(self.ws))
        self.assertFalse(self.hits_its_limit(CORE, T0 + SETTLE + 700, turn=T0 + SETTLE - 1), "begun inside the period")
        self.assertFalse(clh.limit_attributable(self.ws))
        self.untouched()

    def test_a_sub_agents_late_failure_told_in_a_later_turn_is_no_failure_of_that_turn(self):
        """As Claude Code 2.1.353 writes it: the failure in the agent's own file, the main one only gets a notice."""
        self.moved()
        self.prompts(CORE, T0 + SETTLE + 5)
        notice = {"message": "API Error: Request rejected (429)", "details": "error type rate_limit, HTTP 429"}
        self.chained(CORE, {"type": "attachment", "timestamp": _iso(T0 + SETTLE + 6), "attachment": {
            "type": "queued_command", "prompt": "<task-notification> error type rate_limit, HTTP 429"}})
        self.assertIsNone(clh.limit_failure_turn(str(self.transcript(CORE))))
        self.chained(CORE, {"type": "user", "timestamp": _iso(T0 + SETTLE + 7), "origin": {"kind": "task-notification", "failure": notice},
                            "message": {"content": "<task-notification> error type rate_limit, HTTP 429"}})
        self.assertIsNone(clh.limit_failure_turn(str(self.transcript(CORE))))
        self.chained(CORE, {"type": "assistant", "timestamp": _iso(T0 + SETTLE + 8), "isApiErrorMessage": True, "isSidechain": True,
                            "error": "rate_limit", "message": {"model": "<synthetic>"}})
        self.assertIsNone(clh.limit_failure_turn(str(self.transcript(CORE))))
        self.assertFalse(clh.limit_attributable(self.ws))
        self.assertFalse(self.limit(CORE, T0 + SETTLE + 9))
        self.untouched()

    def test_a_failure_whose_chain_reaches_no_prompt_is_withheld(self):
        self.moved()
        at = T0 + SETTLE + 60
        self.write(CORE, {"type": "assistant", "uuid": "orphan", "parentUuid": "not-in-the-file", "timestamp": _iso(at),
                          "isApiErrorMessage": True, "error": "rate_limit", "message": {"model": "<synthetic>"}})
        self.assertFalse(self.limit(CORE, at), "its parent is not in the transcript")
        self.write(CORE, {"type": "assistant", "uuid": "rootless", "parentUuid": None, "timestamp": _iso(at),
                          "isApiErrorMessage": True, "error": "rate_limit", "message": {"model": "<synthetic>"}})
        self.assertFalse(self.limit(CORE, at), "it has no parent at all")
        self.write(CORE, {"type": "assistant", "timestamp": _iso(at), "isApiErrorMessage": True,
                          "error": "rate_limit", "message": {"model": "<synthetic>"}})
        self.assertFalse(self.limit(CORE, at), "it has no id to follow")
        self.tip[str(self.transcript(CORE))] = self.chained(CORE, {
            "type": "user", "timestamp": _iso(at + 5), "isCompactSummary": True, "message": {"content": "summary"}})
        self.fails(CORE, at + 6)
        self.assertFalse(self.limit(CORE, at + 6), "it hangs off a compaction's summary, not a prompt")
        self.assertFalse(clh.limit_attributable(self.ws))
        self.assertIsNone(clh.limit_failure_turn(None))
        self.assertIsNone(clh.limit_failure_turn(str(self.root / "missing.jsonl")))
        self.untouched()

    def test_a_turn_that_reaches_further_back_than_may_be_read_is_unknown_not_partly_known(self):
        self.moved()
        self.prompts(CORE, T0 + SETTLE + 5)
        filler = {"type": "assistant", "timestamp": _iso(T0 + SETTLE + 6), "isApiErrorMessage": True,
                  "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "x" * 4000}]}}
        for _ in range(40):
            self.chained(CORE, filler)                               # a long turn: 160 kB of entries
        self.fails(CORE, T0 + SETTLE + 60)
        path, size = self.transcript(CORE), self.transcript(CORE).stat().st_size
        self.assertEqual(clh.limit_failure_turn(str(path)), (T0 + SETTLE + 60, T0 + SETTLE + 5), "within the bound")
        read = []
        real = clh._transcript_tail
        with mock.patch.object(clh, "TURN_SCAN_STEPS", (8_000, 32_000)), \
                mock.patch.object(clh, "_transcript_tail", side_effect=lambda p, s, n: read.append(n) or real(p, s, n)):
            self.assertIsNone(clh.limit_failure_turn(str(path)), "the prompt lies beyond the last step")
            self.assertFalse(clh.limit_attributable(self.ws))
            self.assertFalse(self.limit(CORE, T0 + SETTLE + 61))
        self.assertEqual(set(read), {8_000, 32_000}, "each step read once per call, none larger than the last")
        self.assertLess(max(read), size)

    def test_what_is_appended_while_a_transcript_is_read_is_not_read(self):
        """The size is taken once; a session writing on does not stretch the read or change its answer."""
        self.moved()
        self.assertTrue(self.hits_its_limit(CORE, T0 + SETTLE + 60, turn=T0 + SETTLE + 5))
        path = self.transcript(CORE)
        stood, real = path.stat().st_size, clh._transcript_tail
        sizes = []

        def appended_meanwhile(p, size, span):
            sizes.append(size)
            with open(p, "a") as fh:                                 # the session writes a served reply meanwhile
                fh.write(json.dumps({"type": "assistant", "uuid": f"late-{len(sizes)}", "timestamp": _iso(T0 + SETTLE + 70),
                                     "message": {"model": "claude-opus-5-5", "content": []}}) + "\n")
            return real(p, size, span)
        with mock.patch.object(clh, "_transcript_tail", side_effect=appended_meanwhile):
            self.assertEqual(clh.limit_failure_turn(str(path)), (T0 + SETTLE + 60, T0 + SETTLE + 5),
                             "the file as it stood: the failure stands")
        self.assertEqual(sizes, [stood], "one size, taken at entry")
        self.assertGreater(path.stat().st_size, stood)
        self.assertEqual(real(path, stood, 10 ** 9), real(path, stood, stood), "never past the size it was given")
        self.assertIsNone(clh.limit_failure_turn(str(path)), "read again, the reply that followed is seen")
        self.asks(CORE, T0 + SETTLE + 80)                            # the same for a reading's own tie
        before = path.stat().st_size
        self.asks(CORE, T0 + SETTLE + 81, answered=T0 + SETTLE + 82)
        with mock.patch.object(Path, "stat", return_value=mock.Mock(st_size=before)):
            self.assertFalse(clh.reading_bound(str(path), T0 + SETTLE), "as it stood: the newest start unanswered")
        self.assertTrue(clh.reading_bound(str(path), T0 + SETTLE))

    def test_a_limit_that_a_served_reply_followed_no_longer_stands(self):
        self.moved()
        self.assertTrue(self.hits_its_limit(CORE, T0 + SETTLE + 60, turn=T0 + SETTLE + 5))
        self.asks(CORE, T0 + SETTLE + 70, answered=T0 + SETTLE + 71)
        self.assertFalse(clh.limit_attributable(self.ws), "served since: no failure stands to act on")
        self.assertFalse(self.limit(CORE, T0 + SETTLE + 72))

    def test_after_the_folder_moves_again_the_failure_on_screen_starts_nothing_new(self):
        self.moved()
        self.assertTrue(self.hits_its_limit(CORE, T0 + SETTLE + 60, turn=T0 + SETTLE + 5))
        self.assertTrue(clh.limit_attributable(self.ws))
        self.label(OLD)                                              # the switch it started, or any other
        clh.observe_session_switch(self.ws, None, T0 + SETTLE + 90)
        for later in (T0 + SETTLE + 91, T0 + 3 * SETTLE, T0 + 30 * 86400):
            self.assertFalse(clh.limit_attributable(self.ws), "the same failure, looked at again")
            self.assertFalse(self.limit(CORE, later))

    def test_a_change_whose_time_cannot_be_read_ties_no_limit(self):
        self.moved()
        self.assertTrue(self.hits_its_limit(CORE, T0 + SETTLE + 60, turn=T0 + SETTLE + 5))
        for broken in ("{not json", json.dumps({clh._folder_key(self.folder): {"account": self.new, "gen": 1}})):
            (self.ws / "state" / clh.SWITCH_FILE).write_text(broken)
            self.assertFalse(clh.limit_attributable(self.ws))
            self.assertFalse(self.limit(CORE, T0 + 30 * 86400))
        (self.ws / "state" / clh.SWITCH_FILE).unlink()               # a change with no record of when
        self.assertFalse(clh.limit_attributable(self.ws))

    def test_a_session_with_no_seat_is_held_to_its_own_failures_turn_too(self):
        other = ASessionThatIsNeitherTheCoreNorAWorker.OTHER
        self.moved()
        self.assertFalse(self.hits_its_limit(other, T0 + SETTLE + 60, turn=T0 - 30))
        self.assertTrue(self.hits_its_limit(other, T0 + SETTLE + 90, turn=T0 + SETTLE + 80))
        self.assertEqual(self.rec()["accounts"][self.new]["limit_state"], "rejected")
        self.assertEqual(self.rec()["account"], self.old, "the core is between accounts: the top level stays")

    def test_a_limit_shown_before_two_requests_finished_is_still_held_and_counted_against_the_account_left(self):
        self.moved()
        self.assertFalse(self.hits_its_limit(CORE, T0 + 5))
        self.assertFalse(self.held(T0 + 6).launch, "the core is held whichever account it was")
        self.assertEqual(clh.limit_account(self.ws), self.old, "its banner may predate the change: no switch")
        self.untouched()


class ASessionThatIsNeitherTheCoreNorAWorker(Sessions):
    """A Claude Code window opened by hand in the same folder: no seat, so it is never confirmed."""

    OTHER = {"SUTANDO_CORE_SESSION": "", "NAME": "byhand"}

    def test_it_files_nothing_and_no_limit_while_the_folders_sign_in_is_unsettled(self):
        self.moved()
        self.assertFalse(self.line(self.OTHER, "old", T0 + 5, request=False), "its old numbers, re-rendered")
        self.assertFalse(self.limit(self.OTHER, T0 + 6), "a late limit error from it")
        self.unmixed()
        rec = self.rec()
        self.assertEqual((rec["account"], rec["limit_state"], list(rec["accounts"])), (self.old, "allowed", [self.old]))

    def test_its_old_accounts_answer_after_the_period_is_not_filed_when_nothing_is_on_record_to_compare(self):
        """Started on the old account, answered after the period, before any reading of the new one exists."""
        self.launch(CORE)
        self.assertTrue(self.line(self.OTHER, "old", T0 - 60))
        self.label(NEW)
        clh.observe_session_switch(self.ws, None, T0)
        self.assertFalse(self.line(self.OTHER, "old", T0 + SETTLE + 60, started=T0 - 30, five=False))
        self.assertEqual(list(self.rec()["accounts"]), [self.old], "no entry for the new account was made")
        self.unmixed()

    def test_its_old_accounts_limit_error_after_the_period_marks_no_account(self):
        self.launch(CORE)
        self.assertTrue(self.line(self.OTHER, "old", T0 - 60))
        self.label(NEW)
        clh.observe_session_switch(self.ws, None, T0)
        self.asks(self.OTHER, T0 - 30, answered=T0 + SETTLE + 60, error=True)
        self.assertFalse(self.limit(self.OTHER, T0 + SETTLE + 60))
        self.assertEqual(list(self.rec()["accounts"]), [self.old])
        self.unmixed()

    def test_with_no_request_starts_in_its_transcript_it_files_nothing_once_the_folder_has_changed(self):
        self.moved()
        with mock.patch.object(type(self), "STARTS", False):
            self.assertFalse(self.line(self.OTHER, "new", T0 + SETTLE + 60))
        with mock.patch.dict(os.environ, self.OTHER):
            self.assertFalse(qr.record_statusline(self.ws, _reading("new", 5), now=T0 + SETTLE + 61,
                                                  config_dir=self.folder, core_dir=self.folder), "no transcript")
        self.assertEqual(list(self.rec()["accounts"]), [self.old])

    def test_after_the_period_a_reading_tied_to_a_new_request_is_filed_and_the_top_level_is_not_its(self):
        self.moved(CORE, W1)
        self.assertTrue(self.line(W1, "new", T0 + SETTLE + 5))
        self.assertFalse(self.line(self.OTHER, "old", T0 + SETTLE + 10), "contradicts the record")
        self.assertTrue(self.line(self.OTHER, "new", T0 + SETTLE + 20))
        self.assertFalse(self.limit(self.OTHER, T0 + SETTLE + 21), "a limit no failure entry stands for")
        self.unmixed()
        self.assertEqual(self.rec()["account"], self.old, "while the core is between, no one moves the top level")

    def test_in_a_folder_whose_sign_in_never_changed_it_files_as_before(self):
        self.assertTrue(self.line(self.OTHER, "old", T0))
        self.assertTrue(self.limit(self.OTHER, T0 + 5))
        self.assertEqual((self.rec()["account"], self.rec()["limit_state"]), (self.old, "rejected"))


class TheRule(Sessions):
    def test_the_period_is_one_constant_counted_from_the_labels_last_change(self):
        self.assertEqual(clh.MOVE_SETTLE_S, 15 * 60.0)
        self.moved()
        self.assertFalse(self.line(CORE, "new", T0 + SETTLE - 30))
        self.assertFalse(self.line(CORE, "new", T0 + SETTLE + 1, started=T0 + SETTLE - 1), "started inside it")
        self.assertTrue(self.line(CORE, "new", T0 + SETTLE + 5, started=T0 + SETTLE))

    def test_a_re_render_with_no_new_request_confirms_nothing(self):
        self.moved()
        for at in (5, 300, 3600):
            self.assertFalse(self.line(CORE, "new", T0 + SETTLE + at, request=False))
        self.assertEqual(self.change(), (self.old, self.new, clh.PENDING))
        self.assertTrue(self.line(CORE, "new", T0 + SETTLE + 3700))

    def test_a_render_with_no_request_total_is_confirmed_by_its_transcript_alone(self):
        self.moved()
        self.assertTrue(self.line(CORE, "new", T0 + SETTLE + 10, cost=False))

    def test_a_session_launched_after_the_change_was_recorded_has_nothing_to_wait_for(self):
        self.moved()
        self.launch(W1, at=T0 + 60, on=self.new)
        self.assertTrue(self.line(W1, "new", T0 + 61))
        self.unmixed()
        self.assertEqual(self.rec()["account"], self.old, "the core, between accounts, keeps the top level")
        self.assertIsNone(self.served(T0 + 62))
        self.assertIsNone(self.change(W1))

    def test_a_change_first_recorded_after_a_relaunch_still_waits_but_its_limit_is_the_folders(self):
        self.launch(CORE)
        self.assertTrue(self.line(CORE, "old", T0 - 60))
        self.label(NEW)                                              # nothing reads it before the relaunch
        self.launch(CORE, at=T0 + 30, on=self.new, read_first=False)
        clh.observe_session_switch(self.ws, None, T0 + 40)
        self.assertEqual(self.change()[2], clh.PENDING, "what was read between is not known")
        self.assertEqual(clh.limit_account(self.ws), self.new, "a limit it shows cannot predate its launch")
        self.assertFalse(self.line(CORE, "new", T0 + 41))
        self.assertTrue(self.line(CORE, "new", T0 + 40 + SETTLE + 5))

    def test_a_flip_and_back_that_nothing_observed_is_not_seen(self):
        """The rule's limit: a change is known only once a status line or a monitor has read it."""
        self.launch(CORE)
        self.assertTrue(self.line(CORE, "old", T0 - 60))
        self.label(NEW)
        self.label(OLD)
        self.assertIsNone(self.change())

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
        self.assertTrue(self.line(CORE, "new", T0 + SETTLE + 30))
        self.assertEqual((clh.limit_account(self.ws), clh.between_accounts(self.ws)), (self.new, False))
        self.assertEqual(clh.moved_at(self.ws), T0 + SETTLE + 30)

    def test_a_worker_confirmed_before_the_core_leaves_the_top_level_alone(self):
        self.moved(CORE, W1)
        self.assertTrue(self.line(W1, "new", T0 + SETTLE + 5))
        self.unmixed()
        rec = self.rec()
        self.assertEqual((rec["account"], rec["utilization_7d"]), (self.old, 0.99))
        self.assertEqual(rec["accounts"][self.new]["utilization_7d"], 0.2)
        self.assertIsNone(self.served(T0 + SETTLE + 6), "the core's own tab waits for the core")
        self.assertTrue(self.line(CORE, "new", T0 + SETTLE + 10))
        self.assertEqual(self.rec()["account"], self.new)

    def test_the_status_line_names_the_folders_account_once_confirmed(self):
        import statusline_config as cfg
        spec = importlib.util.spec_from_file_location("statusline_record_settle", SCRIPTS / "statusline-record.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.moved()
        with mock.patch.object(cfg, "workspace", return_value=self.ws), mock.patch.dict(os.environ, CORE):
            self.assertEqual(mod._account_label(), f"{EMAIL} · Team Org · next request uses {EMAIL} · Own Org")
            self.assertTrue(self.line(CORE, "new", T0 + SETTLE + 5))
            self.assertEqual(mod._account_label(), f"{EMAIL} · Own Org")

    def test_a_transcript_that_cannot_be_read_confirms_nothing(self):
        self.moved()
        self.assertIsNone(clh.reading_bound(None, T0))
        self.assertIsNone(clh.reading_bound(str(self.root / "missing.jsonl"), T0))
        self.transcript(CORE).write_text("not json\n[]\n" + json.dumps({"type": "api-request", "id": 7}) + "\n")
        self.assertIsNone(clh.reading_bound(str(self.transcript(CORE)), T0))
        self.assertFalse(self.line(CORE, "new", T0 + SETTLE + 5, request=False))


class ABoundedRead(Sessions):
    """A transcript is read as it stood, and only its last TRANSCRIPT_TAIL_BYTES."""

    def test_only_the_tail_of_a_transcript_larger_than_the_bound_is_read(self):
        self.moved()
        big = {"type": "assistant", "timestamp": _iso(T0 + 1), "isApiErrorMessage": True,
               "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "x" * 20_000}]}}
        self.asks(CORE, T0 + SETTLE + 5)                             # a request started after the period ...
        for _ in range(20):
            self.write(CORE, big)                                    # ... lies 400 kB back by the time it answers
        path = self.transcript(CORE)
        self.assertGreater(path.stat().st_size, clh.TRANSCRIPT_TAIL_BYTES)
        read = []
        real = clh._transcript_tail
        with mock.patch.object(clh, "_transcript_tail", side_effect=lambda p, s, n: read.append((s, n)) or real(p, s, n)):
            self.assertIsNone(clh.reading_bound(str(path), T0 + SETTLE), "no start within what is read: unknown")
            self.assertFalse(self.line(CORE, "new", T0 + SETTLE + 60, request=False), "and unknown is withheld")
        self.assertEqual({n for _s, n in read}, {clh.TRANSCRIPT_TAIL_BYTES}, "never more than the bound")
        self.assertTrue(self.line(CORE, "new", T0 + SETTLE + 70), "its next request is within it")

    def test_what_is_appended_while_a_transcript_is_read_is_not_read(self):
        """The size is taken once; a session writing on does not stretch the read or change its answer."""
        self.moved()
        self.asks(CORE, T0 + SETTLE + 5)                             # under way when the size is taken
        path = self.transcript(CORE)
        stood, real = path.stat().st_size, clh._transcript_tail
        sizes = []

        def answered_meanwhile(p, size, span):
            sizes.append(size)
            self.answer(CORE, f"req-{self.asked}", T0 + SETTLE + 6)  # the session writes its reply meanwhile
            return real(p, size, span)
        with mock.patch.object(clh, "_transcript_tail", side_effect=answered_meanwhile):
            self.assertFalse(clh.reading_bound(str(path), T0 + SETTLE), "as it stood: the newest start unanswered")
        self.assertEqual(sizes, [stood], "one size, taken at entry")
        self.assertGreater(path.stat().st_size, stood)
        self.assertEqual(real(path, stood, 10 ** 9), real(path, stood, stood), "never past the size it was given")
        self.assertTrue(clh.reading_bound(str(path), T0 + SETTLE), "read again, the reply is there")


class _Histories(Sessions):
    def record(self):
        return self.ws / "state" / clh.SWITCH_FILE

    def history(self):
        return json.loads(self.record().read_text())[clh.HISTORY_EPOCH]

    def withheld(self, env, at, want=None):
        before = self.rec()
        self.assertIsNotNone(self.change(env), at)
        self.assertFalse(self.line(env, "new", at), "a reading of the folder's account, tied to a new request")
        self.assertFalse(self.line(env, "old", at + 1, started=T0 - 30), "a late one of the account left")
        self.assertFalse(self.line(env, "new", at + 10 * SETTLE), "one long after any settle period")
        self.assertFalse(self.limit(env, at + 10 * SETTLE + 1))
        self.assertFalse(clh.limit_attributable(self.ws, env.get("SUTANDO_TMUX_SESSION")))
        self.assertEqual(self.rec(), before)
        self.assertIsNone(self.served(at + 10 * SETTLE + 2))



class OneIntactHistory(_Histories):
    """A session can be confirmed after a change only within the history of the switch record that its
    launch found. The history is told by its id, which stays through ordinary changes and is new for a
    record written anew or one that replaces a record that vanished."""

    def test_the_history_id_stays_through_ordinary_changes_and_a_launch_keeps_it(self):
        self.launch(CORE)
        first = self.history()
        self.assertTrue(isinstance(first, str) and len(first) >= 32)
        self.assertEqual(clh._launch_record(self.ws)["history_epoch"], first)
        for n, acct in enumerate((NEW, OLD, NEW)):
            self.label(acct)
            clh.observe_session_switch(self.ws, None, T0 + 10 * n)
            self.assertEqual(self.history(), first)
        self.assertNotIn(clh.HISTORY_LOST, json.loads(self.record().read_text()))

    def test_after_a_rebuild_an_ordinary_change_does_not_make_the_old_session_confirmable(self):
        """Corrupt, rebuilt while on the first account, then an ordinary change to the second: the rebuilt
        record is replaced by an ordinary one, and the history it began is still not the launch's."""
        self.launch(CORE)
        self.assertTrue(self.line(CORE, "old", T0 - 60))
        launched_in = self.history()
        self.record().write_text("{not json")
        clh.observe_session_switch(self.ws, None, T0)                # rebuilt, still on the first account
        self.assertNotEqual(self.history(), launched_in)
        self.label(NEW)
        clh.observe_session_switch(self.ws, None, T0 + 60)           # an ordinary change
        entry = json.loads(self.record().read_text())[clh._folder_key(self.folder)]
        self.assertNotIn("lost", entry, "the folder's entry is an ordinary one again")
        self.withheld(CORE, T0 + 60 + SETTLE + 5)
        self.label(OLD)                                              # and away and back
        clh.observe_session_switch(self.ws, None, T0 + 20 * SETTLE)
        self.withheld(CORE, T0 + 21 * SETTLE + 5)

    def test_a_launch_after_the_rebuild_is_confirmed_after_a_later_change_as_any_other(self):
        self.launch(CORE)
        self.assertTrue(self.line(CORE, "old", T0 - 60))
        self.record().write_text("{not json")
        clh.observe_session_switch(self.ws, None, T0)
        self.launch(CORE, at=T0 + 100)                               # launched again, in the new history
        self.assertEqual(clh._launch_record(self.ws)["history_epoch"], self.history())
        self.assertTrue(self.line(CORE, "old", T0 + 110), "nothing changed under it")
        self.label(NEW)
        self.assertFalse(self.line(CORE, "new", T0 + 200))
        self.assertFalse(self.line(CORE, "new", T0 + 200 + SETTLE - 30))
        self.assertTrue(self.line(CORE, "new", T0 + 200 + SETTLE + 5), "confirmed by a request started once it settled")
        self.assertEqual(self.served(T0 + 200 + SETTLE + 6)["seven_day"]["used_pct"], 20.0)

    def test_a_switch_record_that_vanishes_after_a_launch_that_knew_it_is_a_lost_history(self):
        self.launch(CORE, W1)
        self.assertTrue(self.line(CORE, "old", T0 - 60))
        self.label(NEW)
        self.assertFalse(self.line(CORE, "new", T0))
        self.label(OLD)                                              # away and back, under both sessions
        self.assertFalse(self.line(CORE, "new", T0 + 30))
        launched_in = self.history()
        self.record().unlink()
        self.assertIsNone(clh._history_seen(self.ws))
        self.assertIsNotNone(self.change(), "gone: not a first sight for a launch that knew it")
        self.assertFalse(clh.limit_attributable(self.ws))
        self.withheld(CORE, T0 + 2 * SETTLE)                         # its first render writes a new record
        self.assertNotEqual(self.history(), launched_in)
        self.withheld(W1, T0 + 30 * SETTLE)
        self.launch(CORE, at=T0 + 60 * SETTLE)
        self.assertIsNone(self.change())
        self.assertTrue(self.line(CORE, "old", T0 + 60 * SETTLE + 5), "launched again: its own account, filed")

    def test_a_session_launched_before_any_record_existed_is_adopted_and_waits_out_a_change_as_any_other(self):
        """No record then, none recorded by the launch: adopted at its first reading (AdoptedWithoutARelaunch)."""
        self.launch(CORE, read_first=False)
        self.assertIsNone(clh._launch_record(self.ws)["history_epoch"])
        first = T0 - 3000
        self.assertFalse(self.line(CORE, "old", first), "adopted: the same account is not proof nothing changed")
        self.assertFalse(self.limit(CORE, first + 10))
        self.assertFalse(self.line(CORE, "old", first + SETTLE + 5, started=first + 5))
        self.assertTrue(self.line(CORE, "old", first + SETTLE + 60))
        self.label(NEW)
        clh.observe_session_switch(self.ws, None, T0)
        self.assertIsNotNone(self.change())
        self.assertFalse(self.line(CORE, "new", T0 + SETTLE - 5))
        self.assertFalse(self.line(CORE, "new", T0 + SETTLE + 5, started=T0 + 5), "a request from before the wait ended")
        self.assertTrue(self.line(CORE, "new", T0 + SETTLE + 60), "in the history it was adopted into")
        self.assertFalse(self.limit(CORE, T0 + SETTLE + 70), "a limit is still held until its next launch")

    def test_a_history_that_cannot_be_read_is_not_an_intact_one(self):
        self.launch(CORE)
        self.assertTrue(self.line(CORE, "old", T0 - 60))
        for broken in ("{not json", "[]"):
            self.record().write_text(broken)
            self.assertEqual(clh._history_seen(self.ws), {"unread": True})
            self.assertIsNotNone(self.change())
            self.assertFalse(clh.limit_attributable(self.ws))


class OneFoldersLineage(_Histories):
    """The same for one folder alone: its entry in the switch record was not whole and was written anew,
    while the record's history as a whole was never lost."""

    def break_entry(self, at):
        record, fk = self.record(), clh._folder_key(self.folder)
        data = json.loads(record.read_text())
        was = data[fk]
        record.write_text(json.dumps({**data, fk: {"account": was["account"]}}))   # no generation, no time
        clh.observe_session_switch(self.ws, None, at)
        now = json.loads(record.read_text())
        self.assertEqual(now[clh.HISTORY_EPOCH], data[clh.HISTORY_EPOCH], "the record's history is intact")
        self.assertNotIn(clh.HISTORY_LOST, now)
        self.assertTrue(now[fk]["lost"])
        self.assertNotEqual(now[fk]["lineage"], was["lineage"], "the folder's own lineage is another")
        return was, now[fk]

    def test_a_folders_lineage_stays_through_its_ordinary_changes_and_a_launch_keeps_it(self):
        self.launch(CORE)
        fk = clh._folder_key(self.folder)
        first = json.loads(self.record().read_text())[fk]["lineage"]
        self.assertEqual(clh._launch_record(self.ws)["switch_lineage"], first)
        for n, acct in enumerate((NEW, OLD, NEW)):
            self.label(acct)
            clh.observe_session_switch(self.ws, None, T0 + 10 * n)
            self.assertEqual(json.loads(self.record().read_text())[fk]["lineage"], first)

    def test_after_one_entry_is_rebuilt_an_ordinary_change_does_not_make_the_old_session_confirmable(self):
        self.launch(CORE)
        self.assertTrue(self.line(CORE, "old", T0 - 60))
        self.break_entry(T0)                                         # rebuilt, still on the first account
        self.label(NEW)
        clh.observe_session_switch(self.ws, None, T0 + 60)           # an ordinary change replaces the entry
        entry = json.loads(self.record().read_text())[clh._folder_key(self.folder)]
        self.assertNotIn("lost", entry, "ordinary again, and still not the launch's lineage")
        self.withheld(CORE, T0 + 60 + SETTLE + 5)
        self.label(OLD)                                              # and away and back
        clh.observe_session_switch(self.ws, None, T0 + 20 * SETTLE)
        self.withheld(CORE, T0 + 21 * SETTLE + 5)
        self.launch(CORE, at=T0 + 40 * SETTLE)                       # a new launch resumes
        self.assertIsNone(self.change())
        self.assertTrue(self.line(CORE, "old", T0 + 40 * SETTLE + 5))
        self.label(NEW)
        self.assertFalse(self.line(CORE, "new", T0 + 41 * SETTLE))
        self.assertTrue(self.line(CORE, "new", T0 + 42 * SETTLE + 5), "and is confirmed after a later change")

    def test_a_missing_entry_is_unknown_for_a_launch_that_kept_a_lineage_also_before_it_is_written_anew(self):
        """The folder's entry is gone from a record that is otherwise whole; the folder reads as the
        launch account. A reader that comes before the record's writer must not answer 'unchanged'."""
        self.launch(CORE)
        self.assertTrue(self.line(CORE, "old", T0 - 60))
        record, fk = self.record(), clh._folder_key(self.folder)
        data = json.loads(record.read_text())
        record.write_text(json.dumps({k: v for k, v in data.items() if k != fk}))
        self.assertIsNone(clh._switch_seen(self.ws, self.folder))
        self.assertIsNotNone(self.change(), "no entry, and the launch had found one")
        self.assertFalse(clh.limit_attributable(self.ws))
        with mock.patch.dict(os.environ, CORE):                      # a reading filed before any writer ran
            self.assertFalse(qr.record_statusline(self.ws, _reading("old", 5), now=T0, config_dir=self.folder,
                                                  core_dir=self.folder))
            self.assertFalse(qr.record_rate_limit(self.ws, now=T0 + 1, config_dir=self.folder, core_dir=self.folder))
        self.assertIsNone(self.served(T0 + 2))
        self.assertEqual(json.loads(record.read_text()).get(fk), None, "nothing wrote it meanwhile")
        self.withheld(CORE, T0 + 10)                                 # written anew by its next render: another lineage
        self.assertNotEqual(json.loads(record.read_text())[fk]["lineage"], data[fk]["lineage"])
        self.launch(CORE, at=T0 + 40 * SETTLE)
        self.assertIsNone(self.change())
        self.assertTrue(self.line(CORE, "old", T0 + 40 * SETTLE + 5))

    def test_another_folders_sessions_are_not_touched_by_it(self):
        """The narrower cost: only the folder whose entry was written anew waits for a launch."""
        other = self.label(OLD, self.root / "another")
        clh.observe_switch(self.ws, other, None, T0 - 4000)
        seat = W1["SUTANDO_TMUX_SESSION"]
        clh.record_launch_account(self.ws, self.old, now=T0 - 3900, seat=seat, config_dir=other)
        self.launch(CORE)
        self.break_entry(T0)
        self.assertFalse(clh.limit_attributable(self.ws), "the folder whose entry was rebuilt")
        self.assertTrue(clh.limit_attributable(self.ws, seat), "a session on another folder is as it was")
        self.assertIsNone(self.change(W1))


class TwoAccountsWithTheSameWindows(Sessions):
    """Both accounts' weeks and 5-hour windows end at the same moment, so no window tells them apart.
    A session launched in the record's intact history is confirmed by a request tied to the change,
    never by a percentage, and without being launched again."""

    def setUp(self):
        super().setUp()
        same = mock.patch.dict(RESETS, {"new": RESETS["old"]})
        same.start()
        self.addCleanup(same.stop)

    def elsewhere_files(self, at=T0 - 600):
        """The destination account's own entry, filed by a session of another folder on that account."""
        with mock.patch.dict(os.environ, seat_env(self.elsewhere)):
            self.assertTrue(qr.record_statusline(self.ws, _reading("new", 0), now=at, config_dir=self.elsewhere,
                                                 core_dir=self.folder))

    def test_the_real_case_thousands_of_requests_after_the_switch_then_confirmed_without_a_relaunch(self):
        self.elsewhere_files()
        self.moved()
        launched = (self.ws / "state" / clh.LAUNCH_ACCOUNT_FILE).read_text()
        gap = (SETTLE - 2) / 2800
        filed = sum(self.line(CORE, "new", T0 + 1 + n * gap) for n in range(2800))
        self.assertEqual(filed, 0, "2,800 requests inside the settle period: none is filed")
        self.assertEqual(self.change()[2], clh.LIKELY)
        self.assertEqual(self.rec()["account"], self.old)
        self.assertIsNone(self.served(T0 + SETTLE - 1))
        self.assertEqual(qs.unknown(self.ws), REASON)
        self.assertTrue(self.line(CORE, "new", T0 + SETTLE + 5), "a request started after the change settled")
        self.assertIsNone(self.change())
        rec = self.rec()
        self.assertEqual((rec["account"], rec["utilization_7d"], rec["identity"]["organization"]),
                         (self.new, 0.2, "Own Org"))
        self.assertEqual(self.served(T0 + SETTLE + 6)["seven_day"]["used_pct"], 20.0)
        self.assertEqual((self.ws / "state" / clh.LAUNCH_ACCOUNT_FILE).read_text(), launched, "not launched again")

    def test_the_same_percentage_on_both_accounts_confirms_nothing_and_blocks_nothing(self):
        with mock.patch.dict(USED, {"new": USED["old"]}):            # the same numbers, to the point
            self.elsewhere_files()
            self.moved()
            for at in (10, 300, SETTLE - 30):
                self.assertFalse(self.line(CORE, "new", T0 + at), "agreeing numbers are no evidence of the account")
            self.assertEqual(self.change()[2], clh.LIKELY)
            self.assertFalse(self.line(CORE, "old", T0 + SETTLE + 5, started=T0 - 30), "nor is a late result")
            self.assertTrue(self.line(CORE, "new", T0 + SETTLE + 20), "a tied request is")
            self.assertEqual(self.rec()["account"], self.new)

    def test_a_stale_result_of_the_account_left_is_not_filed_though_nothing_tells_it_apart_by_sight(self):
        self.elsewhere_files()
        self.moved()
        early = self.asks(CORE, T0 - 30)                             # asked on the account left
        self.assertFalse(self.line(CORE, "old", T0 + SETTLE + 5, request=False))
        self.answer(CORE, early, T0 + SETTLE + 60)                   # answered long after the change settled
        self.spent["core"] += 500
        self.assertFalse(self.line(CORE, "old", T0 + SETTLE + 61, request=False), "its request began before")
        self.assertEqual(self.rec()["accounts"][self.new]["utilization_7d"], 0.2, "the destination keeps its own")
        self.assertEqual(self.rec()["account"], self.old)
        self.assertIsNotNone(self.change())

    def test_with_nothing_on_record_for_the_destination_a_reading_like_the_old_one_stays_unknown(self):
        """No session has filed the destination's windows: a reading that looks like the account left's
        cannot be told from it, so it is not the first to be filed."""
        self.moved()
        for at in (5, 600, 3000):                                    # while both windows it showed are still open
            self.assertFalse(self.line(CORE, "new", T0 + SETTLE + at))
        self.assertIsNotNone(self.change())
        self.assertIsNone(self.served(T0 + SETTLE + 3001))
        self.elsewhere_files(at=T0 + SETTLE + 3100)                  # once the destination's own entry exists
        self.assertTrue(self.line(CORE, "new", T0 + SETTLE + 3130))

    def test_a_week_on_record_for_the_destination_says_nothing_for_its_five_hour_window(self):
        """The destination has only its week on record, and it ends when the source's does. The session
        still shows the five-hour window it showed on the source."""
        with mock.patch.dict(os.environ, seat_env(self.elsewhere)):
            self.assertTrue(qr.record_statusline(self.ws, _reading("new", 0, five=False), now=T0 - 600,
                                                 config_dir=self.elsewhere, core_dir=self.folder))
        self.assertNotIn("resets_at_5h", self.rec()["accounts"][self.new])
        self.moved()
        self.assertTrue(self.line(CORE, "new", T0 + SETTLE + 5), "its week is the destination's own: filed")
        entry = self.rec()["accounts"][self.new]
        self.assertEqual(entry["utilization_7d"], 0.2, "the week it read, tied to its own request")
        self.assertNotIn("utilization_5h", entry, "the short window is not filed as the destination's")
        self.assertNotIn("resets_at_5h", entry)
        self.assertNotIn("five_hour", self.served(T0 + SETTLE + 6))
        kept = json.loads((self.ws / "state" / clh.SIGNIN_USE_FILE).read_text())
        self.assertEqual(set(kept["filed"]), {"seven_day"}, "nor kept as its own")
        with mock.patch.dict(os.environ, CORE):
            status = {**_reading("new", 9), "transcript_path": str(self.transcript(CORE))}
            decided = clh.filing_decision(self.ws, status, now=T0 + SETTLE + 7)
            self.assertEqual((decided[0], decided[1], decided[3]), ("file", self.new, ("five_hour",)))
        later = RESETS["old"][0] + 60                                # once that five-hour window has ended
        with mock.patch.dict(RESETS, {"new": (later + 5 * 3600, RESETS["old"][1])}):
            self.assertTrue(self.line(CORE, "new", later))
        self.assertEqual(self.rec()["accounts"][self.new]["utilization_5h"], 0.05, "a new one is its own")

    def test_a_five_hour_window_that_differs_from_the_destinations_own_withholds_the_whole_reading(self):
        self.elsewhere_files()                                       # both windows on record, both tied
        self.moved()
        with mock.patch.dict(RESETS, {"old": (RESETS["old"][0] + 1800, RESETS["old"][1])}):
            self.assertFalse(self.line(CORE, "old", T0 + SETTLE + 5), "a window that is not the destination's")
        self.assertIsNotNone(self.change())
        self.assertEqual(self.rec()["accounts"][self.new]["utilization_7d"], 0.2)

    def test_a_session_launched_before_records_kept_a_history_id_is_confirmed_by_its_own_request_only(self):
        self.elsewhere_files()
        self.launch(CORE, read_first=False)
        self.assertFalse(self.line(CORE, "old", T0 - 3000))
        self.assertTrue(self.line(CORE, "old", T0 - 3000 + SETTLE + 60))
        self.label(NEW)
        for at, started in ((0, None), (SETTLE - 5, None), (SETTLE + 5, T0 + 5), (10 * SETTLE, T0 + SETTLE - 1)):
            self.assertFalse(self.line(CORE, "new", T0 + at, started=started))
        self.assertIsNone(self.served(T0 + 10 * SETTLE + 1))
        self.assertEqual(qs.unknown(self.ws), REASON)
        self.assertEqual(self.rec()["accounts"][self.new]["utilization_7d"], 0.2, "the account's own entry stands")
        self.assertTrue(self.line(CORE, "new", T0 + 10 * SETTLE + 60))


class AdoptedWithoutARelaunch(Sessions):
    """A session launched before launches kept the ids of the switch record they found. It is adopted
    once, by itself, at its first reading: from that moment it is judged as if its folder's sign-in had
    changed then. Nothing before that moment is taken as known, and adoption confirms nothing."""

    def before_the_upgrade(self, on=NEW, record=True, up=T0 + 12 * 3600):
        """A launch with no ids, the folder since signed in to `on`, and what an earlier version kept."""
        self.launch(CORE, read_first=False)
        self.label(on)
        state = self.ws / "state"
        if record:
            (state / clh.SWITCH_FILE).write_text(json.dumps({clh._folder_key(self.folder): {
                "account": ca.account_digest(on), "gen": 40, "since": T0}}))
        (state / clh.SIGNIN_USE_FILE).write_text(json.dumps({
            "launched_at": T0 - 3600, "gen": 40, "to": self.new, "on": self.old, "grown": 54, "requests_ms": 900.0,
            "left": {"seven_day": RESETS["new"][1]}, "own": {"seven_day": RESETS["new"][1]}}))
        return up

    def files_from(self, account, of, at=T0 - 600):
        """`account`'s own entry, filed by a session of another folder signed in to it."""
        other = self.label(account, self.root / f"other-{of}")
        with mock.patch.dict(os.environ, seat_env(other)):
            self.assertTrue(qr.record_statusline(self.ws, _reading(of, 0), now=at, config_dir=other,
                                                 core_dir=self.folder))

    def kept(self):
        return json.loads((self.ws / "state" / clh.SIGNIN_USE_FILE).read_text())

    def launch_file(self):
        return (self.ws / "state" / clh.LAUNCH_ACCOUNT_FILE).read_bytes()

    def test_it_is_confirmed_by_a_request_of_its_own_started_after_the_wait_with_no_relaunch(self):
        self.files_from(NEW, "new")
        up = self.before_the_upgrade()
        launch = self.launch_file()
        self.assertFalse(self.line(CORE, "new", up), "adopted, and that alone files nothing")
        kept = self.kept()
        self.assertEqual(kept["adopted"]["at"], up)
        self.assertFalse({"confirmed", "filed", "on", "left", "own"} & set(kept), "nothing of before is kept")
        self.assertEqual(self.change(), (self.old, self.new, clh.PENDING))
        self.assertIsNone(self.served(up + 1))
        self.assertEqual(qs.unknown(self.ws), REASON)
        self.assertFalse(self.line(CORE, "new", up + SETTLE - 5), "the wait runs from the adoption, not the old change")
        self.assertTrue(self.line(CORE, "new", up + SETTLE + 5))
        self.assertIsNone(self.change())
        self.assertEqual(self.served(up + SETTLE + 6)["seven_day"]["used_pct"], 20.0)
        self.assertEqual(self.launch_file(), launch, "the launch record is never written by an adoption")
        self.unmixed()

    def test_a_request_that_started_before_the_wait_was_over_confirms_nothing(self):
        self.files_from(NEW, "new")
        up = self.before_the_upgrade()
        self.assertFalse(self.line(CORE, "new", up))
        for started in (up - 30, up + 10, up + SETTLE - 1):
            self.assertFalse(self.line(CORE, "new", up + SETTLE + 60, started=started), "asked too early")
        self.assertFalse(self.line(CORE, "new", up + 3 * SETTLE, request=False), "and no request at all")
        self.assertTrue(self.line(CORE, "new", up + 3 * SETTLE + 5))

    def test_adoption_alone_never_confirms_however_long_it_stands(self):
        self.files_from(NEW, "new")
        up = self.before_the_upgrade()
        before = self.rec()
        for later in (0, SETTLE + 5, 10 * SETTLE, 100 * SETTLE):
            self.assertFalse(self.line(CORE, "new", up + later, request=False))
            self.assertNotIn("confirmed", self.kept())
        self.assertEqual(self.rec(), before)
        self.assertEqual(self.kept()["adopted"]["at"], up, "adopted once")

    def test_adopted_while_a_switch_is_in_progress_it_holds_until_the_folder_has_settled(self):
        self.files_from(NEW, "new")
        up = self.before_the_upgrade()
        self.label(OLD)                                              # the folder reads as the account left
        self.assertFalse(self.line(CORE, "old", up))
        self.label(NEW)
        self.assertFalse(self.line(CORE, "new", up + 100))
        self.assertFalse(self.line(CORE, "new", up + SETTLE + 5), "the wait starts over at the last change")
        self.assertTrue(self.line(CORE, "new", up + 100 + SETTLE + 5))
        self.unmixed()

    def test_another_account_and_back_within_the_wait_starts_the_wait_over(self):
        self.files_from(NEW, "new")
        up = self.before_the_upgrade()
        self.assertFalse(self.line(CORE, "new", up))
        self.label(OLD)
        self.assertFalse(self.line(CORE, "old", up + 300))
        self.label(NEW)
        self.assertFalse(self.line(CORE, "new", up + 600))
        self.assertFalse(self.line(CORE, "new", up + SETTLE + 5))
        self.assertFalse(self.line(CORE, "new", up + 600 + SETTLE - 5))
        self.assertTrue(self.line(CORE, "new", up + 600 + SETTLE + 5))
        self.unmixed()

    def test_a_relaunch_ends_the_adoption_also_when_the_old_sessions_state_is_written_after_it(self):
        self.files_from(NEW, "new")
        up = self.before_the_upgrade()
        self.assertFalse(self.line(CORE, "new", up))
        old_state = (self.ws / "state" / clh.SIGNIN_USE_FILE).read_bytes()
        self.launch(CORE, at=up + 10, on=self.new)
        launch = self.launch_file()
        (self.ws / "state" / clh.SIGNIN_USE_FILE).write_bytes(old_state)   # the session before, a moment late
        self.assertIsNone(self.change(), "what was kept for another launch counts for nothing")
        self.assertTrue(self.line(CORE, "new", up + 15))
        self.assertNotIn("adopted", self.kept())
        self.assertEqual(self.launch_file(), launch)
        self.assertTrue(clh.limit_attributable(self.ws))

    def never_adopted(self, record_text):
        self.files_from(NEW, "new")
        up = self.before_the_upgrade()
        (self.ws / "state" / clh.SWITCH_FILE).write_text(record_text)
        for later in (0, SETTLE + 5, 10 * SETTLE):
            self.assertFalse(self.line(CORE, "new", up + later))
        self.assertNotIn("adopted", self.kept())
        self.assertEqual(qs.unknown(self.ws), REASON)
        self.launch(CORE, at=up + 11 * SETTLE, on=self.new)
        self.assertTrue(self.line(CORE, "new", up + 11 * SETTLE + 5))

    def test_a_lost_history_is_never_adopted(self):
        self.never_adopted("not json")

    def test_a_rebuilt_entry_is_never_adopted(self):
        self.never_adopted(json.dumps({clh._folder_key(self.folder): {"account": 7}}))

    def test_an_entry_that_changes_between_the_decision_and_the_write_files_nothing(self):
        self.files_from(NEW, "new")
        up = self.before_the_upgrade()
        self.assertFalse(self.line(CORE, "new", up))
        record, real, before = self.ws / "state" / clh.SWITCH_FILE, qr._who, self.rec()

        def another_entry(*a, **kw):                                 # after the decision, before the write
            data = json.loads(record.read_text())
            data[clh._folder_key(self.folder)]["epoch"] = "another"
            record.write_text(json.dumps(data))
            return real(*a, **kw)
        with mock.patch.object(qr, "_who", side_effect=another_entry):
            self.assertFalse(self.line(CORE, "new", up + SETTLE + 60), "not the entry it was adopted and confirmed in")
        self.assertEqual(self.rec(), before)

    def test_a_record_that_is_gone_and_written_anew_is_no_known_past_and_gives_nothing_by_itself(self):
        self.files_from(NEW, "new")
        up = self.before_the_upgrade(record=False)                   # no record at all: gone, or never there
        before = self.rec()
        self.assertFalse(self.line(CORE, "new", up))
        kept, entry = self.kept(), json.loads((self.ws / "state" / clh.SWITCH_FILE).read_text())
        self.assertEqual(kept["adopted"]["history_epoch"], entry[clh.HISTORY_EPOCH], "a new observation, from now")
        self.assertFalse({"confirmed", "filed"} & set(kept))
        self.assertEqual(kept.get("before"), {}, "the destination has its own entry: nothing is inherited")
        self.assertFalse(self.line(CORE, "new", up + SETTLE + 5, started=up + 5))
        self.assertEqual(self.rec(), before)
        self.assertTrue(self.line(CORE, "new", up + SETTLE + 60))
        (self.ws / "state" / clh.SWITCH_FILE).unlink()               # and gone again, after the adoption
        for later in (2, 3, 10):
            self.assertFalse(self.line(CORE, "new", up + later * SETTLE), "adopted once: never into another history")
        self.assertEqual(self.kept()["adopted"]["at"], up)

    def same_account_is_not_unchanged(self, record):
        up = self.before_the_upgrade(on=OLD, record=record)
        self.assertFalse(self.line(CORE, "old", up), "an account and back may have gone unrecorded")
        self.assertFalse((self.ws / "state" / "quota-state.json").exists(), "nothing is filed")
        self.assertIsNotNone(self.change())
        self.assertEqual(qs.unknown(self.ws), REASON)
        self.assertFalse(self.limit(CORE, up + 5), "nor is a limit this account's")
        self.assertFalse(clh.limit_attributable(self.ws))
        self.assertFalse(self.line(CORE, "old", up + SETTLE - 5))
        self.assertFalse(self.line(CORE, "old", up + SETTLE + 5, started=up + 5), "a request from before the wait ended")
        self.assertFalse(self.line(CORE, "old", up + 5 * SETTLE, request=False))
        self.assertFalse((self.ws / "state" / "quota-state.json").exists())
        self.assertTrue(self.line(CORE, "old", up + 5 * SETTLE + 5))
        self.assertIsNone(self.change())
        self.assertFalse(self.limit(CORE, up + 5 * SETTLE + 10), "a limit stays held until its next launch")
        self.unmixed()

    def test_a_record_written_anew_that_reads_the_launch_account_is_not_unchanged(self):
        self.same_account_is_not_unchanged(record=False)

    def test_an_entry_from_before_the_upgrade_that_reads_the_launch_account_is_not_unchanged(self):
        self.same_account_is_not_unchanged(record=True)

    def test_before_its_folder_has_any_entry_a_limit_is_taken_at_first_sight_and_never_after(self):
        """The one assumption kept: no entry was ever written for the folder, and the launch found none."""
        self.launch(CORE, read_first=False)
        self.assertTrue(clh.limit_attributable(self.ws))
        self.assertFalse(self.line(CORE, "old", T0))                 # its first reading writes the entry
        self.assertFalse(clh.limit_attributable(self.ws))
        self.assertTrue(self.line(CORE, "old", T0 + SETTLE + 5))
        self.assertFalse(clh.limit_attributable(self.ws), "confirmed for its usage, not for its limits")

    def test_an_adoption_that_cannot_be_read_holds(self):
        self.files_from(NEW, "new")
        up = self.before_the_upgrade()
        self.assertFalse(self.line(CORE, "new", up))
        state = self.ws / "state" / clh.SIGNIN_USE_FILE
        state.write_text(json.dumps({**self.kept(), "adopted": {"at": up}}))
        for later in (SETTLE + 5, 10 * SETTLE):
            self.assertFalse(self.line(CORE, "new", up + later))
        self.assertEqual(self.kept()["adopted"], {"at": up}, "not adopted a second time")

    def test_a_limit_after_an_adoption_is_held_and_filed_nowhere_until_the_next_launch(self):
        self.files_from(NEW, "new")
        up = self.before_the_upgrade()
        self.assertFalse(self.line(CORE, "new", up))
        self.assertTrue(self.line(CORE, "new", up + SETTLE + 5))
        before = self.rec()
        self.assertFalse(self.limit(CORE, up + SETTLE + 10))
        self.assertFalse(clh.limit_attributable(self.ws))
        self.assertEqual(self.rec(), before)
        self.launch(CORE, at=up + 2 * SETTLE, on=self.new)
        self.assertTrue(clh.limit_attributable(self.ws))
        self.assertTrue(self.limit(CORE, up + 2 * SETTLE + 5))


class AdoptedWithTheSameWindows(AdoptedWithoutARelaunch):
    """The two accounts' windows end at the same times, and the destination has no entry of its own."""

    def setUp(self):
        super().setUp()
        same = mock.patch.dict(RESETS, {"new": RESETS["old"]})
        same.start()
        self.addCleanup(same.stop)

    def test_the_launch_accounts_entry_only_ever_leaves_a_window_out(self):
        self.files_from(OLD, "old")
        up = self.before_the_upgrade(up=T0 + 600)
        self.assertFalse(self.line(CORE, "new", up))
        self.assertEqual(self.kept()["before"], {"five_hour": RESETS["old"][0], "seven_day": RESETS["old"][1]})
        for later in (SETTLE + 5, 3 * SETTLE):
            self.assertFalse(self.line(CORE, "new", up + later), "no window can be told from the account left's")
        self.assertNotIn(self.new, self.rec()["accounts"], "and it is proof of nothing")
        self.assertNotIn("filed", self.kept())
        self.files_from(NEW, "new", at=up + 3 * SETTLE + 1)          # the destination's own entry arrives
        self.assertTrue(self.line(CORE, "new", up + 3 * SETTLE + 10))


class OneDecision(Sessions):
    """What a session reports is decided once, against the account, the switch record's entry and
    history, and its own confirmation. The decision is made again under the record's lock; if anything
    it was made against has changed meanwhile, nothing is filed."""

    def confirmed(self):
        with mock.patch.dict(os.environ, seat_env(self.elsewhere)):
            self.assertTrue(qr.record_statusline(self.ws, _reading("new", 0), now=T0 - 600,
                                                 config_dir=self.elsewhere, core_dir=self.folder),
                            "the destination's own entry")
        self.moved()
        self.assertTrue(self.line(CORE, "new", T0 + SETTLE + 5))
        return T0 + SETTLE + 5

    def meanwhile(self, change):
        """Run `change` after the decision is made and before the write is."""
        real = qr._who

        def then(*a, **kw):
            change()
            return real(*a, **kw)
        return mock.patch.object(qr, "_who", side_effect=then)

    def entry(self):
        record = self.ws / "state" / clh.SWITCH_FILE
        return record, clh._folder_key(self.folder), json.loads(record.read_text())

    def test_rejecting_a_reading_is_never_the_same_answer_as_leaving_nothing_out(self):
        at = self.confirmed()
        with mock.patch.dict(os.environ, CORE):
            good = {**_reading("new", 9), "transcript_path": str(self.transcript(CORE))}
            self.assertEqual(clh.filing_decision(self.ws, good, now=at + 1)[::3], ("file", ()))
            with mock.patch.dict(RESETS, {"new": (RESETS["new"][0], RESETS["new"][1] + 7200)}):
                other = {**_reading("new", 9), "transcript_path": str(self.transcript(CORE))}
            self.assertEqual(clh.filing_decision(self.ws, other, now=at + 1), clh.HOLD)
            self.assertEqual(clh.filing_decision(self.ws, None, now=at + 1), clh.HOLD, "a limit, after a change")
            self.assertFalse(qr.record_statusline(self.ws, other, now=at + 1, config_dir=self.folder,
                                                  core_dir=self.folder))

    def test_a_reset_on_record_that_changes_between_the_decision_and_the_write_files_nothing(self):
        at = self.confirmed()
        path = self.ws / "state" / "quota-state.json"

        def another_week():                                          # another writer moves the destination's week
            rec = json.loads(path.read_text())
            rec["accounts"][self.new]["resets_at_7d"] = qr.iso(RESETS["new"][1] + 7200)
            path.write_text(json.dumps(rec))
        with self.meanwhile(another_week):
            self.assertFalse(self.line(CORE, "new", at + 10), "decided against a record that is no longer so")
        self.assertEqual(self.rec()["accounts"][self.new]["last_checked"], qr.iso(at), "nothing was written")

    def test_an_account_that_changes_between_the_decision_and_the_write_files_nothing(self):
        at = self.confirmed()
        before = self.rec()
        with self.meanwhile(lambda: self.label(OLD)):
            self.assertFalse(self.line(CORE, "new", at + 10))
        self.assertEqual(self.rec(), before, "under neither account")

    def test_an_account_that_is_another_only_while_the_key_is_chosen_files_nothing(self):
        self.launch(CORE)
        self.assertTrue(self.line(CORE, "old", T0 + 5))
        before, real = self.rec(), qr._who

        def another_meanwhile(*a, **kw):                             # the label alone: no switch is seen
            self.label(NEW)
            try:
                return real(*a, **kw)
            finally:
                self.label(OLD)
        with mock.patch.dict(os.environ, CORE):
            first = clh.filing_decision(self.ws, None)
        with mock.patch.object(qr, "_who", side_effect=another_meanwhile):
            self.assertFalse(self.line(CORE, "old", T0 + 10), "the same decision twice, another key between")
        with mock.patch.dict(os.environ, CORE):
            self.assertEqual(clh.filing_decision(self.ws, None), first, "and the decision made again is the same")
        self.assertEqual(self.rec(), before, "under neither account")
        self.assertEqual(first[:2], ("file", self.old), "nothing changed, and still bound to its account")
        self.assertTrue(self.line(CORE, "old", T0 + 15), "its own account's reading is filed as ever")

    def test_a_stored_sign_in_is_bound_to_its_launch_account_not_its_folders_new_one(self):
        self.launch(CORE)
        (Path(self.folder) / clh.STORED_SIGNIN).touch()
        self.label(NEW)
        with mock.patch.dict(os.environ, CORE):
            self.assertEqual(clh.filing_decision(self.ws, None)[:2], ("file", self.old))
        self.assertTrue(self.line(CORE, "old", T0 + 5))
        self.assertEqual(set(self.rec()["accounts"]), {self.old})

    def test_a_lineage_or_a_history_that_changes_between_the_decision_and_the_write_files_nothing(self):
        at = self.confirmed()
        for n, key in enumerate(("lineage", "epoch", "gen", clh.HISTORY_EPOCH)):
            record, fk, data = self.entry()
            before = self.rec()

            def rewritten(key=key, record=record, fk=fk, data=data):
                if key == clh.HISTORY_EPOCH:
                    record.write_text(json.dumps({**data, key: "another-history"}))
                else:
                    record.write_text(json.dumps({**data, fk: {**data[fk], key: 99 if key == "gen" else "another"}}))
            with self.meanwhile(rewritten):
                self.assertFalse(self.line(CORE, "new", at + 10 + n), key)
            self.assertEqual(self.rec(), before, key)
            record.write_text(json.dumps(data))                      # as it was: files again
            self.assertTrue(self.line(CORE, "new", at + 20 + n), key)

    def test_a_relaunch_between_the_decision_and_the_write_files_nothing(self):
        at = self.confirmed()
        before = self.rec()
        with self.meanwhile(lambda: self.launch(CORE, at=at + 9, on=self.new)):
            self.assertFalse(self.line(CORE, "new", at + 10))
        self.assertEqual(self.rec(), before)
        self.assertTrue(self.line(CORE, "new", at + 20), "the new run files its own")

    def test_a_limit_is_held_when_a_change_lands_between_its_decision_and_its_write(self):
        self.launch(CORE)
        self.assertTrue(self.line(CORE, "old", T0 - 60))
        before = self.rec()

        def moves():
            self.label(NEW)
            clh.observe_session_switch(self.ws, None, T0)
        with self.meanwhile(moves):
            self.assertFalse(self.limit(CORE, T0 + 1), "attributable when decided, not when written")
        self.assertEqual(self.rec(), before)

    def test_a_usage_report_is_held_when_the_sign_in_changes_between_its_check_and_its_write(self):
        self.launch(CORE)
        self.assertTrue(self.line(CORE, "old", T0 - 60))
        before = self.rec()
        import file_lock
        real = file_lock.try_lock_fd

        def locked_after_a_move(fd):
            self.label(NEW)
            return real(fd)
        with mock.patch.object(file_lock, "try_lock_fd", side_effect=locked_after_a_move), \
                mock.patch.dict(os.environ, CORE):
            self.assertFalse(qr.record_usage_report(self.ws, _report("old", 100), 1800, now=T0 - 50,
                                                    config_dir=self.folder, core_dir=self.folder))
        self.assertEqual(self.rec(), before)


class WhatCannotBeReadIsWithheld(Sessions):
    """No account is a default: where the evidence is missing or unreadable, nothing is filed or served."""

    def confirmed(self):
        self.moved()
        self.assertTrue(self.line(CORE, "new", T0 + SETTLE + 5))
        return T0 + SETTLE + 5

    def test_a_guard_that_fails_withholds(self):
        at = self.confirmed()
        for name in ("filing_decision", "session_account_change", "reading_bound", "_changed_under", "_seen_use",
                     "_left_out", "_judged"):
            with mock.patch.object(clh, name, side_effect=OSError):
                self.assertFalse(self.line(CORE, "new", at + 20), name)
        self.launch(W1, at=at + 10, on=self.new)                     # a run nothing changed under
        self.assertTrue(self.line(W1, "new", at + 15))
        for name in ("filing_decision", "session_account_change", "_changed_under", "_judged"):
            with mock.patch.object(clh, name, side_effect=OSError):
                self.assertFalse(self.limit(W1, at + 21), name)
        self.assertTrue(self.limit(W1, at + 25), "and files again once it can be read")
        self.rec()["accounts"][self.new]["limit_state"] == "rejected" or self.fail("the limit was not filed")
        self.assertTrue(self.line(CORE, "new", at + 30), "and files again once it can be read")

    def test_an_unreadable_switch_record_is_not_no_change(self):
        at = self.confirmed()
        (self.ws / "state" / clh.SWITCH_FILE).write_text("not json")
        self.assertEqual(clh._switch_seen(self.ws, self.folder), {"unread": True})
        self.assertIsNone(clh.last_signin_change(self.ws, self.folder), "its other readers see none, as before")
        self.assertFalse(self.line(CORE, "new", at + 20))
        other = ASessionThatIsNeitherTheCoreNorAWorker.OTHER
        self.assertFalse(self.line(other, "new", at + 21))
        self.assertFalse(self.limit(other, at + 22))
        (self.ws / "state" / clh.SWITCH_FILE).write_text("[]")
        self.assertEqual(clh._switch_seen(self.ws, self.folder), {"unread": True})
        self.assertIsNone(clh._switch_seen(self.ws, None))

    def test_a_malformed_entry_for_the_folder_in_a_readable_switch_record_is_not_no_change(self):
        """Away and back: the folder moved to the other account and reads as the first again. The record's
        outer JSON is valid; its entry for this folder is not whole."""
        self.launch(CORE)
        self.assertTrue(self.line(CORE, "old", T0 - 60))
        self.label(NEW)
        self.assertFalse(self.line(CORE, "new", T0))
        self.label(OLD)
        self.assertFalse(self.line(CORE, "new", T0 + 30))            # back on the launch account's label
        record, fk = self.ws / "state" / clh.SWITCH_FILE, clh._folder_key(self.folder)
        whole = json.loads(record.read_text())[fk]
        self.assertEqual((whole["account"], whole["gen"]), (self.old, 2))
        broken = [None, [], "x", 7, {}] + [{k: v for k, v in whole.items() if k != gone} for gone in ("gen", "since", "account")]
        broken += [{**whole, "gen": bad} for bad in ("2", 2.5, True, -1, None)]
        broken += [{**whole, "since": bad} for bad in ("then", None, True, float("nan"), float("inf"))]
        broken += [{**whole, "account": bad} for bad in ("", None, 7, ["a"])]
        other = ASessionThatIsNeitherTheCoreNorAWorker.OTHER
        for entry in broken:
            record.write_text(json.dumps({fk: entry, "another-folder": {"account": "x", "gen": 0, "since": 1.0}}))
            self.assertEqual(clh._switch_seen(self.ws, self.folder), {"unread": True}, entry)
            before = self.rec()
            at = T0 + 30 * 86400
            self.assertFalse(self.line(CORE, "new", at), entry)
            self.assertFalse(self.line(CORE, "old", at + 1), entry)
            self.assertTrue(json.loads(record.read_text())[fk]["lost"], "written anew as a lost history")
            self.assertFalse(self.limit(CORE, at + 2), entry)
            self.assertFalse(self.line(other, "new", at + 3), entry)
            self.assertFalse(self.limit(other, at + 4), entry)
            self.assertFalse(clh.limit_attributable(self.ws), entry)
            self.assertEqual(self.rec(), before)
            self.assertIsNone(self.served(at + 5))
        record.write_text(json.dumps({"another-folder": {"account": "x", "gen": 0, "since": 1.0}}))
        self.assertIsNone(clh._switch_seen(self.ws, self.folder), "no entry for this folder: none was kept")
        record.write_text(json.dumps({fk: whole}))
        self.assertEqual(clh._switch_seen(self.ws, self.folder), whole)
        self.assertFalse(self.line(CORE, "new", T0 + 60), "whole again, and the change is seen: still waiting")
        self.assertIsNotNone(self.change())

    def test_a_switch_record_lost_and_written_anew_is_a_change_never_a_first_sight(self):
        """Away and back, then the whole record is corrupted on disk and a monitor's next reading rewrites it."""
        self.launch(CORE)
        self.assertTrue(self.line(CORE, "old", T0 - 60))
        self.label(NEW)
        self.assertFalse(self.line(CORE, "new", T0))
        self.label(OLD)                                              # back on the launch account's label
        record, fk = self.ws / "state" / clh.SWITCH_FILE, clh._folder_key(self.folder)
        for n, broken in enumerate(("{not json", "[]", "7", "null", "")):
            at = T0 + 100 + 10 * n
            record.write_text(broken)
            clh.observe_session_switch(self.ws, None, at)            # the monitor's reading writes it anew
            kept = json.loads(record.read_text())
            self.assertEqual(kept[clh.HISTORY_LOST], at, broken)
            self.assertEqual((kept[fk]["account"], kept[fk]["since"]), (self.old, at))
            self.assertGreaterEqual(kept[fk]["gen"], 1, "never a clean history")
            before = self.rec()
            self.assertFalse(self.line(CORE, "new", at + 1), "a late reading of the other account")
            self.assertFalse(self.limit(CORE, at + 2), "and a late failure of it")
            self.assertFalse(clh.limit_attributable(self.ws))
            self.assertEqual(self.rec(), before)
            self.assertIsNone(self.served(at + 3))
        other = self.label(OLD, self.root / "another")
        self.assertEqual(clh._switch_seen(self.ws, other), {"unread": True}, "another folder, not read since the loss")
        self.assertGreaterEqual(clh.observe_switch(self.ws, other, self.old, T0 + 200)["gen"], 1)
        record.unlink()
        self.assertEqual(clh.observe_switch(self.ws, other, self.old, T0 + 300)["gen"], 0, "no record at all: a first sight")

    def rebuilt_at(self, when):
        """The switch record is corrupted and a monitor's reading at `when` writes it anew."""
        record, fk = self.ws / "state" / clh.SWITCH_FILE, clh._folder_key(self.folder)
        was = json.loads(record.read_text())[fk]
        record.write_text("{not json")
        clh.observe_session_switch(self.ws, None, when)
        return was, json.loads(record.read_text())[fk]

    def never_confirmed_again(self, at):
        """Nothing in the transcript, old or new, confirms a session across a lost history."""
        self.assertEqual(self.change()[2], clh.PENDING)
        self.assertIsNone(clh.moved_at(self.ws))
        self.assertIsNone(self.served(at + 1))
        before = self.rec()
        self.assertFalse(self.line(CORE, "new", at + 10, request=False), "the reply it already had, looked at again")
        self.assertFalse(self.line(CORE, "new", at + 20), "a new request, answered")
        self.assertFalse(self.line(CORE, "new", at + 20 + 10 * SETTLE), "and one long after any settle period")
        self.assertFalse(self.limit(CORE, at + 30 + 10 * SETTLE))
        self.assertFalse(clh.limit_attributable(self.ws))
        self.assertEqual(self.rec(), before)
        self.assertIsNone(self.served(at + 40 + 10 * SETTLE))
        self.assertEqual(self.change()[2], clh.LIKELY, "unconfirmed for good, until it is launched again")

    def launched_again(self, at):
        self.launch(CORE, at=at, on=self.new)
        self.assertIsNone(self.change(), "a launch that found the rebuilt record came after it")
        self.assertTrue(self.line(CORE, "new", at + 5), "its reading, tied to its own request, is filed")
        self.assertTrue(clh.limit_attributable(self.ws))
        self.assertEqual(self.served(at + 6)["seven_day"]["used_pct"], 20.0)

    def test_a_history_rebuilt_at_the_very_same_clock_time_confirms_nothing_from_the_transcript_it_had(self):
        """A clock that is held, or injected: generation, account and time all repeat, and the transcript
        already holds an answered request from before the loss. None of it confirms the rebuilt record."""
        at = self.confirmed()
        was, now = self.rebuilt_at(T0)                               # the time the first change was recorded at
        self.assertEqual((now["gen"], now["account"], now["since"]), (was["gen"], was["account"], was["since"]))
        self.assertNotEqual(now["epoch"], was["epoch"])
        self.assertTrue(now["lost"] and "lost" not in was)
        self.never_confirmed_again(at)
        self.launched_again(at + 20 * SETTLE)

    def test_a_history_rebuilt_by_a_clock_set_back_confirms_nothing_either(self):
        at = self.confirmed()
        was, now = self.rebuilt_at(T0 - 86400)                       # a day before the confirmation
        self.assertLess(now["since"], was["since"])
        self.never_confirmed_again(at)
        self.launched_again(at + 20 * SETTLE)

    def test_a_history_rebuilt_later_confirms_nothing_however_long_the_session_runs(self):
        at = self.confirmed()
        self.rebuilt_at(at + 100)
        self.never_confirmed_again(at + 100)
        self.launched_again(at + 100 + 20 * SETTLE)

    def test_away_and_back_then_a_lost_history_is_a_change_though_the_launch_account_is_the_folders(self):
        """A, B, A under the session; the history is lost; launch account and folder account are the same,
        and the rebuilt record is dated at or before the launch. It is still not 'no change'."""
        self.launch(CORE)
        self.assertTrue(self.line(CORE, "old", T0 - 60))
        self.label(NEW)
        self.assertFalse(self.line(CORE, "new", T0))
        self.label(OLD)
        self.assertFalse(self.line(CORE, "new", T0 + 30))
        record, fk = self.ws / "state" / clh.SWITCH_FILE, clh._folder_key(self.folder)
        for when in (T0 - 3600, T0 - 7200, T0 + 40):                 # the launch's own time, before it, after it
            record.write_text("{not json")
            clh.observe_session_switch(self.ws, None, when)
            entry = json.loads(record.read_text())[fk]
            self.assertEqual((entry["account"], entry["lost"]), (self.old, True))
            before = self.rec()
            self.assertIsNotNone(self.change(), when)
            self.assertFalse(self.line(CORE, "new", T0 + 2 * SETTLE), "a late reading of the other account")
            self.assertFalse(self.line(CORE, "old", T0 + 2 * SETTLE + 5), "and one of its own")
            self.assertFalse(self.limit(CORE, T0 + 2 * SETTLE + 6))
            self.assertFalse(clh.limit_attributable(self.ws))
            self.assertEqual(self.rec(), before)
            self.assertIsNone(self.served(T0 + 2 * SETTLE + 7))
        self.launch(CORE, at=T0 + 3 * SETTLE)                        # launched again, on the folder's account
        self.assertIsNone(self.change())
        self.assertTrue(self.line(CORE, "old", T0 + 3 * SETTLE + 5))

    def test_a_confirmation_older_than_its_change_is_none_whatever_its_id(self):
        at = self.confirmed()
        use = self.ws / "state" / clh.SIGNIN_USE_FILE
        kept = json.loads(use.read_text())
        self.assertEqual(kept["epoch"], clh.last_signin_change(self.ws, self.folder)["epoch"])
        use.write_text(json.dumps({**kept, "confirmed": T0 - 1}))    # the right id, a time before the change
        self.assertEqual(self.change()[2], clh.PENDING)
        self.assertIsNone(clh.moved_at(self.ws))
        self.assertIsNone(self.served(at + 1))
        use.write_text(json.dumps({k: v for k, v in kept.items() if k != "epoch"}))
        self.assertEqual(self.change()[2], clh.PENDING, "a kept state with no id matches nothing")
        record, fk = self.ws / "state" / clh.SWITCH_FILE, clh._folder_key(self.folder)
        entry = json.loads(record.read_text())[fk]
        use.write_text(json.dumps({**kept, "epoch": None}))
        record.write_text(json.dumps({fk: {k: v for k, v in entry.items() if k != "epoch"}}))
        self.assertEqual(self.change()[2], clh.PENDING, "nor does a record with none match a state with none")
        clh.observe_session_switch(self.ws, None, at + 5)
        self.assertTrue(clh.last_signin_change(self.ws, self.folder)["epoch"], "its next reading gives it one")

    def launch_file(self, env=CORE):
        seat = env.get("SUTANDO_TMUX_SESSION")
        return self.ws / "state" / clh._seat_file(clh.LAUNCH_ACCOUNT_FILE, seat)

    def nothing_filed_or_served(self, env, at):
        before = self.rec()
        self.assertFalse(self.line(env, "old", at, started=T0 - 30), "a late reading of the account left")
        self.assertFalse(self.line(env, "new", at + 1), "and one of the folder's account")
        self.assertFalse(self.limit(env, at + 2), "and a limit")
        self.assertEqual(self.rec(), before)
        self.assertIsNone(self.served(at + 3), "no block")
        self.assertIsNone(qs.unknown(self.ws), "and no reason it cannot vouch for")

    def test_a_corrupt_launch_record_on_disk_is_not_no_launch(self):
        at = self.confirmed()
        good = self.launch_file().read_text()
        for broken in ("{not json", "[]", ""):
            self.launch_file().write_text(broken)
            self.assertEqual(clh._launch_record(self.ws), {"unread": True})
            self.nothing_filed_or_served(CORE, at + 20)
            self.assertIsNone(clh.account_in_use(self.ws))
            self.assertIsNone(clh.limit_account(self.ws))
            self.assertFalse(clh.limit_attributable(self.ws))
        self.launch_file().write_text(good)
        self.assertTrue(self.line(CORE, "new", at + 60), "readable again: filed again")

    def test_a_launch_record_that_cannot_be_opened_is_not_no_launch(self):
        at = self.confirmed()
        self.launch_file().unlink()
        self.launch_file().mkdir()                                   # there, and not a file that can be read
        self.assertEqual(clh._launch_record(self.ws), {"unread": True})
        self.nothing_filed_or_served(CORE, at + 20)

    def test_a_workers_corrupt_launch_record_withholds_its_readings_too(self):
        self.moved(CORE, W1)
        self.assertTrue(self.line(W1, "new", T0 + SETTLE + 5))
        self.launch_file(W1).write_text("{not json")
        before = self.rec()
        self.assertFalse(self.line(W1, "old", T0 + SETTLE + 20, started=T0 - 30))
        self.assertFalse(self.line(W1, "new", T0 + SETTLE + 21))
        self.assertFalse(self.limit(W1, T0 + SETTLE + 22))
        self.assertEqual(self.rec(), before)
        self.assertFalse(clh.limit_attributable(self.ws, W1["SUTANDO_TMUX_SESSION"]))

    def test_no_launch_record_at_all_is_judged_by_the_folders_recorded_changes(self):
        """An install from before launch records: allowed as before, until its folder is on record as changed."""
        self.assertTrue(self.line(CORE, "old", T0 - 60), "no launch, no change on record: filed as before")
        self.assertTrue(self.limit(CORE, T0 - 50))
        self.assertTrue(clh.limit_attributable(self.ws))
        self.label(NEW)
        clh.observe_session_switch(self.ws, None, T0)
        self.assertFalse(self.line(CORE, "old", T0 + SETTLE + 60, started=T0 - 30), "then it is not 'no change'")
        self.assertFalse(self.limit(CORE, T0 + SETTLE + 61))
        self.assertFalse(clh.limit_attributable(self.ws))
        self.assertEqual(list(self.rec()["accounts"]), [self.old])
        self.assertTrue(self.line(CORE, "new", T0 + SETTLE + 70), "a reading tied to a request started since")

    def test_a_folder_sign_in_that_cannot_be_read_after_a_switch_is_not_no_change(self):
        at = self.confirmed()
        signin = Path(self.folder) / ".claude.json"
        for broken in ("{not json", json.dumps({"oauthAccount": None}), json.dumps([])):
            signin.write_text(broken)
            before = self.rec()
            self.assertFalse(self.line(CORE, "old", at + 20, started=T0 - 30))
            self.assertFalse(self.line(CORE, "new", at + 21))
            self.assertFalse(self.limit(CORE, at + 22))
            self.assertEqual(self.rec(), before)
            self.assertIsNone(self.served(at + 23))
            other = ASessionThatIsNeitherTheCoreNorAWorker.OTHER
            self.assertFalse(self.line(other, "new", at + 24))
            self.assertFalse(self.limit(other, at + 25))
        self.label(NEW)
        self.assertTrue(self.line(CORE, "new", at + 60))

    def test_a_session_state_that_cannot_be_read_is_nothing_kept_and_must_be_earned_again(self):
        at = self.confirmed()
        use = self.ws / "state" / clh.SIGNIN_USE_FILE
        use.write_text("{not json")
        self.assertEqual(self.change()[2], clh.PENDING, "not confirmed: nothing is filed or served on its word")
        self.assertIsNone(self.served(at + 1))
        self.asks(CORE, at + 10)                                     # a request under way: nothing ties a reading
        self.assertFalse(self.line(CORE, "new", at + 11, request=False))
        self.assertTrue(self.line(CORE, "new", at + 20), "confirmed again by a request it can be tied to")

    def test_a_quota_record_that_cannot_be_read_withholds(self):
        at = self.confirmed()
        record = self.ws / "state" / "quota-state.json"
        record.write_text("[]")
        self.assertFalse(self.line(CORE, "new", at + 40), "a contradiction that cannot be checked")
        self.assertEqual(record.read_text(), "[]", "and the record is not replaced by a guess")

    def test_a_usage_report_is_not_filed_and_no_block_is_served_when_the_sessions_state_cannot_be_read(self):
        at = self.confirmed()
        with mock.patch.object(clh, "session_account_change", side_effect=OSError), mock.patch.dict(os.environ, CORE):
            self.assertFalse(qr.record_usage_report(self.ws, _report("new", 15), 1800, now=at + 5,
                                                    config_dir=self.folder, core_dir=self.folder))
        with mock.patch.object(clh, "between_accounts", side_effect=OSError):
            self.assertIsNone(self.served(at + 6), "no block")
            self.assertIsNone(qs.unknown(self.ws), "and no reason it cannot vouch for")
            self.assertTrue(self.line(CORE, "new", at + 7), "its own entry is still its own")
        self.assertEqual(self.served(at + 8)["seven_day"]["used_pct"], 20.0)


class Kept(Sessions):
    """What held before this rule and still does."""

    def test_another_login_never_changes_the_cores_numbers(self):
        self.launch(CORE)
        self.assertTrue(self.line(CORE, "old", T0 - 60))
        with mock.patch.dict(os.environ, seat_env(self.elsewhere)):
            self.assertTrue(qr.record_statusline(self.ws, _reading("new", 0), now=T0, config_dir=self.elsewhere,
                                                 core_dir=self.folder))
        rec = self.rec()
        self.assertEqual((rec["account"], rec["utilization_7d"]), (self.old, 0.99))
        self.assertEqual(rec["accounts"][self.new]["utilization_7d"], 0.2)

    def test_a_session_whose_folder_never_changed_files_as_before(self):
        self.launch(CORE)
        self.assertTrue(self.line(CORE, "old", T0 - 60))
        kept = json.loads((self.ws / "state" / clh.SIGNIN_USE_FILE).read_text())
        self.assertEqual(set(kept), {"launched_at", "filed", "transcript"}, "what it filed, and where it writes")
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
