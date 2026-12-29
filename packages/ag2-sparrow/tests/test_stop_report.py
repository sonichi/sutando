#!/usr/bin/env python3
"""A connector's reason for not answering, from its own state to the bridge's heartbeat (stop_report).
The runtimes are the connectors' own stand-ins: no account, no network."""
import io
import json
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.append(str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_antigravity_account_card as agy_t
import test_claude_code_quota_card as claude_t
import test_claude_local_profile as bridge_t
import test_codex_connector as codex_t
from ag2_sparrow import claude_local_records, claude_signin_handoff, health_command, stop_report
from ag2_sparrow.adapters.claude_code import account_card, inbox, launcher, session_stop

NOW = 1_790_000_000.0


class Record(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir, self.at, self.logs = tmp.name, [NOW], []
        self.report = self.new()

    def new(self):
        return stop_report.StopReport(self.dir, lambda *a: self.logs.append(a), now=lambda: self.at[0])

    def row(self):
        return stop_report.row(self.dir, self.at[0])

    def test_a_stop_keeps_its_start_until_it_ends_or_the_reason_changes(self):
        self.assertIsNone(self.row(), "nothing told, no row")
        self.report.tell("quota-limit", NOW + 3600)
        first = {"alive": True, "motion": "unknown", "condition": "abnormal", "reason": "quota-limit",
                 "since": NOW, "resets_at": NOW + 3600}
        self.assertEqual(self.row(), first)
        self.at[0] += 60
        self.new().tell("quota-limit", NOW + 3600)
        self.assertEqual(self.row(), first, "across a restart too")
        self.report.tell("needs-login", NOW + 3600)
        self.assertEqual(self.row(), {"alive": True, "motion": "unknown", "condition": "abnormal",
                                      "reason": "needs-login", "since": NOW + 60}, "no reset time for a sign-in")
        self.assertIsNone(stop_report.load(self.dir)["resets_at"])
        self.at[0] += 60
        self.report.tell()
        self.assertEqual((self.row()["condition"], self.row()["reason"], self.row()["since"]),
                         ("healthy", None, NOW + 120))

    def test_only_a_fresh_whole_record_is_a_row(self):
        self.report.tell("out-of-credits")
        self.at[0] += stop_report.FRESH_S
        self.assertIsNotNone(self.row())
        self.at[0] += 1
        self.assertIsNone(self.row(), "a connector that ended vouches for nothing")
        path = Path(self.dir) / stop_report.FILE
        for text in ("", "[]", "{", json.dumps({"reason": None}), json.dumps({"reason": "x y", "at": self.at[0]}),
                     json.dumps({"at": self.at[0]}), json.dumps({"at": self.at[0], "since": self.at[0]}),
                     json.dumps({"reason": None, "at": True}), json.dumps({"reason": None, "at": self.at[0] + 600})):
            path.write_text(text)
            self.assertIsNone(self.row(), text)
        path.write_text(json.dumps({"reason": "quota-limit", "at": self.at[0], "since": "x", "resets_at": "3pm"}))
        self.assertEqual((self.row()["since"], "resets_at" in self.row()), (None, False))

    def test_healthy_takes_evidence_newer_than_every_sign_and_than_this_process(self):
        self.report.stand()
        self.assertIsNone(self.row(), "no trouble seen is not evidence")
        self.report.worked(NOW - 1)
        self.report.stand()
        self.assertIsNone(self.row(), "an answer from before this process")
        self.report.worked()
        self.report.stand()
        self.assertEqual(self.row()["condition"], "healthy")
        self.at[0] += 5
        self.report.doubt()
        self.report.stand()
        self.assertIsNone(self.row())
        self.assertIsNone(self.report.reason())

    def test_a_stop_that_goes_out_of_sight_and_comes_back_is_the_same_stop(self):
        self.report.stand("quota-limit", NOW + 3600)
        self.at[0] += 60
        self.report.stand()
        self.assertIsNone(self.row())
        self.at[0] += 60
        again = self.new()
        self.assertIsNone(again.reason(), "no longer told")
        again.stand("quota-limit", NOW + 3600)
        self.assertEqual((self.row()["since"], again.reason()), (NOW, "quota-limit"))

    def test_the_reset_time_is_part_of_the_one_contract_for_a_row(self):
        row = {"alive": True, "motion": "idle", "condition": "abnormal", "reason": "quota-limit", "since": 1.0}
        self.assertEqual(health_command.validate(dict(row, resets_at=9.0)), (dict(row, resets_at=9.0), None))
        for other in (None, "3pm", True):
            self.assertEqual(health_command.validate(dict(row, resets_at=other)), (row, None))

    def test_an_unchanged_record_is_written_again_only_now_and_then(self):
        with mock.patch.object(os, "replace", wraps=os.replace) as wrote:
            for _ in range(7):
                self.report.tell("quota-limit")
                self.at[0] += 10
        self.assertEqual(wrote.call_count, 3)
        self.assertLess(stop_report.BEAT_S + stop_report.CHECK_S, stop_report.FRESH_S)

    def test_a_loop_looks_every_ten_seconds_and_never_without_a_bridge(self):
        self.assertEqual([self.report.due(), self.report.due()], [True, False])
        self.at[0] += stop_report.CHECK_S
        self.assertTrue(self.report.due())
        nowhere = stop_report.StopReport(None)
        nowhere.tell("quota-limit")
        self.assertEqual((nowhere.due(), nowhere.reason()), (False, None))

    def test_a_record_that_cannot_be_kept_is_said_once_and_never_raises(self):
        gone = stop_report.StopReport(os.path.join(self.dir, "none"), lambda *a: self.logs.append(a))
        gone.tell("quota-limit")
        gone.tell("quota-limit")
        self.assertEqual(self.logs, [("stop report not kept:", "FileNotFoundError")])


class Heartbeat(bridge_t.Bridge):
    def sent(self, inflight=(), snapshot=None):
        bodies = []
        rgb = bridge_t.rgb
        with mock.patch.object(rgb, "_health_snapshot", return_value=snapshot), \
                mock.patch.object(rgb, "_req", lambda m, p, body, timeout=None: bodies.append(body) or {}), \
                mock.patch.object(rgb, "_post_task_beats"), mock.patch.object(rgb, "_publish_task_steps"), \
                mock.patch.object(rgb, "_log"):
            self.assertTrue(rgb._post_heartbeat(set(inflight), force=True))
        return bodies[-1]

    def test_the_connectors_record_is_the_beats_health_row(self):
        self.assertNotIn("health", self.sent(), "no connector and no core: as before")
        report = stop_report.StopReport(bridge_t.rgb._STATE)
        report.tell("quota-limit", time.time() + 3600)
        beat = self.sent()
        self.assertEqual((beat["health"]["condition"], beat["health"]["reason"], beat["health"]["motion"]),
                         ("abnormal", "quota-limit", "idle"))
        self.assertGreater(beat["health"]["resets_at"], time.time())
        self.assertIn("worker_health.v1", beat["capabilities"])
        self.assertNotIn("status", beat, "the core's status is not the connector's")
        report.tell()
        beat = self.sent(["task-1"])
        self.assertEqual((beat["health"]["condition"], beat["health"]["reason"], beat["health"]["motion"]),
                         ("healthy", None, "moving"))

    def test_a_core_without_a_connector_keeps_its_own_row(self):
        self.assertEqual(self.sent(snapshot=bridge_t.core_row())["health"]["motion"], "idle")
        with mock.patch.object(bridge_t.rgb, "_HEALTH_COMMAND", mock.MagicMock(
                row=lambda: {"alive": True, "motion": "idle", "condition": "healthy", "reason": None, "since": None})):
            stop_report.StopReport(bridge_t.rgb._STATE).tell("quota-limit")
            self.assertIsNone(self.sent()["health"]["reason"], "an injected command outranks it")


class Codex(codex_t.CardWorld, unittest.TestCase):
    SNAPSHOT = {"primary": {"usedPercent": 100, "resetsAt": 4_000_000_000}}

    def setUp(self):
        super().setUp()
        self.home = Path(self.tmp.name) / "codex-home"
        self.home.mkdir()
        (self.home / "stub-account").write_text("alice@example.com")
        env = mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home)})
        env.start()
        (self.work / "state").mkdir(parents=True, exist_ok=True)
        self.c = codex_t.AccountCardTest.connector(self)
        self.asked = []
        self.c.rpc.request = lambda method, params=None, timeout=0: self.asked.append(method) or {}
        self.addCleanup(mock.patch.stopall)
        self.stamp = mock.patch.object(self.c, "_login_stamp", return_value=[1, 2, 3]).start()

    def told(self, c=None):
        """(condition, reason, reset time) as the bridge would send it, or None for no row."""
        c = c or self.c
        c.stop_report._next = 0.0
        c.report_stop()
        row = stop_report.row(self.bridge)
        return row and (row["condition"], row["reason"], row.get("resets_at"))

    def test_nothing_is_told_until_a_turn_says_it_and_the_server_is_never_asked(self):
        for stamp in ([1, 2, 3], None):
            self.stamp.return_value = stamp
            self.assertIsNone(self.told())
        self.c.stop_report.worked()
        self.assertEqual(self.told(), ("healthy", None, None))
        self.assertEqual(self.asked, [], "a request here holds up the next task")

    def test_a_limit_with_its_reset_time_then_an_answered_turn(self):
        self.c.rate_limits = self.SNAPSHOT
        self.c.quota_hit()
        self.assertEqual(self.told(), ("abnormal", "quota-limit", 4_000_000_000))
        self.c.quota.cleared()
        self.assertIsNone(self.told(), "gone, and nothing answered yet")
        self.c.stop_report.worked()
        self.assertEqual(self.told(), ("healthy", None, None))

    def test_a_limit_ends_at_its_reset_and_one_without_a_time_only_with_an_answer(self):
        self.c.rate_limits = {"primary": {"usedPercent": 100, "resetsAt": time.time() + 100}}
        self.c.quota_hit()
        self.c.stop_report.doubt()
        with mock.patch.object(self.c.quota, "now", lambda: time.time() + 101):
            self.assertEqual(self.told(), ("healthy", None, None))
            self.c.stop_report.doubt(time.time() + 101)
            self.assertIsNone(self.told(), "a turn that failed after the reset is newer than it")
        self.c.quota.cleared()
        self.c.rate_limits = {}
        self.c.quota_hit({"message": "usage limit"})
        with mock.patch.object(self.c.quota, "now", lambda: time.time() + 86400):
            self.assertEqual(self.told(), ("abnormal", "quota-limit", None), "not over because time went by")

    def test_a_refusal_after_the_reset_is_a_new_limit_with_no_dm_known(self):
        self.c.rate_limits = {"primary": {"usedPercent": 100, "resetsAt": time.time() + 100}}
        with mock.patch.object(self.c.quota, "room", return_value=""):
            self.c.quota_hit()
            with mock.patch.object(self.c.quota, "now", lambda: time.time() + 200):
                self.c.rate_limits = {"rateLimitReachedType": "workspace_member_credits_depleted"}
                self.c.quota_hit()
                self.assertEqual(self.told(), ("abnormal", "out-of-credits", None))

    def test_spent_credits_are_named_unless_a_window_that_resets_is_what_refuses(self):
        self.c.rate_limits = {"rateLimitReachedType": "workspace_member_credits_depleted"}
        self.c.quota_hit()
        self.assertEqual(self.told(), ("abnormal", "out-of-credits", None))
        self.c.rate_limits = {}
        self.assertEqual(self.told(), ("abnormal", "out-of-credits", None), "usage unread since a restart")
        self.c.rate_limits = dict({"rateLimitReachedType": "workspace_member_credits_depleted"}, **self.SNAPSHOT)
        self.c.quota_hit()
        self.assertEqual(self.told(), ("abnormal", "quota-limit", 4_000_000_000))
        self.assertFalse(codex_t.cc.credits_out({"rateLimitReachedType": "rate_limit_reached"}))

    def test_a_refused_login_until_the_login_file_changes(self):
        self.c.turn_login = [1, 2, 3]
        self.c.note_login_refused(True)
        self.assertEqual(self.told(), ("abnormal", "needs-login", None))
        self.stamp.return_value = [1, 2, 4]
        self.assertIsNone(self.told(), "signed in again, and nothing answered yet")

    def test_a_sign_in_the_server_says_is_over_ends_a_refusal_that_is_in_no_file(self):
        self.stamp.return_value, self.c.refused = None, True
        self.c.login_over({"loginId": "x", "success": False})
        self.assertEqual(self.told(), ("abnormal", "needs-login", None))
        self.c.login_over({"loginId": "x", "success": True})
        self.assertIsNone(self.told(), "and nothing answered yet")

    def test_a_refused_login_that_is_in_no_file_across_a_restart(self):
        self.stamp.return_value = None
        self.c.refused = True
        self.assertEqual(self.told(), ("abnormal", "needs-login", None))
        again = codex_t.AccountCardTest.connector(self)
        with mock.patch.object(again, "_login_stamp", return_value=None):
            self.assertEqual(self.told(again), ("abnormal", "needs-login", None))
        with mock.patch.object(again, "_login_stamp", return_value=[9, 9, 9]):
            self.assertIsNone(self.told(again), "a login file written since is another login")

    def test_the_serving_loop_reports_each_way_a_turn_ends(self):
        """Each turn is served by a connector started for it, so the reasons also survive a restart."""
        def served(task, text="hello"):
            self.serve(task, text)
            rec = stop_report.load(self.bridge)
            return rec.get("reason") if rec.get("at") else "no row"
        self.assertIsNone(served("task-1"), "answered")
        self.assertEqual(served("task-2", "[[fail]] hi"), "no row", "none of the three, and not known to work")
        self.assertEqual(served("task-3", "[[limit-bare]] hi"), "quota-limit")
        self.assertIsNone(served("task-4"), "answered again")
        (self.home / "stub-locked").write_text("1")
        self.assertEqual(served("task-5"), "needs-login", "every turn refused")
        os.unlink(self.home / "stub-locked")
        self.assertEqual(served("task-6", "[[limit-bare]] hi"), "quota-limit", "a limit is told to a login that works")


class Antigravity(agy_t.AccountCardTest):
    def told(self):
        self.connector.stop_report._next = 0.0
        self.connector.report_stop()
        row = stop_report.row(self.connector.args.bridge_state)
        return row and (row["condition"], row["reason"])

    def served(self, task, text):
        """What the serving loop itself left told, with no look of the test's own."""
        self.dm(task, text)
        self.serve()
        rec = stop_report.load(self.connector.args.bridge_state)
        return rec.get("reason") or "healthy" if rec.get("at") else "no row"

    def test_the_serving_loop_reports_each_way_a_turn_ends(self):
        self.assertEqual(self.served("task-s1", "STUB:QUOTA hi"), "quota-limit")
        self.assertEqual(self.served("task-s2", "hello"), "healthy")

    def test_signed_out_across_a_restart_until_a_turn_is_answered(self):
        signed_in = self.w.home / "signed-in"
        kept = signed_in.read_bytes()
        signed_in.unlink()
        self.assertEqual(self.served("task-s1", "STUB:TEXT hi"), "needs-login")
        self.connector.refused = self.connector.refused_under = None
        self.assertEqual(self.told(), ("abnormal", "needs-login"), "a restart knows no better until a turn runs")
        signed_in.write_bytes(kept)
        self.assertEqual(self.served("task-s2", "hello"), "healthy")

    def test_a_sign_in_changed_since_ends_signed_out_and_proves_nothing(self):
        self.dm("task-s0", "hello")
        self.serve()
        for restarted in (False, True):
            self.connector.refused, self.connector.refused_under = True, None
            with mock.patch.object(self.connector.accounts, "auth_marker", return_value="one") as marker:
                self.connector.stop_report.doubt()
                self.assertEqual(self.told(), ("abnormal", "needs-login"))
                if restarted:
                    self.connector.refused = self.connector.refused_under = None
                    self.assertEqual(self.told(), ("abnormal", "needs-login"))
                marker.return_value = None
                self.assertEqual(self.told(), ("abnormal", "needs-login"), "not known is no change")
                marker.return_value = "two"
                self.assertIsNone(self.told())
                self.assertIsNone(self.told())

    def test_a_quota_error_after_signing_in_again_is_the_limit(self):
        self.dm("task-s0", "hello")
        self.serve()
        self.connector.refused = True
        self.assertEqual(self.told(), ("abnormal", "needs-login"))
        self.assertEqual(self.served("task-s1", "STUB:QUOTA hi"), "quota-limit")


RULE = "\u2500" * 60 + "\n"
BOX = RULE + "\u276f \n" + RULE + "  ? for shortcuts\n"
LA = " (America/Los_Angeles)"


def limit(when, menu=True, what="usage"):
    line = "  \u23bf  You've hit your %s limit \u00b7 resets %s%s\n" % (what, when, LA)
    return line + (claude_t.MENU if menu else "\n" + BOX)


def after(line):
    """The prompt box under `line`, the last thing said."""
    return "\u276f hello\n" + line + "\n\n" + BOX


class Claude(claude_t.NoticeBase):
    WHEN = 1_790_000_000.0      # Sep 21 2026, 7:13 AM in Los Angeles
    THREE_PM = 1_790_028_000.0
    HEALTHY = ("healthy", None, None)

    def setUp(self):
        super().setUp()
        self.at[0], self.session, self.stuck = self.WHEN, "one", False
        self.start()

    def start(self):
        """A supervisor starting (again) on the same folders."""
        self.report = stop_report.StopReport(self.bridge, now=lambda: self.at[0])

    def look(self, pane, at=None):
        """(condition, reason, reset time) told for this pane at `at` (30 s later), None for no row."""
        self.at[0] = self.at[0] + 30 if at is None else at
        session_stop.look(self.root, self.report, pane, self.at[0], self.session, self.stuck)
        row = stop_report.row(self.bridge, self.at[0])
        return row and (row["condition"], row["reason"], row.get("resets_at"))

    def answer(self):
        with mock.patch.object(claude_local_records.time, "time", lambda: self.at[0] + 1):
            claude_local_records.note_turn(self.root, True)

    def limited(self, until=None):
        return ("abnormal", "quota-limit", self.THREE_PM if until is None else until)

    def test_healthy_only_after_the_session_answered_a_task(self):
        self.assertIsNone(self.look(BOX))
        self.answer()
        self.assertEqual(self.look(BOX), self.HEALTHY)
        self.start()
        self.assertIsNone(self.look(BOX), "the supervisor started again")
        self.answer()
        self.assertEqual(self.look(BOX), self.HEALTHY)
        self.session = "two"
        self.assertIsNone(self.look(BOX), "a new session answered nothing yet")
        self.stuck = True
        self.answer()
        self.assertIsNone(self.look(BOX), "a dialog or a stall")

    def test_a_later_limit_after_the_first_ones_reset_is_a_stop_with_its_own_time(self):
        self.assertEqual(self.look(limit("3pm")), self.limited())
        sep25 = session_stop.reset_at("resets Sep 25, 9am" + LA, self.WHEN)
        weekly = limit("Sep 25, 9am", what="weekly")
        self.assertEqual(self.look(weekly, self.THREE_PM + 5), self.limited(sep25))
        self.assertEqual(self.look(weekly, self.THREE_PM + 3600), self.limited(sep25))

    def test_the_menu_left_open_past_the_reset_is_still_the_stop(self):
        self.assertEqual(self.look(limit("3pm")), self.limited())
        for late in (60, 3660):
            told = self.look(limit("3pm"), self.THREE_PM + late)
            self.assertEqual(told, ("abnormal", "quota-limit", None), "a time gone by is not told")
        self.assertIsNone(self.look(limit("3pm", menu=False)), "closed after the reset: not known to work")
        self.answer()
        self.assertEqual(self.look(limit("3pm", menu=False)), self.HEALTHY)

    def test_a_closed_menu_stays_the_stop_until_the_reset_or_an_answer(self):
        self.assertEqual(self.look(limit("3pm")), self.limited())
        for pane in (limit("3pm", menu=False), BOX):
            self.assertEqual(self.look(pane, self.at[0] + 900), self.limited())
        self.start()
        self.assertEqual(self.look(BOX), self.limited(), "across a restart")
        self.assertEqual(self.look(limit("3pm", menu=False), self.THREE_PM + 1), self.HEALTHY)

    def test_a_new_session_says_nothing_until_it_shows_the_limit_itself(self):
        self.look(limit("3pm"))
        first = stop_report.load(self.bridge)["since"]
        self.session = "two"
        self.assertIsNone(self.look(BOX), "not healthy, and the account may be another")
        self.assertEqual(self.look(limit("3pm")), self.limited())
        self.assertEqual(stop_report.load(self.bridge)["since"], first, "the same stop, told once")

    def verb(self, name, *extra, stages="staged", said=b"hello"):
        """The CLI verb the Mod runs at a turn's end, on a claim that stages and publishes; its exit code."""
        lc = types.SimpleNamespace(stage_result=lambda *a: stages, publish_and_settle=lambda *a, **kw: "settled",
                                   claims=types.SimpleNamespace(load=lambda task_id: None))
        args = types.SimpleNamespace(root=str(self.root), verb=name, task_id="task-1", turn_id="turn-1",
                                     **dict({"detail": "turn error without a reply", "error_stdin": False}, **dict(extra)))
        with mock.patch.object(inbox, "_lifecycle", return_value=lc), mock.patch.object(inbox, "print", create=True), \
                mock.patch.object(inbox, "marked", lambda root, task_id, body, **kw: body), \
                mock.patch.object(inbox.sys, "stdin", io.TextIOWrapper(io.BytesIO(said))), \
                mock.patch.object(claude_local_records.time, "time", lambda: self.at[0] + 1):
            return inbox.main(args)

    def failed(self, code):
        """A turn that Claude Code ended with the error `code`, as the Mod parks it."""
        self.assertEqual(self.verb("park", ("error_stdin", True), said=code.encode()), 0)

    def test_only_the_sessions_own_stage_verb_is_evidence(self):
        self.assertNotEqual(self.verb("stage", stages="parked"), 0)
        self.assertEqual(claude_local_records.turn_times(self.root)[0], 0.0, "an answer that was refused")
        self.failed("rate_limit")
        self.assertEqual(self.verb("park"), 0)
        self.assertEqual(claude_local_records.turn_times(self.root)[0], 0.0, "a failed or aborted turn")
        self.assertEqual(self.verb("stage"), 0)
        self.assertGreater(claude_local_records.turn_times(self.root)[0], 0.0)

    def test_the_connector_starts_again_on_the_records_it_kept(self):
        self.assertEqual(inbox.prepare_root(str(self.root)), "")
        self.look(BOX)
        self.assertEqual(self.verb("stage"), 0)
        self.look(limit("3pm"))
        kept = {p.name for p in Path(self.root, "state").iterdir()}
        self.assertLessEqual({session_stop.FILE, claude_local_records.ANSWERED_NAME}, kept)
        self.assertEqual(inbox.prepare_root(str(self.root)), "")

    def test_the_connector_starts_again_after_and_during_an_account_sign_in(self):
        self.assertEqual(inbox.prepare_root(str(self.root)), "")
        waiting = account_card.AccountCard.sign_in_dir(mock.Mock(root=str(self.root)))
        claude_signin_handoff.cancel(waiting)
        self.assertTrue(Path(str(waiting) + ".lock").is_file(), "the lock stays behind")
        self.assertEqual(inbox.prepare_root(str(self.root)), "", "after a sign-in")
        waiting.mkdir()
        self.assertEqual(inbox.prepare_root(str(self.root)), "", "while one waits, or left by a reboot")

    def test_the_connector_starts_again_after_it_refused_somebody_it_does_not_serve(self):
        self.assertEqual(inbox.prepare_root(str(self.root)), "")
        inbox.refusal_body(str(self.root), {"id": "task-1", "user_id": "@guest:s.example", "channel_id": "!r:s.example"})
        self.assertTrue(list(Path(self.root, "state", "refusal-notices").iterdir()), "the note stays behind")
        self.assertEqual(inbox.prepare_root(str(self.root)), "")

    def test_a_failed_turn_never_turns_a_stop_healthy(self):
        self.look(limit("3pm"))
        self.assertEqual(self.look(limit("3pm", menu=False)), self.limited())
        self.failed("rate_limit")
        for pane in (limit("3pm", menu=False), BOX):
            self.assertEqual(self.look(pane), self.limited(), "before the reset")
        self.session = "two"
        self.look(BOX)
        self.answer()
        self.assertEqual(self.look(BOX), self.HEALTHY)
        self.assertIsNone(self.look(after("  \u23bf  API Error: 429 rate limited")))
        self.failed("rate_limit")
        self.assertIsNone(self.look(after("  \u23bf  API Error: 429 rate limited")))
        self.assertIsNone(self.look(BOX))
        for line in ("  \u23bf  You've reached your Fable limit. Run /usage-credits to continue or switch models with /model.",
                     "  \u23bf  Your account does not have access to Claude Code. Please run /login.", ""):
            self.answer()
            self.assertEqual(self.look(BOX), self.HEALTHY)
            self.failed("rate_limit")
            for wait in (30, 3600):
                self.assertIsNone(self.look(after(line), self.at[0] + wait), line)
        out = after("  \u23bf  Login expired \u00b7 Please run /login")
        self.assertEqual(self.look(out), ("abnormal", "needs-login", None))
        self.failed("authentication_failed")
        self.assertEqual(self.look(out), ("abnormal", "needs-login", None))

    def test_an_answer_ends_a_closed_limit_before_its_reset(self):
        self.look(limit("3pm"))
        self.answer()
        self.assertEqual(self.look(BOX), self.HEALTHY)

    def test_an_answer_and_then_a_failed_turn_between_two_looks_are_both_seen(self):
        self.look(limit("3pm"))
        self.look(limit("3pm", menu=False))
        self.answer()
        self.at[0] += 2
        self.failed("server_error")
        self.assertIsNone(self.look(BOX), "the limit is over, and nothing is known to work")

    def test_a_reset_proves_nothing_when_something_else_turned_up_meanwhile(self):
        self.look(limit("3pm"))
        self.assertEqual(self.look(after("  \u23bf  API Error: 500 internal")), self.limited())
        self.assertIsNone(self.look(BOX, self.THREE_PM + 1))

    def test_a_banner_without_a_menu_tells_nothing(self):
        self.look(BOX)
        self.answer()
        self.assertEqual(self.look(BOX), self.HEALTHY)
        self.assertIsNone(self.look(limit("3pm", menu=False)))
        self.assertIsNone(self.look(limit("3pm", menu=False)))
        self.answer()
        self.assertEqual(self.look(limit("3pm", menu=False)), self.HEALTHY, "answered under it")

    def test_words_in_a_reply_or_a_tools_output_are_no_stop(self):
        for line in ("\u23fa It failed because the\n  session expired before the retry ran.",
                     "\u23fa This happens:\n  authentication failed when the key is old.",
                     "  \u23bf  Authentication required", "\u23fa The API said\n  insufficient credits for this key.",
                     "\u23fa Run it once more, then\n  please run /login",
                     "  \u23bf  Please run /login\n\n\u23fa That tool wants a sign-in.",
                     "  \u23bf  Not logged in \u00b7 Please run /login\n\n\u273b Thinking\u2026 (esc to interrupt)"):
            self.assertIsNone(session_stop.firm(after(line)), line)
            self.answer()
            self.assertIsNone(self.look(after(line)), line)
            self.look(BOX)
        for line in ("\u23fa You're out of credits there.", "\u23fa Please run /login", "\u23fa All done.",
                     "\u23fa The message you saw is: Not logged in \u00b7 Please run /login",
                     "\u23fa Bash(claude -p hi)\n  \u23bf  Invalid API key \u00b7 Please run /login",
                     "  \u23bf  \u2717 401 OAuth token has expired. Re-authenticate to continue. \u00b7 Retrying in 8s"):
            self.assertIsNone(session_stop.firm(after(line)), line)
        self.look(BOX)
        self.answer()
        self.assertEqual(self.look(BOX), self.HEALTHY)
        pinned = BOX + "  \u26a0 Usage limit reached \u00b7 continuing automatically at 1am \u00b7 esc to cancel\n"
        self.assertIsNone(self.look(pinned), "it waits a limit out")

    def test_claude_codes_own_lines_are_the_stop(self):
        for line, why in (("  \u23bf  Login expired \u00b7 Please run /login", "needs-login"),
                          ("  \u23bf  Invalid API key \u00b7 Please run\n     /login", "needs-login"),
                          ("  \u23bf  Please run /login \u00b7 API Error: 401\n\u273b Worked for 0s", "needs-login"),
                          ("\u23fa Not logged in \u00b7 Please run /login", "needs-login"),
                          ("\u23fa Please run /login \u00b7 API Error: 401", "needs-login"),
                          ("  \u23bf  OAuth token revoked \u00b7 Please run /login", "needs-login"),
                          ("  \u23bf  OAuth access token has expired \u00b7 Please run /login", "needs-login"),
                          ("  \u23bf  Login reached its time limit \u00b7 Please run /login", "needs-login"),
                          ('  \u23bf  API Error: 401 {"type":"error"} \u00b7 Please run /login', "needs-login"),
                          ('  \u23bf  API Error: 403 {"type":"error"} \u00b7 Please run /login', "needs-login"),
                          ("  \u23bf  \u2717 401 OAuth token has expired. Re-authenticate to continue.", "needs-login"),
                          ("  \u23bf  You're out of usage credits. Run /usage-credits to adjust your monthly spend limit or\n"
                           "     /model to switch models.\n\u273b Cooked for 1s \u00b7 done 11:12 PM", "out-of-credits"),
                          ("  \u23bf  Credit balance is too low", "out-of-credits"),
                          ("  \u23bf  Credit balance too low \u00b7 Add funds: https://example.com/billing", "out-of-credits"),
                          ("  \u23bf  You're out of credits. Add more to keep going.", "out-of-credits")):
            self.assertEqual(session_stop.firm(after(line)), why, line)
        self.assertEqual(session_stop.firm("  \u23bf  Login expired \u00b7 Please run /login\n"), "needs-login", "no box")
        screen = "  Login\n\n  Select login method:\n\n  \u276f 1. Claude account\n    2. Console account\n"
        self.assertEqual(session_stop.firm(screen), "needs-login")
        self.assertIsNone(session_stop.firm(screen + "\n  Login successful\n\n" + BOX))

    def test_the_signed_out_pane_kept_in_the_repository_is_the_stop(self):
        """STUCK_PANE of tests/runtime-health.test.py, as captured and with its input box."""
        stuck = ("  \u23bf  Not logged in \u00b7 Please run /login\n     \u00b7 Run in another terminal: security unlock-keychain\n"
                 "\u273b Worked for 0s\n" + " " * 53 + "Not logged in \u00b7 Run /login\n")
        self.assertEqual(session_stop.firm(stuck), "needs-login")
        self.assertEqual(session_stop.firm(stuck + BOX), "needs-login")

    def test_no_words_of_the_pane_are_kept(self):
        self.look(after("\u23fa Not logged in \u00b7 Please run /login is what it said"))
        self.look(after("API Error: 429 a private word"))
        kept = Path(self.root, "state", session_stop.FILE).read_text()
        self.assertTrue(json.loads(kept)["doubts"])
        self.assertNotIn("private", kept)

    def test_what_is_drawn_around_the_box_hides_no_line(self):
        """Rows as captured in tests/core-input-watch.test.py, tests/_helpers/claude_pane.py and tests/fixtures."""
        right, named = " " * 44, "\u2500" * 70 + " sutando-worker-17c6 \u2500\n"
        box = "\u276f\u00a0\n" + RULE
        above = ("", right + "\u25cf high \u00b7 /effort\n", right + "\u2714 Update installed \u00b7 Restart to update\n",
                 right + "\u25cf a notice added later\n", " " * 16 + "tmux focus-events off\n", "\u25cf high \u00b7 /effort\n", right + "tmux detected \u00b7 scroll with PgUp/PgDn\n",
                 "Sutando: compacting" + right + "[-]\n\n",
                 "  \u23bf  Automatic continue stopped \u00b7 your login changed or ended \u00b7 send a prompt to continue\n")
        below = ("  ? for shortcuts\n", "  \u23f5\u23f5 bypass permissions on \u00b7 1 monitor\n\n  \u23fa main\n"
                 "  \u25ef general-purpose  Write the summary\u2026 7m 12s\n", "  \u29c9  a-page\n")
        for line, why in (("  \u23bf  Login expired \u00b7 Please run /login\n", "needs-login"),
                          ("  \u23bf  Credit balance is too low\n", "out-of-credits"), ("\u23fa Done.\n", None)):
            for row in above:
                for edge in (RULE, named):
                    for under in below:
                        pane = "\u276f hello\n" + line + "\u273b Worked for 0s\n\n" + row + edge + box + under
                        self.assertEqual(session_stop.firm(pane), why, pane)

    def test_signing_in_again_ends_it_and_an_answer_makes_it_healthy(self):
        out = "  \u23bf  Login expired \u00b7 Please run /login"
        self.assertEqual(self.look(after(out)), ("abnormal", "needs-login", None))
        back = after(out + "\n\n\u276f /login\n  \u23bf  Login successful")
        self.assertIsNone(self.look(back))
        self.assertIsNone(self.look(back, self.at[0] + 3600))
        self.answer()
        self.assertEqual(self.look(back), self.HEALTHY)

    def test_the_reset_words_as_a_moment(self):
        day = 86400
        for said, at in (("resets 3pm" + LA, self.THREE_PM), ("resets 3:05pm" + LA, self.THREE_PM + 300),
                         ("resets 7am" + LA, self.THREE_PM + day - 8 * 3600), ("resets Sep 23, 3pm" + LA, self.THREE_PM + 2 * day),
                         ("resets 23 Sep, 3pm" + LA, self.THREE_PM + 2 * day), ("resets Jan 2, 2pm" + LA, self.THREE_PM + 103 * day),
                         ("resets 3pm (Mars/Base)", None), ("resets 45pm" + LA, None), ("resets Foo 3, 3pm" + LA, None), ("", None)):
            self.assertEqual(session_stop.reset_at(said, self.WHEN), at, said)
        self.assertGreater(session_stop.reset_at("resets 3pm", self.WHEN), self.WHEN, "no zone: this computer's")

    def test_the_supervisors_tick_reports_the_pane_and_a_failure_never_stops_it(self):
        logs, pane = [], [BOX]
        lc = types.SimpleNamespace(
            root=self.root, cfg=self.cfg, config_dir=self.root, clock=lambda: self.at[0], log=logs.append, observation={},
            tm=types.SimpleNamespace(capture=lambda pane_id: pane[0]), account_switches=lambda: None,
            attach_command=lambda: "", quota=lambda text, session: None, stop_report=self.report)
        lc.report_stop = lambda *a: launcher.Launcher.report_stop(lc, *a)

        def tick(text):
            pane[0] = text
            self.at[0] += stop_report.CHECK_S
            launcher.Launcher.observe(lc, {"generation": {"pane_id": "%1", "nonce": "one"}, "stall": lc.observation.get("stall")})
            row = stop_report.row(self.bridge, self.at[0])
            return row and (row["condition"], row["reason"], row.get("resets_at"))
        self.assertIsNone(tick(BOX))
        self.answer()
        self.assertEqual(tick(BOX), self.HEALTHY)
        with mock.patch.object(launcher.trust, "dialog", return_value="trust"):
            self.assertIsNone(tick(BOX))
        quoted = after("  \u23bf  Login expired \u00b7 Please run /login")
        (Path(self.root) / "tasks").mkdir(exist_ok=True)
        (Path(self.root) / "tasks" / "task-q.txt").write_text("task: what does Login expired \u00b7 Please run /login mean?\n")
        self.assertIsNone(tick(quoted), "a task's own words")
        (Path(self.root) / "tasks" / "task-q.txt").unlink()
        self.assertEqual(tick(quoted), ("abnormal", "needs-login", None))
        self.assertEqual(tick(limit("3pm")), self.limited())
        with mock.patch.object(session_stop, "look", side_effect=RuntimeError("broken")):
            tick(BOX)
        self.assertIn("stop not reported (RuntimeError: broken)", logs)


# The bases' own tests run in their own modules.
for _cls, _base in ((Antigravity, agy_t.AccountCardTest), (Heartbeat, bridge_t.Bridge), (Codex, codex_t.CardWorld)):
    for _name in [n for n in dir(_base) if n.startswith("test_")]:
        setattr(_cls, _name, None)
del _cls, _base


class NoWordsLeave(unittest.TestCase):
    def test_a_row_holds_only_the_reason_and_times(self):
        with tempfile.TemporaryDirectory() as d:
            now = time.time()
            Path(d, stop_report.FILE).write_text(json.dumps(
                {"reason": "quota-limit", "at": now, "since": now, "resets_at": now, "said": "sarah@example.com hit"}))
            self.assertEqual(set(stop_report.row(d)), {"alive", "motion", "condition", "reason", "since", "resets_at"})


if __name__ == "__main__":
    unittest.main()
