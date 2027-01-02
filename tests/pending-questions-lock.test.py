#!/usr/bin/env python3
"""The pending-questions lock ends with the process that holds it, and still keeps two writers apart,
also when one of them is an older copy of the skill that takes a folder. Real processes."""
import importlib
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO / "src"), str(REPO / "skills" / "pending-questions" / "scripts")]
ledger = importlib.import_module("pending_questions_ledger")

HEAD = f"import sys, time, os, signal\nsys.path[:0] = {sys.path[:2]!r}\nfrom pathlib import Path\n"
# What an older copy does, word for word where it matters.
OLDER = """
def under_lock(lock, fn):
    end = time.monotonic() + 30
    while True:
        try:
            lock.mkdir()
            break
        except FileExistsError:
            if time.monotonic() >= end:
                raise SystemExit("older copy: no lock")
            time.sleep(0.002)
    try:
        return None, fn()
    finally:
        lock.rmdir()
"""
NEWER = "\nfrom pending_questions_ledger import under_lock\n"
HOLD = """
def hold():
    print("held", flush=True)
    time.sleep(60)
under_lock(Path(sys.argv[1]), hold)
"""
# Each turn reads a number, waits, and writes it plus one: two writers at once lose a turn.
COUNT = """
count = Path(sys.argv[2])
def turn():
    n = int(count.read_text())
    time.sleep(0.002)
    count.write_text(str(n + 1))
for _ in range(int(sys.argv[3])):
    err, _none = under_lock(Path(sys.argv[1]), turn)
    assert err is None, err
"""


class Lock(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.lock = Path(folder.name) / "state" / "questions.lock"
        self.lock.parent.mkdir()

    def run_child(self, code, *args, **kwargs):
        child = subprocess.Popen([sys.executable, "-B", "-c", HEAD + code, str(self.lock), *map(str, args)],
                                 text=True, stdin=subprocess.DEVNULL, **kwargs)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        return child

    def holder(self, code):
        child = self.run_child(code + HOLD, stdout=subprocess.PIPE)
        self.addCleanup(child.stdout.close)
        self.assertEqual(child.stdout.readline(), "held\n")
        return child

    def save(self, wait=10.0):
        ran = []
        with mock.patch.object(ledger, "LOCK_WAIT_SEC", wait):
            err, _none = ledger.under_lock(self.lock, lambda: ran.append(1))
        self.assertEqual(bool(ran), err is None)
        return err

    def test_a_holder_that_is_stopped_or_killed_leaves_no_lock(self):
        for sig in (signal.SIGTERM, signal.SIGKILL):
            with self.subTest(sig):
                child = self.holder(NEWER)
                self.assertIn("another writer may be running", self.save(wait=0.3))
                child.send_signal(sig)
                self.assertEqual(child.wait(), -sig)
                began = time.monotonic()
                self.assertIsNone(self.save())
                self.assertLess(time.monotonic() - began, ledger.LEFT_BEHIND_WAIT_SEC, "it waited as for an older copy")
                self.assertFalse(self.lock.exists())

    def test_the_file_update_goes_through_after_a_killed_one_too(self):
        path = self.lock.with_name("questions.md")
        self.lock = ledger.lock_path(path)
        child = self.holder(NEWER)
        with mock.patch.object(ledger, "LOCK_WAIT_SEC", 0.3):
            self.assertIn("the file is untouched", ledger.update(path, lambda _old: "no"))
        self.assertFalse(path.exists())
        child.kill()
        child.wait()
        self.assertIsNone(ledger.update(path, lambda old: old + "a"))
        self.assertEqual(path.read_text(), "a")

    def test_live_writers_keep_each_other_out(self):
        """Two of this version, then with an older copy among them."""
        for writers in ((NEWER, NEWER), (NEWER, NEWER, OLDER), (NEWER, OLDER, OLDER)):
            with self.subTest(older=writers.count(OLDER)):
                count = self.lock.with_name("count")
                count.write_text("0")
                children = [self.run_child(code + COUNT, count, 60) for code in writers]
                self.assertEqual([child.wait(120) for child in children], [0] * len(writers))
                self.assertEqual(count.read_text(), str(60 * len(writers)))
                self.assertFalse(self.lock.exists())

    def test_an_older_copy_that_holds_the_folder_is_waited_for(self):
        child = self.holder(OLDER)
        self.assertIn("could not acquire", self.save(wait=0.3))
        with mock.patch.object(ledger, "LEFT_BEHIND_WAIT_SEC", 0.1):    # long enough to look, but the folder is young
            self.assertIn("could not acquire", self.save(wait=0.5))
        self.assertTrue(self.lock.is_dir(), "its folder stays")
        child.kill()

    def test_a_folder_an_older_copy_left_long_ago_is_taken_away(self):
        self.lock.mkdir()
        hours_ago = time.time() - 4 * 3600
        os.utime(self.lock, (hours_ago, hours_ago))
        self.assertIsNone(self.save())
        self.assertEqual([p.name for p in self.lock.parent.iterdir()], ["questions.lock.held"])

    def test_a_new_folder_under_the_name_of_an_old_one_is_put_back(self):
        self.lock.mkdir()
        seen = os.lstat(self.lock)
        self.lock.rename(self.lock.with_name("gone"))       # its inode stays in use, so the next folder has another
        self.lock.mkdir()
        fresh = os.lstat(self.lock).st_ino
        ledger._drop_left_behind(self.lock, seen)
        self.assertEqual(os.lstat(self.lock).st_ino, fresh)

    def test_where_no_write_bit_is_kept_a_save_still_takes_its_folder_away(self):
        """As on Windows: the folder looks like an older copy's, and is known by its inode."""
        with mock.patch.object(ledger, "OUR_FOLDER_MODE", 0o755):
            for _ in range(3):
                self.assertIsNone(self.save(wait=0.3))
                self.assertFalse(self.lock.exists())

    def test_a_folder_that_is_not_the_one_it_made_stays(self):
        def another():
            self.lock.rename(self.lock.with_name("gone"))
            self.lock.mkdir()
        self.assertEqual(ledger.under_lock(self.lock, another), (None, None))
        self.assertTrue(self.lock.is_dir())

    def test_a_left_over_folder_of_ours_that_cannot_be_removed_ends_in_a_refusal(self):
        """Its maker is gone, but the folder is not empty, or the system refuses: no write, and an end to the wait."""
        def refused_in_time():
            began = time.monotonic()
            err = self.save(wait=0.3)               # also checks that the write did not run
            took = time.monotonic() - began
            self.assertIn("could not acquire", err or "")
            self.assertIn(f"rmdir '{self.lock}'", err)
            self.assertGreaterEqual(took, 0.3)
            self.assertLess(took, 5)
            self.assertTrue(self.lock.is_dir())

        self.lock.mkdir()
        inside = self.lock / "note"
        inside.write_text("mine")
        self.lock.chmod(ledger.OUR_FOLDER_MODE)
        self.addCleanup(lambda: self.lock.exists() and self.lock.chmod(0o755))
        with self.subTest("not empty"):
            refused_in_time()
            self.assertEqual(inside.read_text(), "mine")
        self.lock.chmod(0o755)
        inside.unlink()
        self.lock.chmod(ledger.OUR_FOLDER_MODE)
        with self.subTest("removal refused"), mock.patch.object(ledger.os, "rmdir", side_effect=PermissionError):
            refused_in_time()
        self.assertIsNone(self.save(), "once it can be removed, the next save goes through")
        self.assertFalse(self.lock.exists())

    def test_the_error_says_what_stands_in_the_way(self):
        hour = 3600
        for name, age, words in (("a folder", 0, "has been there for 0 minutes"), ("one from the future", -hour, "is dated in the future")):
            with self.subTest(name):
                self.lock.mkdir()
                os.utime(self.lock, (time.time() - age,) * 2)
                err = self.save(wait=0.2)
                self.assertIn(words, err)
                self.assertIn(f"rmdir '{self.lock}'", err)
                self.lock.rmdir()
        self.lock.write_text("mine")
        self.lock.chmod(0o444)
        os.utime(self.lock, (time.time() - 4 * hour,) * 2)
        with mock.patch.object(ledger, "LEFT_BEHIND_WAIT_SEC", 0.05):
            self.assertIn("is no folder", self.save(wait=0.3))
        self.assertEqual(self.lock.read_text(), "mine")

    def test_a_lock_that_cannot_be_opened_or_made_is_the_usual_error(self):
        held = Path(f"{self.lock}.held")
        held.mkdir()
        err = self.save(wait=0.2)
        self.assertIn("could not acquire", err)
        self.assertIn(f"'{held}' can't be opened (IsADirectoryError)", err)
        held.rmdir()
        with mock.patch.object(ledger.os, "mkdir", side_effect=PermissionError):
            self.assertIn(f"'{self.lock}' can't be made (PermissionError)", self.save(wait=0.2))
        with self.assertRaises(PermissionError):
            ledger.under_lock(self.lock, mock.Mock(side_effect=PermissionError))    # the write's own error is not the lock's

    def test_what_the_write_raises_frees_the_lock(self):
        with self.assertRaises(ZeroDivisionError):
            ledger.under_lock(self.lock, lambda: 1 / 0)
        self.assertIsNone(self.save(wait=0.3))


if __name__ == "__main__":
    unittest.main()
