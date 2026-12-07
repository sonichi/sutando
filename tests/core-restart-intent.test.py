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


class TestClaim(unittest.TestCase):
    """A message with an id is claimed before its intent is written: seen again, it writes nothing."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = self._tmp.name
        self.writes = []
        real = _mod.write_intent

        def counted(workspace, action, source):
            out = real(workspace, action, source)
            self.writes.append(action)
            return out
        _mod.write_intent = counted
        self.addCleanup(setattr, _mod, "write_intent", real)

    def ask(self, text="restart core", age=1.0, mid="m-1", source="chan"):
        return _mod.chat_request(self.ws, text, source, age, mid)

    def claim(self, mid="m-1", source="chan"):
        path = _mod.claim_path(self.ws, source, mid)
        return json.load(open(path)) if os.path.exists(path) else None

    def test_the_claim_lives_in_the_state_area_under_a_digest_and_holds_no_message_id(self):
        self.ask(mid="$event:server.example")
        path = _mod.claim_path(self.ws, "chan", "$event:server.example")
        self.assertEqual(os.path.dirname(path), os.path.join(self.ws, "state", "core-restart-claims"))
        self.assertRegex(os.path.basename(path), r"^[0-9a-f]{64}\.json$")
        self.assertEqual(sorted(json.load(open(path))), ["action", "claimed_at", "stage"])
        self.assertNotIn("event", open(path).read() + os.path.basename(path))

    def test_the_claim_is_on_disk_before_the_intent_is_written(self):
        seen = []
        counted = _mod.write_intent

        def watching(workspace, action, source):
            seen.append(self.claim())
            return counted(workspace, action, source)
        _mod.write_intent = watching
        self.ask()
        self.assertEqual(seen[0]["stage"], "claimed")
        self.assertEqual(self.claim()["stage"], "written")

    def test_the_same_message_again_writes_no_second_intent_and_is_owed_the_same_line(self):
        first = self.ask()
        self.assertEqual(_mod.consume_intent(self.ws), "restart")
        self.assertEqual(self.ask(), first)
        self.assertEqual(self.writes, ["restart"])
        self.assertIsNone(_mod.consume_intent(self.ws))

    def test_once_its_answer_is_recorded_the_same_message_is_owed_nothing(self):
        self.ask()
        self.assertTrue(_mod.reply_recorded(self.ws, "chan", "m-1"))
        self.assertEqual(self.claim()["stage"], "answered")
        self.assertEqual(self.ask(), ("restart", None))
        self.assertEqual(self.ask(age=99999.0), ("restart", None), "claimed: its age no longer matters")
        self.assertEqual(self.writes, ["restart"])

    def test_a_claim_without_its_intent_confirmed_answers_interrupted_and_stays_consumed(self):
        os.makedirs(_mod.claims_dir(self.ws))
        _mod._write_claim(_mod.claim_path(self.ws, "chan", "m-1"), "stop", "claimed", time.time())
        action, line = self.ask("stop core")
        self.assertEqual(action, "stop")
        self.assertEqual(line, "Your stop request was interrupted before I could confirm it. If the core has "
                               "not stopped in a few seconds, send the command again as a new message.")
        self.assertEqual(self.ask("stop core")[1], line)
        self.assertEqual(self.writes, [], "the same message never writes; a new message is needed")
        self.assertEqual(self.ask("stop core", mid="m-2")[1], _mod._ACKS["stop"])
        self.assertEqual(self.writes, ["stop"])

    def test_an_unreadable_claim_is_a_claim(self):
        os.makedirs(_mod.claims_dir(self.ws))
        with open(_mod.claim_path(self.ws, "chan", "m-1"), "w") as f:
            f.write("{not json")
        self.assertEqual(self.ask(), ("restart", _mod._interrupted("restart")))
        self.assertEqual(self.writes, [])

    def test_a_failed_intent_write_is_claimed_and_answered_not_queued_every_time(self):
        def refuse(workspace, action, source):
            raise PermissionError("read-only")
        _mod.write_intent = refuse
        first = self.ask()
        self.assertIn("Couldn't write the restart request (PermissionError)", first[1])
        self.assertEqual(self.claim()["stage"], "failed")
        self.assertEqual(self.ask(), first)

    def test_a_claim_that_cannot_be_written_writes_no_intent(self):
        open(os.path.join(self.ws, "state"), "w").close()
        action, line = self.ask()
        self.assertIn("not queued", line)
        self.assertEqual(self.writes, [])
        self.assertTrue(_mod.reply_recorded(self.ws, "chan", "m-1"), "nothing to advance: the answer may go")

    def test_messages_and_channels_are_claimed_apart(self):
        self.ask(mid="m-1")
        self.ask(mid="m-2")
        self.ask(mid="m-1", source="other")
        self.assertEqual(self.writes, ["restart"] * 3)

    def test_an_old_message_is_never_claimed(self):
        self.assertIsNone(self.ask(age=_mod.COMMAND_MAX_AGE_SEC + 1))
        self.assertIsNone(self.claim())
        self.assertFalse(_mod.is_claimed(self.ws, "chan", "m-1"))

    def test_claims_are_dropped_past_the_keep_time_and_kept_inside_it(self):
        self.ask(mid="old")
        self.ask(mid="recent")
        now = time.time()
        for mid, age in (("old", _mod.CLAIM_KEEP_SEC + 5), ("recent", _mod.CLAIM_KEEP_SEC - 30)):
            os.utime(_mod.claim_path(self.ws, "chan", mid), (now - age, now - age))
        stray = os.path.join(_mod.claims_dir(self.ws), "x.json.123.tmp")
        open(stray, "w").close()
        os.utime(stray, (now - _mod.CLAIM_KEEP_SEC - 5, now - _mod.CLAIM_KEEP_SEC - 5))
        self.ask(mid="new")
        self.assertFalse(_mod.is_claimed(self.ws, "chan", "old"))
        self.assertFalse(os.path.exists(stray))
        self.assertTrue(_mod.is_claimed(self.ws, "chan", "recent"))
        self.assertEqual(sorted(n for n in os.listdir(_mod.claims_dir(self.ws)) if n.endswith(".json")).__len__(), 2)

    def test_a_dropped_claim_reopens_nothing_because_its_message_is_past_the_age_limit(self):
        self.assertGreaterEqual(_mod.CLAIM_KEEP_SEC, _mod.COMMAND_MAX_AGE_SEC + _mod._CLOCK_SKEW_SEC)
        self.ask(age=-float(_mod._CLOCK_SKEW_SEC))
        path = _mod.claim_path(self.ws, "chan", "m-1")
        gone = time.time() - _mod.CLAIM_KEEP_SEC - 1
        os.utime(path, (gone, gone))
        youngest = _mod.CLAIM_KEEP_SEC + 1 - _mod._CLOCK_SKEW_SEC
        self.assertIsNone(self.ask(age=float(youngest)), "the youngest it can be by then is already too old")
        self.assertEqual(self.writes, ["restart"])

    def test_without_an_id_nothing_is_claimed(self):
        _mod.chat_request(self.ws, "restart core", "chan")
        self.assertFalse(os.path.exists(_mod.claims_dir(self.ws)))
        self.assertTrue(_mod.reply_recorded(self.ws, "chan", None))

    def test_the_claim_and_the_intent_are_written_under_the_claims_lock(self):
        import contextlib
        held, seen = [], []
        real_lock, counted = _mod.locked_file, _mod.write_intent

        @contextlib.contextmanager
        def spy(path, **kw):
            with real_lock(path, **kw) as fd:
                held.append(str(path))
                try:
                    yield fd
                finally:
                    held.pop()

        def watching(workspace, action, source):
            seen.append(list(held))
            return counted(workspace, action, source)
        _mod.locked_file, _mod.write_intent = spy, watching
        self.addCleanup(setattr, _mod, "locked_file", real_lock)
        self.ask()
        self.assertEqual(seen, [[os.path.join(_mod.claims_dir(self.ws), ".lock")]])
        self.assertEqual(held, [])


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
