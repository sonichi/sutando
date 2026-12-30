"""Exercise outbound scheduling without a gateway, credentials or delivery I/O."""
import importlib
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.append(str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import hermetic_env, isolate_os_environ  # noqa: E402

isolate_os_environ()
from ag2_sparrow import result_publish  # noqa: E402

linux = unittest.skipUnless(sys.platform == "linux", "Linux inotify")


@unittest.skipUnless(sys.platform in ("darwin", "linux"), "kqueue or inotify")
class ResultsWatcher(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.results = root / "results"
        env = hermetic_env(
            AGENT_CONNECT_RESULT_DIR=str(self.results), AGENT_CONNECT_TASK_DIR=str(root / "tasks"),
            AGENT_CONNECT_STATE_DIR=str(root / "state"), REMOTE_TASK_URL="http://127.0.0.1:9",
            REMOTE_TASK_TOKEN="dummy", REMOTE_OUTBOUND_SCAN_S="60",
        )
        environment = patch.dict(os.environ, env, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.bridge = importlib.reload(importlib.import_module("ag2_sparrow.remote_gateway_bridge"))
        self.wake = self.bridge._OUTBOUND_WAKE
        self.watcher = self.worker = None
        self.addCleanup(self.shutdown)

    def shutdown(self):
        self.bridge._OUTBOUND_STOP.set()
        self.wake.set()
        for thread in (self.watcher, self.worker):
            if thread:
                thread.join(3)
                self.assertFalse(thread.is_alive())

    def expect_wake(self):
        self.assertTrue(self.wake.wait(3), "missing results-directory wake")
        self.wake.clear()

    def start(self):
        self.assertEqual(self.bridge.OUTBOUND_WATCHER, "auto")
        self.watcher = self.bridge._start_results_watcher()
        self.assertIsNotNone(self.watcher)
        self.expect_wake()  # registration covers already published results

    def test_atomic_publish_and_idle_shutdown(self):
        result_publish.publish_text(self.results / "task-earlier.txt", "earlier")
        target = self.results / "task-live.txt"
        staged = result_publish.stage_text(target, "ready")
        self.start()
        result_publish.publish_staged(staged, target)
        self.expect_wake()

    def test_off(self):
        os.environ["REMOTE_OUTBOUND_WATCHER"] = "off"
        self.assertIsNone(importlib.reload(self.bridge)._start_results_watcher())

    @linux
    def test_only_final_results_wake_on_close(self):
        self.start()
        for name in ("task-test.txt.tmp", "task-a.json", "unrelated.log", ".task-a.txt"):
            (self.results / name).write_text("noise")
        (self.results / "subdir").mkdir()
        (self.results / "subdir").rename(self.results / "task-dir.txt")
        with (self.results / "proactive-test.txt").open("w") as out:
            out.write("ready")
            out.flush()
            self.assertFalse(self.wake.wait(0.1))
        self.expect_wake()
        (self.results / "legacy-id.txt").write_text("ready")
        self.expect_wake()

    @linux
    def test_directory_replacement_rearms(self):
        self.start()
        self.results.rename(self.results.with_name("old"))
        self.expect_wake()
        result_publish.publish_text(self.results / "task-during-gap.txt", "ready")
        self.expect_wake()
        result_publish.publish_text(self.results / "task-after.txt", "ready")
        self.expect_wake()

    @linux
    def test_overflow_after_publish_still_rebuilds(self):
        from ag2_sparrow import _linux_results_watch as watcher
        moved = watcher._EVENT.pack(1, watcher._IN_MOVED_TO, 0, 16) + b"task-a.txt".ljust(16, b"\0")
        overflow = watcher._EVENT.pack(-1, watcher._IN_Q_OVERFLOW, 0, 0)
        self.assertEqual(watcher._batch(moved + overflow), (True, True))

    @linux
    def test_registration_failure_preserves_errno_and_never_signals_ready(self):
        from ag2_sparrow import _linux_results_watch as watcher
        ready = threading.Event()
        with self.assertRaises(FileNotFoundError):
            watcher.watch(self.results / "missing", threading.Event(), ready.set)
        self.assertFalse(ready.is_set())

    @linux
    def test_degraded_watch_keeps_periodic_scan_and_stops_in_backoff(self):
        from ag2_sparrow import _linux_results_watch as watcher
        degraded, scanned = threading.Event(), threading.Event()
        bridge = self.bridge
        bridge.OUTBOUND_SCAN_S = 0.03
        bridge._log = lambda line: degraded.set() if "watcher degraded" in line else None
        bridge._outbound_cycle = lambda *_: scanned.set()
        with patch.object(watcher, "watch", side_effect=OSError("inotify unavailable")):
            self.watcher = bridge._start_results_watcher()
            self.assertTrue(degraded.wait(2))
            self.worker = bridge._start_outbound_worker(set())
            self.assertTrue(scanned.wait(2))
            self.shutdown()


if __name__ == "__main__":
    unittest.main()
