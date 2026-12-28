#!/usr/bin/env python3
"""A connector's reason for not answering, from its own state to the bridge's heartbeat (stop_report).
The runtimes are the connectors' own stand-ins: no account, no network."""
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
import test_antigravity_account_card as agy_t  # noqa: E402
import test_claude_code_quota_card as claude_t  # noqa: E402
import test_claude_local_profile as bridge_t  # noqa: E402
import test_codex_connector as codex_t  # noqa: E402
from ag2_sparrow import stop_report  # noqa: E402
from ag2_sparrow.adapters.claude_code import launcher, quota_card  # noqa: E402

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
                     json.dumps({"reason": None, "at": True}), json.dumps({"reason": None, "at": self.at[0] + 600})):
            path.write_text(text)
            self.assertIsNone(self.row(), text)
        path.write_text(json.dumps({"reason": "quota-limit", "at": self.at[0], "since": "x", "resets_at": "3pm"}))
        self.assertEqual((self.row()["since"], "resets_at" in self.row()), (None, False))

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
        self.answer = {"account": {"type": "chatgpt"}, "requiresOpenaiAuth": True}
        self.c.rpc.request = lambda method, params=None, timeout=0: self.said()
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(self.c, "_login_stamp", return_value=[1, 2, 3]).start()

    def said(self):
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def told(self):
        self.c.stop_report._next = 0.0
        self.c.report_stop()
        row = stop_report.row(self.bridge)
        return row["reason"], row.get("resets_at")

    def test_a_limit_with_its_reset_time_then_an_answered_turn(self):
        self.assertEqual(self.told(), (None, None))
        self.c.rate_limits = self.SNAPSHOT
        self.c.quota_hit()
        self.assertEqual(self.told(), ("quota-limit", 4_000_000_000))
        self.c.quota.cleared()
        self.assertEqual(self.told(), (None, None))

    def test_a_limit_ends_at_its_reset_and_one_without_a_time_only_with_an_answer(self):
        self.c.rate_limits = {"primary": {"usedPercent": 100, "resetsAt": time.time() + 100}}
        self.c.quota_hit()
        with mock.patch.object(self.c.quota, "now", lambda: time.time() + 101):
            self.assertEqual(self.told(), (None, None))
        self.c.quota.cleared()
        self.c.rate_limits = {}
        self.c.quota_hit({"message": "usage limit"})
        with mock.patch.object(self.c.quota, "now", lambda: time.time() + 86400):
            self.assertEqual(self.told(), ("quota-limit", None), "not over because time went by")

    def test_spent_credits_are_named_unless_a_window_that_resets_is_what_refuses(self):
        self.c.rate_limits = {"rateLimitReachedType": "workspace_member_credits_depleted"}
        self.c.quota_hit()
        self.assertEqual(self.told(), ("out-of-credits", None))
        self.c.rate_limits = dict(self.c.rate_limits, **self.SNAPSHOT)
        self.c.quota_hit()
        self.assertEqual(self.told(), ("quota-limit", 4_000_000_000))
        self.assertFalse(codex_t.cc.credits_out({"rateLimitReachedType": "rate_limit_reached"}))

    def test_a_refused_login_until_the_login_file_changes(self):
        self.c.turn_login = [1, 2, 3]
        self.c.note_login_refused(True)
        self.assertEqual(self.told(), ("needs-login", None))
        with mock.patch.object(self.c, "_login_stamp", return_value=[1, 2, 4]):
            self.assertEqual(self.told(), (None, None), "signed in again")

    def test_with_no_login_file_the_server_is_asked(self):
        with mock.patch.object(self.c, "_login_stamp", return_value=None):
            self.assertEqual(self.told(), (None, None), "a login kept elsewhere")
            self.answer = {"account": None, "requiresOpenaiAuth": False}
            self.assertEqual(self.told(), (None, None), "none is needed")
            self.answer = {"account": None, "requiresOpenaiAuth": True}
            self.assertEqual(self.told(), ("needs-login", None))
            self.answer = RuntimeError("timed out")
            self.assertEqual(self.told(), ("needs-login", None), "unread: what was told stands")

    def test_the_serving_loop_reports(self):
        (self.home / "stub-limits").write_text("out")
        self.serve("task-1", "hello")
        self.assertEqual(stop_report.load(self.bridge).get("reason"), "quota-limit")


class Antigravity(agy_t.AccountCardTest):
    def told(self):
        self.connector.stop_report._next = 0.0
        self.connector.report_stop()
        return stop_report.load(self.connector.args.bridge_state)["reason"]

    def test_a_quota_error_until_a_turn_is_answered(self):
        self.dm("task-s1", "STUB:QUOTA hi")
        self.serve()
        self.assertIsNone(stop_report.load(self.connector.args.bridge_state)["reason"], "the serving loop reports")
        self.assertEqual(self.told(), "quota-limit")
        self.dm("task-s2", "hello")
        self.serve()
        self.assertIsNone(self.told())

    def test_signed_out_across_a_restart_until_a_turn_is_answered(self):
        signed_in = self.w.home / "signed-in"
        kept = signed_in.read_bytes()
        signed_in.unlink()
        self.dm("task-s1", "STUB:TEXT hi")
        self.serve()
        self.assertEqual(self.told(), "needs-login")
        self.connector.refused = None
        self.assertEqual(self.told(), "needs-login", "a restart knows no better until a turn runs")
        signed_in.write_bytes(kept)
        self.dm("task-s2", "hello")
        self.serve()
        self.assertIsNone(self.told())


class Claude(claude_t.NoticeBase):
    WHEN = 1_790_000_000.0      # Sep 21 2026, 7:13 AM in Los Angeles
    THREE_PM = 1_790_028_000.0

    def test_a_limit_and_its_reset_time_from_the_pane_until_the_banner_is_long_gone(self):
        self.at[0] = self.WHEN
        self.tick(claude_t.LIMITED)
        self.assertEqual(quota_card.standing(self.root, self.at[0]), ("quota-limit", self.THREE_PM))
        self.tick(claude_t.QUIET, 10)
        self.assertEqual(quota_card.standing(self.root, self.at[0])[0], "quota-limit", "scrolled is not over")
        self.tick(claude_t.QUIET, quota_card.CLEAR_S)
        self.assertEqual(quota_card.standing(self.root, self.at[0]), (None, None))

    def test_a_limit_is_over_at_its_reset_and_credits_have_none(self):
        self.at[0] = self.WHEN
        self.tick(claude_t.LIMITED)
        self.assertEqual(quota_card.standing(self.root, self.THREE_PM), (None, None))
        quota_card.save(self.root, {})
        self.tick(claude_t.CREDITS)
        self.assertEqual(quota_card.standing(self.root, self.at[0]), ("out-of-credits", None))

    def test_the_reset_words_as_a_moment(self):
        la, day = " (America/Los_Angeles)", 86400
        for said, at in (("resets 3pm" + la, self.THREE_PM), ("resets 3:05pm" + la, self.THREE_PM + 300),
                         ("resets 7am" + la, self.THREE_PM + day - 8 * 3600), ("resets Sep 23, 3pm" + la, self.THREE_PM + 2 * day),
                         ("resets 23 Sep, 3pm" + la, self.THREE_PM + 2 * day), ("resets Jan 2, 2pm" + la, self.THREE_PM + 103 * day),
                         ("resets 3pm (Mars/Base)", None), ("resets 45pm" + la, None), ("resets Foo 3, 3pm" + la, None), ("", None)):
            self.assertEqual(quota_card.reset_at(said, self.WHEN), at, said)
        self.assertGreater(quota_card.reset_at("resets 3pm", self.WHEN), self.WHEN, "no zone: this computer's")

    def test_signed_out_is_the_line_it_sits_at_not_old_scrollback(self):
        line = "  ⎿  Invalid API key · Please run /login\n"
        self.assertTrue(quota_card.signed_out(line + claude_t.QUIET))
        self.assertFalse(quota_card.signed_out(line + "answered\n" * quota_card.TAIL_LINES + claude_t.QUIET))
        self.assertFalse(quota_card.signed_out(claude_t.LIMITED))

    def test_the_supervisor_tells_it_and_a_failure_never_stops_it(self):
        logs = []
        lc = types.SimpleNamespace(root=self.root, clock=lambda: self.at[0], log=logs.append,
                                   stop_report=stop_report.StopReport(self.bridge, now=lambda: self.at[0]))

        def told(pane):
            self.at[0] += stop_report.CHECK_S
            launcher.Launcher.report_stop(lc, pane)
            return stop_report.row(self.bridge, self.at[0])["reason"]
        self.at[0] = self.WHEN
        self.assertIsNone(told(claude_t.QUIET))
        self.assertEqual(told("Please run /login\n"), "needs-login")
        self.tick(claude_t.LIMITED)
        self.assertEqual(told(claude_t.LIMITED), "quota-limit")
        self.assertEqual(stop_report.row(self.bridge, self.at[0])["resets_at"], self.THREE_PM)
        with mock.patch.object(quota_card, "standing", side_effect=RuntimeError("broken")):
            told(claude_t.QUIET)
        self.assertEqual(logs, ["stop not reported (RuntimeError: broken)"])

    def test_the_ticks_observation_reports_the_pane(self):
        self.assertIn("nonce\") or \"\"))\n        self.report_stop(text)", Path(launcher.__file__).read_text())


# The bases' own tests run in their own modules.
for _cls, _base in ((Antigravity, agy_t.AccountCardTest), (Heartbeat, bridge_t.Bridge), (Codex, codex_t.CardWorld)):
    for _name in [n for n in dir(_base) if n.startswith("test_")]:
        setattr(_cls, _name, None)


class NoWordsLeave(unittest.TestCase):
    def test_a_row_holds_only_the_reason_and_times(self):
        with tempfile.TemporaryDirectory() as d:
            now = time.time()
            Path(d, stop_report.FILE).write_text(json.dumps(
                {"reason": "quota-limit", "at": now, "since": now, "resets_at": now, "said": "sarah@example.com hit"}))
            self.assertEqual(set(stop_report.row(d)), {"alive", "motion", "condition", "reason", "since", "resets_at"})


if __name__ == "__main__":
    unittest.main()
