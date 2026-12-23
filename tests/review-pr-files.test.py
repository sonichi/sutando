#!/usr/bin/env python3
"""A PR review reads the PR's diff and changed files only, of the PR that was asked for.

Run: python3 tests/review-pr-files.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

# Before anything reads the environment: no outer credential selector survives.
isolate_os_environ()

import base64
import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("review_pr_files", ROOT / "src/sandbox/review_pr_files.py")
files = importlib.util.module_from_spec(spec)
spec.loader.exec_module(files)


def text(body):
    return {"type": "file", "encoding": "base64", "content": base64.b64encode(body.encode()).decode()}


def fake_gh(items, calls=None, **meta):
    listing = {"url": "https://github.com/o/r/pull/7", "headRefOid": "abc", "files": [{"path": p} for p in items], **meta}

    def gh(args):
        if calls is not None:
            calls.append(args)
        if args[0] == "pr":
            return json.dumps(listing)
        item = items[files.urlparse(args[1]).path.split("/contents/")[1].replace("%20", " ")]
        return item if item is None or isinstance(item, str) else json.dumps(item)
    return gh


class Fill(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="review-pr-files-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def tree(self):
        return sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*") if p.is_file())

    def test_only_regular_files_that_stay_inside_are_written(self):
        calls = []
        items = {"a b.py": text("one"), "d/e.py": text("two"), "link": {"type": "symlink", "target": "/etc"},
                 "sub": {"type": "submodule"}, "gone.py": None, "bad.py": "not json", "../up.py": text("x"),
                 "/abs.py": text("x"), "PR.diff": text("forged"), "big.bin": {"type": "file", "encoding": "none", "content": ""}}
        self.assertEqual(files.fill(str(self.root), "7", "", b"the diff", fake_gh(items, calls)), ["a b.py", "d/e.py"])
        self.assertEqual(self.tree(), ["PR.diff", "a b.py", "d/e.py"])
        self.assertEqual((self.root / "PR.diff").read_bytes(), b"the diff")
        self.assertEqual(calls[0][:3], ["pr", "view", "7"])
        self.assertIn(["api", "repos/o/r/contents/d/e.py?ref=abc"], calls)

    def test_the_repo_asked_for_is_the_repo_read(self):
        calls = []
        files.fill(str(self.root), "7", "x/y", b"d", fake_gh({}, calls))
        self.assertEqual(calls[0][:5], ["pr", "view", "-R", "x/y", "7"])

    def test_the_size_limit_stops_the_copy(self):
        with mock.patch.object(files, "MAX_TOTAL_BYTES", 5):
            self.assertEqual(files.fill(str(self.root), "7", "", b"d", fake_gh({"a": text("123"), "b": text("456")})), ["a"])

    def test_no_file_list_is_an_error(self):
        self.assertIsNone(files.fill(str(self.root), "7", "", b"d", lambda args: None))

    def test_main_wants_a_number_and_an_empty_folder(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(files.main(["--pr=-Ro/x", str(self.root)]), 2)
            (self.root / "x").write_text("")
            self.assertEqual(files.main(["--pr", "7", str(self.root)]), 2)
        (self.root / "x").unlink()
        for answer, want in (([], 0), (None, 1)):
            with mock.patch.object(files, "fill", return_value=answer), \
                    mock.patch.object(files.sys, "stdin", mock.Mock(buffer=io.BytesIO(b"d"))):
                self.assertEqual(files.main(["--pr", "7", str(self.root)]), want)

    def test_gh_failing_or_missing_gives_nothing(self):
        for ran, want in ((mock.Mock(returncode=0, stdout="x"), "x"), (mock.Mock(returncode=1, stdout="x"), None)):
            with mock.patch.object(files.subprocess, "run", return_value=ran):
                self.assertEqual(files.gh(["pr"]), want)
        with mock.patch.object(files.subprocess, "run", side_effect=FileNotFoundError):
            self.assertIsNone(files.gh(["pr"]))


@unittest.skipIf(os.name == "nt", "the bash runner is not used on Windows")
class Runner(unittest.TestCase):
    """review-pr.sh end to end, with stand-ins for gh and codex."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="review-pr-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        (self.dir / "tmp").mkdir()
        shutil.copy(ROOT / "tests/_helpers/confined_stub.sh", self.dir)
        stub = '. "$(dirname "$0")/confined_stub.sh"\n'
        head = '#!/usr/bin/env bash\nD="$(dirname "$0")"\n'
        for name, body in (
                ("gh", head + 'echo "$* | ${GH_REPO:-}${GH_HOST:-}" >> "$D/gh.log"\n' + stub + "echo 'diff --git a/x b/x'\n"),
                ("codex", head + stub + 'ls > "$D/saw"; pwd > "$D/cwd"\n'
                 'while [ $# -gt 0 ]; do [ "$1" = "-o" ] && echo VERDICT > "$2"; shift; done\n')):
            (self.dir / name).write_text(body)
            (self.dir / name).chmod(0o755)

    def review(self, *args, **env):
        r = subprocess.run(["bash", str(ROOT / "src/sandbox/review-pr.sh"), *args], capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=60, env={
                               **os.environ, "PATH": f"{self.dir}:{os.environ['PATH']}", "OPENAI_API_KEY": "test-only",
                               "TMPDIR": str(self.dir / "tmp"), **env})
        log = self.dir / "gh.log"
        return r, log.read_text() if log.exists() else ""

    def test_codex_runs_in_a_folder_with_the_prs_files_that_is_then_removed(self):
        r, _ = self.review("7", "--non-owner")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("VERDICT", r.stdout)
        self.assertEqual((self.dir / "saw").read_text().split(), ["PR.diff"])
        self.assertFalse(Path((self.dir / "cwd").read_text().strip()).exists())
        self.assertEqual(os.listdir(self.dir / "tmp"), [])

    def test_the_environment_cannot_point_gh_elsewhere(self):
        r, log = self.review("7", "--non-owner", GH_REPO="o/private", GH_HOST="elsewhere")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("o/private", log)
        self.assertNotIn("elsewhere", log)

    def test_a_non_owner_cannot_name_another_repo(self):
        for args in (("o/private#7", "--non-owner"), ("7", "--non-owner", "--repo", "o/private"),
                     ("7", "--repo", "o/private", "--non-owner")):
            with self.subTest(args=args):
                r, log = self.review(*args)
                self.assertEqual((r.returncode, log), (2, ""))
                self.assertIn("only this checkout's repo", r.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
