#!/usr/bin/env python3
"""The health check names a folder in which the chat bridges cannot note a send, and so send nothing.

Run: python3 tests/health-check-message-marks.test.py
"""
from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import errno
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))
spec = importlib.util.spec_from_file_location("health_check_marks", SRC / "health-check.py")
hc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hc)
import file_lock  # noqa: E402
import proactive_recovery  # noqa: E402


class MessageMarks(unittest.TestCase):
    def test_each_state(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(hc, "WORKSPACE_DIR", Path(d)):
            (Path(d) / "results").mkdir()
            with mock.patch.object(proactive_recovery.os, "link", side_effect=OSError(errno.ENOTSUP, "Operation not supported")):
                row = hc.check_message_marks()
            self.assertEqual((row["status"], "second way" in row["detail"], "wait" in row["detail"]), ("warn", True, True))
            self.assertEqual(list((Path(d) / "results").iterdir()), [])
            with mock.patch.object(file_lock, "lock_fd", side_effect=OSError(errno.ENOLCK, "No locks available")):
                row = hc.check_message_marks()
            self.assertEqual((row["status"], row["detail"].startswith("not sure"), "send as usual" in row["detail"]), ("warn", True, True))
            (Path(d) / "results").rmdir()
            self.assertEqual(hc.check_message_marks()["status"], "ok", "no results folder")
            (Path(d) / "results").mkdir()
            self.assertEqual((hc.check_message_marks()["status"], list((Path(d) / "results").iterdir())), ("ok", []))
            for effect, words in (({"side_effect": OSError(errno.EIO, "Input/output error")}, ("Input/output error", "send nothing", "up to a day", "undelivered")),
                                  ({"return_value": False}, ("cannot flush folders", "send as usual", "may come twice"))):
                with mock.patch.object(proactive_recovery, "flush_folder", **effect):
                    row = hc.check_message_marks()
                self.assertEqual((row["name"], row["status"]), ("message-marks", "warn"))
                for word in words:
                    self.assertIn(word, row["detail"])

    def test_it_is_one_of_the_checks(self):
        self.assertIn("checks.append(check_message_marks())", (SRC / "health-check.py").read_text())


if __name__ == "__main__":
    unittest.main()
