#!/usr/bin/env python3
"""src/half_done.py: which open tasks may be half done, kept for the next process, another session and the Stop hook."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.hermetic_env import isolate_os_environ, isolated_child_env

isolate_os_environ()

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
import half_done as hd  # noqa: E402

T = "task-1.txt"


class HalfDone(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="half-done-"))
        self.addCleanup(shutil.rmtree, self.ws, True)
        for d in ("tasks", "results", "state"):
            (self.ws / d).mkdir()
        self.open(T)

    def open(self, name):
        (self.ws / "tasks" / name).write_text("id: x\ntask: send the letter\n")

    def answer(self, name=T):
        (self.ws / "results" / name).write_text("done\n")

    def do(self, *args, seat=""):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"SUTANDO_WORKER_ID": seat}), contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.rc = hd.main(["--workspace", str(self.ws), *args])
        return out.getvalue().split()

    def which(self, *names, seat=""):
        return self.do("which", "--", *(names or (T,)), seat=seat)

    def files(self):
        return sorted(p.name for p in (self.ws / "state" / hd.FOLDER).glob("*"))

    def test_a_cut_stays_until_the_task_is_answered(self):
        self.assertEqual(self.which(), [])
        self.do("begin", "--", T)
        self.assertEqual(self.which(), [], "this very session works on it")
        self.do("cut", "--", T)
        self.do("begin", "--", T)
        self.do("end", "--", T)
        self.assertEqual(self.which(), [T])
        rec = json.loads((self.ws / "state" / hd.FOLDER / "task-1.json").read_text())
        self.assertEqual((set(rec), rec["task"], rec["cut"]), ({"task", "since", "by", "cut"}, "task-1", True), "no message text")
        self.answer()
        self.do("end", "--", T)
        self.assertEqual((self.which(), self.files()), ([], []))

    def test_a_turn_that_ended_by_itself_leaves_nothing(self):
        self.do("begin", "--", T, "/some/inbox/task-2.txt")
        self.assertEqual(self.files(), ["task-1.json", "task-2.json"])
        self.do("end", "--", T, "/some/inbox/task-2.txt", "task-3.txt")
        self.assertEqual(self.files(), [])

    def test_a_process_that_died_in_the_middle_of_a_turn_was_cut_off_and_only_its_own_session_says_so_of_itself(self):
        self.open("task-2.txt")
        self.do("begin", "--", T, seat="w1")
        self.do("begin", "--", "task-2.txt", seat="w2")
        self.do("started", seat="w1")
        self.assertEqual(self.which(T, "task-2.txt", seat="w1"), [T, "task-2.txt"], "another session's, handed over, counts too")
        self.assertEqual(self.which(T, "task-2.txt", seat="w2"), [T], "w2 still works on its own")
        self.assertEqual(self.which(T, seat=""), [T])

    def test_a_task_that_a_background_agent_goes_on_with_stays_on_record_when_the_turn_ends(self):
        self.do("begin", "--", T)
        hd.is_delegated.__globals__["mark"](self.ws, "task-1", 600)
        self.do("end", "--", T)
        self.assertEqual((self.files(), self.which()), (["task-1.json"], []), "this session knows of its agent")
        self.do("started")                              # the session died, and its agent with it
        self.assertEqual(self.which(), [T])
        self.answer()
        self.do("end", "--", T)
        self.assertEqual(self.files(), [])

    def test_a_turns_end_or_cut_is_for_all_it_had_under_way(self):
        self.open("task-2.txt")
        self.do("begin", "--", T, "task-2.txt")
        self.do("begin", "--", "task-other.txt", seat="w2")
        self.do("end", "--")
        self.assertEqual(self.files(), ["task-other.json"], "another session's stays")
        self.do("begin", "--", T, "task-2.txt")
        self.do("cut", "--")
        self.assertEqual(self.which(T, "task-2.txt"), [T, "task-2.txt"])
        self.assertEqual(self.do("begin", "--"), [])

    def test_what_a_subagent_had_stays_until_the_task_is_closed(self):
        self.do("--agent", "begin", "--", T)
        self.assertEqual(self.rc, 0)
        self.do("begin", "--", T)
        self.do("end", "--")
        self.assertEqual(self.which(), [T], "it may have gone on after the turn, and nothing tells how far")
        self.answer()
        self.do("end", "--", T)
        self.assertEqual(self.files(), [])

    def test_the_stop_hook_puts_what_it_shows_on_record_where_the_mod_ends_it(self):
        self.hook()
        self.assertEqual(self.files() if (self.ws / "state" / hd.FOLDER).exists() else [], [])
        self.hook(SUTANDO_TASK_WATCH_MOD="1")
        self.assertEqual((self.files(), self.which(), self.which(seat="w2")), (["task-1.json"], [], [T]))

    def test_no_session_clears_what_another_left(self):
        self.do("begin", "--", T, seat="w1")
        self.do("end", "--", T, seat="w2")
        self.assertEqual(self.which(seat="w2"), [T], "w2 had nothing of its own to end")
        self.do("begin", "--", T, seat="w2")            # handed over, since w1 is gone
        self.do("end", "--", T, seat="w2")
        self.assertEqual((self.which(seat="w1"), self.which(seat="w2")), ([T], [T]), "still open")
        self.answer()
        self.do("end", "--", T, seat="w2")
        self.assertEqual(self.files(), [])

    def test_all_sessions_starting_at_once_and_one_clearing_away_a_record_another_has_just_listed(self):
        self.open("task-2.txt")
        self.do("begin", "--", T, "task-2.txt", seat="w1")
        real = hd.task_dispositions

        def slow(*a):
            (self.ws / "state" / hd.FOLDER / "task-2.json").unlink()
            return real(*a)
        with mock.patch.object(hd, "task_dispositions", slow):
            self.do("started", seat="w1")
        self.assertEqual((self.rc, self.which(T, "task-2.txt", seat="w1")), (0, [T]))
        with mock.patch.object(hd, "tidy", side_effect=OSError("busy")):
            self.do("begin", "--", "task-2.txt", seat="w1")
            self.do("started", seat="w1")
        self.assertEqual(self.which("task-2.txt", seat="w1"), ["task-2.txt"], "marked before anything else can fail")

    def test_a_clean_up_that_fails_each_time_does_not_undo_the_start(self):
        self.do("begin", "--", T)
        self.open("task-new.txt")
        with mock.patch.object(hd, "tidy", side_effect=OSError("no")):
            for do in (("started",), ("cut", "--", "task-3.txt")):
                self.do(*do)
                self.assertEqual(self.rc, 0, "a 1 here would give every message the warning")
            self.assertEqual(self.which(T, "task-new.txt", "task-3.txt"), [T, "task-3.txt"])

    def test_the_stop_hook_says_so_without_names_when_the_script_cannot_run(self):
        repo = self.ws / "repo"
        (repo / "src").mkdir(parents=True)
        for f in (REPO / "src").iterdir():
            (repo / "src" / f.name).symlink_to(f)
        (repo / "scripts").symlink_to(REPO / "scripts")
        (repo / "src" / "half_done.py").unlink()
        said = self.hook(repo)
        self.assertLess(said.index("may have been cut off in the middle"), said.index("send the letter"))
        self.assertIn(hd.line(["x"]).split(": ", 1)[1].split(". ")[0], said, "and asks for the same")

    def hook(self, repo=REPO, **more):
        env = isolated_child_env(SUTANDO_TEST_MODE="1", SUTANDO_WORKSPACE=str(self.ws), SUTANDO_CORE_SESSION="1",
                                 SUTANDO_STOP_HOOK_WATCHER_GATE="0", **more)
        return json.loads(subprocess.run(["bash", str(repo / "src/check-pending-tasks.sh")], env=env, input="{}",
                                         capture_output=True, text=True, timeout=60).stdout)["reason"]

    def test_a_task_closed_before_the_restart_is_forgotten(self):
        self.open("task-2.txt")
        self.do("cut", "--", T, "task-2.txt")
        self.answer()
        self.do("started")
        self.assertEqual((self.which(T, "task-2.txt"), self.files()), (["task-2.txt"], ["task-2.json"]))

    def test_a_newer_run_of_the_task_and_a_path_are_the_same_work(self):
        self.do("cut", "--", T)
        self.assertEqual(self.which("task-1~~2.txt", "/in/task-1.txt", "task-11.txt"), ["task-1~~2.txt", "/in/task-1.txt"])

    def test_a_record_that_cannot_be_read_counts_as_cut_off(self):
        folder = self.ws / "state" / hd.FOLDER
        folder.mkdir()
        for text in ("{half a rec", "[]", "{}", '{"task": "task-1", "cut": "?"}'):
            with self.subTest(text):
                (folder / "task-1.json").write_text(text)
                self.do("started")
                self.assertEqual(self.which(), [T])
                self.do("end", "--", T)
                self.assertEqual(self.which(), [T], "the task is still open")
        self.answer()
        self.do("end", "--", T)
        self.assertEqual(self.files(), [])

    def test_old_entries_go(self):
        folder = self.ws / "state" / hd.FOLDER
        self.do("cut", "--", T, "task-gone.txt", "task-2.txt")
        (folder / "task-bad.json").write_text("{")
        self.do("started")
        self.assertEqual(len(self.files()), 4, "one that is gone may come back as a newer run")
        for name in self.files():
            os.utime(folder / name, (time.time() - hd.GONE_S - 60,) * 2)
        self.assertEqual(hd.GONE_S, 30 * 24 * 3600)
        self.open("task-2.txt")
        self.answer("task-2.txt")
        self.do("started")
        self.assertEqual(self.files(), ["task-1.json"], "still open, however old")

    def test_a_task_put_back_from_the_archive_finds_its_record(self):
        archive = self.ws / "tasks" / "archive"
        archive.mkdir()
        self.do("cut", "--", T)
        (self.ws / "tasks" / T).rename(archive / T)
        record = self.ws / "state" / hd.FOLDER / "task-1.json"
        os.utime(record, (time.time() - 29 * 24 * 3600,) * 2)
        self.do("started")
        self.do("begin", "--", "task-other.txt")        # the usual clean-up runs here too
        (archive / T).rename(self.ws / "tasks" / T)
        self.assertEqual(self.which(), [T])

    def test_a_task_gone_for_good_leaves_nothing_after_the_30_days(self):
        self.do("cut", "--", T)
        (self.ws / "tasks" / T).unlink()
        os.utime(self.ws / "state" / hd.FOLDER / "task-1.json", (time.time() - hd.GONE_S - 60,) * 2)
        self.open("task-2.txt")
        self.do("begin", "--", "task-2.txt")            # no timer: the next turn on any task clears it away
        self.assertEqual(self.files(), ["task-2.json"])

    def test_a_name_that_is_no_task_and_a_folder_that_cannot_be_written(self):
        self.do("cut", "--", "..", "", "a b.txt", "task-1~~1.txt")
        self.assertEqual(self.files(), [])
        (self.ws / "state" / hd.FOLDER).write_text("a file in its place")
        self.do("cut", "--", T)
        self.assertEqual(self.rc, 1)

    def test_the_mod_says_the_same_sentence(self):
        source = (REPO / "src/agent/claude/task-watch-mod/hooks/register.ts").read_text()
        said = re.search(r"export function cutOffLine.*?return `(.*?)`", source, re.S).group(1)
        self.assertEqual(said.replace("${names.join(', ')}", "a, b"), hd.line(["a", "b"]))
        self.do("cut", "--", T)
        self.assertEqual(" ".join(self.do("line", "--", "/in/task-1.txt", "task-2.txt")), hd.line([T]))

    def test_the_stop_hook_says_it_before_the_task(self):
        self.do("begin", "--", T)
        self.assertNotIn("cut off", self.hook(), "the turn that is about to end works on it")
        self.do("cut", "--", T)
        said = self.hook()
        self.assertLess(said.index(hd.line([T])), said.index("send the letter"))


if __name__ == "__main__":
    unittest.main()
