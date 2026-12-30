#!/usr/bin/env python3
"""Hatch's `reply` puts an `[ask-owner]` block on the owner's card (owner_request) and the owner's yes to the listener
(owner_act), against the stand-in server of test_owner_request. No real agent, room or owner."""
from __future__ import annotations

import contextlib
import io
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402
isolate_os_environ()

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_hatch_owner_ask import DM, OWNER, ROOM, TID, cli  # noqa: E402
from test_owner_request import (PAGE, SAID, Stop, World, block, req, setUpModule)  # noqa: E402,F401

from ag2_sparrow import outbox  # noqa: E402
from ag2_sparrow.adapters.hatch import owner_ask  # noqa: E402

ANSWER_TEXT = "Done so far."


class Wired(World):
    def setUp(self):
        super().setUp()
        self.task(TID, OWNER, ROOM, "Please clean up the old summary")

    def reply(self, body=ANSWER_TEXT, tid=TID):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(outbox, "_activity_completed", return_value=None):
            return cli.main(["reply", "--wait", "0", str(self.results / f"{tid}.txt"), "--body", body])

    def said(self):
        files = [p for p in self.results.iterdir() if p.is_file() and p.name.startswith(("proactive-about-", "task-"))]
        return {p.name.split("--")[0] if p.name.startswith("proactive") else p.name: p.read_text() for p in files}

    def sweep(self):
        with contextlib.redirect_stderr(io.StringIO()):
            owner_ask.sweep(self.cfg, self.results, self.tasks)
            owner_ask.act_sweep(self.cfg, self.results, self.tasks)

    def test_1_no_block_means_nothing_changes_on_or_off(self):
        for n, on in enumerate(("1", "")):
            with self.subTest(on):
                self.cfg[req.SWITCH], tid = on, f"task-1784700001{n}"
                self.task(tid, OWNER, ROOM, "Hello")
                self.reply(ANSWER_TEXT + "\n", tid)
                self.assertEqual((self.results / f"{tid}.txt").read_text(), ANSWER_TEXT + "\n")
                self.assertEqual(self.space.posted, [])

    def test_1_the_block_never_reaches_the_room(self):
        for n, (on, line) in enumerate((("", req.NO_CARD), ("1", req.ASKED))):
            with self.subTest(on):
                self.cfg[req.SWITCH], tid = on, f"task-1784700002{n}"
                self.task(tid, OWNER, ROOM, "Please clean up")
                self.reply(f"{ANSWER_TEXT}\n\n{block()}", tid)
                text = "\n".join(self.said().values())
                self.assertNotIn("ask-owner", text)
                self.assertIn(line, text)

    def test_2_the_asker_sees_the_fixed_line_and_the_task_waits(self):
        self.cfg[req.SWITCH] = "1"
        self.assertEqual(self.reply(f"{ANSWER_TEXT}\n\n{block()}"), cli.REPLY_POSTED)
        self.assertEqual(list(self.said().values()), [f"[channel: {ROOM}]\n{OWNER} {ANSWER_TEXT}\n\n{req.ASKED}\n"])
        self.assertFalse((self.results / f"{TID}.txt").exists())
        self.assertIsNotNone(owner_ask.task_hold.read(self.results, TID))

    def test_2_a_task_that_names_no_room_is_told_nothing(self):
        host = owner_ask.Hatch(self.cfg, self.results, self.tasks)
        with mock.patch.object(host, "fields", return_value={}):
            host.tell(TID, "asked", "words")
        self.assertEqual(self.said(), {})

    def test_3_the_card_goes_only_to_the_owners_own_chat(self):
        self.cfg[req.SWITCH] = "1"
        self.reply(f"{ANSWER_TEXT}\n\n{block()}")
        self.assertEqual([(q["room_id"], q["target_members"]) for q in self.cards()], [(DM, [OWNER])])

    def test_4_the_yes_acts_once_even_across_a_restart(self):
        self.cfg[req.SWITCH] = "1"
        self.reply(f"{ANSWER_TEXT}\n\n{block()}")
        self.yes()
        with mock.patch.object(cli, "answer_now", side_effect=Stop), self.assertRaises(Stop):
            self.sweep()
        for _ in range(3):
            self.sweep()
        self.one("remove")
        self.assertEqual(len(self.sent_calls), 1)
        self.assertEqual((self.results / f"{TID}.txt").read_text(), f"{OWNER} {SAID['remove']}\n")

    def seen_by_the_hook(self):
        """The owner's answer arrives as an item; the process the hook starts for the act is run here, as given."""
        self.answer_task(qid=self.space.posted[-1])
        with mock.patch("subprocess.Popen") as popen:
            self.items()
        return [c.args[0] for c in popen.call_args_list]

    def test_6_a_yes_is_acted_on_at_once_without_a_keepalive_pass(self):
        self.cfg[req.SWITCH] = "1"
        self.reply(f"{ANSWER_TEXT}\n\n{block()}")
        self.yes()
        started = self.seen_by_the_hook()
        self.assertEqual([a[1:3] for a in started], [["-m", owner_ask.__name__]])
        self.assertEqual(self.done, [])
        with contextlib.redirect_stderr(io.StringIO()):
            owner_ask.main(started[0][3:])
        self.one("remove")
        self.assertEqual((self.results / f"{TID}.txt").read_text(), f"{OWNER} {SAID['remove']}\n")

    def test_6_a_yes_seen_by_two_at_one_moment_is_done_once(self):
        self.cfg[req.SWITCH] = "1"
        self.reply(f"{ANSWER_TEXT}\n\n{block()}")
        self.yes()
        argv, inner, first = self.seen_by_the_hook()[0][3:], [], self.execute

        def execute(client, *a):
            if not inner:
                inner.append(1)
                owner_ask.main(argv)        # the other process, while this one holds the act
            return first(client, *a)
        self.execute = execute
        with contextlib.redirect_stderr(io.StringIO()):
            owner_ask.main(argv)
            owner_ask.main(argv)
        self.one("remove")
        self.assertEqual((inner, len(self.sent_calls)), ([1], 1))

    def test_6_off_a_yes_starts_nothing(self):
        self.cfg[req.SWITCH] = "1"
        self.reply(f"{ANSWER_TEXT}\n\n{block()}")
        self.yes()
        self.cfg[req.SWITCH] = ""
        self.assertEqual(self.seen_by_the_hook(), [])

    def test_7_a_field_after_text_reaches_the_asking_agent_and_makes_no_card(self):
        self.cfg[req.SWITCH] = "1"
        self.task(TID, OWNER, ROOM, "Please send it")
        self.reply(f"{ANSWER_TEXT}\n\n" + block("send", text=None, to=f"room {ROOM}").replace(
            "[/ask-owner]", "text: Lunch at noon?\nwhy: they asked\n[/ask-owner]"))
        self.assertEqual((self.results / f"{TID}.txt").read_text(), f"{ANSWER_TEXT}\n\n{req.TEXT_LAST}")
        self.assertEqual(self.space.posted, [])

    def test_7_a_task_file_that_cannot_be_read_still_gets_its_answer_without_the_block(self):
        self.cfg[req.SWITCH] = "1"
        real = Path.read_text

        def read_text(path, *a, **k):
            if path == self.tasks / f"{TID}.txt":
                raise OSError("gone")
            return real(path, *a, **k)
        with mock.patch.object(Path, "read_text", read_text):
            self.reply(f"{ANSWER_TEXT}\n\n{block()}")
        self.assertEqual((self.results / f"{TID}.txt").read_text(), f"{ANSWER_TEXT}\n\n{req.NO_CARD}")
        self.assertEqual(self.space.posted, [])

    def test_5_the_end_to_end_ask_yes_and_one_answer(self):
        self.cfg[req.SWITCH] = "1"
        self.reply(f"{ANSWER_TEXT}\n\n{block('rename')}")
        self.assertEqual(self.done, [])
        self.yes()
        self.sweep()
        self.one("rename")
        self.assertEqual((self.results / f"{TID}.txt").read_text(), f"{OWNER} {SAID['rename']}\n")


if __name__ == "__main__":
    unittest.main()
