#!/usr/bin/env python3
"""scripts/slow_test_files.py, and the step of ci.yml that tells it which test files a pull request touches.

Run: python3 tests/slow-test-files.test.py
"""
from __future__ import annotations

import contextlib
import io
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

import _helpers  # noqa: F401 - a temp folder of its own

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
import slow_test_files as stf  # noqa: E402

CI = (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")


class Judge(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.dir)
        Path("tests").mkdir()

    def run_it(self, times: dict, changed="", table="100 tests/old.test.py\n# 3 tests/x.test.py\n20 tests/quick.test.py\n"):
        """(exit, the annotation lines) for {path: seconds, None for one that left no time}."""
        Path("files").write_text("".join(f"{p}\n" for p in times))
        for n, (path, took) in enumerate(times.items(), 1):
            if not Path(path).exists():
                Path(path).write_text("x\n")
            if took is not None:
                Path(f"{n}.time").write_text(f"{took}\n")
        Path("costs.txt").write_text(table)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.dict(os.environ, {"CHANGED_TESTS": changed}):
            code = stf.main([".", "costs.txt"])
        return code, out.getvalue().splitlines()

    def test_a_quick_leg_says_nothing(self):
        self.assertEqual(self.run_it({"tests/a.test.py": 90, "tests/b.test.py": None}, "tests/a.test.py"), (0, []))

    def test_a_slow_file_nobody_touched_is_a_warning_however_slow(self):
        code, said = self.run_it({"tests/old.test.py": 241, "tests/a.test.py": 91}, "tests/other.test.py src/x.py")
        self.assertEqual((code, len(said)), (0, 2))
        self.assertTrue(said[0].startswith("::warning file=tests/old.test.py,title=Slow test file::tests/old.test.py took 241 s;"), said)
        self.assertIn("python-suite-costs.txt: 100 s.", said[0])
        self.assertIn("python-suite-costs.txt: not in the table.", said[1])
        for line in said:
            self.assertIn("make it faster or split it", line)

    def test_a_push_fails_nobody(self):
        self.assertEqual(self.run_it({"tests/a.test.py": 239})[0], 0)

    def test_a_changed_file_fails_only_over_the_bound(self):
        for took, code, kind in ((160, 0, "::warning"), (161, 1, "::error")):
            with self.subTest(took):
                got, said = self.run_it({"tests/a.test.py": took}, "tests/a.test.py")
                self.assertEqual((got, said[0].split(" ")[0]), (code, kind))
                self.assertIn("This pull request adds or changes it", said[0])
                self.assertEqual("put its time into the cost table" in said[0], bool(code))

    def test_one_that_normally_takes_a_minute_passes_on_the_slowest_runner(self):
        self.assertGreaterEqual(stf.FAIL_S, 60 * 2.6)
        self.assertEqual(self.run_it({"tests/a.test.py": round(60 * 2.6)}, "tests/a.test.py")[0], 0)

    def test_a_file_the_table_has_as_slow_does_not_fail_who_changes_it(self):
        self.assertEqual(self.run_it({"tests/old.test.py": 200}, "tests/old.test.py")[0], 0)
        self.assertEqual(self.run_it({"tests/quick.test.py": 200}, "tests/quick.test.py")[0], 1, "it got slow just now")

    def test_a_file_that_only_runs_a_changed_one_counts_as_changed(self):
        Path("tests/wrap.test.py").write_text('run(PACKAGE / "tests" / "test_owner.py")\n')
        Path("tests/long.test.py").write_text("# like test_owner.py\n" + "x\n" * stf.WRAPPER_LINES)
        code, said = self.run_it({"tests/wrap.test.py": 200, "tests/long.test.py": 200}, "packages/p/tests/test_owner.py")
        self.assertEqual((code, [line.split(" ")[0] for line in said]), (1, ["::error", "::warning"]))

    def test_a_file_that_cannot_be_read_is_not_changed(self):
        self.assertFalse(stf.is_changed("tests/gone.test.py", ["tests/a.test.py"]))

    def test_usage(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(stf.main([]), 2)


class Workflow(unittest.TestCase):
    def test_the_parts_of_a_split_suite_name_it(self):
        parts = list((REPO / "tests").glob("*-part[0-9]*.test.py"))
        self.assertTrue(parts)
        for part in parts:
            base = re.sub(r"-part\d+\.test\.py$", ".test.py", part.name)
            with self.subTest(part.name):
                self.assertTrue(stf.is_changed(str(part), [f"tests/{base}"]))

    def test_the_step_lists_the_test_files_a_pull_request_adds_or_changes(self):
        start = CI.index("      - name: Which Python test files does the diff touch?\n")
        body = textwrap.dedent(re.match(r"(?:.*\n)*?        run: \|\n((?:          .*\n|\n)+)", CI[start:]).group(1))
        d = Path(tempfile.mkdtemp())
        git = lambda *a: subprocess.run(["git", "-C", str(d / "pr"), "-c", "user.name=t", "-c", "user.email=t@t", *a],  # noqa: E731
                                        check=True, capture_output=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(d / "pr")], check=True)
        for name in ("tests/changed.test.py", "tests/gone.test.py", "tests/same.test.py", "packages/p/tests/test_pkg.py", "src/a.py"):
            (d / "pr" / name).parent.mkdir(parents=True, exist_ok=True)
            (d / "pr" / name).write_text("1\n")
        git("add", "-A"), git("commit", "-qm", "base")
        subprocess.run(["git", "clone", "-q", "--bare", str(d / "pr"), str(d / "origin")], check=True)
        git("remote", "add", "origin", str(d / "origin")), git("checkout", "-qb", "work")
        for name in ("tests/changed.test.py", "tests/new.test.py", "packages/p/tests/test_pkg.py", "src/a.py", "tests/test.txt"):
            (d / "pr" / name).write_text("2\n")
        (d / "pr" / "tests/gone.test.py").unlink()
        git("add", "-A"), git("commit", "-qm", "work")
        for event, want in (("pull_request", ["packages/p/tests/test_pkg.py", "tests/changed.test.py", "tests/new.test.py"]), ("push", [])):
            with self.subTest(event):
                out = d / f"out-{event}"
                subprocess.run(["bash", "-c", body], cwd=d / "pr", check=True, capture_output=True,
                               env={**os.environ, "BASE_REF": "main", "EVENT": event, "GITHUB_OUTPUT": str(out)})
                key, _, value = out.read_text().strip("\n").partition("=")
                self.assertEqual((key, value.split()), ("tests", want))

    def test_the_legs_get_the_list_and_report_through_the_script(self):
        job = CI[CI.index("\n  python-standalone-tests:\n"):CI.index("\n  coverage-gate:\n")]
        self.assertIn("CHANGED_TESTS: ${{ needs.changes.outputs.tests }}", job)
        self.assertIn('python3 scripts/slow_test_files.py "$RECDIR" tests/python-suite-costs.txt || {', job)
        self.assertIn("tests: ${{ steps.tests.outputs.tests }}", CI)


if __name__ == "__main__":
    unittest.main()
