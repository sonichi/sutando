#!/usr/bin/env python3
"""What a worker's own lane writes for the owner's DM is sent by that lane, once.

A worker's lane claims only proactive files with its worker's `.by-<worker>` tag, so each file the bridge writes
itself must carry it: the notice of an owner mention, the answer to a message that was only read, the built-in
room watcher's note, and the line about repeated copies. The primary lane keeps the untagged names, and an untagged file an older version left stays where it is, unsent: it is told apart from a
delivered one, and a switch back to the shared folders does not hand it to the primary lane.

Real intake, real result pass and real proactive drain, with the hooks `worker_lane.install` sets for the
identity in the connection record, against the fake gateway of tests/package-room-watch.test.py.

Run: python3 tests/gateway-worker-lane-own-notices.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ(SUTANDO_TEST_MODE="1")

import importlib.util
import json
import os
import shutil
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("package_room_watch", REPO / "tests" / "package-room-watch.test.py")
watch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(watch)     # sets the fake gateway's environment before the bridge is imported

sys.path.insert(0, str(REPO / "src"))
import connections  # noqa: E402
import worker_lane  # noqa: E402

AGENT, OWNER, DM, ROOM = watch.AGENT, watch.OWNER, watch.DM, watch.ROOM
WORKER, SERVER = "7c700e11" + "0" * 24, "example.org"
LANE = connections.worker_instance_for(SERVER, WORKER)
SERVED = "task-m1"


class Lane(watch.Base):
    """One bridge. `worker`: it runs as that worker's own lane; else the primary, or a bridge with no host."""
    worker = WORKER
    on = False

    def setUp(self):
        super().setUp()
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        if self.worker:
            self.as_worker()
        self.tid = self.m._local_tid(SERVED)
        self.untagged = f"proactive-owner-mention-{self.tid}.to-ag2space.txt"
        self.tagged = f"proactive-owner-mention-{self.tid}.by-{WORKER}.to-ag2space.txt"

    def record(self):
        row = {"gateway_url": "https://chat.example.org/relay", "added_by": "owner", "added_at": "2026-10-01T00:00:00Z",
               "verified": True, "server_source": "identity", "server": SERVER}
        path = connections.record_path(self.ws)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"schema_version": connections.SCHEMA_VERSION, "connections": [
            {**row, "instance": "core", "token_ref": connections.token_ref_for("core"), "primary": True,
             "agent_mxid": "@core:example.org"},
            {**row, "instance": LANE, "token_ref": connections.token_ref_for(LANE), "primary": False,
             "worker": WORKER, "agent_mxid": AGENT}]}))

    def as_worker(self):
        self.record()
        self.m.GATEWAY_INSTANCE, self.m.OWNS_UNADDRESSED = LANE, lambda: False
        self.m._INST_SUFFIX = self.m.gateway_instance.suffix(LANE)
        with mock.patch.object(worker_lane, "route_argv", return_value=[]):
            worker_lane.install(vars(self.m), WORKER, workspace=self.ws, results_dir=self.m.RESULTS_DIR,
                                log=lambda _line: None, who="the lane")

    def mention(self, words="Sam asked about the deck"):
        """An owner mention served, answered by the agent, and the answer collected."""
        self.served()
        self.collect(words)

    def served(self):
        self.now += 1
        task = {"id": SERVED, "task": "@owner can you look?", "source": "ag2space", "channel_id": ROOM,
                "source_room_id": ROOM, "source_message_id": "$m1", "user_id": watch.MEMBER, "access_tier": "team",
                "timestamp": self.stamp(), "owner_mentioned": "true"}
        self.m._take_served_task(task, set(), [], {})
        self.assertEqual(self.task_files(), [f"{self.tid}.txt"])

    def collect(self, words):
        (self.m.RESULTS_DIR / f"{self.tid}.txt").write_text(words)
        self.m._post_ready_results({self.tid})

    def logged(self):
        said: list = []
        self.m._log = said.append
        return said

    @staticmethod
    def count(said, words):
        return sum(words in line for line in said)

    def told(self, said):
        """(lines that say held, lines that say queued) about the mention; none may say it was sent."""
        mine = [line for line in said if line.startswith("owner mention ")]
        self.assertEqual([line for line in mine if "result sent" in line or "delivered" in line], [])
        return self.count(mine, self.m.HELD_UNTAGGED), self.count(mine, self.m.MENTION_QUEUED)

    def waiting(self):
        return sorted(p.name for p in self.m.RESULTS_DIR.glob("proactive-*"))

    def drain(self):
        self.now += 60
        self.m._post_proactive()
        return [(p["room_id"], p["body"]) for p in self.gw.posts]


class AWorkersLane(Lane):
    def test_a_mention_reaches_the_owner_once(self):
        self.mention()
        self.assertEqual(self.waiting(), [self.tagged])
        posts = self.drain()
        self.assertEqual([room for room, _ in posts], [DM])
        self.assertIn("Sam asked about the deck", posts[0][1])
        self.assertEqual(self.waiting(), [])
        self.assertEqual(self.drain(), posts, "a second pass sends nothing")
        self.collect("Sam asked about the deck")
        self.assertEqual((self.waiting(), self.drain()), ([], posts), "nor does the same result collected again")

    def test_a_tagged_notice_still_names_its_task(self):
        self.assertEqual(self.m.watched_tasks._named_tasks(self.tagged), [self.tid])

    def test_an_untagged_notice_left_by_an_older_version_is_the_notice_and_stays(self):
        old = self.m.RESULTS_DIR / self.untagged
        old.write_text(f"[channel: {DM}]\nSam asked about the deck\n")
        said = self.logged()
        self.mention()
        self.assertEqual((self.waiting(), self.drain(), self.waiting()), ([self.untagged], [], [self.untagged]))
        self.assertEqual(self.told(said), (1, 0))
        self.assertEqual([r["body"] for r in self.gw.results], ["[no-send]"], "the room still gets nothing")

    def test_a_delivered_notice_is_not_told_as_held(self):
        self.mention()
        self.assertEqual([room for room, _ in self.drain()], [DM])
        for left in ((), (self.untagged,)):      # alone, and beside an old file a rolled-back version wrote
            with self.subTest(left=left):
                for name in left:
                    (self.m.RESULTS_DIR / name).write_text("x")
                said = self.logged()
                self.assertIs(self.m._owner_mention_disposition(self.tid, "Sam asked about the deck"), True)
                self.assertEqual(self.told(said), (0, 1))

    def test_a_queued_or_parked_notice_is_told_as_queued_never_as_sent(self):
        self.served()
        results, parked = self.m.RESULTS_DIR, self.m.UNDELIVERABLE_RESULTS_DIR
        parked.mkdir(parents=True, exist_ok=True)
        stem = self.tagged[:-len(".txt")]
        for case, there in (("newly queued", ()), ("old pending, tagged pending", (results / self.untagged, results / self.tagged)),
                            ("tagged claimed", (results / f"{stem}.sending.1.2",)),
                            ("tagged parked", (parked / f"{stem}-1784700000.txt",)),
                            ("old pending, tagged parked", (results / self.untagged, parked / f"{stem}-1784700000.txt"))):
            with self.subTest(case):
                for path in there:
                    path.write_text("x")
                before, said = self.waiting(), self.logged()
                self.assertIs(self.m._owner_mention_disposition(self.tid, "Sam asked about the deck"), True)
                self.assertEqual(self.told(said), (0, 1))
                self.assertEqual(self.waiting(), before if there else [self.tagged], "nothing is queued twice")
                for path in (*there, results / self.tagged):
                    path.unlink(missing_ok=True)

    def test_a_result_with_no_words_is_not_told_as_queued(self):
        said = self.logged()
        with mock.patch.object(self.m, "_owner_mention_refused", return_value=True):
            self.assertIs(self.m._owner_mention_disposition(self.tid, " "), True)
        self.assertEqual((self.told(said), self.waiting()), ((0, 0), []))

    def test_a_copy_under_either_name_counts_wherever_it_lies(self):
        for name in (self.untagged, self.tagged):
            stem = name[:-len(".txt")]
            for folder, kept in ((self.m.RESULTS_DIR, name), (self.m.RESULTS_DIR, f"{stem}.sending.1.2"),
                                 (self.m.ARCHIVE_RESULTS_DIR, f"{stem}-1784700000.txt"),
                                 (self.m.UNDELIVERABLE_RESULTS_DIR, f"{stem}-1784700000.txt")):
                with self.subTest(folder=folder.name, kept=kept):
                    self.assertFalse(self.m._owner_mention_dm_queued(self.tid))
                    folder.mkdir(parents=True, exist_ok=True)
                    (folder / kept).write_text("x")
                    self.assertTrue(self.m._owner_mention_dm_queued(self.tid))
                    self.assertFalse(self.m._owner_mention_dm_queued(f"{self.tid}0"), "another task's")
                    (folder / kept).unlink()

    def test_the_answer_to_a_message_only_read_reaches_the_owner_once(self):
        self.m.OBSERVE_PLAYBOOK_INSTALLED = lambda: True
        self.assertEqual(self.serve("ask Robin about Friday", id=SERVED, owner_mentioned="true"), "queued")
        self.collect("Sam wants a word about Friday")
        self.assertEqual([self.m.owner_notice_binding(n) != "" and f".by-{WORKER}." in n for n in self.waiting()], [True])
        posts = self.drain()
        self.assertEqual([room for room, _ in posts], [DM])
        self.assertEqual((self.drain(), self.waiting()), (posts, []))

    def test_an_untagged_answer_to_a_message_only_read_is_not_written_again(self):
        self.m.OBSERVE_PLAYBOOK_INSTALLED = lambda: True
        self.serve("ask Robin about Friday", id=SERVED, owner_mentioned="true")
        old = self.m.owner_notice_filename(self.m.watched_tasks.token(self.tid), AGENT, OWNER, DM)
        (self.m.RESULTS_DIR / old).write_text(f"[channel: {DM}]\nSam wants a word\n")
        said = self.logged()
        self.collect("Sam wants a word about Friday")
        self.assertEqual((self.waiting(), self.drain()), ([old], []))
        self.assertEqual((self.count(said, self.m.HELD_UNTAGGED), self.count(said, "is queued for the owner")), (1, 0))

    def test_the_line_about_repeated_copies_reaches_the_owner_once_a_day(self):
        self.m._tell_owner_of_copies()
        self.assertEqual(len(self.waiting()), 1)
        posts = self.drain()
        self.assertEqual([room for room, _ in posts], [DM])
        self.m._tell_owner_of_copies()
        self.assertEqual((self.waiting(), self.drain()), ([], posts))

    def test_an_untagged_line_about_copies_is_that_days_line(self):
        day = self.m.time.strftime("%Y%m%d", self.m.time.gmtime())
        old = f"proactive-{self.m.COPY_NOTICE}-{day}.txt"
        (self.m.RESULTS_DIR / old).write_text("The server keeps sending me the same message\n")
        self.m._tell_owner_of_copies()
        self.assertEqual(self.waiting(), [old])


class AWorkersLaneThatWatches(Lane):
    on = True

    def test_the_built_in_watchers_note_reaches_the_owner_once(self):
        self.serve("has anyone seen Robin Vale?")
        self.assertEqual(len(self.notes(after=3600)), 1)
        self.assertEqual((len(self.notes(after=3600)), self.waiting()), (1, []))


class ThePrimaryLane(Lane):
    """The loader's own gate, and no addressee. tests/gateway-owner-mention.test.py runs the package with no host."""
    worker = ""

    def setUp(self):
        super().setUp()
        self.m.PROACTIVE_CLAIM_GATE = self.m._ag2space_proactive_claim_gate

    def names(self):
        self.mention()
        self.m._tell_owner_of_copies()
        day = self.m.time.strftime("%Y%m%d", self.m.time.gmtime())
        return self.waiting(), [f"proactive-{self.m.COPY_NOTICE}-{day}.txt", self.untagged]

    def test_its_names_are_untagged_and_sent_once(self):
        self.assertIsNone(self.m.TASK_ADDRESSEE)
        got, want = self.names()
        self.assertEqual(got, want)
        self.assertEqual({room for room, _ in self.drain()}, {DM})
        self.assertEqual((len(self.drain()), self.waiting()), (2, []))

    def test_an_addressee_that_names_nobody_tags_nothing(self):
        self.m.TASK_ADDRESSEE = lambda: ""
        got, want = self.names()
        self.assertEqual(got, want)


class TheSwitchBack(Lane):
    """`migrate-dirs --undo`, then the primary lane's own drain of the shared results/."""
    worker = ""

    def test_held_notices_stay_held_and_the_primary_lane_posts_none(self):
        self.record()
        connections.set_worker_dirs(WORKER, True, workspace=self.ws)
        own = connections.worker_dirs(WORKER, self.ws)[1]
        own.mkdir(parents=True, exist_ok=True)
        others = ["proactive-7.to-discord.txt", self.tagged, "task-x.txt"]
        held = [self.untagged, "proactive-message-copies-20261201.txt"]
        for name in held + others:
            (own / name).write_text(f"[channel: {DM}]\nSam asked about the deck\n")
        os.utime(own / self.untagged, (self.now - 7200,) * 2)
        os.utime(own / held[1], (self.now - 60,) * 2)
        told = {"count": 2, "oldest_s": 7200}
        plan, why = worker_lane.preview_migrate(WORKER, self.ws, undo=True, procs={})
        self.assertEqual((why, plan["would_return_results"], plan["would_hold_results"]), ("", sorted(others), told))
        for run in range(2):
            out, why = worker_lane.migrate_dirs(WORKER, self.ws, undo=True, procs={}, start=lambda *a: {"result": "x"})
            self.assertEqual((why, out["results_returned"], out["results_held"]), ("", [] if run else sorted(others), told))
        self.assertEqual(self.waiting(), sorted(others[:2]), "what another lane sends is given back as before")
        self.m.PROACTIVE_CLAIM_GATE = self.m._ag2space_proactive_claim_gate
        self.assertEqual(self.drain(), [])
        self.assertEqual(sorted(p.name for p in own.glob("*.txt")), sorted(held))

    def test_the_lane_says_at_its_start_how_many_it_holds_and_nothing_of_them(self):
        results = self.m.RESULTS_DIR
        for name in ("task-x.txt", self.tagged):
            (results / name).write_text("x")
        self.assertEqual(self.started(), [])
        (results / self.untagged).write_text("Sam asked about the deck")
        os.utime(results / self.untagged, (self.now - 7200,) * 2)
        self.assertEqual(self.started(), [f"lane for worker {WORKER}: 1 notice(s) without its tag are held in its "
                                          "results folder and never sent; the oldest has waited 2h"])

    def started(self):
        said: list = []
        with mock.patch.object(worker_lane, "_adopt_loop"):
            worker_lane._install_own({}, WORKER, [], workspace=self.ws, results_dir=self.m.RESULTS_DIR,
                                     log=said.append, who="the lane", interval_s=1)
        return [line for line in said if "held" in line]


if __name__ == "__main__":
    unittest.main()
