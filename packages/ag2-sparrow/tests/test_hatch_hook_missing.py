"""The scheduled run tells the agent once that its wake hook does not run, and never twice for one stop."""
from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ag2_sparrow.adapters.hatch import cli, keepalive  # noqa: E402

AGENT = "@owner-muse.agent:hs.test"


class HookMissing(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.marker = self.state / "installed-script.sha256"
        self.enterContext(mock.patch.object(cli, "installed_marker_path", lambda: self.marker))
        self.cfg = {"AGENT_MXID": AGENT, "STATE_DIR": str(self.state), "GATEWAY_INSTANCE": "",
                    "REPLY_COMMAND": "/opt/muse/bin/ag2-sparrow-hatch"}
        self.now = time.time()

    def ran(self, ago):
        cli.hook_run_path(self.state).write_text(f"{self.now - ago} sha\n")

    def installed(self, ago):
        self.marker.write_text("sha\n")
        os.utime(self.marker, (self.now - ago, self.now - ago))

    def said(self, now=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            keepalive._say_hook_missing(self.cfg, self.now if now is None else now)
        self.assertEqual(err.getvalue(), "")
        return out.getvalue()

    def test_a_hook_that_runs_is_not_mentioned(self):
        self.ran(30)
        self.assertEqual(self.said(), "")

    def test_nothing_is_said_before_an_install(self):
        self.assertEqual(self.said(), "")

    def test_a_stopped_hook_is_told_once_with_the_command_and_the_stop_rule(self):
        self.ran(3600)
        line = self.said()
        self.assertEqual(line.count("\n"), 1)
        self.assertTrue(line.startswith(keepalive.HOOK_MISSING))
        self.assertIn(f"`/opt/muse/bin/ag2-sparrow-hatch setup --mxid {AGENT}`", line)
        self.assertIn("there but switched off, switch it on", line)  # setup calls a disabled hook registered
        self.assertIn("If your host refuses, stop there", line)
        for later in (900, 1800, 86400):
            self.assertEqual(self.said(self.now + later), "")

    def test_a_hook_that_ran_again_and_stopped_again_is_told_again(self):
        self.ran(7200)
        self.assertTrue(self.said())
        self.ran(3600)
        self.assertTrue(self.said())

    def test_a_hook_that_never_ran_is_told_once_also_after_setup_was_repeated(self):
        self.installed(3600)
        self.assertTrue(self.said())
        self.installed(0)
        self.assertEqual(self.said(self.now + 3600), "")

    def test_an_unwritable_mark_never_fails_the_run_and_says_nothing_to_the_agent(self):
        self.ran(3600)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "_write", side_effect=OSError("full")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            keepalive._say_hook_missing(self.cfg, self.now)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("NOTE hook missing", err.getvalue())

    def test_the_task_allows_that_one_line_and_nothing_else(self):
        text = keepalive.render_task("ag2-sparrow-hatch")
        self.assertIn(f"starting with {keepalive.HOOK_MISSING}, do what that line says, once", text)
        self.assertIn("Change nothing else, retry nothing, and post nothing anywhere", text)

    def test_whoever_registers_the_task_is_given_the_same_rule(self):
        self.assertIn(keepalive.TASK_RULE, keepalive.register_step(self.cfg))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                mock.patch.object(keepalive, "last_keepawake", return_value=None):
            cli._keepalive_facts(self.cfg)
        self.assertIn(f"instruction: {keepalive.TASK_RULE}", out.getvalue())


if __name__ == "__main__":
    unittest.main()
