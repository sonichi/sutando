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

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "skills" / "agent-room-ops"), str(ROOT / "packages" / "ag2-sparrow")]

import task_envelope  # noqa: E402
import watched_tasks  # noqa: E402

import action, room_ops  # noqa: E401,E402

from ag2_sparrow import watched_tasks as packaged  # noqa: E402

OWNER, ROOM = "@owner:s.space", "!room:s.space"
OBSERVE = "watch_mode: observe\n"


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
