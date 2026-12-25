#!/usr/bin/env python3
"""Whatever sends something because of a task sends nothing because of a message that was only read.

One check, `src/watched_tasks.py`, asked by each sender that is given a task: here the core's scripts and skills. The
gateway, the hatch and the limit cards are in their own suites.

Run: python3 tests/watched-message-senders.test.py
"""
from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ(SUTANDO_SUPPRESS_CCD_FALLBACK_BANNER="1")

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _helpers import dark_folder

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "skills" / "agent-room-ops"), str(ROOT / "packages" / "ag2-sparrow")]

import task_envelope  # noqa: E402
import watched_tasks  # noqa: E402

import action, room_ops  # noqa: E401,E402

from ag2_sparrow import watched_tasks as packaged  # noqa: E402

OWNER, ROOM = "@owner:s.space", "!room:s.space"
OBSERVE = "watch_mode: observe\n"
WORKER = "ab" * 16


def load(path):
    spec = importlib.util.spec_from_file_location(Path(path).stem.replace("-", "_") + "_watched", ROOT / path)
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str((ROOT / path).parent))
    spec.loader.exec_module(module)
    return module


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)
        for name in ("tasks", "results", "state/activity"):
            (self.ws / name).mkdir(parents=True)

    def task(self, tid="task-w", facts=OBSERVE, where="tasks"):
        """The owner's own words in a room: nothing but the watch words keeps a sender from using them."""
        path = self.ws / where / f"{tid}.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"id: {tid}\nsource: ag2space\nchannel_id: {ROOM}\nchannel_kind: room\nuser_id: {OWNER}\n"
                        f"source_message_id: $m\naccess_tier: owner\n{facts}task: hi\n")
        return path

    def mark(self, tid="task-w"):
        path = watched_tasks.mark_path(self.ws / "state", tid)
        path.parent.mkdir(exist_ok=True)
        path.write_text("{}")
        return path

    def watched(self):
        """A task known by its words, then one known by its mark alone; each with an ordinary twin."""
        yield self.task("task-w1"), True
        path = self.task("task-w2", "")
        self.mark("task-w2")
        yield path, True
        yield self.task("task-o", ""), False


class TheCheck(Base):
    def test_by_words_by_mark_and_when_it_cannot_be_told(self):
        for wt in (watched_tasks, packaged):
            self.setUp()
            read = lambda tid: wt.only_read(self.ws / "state", self.ws / "tasks", tid)  # noqa: B023,E731
            self.assertIs(wt.file_only_read(self.task("task-1")), True)
            self.assertIs(wt.file_only_read(self.task("task-2", where="tasks/archive/2026-12")), True)
            self.assertIs(wt.file_only_read(self.task("task-3", "")), False)
            self.mark("task-3")
            self.assertIs(wt.file_only_read(self.ws / "tasks" / "task-3.txt"), True, "stripped of its words")
            (self.ws / "tasks" / "task-3.txt").unlink()
            self.assertIs(wt.file_only_read(self.ws / "tasks" / "task-3.txt"), True, "gone")
            self.mark("task-beta~4")
            self.assertEqual((read("task-beta~4"), read("task-beta~5"), read("task-never")), (True, False, False))
            self.assertIs(wt.file_only_read(self.ws / "tasks" / "task-never.txt"), False)
            self.assertIs(wt.file_only_read(self.ws / "tasks" / "task-2.txt"), True, "archived since, its mark cleaned up")
            dark = self.task("task-5")
            with mock.patch.object(Path, "read_text", side_effect=PermissionError):
                self.assertIsNone(wt.file_only_read(dark))
            with mock.patch.object(wt.os, "lstat", side_effect=PermissionError):
                self.assertIs(read("task-never"), True)
            self.assertIs(wt.file_only_read(self.task("ask-7", where="requests")), True, "a task kept elsewhere")


class DarkFolder(Base):
    def test_no_such_file_is_an_answer_only_when_every_folder_was_looked_into(self):
        for wt in (watched_tasks, packaged):
            read = lambda tid: wt.only_read(self.ws / "state", self.ws / "tasks", tid)  # noqa: B023,E731
            self.setUp()
            self.assertEqual((read("task-none"), wt.folder_unreadable(self.ws / "tasks")), (False, False), "no archive is no fault")
            self.task("task-live", "")
            self.task("task-old", "", where="tasks/archive/2026-12")
            self.task("task-older", "", where="tasks/archive")
            (self.ws / "tasks" / "processed").mkdir(exist_ok=True)
            self.assertEqual([read(f"task-{t}") for t in ("live", "old", "older", "none")], [False] * 4)
            self.assertFalse(wt.folder_unreadable(self.ws / "tasks"))
            for where, way in ((w, y) for w in (".", "processed", "archive", "archive/2026-12") for y in dark_folder.WAYS):
                with self.subTest(folder=where, way=way):
                    with dark_folder.dark(self.ws / "tasks" / where, way):
                        self.assertEqual((read("task-none"), wt.folder_unreadable(self.ws / "tasks")), (None, True))
                        for tid, home in (("task-old", "archive/2026-12"), ("task-older", "archive"), ("task-live", ".")):
                            if way == "no names":       # a file whose name is known can still be found and read
                                self.assertIn(read(tid), (None, False))
                            elif where in (".", home) or home.startswith(f"{where}/"):
                                self.assertIsNone(read(tid))
                            elif tid == "task-live":
                                self.assertIs(read(tid), False)
                        self.assertIs(read("not/an id"), False)
                    self.assertEqual((read("task-none"), read("task-old")), (False, False), "readable again")

    def test_a_file_that_was_found_and_is_gone_when_it_is_read(self):
        """Moved: read where it is now. Gone for good: held once, then as a task that has no file."""
        real = Path.read_text

        def then(away, times):
            """Each read of task-x finds that `away` just happened to its file."""
            left = [times]

            def read(path, *a, **k):
                if path.name.startswith("task-x") and left[0]:
                    left[0] -= 1
                    away(path)
                return real(path, *a, **k)
            return mock.patch.object(Path, "read_text", read)

        def archived(path):
            home = self.ws / "tasks" / "archive" / "2026-12"
            home.mkdir(parents=True, exist_ok=True)
            path.rename(home / path.name)

        def claimed(path):
            path.rename(path.with_name("task-x.claimed-core-1.txt"))
        for wt in (watched_tasks, packaged):
            read = lambda tid: wt.only_read(self.ws / "state", self.ws / "tasks", tid)  # noqa: B023,E731
            for move in (archived, claimed):
                for facts, want in ((OBSERVE, True), ("", False)):
                    for child in (False, True):
                        with self.subTest(module=wt.__name__, move=move.__name__, facts=facts, as_a_parent=child):
                            self.setUp()
                            path = self.task("task-x", facts)
                            self.task("task-child", "parent_task: task-x\n")
                            with then(move, 1):
                                self.assertIs(read("task-child" if child else "task-x"), want)
                            self.assertFalse(path.exists())
                            if not child:
                                self.assertIs(wt.file_only_read(path), want, "named by where it was")
                                path = self.task("task-x", facts)
                                with then(move, 1):
                                    self.assertIs(wt.file_only_read(path), want)
            for tid in ("task-x", "task-child"):
                with self.subTest(module=wt.__name__, deleted="for good", asked=tid):
                    self.setUp()
                    self.task("task-x")
                    self.task("task-child", "parent_task: task-x\n")
                    with then(Path.unlink, 1):
                        self.assertIsNone(read(tid), "held once")
                    self.assertIs(read(tid), False, "then as a task that has no file")

            def away_again(path):
                archived(path) if "archive" not in str(path) else path.unlink()
            self.setUp()
            self.task("task-x")
            with then(away_again, 2):
                self.assertIsNone(read("task-x"), "it went away twice")
            self.task("task-empty").write_text("")
            self.assertIsNone(read("task-empty"), "an empty file says nothing")

    def test_a_task_whose_parent_is_lost_is_an_ordinary_one_and_waits_while_a_folder_is_dark(self):
        """From an old chain, so without a header or a mark of its own. A parent's file that is lost, or cannot be read
        by itself, holds nothing; a folder that cannot be looked into does, however deep in the chain."""
        for wt in (watched_tasks, packaged):
            read = lambda tid: wt.only_read(self.ws / "state", self.ws / "tasks", tid)  # noqa: B023,E731
            self.setUp()
            dark = self.task("task-top", where="tasks/archive/2026-12")
            self.task("task-middle", "parent_task: task-top\n", where="tasks/archive")
            self.task("task-child", "parent_task: task-middle\n")
            self.task("task-orphan", "parent_task: task-gone\n")
            self.assertEqual((read("task-child"), read("task-orphan")), (True, False))
            for where, way in ((w, y) for w in ("archive", "archive/2026-12") for y in dark_folder.WAYS if y != "no names"):
                with self.subTest(module=wt.__name__, folder=where, way=way), dark_folder.dark(self.ws / "tasks" / where, way):
                    self.assertEqual((read("task-child"), read("task-orphan")), (None, None))
            real = Path.read_text

            def unreadable(path, *a, **k):
                if path == dark:                                            # noqa: B023
                    raise PermissionError
                return real(path, *a, **k)                                  # noqa: B023
            with mock.patch.object(Path, "read_text", unreadable):
                self.assertIs(read("task-child"), False, "its file alone cannot be read")
            dark.unlink()
            self.assertIs(read("task-child"), False, "or is lost")


class HandedOn(Base):
    """A task made from a watched one with --parent-task is one as well, for the seat that gets it and for every sender."""

    def setUp(self):
        super().setUp()
        self.pa = load("skills/worker-pool/scripts/pool_ask.py")
        self.pa.pr.register_worker(self.ws, WORKER, "helper")
        for var in ("SUTANDO_INSTANCE_ID",):
            os.environ.pop(var, None)

    def hand_on(self, parent, **kw):
        with mock.patch.object(self.pa.rt, "route", lambda *a, **k: {}):
            out = self.pa.ask(self.ws, "helper", "What do they want?", parent_task=parent, **kw)
        return Path(out["task_file"])

    def test_the_child_is_marked_told_and_refused_everywhere(self):
        notify = load("skills/task-progress/scripts/notify.py")
        for path, only_read in self.watched():
            child = self.hand_on(path.stem)
            grandchild = self.hand_on(child.stem)
            for made in (child, grandchild):
                with self.subTest(parent=path.name, made=made.name):
                    text = made.read_text()
                    self.assertEqual(("\nonly_read: true\n" in text, "make no other task from it" in text), (only_read,) * 2)
                    self.assertEqual(watched_tasks.mark_path(self.ws / "state", made.stem).exists(), only_read)
                    self.assertIs(watched_tasks.file_only_read(made), only_read)
                    posts, out = [], io.StringIO()
                    with mock.patch.object(room_ops._say, "say", lambda *a, **k: posts.append(a) or {"ok": True}), \
                            mock.patch.object(notify, "send_remote_gateway", lambda *a, **k: posts.append(a) or True), \
                            mock.patch.object(notify, "_delivery_route", lambda *a: "gateway"), \
                            mock.patch.object(sys, "argv", ["notify.py", "--task-file", str(made), "--source", "ag2space",
                                                            "--channel-id", ROOM, "--message", "On it"]), \
                            contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                        room_ops._main(["say", ROOM, "hello", "--task-file", str(made)])
                        notify.main()
                    self.assertEqual(len(posts), 0 if only_read else 2)

    def test_any_one_of_the_three_words_is_enough(self):
        parent = self.task("task-p")
        child = self.hand_on("task-p")
        mark, text = watched_tasks.mark_path(self.ws / "state", child.stem), child.read_text()
        read = lambda: watched_tasks.file_only_read(child)  # noqa: E731
        child.write_text(text.replace("only_read: true\n", "").replace("parent_task: task-p\n", ""))
        self.assertIs(read(), True, "its mark")
        mark.unlink()
        self.assertIs(read(), False)
        child.write_text(text.replace("parent_task: task-p\n", ""))
        self.assertIs(read(), True, "its header")
        child.write_text(text.replace("only_read: true\n", ""))
        self.assertIs(read(), True, "its parent, as for one made before this")
        parent.unlink()
        self.assertIs(read(), False)
        child.write_text(text.replace("only_read: true\n", "").replace("task: ", f"parent_task: {child.stem}\ntask: ", 1))
        self.assertIs(read(), False, "a task that names itself ends")

    def test_a_parent_that_cannot_be_read_is_carried_and_one_that_cannot_be_marked_is_not_handed_on(self):
        self.task("task-dark", "").chmod(0)
        self.addCleanup((self.ws / "tasks" / "task-dark.txt").chmod, 0o600)
        self.assertIs(watched_tasks.file_only_read(self.hand_on("task-dark")), True)
        self.assertIs(watched_tasks.file_only_read(self.hand_on("task-no-such-one")), False)
        self.task("task-p")
        with mock.patch.object(watched_tasks, "carry", side_effect=OSError("disk full")):
            before = sorted((self.ws / "tasks").iterdir())
            with self.assertRaises(OSError):
                self.hand_on("task-p")
        self.assertEqual(sorted((self.ws / "tasks").iterdir()), before, "no task file without its mark")

    def test_a_parent_in_the_asking_workers_own_folder(self):
        own = self.ws / "own"
        self.task("task-mine", where="own/tasks")
        ph = self.pa._sibling("pool_handoff")
        with mock.patch.object(ph, "own_dirs", lambda ws, w: (own / "tasks", own / "results") if w == "seat-1" else None), \
                mock.patch.object(self.pa, "whoami", lambda: "seat-1"):
            self.assertIs(watched_tasks.file_only_read(self.hand_on("task-mine")), True)


class Senders(Base):
    def test_the_progress_line(self):
        notify = load("skills/task-progress/scripts/notify.py")
        for path, only_read in self.watched():
            sent = []
            with mock.patch.object(notify, "send_remote_gateway", lambda *a, **k: sent.append(a) or True), \
                    mock.patch.object(notify, "_delivery_route", lambda *a: "gateway"), \
                    mock.patch.object(sys, "argv", ["notify.py", "--task-file", str(path), "--message", "On it"]), \
                    contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(notify.main(), 0)
            self.assertEqual(len(sent), int(not only_read), path.name)

    def test_the_stuck_task_notice(self):
        wedge = load("skills/agent-activity/scripts/wedge_detector.py")
        for path, only_read in self.watched():
            kind = next(iter(wedge.MESSAGES))
            wedge._owner_notice(self.ws, path.stem, {"kind": kind, "first": 1.0}, self.ws / "state" / "wedge.json")
            found = list((self.ws / "results").iterdir())
            self.assertEqual(len(found), int(not only_read), path.name)

    def test_a_question_to_the_owner(self):
        ask = load("scripts/ask-owner.py")
        for path, only_read in self.watched():
            asked, said = [], io.StringIO()
            with mock.patch.object(ask, "resolve_gates", lambda *a: asked.append(1) or []), \
                    mock.patch.object(ask, "gate_refusals", lambda *a: ["stop here"]), contextlib.redirect_stderr(said):
                self.assertEqual(ask.main(["May I?", "--task-file", str(path), "--workspace", str(self.ws)]), 3)
            self.assertEqual((len(asked), "only sent to you to read" in said.getvalue()), (int(not only_read), only_read))

    def test_a_consult_with_another_agent(self):
        consult = load("skills/owner-agent-consult/scripts/consult_policy.py")
        with mock.patch.object(task_envelope, "verify_text", lambda *a: {"verdict": "verified"}):
            for path, only_read in self.watched():
                got = consult.live_task(path.stem, self.ws)
                self.assertEqual(got["ok"], not only_read, got["reason"])

    def test_a_connect_card(self):
        connectors = load("skills/connect-apps/scripts/connectors.py")
        for path, only_read in self.watched():
            if only_read:
                with self.assertRaisesRegex(connectors.Setup, "only reads"):
                    connectors.origin_owner(self.ws, path.stem)
            else:
                self.assertEqual(connectors.origin_owner(self.ws, path.stem), OWNER)

    def test_the_room_tools_when_the_task_is_named(self):
        for path, only_read in self.watched():
            posts = []
            with mock.patch.object(room_ops._say, "say", lambda *a, **k: posts.append(a) or {"ok": True}):
                out = io.StringIO()
                with contextlib.redirect_stdout(out), mock.patch.dict(os.environ, {}):
                    code = room_ops._main(["--strict", "say", ROOM, "hello", "--task-file", str(path)])
            self.assertEqual((len(posts), code), (int(not only_read), int(only_read)), out.getvalue())
            if only_read:
                self.assertEqual(json.loads(out.getvalue())["state"], "not_sent")
            got = action.run("execute", ROOM, "room.commons.pages.create", {"title": "hi"}, task_file=str(path), workspace=self.ws,
                             gate={}, request=lambda *a, **k: posts.append(a) or (500, {}))
            self.assertEqual("only sent to you to read" in str(got.get("reason")), only_read, got)


if __name__ == "__main__":
    unittest.main()
