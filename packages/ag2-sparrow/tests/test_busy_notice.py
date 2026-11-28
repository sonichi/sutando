#!/usr/bin/env python3
"""The line a message gets while the connector is still on another turn (ag2_sparrow/busy_notice.py): once per
waiting message, the message in hand named only to the owner in their own DM, never for a tap or a command.

Run:
    python3 -m pytest -q packages/ag2-sparrow/tests/test_busy_notice.py
"""
import contextlib
import io
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

# Before the imports below: the connectors reach the agent's token file (the room tools' exchange).
isolate_os_environ()

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_antigravity_adapter as ta  # noqa: E402  (its hermetic env and Work)

import test_codex_connector as tcc  # noqa: E402  (its stub server and CardWorld)

from ag2_sparrow import busy_notice, connector_cards  # noqa: E402
from ag2_sparrow.adapters.antigravity import antigravity_connector as gc  # noqa: E402

AGENT = "@agy-bot:s.space"
DM, ROOM = "!dm:s.space", "!room:s.space"


def setUpModule():
    ta.setUpModule()


def tearDownModule():
    ta.tearDownModule()


class BusyNoticeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.w = ta.Work(self.tmp.name)
        self.state = self.w.root / "state"
        self.state.mkdir(exist_ok=True)
        self.bridge = Path(str(self.w.root) + ".bridge") / "state"
        self.bridge.mkdir(parents=True, exist_ok=True)
        self.logs = []
        self.notice = busy_notice.BusyNotice(str(self.state), str(self.bridge), "Antigravity", busy_notice.reader,
                                             lambda *a: self.logs.append(a), is_message=gc.acp_host.is_message)

    def task(self, tid, body, room=DM, kind="dm", tier="owner", **more):
        lines = ["id: " + tid, "timestamp: 2026-11-28T00:00:00Z", "source: ag2space", "channel_id: " + room,
                 "channel_kind: " + kind, "source_message_id: $m-" + tid, "user_id: @alice:s.space",
                 "access_tier: " + tier] + ["%s: %s" % kv for kv in more.items()]
        (self.w.root / "tasks" / (tid + ".txt")).write_text("\n".join(lines + ["task: " + body]) + "\n", encoding="utf-8")
        return tid + ".txt"

    def posted(self):
        sent = []
        connector_cards.Poster(self.bridge, lambda p: sent.append(p) or {"ok": True, "event_id": "$n%d" % len(sent)},
                               log=lambda line: None).sweep()
        return [(s["room_id"], s["extra_content"]["space.ag2.card"]["text"]) for s in sent]

    def look(self, waiting, in_hand="make the game end when the timer runs out"):
        return self.notice.look(str(self.w.root / "tasks"), waiting, in_hand)

    def test_each_waiting_message_is_told_once_with_how_many_are_ahead(self):
        waiting = [self.task("task-b", "there's no game over"), self.task("task-c", "and this picture")]
        self.assertEqual(self.look(waiting), 2)
        self.assertEqual(self.posted(), [
            (DM, 'Still working on "make the game end when the timer runs out". Yours is next.'),
            (DM, 'Still working on "make the game end when the timer runs out". 2 messages are ahead of yours.')])
        self.assertEqual(self.look(waiting), 0, "told once")
        self.assertEqual(self.posted(), [])
        self.assertEqual(json.loads((self.state / busy_notice.STATE_NAME).read_text()), ["task-b", "task-c"])
        # A new arrival is told its own place; the two before it are not told again.
        self.assertEqual(self.look(waiting + [self.task("task-d", "one more")]), 1)
        self.assertEqual([t for _, t in self.posted()],
                         ['Still working on "make the game end when the timer runs out". 3 messages are ahead of yours.'])

    def test_only_the_owner_in_their_dm_reads_which_message_is_in_hand(self):
        waiting = [self.task("task-room", "hello", room=ROOM, kind="room"),
                   self.task("task-guest", "hi there", room=ROOM, kind="room", tier="guest"),
                   self.task("task-team", "hi", tier="team", collaborator="true")]
        self.assertEqual(self.look(waiting, "my private errand"), 3)
        for _, text in self.posted():
            self.assertNotIn("private errand", text)
            self.assertTrue(text.startswith("Still working on an earlier message."), text)

    def test_a_tap_a_command_an_event_or_an_empty_message_is_not_told(self):
        waiting = [self.task("task-tap", "Switch account", card_click=json.dumps({"card_id": "x", "action": "y"})),
                   self.task("task-slash", "/account"), self.task("task-empty", " "),
                   self.task("task-joined", "you were added", event_type="room.joined")]
        self.assertEqual(self.look(waiting), 0)
        self.assertEqual(self.posted(), [])
        self.assertFalse((self.state / busy_notice.STATE_NAME).exists())

    def test_a_long_message_is_named_by_how_it_begins_and_nothing_is_said_where_no_card_can_post(self):
        self.assertEqual(busy_notice.quote("  two\nlines  "), "two lines")
        long = busy_notice.quote("x" * 200)
        self.assertEqual((len(long), long[-1]), (busy_notice.QUOTE_MAX, "…"))
        bare = busy_notice.BusyNotice(str(self.state), None, "Antigravity", busy_notice.reader, lambda *a: None)
        self.assertEqual(bare.look(str(self.w.root / "tasks"), [self.task("task-b", "hello")]), 0)
        # A task that cannot be read, or a list that cannot be kept, never raises into the turn.
        self.assertEqual(self.look(["task-gone.txt"]), 0)
        (self.state / busy_notice.STATE_NAME).write_text("not json")
        with mock.patch.object(busy_notice.BusyNotice, "keep", side_effect=OSError("full")):
            self.assertEqual(self.look(["task-b.txt"]), 1)
        (self.state / busy_notice.STATE_NAME).write_text(json.dumps({"not": "a list"}))
        self.assertEqual(self.notice.told(), [])

    def test_the_watch_looks_while_a_turn_runs_and_stops_with_it(self):
        waiting = [self.task("task-b", "there's no game over")]
        with busy_notice.Watch(self.notice, str(self.w.root / "tasks"), lambda: waiting, "the first", look_s=0.02,
                               first_s=0.02):
            deadline = time.time() + 5
            while not (self.state / busy_notice.STATE_NAME).exists() and time.time() < deadline:
                time.sleep(0.01)
        self.assertEqual([t for _, t in self.posted()], ['Still working on "the first". Yours is next.'])
        self.assertFalse([t for t in threading.enumerate() if t.name == "busy-notice"])
        # A turn that ends before the first look says nothing; a look that fails never reaches the turn.
        with busy_notice.Watch(self.notice, str(self.w.root / "tasks"), lambda: [self.task("task-c", "later")], "x"):
            pass
        self.assertEqual(self.posted(), [])
        boom = mock.Mock(side_effect=RuntimeError("inbox gone"))
        with busy_notice.Watch(self.notice, str(self.w.root / "tasks"), boom, "x", look_s=0.02, first_s=0.02):
            deadline = time.time() + 5
            while not boom.called and time.time() < deadline:
                time.sleep(0.01)
        self.assertTrue(any("look failed" in a[0] for a in self.logs))

    def test_the_antigravity_connector_tells_a_message_that_arrives_during_a_turn(self):
        self.task("task-a", "make the game end")
        connector = gc.Connector(self.w.args("--agent-id", AGENT))
        real = connector.handle

        def slow(name):
            if name == "task-a.txt":
                self.task("task-b", "there's no game over")      # arrives while the first is in hand
                deadline = time.time() + 5
                while not (self.state / busy_notice.STATE_NAME).exists() and time.time() < deadline:
                    time.sleep(0.01)
            return real(name)
        with mock.patch.object(busy_notice, "FIRST_LOOK_S", 0.02), mock.patch.object(busy_notice, "LOOK_S", 0.02), \
                mock.patch.object(connector, "handle", slow), contextlib.redirect_stderr(io.StringIO()):
            connector.serve()
        self.assertIn('Still working on "make the game end". Yours is next.', [t for _, t in self.posted()])


class CodexBusyNoticeTest(tcc.CardWorld, unittest.TestCase):
    def test_the_codex_connector_tells_a_message_that_arrives_during_a_turn(self):
        self.dm("task-a", "make the game end")
        told = self.work / "state" / busy_notice.STATE_NAME
        real = tcc.cc.Connector.run_task

        def slow(connector, headers, prompt, caps=None):
            if not told.exists():
                self.dm("task-b", "there's no game over")       # arrives while the first is in hand
                deadline = time.time() + 5
                while not told.exists() and time.time() < deadline:
                    time.sleep(0.01)
            return real(connector, headers, prompt, caps)
        with mock.patch.object(busy_notice, "FIRST_LOOK_S", 0.02), mock.patch.object(busy_notice, "LOOK_S", 0.02), \
                mock.patch.object(tcc.cc.Connector, "run_task", slow), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(tcc.run_connector(self.work, once=2), 0)
        self.assertIn('Still working on "make the game end". Yours is next.', [c["text"] for _, c in self.posted()])
        self.assertTrue(tcc.result(self.work, "task-b"), "the waiting message is answered in its turn")


if __name__ == "__main__":
    unittest.main()
