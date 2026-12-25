#!/usr/bin/env python3
"""A message of the agent's own (a brief, a reminder) is sent again only when it surely never arrived. The server
keeps the keys of messages in memory, so one that may have arrived is sent once and the owner is told once; they are
also told of one that was refused, and of a file below it that did not go out."""
from __future__ import annotations

import contextlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.hermetic_gateway import isolate_then_import  # noqa: E402

gb, _READS = isolate_then_import(env={"REMOTE_PROACTIVE_ROOM": ""})
from _helpers import proactive_lane as pl  # noqa: E402
from ag2_sparrow import outbox  # noqa: E402

provider = sys.modules["ag2_sparrow.delivery_core.provider_ag2space"]
ISO = pl.scratch("gw-own-message-")
NAME, BODY = "proactive-1.txt", "Good morning, here is your brief."


def http(code):
    return urllib.error.HTTPError("https://gw.example/relay/v1/room", code, "err", {}, None)


class Stopped(BaseException):
    """The process dies here."""


class OwnMessage(unittest.TestCase):
    def setUp(self):
        self.now, self.room, self.keys, self.answers = 1_800_000_000.0, [], {}, []
        self.lane = pl.Lane(gb, ISO, self.homeserver)
        lost = Path(tempfile.mkdtemp(dir=ISO)) / "lost.json"
        self.owner, self.rooms = pl.owner_of(pl.AGENT), {}
        self.forgets = True
        for p in (mock.patch.object(gb, "LOST_REPLIES_FILE", lost),
                  mock.patch.object(gb, "_empty_is_lost", lambda: True),
                  mock.patch("time.time", lambda: self.now),
                  mock.patch.object(gb, "_verified_connection", lambda: (pl.AGENT, self.owner))):
            p.start()
            self.addCleanup(p.stop)

    def homeserver(self, payload):
        """Posts a key once and answers a repeat with the first event id, until it restarts: the keys are in memory."""
        answer = self.answers.pop(0) if self.answers else "ok"
        if self.forgets:
            self.keys.clear()
        if answer in (429, 422) or answer == "lost before":
            raise http(answer) if answer != "lost before" else http(502)
        if payload["dedupe_key"] not in self.keys:
            self.keys[payload["dedupe_key"]] = f"${len(self.room)}"
            self.room.append(payload["body"])
        if answer == "died":
            raise Stopped
        if answer == "lost after":
            raise urllib.error.URLError(TimeoutError("timed out"))
        return {"ok": True} if answer == "no id" else {"ok": True, "event_id": self.keys[payload["dedupe_key"]]}

    def write(self, body=BODY):
        path = self.lane.write(NAME, body + "\n")
        gb.os.utime(path, (self.now, self.now))

    def drain(self, seconds, step=5):
        self.lane.backend().clock = lambda: self.now
        for _ in range(int(seconds / step)):
            self.lane.drain()
            self.now += step

    def restart(self):
        for claim in self.lane.results.glob("proactive-*.sending.*"):
            claim.rename(self.lane.results / (claim.name.split(".sending.")[0] + ".txt"))
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        for claim in (self.lane.results / ".outbox-ag2space-proactive").rglob("*.claim"):
            claim.write_text(json.dumps({**json.loads(claim.read_text()), "pid": dead.pid, "start_usec": None}))
        self.lane.restart()

    def told(self):
        """The notice as the owner reads it, or None."""
        gb.GATEWAY_STATUS_FILE.parent.mkdir(parents=True, exist_ok=True)
        gb.GATEWAY_STATUS_FILE.write_text(json.dumps({"last_ok_ts": self.now + 1}))
        with mock.patch.object(gb, "RESULTS_DIR", self.lane.results), \
                mock.patch.object(gb, "_room_seen", lambda room, _t: (frozenset(self.rooms.get(room, ())), "", True)), \
                mock.patch.object(gb, "resolve_destination", lambda *_a, **_k: pl.OWNER_DM):
            gb._tell_lost_replies()
            for path in self.lane.results.glob("proactive-owner-notice-lost-replies-*.txt"):
                bare = path.read_text().split("\n", 1)[1].strip()
                self.assertNotIn("matrix.to", bare, "a room is linked before it was looked at")
                note = gb._lost_notice_at_send(path.stem, bare)
                for text in (bare, note, gb.LOST_REPLIES_FILE.read_text()):
                    self.assertFalse(BODY in text or "plan.pdf" in text, f"quoted: {text}")
                return note
        return None

    def item(self):
        (item,) = self.lane.items()
        return item

    def test_a_message_that_may_have_arrived_is_sent_once_and_told_once(self):
        for answer, copies in (("lost before", 0), ("lost after", 1), ("no id", 1)):
            with self.subTest(answer):
                self.setUp()
                self.answers = [answer]
                self.write()
                self.drain(300)
                self.restart()
                self.drain(3 * 3600, 60)
                self.assertEqual((len(self.room), len(self.lane.posts)), (copies, 1))
                self.assertEqual((self.item()["reason"], self.lane.where("proactive-1")), ("outcome-unknown", "undelivered"))
                self.assertRegex(self.told(), r"\AI couldn't confirm that one of my messages, written .*, arrived\.\n\n"
                                              r"If you don't see it, ask me for it again\.\Z")
                self.drain(600)
                self.assertIsNone(self.told())
                self.assertEqual([e["state"] for e in gb._load_lost_replies().values()], ["told"])
                self.assertEqual(len(self.lane.posts), 2, "something was said about the notice")

    def test_the_notice_itself_is_sent_once_when_it_stays_unclear(self):
        self.answers = ["lost after"] * 9
        self.write()
        self.drain(60)
        self.assertIsNotNone(self.told())
        self.drain(3 * 3600, 60)
        self.assertIsNone(self.told())
        self.assertEqual((len(self.lane.posts), len(self.room)), (2, 2))
        self.assertEqual([e["state"] for e in gb._load_lost_replies().values()], ["unknown"])

    def test_a_clear_refusal_is_tried_again_and_arrives_once(self):
        self.answers = [429] * 5
        self.write()
        self.drain(600)
        self.assertEqual((self.room, self.lane.where("proactive-1")), ([BODY], "archived"))
        self.assertIsNone(self.told())

    def test_an_unclear_answer_after_refusals_ends_it(self):
        self.answers = [429, 429, "lost after"]
        self.write()
        self.drain(3600, 30)
        self.assertEqual((len(self.room), len(self.lane.posts), self.item()["reason"]), (1, 3, "outcome-unknown"))
        self.assertIn("I couldn't confirm that", self.told())

    def test_a_message_that_surely_never_arrived_is_said_so(self):
        for answers in ([422], [429] * 9999):
            with self.subTest(answers=answers[0]):
                self.setUp()
                self.answers = answers
                self.write()
                self.drain(26 * 3600, 60)
                self.assertEqual(self.lane.where("proactive-1"), "undelivered")
                self.assertRegex(self.told(), r"I couldn't get one of my messages, .*, through to the server, so it "
                                              r"probably never arrived\.\n\nI still have the text")

    def test_hours_without_a_network_leave_a_refusal_its_tries(self):
        down = [True]
        self.lane.respond = lambda _p: (_ for _ in ()).throw(
            urllib.error.URLError(ConnectionRefusedError(61, "refused")) if down[0] else http(401))
        self.write()
        self.drain(3 * 3600, 60)
        down[0], before = False, len(self.lane.posts)
        for _ in range(40):
            with contextlib.suppress(urllib.error.HTTPError):
                self.drain(900, 900)
        self.assertEqual(len(self.lane.posts) - before, provider.SIGN_IN_REFUSAL_ATTEMPTS)
        self.assertEqual(self.item()["reason"], "permanent-refusal")

    def test_a_room_is_linked_only_for_an_owner_shown_to_be_in_it_and_nothing_is_quoted(self):
        room = "!Elsewhere:ag2.space"
        for members, linked in (((pl.AGENT, pl.owner_of(pl.AGENT)), True), ((pl.AGENT, "@guest:ag2.space"), False), ((), False)):
            with self.subTest(members=members):
                self.setUp()
                self.rooms = {room: members}
                self.answers = ["lost after"] * 999
                with mock.patch.object(gb, "_guard_proactive_for_room", lambda _n, _t, body, _r: (body, False)):
                    self.write(f"[channel: {room}]\n{BODY}")
                    self.drain(1500)
                note = self.told()
                self.assertEqual((f"It was for this room: https://matrix.to/#/{room}?via=" in note, "ask me" in note),
                                 (linked, False))
                self.assertIn("I couldn't confirm that", note)

    def test_a_file_for_a_room_the_owner_is_not_in_is_only_counted(self):
        room = "!Elsewhere:ag2.space"
        self.rooms = {room: (pl.AGENT,)}
        for reason, words in (("HTTP 502", "I couldn't confirm that a file for one of my messages, written "),
                              ("HTTP 413", "I couldn't send a file for one of my messages, written ")):
            with self.subTest(reason), mock.patch.object(gb, "_upload_attachment", lambda *_a: (False, reason)), \
                    mock.patch.object(gb, "_guard_proactive_for_room", lambda _n, _t, body, _r: (body, False)):
                self.setUp()
                self.write(f"[channel: {room}]\n{BODY}\n[file: /tmp/plan.pdf]")
                self.drain(30)
                note = self.told()
                self.assertTrue(note.startswith(words), note)
                self.assertFalse("plan.pdf" in note or "ask me" in note.lower(), note)

    def test_the_notice_is_for_the_owner_the_message_was_queued_for(self):
        self.answers = ["lost after"] * 999
        self.write()
        self.drain(60)
        self.owner = "@next-owner:ag2.space"
        self.drain(1500)
        self.assertIsNone(self.told())
        self.owner = pl.owner_of(pl.AGENT)
        self.assertIn("one of my messages", self.told())

    def test_what_is_lost_and_what_is_unclear_are_told_apart(self):
        entry = {"gave_up_at": self.now, "agent": pl.AGENT, "owner": self.owner, "room_id": pl.OWNER_DM, "written": None}
        own = {**entry, "own": True, "files": 0}
        gb._change_lost_replies({"a": {**entry, "room": ""}, "b": {**own, "sure": True},
                                 "c": {**own, "sure": False}, "d": {**own, "sure": False, "files": 2}})
        lost, unclear = self.told().split("I couldn't confirm that these arrived:")
        self.assertIn("- One of my answers\n- One of my messages\n\nI still have the texts", lost)
        self.assertIn("- One of my messages\n- 2 files for one of my messages", unclear)

    def test_a_note_that_cannot_be_kept_leaves_the_file_waiting_and_unsent(self):
        self.answers = ["lost after"] * 999
        self.write()
        with mock.patch.object(gb, "_change_lost_replies", return_value=False):
            self.drain(1500)
        self.assertEqual(self.lane.where("proactive-1"), "pending")
        sent = len(self.lane.posts)
        self.drain(60)
        self.assertEqual((self.lane.where("proactive-1"), len(self.lane.posts)), ("undelivered", sent))
        self.assertIn("one of my messages", self.told())

    def test_a_stop_in_the_middle_of_the_send(self):
        for down in (400, 3000):
            with self.subTest(down=down):
                self.setUp()
                self.answers = ["died"]
                self.write()
                with self.assertRaises(Stopped):
                    self.drain(5)
                self.now += down
                self.restart()
                self.drain(120)
                self.assertEqual((self.room, len(self.lane.posts), self.lane.where("proactive-1")), ([BODY], 1, "undelivered"))
                self.assertIn("I couldn't confirm that", self.told())

    def test_a_computer_without_a_network_for_hours(self):
        self.lane.respond = lambda _p: (_ for _ in ()).throw(urllib.error.URLError(ConnectionRefusedError(61, "refused")))
        self.write()
        self.drain(3 * 3600, 60)
        self.assertEqual(self.lane.where("proactive-1"), "pending")
        self.lane.respond = self.homeserver
        self.drain(1200, 30)
        self.assertEqual(len(self.room), 1)
        self.assertRegex(self.room[0], r"\A\(written (at|on) .+\)\n\n" + BODY)

    def test_a_file_that_did_not_go_out_is_named(self):
        for reason, words in (("HTTP 502", r"I couldn't confirm that a file for one of my messages, written .*, arrived\."),
                              ("HTTP 413", r"I couldn't send a file for one of my messages, written ")):
            with self.subTest(reason), mock.patch.object(gb, "_upload_attachment", lambda *_a: (False, reason)):
                self.setUp()
                self.write(f"{BODY}\n[file: /tmp/plan.pdf]")
                self.drain(30)
                self.assertEqual(self.room, [BODY])
                note = self.told()
                self.assertRegex(note, words)
                self.assertRegex(note, r"It was for this message: https://matrix\.to/#/!OwnerDmRoomXyZ:ag2\.space/\$0")

    def test_a_stop_between_the_text_and_its_file(self):
        def stop(*_a, **_k):
            raise Stopped
        real = outbox.record_delivered
        with mock.patch.object(outbox, "record_delivered", stop):
            self.write(f"{BODY}\n[file: /tmp/plan.pdf]")
            with self.assertRaises(Stopped):
                self.drain(5)
        self.assertIs(outbox.record_delivered, real)
        self.now += 400
        self.restart()
        self.drain(30)
        self.assertEqual((self.room, self.lane.where("proactive-1")), ([BODY], "archived"))
        self.assertIn("a file for one of my messages", self.told())

    def test_a_claimed_file_whose_age_cannot_be_read_is_sent_without_a_note(self):
        self.write()
        real = Path.stat

        def stat(path, **kw):
            if ".sending." in path.name:
                raise OSError("gone")
            return real(path, **kw)
        self.now += 7200
        with mock.patch.object(gb, "read_ready_result", lambda _p: BODY), mock.patch.object(Path, "stat", stat):
            self.drain(5)
        self.assertEqual(self.room, [BODY])

    def test_the_core_module_counts_refusals_the_same_way(self):
        spec = importlib.util.spec_from_file_location("core_outbox", Path(gb.__file__).parents[3] / "src" / "outbox.py")
        core = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, {"core_outbox": core}), \
                mock.patch.object(sys, "path", [str(Path(spec.origin).parent), *sys.path]):
            spec.loader.exec_module(core)
        for module in (core, outbox):
            root = Path(tempfile.mkdtemp(dir=ISO))
            module._write_item(root, "i", {"item_id": "i", "status": "READY"})
            self.assertEqual((module.note_refusal(root, "i"), module.note_refusal(root, "i")), (1, 2))
            module.park_item(root, "i", "permanent-refusal")
            self.assertTrue(module.requeue_item_with_epoch(root, "i", reset_attempts=True))
            self.assertNotIn("refusals", module.read_item(root, "i"))


if __name__ == "__main__":
    unittest.main()
