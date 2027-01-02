#!/usr/bin/env python3
"""Protect the offline comparison against missing, partial and skipped runs."""
from contextlib import redirect_stdout
import importlib.util
import io
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("sparrow_xloop", ROOT / "scripts/sparrow-xloop.py")
loop = importlib.util.module_from_spec(spec)
spec.loader.exec_module(loop)


class Comparison(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name).resolve() / "baseline"
        self.merge = self.base.parent / "candidate"
        self.suite = "tests/sample.test.py"
        self.cases = ("Example.test_one", "Example.test_two")
        for root in (self.base, self.merge):
            (root / self.suite).parent.mkdir(parents=True)
            (root / self.suite).write_text(
                'import unittest\nclass Example(unittest.TestCase):\n'
                '    def test_one(self): pass\n    def test_two(self): pass\n'
                'unittest.main()\n')
        selected = patch.object(loop, "CASES", (("Fixture", self.suite, self.cases),))
        selected.start()
        self.addCleanup(selected.stop)

    def check(self, status, row):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(loop.compare(self.base, self.merge), status)
        self.assertIn(f"| Fixture | 2 | {row} |", out.getvalue())
        self.assertNotIn("private-output", out.getvalue())

    def test_both_revisions_must_run(self):
        self.check(0, "pass | pass")
        (self.base / self.suite).unlink()
        self.check(1, "missing | pass")
        (self.merge / self.suite).write_text('raise RuntimeError("private-output")')
        self.check(1, "missing | failed")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(loop.compare(self.base, self.base), 1)

    def test_a_skipped_empty_or_mismatched_run_cannot_pass(self):
        target = self.merge / self.suite
        original = target.read_text()
        target.write_text(original.replace("test_two(self): pass", 'test_two(self): self.skipTest("reason")'))
        self.check(1, "pass | invalid")
        target.write_text('print("private-output")')
        self.check(1, "pass | invalid")
        target.write_text(original.replace("test_two", "test_other").replace("main()", "main(argv=['test'])"))
        self.check(1, "pass | invalid")

    def test_package_case_uses_isolated_environment_even_on_timeout(self):
        suite = "packages/ag2-sparrow/tests/sample.py"
        target = self.base / suite
        target.parent.mkdir(parents=True)
        target.touch()
        with patch.object(loop.subprocess, "run", side_effect=subprocess.TimeoutExpired("test", 45)) as run:
            self.assertEqual(loop.measure(self.base, suite, self.cases), "unavailable")
        self.assertIn("sample.Example.test_one", run.call_args.args[0])
        env = run.call_args.kwargs["env"]
        self.assertEqual(env["SUTANDO_TELEMETRY"], "0")
        self.assertEqual(env["DO_NOT_TRACK"], "1")
        self.assertNotIn("GITHUB_STEP_SUMMARY", env)

    def test_workflow_compares_pr_revisions_read_only(self):
        workflow = (ROOT / ".github/workflows/sparrow-xloop.yml").read_text()
        for pin in ("pull_request:", "contents: read", "ref: ${{ github.event.pull_request.base.sha }}",
                    "ref: ${{ github.sha }}", "ubuntu-24.04", 'SUTANDO_TELEMETRY: "0"',
                    'sparrow-xloop.py baseline candidate >> "$GITHUB_STEP_SUMMARY"'):
            self.assertIn(pin, workflow)
        self.assertEqual(workflow.count("persist-credentials: false"), 2)
        self.assertNotIn("pull_request_target", workflow)


if __name__ == "__main__":
    unittest.main()
