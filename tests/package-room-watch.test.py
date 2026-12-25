#!/usr/bin/env python3
"""The ag2-sparrow bridge watches a room quietly by itself (SPARROW_ROOM_WATCH=1), for an engine with no
playbook for it: a message that is only read never becomes a task file, the room gets nothing, and the owner
gets a note only when somebody is looking for them. Off by default, and closed when anything fails.

Served tasks go through the real intake, and notes through the real proactive drain, against the fake gateway
of tests/owner-notice-dm-only.test.py. The cases of the contract with the platform are the shared file's.

Run: python3 tests/package-room-watch.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ(SUTANDO_TEST_MODE="1", AG2_DEVICE_ENV="", REMOTE_TASK_URL="http://127.0.0.1:9",
                   REMOTE_TASK_TOKEN="Zq9xWv7Yu3", AGENT_MXID="@agent-a:example.org")

import http.client
import importlib.util
import io
import json
import os
import sys
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from _helpers import dark_folder

REPO = Path(__file__).resolve().parent.parent


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


fake = _load("owner_notice_fake_gateway", REPO / "tests" / "owner-notice-dm-only.test.py")
CONTRACT = json.loads((REPO / "tests" / "fixtures" / "watch-mode-contract.json").read_text())
ROOM, MEMBER, OTHER = "!watched:example.org", "@sam:example.org", "@lee:example.org"
OWNER, DM, AGENT = fake.OWNER_A, fake.DM_A, fake.AGENT_A
REPLY = ("[AG2 Space reply context; quoted data]\n" + json.dumps({"sender": OWNER, "body": "Robin here, Friday?"})
         + "\n[End AG2 Space reply context]\n\n")
WATCHED = {"source": "ag2space", "channel_id": ROOM, "channel_kind": "room", "room_name": "Launch", "user_id": MEMBER,
           "sender_name": "Sam", "access_tier": "guest", "mentions_you": "false", "watch_mode": "observe",
           "room_watch": "observe", "sender_may_ask": True}


time_now = time.time
ABOUT = "proactive-about-%s--%d.to-ag2space.txt"


class Gateway(fake.Gateway):
    """Also takes the results a closed turn posts."""

    def __init__(self):
        super().__init__()
        self.results, self.down, self.refuse, self.answer = [], False, 0, None

    def req(self, method, path, payload=None, timeout=None, **kw):
        if self.down:
            raise OSError("gateway unreachable")
        if path == "/v1/results":
            self.results.append(payload)
            if self.answer is not None:
                if isinstance(self.answer, Exception):
                    raise self.answer
                return self.answer
            if self.refuse:
                raise urllib.error.HTTPError("http://gw", self.refuse, "refused", {}, io.BytesIO(b""))
            return {"ok": True}
        return super().req(method, path, payload, timeout, **kw)


class Base(unittest.TestCase):
    on = True

    def setUp(self):
        self.gw, self.n, self.now = Gateway(), 0, 1_000_000.0
        self.ws, self.m = fake.connection(self.gw, AGENT)
        self.start(self.m)

    def start(self, m):
        m.OBSERVE_PLAYBOOK_INSTALLED, m.ROOM_WATCH, m.TASK_INTAKE_GATE = None, self.on, None
        self.wake = mock.patch.object(m, "ON_TASK_CMD", "").start()
        self.addCleanup(mock.patch.stopall)
        mock.patch.dict(m.os.environ, {"SPARROW_OWNER_NAMES": "Robin Vale, 张伟, Will"}).start()
        mock.patch.object(m.time, "time", lambda: self.now).start()

    def owned_by(self, owner, dm):
        """The bridge finds the agent's owner to be this one now. A message arriving from now on is served with them."""
        self.m._ROUTING.update(owner_dm=dm, checked_owner=owner)
        self.registered(owner, dm)
        self.m._HITL_OWNER.update(mxid="", at=0.0, bad_at=None)
        self.theirs = owner

    def registered(self, owner, dm):
        """The server's own word on who the owner is, read again for every send to them."""
        self.gw.rows[AGENT] = {"owner": owner, "owner_dm_room": dm}
        self.gw.members[dm] = [AGENT, owner]

    theirs = OWNER

    def stamp(self, ago=0):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.now - ago))

    def serve(self, words="hello all", **kw):
        """One served message through the real intake: what became of it."""
        self.n += 1
        self.now += 1       # the server's times are in whole seconds
        written = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.now))
        task = {**WATCHED, "timestamp": written, "watched_for": self.theirs, "id": f"task-w{self.n}", "task": words, "source_message_id": f"$m{self.n}", **kw}
        task = {k: v for k, v in task.items() if v is not None}
        fates: dict = {}
        self.m._take_served_task(task, set(), [], fates)
        return next(iter(fates.values()), "queued")

    def task_files(self):
        return sorted(p.name for p in self.m.TASKS_DIR.glob("*.txt"))

    def notes(self, after=0.0):
        """The notes the owner has once the bridge has made its rounds, `after` seconds later."""
        self.now += after
        for _ in range(3):
            self.m._ROOM_WATCH_NEXT["at"] = 0.0
            self.m._send_watch_notes()
            self.m._post_proactive()
        self.assertEqual(set(self.gw.rooms()) - {DM}, set(), "nothing is ever posted in the room")
        return [p["body"] for p in self.gw.posts]


class Watching(Base):
    def test_a_watched_message_is_closed_silently_and_wakes_nobody(self):
        with mock.patch.object(self.m, "_write_task", side_effect=AssertionError("a task file")):
            for words in ["morning all", "deploy finished, all green"] * 250:
                self.assertEqual(self.serve(words), "consumed")
        self.assertEqual((self.task_files(), len(self.gw.results)), ([], 500))
        self.assertEqual({r["body"] for r in self.gw.results}, {"[no-send]"})
        self.assertEqual(self.notes(after=1000), [])

    def test_somebody_looking_for_the_owner_is_a_note_with_its_link(self):
        self.serve("could someone ask Robin whether Friday works?")
        self.assertEqual(self.notes(after=60), [], "it may still be answered there")
        note, = self.notes(after=61)
        self.assertEqual(note.splitlines()[0], "Sam is looking for you in Launch")
        self.assertIn("- Sam: “could someone ask Robin whether Friday works?” https://matrix.to/#/!watched:example.org/$m1", note)
        self.assertEqual(len(self.notes(after=5000)), 1, "once")
        state = json.loads((self.m._STATE / "room-observe.json").read_text())[ROOM]
        self.assertEqual((list(state["reported"]), "claim" in state), (["$m1"], False), "over, on the receipt")

    def test_what_counts(self):
        for words, kw, told in (
                ("is Robin joining?", {}, True), ("ask robin", {}, True), ("Vale is a river", {}, False),
                ("the robinfoo build is red", {}, False), ("thanks all", {}, False),
                ("look at this", {"mentions": OWNER}, True), ("look at this", {"mentions": [{"id": OWNER}]}, True),
                ("which one?", {"replied_to": OWNER}, True), ("fine", {"replied_to": OWNER}, False),
                ("Robin, the shard is done", {"user_id": "@bot.agent:example.org"}, False),
                ("please decide", {"user_id": "@bot.agent:example.org", "mentions": OWNER}, True),
                ("I, Robin, will do it", {"user_id": OWNER}, False),
                ("ask Robin", {"source_message_id": None}, False),
                (REPLY + "thanks!", {"replied_to": OWNER}, False), (REPLY + "可以吗？", {"replied_to": OWNER}, True),
                ("请张伟看一下", {}, True), ("张伟在吗", {}, True), ("今天开会吗", {}, False),
                ("hi\nWill, can you look?", {}, True), ("ask Will", {}, True), ("I will send it later", {}, False)):
            with self.subTest(words=words, kw=kw):
                room = f"!r{self.n}:example.org"
                self.assertEqual(self.serve(words, channel_id=room, **kw), "consumed")
                path = self.m._STATE / "room-observe.json"
                entry = json.loads(path.read_text()).get(room, {}) if path.exists() else {}
                self.assertEqual(bool(entry.get("pending")), told)

    def test_an_answered_question_is_dropped(self):
        self.serve("ask Robin about lunch")
        self.serve("noon is fine", user_id=OTHER, reply_to_event="$m1")
        self.serve("ask Robin about the venue")
        self.serve("any news?", reply_to_event="$m3")       # its own sender's nudge answers nothing
        note, = self.notes(after=200)
        self.assertIn("venue", note)
        self.assertNotIn("lunch", note)
        self.serve("ask Robin about tea")
        self.serve("I'm here, tea it is", user_id=OWNER, access_tier="owner", watch_mode=None)
        self.assertEqual(len(self.notes(after=5000)), 1, "the owner wrote there")

    def owner_says(self, words, **kw):
        self.serve(words, **{"user_id": OWNER, "access_tier": "owner", "watch_mode": None, **kw})

    def test_an_owner_message_answers_only_what_was_written_before_it(self):
        old = dict(source_message_id="$a-old", id="task-old", timestamp=self.stamp())
        self.owner_says("morning", **old)
        for n in range(520):        # however much the owner writes in between
            self.owner_says("more", source_message_id=f"$z{n:04}")
        self.serve("ask Robin about lunch")
        for again in (old, {**old, "id": "task-other"}, {"replaces_event_id": "$a-old"}, {"timestamp": None}, {"timestamp": "soon"},
                      {"timestamp": self.stamp()}):
            self.owner_says("morning", **again)     # delivered again, an edit, no usable time, the very same second
        self.assertIn("lunch", self.notes(after=200)[0])
        self.serve("ask Robin about tea")
        self.owner_says("yes to tea")
        self.serve("ask Robin about the venue", timestamp=None, source_message_id="$no-time")
        self.owner_says("later")
        first, second = self.notes(after=5000)
        self.assertNotIn("tea", first + second, "answered")
        self.assertIn("venue", second, "its place in the order is not known, so it stays")

    def test_a_reply_by_the_owner_answers_whatever_the_clocks_say(self):
        self.serve("ask Robin about lunch")
        self.owner_says("noon", reply_to_event="$m1", timestamp=self.stamp())
        self.assertEqual(self.notes(after=5000), [])

    def test_an_answered_question_delivered_again_stays_answered(self):
        for n, answer in enumerate((dict(user_id=OTHER, reply_to_event="$q0"), dict(user_id=OWNER, access_tier="owner", watch_mode=None))):
            q = dict(source_message_id=f"$q{n}", id=f"task-q{n}")
            self.serve("ask Robin about lunch", **q)
            self.serve("noon", **answer)
            self.serve("ask Robin about lunch", **q)
        self.assertEqual(self.notes(after=5000), [])

    def test_only_the_owner_or_a_reply_to_the_question_itself_is_an_answer(self):
        self.serve("ask Robin about lunch")                 # $m1
        for talk in (dict(thread_root="$m1"), dict(reply_to_event="$other"), dict(thread_root="$m1", reply_to_event="$x"), {},
                     dict(user_id="@bot.agent:example.org")):
            self.serve("noon is fine", **{"user_id": OTHER, **talk})
        self.assertIn("lunch", self.notes(after=200)[0])

    def test_a_message_read_for_one_owner_is_never_told_to_the_next(self):
        q = dict(source_message_id="$q", id="task-q", timestamp=self.stamp(), watched_for=OWNER)
        with mock.patch.object(self.m, "refresh_routing"):
            self.serve("ask Robin about the secret plan", **q)
            self.owned_by("@kim:example.org", "!kimdm:example.org")
            self.serve("ask Robin about the secret plan", **q)          # served again, to the next owner's agent
            self.m._send_watch_notes()
            self.serve("ask Robin about lunch", source_message_id="$k", id="task-k")
            entry = json.loads((self.m._STATE / "room-observe.json").read_text())[ROOM]
            self.assertEqual([(i["event"], i["owner"]) for i in entry["pending"]], [("$k", "@kim:example.org")], "a new one is Kim's")
            self.owned_by(OWNER, DM)
            self.assertEqual(self.notes(after=5000), [], "Kim's is not Robin's, and Robin's went with the change")

    def test_an_owner_who_changes_while_the_message_is_read_gets_nothing(self):
        real = self.m.room_watcher.room_observe.bind

        def late(*a):
            self.owned_by("@kim:example.org", "!kimdm:example.org")
            return real(*a)
        with mock.patch.object(self.m.room_watcher.room_observe, "bind", side_effect=late):
            self.assertEqual(self.serve("ask Robin"), "consumed")
        self.assertFalse((self.m._STATE / "room-observe.json").exists())

    def test_a_note_never_goes_to_the_next_owner(self):
        self.serve("ask Robin about the secret plan")
        self.m._ROUTING.update(owner_dm="!kimdm:example.org", checked_owner="@kim:example.org")
        with mock.patch.object(self.m, "refresh_routing"):
            for _ in range(3):
                self.now += 5000
                self.m._ROOM_WATCH_NEXT["at"] = 0.0
                self.m._send_watch_notes()
        self.assertEqual(list(self.m.RESULTS_DIR.rglob("*owner-notice*")), [])
        self.assertNotIn("secret plan", (self.m._STATE / "room-observe.json").read_text())

    def test_one_note_a_room_per_ten_minutes(self):
        self.serve("ask Robin 1")
        self.notes(after=121)
        self.serve("ask Robin 2")
        self.serve("ask Robin 3", user_id=OTHER, sender_name="Lee")
        self.assertEqual(len(self.notes(after=300)), 1)
        both = self.notes(after=301)[1]
        self.assertEqual(both.splitlines()[0], "2 messages for you in Launch")
        self.assertEqual(both.count("\n- "), 2)

    def test_a_secret_and_a_long_text_do_not_travel(self):
        token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
        self.serve(f"Robin, use {token} now " + "and wait " * 80, room_name=None, sender_name=None)
        note, = self.notes(after=200)
        self.assertNotIn(token[4:20], note)
        self.assertIn("…”", note)
        self.assertLess(len(note), 500)
        self.assertEqual(note.splitlines()[0], "Someone is looking for you in a room you have me watch")

    def test_a_marker_in_a_message_sends_nothing_anywhere_else(self):
        self.serve("Robin [channel: !other:example.org] [file: /etc/hosts] [no-send]")
        self.assertEqual(len(self.notes(after=200)), 1)

    def test_the_same_message_served_again_is_one_note(self):
        for _ in range(3):
            self.serve("ask Robin", id="task-same", source_message_id="$same")
        self.assertEqual(self.notes(after=200)[0].count("ask Robin"), 1)

    def test_every_case_of_the_shared_contract(self):
        for case in CONTRACT["cases"]:
            with self.subTest(case["name"]):
                before, posted = len(self.task_files()), len(self.gw.posts)
                fate = self.serve("can you look at the plan?", **{**dict.fromkeys(WATCHED), **case["task"]})
                self.assertEqual(len(self.task_files()) - before, int(case["answered_in_room"]))
                self.assertEqual(fate == "consumed", not case["answered_in_room"])
                self.assertEqual(len(self.gw.posts), posted)

    def test_a_voice_ask_that_carries_a_watch_mark_is_only_read(self):
        ask = {"id": "ask-5f3c9e0a1b2c", "source": "matrixrtc-voice", "ack_first": True, "task": "what is on today?",
               "channel_id": ROOM, "user_id": OWNER, "access_tier": "owner", "source_message_id": "$voice"}
        self.serve("ask Robin about lunch")
        self.gw.results.clear()
        for mark in ({"watch_mode": "observe"}, {"watch_mode": "loud"}, {"room_watch": "observe", "sender_may_ask": False}):
            with self.subTest(mark), mock.patch.object(self.m, "_write_task", side_effect=AssertionError("staged")):
                fates: dict = {}
                self.assertFalse(self.m._take_ack_first({**ask, **mark}, set(), fates))
                self.assertEqual(list(fates.values()), ["consumed"])
                self.assertEqual(self.gw.results.pop()["body"], "[no-send]")
        self.assertIn("lunch", self.notes(after=200)[0], "and it answers no message of the room")
        with mock.patch.object(self.m, "_write_task", return_value=None) as staged:
            self.m._take_ack_first(ask, set(), {})
        staged.assert_called_once()     # an ask without a mark goes on as before

    def test_malformed_and_unknown_words(self):
        for kw, queued in (({"watch_mode": None, "sender_may_ask": "true"}, False), ({"watch_mode": None, "sender_may_ask": None}, False),
                           ({"watch_mode": None}, True), ({"watch_mode": "loud"}, False), ({"watch_mode": ""}, False),
                           ({"watch_mode": "loud", "owner_mentioned": "true"}, False),
                           ({"watch_mode": None, "room_watch": "loud", "sender_may_ask": False}, True),
                           ({"channel_kind": "dm"}, True)):
            with self.subTest(kw):
                before = len(self.task_files())
                self.serve("ask Robin", **{"mentions_you": "true", "channel_id": "!odd:example.org", **kw})
                self.assertEqual(len(self.task_files()) - before, int(queued))
        entry = json.loads((self.m._STATE / "room-observe.json").read_text())["!odd:example.org"]
        self.assertEqual(len(entry["pending"]), 2, "an unknown watch_mode is told to nobody")


class Failing(Base):
    def test_what_cannot_be_kept_is_left_unserved_and_never_queued(self):
        (self.m._STATE / "room-observe.json").write_text("{")
        self.assertEqual(self.serve("ask Robin"), "dropped")
        self.assertEqual((self.task_files(), self.gw.results), ([], []), "no task, no closed turn: it is served again")
        self.assertEqual(self.serve("hi", watch_mode=None, mentions_you="true"), "queued", "an ask is not held up")

    def saved(self):
        return len(list(self.m._WITHHELD_CONTROL_DIR.glob("*.json")))

    def test_each_message_posts_its_own_result_and_a_gateway_that_fails_is_asked_once_a_beat(self):
        self.gw.refuse = 500
        for _ in range(20):
            self.serve("hello")
        self.assertEqual((len(self.gw.results), self.saved()), (20, 20))
        self.m._retry_review_control_results()
        self.assertEqual((len(self.gw.results), self.saved()), (21, 20), "it takes nothing now: the rest wait")
        self.gw.refuse = 0
        self.m._retry_review_control_results()
        self.assertEqual(self.saved(), 0)

    def test_a_result_whose_answer_did_not_arrive_whole_is_kept_and_holds_back_no_other(self):
        """An empty 200 is a lost answer where the server always answers with an object; elsewhere it is a yes."""
        lost = mock.patch.object(self.m, "_empty_is_lost", return_value=True)
        cut = (http.client.IncompleteRead(b"{"), ValueError("not JSON"))
        for n, answer in enumerate(({}, *cut), 1):
            with self.subTest(repr(answer)), lost:
                self.gw.answer = answer
                self.assertEqual(self.serve("hello"), "consumed")
                self.assertEqual(self.saved(), n)
                before = len(self.gw.results)
                self.m._retry_review_control_results()
                self.assertEqual((len(self.gw.results) - before, self.saved()), (n, n), "each is asked for again")
        self.gw.answer = None
        self.m._retry_review_control_results()
        self.assertEqual(self.saved(), 0, "taken, once the answer arrives")
        self.gw.answer = {}
        with mock.patch.object(self.m, "_empty_is_lost", return_value=False):
            self.serve("hello")
        self.assertEqual(self.saved(), 0, "another relay may accept with an empty 200")

    def test_a_result_for_a_task_the_gateway_does_not_know_is_deleted(self):
        for code, kept in ((404, 0), (410, 0), (400, 1)):
            with self.subTest(code):
                self.gw.refuse = code
                self.serve("hello")
                self.m._retry_review_control_results()
                self.assertEqual(self.saved(), kept)
        self.gw.refuse, self.gw.down = 0, True
        self.serve("hello")
        self.assertEqual(self.saved(), 2, "a gateway that cannot be reached: kept")

    def test_without_a_checked_owner_dm_it_is_not_announced_and_nothing_leaks(self):
        self.assertIn(CONTRACT["observe_capability"], self.m._declared_contracts())
        self.m._ROUTING.update(owner_dm="", checked_owner="")
        self.assertNotIn(CONTRACT["observe_capability"], self.m._declared_contracts())
        q = dict(source_message_id="$q", id="task-q", timestamp=self.stamp(), watched_for=OWNER)
        self.assertEqual((self.serve("ask Robin", **q), self.task_files()), ("consumed", []))
        self.owned_by("@kim:example.org", DM)
        self.assertEqual(self.serve("ask Robin", **q), "consumed")
        self.m._send_watch_notes()
        self.assertFalse((self.m._STATE / "room-observe.json").exists(), "served again to a new owner: never theirs")

    def test_only_a_message_the_server_wrote_the_owner_of_now_on_is_told(self):
        """Whatever this computer's clock says: three minutes behind the server's, or set back a year."""
        kim = "@kim:example.org"
        for shift in (0, -180, -86_400 * 365):
            with self.subTest(clock=shift):
                self.now = 2_000_000_000.0
                old = dict(source_message_id=f"$old{shift}", id=f"task-old{shift}", timestamp=self.stamp())
                new = dict(source_message_id=f"$new{shift}", id=f"task-new{shift}", timestamp=self.stamp(ago=-60))
                self.now += shift
                self.owned_by(kim, "!kimdm:example.org")
                for whose in (OWNER, None, "", "someone"):       # written just before the change, first served after it
                    self.assertEqual(self.serve("ask Robin", watched_for=whose, owner_mentioned="true", **old), "consumed")
                self.assertEqual(self.serve("ask Robin", watched_for=kim, **new), "consumed")
                entry = json.loads((self.m._STATE / "room-observe.json").read_text())[ROOM]
                self.assertEqual([i["event"] for i in entry["pending"]], [f"$new{shift}"])
                (self.m._STATE / "room-observe.json").unlink()

    def test_an_owner_dm_missed_at_connect_is_found_later(self):
        (self.m._STATE / "owner-routing.json").unlink()
        self.m._ROUTING.update(owner_dm="", checked_owner="", persisted="", persisted_owner="", next=0.0)
        self.assertNotIn(CONTRACT["observe_capability"], self.m._declared_contracts())
        self.m._send_watch_notes()
        self.assertIn(CONTRACT["observe_capability"], self.m._declared_contracts())

    def test_a_gateway_that_is_down_and_a_restart_lose_nothing_and_repeat_nothing(self):
        self.serve("ask Robin")
        self.gw.down = True
        self.assertEqual(self.notes(after=200), [])
        self.gw.down = False
        _, self.m = fake.connection(self.gw, AGENT, self.ws)        # a new process over the same state
        mock.patch.stopall()
        self.start(self.m)
        self.assertEqual(len(self.notes(after=400)), 1)
        self.assertEqual(len(self.notes(after=5000)), 1)

    def test_an_unreadable_queue_does_not_stop_the_outbound_round(self):
        (self.m._STATE / "room-observe.json").write_text("{")
        self.m._ROOM_WATCH_NEXT["at"] = 0.0
        with mock.patch.object(self.m, "_post_proactive") as posted:
            self.m._outbound_cycle(set(), {})
        posted.assert_called_once()

    def test_a_shared_room_is_never_the_owner_dm(self):
        self.serve("ask Robin")
        self.gw.members[DM].append(fake.GUEST)
        self.assertEqual(self.notes(after=200), [])


class HostResults(Base):
    """An engine with its own playbook that wrote prose about a message it only read: through the real drains, it
    reaches the owner the server wrote on the message, while they are the owner, and nobody else."""
    KIM = ("@kim:example.org", "!kimdm:example.org")
    SAID = "Sam wants a word about the secret plan"

    def setUp(self):
        super().setUp()
        self.m.ROOM_WATCH, self.m.OBSERVE_PLAYBOOK_INSTALLED = False, lambda: True
        mock.patch.object(self.m, "refresh_routing", lambda *a, **k: None).start()

    def answered(self, tid, whose, legacy=False, labels=False):
        """A task file as an older bridge may have left it, and the engine's prose for it."""
        self.assertTrue(self.m._write_task({**WATCHED, "id": tid, "task": "ask Robin", "source_message_id": f"${tid}",
                                            "timestamp": self.stamp(), "watched_for": whose}))
        path = self.m.TASKS_DIR / f"{tid}.txt"
        if legacy:
            path.write_text("".join(ln for ln in path.read_text().splitlines(True) if not ln.startswith("watched_for")))
        result = self.m.RESULTS_DIR / f"{tid}.txt"
        if labels:
            self.m.result_labels.write(result, {"title": "Read the secret plan", "outcome": self.SAID}, self.SAID)
        result.write_text(self.SAID)
        return result

    def sent(self):
        for _ in range(2):
            self.m._post_proactive()
        said = [(p["room_id"], p["body"]) for p in self.gw.posts if "secret plan" in json.dumps(p)]
        self.gw.posts.clear()
        return said

    def drain(self, tid, result):
        self.m._post_ready_results({tid})

    def orphan(self, tid, result):
        old = result.stat().st_mtime - 700
        os.utime(result, (old, old))
        with mock.patch.object(self.m, "_last_orphan_sweep", 0.0), mock.patch.object(self.m.time, "time", time_now):
            self.m._reconcile_orphan_results(set())

    def late(self, tid, result):
        self.m._quarantine_unsent(result, tid, tid)

    def test_each_way_out_asks_whose_it_is(self):
        cases = [("theirs", OWNER, False, OWNER, True), ("A to B", OWNER, False, self.KIM[0], False), ("no owner known", OWNER, False, "", False),
                 ("empty", "", False, OWNER, False), ("malformed", "Robin", False, OWNER, False), ("missing", OWNER, True, OWNER, False),
                 ("B's own", self.KIM[0], False, self.KIM[0], True)]
        for way in (self.drain, self.orphan, self.late):
            for n, (name, whose, legacy, now, told) in enumerate(cases):
                with self.subTest(way=way.__name__, case=name):
                    tid = f"task-{way.__name__}{n}"
                    result = self.answered(tid, whose, legacy, labels=way == self.drain)
                    self.owned_by(now, {OWNER: DM, self.KIM[0]: self.KIM[1]}.get(now, ""))
                    self.gw.results.clear()
                    way(tid, result)
                    self.assertEqual(self.sent(), [(DM if now == OWNER else self.KIM[1], self.SAID)] if told else [])
                    closed = [r for r in self.gw.results if r["id"] == tid]
                    self.assertEqual([r["body"] for r in closed], ["[no-send]"] if way != self.late else [])
                    self.assertEqual("secret plan" in json.dumps(closed), False, "its title and outcome go nowhere")

    def test_a_dm_that_waits_across_a_change_is_not_sent(self):
        self.drain("task-wait", self.answered("task-wait", OWNER))
        waiting, = self.m.RESULTS_DIR.glob("proactive-owner-notice-watched-*")
        self.owned_by(*self.KIM)
        self.assertEqual((self.sent(), waiting.exists()), ([], False))
        self.owned_by(OWNER, DM)
        self.assertEqual(self.sent(), [], "nor later")

    def restart(self):
        """A new process over the same state; the change of owner happened on the server."""
        _, self.m = fake.connection(self.gw, AGENT, self.ws)
        mock.patch.stopall()
        self.start(self.m)
        self.m.ROOM_WATCH, self.m.OBSERVE_PLAYBOOK_INSTALLED = False, lambda: True

    def test_a_change_of_owner_at_any_step_reaches_nobody_else(self):
        """Right after a step that asked, or resolved, or bound; what is left is tried again, and after a restart."""
        steps = ("_connection_for", "_queue_watched_dm", "resolve_destination", "_owner_private_binding", "_hitl_owner",
                 "_send_proactive", "_proactive_item_id", "_registry_owner")
        for n, step in enumerate(steps):
            for seen in (False, True):          # whether this bridge has read the change itself by then
                for again in ("retry", "restart"):
                    with self.subTest(after=step, seen=seen, again=again):
                        self.setUp()
                        tid, real, changed = f"task-race{n}", getattr(self.m, step), []
                        result = self.answered(tid, OWNER)

                        def then_change(*a, _real=real, **k):
                            if step == "_send_proactive" and not changed:      # the last word before the outbox
                                changed.append(1)
                                self.owned_by(*self.KIM) if seen else self.registered(*self.KIM)
                            out = _real(*a, **k)
                            if not changed:
                                changed.append(1)
                                self.owned_by(*self.KIM) if seen else self.registered(*self.KIM)
                            return out
                        with mock.patch.object(self.m, step, then_change):
                            self.drain(tid, result)
                            sent = self.sent()
                        self.assertTrue(changed, "the step was reached")
                        self.assertEqual(sent, [], "not even while it changes")
                        if again == "restart":
                            self.restart()
                        self.owned_by(*self.KIM)
                        self.now += 5000
                        self.assertEqual(self.sent(), [])
                        kept = [json.loads(p.read_text()) for p in self.m.RESULTS_DIR.rglob("*.json")]
                        for record in kept:
                            if json.loads(record.get("payload") or "{}").get("no_send"):
                                record.pop("made_for", None)    # whom to tell if it is lost; a close is never told
                        self.assertNotIn(self.KIM[0], json.dumps(kept))

    def test_the_binding_asks_whom_a_watched_message_was_for(self):
        self.drain("task-b", self.answered("task-b", OWNER))
        waiting, = self.m.RESULTS_DIR.glob("proactive-owner-notice-watched-*")
        self.assertEqual(self.m._owner_private_binding(waiting.name, DM), {"agent": AGENT, "owner": OWNER})
        mark = self.m.watched_tasks.mark_path(self.m._STATE, "task-b")
        for text in ('{"watched_for": "@kim:example.org"}', "{", '{"watched_for": 7}'):
            mark.write_text(text)
            self.assertIsNone(self.m._owner_private_binding(waiting.name, DM), text)
        mark.unlink()
        self.assertIsNone(self.m._owner_private_binding(waiting.name, DM), "no mark")

    def test_a_dm_that_was_tried_before_a_change_is_not_rebound(self):
        """The outbox holds it for A after a failed send; B is the owner when it is tried again."""
        self.drain("task-tried", self.answered("task-tried", OWNER))
        with mock.patch.object(self.m, "_post_room_message", side_effect=OSError("gateway unreachable")):
            self.assertEqual(self.sent(), [])
        self.restart()
        self.owned_by(*self.KIM)
        for _ in range(3):
            self.now += 5000
            self.assertEqual(self.sent(), [])

    def test_a_dm_goes_out_once_after_a_failed_send_and_a_restart_with_the_same_owner(self):
        self.drain("task-again", self.answered("task-again", OWNER))
        self.gw.registry_down = True
        self.assertEqual(self.sent(), [])
        self.gw.registry_down = False
        self.restart()
        self.now += 5000
        self.assertEqual(self.sent() + self.sent(), [(DM, self.SAID)])

    def test_a_task_whose_file_is_gone_or_unreadable_or_stripped_stays_a_watched_one(self):
        def gone(path):
            path.unlink()

        def unreadable(path):
            path.chmod(0)

        def stripped(path):
            path.write_text("id: x\nchannel_kind: room\naccess_tier: owner\ntask: hi\n")
        for n, hurt in enumerate((gone, unreadable, stripped)):
            with self.subTest(hurt.__name__):
                tid = f"task-hurt{n}"
                result = self.answered(tid, OWNER)
                hurt(self.m.TASKS_DIR / f"{tid}.txt")
                self.assertTrue(self.m._is_only_read(tid))
                self.gw.results.clear()
                self.drain(tid, result)
                self.assertEqual((self.sent(), [r["body"] for r in self.gw.results if r["id"] == tid]), ([], ["[no-send]"]))
                (self.m.RESULTS_DIR / (ABOUT % (tid, 1_700_000_000_500 + n))).write_text(f"[channel: {ROOM}]\n{self.SAID}")
                self.assertEqual(self.sent(), [])
                (self.m.TASKS_DIR / f"{tid}.txt").unlink(missing_ok=True)

    def mark(self, tid):
        return self.m.watched_tasks.mark_path(self.m._STATE, tid)

    def closed(self, tid, days=8):
        """A watched task answered with silence and archived, its mark last used so many days ago."""
        result = self.answered(tid, OWNER)
        result.write_text("[no-send]")
        self.drain(tid, result)
        self.assertIsNone(self.m.find_task_file(self.m.TASKS_DIR, tid), "archived")
        self.aged(tid, days)
        return self.m._archived_task_file(tid)

    def aged(self, tid, days=8):
        os.utime(self.mark(tid), (self.now - days * 86400,) * 2)

    def swept(self, tid):
        """Whether the bridge's own round removes the mark."""
        self.m._watched_marks_next = 0.0
        self.m._outbound_cycle(set(), {})
        return not self.mark(tid).exists()

    def test_a_mark_goes_once_its_archived_task_says_the_same(self):
        for days, gone in ((0, False), (6, False), (8, True)):
            with self.subTest(days=days):
                self.closed(f"task-old{days}", days)
                self.assertEqual(self.swept(f"task-old{days}"), gone)

    def test_the_mark_of_a_task_made_from_a_watched_one_goes_the_same_way(self):
        self.answered("task-above", OWNER)
        self.handed_on("task-above", "task-below")
        result = self.m.RESULTS_DIR / "task-below.txt"
        result.write_text("[no-send]\nthe answer for the one who asked")
        self.drain("task-below", result)
        self.aged("task-below")
        self.assertTrue(self.swept("task-below"))
        self.assertTrue(self.m._is_only_read("task-below"), "its archived file says so")

    def test_a_result_that_comes_after_the_archive_finds_its_mark(self):
        for n, (days, now, told) in enumerate(((1, OWNER, True), (8, OWNER, True), (1, self.KIM[0], False), (8, self.KIM[0], False))):
            with self.subTest(days=days, now=now):
                self.setUp()
                tid = f"task-later{n}"
                self.closed(tid, days)
                self.assertEqual(self.swept(tid), days == 8)
                self.assertTrue(self.m._is_only_read(tid), "by its mark or by its archived task")
                self.owned_by(*((OWNER, DM) if told else self.KIM))
                (self.m.RESULTS_DIR / f"{tid}.txt").write_text(self.SAID)
                self.m._quarantine_unsent(self.m.RESULTS_DIR / f"{tid}.txt", tid, tid)
                self.assertEqual(self.mark(tid).exists(), told or days == 1, "noted again for the message it queues")
                self.assertEqual(self.sent(), [(DM, self.SAID)] if told else [])

    def test_a_mark_goes_last_and_only_once_the_result_is_settled(self):
        """A task whose archive is there but whose answer never came keeps its mark: were its file lost too, only
        the mark would still say that the room was watched."""
        def file_away(tid):
            home = self.m.TASKS_DIR / "archive" / "2026-12"
            home.mkdir(parents=True, exist_ok=True)
            (self.m.TASKS_DIR / f"{tid}.txt").rename(home / f"{tid}.txt")
        for n, lost in enumerate((False, True)):
            tid = f"task-order{n}"
            result = self.answered(tid, OWNER)
            result.unlink()
            file_away(tid)
            self.aged(tid, 400)
            self.assertFalse(self.swept(tid), "archived, not answered")
            if lost:
                self.m._archived_task_file(tid).unlink()
                self.assertFalse(self.swept(tid), "and its file lost")
            self.gw.results.clear()
            result.write_text(self.SAID)
            self.drain(tid, result)
            self.assertEqual([r["body"] for r in self.gw.results if r["id"] == tid], ["[no-send]"], "nothing for the room")
            self.assertEqual(self.sent(), [] if lost else [(DM, self.SAID)])
            self.aged(tid)
            self.assertEqual(self.swept(tid), not lost, "settled: gone, unless its archived task is lost")
        # Even with mark and task file gone afterwards, a later answer to a settled one is not posted.
        self.m._archived_task_file("task-order0").unlink()
        result = self.m.RESULTS_DIR / "task-order0.txt"
        result.write_text("Another secret plan")
        self.gw.results.clear()
        for way in (self.drain, self.orphan):
            if result.exists():
                way("task-order0", result)
        self.assertEqual((self.sent(), self.gw.results), ([], []))

    def test_a_mark_stays_while_anything_of_its_task_may_still_be_sent(self):
        token = self.m.watched_tasks.token
        folder = self.m.RESULTS_DIR
        proactive, results = folder / ".outbox-ag2space-proactive/.items", folder / ".outbox/.items"
        for n, (place, name, text) in enumerate((
                (folder, "{tid}.txt", "late"), (folder, "{tid}.sending.1", "late"), (folder / self.m.disposal.PIN_DIRNAME, "{tid}.pin", "x"),
                (folder, "proactive-owner-notice-{token}-b0123456789abcdef.to-ag2space.sending", "x"),
                (folder, "proactive-about-{tid}--17.to-ag2space.txt", "x"), (folder / "undelivered", "{tid}-1.txt", "x"),
                (proactive, "proactive-owner-notice-{token}-b0.to-ag2space_1.2.json", '{"status": "QUEUED"}'),
                (proactive, "proactive-owner-notice-{token}-b0.to-ag2space_1.2.json", '{"status": "PARKED"}'),
                (results, "{tid}.0123.json", '{"status": "READY"}'), (results, "{tid}.0123.json", "{"))):
            with self.subTest(name=name, text=text):
                tid = f"task-stay{n}x"
                self.closed(tid)
                path = place / name.format(tid=tid, token=token(tid))
                path.parent.mkdir(parents=True, exist_ok=True)
                before = path.read_text() if path.exists() else None
                path.write_text(text)
                with mock.patch.object(self.m, "_post_ready_results"), mock.patch.object(self.m, "_post_proactive"):
                    self.assertFalse(self.swept(tid))
                    path.unlink()
                    if before is not None:
                        path.write_text(before)
                    self.assertTrue(self.swept(tid), "nothing left to send")

    def test_a_mark_stays_when_its_archived_task_does_not_say_the_same(self):
        def without(path, word):
            path.write_text("".join(ln for ln in path.read_text().splitlines(True) if not ln.startswith(word)))
        for n, hurt in enumerate((Path.unlink, lambda p: p.chmod(0), lambda p: without(p, "watched_for"),
                                  lambda p: without(p, ("watch_mode", "room_watch", "sender_may_ask")),
                                  lambda p: p.rename(self.m.TASKS_DIR / p.name),
                                  lambda p: self.mark(p.stem).write_text("{"),
                                  lambda p: self.mark(p.stem).write_text('{"watched_for": "@robin:example.org"}'))):
            with self.subTest(n):
                tid = f"task-hurt{n}"
                hurt(self.closed(tid))
                self.aged(tid)
                self.assertFalse(self.swept(tid))
        self.closed("task-flying")
        self.m._watched_marks_next = 0.0
        self.m._sweep_watched_marks({"task-flying"})
        self.assertTrue(self.mark("task-flying").exists(), "still in flight")
        with mock.patch.object(self.m.os, "listdir", side_effect=PermissionError("results")):
            self.assertFalse(self.swept("task-flying"))
        with mock.patch.object(self.m, "_load_held", return_value=None):
            self.assertFalse(self.swept("task-flying"))
        self.assertTrue(self.swept("task-flying"))

    def test_a_clean_up_that_fails_stops_nothing(self):
        self.closed("task-fail")
        with mock.patch.object(self.m, "_load_held", side_effect=ValueError("torn")):
            self.assertFalse(self.swept("task-fail"), "and the round goes on")
        item = self.m.RESULTS_DIR / ".outbox/.items/task-fail.0123.json"       # listed, then gone
        with mock.patch.object(Path, "read_text", side_effect=FileNotFoundError):
            self.assertFalse(self.m._unsent_item([item], "watched-x", "task-fail"))
        with mock.patch.object(self.m.os, "utime", side_effect=PermissionError("mark")):
            self.assertFalse(self.m._mark_watched("task-fail", OWNER), "a mark that cannot be renewed: not queued")

    def test_a_file_another_process_takes_first_is_left_to_it(self):
        self.answered("task-raced", OWNER).unlink()
        path = self.m.RESULTS_DIR / (ABOUT % ("task-raced", 1_700_000_000_000))
        path.write_text(self.SAID)
        with mock.patch.object(Path, "rename", side_effect=FileNotFoundError):
            self.assertEqual(self.sent(), [])

    def test_a_task_served_again_keeps_its_mark(self):
        self.closed("task-again")
        self.assertTrue(self.m._mark_watched("task-again", self.KIM[0]))
        self.assertFalse(self.swept("task-again"))
        self.assertEqual(self.m._marked_for(self.m.watched_tasks.token("task-again")), OWNER, "what was noted first stands")

    def test_many_marks_go_in_portions(self):
        for n in range(5):
            self.closed(f"task-many{n}")
        with mock.patch.object(self.m, "_WATCHED_MARKS_A_SWEEP", 2):
            left = []
            for _ in range(4):
                self.m._sweep_watched_marks(set())
                left.append(len(list(self.mark("x").parent.iterdir())))
        self.assertEqual(left, [3, 1, 0, 0])

    def handed_on(self, parent, tid):
        """A task made from this one as pool_ask makes it: its own words, and the mark."""
        sys.path.insert(0, str(REPO / "skills" / "worker-pool" / "scripts"))
        import pool_ask
        wt = self.m.watched_tasks
        only_read = wt.only_read(self.m._STATE, self.m.TASKS_DIR, parent) is not False
        if only_read:
            wt.carry(self.m._STATE, tid)
        (self.m.TASKS_DIR / f"{tid}.txt").write_text(pool_ask.compose(
            tid, pool_ask.pr.CORE, "What do they want?", sender="seat-1", wait=False, parent_task=parent, only_read=only_read))

    def test_nothing_of_a_task_made_from_a_watched_one_goes_out(self):
        for n, (parent, way) in enumerate((p, w) for p in ("watched", "plain") for w in (self.drain, self.orphan, self.late)):
            with self.subTest(parent=parent, way=way.__name__):
                above, tid = f"task-top{n}", f"task-child{n}"
                self.answered(above, OWNER).unlink() if parent == "watched" else self.plain(above)
                self.handed_on(above, tid)
                self.assertIs(self.m._only_read(tid), parent == "watched")
                self.gw.results.clear()
                result = self.m.RESULTS_DIR / f"{tid}.txt"
                result.write_text(self.SAID)
                way(tid, result)
                name = ABOUT % (tid, 1_700_000_000_000 + n)
                (self.m.RESULTS_DIR / name).write_text(f"[channel: {ROOM}]\n{self.SAID}")
                with mock.patch.object(self.m, "_proactive_dispatch_veto", lambda *a: None):
                    said = self.sent()
                told = [r for r in self.gw.results if "secret plan" in json.dumps(r)]
                self.assertEqual((said, told) if parent == "watched" else len(said), ([], []) if parent == "watched" else 1)

    def test_a_watched_message_answered_elsewhere_is_not_asked_again(self):
        self.answered("task-dup", OWNER).write_text("[deduped: task-nobody]")
        before = set(self.m.TASKS_DIR.rglob("task-*.txt"))
        self.gw.results.clear()
        self.drain("task-dup", None)
        self.assertEqual({p.name for p in self.m.TASKS_DIR.rglob("task-*.txt")}, {p.name for p in before}, "no re-ask is made")
        self.assertEqual([r["body"] for r in self.gw.results], ["[deduped: task-nobody]"], "and nothing is said")
        self.assertEqual(self.sent(), [])

    PLAIN = {k: v for k, v in WATCHED.items() if k not in ("watch_mode", "room_watch", "sender_may_ask")}

    def plain(self, tid, state="readable", where="."):
        """An ordinary task, its file live or archived; `state` "unreadable" or "none" for no file at all."""
        self.assertTrue(self.m._write_task({**self.PLAIN, "id": tid, "task": "hi", "source_message_id": f"${tid}"}))
        path = self.m.TASKS_DIR / f"{tid}.txt"
        if where != ".":
            home = self.m.TASKS_DIR / where
            home.mkdir(parents=True, exist_ok=True)
            path = path.rename(home / path.name)
        if state == "unreadable":
            path.chmod(0)
            self.addCleanup(lambda: path.exists() and path.chmod(0o600))
        elif state == "none":
            path.unlink()
        return path

    def held(self):
        spec = importlib.util.spec_from_file_location("holds", REPO / "src" / "owner_private_holds.py")
        holds = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(holds)
        with mock.patch.object(holds, "status_path", lambda name, ws: self.m._STATE / name):
            return {what: age for what, age, why in holds.held(self.ws, self.now) if why == self.m.TASK_UNREADABLE}

    def test_a_message_about_a_task_that_cannot_be_read_waits_and_no_other_does(self):
        names = {}
        for n, (state, where, to) in enumerate((("unreadable", ".", "ag2space"), ("unreadable", "archive/2026-12", "ag2space"),
                                                ("unreadable", ".", "discord"), ("readable", ".", "ag2space"),
                                                ("readable", "archive/2026-12", "ag2space"), ("none", ".", "ag2space"))):
            tid = f"task-say{n}"
            self.plain(tid, state, where)
            name = (ABOUT % (tid, 1_700_000_000_000 + n)).replace("to-ag2space", f"to-{to}")
            names[name] = state == "unreadable"
            (self.m.RESULTS_DIR / name).write_text(f"[channel: {ROOM}]\n{self.SAID} {n}")
        (self.m.RESULTS_DIR / "proactive-1.to-ag2space.txt").write_text(f"[channel: {ROOM}]\n{self.SAID} plain")
        read, real = [], Path.read_text

        def seen(path, *a, **k):
            read.append(path.name)
            return real(path, *a, **k)
        with mock.patch.object(self.m, "PROACTIVE_DISPATCH_GATE", None, create=True), \
                mock.patch.object(self.m, "_proactive_dispatch_veto", lambda *a: None), mock.patch.object(Path, "read_text", seen):
            said = [body for _, body in self.sent()]
        self.assertEqual(sorted(s[-1] for s in said), ["3", "4", "5", "n"], "no such file is no reason to wait")
        for name, waits in names.items():
            self.assertEqual(((self.m.RESULTS_DIR / name).exists(), name in read), (waits, not waits), "held unread and unclaimed: " + name)
        self.assertEqual(set(self.held()), {n for n, waits in names.items() if waits}, "and the health check names each")

    def test_a_held_message_goes_out_once_its_task_can_be_read_and_is_set_aside_after_a_day(self):
        path = self.plain("task-late", "unreadable")
        name = ABOUT % ("task-late", 1_700_000_000_000)
        waiting = self.m.RESULTS_DIR / name
        waiting.write_text(f"[channel: {ROOM}]\n{self.SAID}")
        for _ in range(3):
            self.assertEqual((self.sent(), waiting.exists()), ([], True))
            self.now += 1800
        path.chmod(0o600)
        with mock.patch.object(self.m, "_proactive_dispatch_veto", lambda *a: None):
            self.assertEqual((self.sent(), self.held()), ([(ROOM, self.SAID)], {}))
        path.chmod(0)
        waiting.write_text(f"[channel: {ROOM}]\nAnother {self.SAID}")
        for half_hours in range(47):
            self.assertEqual((self.sent(), waiting.exists()), ([], True), half_hours)
            self.now += 1800
            self.m._UNREADABLE_HELD.clear()         # a restart in between keeps the day
        self.now += 1800
        self.assertEqual((self.sent(), waiting.exists(), self.held()), ([], False, {}))
        aside, = self.m.UNDELIVERABLE_RESULTS_DIR.glob("proactive-about-task-late*")
        self.assertIn(self.SAID, aside.read_text())

    def test_a_result_whose_task_cannot_be_read_waits_alone_and_is_set_aside_after_a_day(self):
        for where in (".", "archive/2026-12"):
            with self.subTest(where=where):
                self.setUp()
                self.plain("task-dark", "unreadable", where)
                self.plain("task-next")
                dark, after = (self.m.RESULTS_DIR / f"{t}.txt" for t in ("task-dark", "task-next"))
                dark.write_text(self.SAID)
                after.write_text("an ordinary answer")
                self.m._post_ready_results({"task-dark", "task-next"})
                self.assertEqual([r["id"] for r in self.gw.results], ["task-next"], "the next answer of the room does not wait")
                self.assertEqual((dark.exists(), set(self.held())), (True, {"result task-dark"}))
                for _ in range(48):
                    self.now += 1800
                    self.m._post_ready_results({"task-dark"})
                self.assertEqual((dark.exists(), len(self.gw.results), self.held()), (False, 1, {}))
                self.assertEqual(len(list(self.m.UNDELIVERABLE_RESULTS_DIR.glob("task-dark*"))), 1)

    def test_an_orphaned_result_whose_task_cannot_be_read_is_told(self):
        self.plain("task-lost", "unreadable")
        result = self.m.RESULTS_DIR / "task-lost.txt"
        result.write_text(self.SAID)
        self.orphan("task-lost", result)
        entry = json.loads(self.m._private_holds_file().read_text())["result task-lost"]
        self.assertEqual((entry["reason"], self.gw.results, result.exists()), (self.m.TASK_UNREADABLE, [], True))

    def folder_held(self):
        found = json.loads(self.m._private_holds_file().read_text()) if self.m._private_holds_file().exists() else {}
        return [k for k in found if k != self.m._PRIVATE_HOLDS_OVERFLOW]

    def test_a_folder_that_cannot_be_looked_into_holds_every_answer_and_sets_none_aside(self):
        """Its live or its archived folder: the answers of tasks in it, and of those with no file, wait past a day, are
        noted once as the folder's fault, and go out in order once it can be read."""
        for where, way in ((w, y) for w in (".", "archive", "archive/2026-12") for y in dark_folder.WAYS if y != "no names"):
            self.setUp()
            with self.subTest(folder=where, way=way), mock.patch.object(self.m, "_proactive_dispatch_veto", lambda *a: None):
                tids = [f"task-wait{n}" for n in range(3)]
                for tid in tids:
                    self.plain(tid, where={"archive": "archive/2026-12"}.get(where, where))
                    (self.m.RESULTS_DIR / f"{tid}.txt").write_text(f"answer of {tid}")
                names = [ABOUT % (tid, 1_700_000_000_000 + n) for n, tid in enumerate((*tids, "task-with-no-file"))]
                for n, name in enumerate(names):
                    (self.m.RESULTS_DIR / name).write_text(f"[channel: {ROOM}]\n{self.SAID} {n}")
                (self.m.RESULTS_DIR / "proactive-1.to-ag2space.txt").write_text(f"[channel: {ROOM}]\n{self.SAID} plain")
                before = sorted(p.name for p in self.m.RESULTS_DIR.glob("*task-*"))
                with dark_folder.dark(self.m.TASKS_DIR / where, way):
                    self.assertEqual([b[-5:] for _, b in self.sent()], ["plain"], "one that names no task goes")
                    for _ in range(30):
                        self.now += 3000
                        self.assertEqual(self.sent(), [])
                        self.m._post_ready_results(set(tids))
                    self.orphan(tids[0], self.m.RESULTS_DIR / f"{tids[0]}.txt")
                    self.assertEqual((self.gw.results, sorted(p.name for p in self.m.RESULTS_DIR.glob("*task-*"))), ([], before))
                    self.assertEqual(self.folder_held(), [self.m.TASK_FOLDER], "said once, not for each answer")
                self.assertEqual([b[-1] for _, b in self.sent()], ["0", "1", "2", "3"])
                for _ in tids:
                    self.m._post_ready_results(set(tids))
                self.assertEqual([r["id"] for r in self.gw.results], tids, "and in the order they came")
                self.assertEqual(self.folder_held(), [])

    def test_an_answer_whose_task_is_archived_or_deleted_while_it_is_read(self):
        """An old bridge's watched task, without a mark: archived in that moment, nothing goes out. An ordinary one
        that is deleted in that moment waits for one pass."""
        real = Path.read_text
        for watched in (True, False):
            with self.subTest(watched=watched), mock.patch.object(self.m, "_proactive_dispatch_veto", lambda *a: None):
                tid = f"task-race{int(watched)}"
                if watched:
                    self.answered(tid, OWNER).unlink()
                    self.m.watched_tasks.mark_path(self.m._STATE, tid).unlink()
                else:
                    self.plain(tid)
                home = self.m.TASKS_DIR / "archive" / "2026-12"
                home.mkdir(parents=True, exist_ok=True)
                name = ABOUT % (tid, 1_700_000_000_000)
                (self.m.RESULTS_DIR / name).write_text(f"[channel: {ROOM}]\n{self.SAID}")
                left = [1]

                def read(path, *a, **k):
                    if path.name == f"{tid}.txt" and path.parent == self.m.TASKS_DIR and left[0]:
                        left[0] = 0
                        path.rename(home / path.name) if watched else path.unlink()
                    return real(path, *a, **k)
                with mock.patch.object(Path, "read_text", read):
                    self.m._post_proactive()
                    self.assertEqual((left, [p for p in self.gw.posts if "secret plan" in json.dumps(p)]), ([0], []))
                    self.assertEqual((self.m.RESULTS_DIR / name).exists(), not watched)
                    self.assertEqual(self.sent(), [] if watched else [(ROOM, self.SAID)])
                self.assertEqual(self.held(), {})

    def test_a_folder_fault_does_not_run_down_the_day_of_one_unreadable_file(self):
        self.plain("task-one", "unreadable")
        waiting = self.m.RESULTS_DIR / (ABOUT % ("task-one", 1_700_000_000_000))
        waiting.write_text(f"[channel: {ROOM}]\n{self.SAID}")
        for _ in range(40):
            self.sent()
            self.now += 1800
        with dark_folder.dark(self.m.TASKS_DIR, "stand-in"):
            self.assertEqual((self.sent(), self.folder_held()), ([], [self.m.TASK_FOLDER]))
        for _ in range(40):
            self.now += 1800
            self.assertEqual((self.sent(), waiting.exists()), ([], True), "its day began again")

    def test_a_note_for_the_owner_waits_for_the_folder(self):
        result = self.answered("task-noted", OWNER)
        with dark_folder.dark(self.m.TASKS_DIR, "stand-in"):
            self.drain("task-noted", result)
        self.assertEqual((self.sent(), result.exists(), self.gw.results), ([], True, []))
        self.drain("task-noted", result)
        self.assertEqual(self.sent(), [(DM, self.SAID)])

    def test_a_result_is_refused_by_no_room_and_given_to_none_while_that_cannot_be_told(self):
        with dark_folder.dark(self.m.TASKS_DIR, "stand-in"):
            self.assertIsNone(self.m._owner_mention_refused("task-any", "words"))
            with mock.patch.object(self.m, "find_task_file", return_value=None), mock.patch.object(self.m, "find_archived_task", return_value=None):
                self.assertIsNone(self.m._owner_mention_refused("task-any", "words"), "though the lookups say that there is none")

    def test_an_old_child_of_a_watched_task_waits_while_its_parents_folder_is_dark(self):
        self.answered("task-top", OWNER).unlink()
        self.m.watched_tasks.mark_path(self.m._STATE, "task-top").unlink()
        home = self.m.TASKS_DIR / "archive" / "2026-12"
        home.mkdir(parents=True)
        (self.m.TASKS_DIR / "task-top.txt").rename(home / "task-top.txt")
        child = self.plain("task-old")
        child.write_text(child.read_text().replace("task: ", "parent_task: task-top\ntask: ", 1))
        result = self.m.RESULTS_DIR / "task-old.txt"
        result.write_text(self.SAID)
        with dark_folder.dark(home, "stand-in"):
            for _ in range(30):
                self.now += 3000
                self.drain("task-old", result)
            self.assertEqual((self.gw.results, result.exists(), self.folder_held()), ([], True, [self.m.TASK_FOLDER]))
        self.drain("task-old", result)
        self.assertNotIn("secret plan", json.dumps(self.gw.results))
        self.assertFalse(result.exists())

    def test_a_day_counts_from_when_the_task_could_not_be_read(self):
        """Held for another reason before, or long ago: that time does not count."""
        self.m._note_private_hold("x", "its room is not private")
        self.now += 90_000
        self.m._note_private_hold("x", "its room is not private")
        self.assertFalse(self.m._held_as_unreadable("x"))
        self.now += 90_000                          # not looked at for a day
        self.assertFalse(self.m._held_as_unreadable("x"))

    def test_a_watched_message_that_cannot_be_noted_as_one_is_not_queued(self):
        (self.m._STATE / "watched-tasks").write_text("in the way")
        self.assertEqual((self.serve("ask Robin"), self.task_files()), ("dropped", []))

    def test_a_message_the_engine_writes_about_the_task_goes_nowhere(self):
        """One about a task goes to its room or nowhere, and a watched room gets nothing."""
        for n, (now, start, to) in enumerate(((OWNER, "", ""), (self.KIM[0], "", ""), (OWNER, f"[channel: {ROOM}]\n", ""),
                                              (OWNER, "", "discord"), (OWNER, "[channel: 123456789012345678]\n", ""),
                                              (OWNER, "[channel: C0123456789]\n", "slack"))):
            with self.subTest(now=now, start=start):
                self.answered(f"task-about{n}", OWNER).unlink()
                self.owned_by(now, DM)
                name = ABOUT % (f"task-about{n}", 1_700_000_000_000 + n)
                name = name.replace("to-ag2space", f"to-{to}") if to else name
                self.assertEqual(self.m.about_task(name), f"task-about{n}", "the name an engine gives one")
                (self.m.RESULTS_DIR / name).write_text(start + self.SAID)
                self.assertEqual((self.sent(), (self.m.RESULTS_DIR / name).exists()), ([], False))

    def test_a_message_not_for_the_owner_of_now_never_reaches_the_engine(self):
        for whose, taken in ((OWNER, True), (self.KIM[0], False), ("", False), (None, False)):
            for kw in ({}, {"watch_mode": None, "sender_may_ask": False}):
                with self.subTest(whose=whose, kw=kw):
                    before = len(self.task_files())
                    self.assertEqual(self.serve("ask Robin", watched_for=whose, **kw), "queued" if taken else "consumed")
                    self.assertEqual(len(self.task_files()) - before, int(taken))
        self.assertEqual(self.serve("hi", watch_mode=None, mentions_you="true", watched_for=None), "queued", "an ask is not touched")

    def test_an_owner_mention_that_is_not_only_read_goes_as_before(self):
        self.theirs = None
        self.assertEqual(self.serve("hi", watch_mode=None, room_watch=None, sender_may_ask=None, owner_mentioned="true", id="task-om"), "queued")
        (self.m.RESULTS_DIR / "task-om.txt").write_text(self.SAID)
        self.drain("task-om", None)
        self.assertEqual(self.sent(), [(DM, self.SAID)])


class Off(Base):
    on = False

    def test_nothing_is_announced_and_every_message_is_queued(self):
        self.assertNotIn(CONTRACT["observe_capability"], self.m._declared_contracts())
        for i, kw in enumerate(({}, {"watch_mode": None}, {"watch_mode": None, "room_watch": None, "sender_may_ask": None})):
            self.assertEqual(self.serve("ask Robin", **kw), "queued")
            self.assertEqual(len(self.task_files()), i + 1)
        self.assertEqual(self.notes(after=5000), [])
        self.assertFalse((self.m._STATE / "room-observe.json").exists())

    def test_the_hosts_own_playbook_wins(self):
        self.m.ROOM_WATCH, self.m.OBSERVE_PLAYBOOK_INSTALLED = True, lambda: True
        self.assertEqual(self.m._declared_contracts().count(CONTRACT["observe_capability"]), 1)
        self.assertEqual(self.serve("ask Robin"), "queued")
        self.assertIsNone(self.m._room_watcher())


class Links(unittest.TestCase):
    def test_the_link_suite_on_the_packaged_copy(self):
        from ag2_sparrow import ag2space_links, dotspace
        with mock.patch.dict(sys.modules, {"ag2space_links": ag2space_links, "dotspace": dotspace}):
            suite = _load("links_suite", REPO / "tests" / "ag2space-links.test.py")
            load = unittest.defaultTestLoader.loadTestsFromTestCase
            found = unittest.TestSuite(map(load, (suite.TestShapes, suite.TestExplicitVia)))
            result = unittest.TextTestRunner(stream=io.StringIO()).run(found)
        self.assertEqual((result.failures, result.errors), ([], []))
        self.assertGreater(result.testsRun, 5)


if __name__ == "__main__":
    unittest.main()
