#!/usr/bin/env python3
"""Where tasks can't be held, `hold` and `wait` say so once and never tell the agent to run them again."""
from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packages" / "ag2-sparrow"))

from ag2_sparrow import task_hold  # noqa: E402
from ag2_sparrow.adapters.hatch import cli, owner_ask, still_open  # noqa: E402

TID = "task-1784700000001"
TASK = f"id: {TID}\nchannel_id: !room:example.org\nroom_id: !room:example.org\nuser_id: @bob:example.org\ntask: hello\n"


class WithoutHolds(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.results, self.tasks, state = (Path(tmp.name) / n for n in ("results", "tasks", "state"))
        for folder in (self.results, self.tasks, state):
            folder.mkdir()
        (self.tasks / f"{TID}.txt").write_text(TASK, encoding="utf-8")
        cfg = {"RESULT_DIR": str(self.results), "TASK_DIR": str(self.tasks), "STATE_DIR": str(state)}
        for patch in (mock.patch.object(task_hold, "_DIR_FDS", False),
                      mock.patch.object(cli, "_installed_config", return_value=cfg)):
            patch.start()
            self.addCleanup(patch.stop)

    def run_cli(self, *args, stdin=""):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(sys, "stdin", io.StringIO(stdin)):
            code = cli.main([*args, str(self.results / f"{TID}.txt")])
        return code, err.getvalue()

    def test_hold_refuses_for_good_and_asks_nobody(self):
        for ask in ((), ("--ask",)):
            with self.subTest(ask=ask), mock.patch.object(owner_ask, "ensure") as card:
                code, said = self.run_cli("hold", *ask, stdin="Post the notes.")
                self.assertEqual(code, cli.REPLY_NOT_POSTED, said)
                self.assertIn("your owner was not asked", said)
                self.assertIn("Don't run hold again", said)
                self.assertNotIn("Run hold again", said)
                self.assertIn("answer the item with reply and say there that it needs your owner's OK", said)
                card.assert_not_called()
                self.assertEqual(os.listdir(self.results), [])

    def test_hold_refuses_the_same_way_where_a_hold_folder_is_left(self):
        (self.results / task_hold.HOLD_DIR).mkdir()
        code, said = self.run_cli("hold")
        self.assertEqual(code, cli.REPLY_NOT_POSTED, said)
        self.assertIn("Don't run hold again", said)

    def test_hold_refuses_before_it_asks_for_a_shorter_proposal(self):
        code, said = self.run_cli("hold", "--ask", stdin="x" * (owner_ask.ASK_TEXT_MAX + 1))
        self.assertEqual(code, cli.REPLY_NOT_POSTED, said)
        self.assertIn("Don't run hold again", said)

    def test_an_answered_item_is_still_told_it_is_answered(self):
        (self.results / f"{TID}.txt").write_text("done", encoding="utf-8")
        for left in (False, True):
            with self.subTest(hold_folder=left):
                if left:
                    (self.results / task_hold.HOLD_DIR).mkdir()
                    (self.results / task_hold.HOLD_DIR / f"{TID}.json").write_text("{}", encoding="utf-8")
                for command in ("hold", "wait") if left else ("hold",):
                    code, said = self.run_cli(command)
                    self.assertEqual(code, cli.REPLY_NOT_POSTED, said)
                    self.assertIn("already has a reply", said)
                    self.assertNotIn("open", said)

    def test_an_item_that_may_be_held_is_not_to_be_answered_yet(self):
        folder = self.results / task_hold.HOLD_DIR
        folder.mkdir()
        for name in (f"{TID}.json", f"{TID}.ask", f"{TID}.act", f"{TID}.notice"):
            (folder / name).write_text("{}", encoding="utf-8")
            for command in ("hold", "wait"):
                with self.subTest(left=name, command=command):
                    code, said = self.run_cli(command)
                    self.assertEqual(code, cli.REPLY_NOT_POSTED, said)
                    self.assertIn("may already wait for your owner's OK", said)
                    self.assertIn("only once you know what your owner said", said)
                    self.assertNotIn("was not asked", said)
            (folder / name).unlink()
        (folder / f"{TID}9.json").write_text("{}", encoding="utf-8")
        (folder / f"{TID}.asklock").write_text("", encoding="utf-8")
        self.assertIn("answer the item with reply", self.run_cli("hold")[1])
        with mock.patch.object(cli, "task_settled", side_effect=PermissionError):
            self.assertIn("answer it with reply", self.run_cli("wait")[1])
        with mock.patch.object(task_hold.os, "listdir", side_effect=PermissionError):
            self.assertTrue(task_hold.maybe_held(self.results, TID))

    def test_wait_says_so_where_a_hold_folder_is_left(self):
        (self.results / task_hold.HOLD_DIR).mkdir()
        code, said = self.run_cli("wait")
        self.assertEqual(code, cli.REPLY_NOT_POSTED, said)
        self.assertIn("Don't run wait again; it stays open, answer it with reply", said)

    def test_wait_does_not_ask_to_be_run_again(self):
        with mock.patch.object(still_open, "_line_in", return_value=("the same words", False)), \
                mock.patch.object(still_open, "is_a_line", return_value=False), \
                mock.patch.object(still_open, "is_message", return_value=True):
            code, said = self.run_cli("wait")
        self.assertEqual(code, cli.REPLY_NOT_POSTED, said)
        self.assertIn("Don't run wait again", said)
        self.assertEqual([p for p in os.listdir(self.results) if p.startswith("proactive-")], [])


if __name__ == "__main__":
    unittest.main()
