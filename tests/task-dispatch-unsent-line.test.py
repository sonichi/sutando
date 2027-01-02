"""The notifiers' record of a line that was typed but not sent: who may send it, and when a task may be typed again."""
import hashlib
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import process_incarnation  # noqa: E402
from delivery import task_dispatch  # noqa: E402

TASK, CORE, LINE = "task-a.txt", "41:Tue Aug 5 10:00:00 2026", "Sutando task ready: task-a.txt."


class UnsentLine(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = Path(tmp.name)
        self.sent, self.staged = self.top / "inflight" / TASK, self.top / "inflight-staged" / TASK

    def ask(self, command, *rest, stdin=LINE):
        out = StringIO()
        with mock.patch.object(sys, "stdin", StringIO(stdin)), redirect_stdout(out):
            code = task_dispatch._main([command, str(self.top / "inflight"), TASK, *rest])
        return code, out.getvalue().strip()

    def test_a_typed_line_is_recognised_only_for_the_same_core_and_the_same_text(self):
        self.assertEqual(self.ask("staged-match", CORE)[0], 1)
        self.assertEqual(self.ask("staged-mark", CORE)[0], 0)
        self.assertEqual(self.ask("staged-match", CORE), (0, ""))
        self.assertEqual(self.ask("staged-match", "42:another")[0], 1)
        self.assertEqual(self.ask("staged-match", CORE, stdin=LINE + " more")[0], 1)
        self.assertEqual(self.ask("staged-match", "")[0], 1)
        self.assertFalse(self.sent.exists())

    def test_what_stood_below_the_box_comes_back_with_the_line(self):
        self.ask("staged-mark", CORE, "a mark")
        self.assertEqual(self.ask("staged-match", CORE), (0, "a mark"))

    def test_the_last_typed_line_comes_back_with_its_text_for_the_same_core_only(self):
        line = LINE + " Read C:\\T\u00e4sks\\task-a.txt."
        self.assertEqual(self.ask("unsent-line", "parts", "one too many")[0], 2)
        asked = lambda core: task_dispatch.unsent_line(self.top / "inflight", core)
        self.assertIsNone(asked(CORE))
        self.ask("staged-mark", CORE, "a mark", stdin=line)
        self.assertEqual(asked(CORE), (TASK, "a mark", line))
        self.ask("begin-enter", CORE, stdin=line)
        self.assertIsNone(asked(CORE))
        self.ask("withheld", CORE, stdin=line)
        self.assertEqual(asked(CORE), (TASK, "", line))
        self.assertEqual((asked("42:another"), asked("")), (None, None))
        # A record of an older version has no text to send again.
        task_dispatch.mark_inflight(self.staged.parent, TASK, CORE, hashlib.sha256(line.encode()).hexdigest(), "a mark")
        self.assertIsNone(asked(CORE))
        self.assertEqual(self.ask("staged-match", CORE, stdin=line), (0, "a mark"))

    def test_a_voice_question_and_a_path_outside_the_old_windows_letters(self):
        line, read = "Sutando task ready: ask-1.txt. Read C:\\\u0141ukasz\\ask-1.txt.", Path.read_text
        ask = lambda action: task_dispatch.prompt_marker(action, self.top / "inflight", "ask-1.txt", CORE, line)
        # A Windows computer without PYTHONUTF8: what is read without naming its encoding is cp1252.
        with mock.patch.object(Path, "read_text", lambda path, encoding="cp1252", **more: read(path, encoding=encoding, **more)):
            for action in ("staged-mark", "begin-enter", "withheld"):
                self.assertTrue(ask(action), action)
            self.assertEqual(task_dispatch.unsent_line(self.top / "inflight", CORE), ("ask-1.txt", "", line))
        self.ask("staged-mark", CORE)
        self.assertEqual([p.name for p in self.staged.parent.iterdir()], [TASK])

    def test_a_newly_typed_line_leaves_no_older_record(self):
        self.ask("staged-mark", CORE)
        task_dispatch.prompt_marker("staged-mark", self.top / "inflight", "task-c.txt", "42:another", "its line")
        task_dispatch.prompt_marker("staged-mark", self.top / "inflight", "task-b.txt", CORE, "another line")
        self.assertEqual(sorted(p.name for p in self.staged.parent.iterdir()), ["task-b.txt", "task-c.txt"])
        out = StringIO()
        with redirect_stdout(out):
            self.assertEqual(task_dispatch._main(["unsent-line", str(self.top / "inflight"), CORE]), 0)
            self.assertEqual(task_dispatch._main(["unsent-line", str(self.top / "inflight"), "43:none"]), 3)
            for owner, name in ((Path, "read_text"), (task_dispatch.os, "listdir")):
                with mock.patch.object(owner, name, side_effect=PermissionError):
                    self.assertEqual(task_dispatch._main(["unsent-line", str(self.top / "inflight"), "43:none"]), 2, name)
        self.assertEqual(out.getvalue(), "task-b.txt\t\tanother line\n")
        # Another program's record goes after a day if that program is gone, and one that is held open doesn't matter.
        folder = self.staged.parent
        os.utime(folder / "task-c.txt", (0, 0))
        with mock.patch.object(process_incarnation, "incarnation", return_value="42:another"):
            self.assertIsNone(task_dispatch.unsent_line(self.top / "inflight", "43:none"))
        self.assertTrue((folder / "task-c.txt").exists())
        with mock.patch.object(Path, "unlink", side_effect=PermissionError):
            self.assertIsNone(task_dispatch.unsent_line(self.top / "inflight", "43:none"))
        self.assertIsNone(task_dispatch.unsent_line(self.top / "inflight", "43:none"))
        self.assertEqual([p.name for p in folder.iterdir()], ["task-b.txt"])

    def test_before_the_enter_the_line_counts_as_sent(self):
        self.ask("staged-mark", CORE)
        self.assertEqual(self.ask("begin-enter", CORE)[0], 0)
        self.assertEqual(self.sent.read_text().splitlines(), [CORE, hashlib.sha256(LINE.encode()).hexdigest(), "", LINE])
        self.assertFalse(self.staged.exists())

    def test_a_withheld_enter_makes_it_unsent_again_but_only_for_its_own_line(self):
        self.ask("begin-enter", CORE)
        self.assertEqual(self.ask("withheld", "42:another")[0], 1)
        self.assertEqual(self.ask("withheld", CORE, stdin="another line")[0], 1)
        self.assertTrue(self.sent.exists())
        self.assertEqual(self.ask("withheld", CORE)[0], 0)
        self.assertEqual((self.sent.exists(), self.staged.exists()), (False, True))

    def test_what_cannot_be_read_or_is_no_line_is_an_error_not_an_answer(self):
        self.assertEqual(self.ask("withheld", CORE)[0], 2)
        for text in ("", "x" * (1024 * 1024 + 1)):
            self.assertEqual(self.ask("staged-mark", CORE, stdin=text)[0], 2)
        self.assertEqual(self.ask("staged-mark")[0], 2)
        with self.assertRaises(ValueError):
            task_dispatch.prompt_marker("unknown", self.top / "inflight", TASK, CORE, LINE)

    def test_a_sent_task_without_an_answer_is_overdue_only_after_the_wait(self):
        self.assertEqual(self.ask("inflight-overdue", "60")[0], 2)
        self.ask("begin-enter", CORE)
        self.assertEqual(self.ask("inflight-overdue", "60"), (1, ""))
        os.utime(self.sent, (1000, 1000))
        code, episode = self.ask("inflight-overdue", "60")
        self.assertEqual((code, episode), (0, f"{TASK}-{self.sent.stat().st_mtime_ns}"))

    def test_the_newest_record_counts_whole_line_or_part(self):
        parts, ask = self.top / "parts", lambda core=CORE: task_dispatch.unsent_line(self.top / "inflight", core, self.top / "parts")
        self.assertIsNone(ask())
        self.ask("staged-mark", CORE)
        task_dispatch.mark_partial_paste(parts, "task-b.txt", CORE, "a part")
        now = time.time()
        os.utime(self.staged, (now - 1000, now - 1000))
        self.assertEqual(ask(), ("task-b.txt", "", "a part"))
        os.utime(parts / "task-b.txt", (now - 2000, now - 2000))
        self.assertEqual(ask(), (TASK, "", LINE))
        task_dispatch.mark_partial_paste(parts, "nudge-seat", CORE)        # what landed could not be told
        self.assertEqual(ask(), ("nudge-seat", "", ""))
        task_dispatch.mark_partial_paste(parts, TASK, CORE)
        os.utime(parts / TASK, (now + 5, now + 5))
        self.assertEqual(ask(), (TASK, "", LINE))
        (parts / TASK).unlink()
        (parts / "nudge-seat").write_bytes(b"\xff")
        self.assertEqual(ask(), (TASK, "", LINE))
        self.assertIsNone(ask("42:another"))
        self.assertEqual(len(list(parts.iterdir())), 2)

    def test_claude_code_s_old_record_stays_while_its_program_runs(self):
        parts = self.top / "parts"
        task_dispatch.mark_partial_paste(parts, TASK, "41", "a part")
        os.utime(parts / TASK, (1000, 1000))
        for running, stays in (("41:Tue Aug 5 10:00:00 2026", True), ("", False)):
            with mock.patch.object(process_incarnation, "incarnation", return_value=running):
                self.assertIsNone(task_dispatch.unsent_line(self.top / "inflight", "43", parts))
            self.assertEqual((parts / TASK).exists(), stays)


if __name__ == "__main__":
    unittest.main()
