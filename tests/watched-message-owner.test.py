#!/usr/bin/env python3
"""A watched message is bound to the owner it was watched for, at every step between its arrival and its note.

Two parts: an answer that waits to be sent, and random sequences of arrivals, repeats, owner changes, failed
sends, crashes and restarts, each from a fixed seed. Everything goes through the real
intake and the real drains, against the fake gateway of tests/package-room-watch.test.py. Every text carries a
tag naming its owner, and the gateway checks each post's tags against the members of the room it lands in.

Run: python3 tests/watched-message-owner.test.py
"""
from __future__ import annotations

import collections
import importlib.util
import io
import json
import random
import re
import shutil
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("package_room_watch", REPO / "tests" / "package-room-watch.test.py")
watch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(watch)     # isolates the environment before anything else is imported

fake, AGENT = watch.fake, watch.AGENT
OWNERS = {"A": (watch.OWNER, watch.DM), "K": ("@kim:example.org", "!kimdm:example.org"),
          "L": ("@lou:example.org", "!loudm:example.org")}
LETTER = {owner: letter for letter, (owner, _dm) in OWNERS.items()}
TAG = re.compile(r"TAG-([AKL])-\d+")
SEEDS, STEPS = range(53, 63), 90


class Crash(BaseException):
    """The process dies here. Not an Exception, so that no handler of the bridge takes it for a failure."""


class Gateway(watch.Gateway):
    """Knows who owns the agent, fails and crashes on request, and keeps each text that reached the wrong person."""

    def __init__(self, rng):
        super().__init__()
        self.rng, self.wrong, self.sent = rng, [], collections.Counter()
        self.fail, self.crash, self.members_down = 0.0, 0.0, False
        self.own("A")

    def own(self, letter, room=None):
        """The agent's owner is this one from now on, in their own direct room or in `room`."""
        owner, dm = OWNERS[letter]
        self.owner, self.dm = letter, room or dm
        self.rows[AGENT] = {"owner": owner, "owner_dm_room": self.dm}
        self.members[self.dm] = [AGENT, owner]

    def req(self, method, path, payload=None, timeout=None, **kw):
        op = (payload or {}).get("op")
        if self.crash and self.rng.random() < self.crash:
            self.crash = 0.0
            raise Crash
        if self.members_down and op == "members":
            raise OSError("members cannot be read")
        if path == "/v1/results" and payload.get("body") != "[no-send]" and TAG.search(json.dumps(payload)):
            self.wrong.append(("a result for the room", payload))
        if path != "/v1/room" or op != "message":
            return super().req(method, path, payload, timeout, **kw)
        lost = self.rng.random()
        if lost < self.fail / 2:
            raise self._unavailable()       # never arrived
        readers = {LETTER[m] for m in self.members.get(payload["room_id"], []) if m in LETTER}
        tags = {m.group(0): m.group(1) for m in TAG.finditer(payload["body"])}
        self.sent.update(list(tags))
        if set(tags.values()) - readers or payload["room_id"] == watch.ROOM:
            self.wrong.append((payload["room_id"], sorted(readers), payload["body"]))
        answer = super().req(method, path, payload, timeout, **kw)
        if lost < self.fail:
            raise self._unavailable()       # arrived, and the answer was lost
        return answer

    @staticmethod
    def _unavailable():
        return urllib.error.HTTPError("http://gw", 503, "unavailable", {}, io.BytesIO(b""))


class Base(watch.Base):
    host = True     # the host's playbook reads the room and writes the answer; else the package's own watcher

    def setUp(self):
        self.begin(0)

    def begin(self, seed):
        self.gw, self.n, self.now, self.ws = Gateway(random.Random(seed)), 0, 1_000_000.0, None
        self.boot()
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)

    def boot(self):
        """A new process on the same workspace."""
        mock.patch.stopall()
        self.ws, self.m = fake.connection(self.gw, AGENT, self.ws)
        self.start(self.m)
        if self.host:
            self.m.ROOM_WATCH, self.m.OBSERVE_PLAYBOOK_INSTALLED = False, lambda: True
        mock.patch.object(self.m.time, "sleep", lambda *_: None).start()
        # connection() read the owner by the real clock; the next reading is due by this test's
        self.m._ROUTING["next"] = self.now + self.m.ROUTING_REFRESH_S

    def arrive(self, **kw):
        self.n += 1
        self.now += 1
        letter = self.gw.owner
        task = {**watch.WATCHED, "timestamp": self.stamp(), "watched_for": OWNERS[letter][0], "id": f"task-w{self.n}",
                "task": f"ask Robin about TAG-{letter}-{self.n}", "source_message_id": f"$m{self.n}",
                "owner_mentioned": "true", **kw}
        self.take(task)
        return task

    def take(self, task):
        self.m._take_served_task(dict(task), set(), [], {})

    def answer(self, task):
        """The host's answer about one message, written where the bridge collects it."""
        path = self.m.RESULTS_DIR / f"{task['id']}.txt"
        path.write_text("Sam wants a word about " + TAG.search(task["task"]).group(0))
        return path

    def round(self):
        self.m._ROOM_WATCH_NEXT["at"] = 0.0
        self.m.refresh_routing()
        self.m._send_watch_notes()
        self.m._post_proactive()


class WhileAnAnswerWaits(Base):
    def waiting(self):
        self.now += 5
        task = self.arrive()
        self.answer(task)
        self.m._post_ready_results({task["id"]})
        self.assertEqual(self.gw.posts, [], "queued, not sent yet")

    def test_it_is_bound_to_its_owner_whatever_the_room(self):
        for seconds in (10, 200, 290, 310, 700):
            with self.subTest(seconds=seconds):
                self.begin(0)
                self.waiting()
                self.gw.own("K", watch.DM)
                self.now += seconds
                for _ in range(3):
                    self.round()
                    self.now += 125
                self.assertEqual([p["body"] for p in self.gw.posts], [])

    def test_it_is_bound_to_its_owner_in_a_room_of_their_own(self):
        self.waiting()
        self.gw.own("K")
        for _ in range(4):
            self.now += 125
            self.round()
        self.assertEqual([p["body"] for p in self.gw.posts], [])

    def test_the_same_owner_gets_it_once(self):
        for seconds in (10, 290, 700):
            with self.subTest(seconds=seconds):
                self.begin(0)
                self.waiting()
                self.now += seconds
                for _ in range(3):
                    self.round()
                    self.now += 125
                self.assertEqual([(p["room_id"], p["body"]) for p in self.gw.posts],
                                 [(watch.DM, "Sam wants a word about TAG-A-1")])


class RandomSequences(Base):
    def step(self, tasks, unanswered, log):
        rng, gw, k = self.gw.rng, self.gw, self.gw.rng.random()
        if k < .30:
            other = {} if rng.random() < .5 else {"user_id": watch.OTHER, "sender_name": "Lee"}
            log.append(f"arrives for {gw.owner}")
            tasks.append(self.arrive(**other))
            unanswered.append(tasks[-1])
        elif k < .38 and tasks:
            log.append("served again")
            self.take(rng.choice(tasks[-6:]))
        elif k < .50:
            letter, room = rng.choice("AKL"), gw.dm if rng.random() < .25 else None
            log.append(f"owner {letter}" + (", same room" if room else ""))
            gw.own(letter, room)
        elif k < .62:
            self.now += rng.choice([1, 5, 11, 61, 125, 301, 605, 3700])
            log.append(f"at {self.now:.0f}")
        elif k < .66:
            gw.registry_down = not gw.registry_down
            log.append(f"registry down {gw.registry_down}")
        elif k < .69:
            gw.members_down = not gw.members_down
            log.append(f"members down {gw.members_down}")
        elif k < .72:
            gw.fail = rng.choice([0, 0, .6])
            log.append(f"sends fail {gw.fail}")
        elif k < .77:
            log.append("restart")
            self.boot()
        elif k < .80:
            gw.crash = .15
            log.append("crash ahead")
        elif k < .88 and self.host and unanswered:
            task = unanswered.pop(rng.randrange(len(unanswered)))
            if (self.m.TASKS_DIR / f"{task['id']}.txt").exists():
                log.append("answer to " + task["id"])
                path, way = self.answer(task), rng.random()
                if way < .6:
                    self.m._post_ready_results({task["id"]})
                elif way < .8:
                    self.m._quarantine_unsent(path, task["id"], task["id"])
        else:
            log.append("round")
            self.round()

    def sequence(self, seed):
        """What reached the wrong person, how many texts were sent, and the steps that led there."""
        self.begin(seed)
        tasks, unanswered, log = [], [], []
        for _ in range(STEPS):
            try:
                self.step(tasks, unanswered, log)
            except Crash:
                log.append("crashed, restart")
                self.gw.crash = 0.0
                self.boot()
            except OSError as e:        # HTTPError included: the bridge's loop logs it and goes on
                log.append(type(e).__name__)
            if self.gw.wrong:
                return self.gw, log
        self.gw.fail, self.gw.crash, self.gw.registry_down, self.gw.members_down = 0.0, 0.0, False, False
        for _ in range(6):              # everything works again, and what was held gets its chance
            self.now += 700
            fake.reread(self.m)
            self.round()
        return self.gw, log

    def check(self):
        sent = 0
        for seed in SEEDS:
            with self.subTest(seed=seed):
                gw, log = self.sequence(seed)
                self.assertEqual(gw.wrong, [], "after: " + "; ".join(log[-20:]))
                sent += len(gw.sent)
        self.assertGreater(sent, 0, "nothing was sent at all, so nothing was tested")

    def test_the_hosts_playbook(self):
        self.check()

    def test_the_packages_own_watcher(self):
        self.host = False
        self.check()

    def test_the_sequences_notice_a_missing_owner_check(self):
        boot = Base.boot

        def unchecked(case):
            boot(case)
            case.m._notice_of_another = lambda _name: False
            case.m.agent_triggers.for_owner = lambda *_a, **_k: True
            case.m._owner_private_binding = lambda _name, _room: {"agent": AGENT, "owner": OWNERS[case.gw.owner][0]}
        with mock.patch.object(Base, "boot", unchecked):
            self.assertTrue(any(self.sequence(seed)[0].wrong for seed in SEEDS))


if __name__ == "__main__":
    unittest.main()
