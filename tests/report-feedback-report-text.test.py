#!/usr/bin/env python3
"""Every way a report is posted uses the one text path, `report_text`."""
import contextlib
import importlib.util
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "skills" / "report-feedback" / "report-feedback.py"
spec = importlib.util.spec_from_file_location("rf_text", SCRIPT)
rf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rf)

VERSIONS = {"sutando": {"version": "1.2.3", "commit": "a" * 40}, "ag2space": {"version": "4.5.6", "commit": "b" * 40}}
VALUE = "ghp_" + "x1" * 12
TITLE = f"Upload fails with {VALUE}"
BODY = f"Open {Path.home()}/notes.txt\napi_key={VALUE}\nThen the upload stops at 40%."


class ReportText(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)
        (self.ws / "state").mkdir()
        for name, value in (("resolve_workspace", self.ws), ("build_versions", VERSIONS),
                            ("read_cloud_auth", ("https://example.test", "t"))):
            p = mock.patch.object(rf, name, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(rf, "post_feedback", return_value=200)
        self.post = p.start()
        self.addCleanup(p.stop)

    def run_cli(self, *args):
        with mock.patch.object(sys, "argv", ["report-feedback.py", *args]), contextlib.redirect_stdout(io.StringIO()):
            rf.main()

    def check_posted(self):
        self.post.assert_called_once()
        sent = self.post.call_args.args[1]
        self.assertNotIn(VALUE, sent["title"] + sent["body"])
        self.assertNotIn(str(Path.home()), sent["body"])
        self.assertTrue(sent["title"].startswith("Upload fails with "))
        self.assertIn("Then the upload stops at 40%.", sent["body"])
        self.assertIn("a" * 40, sent["body"], "the build versions stay readable")

    def test_a_report_filed_directly(self):
        self.run_cli("--title", TITLE, "--body", BODY, "--no-logs")
        self.check_posted()

    def test_a_report_without_a_body(self):
        self.run_cli("--title", TITLE, "--no-logs")
        self.assertNotIn(VALUE, self.post.call_args.args[1]["body"])

    def test_a_parked_report_filed_later(self):
        did = rf.write_draft(self.ws, {"kind": "bug", "severity": "low", "title": TITLE, "body": BODY,
                                       "auto": True, "versions": VERSIONS})
        self.run_cli("--decide", did, "file_no_logs")
        self.check_posted()


if __name__ == "__main__":
    unittest.main()
