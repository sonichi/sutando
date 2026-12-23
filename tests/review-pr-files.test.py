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


HEAD, BASE, MOVED = "a" * 40, "b" * 40, "c" * 40


def text(body):
    return {"type": "file", "encoding": "base64", "content": base64.b64encode(body.encode()).decode()}


def fake_gh(items, calls=None, heads=(HEAD, HEAD), diff=b"the diff", **meta):
    """GitHub with one PR; `heads` is what each look at the PR gives as its head."""
    looks = list(heads)

    def gh(args, cwd=None):
        if calls is not None:
            calls.append((args, cwd))
        if args[0] == "repo":
            return b'{"url": "https://ghe.example/own/checkout"}'
        if args[0] == "pr":
            return json.dumps({"url": "https://github.com/o/r/pull/7", "headRefOid": looks.pop(0), "baseRefOid": BASE,
                               "files": [{"path": p} for p in items], "changedFiles": len(items), **meta}).encode()
        path = args[-1]
        if "/compare/" in path:
            return diff
        item = items[path.split("/contents/")[1].split("?")[0].replace("%20", " ")]
        return item if item is None or isinstance(item, bytes) else json.dumps(item).encode()
    return gh


class Fill(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="review-pr-files-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def fill(self, gh, pr="7"):
        return files.fill(str(self.root), "github.com", "o/r", pr, gh)

    def test_only_regular_files_that_stay_inside_are_written(self):
        items = {"a b.py": text("one"), "d/e.py": text("two"), "link": {"type": "symlink", "target": "/etc"},
                 "sub": {"type": "submodule"}, "gone.py": None, "bad.py": b"not json", "../up.py": text("x"),
                 "/abs.py": text("x"), "PR.diff": text("its own"), "big.bin": {"type": "file", "encoding": "none", "content": ""}}
        read, written = self.fill(fake_gh(items))
        self.assertEqual(written, ["a b.py", "d/e.py", "PR.diff"])
        self.assertEqual(read.splitlines(), [
            f"https://github.com/o/r/pull/7 at {HEAD}", f"Base: {BASE}",
            "Changed files copied for the review: 3 of 10 (7 left out; the diff still shows them)"])
        self.assertEqual(sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*") if p.is_file()),
                         ["PR.diff", "files/PR.diff", "files/a b.py", "files/d/e.py"])
        self.assertEqual((self.root / "PR.diff").read_bytes(), b"the diff")

    def test_diff_and_files_are_asked_for_by_the_one_head_commit(self):
        calls = []
        self.fill(fake_gh({"a": text("1"), "b": text("2")}, calls))
        api = [args[-1] for args, _ in calls if args[0] == "api"]
        self.assertEqual(api, [f"repos/o/r/compare/{BASE}...{HEAD}", f"repos/o/r/contents/a?ref={HEAD}",
                               f"repos/o/r/contents/b?ref={HEAD}"])
        self.assertTrue(all(args[1:3] == ["--hostname", "github.com"] for args, _ in calls if args[0] == "api"))
        self.assertEqual([args[2:4] for args, _ in calls if args[0] == "pr"], [["-R", "github.com/o/r"]] * 2)

    def test_a_head_that_moves_meanwhile_stops_the_review(self):
        with self.assertRaisesRegex(files.Unreadable, "new commits while it was read"):
            self.fill(fake_gh({"a": text("1")}, heads=(HEAD, MOVED)))

    def test_what_cannot_be_read_as_that_pr_stops_the_review(self):
        for gh, why in ((lambda args, cwd=None: None, "cannot read PR"), (fake_gh({}, diff=b""), "empty or unreadable diff"),
                        (fake_gh({}, diff=None), "empty or unreadable diff"),
                        (fake_gh({}, url="https://github.com/o/private/pull/7"), "another PR"),
                        (fake_gh({}, url="https://elsewhere/o/r/pull/7"), "another PR"),
                        (fake_gh({}, heads=("main", "main")), "another PR")):
            with self.subTest(why=why), self.assertRaisesRegex(files.Unreadable, why):
                self.setUp()
                self.fill(gh)

    def test_the_repo_and_host_are_the_checkouts(self):
        calls = []
        self.assertEqual(files.target("/checkout", "", fake_gh({}, calls)), ("ghe.example", "own/checkout"))
        self.assertEqual(calls, [(["repo", "view", "--json", "url"], "/checkout")])
        self.assertEqual(files.target("/checkout", "x/y", fake_gh({})), ("ghe.example", "x/y"))
        for repo, gh in (("a/b/c", fake_gh({})), ("-R/x y", fake_gh({})), ("", lambda args, cwd=None: None)):
            with self.subTest(repo=repo), self.assertRaises(files.Unreadable):
                files.target("/checkout", repo, gh)

    def test_the_size_limit_stops_the_copy(self):
        with mock.patch.object(files, "MAX_TOTAL_BYTES", 5):
            self.assertEqual(self.fill(fake_gh({"a": text("123"), "b": text("456")}))[1], ["a"])

    def test_files_gh_does_not_list_count_as_left_out(self):
        self.assertIn("1 of 140 (139 left out", self.fill(fake_gh({"a": text("1")}, changedFiles=140))[0])

    def main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            return files.main(["--checkout", "/c", *argv, str(self.root)]), out.getvalue(), err.getvalue()

    def test_main(self):
        with mock.patch.object(files, "target", return_value=("github.com", "o/r")):
            with mock.patch.object(files, "fill", return_value=("what was read", [])):
                self.assertEqual(self.main("--pr", "7"), (0, "what was read\n", ""))
            with mock.patch.object(files, "fill", side_effect=files.Unreadable("why")):
                self.assertEqual(self.main("--pr", "7"), (1, "", "review-pr: why\n"))
        self.assertEqual(self.main("--pr=-Ro/x")[0], 2)
        (self.root / "x").write_text("")
        self.assertEqual(self.main("--pr", "7")[0], 2)

    def test_gh_runs_without_what_would_point_it_elsewhere(self):
        ran = mock.Mock(returncode=0, stdout=b"x")
        with mock.patch.object(files.subprocess, "run", return_value=ran) as run, mock.patch.dict(
                os.environ, {"GH_REPO": "o/p", "GH_HOST": "h", "GIT_DIR": "/d", "GIT_CONFIG_COUNT": "1", "GH_TOKEN": "t"}):
            self.assertEqual(files.gh(["pr"], cwd="/c"), b"x")
        self.assertEqual(run.call_args.kwargs["cwd"], "/c")
        env = run.call_args.kwargs["env"]
        self.assertEqual([k for k in env if k in ("GH_REPO", "GH_HOST") or k.startswith("GIT_")], [])
        self.assertEqual(env["GH_TOKEN"], "t")
        with mock.patch.object(files.subprocess, "run", return_value=mock.Mock(returncode=1, stdout=b"x")):
            self.assertIsNone(files.gh(["pr"]))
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
                ("gh", head + '[ "$1 $2" = "pr view" ] && echo x >> "$D/looks"\n'
                 '[ -f "$D/moves" ] && [ "$(wc -l < "$D/looks" 2>/dev/null)" -gt 1 ] && [ "$1 $2" = "pr view" ] && '
                 'echo "{\\"url\\": \\"https://$4/pull/$5\\", \\"headRefOid\\": \\"%s\\", \\"baseRefOid\\": \\"%s\\", '
                 '\\"files\\": [], \\"changedFiles\\": 0}" && exit 0\n' % (MOVED, BASE) + 'echo "$* | ${GH_REPO:-}${GH_HOST:-}${GIT_DIR:-} | $PWD" >> "$D/gh.log"\n' + stub + "echo 'diff --git a/x b/x'\n"),
                ("codex", head + stub + 'ls > "$D/saw"; pwd > "$D/cwd"\n'
                 'while [ $# -gt 0 ]; do [ "$1" = "-o" ] && echo VERDICT > "$2"; shift; done\n')):
            (self.dir / name).write_text(body)
            (self.dir / name).chmod(0o755)

    def review(self, *args, cwd=None, **env):
        r = subprocess.run(["bash", str(ROOT / "src/sandbox/review-pr.sh"), *args], capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=60, cwd=cwd, env={
                               **os.environ, "PATH": f"{self.dir}:{os.environ['PATH']}", "CODEX_API_KEY": "test-only",
                               "TMPDIR": str(self.dir / "tmp"), **env})
        log = self.dir / "gh.log"
        return r, log.read_text() if log.exists() else ""

    def test_codex_runs_in_a_folder_with_the_prs_files_that_is_then_removed(self):
        r, _ = self.review("7", "--non-owner")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("VERDICT", r.stdout)
        self.assertEqual(sorted((self.dir / "saw").read_text().split()), ["PR.diff", "files"])
        self.assertFalse(Path((self.dir / "cwd").read_text().strip()).exists())
        self.assertEqual(os.listdir(self.dir / "tmp"), [])

    def test_neither_folder_nor_environment_points_gh_elsewhere(self):
        elsewhere = self.dir / "elsewhere"
        subprocess.run(["git", "init", "-q", str(elsewhere)], check=True)
        subprocess.run(["git", "-C", str(elsewhere), "remote", "add", "origin", "https://ghe.example/o/private"], check=True)
        r, log = self.review("7", "--non-owner", cwd=elsewhere, GH_REPO="o/private", GH_HOST="ghe.example",
                             GIT_DIR=str(elsewhere / ".git"))
        self.assertEqual(r.returncode, 0, r.stderr)
        rows = [row.split(" | ") for row in log.splitlines()]
        self.assertEqual(rows[0], ["repo view --json url", "", str(ROOT)], "asked in the script's own checkout")
        self.assertGreater(len(rows), 3)
        for args, env, _ in rows[1:]:
            self.assertEqual(env, "")
            self.assertRegex(args, r"^(pr view -R github\.com/o/r 7 |api --hostname github\.com .*repos/o/r/)")
        self.assertIn(f"Reviewed: https://github.com/o/r/pull/7 at {HEAD}\n"
                      f"Base: {HEAD}\nChanged files copied for the review: 0 of 0 (0 left out", r.stdout)

    def test_a_head_that_moves_meanwhile_stops_before_codex(self):
        (self.dir / "moves").touch()
        r, _ = self.review("7", "--non-owner")
        self.assertEqual((r.returncode, r.stdout), (2, ""))
        self.assertIn("got new commits while it was read", r.stderr)
        self.assertFalse((self.dir / "saw").exists())
        self.assertEqual(os.listdir(self.dir / "tmp"), [])

    def test_no_temp_folder_removes_nothing(self):
        """`mktemp` failing must not leave the caller's folder as the one to clean up."""
        here = self.dir / "here"
        here.mkdir()
        (here / "keep").touch()
        (self.dir / "mktemp").write_text("#!/bin/sh\nexit 1\n")
        (self.dir / "mktemp").chmod(0o755)
        r, log = self.review("7", cwd=here)
        self.assertEqual((r.returncode, log, os.listdir(here)), (2, "", ["keep"]))

    def test_a_non_owner_cannot_name_another_repo(self):
        for args in (("o/private#7", "--non-owner"), ("7", "--non-owner", "--repo", "o/private"),
                     ("7", "--repo", "o/private", "--non-owner")):
            with self.subTest(args=args):
                r, log = self.review(*args)
                self.assertEqual((r.returncode, log), (2, ""))
                self.assertIn("only this checkout's repo", r.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
