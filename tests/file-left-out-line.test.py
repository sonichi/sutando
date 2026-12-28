#!/usr/bin/env python3
"""A file that may not be sent: what people read about it, through each bridge's own send code.

No reader sees where the file lies. Its name is only for the owner, and only in the owner's own direct message.

Run: python3 tests/file-left-out-line.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import asyncio
import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))


def _load_harness():
    spec = importlib.util.spec_from_file_location("_poll_loop_harness", REPO / "tests" / "bridge-dedup-poll-loop.test.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


H = _load_harness()
_telegram = Path(H._CFG) / "channels" / "telegram"
_telegram.mkdir(parents=True, exist_ok=True)
(_telegram / "access.json").write_text(json.dumps({"allowFrom": ["5"], "tierMap": {"5": "owner"}}))
(_telegram / ".env").write_text("TELEGRAM_BOT_TOKEN=test-token-not-real\n")

NAMED = "I couldn't attach plan.pdf: I'm not allowed to send it."
UNNAMED = "I couldn't attach a file to this message."


class Case(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)
        self.file = self.dir / "private" / "plan.pdf"
        self.file.parent.mkdir()
        self.file.write_bytes(b"x")

    def load(self, name):
        try:
            mod = H._load(f"_left_out_{name}", f"{name}-bridge.py")
        except (Exception, SystemExit) as e:  # noqa: BLE001
            self.skipTest(f"{name}-bridge not importable: {str(e)[:60]}")
        self.enterContext(mock.patch.object(mod, "_is_path_sendable", lambda p: False))
        return mod

    def enterContext(self, cm):
        value = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        return value

    def no_path(self, said):
        for words in said:
            self.assertNotIn("private", words)
            self.assertNotIn(str(self.dir), words)


class Discord(Case):
    def answer(self, body, place, tier="owner", other=None, asker=""):
        db = self.load("discord")
        root = Path(tempfile.mkdtemp(dir=self.dir))
        orig = H.ORIG.replace("access_tier: owner", f"{asker}access_tier: {tier}")
        results, _ = H._seed(db, str(root), "", orig)
        (results / f"{H.TID}.txt").write_text(body)

        class Client:
            def is_ready(self):
                return False

            def get_channel(self, _cid):
                return other

        async def stop(_s):
            raise H._Stop()
        db._recovered_replies = {}
        db.pending_replies.clear()
        db.pending_replies[H.TID] = place
        db.pending_task_tiers[H.TID] = tier
        with mock.patch.object(db, "client", Client()), mock.patch.object(db.asyncio, "sleep", stop), \
                mock.patch.object(db, "save_pending_replies", lambda *a, **k: None), \
                mock.patch.object(db.discord, "DMChannel", DM, create=True), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.suppress(H._Stop):
            asyncio.run(db.poll_results())

    def test_only_the_owners_own_direct_message_has_the_name(self):
        marker = f"Here it is\n[file: {self.file}]"
        for place, want in ((DM(4242), NAMED), (Place(4242), UNNAMED)):
            with self.subTest(place=type(place).__name__):
                self.answer(marker, place)
                self.assertEqual(place.said, ["Here it is", want])

    def test_an_answer_sent_on_to_a_direct_message_has_no_name(self):
        mine, other = DM(4242), DM(777)
        self.answer(f"[channel: 777]\nHere it is\n[file: {self.file}]", mine, other=other)
        self.assertEqual((mine.said, other.said), ([], ["Here it is", UNNAMED]))

    def test_a_file_that_is_not_named(self):
        place = Place(4242)
        self.answer("Here it is\n[file: ]", place)
        self.assertEqual(place.said, ["Here it is", "I meant to attach a file here, but didn't say which one. "
                                                    "Ask me if something is missing."])
        place = Place(4242)
        self.answer("Here it is\n[file: ]", place, asker="sender_kind: agent\n")
        self.assertEqual(place.said[1:], ["I meant to attach a file here, but didn't say which one."], "an agent is asked nothing")


class Place:
    def __init__(self, cid):
        self.id, self.said = cid, []

    async def send(self, text=None, **_kw):
        self.said.append(text)
        return types.SimpleNamespace(id=1)


class DM(Place):
    recipient = None


class Telegram(Case):
    def test_the_owners_private_chat_and_a_group(self):
        tg = self.load("telegram")
        for access, chat, want in (({"allowFrom": ["5"], "tierMap": {"5": "owner"}}, "5", NAMED),
                                   ({"allowFrom": ["5"], "tierMap": {"5": "owner"}}, "-100", UNNAMED),
                                   ({"allowFrom": ["5", "6"], "tierMap": {"5": "owner", "6": "team"}}, "6", UNNAMED),
                                   (None, "5", UNNAMED)):
            with self.subTest(chat=chat, access=access):
                where = self.dir / "access.json"
                where.write_text(json.dumps(access) if access else "{broken")
                said = []
                with mock.patch.object(tg, "api", lambda _m, **k: said.append(k["text"]) or {"ok": True}), \
                        mock.patch.object(tg, "ACCESS_FILE", where), contextlib.redirect_stdout(io.StringIO()):
                    tg.send_reply(chat, f"Here it is\n[file: {self.file}]")
                self.assertEqual(said, ["Here it is", want])
                self.no_path(said)

    def test_a_file_that_is_not_named_asks_an_agent_nothing(self):
        tg = self.load("telegram")
        for kind, more in (("", " Ask me if something is missing."), ("sender_kind: agent\n", "")):
            (self.dir / "task-1.txt").write_text(f"id: task-1\nsource: telegram\nchat_id: 5\nuser_id: 5\n{kind}task: hi\n")
            said = []
            with mock.patch.object(tg, "api", lambda _m, **k: said.append(k["text"]) or {"ok": True}), \
                    mock.patch.object(tg, "TASKS_DIR", self.dir), contextlib.redirect_stdout(io.StringIO()):
                tg.send_reply("5", "[file: ]", task_id="task-1")
            self.assertEqual(said, ["I meant to attach a file here, but didn't say which one." + more])

    def test_a_guess_or_a_damaged_list_gives_no_name(self):
        tg = self.load("telegram")
        for access, want in (({"allowFrom": ["5", "6"]}, UNNAMED), (["5"], UNNAMED), ({"allowFrom": "5", "tierMap": ["5"]}, UNNAMED),
                             ({"allowFrom": 5}, UNNAMED), ({"allowFrom": ["5"], "tofuOwner": "5"}, NAMED),
                             ({"allowFrom": ["5", "6"], "tierMap": {"6": "owner"}, "tofuOwner": "5"}, UNNAMED),
                             ({"allowFrom": ["6"], "tierMap": {"5": "owner"}}, UNNAMED)):
            with self.subTest(access=access):
                where = self.dir / "access.json"
                where.write_text(json.dumps(access))
                said = []
                with mock.patch.object(tg, "api", lambda _m, **k: said.append(k["text"]) or {"ok": True}), \
                        mock.patch.object(tg, "ACCESS_FILE", where), contextlib.redirect_stdout(io.StringIO()):
                    tg.send_reply("5", f"Here it is\n[file: {self.file}]")
                self.assertEqual(said, ["Here it is", want])


class Slack(Case):
    def test_the_owners_direct_message_a_channel_and_somebody_else(self):
        sl = self.load("slack")
        gone = self.dir / "private" / "gone.pdf"
        for body, channel, tier, named in (("", "D1", "owner", True), ("", "C1", "owner", False), ("", "D1", "team", False),
                                           ("[channel: D2]\n", "D1", "owner", False), ("[channel: C2]\n", "D1", "owner", False)):
            with self.subTest(channel=channel, tier=tier, body=body):
                said = []
                app = types.SimpleNamespace(client=types.SimpleNamespace(
                    chat_postMessage=lambda **k: said.append(k["text"]) or {"ok": True, "ts": "1"}))
                with mock.patch.object(sl, "app", app), contextlib.redirect_stdout(io.StringIO()):
                    sl._send_reply(channel, None, f"{body}Here it is\n[file: {self.file}]\n[file: {gone}]", access_tier=tier)
                self.assertEqual(said, ["Here it is", *([NAMED, "I couldn't attach gone.pdf: I can't find it."] if named
                                                        else [UNNAMED, UNNAMED])])
                self.no_path(said)


if __name__ == "__main__":
    unittest.main(verbosity=2)
