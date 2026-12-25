#!/usr/bin/env python3
"""An undelivered dedup report must not retire the question.

Two defects, one shape: the adapters decided the exchange was over by whether a
send was ATTEMPTED, not whether it landed. A `[deduped:]` with an empty holder
skipped recovery entirely, and a report whose send raised was archived anyway --
result and task both gone, so no later pass could retry and the asker was never
told. Both routes end with a real question permanently removed.

These drive the production `poll_results()` and the production `_dedup_recover`
wrappers; the failure arm is a send that genuinely raises, not a flag.

Run: python3 tests/bridge-dedup-report-retained.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

# Before anything reads the environment: no outer credential selector survives.
isolate_os_environ()

import asyncio
import atexit
import contextlib
import errno
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

# Bridges resolve channel config AT IMPORT. Isolate before any exec_module runs,
# in this file: relying on another module's setup is not isolation.
_CFG = tempfile.mkdtemp(prefix="ccd-dedup-retained-")
atexit.register(lambda: shutil.rmtree(_CFG, ignore_errors=True))
os.environ["CLAUDE_CONFIG_DIR"] = _CFG
os.environ["HOME"] = _CFG
_cfg_discord = Path(_CFG) / "channels" / "discord"
_cfg_discord.mkdir(parents=True, exist_ok=True)
(_cfg_discord / "access.json").write_text(json.dumps({"allowFrom": []}))
(_cfg_discord / ".env").write_text("DISCORD_BOT_TOKEN=test-token-not-real\n")

_cfg_telegram = Path(_CFG) / "channels" / "telegram"
_cfg_telegram.mkdir(parents=True, exist_ok=True)
(_cfg_telegram / "access.json").write_text(json.dumps({"allowFrom": []}))
(_cfg_telegram / ".env").write_text("TELEGRAM_BOT_TOKEN=test-token-not-real\n")

_cfg_slack = Path(_CFG) / "channels" / "slack"
_cfg_slack.mkdir(parents=True, exist_ok=True)
(_cfg_slack / "access.json").write_text(json.dumps({"allowFrom": []}))
(_cfg_slack / ".env").write_text(
    "SLACK_BOT_TOKEN=xoxb-test-not-real\nSLACK_APP_TOKEN=xapp-test-not-real\n")
os.environ.setdefault("DISCORD_BOT_TOKEN", "test-token-not-real")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test-token-not-real")
os.environ.setdefault("SLACK_BOT_TOKEN", "xoxb-test-not-real")
os.environ.setdefault("SLACK_APP_TOKEN", "xapp-test-not-real")


def _load_harness():
    """Reuse the poll-loop test's loader + SDK stubs rather than re-deriving them."""
    p = REPO / "tests" / "bridge-dedup-poll-loop.test.py"
    spec = importlib.util.spec_from_file_location("_dedup_harness", p)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


H = _load_harness()

from dedup_recovery import (  # noqa: E402
    ANOTHER_CHATS, NO_ANSWER_FOUND, NOT_CONFIRMED, SOMEBODY_ELSES, report_disposition, report_record)  # noqa: E402


class DispositionContract(unittest.TestCase):
    """The rule itself: only a confirmed report retires the ask."""

    def test_report_retires_only_when_confirmed(self):
        self.assertEqual(report_disposition("report", True), "archive")
        self.assertEqual(report_disposition("report", False), "retain")
        self.assertEqual(report_disposition("report", None), "retain")

    def test_a_truthy_non_true_is_not_a_confirmation(self):
        """An adapter returning a dict or a string has not confirmed anything."""
        for v in ("ok", 1, {"ok": True}, [1]):
            self.assertEqual(report_disposition("report", v), "retain", repr(v))

    def test_non_sending_actions_are_terminal(self):
        self.assertEqual(report_disposition("honour", None), "archive")
        self.assertEqual(report_disposition("requeue", None), "archive")

    def test_unknown_action_fails_closed(self):
        """This decides whether a question survives; the unknown case retains."""
        self.assertEqual(report_disposition("defer", None), "retain")
        self.assertEqual(report_disposition("something-new", True), "retain")


class WhatIsRead(unittest.TestCase):
    """The asker reads plain words; the ids are in the log line, and a malformed one only by its shape."""

    def test_no_internal_word_in_a_line(self):
        for line in (NO_ANSWER_FOUND, SOMEBODY_ELSES, ANOTHER_CHATS, NOT_CONFIRMED):
            for word in ("task", "`", "{", "fold", "holder", "marker", "gateway", "operator", "deliver", "re-ask"):
                self.assertNotIn(word, line)
            self.assertTrue(line.startswith("I ") and "your message" in line and "send it to me again" in line, line)

    def test_the_log_line_names_both_tasks(self):
        self.assertEqual(report_record("task-1", " task-2 ", "W"), "unresolved for task-1 (put together with task-2); its line: W")
        self.assertIn("(put together with no task)", report_record("task-1", None, "W"))
        odd = report_record("task-1", "../../etc/passwd", "W")
        self.assertIn("<malformed, 16 chars>", odd)
        self.assertNotIn("passwd", odd)


class AsAReply(unittest.TestCase):
    """The line is a reply to the message it is about, where the platform has replies."""

    def test_discord(self):
        try:
            db = H._load("_rr_discord_reply", "discord-bridge.py")
        except (Exception, SystemExit) as e:  # noqa: BLE001
            self.skipTest(f"discord-bridge not importable: {str(e)[:60]}")
        no, cut = type("Refused", (Exception,), {"status": 400}), type("Cut", (Exception,), {"status": 502})
        fake = types.SimpleNamespace(MessageReference=lambda **k: k, HTTPException=(no, cut))
        chan, posts = types.SimpleNamespace(id=7), []

        def run(message_id, error=None):
            posts.clear()

            async def post(_to, words, **kw):
                posts.append((words, kw.get("reference")))
                if error and kw.get("reference"):
                    raise error
            with mock.patch.object(db, "discord", fake), contextlib.redirect_stdout(io.StringIO()):
                asyncio.run(db._as_a_reply(post, chan, "W", message_id))
            return list(posts)
        ref = {"message_id": 42, "channel_id": 7, "fail_if_not_exists": False}
        self.assertEqual(run(None), [("W", None)])
        self.assertEqual(run(42), [("W", ref)])
        self.assertEqual(run(42, no("a system message")), [("W", ref), ("W", None)])
        for unclear in (cut("gone"), OSError("broke")):
            with self.assertRaises(type(unclear)):
                run(42, unclear)
            self.assertEqual(posts, [("W", ref)], "it may have arrived: not sent again")

    def test_telegram(self):
        tg = H._load("_rr_telegram_reply", "telegram-bridge.py")
        for header, want in (("source_message_id: 42\n", {"message_id": 42, "allow_sending_without_reply": True}),
                             ("source_message_id: 4x\n", None), ("", None)):
            with self.subTest(header=header), tempfile.TemporaryDirectory() as td:
                H._seed(tg, td, "", header + H.ORIG.replace("task:", "dedup_requeue_count: 1\ntask:"))
                calls = []
                out = io.StringIO()
                with mock.patch.object(tg, "api", lambda method, **k: calls.append(k) or {"ok": True}), \
                        contextlib.redirect_stdout(out):
                    self.assertEqual(tg._dedup_recover(H.TID, H.HOLDER, "5"), (None, "archive"))
                self.assertEqual([(c["text"], c.get("reply_parameters")) for c in calls], [(NO_ANSWER_FOUND, want)])
                self.assertIn(f"unresolved for {H.TID} (put together with {H.HOLDER})", out.getvalue())
        with tempfile.TemporaryDirectory() as td:
            H._seed(tg, td, "")
            (tg.TASKS_DIR / "task-9.txt").mkdir()
            self.assertIsNone(tg._asked_in("task-9"))
            self.assertIsNone(tg._asked_in("task-none"))


    def test_telegram_takes_the_message_from_the_headers_only(self):
        tg = H._load("_rr_telegram_headers", "telegram-bridge.py")
        with tempfile.TemporaryDirectory() as td:
            H._seed(tg, td, "", H.ORIG + "source_message_id: 7\n")
            self.assertIsNone(tg._asked_in(H.TID))

    def test_slack_quotes_the_message_where_there_is_no_thread(self):
        sl = H._load("_rr_slack_words", "slack-bridge.py")
        for thread, want in ((None, f'About "What is AG2Space?": {NO_ANSWER_FOUND}'), ("1.1", NO_ANSWER_FOUND)):
            with self.subTest(thread=thread), tempfile.TemporaryDirectory() as td:
                H._seed(sl, td, "", H.ORIG + "dedup_requeue_count: 1\n")
                said, out = [], io.StringIO()
                with mock.patch.object(sl, "_send_reply", lambda _c, _t, words, **_k: said.append(words) or True), \
                        contextlib.redirect_stdout(out):
                    self.assertEqual(sl._dedup_recover(H.TID, H.HOLDER, {"channel": "D1", "thread_ts": thread}), "archive")
                self.assertEqual(said, [want])
                self.assertNotIn("What is AG2Space", out.getvalue(), "nobody's words in the log")
        self.assertEqual(sl._task_text("task-none"), "")


class DiscordRealLoop(unittest.TestCase):
    """The production async branch, one pass, with a send that really fails."""

    def setUp(self):
        try:
            self.db = H._load("_rr_discord", "discord-bridge.py")
        except (Exception, SystemExit) as e:  # noqa: BLE001
            self.skipTest(f"discord-bridge not importable: {str(e)[:60]}")

    def _one_pass(self, td, marker, *, send_raises, orig=None, holder_channel=None):
        db = self.db
        orig = orig if orig is not None else H.ORIG + "dedup_requeue_count: 1\n"
        results, tasks = H._seed(db, td, "", orig)
        (results / f"{H.TID}.txt").write_text(marker)
        if holder_channel is not None:
            (tasks / "archive").mkdir()
            (tasks / "archive" / f"{H.HOLDER}.txt").write_text(
                f"channel_id: {holder_channel}\n")
            (results / "archive" / f"{H.HOLDER}-1785976425.txt").write_text("[REPLIED]")
        sent = []

        class _Chan:
            id = 4242

            async def send(self, text, **kw):
                if send_raises:
                    raise ConnectionRefusedError(errno.ECONNREFUSED, "channel unavailable")
                # Discord rejects a content-only send with no content; accepting
                # it here let a None payload read as delivered.
                if not text:
                    raise RuntimeError("Cannot send an empty message")
                sent.append(text)

        chan = _Chan()

        class _Client:
            def is_ready(self):
                return False

            async def fetch_channel(self, cid):
                return chan

        db.client = _Client()
        db._recovered_replies = {}
        db.pending_replies.clear()
        db.pending_replies[H.TID] = chan
        db.save_pending_replies = lambda *a, **k: None

        async def _sleep(_s):
            raise H._Stop()

        _orig = db.asyncio.sleep
        db.asyncio.sleep = _sleep
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                asyncio.run(db.poll_results())
        except H._Stop:
            pass
        finally:
            db.asyncio.sleep = _orig
        return {
            "sent": sent,
            "result_remaining": (results / f"{H.TID}.txt").exists(),
            "task_remaining": (tasks / f"{H.TID}.txt").exists(),
            "requeued": [p for p in tasks.glob("task-*.txt") if p.stem != H.TID],
            "log": buf.getvalue(),
        }

    def test_the_real_loop_replies_to_the_message_the_line_is_about(self):
        asked = []

        async def reply(_post, _channel, words, message_id):
            asked.append((words, message_id))
        with tempfile.TemporaryDirectory() as td, mock.patch.object(self.db, "_as_a_reply", reply):
            self.db.pending_reply_anchors.clear()          # as after a restart: only the file knows it
            self._one_pass(td, f"[deduped: {H.HOLDER}]", send_raises=False,
                           orig="source_message_id: 42\n" + H.ORIG + "dedup_requeue_count: 1\n")
        self.assertEqual(asked, [(NO_ANSWER_FOUND, 42)])

    def test_a_failed_report_retains_both_files(self):
        """The defect: the send raised and the question was archived regardless."""
        with tempfile.TemporaryDirectory() as td:
            r = self._one_pass(td, f"[deduped: {H.HOLDER}]", send_raises=True)
            self.assertEqual(r["sent"], [], "control broken: the send did not fail")
            self.assertTrue(r["result_remaining"],
                            f"result archived after an undelivered report; log={r['log'][-400:]}")
            self.assertTrue(r["task_remaining"],
                            "task archived after an undelivered report — unrecoverable")

    def test_a_delivered_report_still_retires(self):
        """The fix must not strand every recovery; a told asker is terminal."""
        with tempfile.TemporaryDirectory() as td:
            r = self._one_pass(td, f"[deduped: {H.HOLDER}]", send_raises=False)
            self.assertTrue(r["sent"] == [NO_ANSWER_FOUND],
                            f"asker never told; sent={r['sent']}")
            self.assertIn(f"unresolved for {H.TID} (put together with {H.HOLDER})", r["log"])
            self.assertFalse(r["result_remaining"], "retained a report that WAS delivered")

    def test_a_planner_that_raises_retains_both_files(self):
        """A planner exception proved nothing about the asker being answered.

        Before the fix `_dedup_recover` returned ("honour", None), which
        report_disposition archives -- retiring an unanswered question."""
        with tempfile.TemporaryDirectory() as td:
            db = self.db
            _orig_plan = db.plan_dedup_recovery
            db.plan_dedup_recovery = lambda *a, **k: (_ for _ in ()).throw(
                RuntimeError("plan exploded"))
            try:
                r = self._one_pass(td, f"[deduped: {H.HOLDER}]", send_raises=False)
            finally:
                db.plan_dedup_recovery = _orig_plan
            self.assertIn("plan exploded", r["log"],
                          "control broken: the planner did not raise")
            self.assertEqual(r["sent"], [], "nobody should have been told")
            self.assertTrue(r["result_remaining"],
                            f"result archived after a failed plan; log={r['log'][-400:]}")
            self.assertTrue(r["task_remaining"],
                            "task archived after a failed plan -- the question is unrecoverable")

    def test_a_cross_channel_notice_that_raises_retains_both_files(self):
        """The sibling shape: _target prelabelled the action terminal, so an
        exception from the second-pass notify still archived the question."""
        with tempfile.TemporaryDirectory() as td:
            r = self._one_pass(td, f"[deduped: {H.HOLDER}]",
                               send_raises=True, holder_channel=9999)
            self.assertEqual(r["sent"], [], "control broken: the notify did not fail")
            self.assertTrue(r["result_remaining"],
                            f"result archived after a failed cross-channel notice; "
                            f"log={r['log'][-400:]}")
            self.assertTrue(r["task_remaining"],
                            "task archived after a failed cross-channel notice")

    def test_a_delivered_cross_channel_notice_still_retires(self):
        """Positive control: without it the two tests above pass by construction."""
        with tempfile.TemporaryDirectory() as td:
            r = self._one_pass(td, f"[deduped: {H.HOLDER}]",
                               send_raises=False, holder_channel=9999)
            self.assertTrue(r["sent"] and all(r["sent"]),
                            f"control broken: the notify never sent a real body ({r['sent']!r})")
            self.assertEqual(r["sent"][0], ANOTHER_CHATS)
            self.assertFalse(r["result_remaining"],
                             "retained a cross-channel notice that WAS delivered")

    def test_empty_holder_spellings_reach_recovery(self):
        """`[deduped:]` and `[deduped: ]` are dedup markers, not silent archives."""
        for marker in ("[deduped:]", "[deduped: ]"):
            with self.subTest(marker=marker), tempfile.TemporaryDirectory() as td:
                r = self._one_pass(td, marker, send_raises=False, orig=H.ORIG)
                self.assertEqual(
                    len(r["requeued"]), 1,
                    f"{marker!r} archived without a re-ask; log={r['log'][-400:]}")


class WrapperDisposition(unittest.TestCase):
    """Slack and Telegram own only the send; both must report its outcome."""

    def _wrapper(self, name, filename):
        try:
            return H._load(f"_rr_{name}", filename)
        except (Exception, SystemExit):  # noqa: BLE001 - optional SDK absent
            return None

    def test_slack_retains_when_the_post_fails(self):
        mod = self._wrapper("slack", "slack-bridge.py")
        if mod is None:
            self.skipTest("slack-bridge not importable")
        with tempfile.TemporaryDirectory() as td:
            H._seed(mod, td, "", H.ORIG + "dedup_requeue_count: 1\n")
            target = {"channel": "C1", "thread_ts": None, "access_tier": "owner"}
            mod._send_reply = lambda *a, **k: False
            self.assertEqual(mod._dedup_recover(H.TID, H.HOLDER, target), "retain")
            mod._send_reply = lambda *a, **k: True
            self.assertEqual(mod._dedup_recover(H.TID, H.HOLDER, target), "retain", "not at once: it waits a second first")
            mod._srd.TRIES.forget(mod.RESULTS_DIR / f"{H.TID}.txt")
            self.assertEqual(mod._dedup_recover(H.TID, H.HOLDER, target), "archive")

    def test_slack_retains_when_the_post_raises(self):
        mod = self._wrapper("slack", "slack-bridge.py")
        if mod is None:
            self.skipTest("slack-bridge not importable")
        with tempfile.TemporaryDirectory() as td:
            H._seed(mod, td, "", H.ORIG + "dedup_requeue_count: 1\n")

            def _boom(*a, **k):
                raise RuntimeError("slack down")

            mod._send_reply = _boom
            self.assertEqual(
                mod._dedup_recover(H.TID, H.HOLDER,
                                   {"channel": "C1", "access_tier": "owner"}), "retain")

    def test_telegram_reads_the_ok_flag_it_was_already_given(self):
        mod = self._wrapper("telegram", "telegram-bridge.py")
        if mod is None:
            self.skipTest("telegram-bridge not importable")
        with tempfile.TemporaryDirectory() as td:
            H._seed(mod, td, "", H.ORIG + "dedup_requeue_count: 1\n")
            mod.send_reply = lambda *a, **k: {"ok": False, "fate": mod.unsent_message.Fate.REFUSED}
            self.assertEqual(mod._dedup_recover(H.TID, H.HOLDER, 77)[1], "retain")
            self.assertTrue((mod.RESULTS_DIR / f"{H.TID}.txt").exists(), "a plain no is tried again")
            mod.send_reply = lambda *a, **k: {"ok": True}
            self.assertEqual(mod._dedup_recover(H.TID, H.HOLDER, 77)[1], "archive")

    def test_telegram_still_returns_the_id_to_route(self):
        """The disposition is additive; the re-ask must stay routable."""
        mod = self._wrapper("telegram", "telegram-bridge.py")
        if mod is None:
            self.skipTest("telegram-bridge not importable")
        with tempfile.TemporaryDirectory() as td:
            H._seed(mod, td, "", H.ORIG)
            new_id, disp = mod._dedup_recover(H.TID, H.HOLDER, 77)
            self.assertTrue(new_id, "re-ask id lost — its reply would be unroutable")
            self.assertEqual(disp, "archive")


if __name__ == "__main__":
    unittest.main(verbosity=2)
