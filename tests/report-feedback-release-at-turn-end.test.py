#!/usr/bin/env python3
"""A held automatic report goes out when an agent's turn ends, with no installed job."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "report-feedback"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


rf = _load("rf_release", SKILL / "report-feedback.py")
hook = _load("apply_clicks_release", SKILL / "hooks" / "apply-clicks.py")


class ReleaseAtTurnEnd(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)
        (self.ws / "state").mkdir()
        (self.ws / "state" / "feedback-prefs.json").write_text(json.dumps({"autoReport": True}))
        self.popen = mock.Mock()
        # Only the hook's own view: building a report starts processes too.
        p = mock.patch.object(hook, "subprocess", SimpleNamespace(Popen=self.popen, DEVNULL=subprocess.DEVNULL))
        p.start()
        self.addCleanup(p.stop)

    def hold(self, title="bridge broken", age=3700.0, state="not_started"):
        did = rf.hold_report(self.ws, {"kind": "bug", "severity": "low", "title": title, "body": "b", "auto": True})
        rec = rf.load_draft(self.ws, did)
        rec["payload"]["recovery"].update(state=state, deadline=time.time() - age + 3600)
        rf.save_draft(self.ws, rec)
        return did

    def turn_ends(self):
        self.assertEqual(hook.main(workspace=self.ws, rf=rf), 0)
        return self.popen.call_count

    def test_a_report_past_its_hour_starts_the_send_step_on_its_own(self):
        self.hold()
        self.assertEqual(self.turn_ends(), 1)
        args, kw = self.popen.call_args
        self.assertEqual(args[0][1:], [str(SKILL / "report-feedback.py"), "--apply"])
        self.assertTrue(kw["start_new_session"], "it outlives the turn that started it")

    def test_nothing_starts_while_nothing_is_due(self):
        self.assertEqual(self.turn_ends(), 0)
        self.hold("still inside its hour", age=60)
        self.hold("being repaired", state="recovering")
        self.assertEqual(self.turn_ends(), 0)

    def test_a_failed_repair_is_due_at_once(self):
        self.hold(age=60, state="failed")
        self.assertEqual(self.turn_ends(), 1)

    def test_a_report_the_owner_is_being_asked_about_waits_for_the_answer(self):
        did = self.hold()
        rf.register_ask(self.ws, did, "bridge broken", "host")
        self.assertEqual(self.turn_ends(), 0)

    def test_a_report_that_stays_due_is_not_tried_every_turn(self):
        self.hold()
        self.turn_ends()
        self.assertEqual(self.turn_ends(), 1)
        stamp = self.ws / "state" / "feedback-release-started"
        os.utime(stamp, (time.time() - 700,) * 2)
        self.assertEqual(self.turn_ends(), 2)

    def test_a_start_that_fails_does_not_cost_the_owners_click(self):
        self.hold()
        self.popen.side_effect = OSError("no process")
        with mock.patch.object(rf, "pending_clicks", return_value=1), \
                mock.patch.object(rf, "apply_clicks") as apply:
            self.turn_ends()
        apply.assert_called_once()

    def test_the_started_step_really_runs(self):
        """A real process, pointed at this workspace, on the path that sends nothing: reports are switched off."""
        did = self.hold()
        (self.ws / "state" / "feedback-prefs.json").write_text(json.dumps({"autoReport": False}))
        started = []

        def start(argv, **kw):
            code = ("import runpy, sys; from pathlib import Path\n"
                    f"sys.path.insert(0, {str(ROOT / 'src')!r}); import workspace_default\n"
                    f"workspace_default.resolve_workspace = lambda *a, **k: Path({str(self.ws)!r})\n"
                    f"sys.argv = {argv[1:]!r}; runpy.run_path({argv[1]!r}, run_name='__main__')\n")
            started.append(subprocess.Popen([argv[0], "-c", code], **kw))

        self.popen.side_effect = start
        self.turn_ends()
        self.assertEqual(started[0].wait(timeout=30), 0)
        self.assertIn("APPLIED", (self.ws / "logs" / "feedback-recovery.log").read_text())
        self.assertTrue((self.ws / "state" / "feedback-drafts" / f"{did}.suppressed").exists())


if __name__ == "__main__":
    unittest.main()
