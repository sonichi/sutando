#!/usr/bin/env python3
"""On Windows the local Apple app scripts say that they need a Mac, and start nothing."""
import contextlib
import importlib.util
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "macos-tools" / "scripts"


def _load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class OnWindows(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.mods = {n: _load(n) for n in ("calendar-reader", "reminders", "contacts", "email-sender")}
        self.consent = self.mods["contacts"].consent
        for target in (patch.object(sys, "platform", "win32"),
                       patch.object(self.consent, "state_dir", return_value=self.state)):
            target.start()
            self.addCleanup(target.stop)
        started = patch("subprocess.run", side_effect=AssertionError("started a program"))
        started.start()
        self.addCleanup(started.stop)

    def refused(self, call, code):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as stop:
            call()
        self.assertEqual(stop.exception.code, code)
        self.assertIn("only on a Mac", err.getvalue())
        self.assertNotIn("--owner-asked", err.getvalue())

    def test_consent_does_not_help(self):
        for name, command in (("calendar-reader", ["1"]), ("reminders", ["list"]), ("contacts", ["search", "x"])):
            for flag in ([], ["--owner-asked"]):
                with self.subTest(script=name, flag=flag):
                    self.refused(lambda: self.mods[name].main([name, *command, *flag]), 2)

    def test_mail_is_not_sent(self):
        self.refused(lambda: self.mods["email-sender"].send("a@example.com", "s", "b"), 1)

    def test_other_systems_still_ask_for_consent(self):
        for system in ("darwin", "linux"):
            err = io.StringIO()
            with self.subTest(system=system), patch.object(sys, "platform", system), \
                    patch.object(self.consent, "env_allows", return_value=False), \
                    contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
                self.consent.require_consent("Contacts", ["script"], self.state)
            self.assertIn("--owner-asked", err.getvalue())


if __name__ == "__main__":
    unittest.main()
