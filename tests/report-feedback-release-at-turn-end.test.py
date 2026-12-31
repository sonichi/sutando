#!/usr/bin/env python3
"""A held automatic report goes out when an agent's turn ends, with no installed job; an old one waits for a look."""
import contextlib
import importlib.util
import io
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
listing = _load("old_reports", SKILL / "hooks" / "old-reports.py")
DAY = 86400.0
CORE = {"SUTANDO_CORE_SESSION": "1", "SUTANDO_INSTANCE_ID": ""}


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
        self.assertEqual(args[0][1:], [str(SKILL / "report-feedback.py"), "--apply", "--recent"])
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

    def test_an_old_report_does_not_start_anything(self):
        self.hold(age=3 * DAY + 3700)
        self.assertEqual(self.turn_ends(), 0)
        self.hold("just under three days", age=3 * DAY + 3500)
        self.assertEqual(self.turn_ends(), 1)

    def send(self, *args):
        """The CLI's own release, with the network replaced; the titles that went out."""
        with mock.patch.object(rf, "resolve_workspace", return_value=self.ws), \
                mock.patch.object(rf, "read_cloud_auth", return_value=("https://example.test", "t")), \
                mock.patch.object(rf, "post_feedback", return_value=200) as post, \
                mock.patch.object(sys, "argv", ["report-feedback.py", *args]), \
                contextlib.redirect_stdout(io.StringIO()):
            rf.main()
        return [c.args[1]["title"] for c in post.call_args_list]

    def test_the_automatic_release_leaves_old_reports_and_a_look_sends_them(self):
        old = self.hold("old", age=20 * DAY)
        self.hold("new")
        self.assertEqual(self.send("--apply", "--recent"), ["new"])
        self.assertIsNotNone(rf.load_draft(self.ws, old))
        self.assertEqual(self.send("--apply"), ["old"])

    def test_recording_a_repair_does_not_send_an_old_report(self):
        old = self.hold("old", age=4 * DAY)
        self.hold("new")
        other = self.hold("other", age=60)
        self.assertEqual(self.send("--recovery", other, "started"), ["new"])
        self.assertIsNotNone(rf.load_draft(self.ws, old))

    def test_a_repair_that_failed_just_now_is_not_old(self):
        did = self.hold(age=20 * DAY, state="recovering")
        rf.update_recovery(self.ws, did, "failed")
        self.assertEqual(self.send("--apply", "--recent"), ["bridge broken"])

    def listed(self, env=CORE):
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
            self.assertEqual(listing.main(workspace=self.ws, rf=rf), 0)
        return json.loads(out.getvalue())["hookSpecificOutput"]["additionalContext"] if out.getvalue() else ""

    def test_the_core_is_told_about_old_reports_until_they_are_settled(self):
        self.assertEqual(self.listed(), "")
        self.hold("new")
        did = self.hold("old\none", age=20 * DAY)
        text = self.listed()
        self.assertIn(did, text)
        self.assertIn("old one", text)
        self.assertNotIn("): new", text)
        self.send("--decide", did, "skip")
        self.assertEqual(self.listed(), "")

    def test_only_the_core_is_told_and_only_while_reports_are_on(self):
        self.hold(age=20 * DAY)
        self.assertEqual(self.listed({**CORE, "SUTANDO_INSTANCE_ID": "a" * 32}), "")
        self.assertEqual(self.listed({**CORE, "SUTANDO_CORE_SESSION": ""}), "")
        (self.ws / "state" / "feedback-prefs.json").write_text(json.dumps({"autoReport": False}))
        self.assertEqual(self.listed(), "")

    def test_a_long_list_is_cut_and_a_broken_store_costs_nothing(self):
        for n in range(12):
            self.hold(f"old {n}", age=20 * DAY)
        self.assertIn("and 2 more", self.listed())
        with mock.patch.object(rf, "due_reports", side_effect=RuntimeError("store gone")):
            self.assertEqual(self.listed(), "")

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
