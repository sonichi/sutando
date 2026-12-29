"""Exercise watcher verdicts and monitor reload decisions without operating on real processes."""
import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import core_monitor_reload as monitor  # noqa: E402
import watcher_identity as watcher  # noqa: E402


class ShellPidChecks(unittest.TestCase):
    def setUp(self):
        self.windows = SimpleNamespace(**vars(os))
        self.windows.name = "nt"
        self.windows.kill = Mock(side_effect=AssertionError("unexpected native probe"))

    def verdict(self, system, seen):
        out = io.StringIO()
        with patch.object(watcher, "os", system), patch.object(watcher, "inspect_pid", return_value=seen), \
                contextlib.redirect_stdout(out):
            rc = watcher.main(["987"])
        return rc, out.getvalue().splitlines()

    def test_unreadable_shell_pid_keeps_the_sentinel_reserved(self):
        seen = watcher.Inspection(False, None, None, "", "no snapshot")
        self.assertEqual(self.verdict(self.windows, seen), (2, ["unknown", "why=no snapshot"]))
        self.windows.kill.assert_not_called()
        unix = SimpleNamespace(name="posix", kill=Mock(side_effect=ProcessLookupError))
        rc, lines = self.verdict(unix, seen)
        self.assertEqual((rc, lines[0]), (0, "dead"))
        unix.kill.assert_called_once_with(987, 0)

        seen = watcher.Inspection(True, True, ["inbox"], "watcher inbox", "")
        self.assertEqual(self.verdict(self.windows, seen), (0, ["watcher", "why=watcher inbox"]))
        self.windows.kill.assert_not_called()

    def test_monitor_with_no_command_line_is_neither_retired_nor_duplicated(self):
        notices = []
        spawn = Mock(side_effect=AssertionError("unexpected start"))
        with tempfile.TemporaryDirectory() as tmp, patch.object(monitor, "os", self.windows), \
                patch.object(watcher, "proc_argv_vector", return_value=None):
            out = str(Path(tmp) / "supervisor.json")
            kwargs = dict(kill=self.windows.kill, say=notices.append)
            self.assertEqual(monitor.retire("sock", "seat", out, "v2", [987], **kwargs), monitor.STAY)
            result = monitor.ensure("sock", "seat", out, "v2", ["monitor"], str(Path(tmp) / "log"),
                                    pgrep=lambda _: [987], spawn=spawn, **kwargs)
            self.assertIsNone(result)
        self.assertEqual(len(notices), 2)
        for notice in notices:
            self.assertIn("987", notice)
            self.assertIn("nothing started", notice)
        self.windows.kill.assert_not_called()
        spawn.assert_not_called()

    def test_missing_argv_is_inconclusive_on_windows_but_unix_can_confirm_exit(self):
        with patch.object(monitor, "os", self.windows):
            self.assertEqual(monitor._argv(987, read=lambda _: ["other"]), ["other"])
            with self.assertRaisesRegex(monitor.Indeterminate, "987"):
                monitor._argv(987, read=lambda _: [])
        unix = SimpleNamespace(name="posix", kill=Mock(side_effect=ProcessLookupError))
        with patch.object(monitor, "os", unix):
            self.assertIsNone(monitor._argv(987, read=lambda _: None))
        unix.kill.assert_called_once_with(987, 0)


if __name__ == "__main__":
    unittest.main()
