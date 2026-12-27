#!/usr/bin/env python3
"""Only a run whose options it knows may send the owner a briefing.

Run: python3 tests/morning-briefing-arguments.test.py
"""
import contextlib
import importlib.util
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


class Arguments(unittest.TestCase):
    def setUp(self):
        # A checkout of its own: the script writes to the workspace beside the nearest sutando.config.json.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name).resolve() / "repo"
        shutil.copytree(REPO / "src", self.repo / "src",
                        ignore=lambda _dir, names: [n for n in names if Path(n).suffix != ".py"])
        shutil.copy(REPO / "sutando.config.json", self.repo)
        self.workspace = self.repo / "workspace"
        for name in ("state", "results"):
            (self.workspace / name).mkdir(parents=True)
        # With today's already sent, a version that ignores its options still sends nothing.
        self.sent = self.workspace / "state" / f"morning-briefing-{datetime.now():%Y-%m-%d}.sentinel"
        self.sent.write_text("sent")

    def run_script(self, *args):
        done = subprocess.run([sys.executable, "src/morning-briefing.py", *args], cwd=self.repo, text=True,
                              env={"PATH": os.environ["PATH"], "HOME": str(self.repo.parent), "DO_NOT_TRACK": "1"},
                              capture_output=True, timeout=60)
        self.assertEqual(list((self.workspace / "results").iterdir()), [])
        return done

    def test_help_explains_and_warns_that_a_run_sends(self):
        for option in ("--help", "-h"):
            with self.subTest(option):
                done = self.run_script(option)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertTrue(done.stdout.startswith("usage:"), done.stdout)
                self.assertIn("Running this sends it", " ".join(done.stdout.split()))

    def test_an_option_it_does_not_know_is_refused(self):
        for args in (("--dry-run",), ("--forc",), ("tomorrow",)):
            with self.subTest(args):
                done = self.run_script(*args)
                self.assertEqual((done.returncode, done.stdout), (2, ""), done.stderr)

    def test_force_is_the_only_option(self):
        spec = importlib.util.spec_from_file_location("morning_briefing", REPO / "src" / "morning-briefing.py")
        briefing = importlib.util.module_from_spec(spec)
        with unittest.mock.patch.object(sys, "path", [str(REPO / "src"), *sys.path]):
            spec.loader.exec_module(briefing)
        self.assertEqual(vars(briefing.parse_args([])), {"force": False})
        self.assertEqual(vars(briefing.parse_args(["--force"])), {"force": True})
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as refused:
            briefing.parse_args(["--forc"])
        self.assertEqual(refused.exception.code, 2)

    def test_a_plain_run_still_reaches_the_briefing(self):
        done = self.run_script()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("already generated today", done.stdout)


if __name__ == "__main__":
    unittest.main()
