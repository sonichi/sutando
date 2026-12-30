#!/usr/bin/env python3
"""ensure-cron-room: a repo .env that cannot be read is "no credential", said in one plain line.

The script exits as it does when there is no credential, and the line names the file and the
kind of error, never anything the file holds.

Run: python3 tests/ensure-cron-room-unreadable-env.test.py
"""
from _helpers.hermetic_env import isolate_os_environ

# Before anything below reads the environment: no outer credential selector survives.
isolate_os_environ()

import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "skills" / "schedule-crons" / "ensure-cron-room.py"
SECRET = "do-not-print-this"


def load():
    spec = importlib.util.spec_from_file_location("ensure_cron_room_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class UnreadableEnv(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.env = self.repo / ".env"
        self.env.write_text(f"REMOTE_TASK_TOKEN=https://gateway.example.invalid|{SECRET}\n")
        self.crons = self.repo / "crons.json"
        self.crons.write_text(json.dumps([{"name": "a", "room": "auto"}]))
        self.mod = load()

    def run_main(self, refuse=None):
        real = open

        def opener(path, *a, **k):
            if refuse is not None and str(path) == str(self.env):
                raise refuse
            return real(path, *a, **k)

        out, err = io.StringIO(), io.StringIO()
        argv = ["ensure-cron-room.py", "--crons-file", str(self.crons), "--repo", str(self.repo), "--dry-run"]
        with mock.patch.object(sys, "argv", argv), mock.patch("builtins.open", opener), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = self.mod.main()
        return code, out.getvalue(), err.getvalue()

    def test_control_a_readable_env_is_used(self):
        code, out, _ = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("would-create", out)

    def test_a_refused_read_is_one_plain_line_and_the_no_credential_exit(self):
        for error in (PermissionError(13, "Permission denied"), OSError(5, "Input/output error")):
            code, out, err = self.run_main(refuse=error)
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(out, f"ensure-cron-room: cannot read {self.env} ({type(error).__name__})"
                                  " — skipping, no rooms created.\n")
            self.assertNotIn(SECRET, out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
