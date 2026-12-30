"""Status acknowledgement startup with local claim files and no live transport."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "status-ack" / "scripts"))
import status_ack as runner  # noqa: E402


class Runner(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)
        self.windows = SimpleNamespace(name="nt", getpid=lambda: 10, kill=Mock(side_effect=AssertionError))

    def test_a_second_runner_skips_recovery_until_the_holder_closes(self):
        settings = runner.Settings(True, {}, poll_s=0)
        reports = []
        with runner.runner_lock(self.ws), patch.object(runner, "try_lock_fd", wraps=runner.try_lock_fd) as take, \
                patch.object(runner, "recover", side_effect=AssertionError), \
                patch.object(runner, "run_once", side_effect=AssertionError):
            runner.serve(self.ws, settings_fn=lambda: settings, passes=1, emit=reports.append)
            take.assert_called_once()
        self.assertIn("another runner", reports[0]["skipped"]["*"])
        with runner.runner_lock(self.ws) as current:
            self.assertIsNotNone(current)
            self.assertIsNone(runner.runner_lock(self.ws))

    def test_failed_windows_lock_is_closed_and_reported(self):
        with patch.object(runner, "os", self.windows), \
                patch.object(runner, "try_lock_fd", side_effect=OSError("lock error")) as attempt:
            with self.assertRaisesRegex(OSError, "lock error"):
                runner.runner_lock(self.ws)
        with self.assertRaises(OSError):
            os.fstat(attempt.call_args.args[0])
        with runner.runner_lock(self.ws) as current:
            self.assertFalse(current.closed)

    def test_only_a_confirmed_exit_settles_an_unpublished_claim(self):
        cases = {11: True, 12: None, 13: False, 14: False}
        results = self.ws / "results"
        results.mkdir()
        for pid in cases:
            key = f"ack:task-{pid}:initial"
            self.assertTrue(runner.ack_claim.claim(self.ws, key, runner.HOLDER, pid=pid, via=f"notice-{pid}.txt"))
        (results / "notice-14.txt").write_bytes(b"already published")
        with patch.object(runner, "os", self.windows), patch.object(runner, "pid_alive", side_effect=cases.__getitem__):
            self.assertEqual(runner.recover(self.ws), [("ack:task-13:initial", "unknown")])
            self.assertEqual(runner.recover(self.ws), [])
        for pid in cases:
            expected = "unknown" if pid == 13 else "claimed"
            self.assertEqual(runner.ack_claim.state(self.ws, f"ack:task-{pid}:initial"), expected)
        self.assertEqual((results / "notice-14.txt").read_bytes(), b"already published")
        self.windows.kill.assert_not_called()

    def test_only_a_positive_integer_reaches_the_native_probe(self):
        with patch.object(runner, "os", self.windows), patch.object(runner, "pid_alive", return_value=None) as probe:
            for pid in (None, False, True, "123", -1, 0):
                self.assertFalse(runner._pid_alive(pid))
            self.assertTrue(runner._pid_alive(123))
            probe.assert_called_once_with(123)


if __name__ == "__main__":
    unittest.main()
