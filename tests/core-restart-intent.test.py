#!/usr/bin/env python3
"""Tests for src/core_restart_intent.py — the easy-restart intent hand-off
(sonichi#2401): owner chat command parsing (exact-match, no prose triggers),
atomic write, consume-before-act semantics, and the stale/malformed drops
that keep an ancient or corrupt intent from firing a surprise restart.

Run: python3 tests/core-restart-intent.test.py
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "..", "src"))  # sibling workspace_default import
_SRC = os.path.join(_HERE, "..", "src", "core_restart_intent.py")
_spec = importlib.util.spec_from_file_location("core_restart_intent", _SRC)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)


class TestParseRestartCommand(unittest.TestCase):
    def test_commands_match(self):
        for text, action in [("restart core", "restart"), ("Restart Core", "restart"),
                             ("  restart the core  ", "restart"), ("core restart", "restart"),
                             ("restart core!", "restart"), ("stop core", "stop"),
                             ("Stop the core.", "stop"), ("core stop", "stop")]:
            self.assertEqual(_mod.parse_restart_command(text), action, text)

    def test_prose_never_triggers(self):
        for text in ["we should restart core tomorrow", "the restart core question",
                     "restart", "core", "restart the core when convenient",
                     "please restart core now", "", None]:
            self.assertIsNone(_mod.parse_restart_command(text), repr(text))


class TestChatRequest(unittest.TestCase):
    """The one place a chat command becomes an intent and its answer, for every bridge."""

    def _intent(self, ws):
        path = _mod.intent_path(ws)
        return json.load(open(path)) if os.path.exists(path) else None

    def test_restart_writes_the_intent_and_answers_with_the_relaunch_line(self):
        with tempfile.TemporaryDirectory() as ws:
            action, ack = _mod.chat_request(ws, "Restart core", "discord")
            self.assertEqual(action, "restart")
            self.assertEqual(ack, "Restart requested — the app will relaunch the core in a few "
                                  "seconds (authenticated, GUI session). I'll be back once it's up.")
            got = self._intent(ws)
            self.assertEqual((got["action"], got["source"]), ("restart", "discord"))

    def test_stop_answers_that_it_stays_stopped(self):
        with tempfile.TemporaryDirectory() as ws:
            action, ack = _mod.chat_request(ws, "stop core", "s.space")
            self.assertEqual(action, "stop")
            self.assertEqual(ack, "Stop requested — the app will stop the core in a few seconds. "
                                  "It stays stopped until you say `restart core`.")
            self.assertEqual(self._intent(ws)["action"], "stop")

    def test_other_words_write_nothing(self):
        with tempfile.TemporaryDirectory() as ws:
            for text in ("please restart core now", "restart", "", None):
                self.assertIsNone(_mod.chat_request(ws, text, "discord"), repr(text))
            self.assertIsNone(self._intent(ws))

    def test_a_command_sent_too_long_ago_or_dated_ahead_writes_nothing(self):
        with tempfile.TemporaryDirectory() as ws:
            for age in (_mod.COMMAND_MAX_AGE_SEC + 1, 86400.0, -_mod._CLOCK_SKEW_SEC - 1, float("nan")):
                self.assertIsNone(_mod.chat_request(ws, "restart core", "s.space", age), age)
            self.assertIsNone(self._intent(ws))

    def test_a_command_inside_the_window_is_acted_on(self):
        for age in (0.0, 4.5, float(_mod.COMMAND_MAX_AGE_SEC), -5.0):
            with tempfile.TemporaryDirectory() as ws:
                self.assertEqual(_mod.chat_request(ws, "restart core", "s.space", age)[0], "restart", age)
                self.assertEqual(self._intent(ws)["action"], "restart")

    def test_the_window_is_shorter_than_the_intents_own_staleness_drop(self):
        self.assertLess(_mod.COMMAND_MAX_AGE_SEC, _mod.STALE_SEC)

    def test_a_failed_write_is_answered_as_not_queued(self):
        with tempfile.TemporaryDirectory() as ws:
            open(os.path.join(ws, "state"), "w").close()
            action, ack = _mod.chat_request(ws, "stop core", "discord")
            self.assertEqual(action, "stop")
            self.assertIn("Couldn't write the stop request", ack)
            self.assertIn("not queued", ack)


class TestWriteConsume(unittest.TestCase):
    def test_roundtrip_restart(self):
        with tempfile.TemporaryDirectory() as ws:
            p = _mod.write_intent(ws, "restart", "test")
            self.assertTrue(os.path.exists(p))
            self.assertEqual(_mod.consume_intent(ws), "restart")
            self.assertFalse(os.path.exists(p))  # consumed = deleted

    def test_consume_is_once(self):
        with tempfile.TemporaryDirectory() as ws:
            _mod.write_intent(ws, "stop", "test")
            self.assertEqual(_mod.consume_intent(ws), "stop")
            self.assertIsNone(_mod.consume_intent(ws))  # replay impossible

    def test_no_file_is_none(self):
        with tempfile.TemporaryDirectory() as ws:
            self.assertIsNone(_mod.consume_intent(ws))

    def test_unknown_action_rejected_at_write(self):
        with tempfile.TemporaryDirectory() as ws:
            with self.assertRaises(ValueError):
                _mod.write_intent(ws, "reboot-the-universe", "test")

    def test_stale_intent_dropped_and_consumed(self):
        with tempfile.TemporaryDirectory() as ws:
            p = _mod.write_intent(ws, "restart", "test")
            self.assertIsNone(_mod.consume_intent(ws, now=time.time() + _mod.STALE_SEC + 1))
            self.assertFalse(os.path.exists(p))  # stale file still consumed

    def test_malformed_json_dropped_and_consumed(self):
        with tempfile.TemporaryDirectory() as ws:
            p = _mod.intent_path(ws)
            os.makedirs(os.path.dirname(p))
            with open(p, "w") as f:
                f.write("{not json")
            self.assertIsNone(_mod.consume_intent(ws))
            self.assertFalse(os.path.exists(p))

    def test_unknown_action_in_file_dropped(self):
        with tempfile.TemporaryDirectory() as ws:
            p = _mod.intent_path(ws)
            os.makedirs(os.path.dirname(p))
            with open(p, "w") as f:
                json.dump({"action": "explode", "requested_at": time.time()}, f)
            self.assertIsNone(_mod.consume_intent(ws))

    def test_non_dict_payload_dropped(self):
        with tempfile.TemporaryDirectory() as ws:
            p = _mod.intent_path(ws)
            os.makedirs(os.path.dirname(p))
            with open(p, "w") as f:
                json.dump(["restart"], f)
            self.assertIsNone(_mod.consume_intent(ws))

    def test_unlink_failure_fails_closed(self):
        # qingyun #2408 P1: if the delete fails, the file survives and the
        # next 5s poll would replay the same action — a restart LOOP. No
        # positive consume → NO action, ever.
        with tempfile.TemporaryDirectory() as ws:
            p = _mod.write_intent(ws, "restart", "test")
            orig = os.unlink
            os.unlink = lambda pth: (_ for _ in ()).throw(OSError("locked"))
            try:
                self.assertIsNone(_mod.consume_intent(ws))   # fail closed
                self.assertIsNone(_mod.consume_intent(ws))   # and stays closed
            finally:
                os.unlink = orig
            self.assertTrue(os.path.exists(p))  # file intact for manual removal
            # once deletable again, the (non-stale) intent acts exactly once
            self.assertEqual(_mod.consume_intent(ws), "restart")
            self.assertIsNone(_mod.consume_intent(ws))

    def test_missing_requested_at_is_stale(self):
        with tempfile.TemporaryDirectory() as ws:
            p = _mod.intent_path(ws)
            os.makedirs(os.path.dirname(p))
            with open(p, "w") as f:
                json.dump({"action": "restart"}, f)  # requested_at absent → epoch 0 → stale
            self.assertIsNone(_mod.consume_intent(ws))


if __name__ == "__main__":
    unittest.main(verbosity=2)
