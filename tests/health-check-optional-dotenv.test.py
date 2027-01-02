#!/usr/bin/env python3
"""A missing main `.env` is not a failure; one that an app update set aside is a warning.

Run: python3 tests/health-check-optional-dotenv.test.py
"""

from _helpers.hermetic_env import isolate_os_environ

# Before anything reads the environment: no outer credential selector survives.
isolate_os_environ()

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
spec = importlib.util.spec_from_file_location("health_check_dotenv", REPO / "src" / "health-check.py")
hc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hc)


class OptionalDotenv(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo, self.ws = Path(tmp.name) / "repo", Path(tmp.name) / "ws"
        self.repo.mkdir()
        self.ws.mkdir()
        for name, value in (("REPO_DIR", self.repo), ("WORKSPACE_DIR", self.ws)):
            patch = mock.patch.object(hc, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def set_aside(self, build, mtime):
        copy = self.ws / "engine-orphans" / build / "sutando" / ".env"
        copy.parent.mkdir(parents=True)
        copy.write_text("PORT=1\n")
        os.utime(copy, (mtime, mtime))
        return copy

    def test_missing_is_ok(self):
        self.assertEqual(hc.check_dotenv(), {"name": ".env", "status": "ok", "detail": "not present (optional)"})

    def test_missing_after_an_update_set_it_aside_warns_with_the_newest_copy(self):
        newest = self.set_aside("aaa", 2000)
        older = self.set_aside("bbb", 1000)
        got = hc.check_dotenv()
        self.assertEqual(got["status"], "warn")
        self.assertIn(str(newest), got["detail"])
        self.assertNotIn(str(older), got["detail"])

    def failing_stat(self, target, error):
        real = Path.stat

        def stat(path, *args, **kwargs):
            if path == target:
                raise error
            return real(path, *args, **kwargs)

        return mock.patch.object(Path, "stat", stat)

    def test_a_copy_that_disappears_during_the_check_is_skipped(self):
        gone = self.set_aside("aaa", 2000)
        kept = self.set_aside("bbb", 1000)
        with self.failing_stat(gone, FileNotFoundError(2, "gone")):
            got = hc.check_dotenv()
        self.assertEqual(got["status"], "warn")
        self.assertIn(str(kept), got["detail"])
        with self.failing_stat(gone, FileNotFoundError(2, "gone")), self.failing_stat(kept, FileNotFoundError(2, "gone")):
            self.assertEqual(hc.check_dotenv()["status"], "ok")

    def test_an_unreadable_copy_warns_and_a_readable_one_is_still_named(self):
        locked = self.set_aside("aaa", 2000)
        with self.failing_stat(locked, PermissionError(13, "denied")):
            got = hc.check_dotenv()
            self.assertEqual(got["status"], "warn")
            self.assertIn("could not check", got["detail"])
            kept = self.set_aside("bbb", 1000)
            self.assertIn(str(kept), hc.check_dotenv()["detail"])

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "needs a folder it cannot read")
    def test_an_unreadable_folder_warns(self):
        self.set_aside("aaa", 2000)
        root = self.ws / "engine-orphans"
        root.chmod(0)
        self.addCleanup(root.chmod, 0o700)
        self.assertIn("could not check", hc.check_dotenv()["detail"])

    def test_the_advised_place_ends_the_warning(self):
        self.set_aside("aaa", 2000)
        (self.ws / ".env").write_text("PORT=1\n")
        self.assertEqual(hc.check_dotenv()["status"], "ok")

    def test_an_empty_file_is_still_reported(self):
        (self.repo / ".env").write_text("")
        self.assertEqual(hc.check_dotenv()["status"], "empty")

    def test_the_run_uses_this_check_and_no_other_for_dotenv(self):
        source = (REPO / "src" / "health-check.py").read_text()
        self.assertEqual(source.count("checks.append(check_dotenv())"), 1)
        self.assertNotIn('(".env", _resolve_dotenv())', source)


if __name__ == "__main__":
    unittest.main()
