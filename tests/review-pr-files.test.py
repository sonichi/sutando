#!/usr/bin/env python3
"""A PR review reads the PR's diff and changed files only, of the PR that was asked for.

Run: python3 tests/review-pr-files.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

# Before anything reads the environment: no outer credential selector survives.
isolate_os_environ()

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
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


def fake_gh(items, calls=None, heads=(HEAD, HEAD), diff=b"the diff", **meta):
    """GitHub with one PR. `items`: path -> text, or the blob GraphQL gives, or None. `heads` is what each look
    at the PR gives as its head."""
    looks = list(heads)

    def gh(args, cwd=None, body=None):
        if calls is not None:
            calls.append((args, cwd))
        if args[0] == "repo":
            return b'{"url": "https://ghe.example/own/checkout"}'
        if args[0] == "pr":
            return json.dumps({"url": "https://github.com/o/r/pull/7", "headRefOid": looks.pop(0), "baseRefOid": BASE,
                               "files": [{"path": p} for p in items], "changedFiles": len(items), **meta}).encode()
        if args[1] != "graphql":
            return diff if "/compare/" in args[-1] else b"long " + args[-1].encode()
        found = {}
        for name, said in re.findall(r'(f\d+): object\(expression: ("(?:[^"\\]|\\.)*")\)', json.loads(body)["query"]):
            commit, path = json.loads(said).split(":", 1)
            assert commit == HEAD, commit
            item = items[path]
            found[name] = {"text": item, "isTruncated": False} if isinstance(item, str) else item
        return json.dumps({"data": {"repository": found}}).encode()
    return gh


class Fill(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="review-pr-files-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def fill(self, gh, pr="7"):
        return files.fill(str(self.root), "github.com", "o/r", pr, gh)

    def test_only_regular_files_that_stay_inside_are_written(self):
        items = {"a b.py": "one", 'd/"e".py': "two", "sub": {}, "gone.py": None, "../up.py": "x", "/abs.py": "x",
                 "PR.diff": "its own", "big.bin": {"text": None, "isTruncated": False}, "x/../y": "x", "": "x"}
        read, written = self.fill(fake_gh(items))
        self.assertEqual(written, ["a b.py", 'd/"e".py', "PR.diff"])
        self.assertEqual(read.splitlines(), [
            f"https://github.com/o/r/pull/7 at {HEAD}", f"Base: {BASE}",
            "Changed files copied for the review: 3 of 10 (7 left out; the diff still shows them)"])
        self.assertEqual(sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*") if p.is_file()),
                         ["PR.diff", "files/PR.diff", "files/a b.py", 'files/d/"e".py'])
        self.assertEqual((self.root / "PR.diff").read_bytes(), b"the diff")

    def test_diff_and_files_are_asked_for_by_the_one_head_commit(self):
        calls = []          # the stand-in itself refuses a file asked for at another commit
        long = {"text": "lo", "isTruncated": True}
        _, written = self.fill(fake_gh({"a": "1", "b c": long}, calls))
        self.assertEqual(written, ["a", "b c"])
        self.assertEqual((self.root / "files/b c").read_text(), f"long repos/o/r/contents/b%20c?ref={HEAD}")
        self.assertEqual([args[-1] for args, _ in calls if args[0] == "api" and args[1] != "graphql"],
                         [f"repos/o/r/compare/{BASE}...{HEAD}", f"repos/o/r/contents/b%20c?ref={HEAD}"])
        self.assertTrue(all(args[args.index("--hostname") + 1] == "github.com" for args, _ in calls if args[0] == "api"))
        self.assertEqual([args[2:4] for args, _ in calls if args[0] == "pr"], [["-R", "github.com/o/r"]] * 2)

    def test_the_number_of_requests_is_bounded(self):
        calls = []
        many = {f"f{i}": "x" for i in range(files.MAX_FILES + 40)}
        many.update({f"f{i}": {"text": "x", "isTruncated": True} for i in range(20)})
        read, written = self.fill(fake_gh(many, calls))
        self.assertEqual(len(written), files.MAX_FILES - 20 + files.MAX_BIG)
        self.assertIn("(%d left out" % (len(many) - len(written)), read)
        self.assertLessEqual(len(calls) + 1, files.MAX_CALLS, "one more is the repo lookup")
        gh = files.Gh()
        with mock.patch.object(files.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=b"")) as run:
            with self.assertRaisesRegex(files.Unreadable, "more than %d requests" % files.MAX_CALLS):
                for _ in range(files.MAX_CALLS + 1):
                    gh(["pr"])
        self.assertEqual(run.call_count, files.MAX_CALLS)

    def test_the_time_is_bounded_for_all_requests_together(self):
        with mock.patch.object(files.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=b"")) as run, \
                mock.patch.object(files.time, "monotonic", side_effect=[0, 10, 80, 90]):
            gh = files.Gh()
            gh(["pr"])
            gh(["pr"])
            self.assertEqual([c.kwargs["timeout"] for c in run.call_args_list], [80, 10])
            with self.assertRaisesRegex(files.Unreadable, "90 seconds"):
                gh(["pr"])
        with mock.patch.object(files.subprocess, "run", side_effect=subprocess.TimeoutExpired("gh", 1)), \
                self.assertRaisesRegex(files.Unreadable, "did not answer"):
            files.Gh()(["pr"])

    def test_a_batch_that_cannot_be_read_leaves_its_files_out(self):
        good = fake_gh({"a": "1"})
        read, written = self.fill(lambda args, cwd=None, body=None: b"no" if args[1] == "graphql" else good(args, cwd, body))
        self.assertEqual(written, [])
        self.assertIn("0 of 1 (1 left out", read)

    def test_only_a_new_file_is_written(self):
        outside = self.root / "outside"
        (self.root / "link").symlink_to(outside)
        (self.root / "there").write_text("mine")
        for name in ("link", "there"):
            with self.assertRaises(FileExistsError):
                files.write_new(str(self.root / name), b"x")
        self.assertFalse(outside.exists())
        self.assertEqual((self.root / "there").read_text(), "mine")

    def test_a_head_that_moves_meanwhile_stops_the_review(self):
        with self.assertRaisesRegex(files.Unreadable, "new commits while it was read"):
            self.fill(fake_gh({"a": "1"}, heads=(HEAD, MOVED)))

    def test_what_cannot_be_read_as_that_pr_stops_the_review(self):
        for gh, why in ((lambda args, cwd=None, body=None: None, "cannot read PR"), (fake_gh({}, diff=b""), "empty or unreadable diff"),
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
        never = mock.Mock(side_effect=AssertionError("the checkout is asked although a repo was named"))
        self.assertEqual(files.target("/no/checkout", "x/y", never), ("github.com", "x/y"))
        self.assertEqual(files.target("/no/checkout", "ghe.example/x/y", never), ("ghe.example", "x/y"))
        for repo in ("a/b/c/d", "-R/x", "x y/z", "just-a-name", "-h/x/y"):
            with self.subTest(repo=repo), self.assertRaisesRegex(files.Unreadable, "is not owner/repo"):
                files.target("/checkout", repo, never)
        with self.assertRaisesRegex(files.Unreadable, "no git remote.*owner/repo#N"):
            files.target("/checkout", "", lambda args, cwd=None: None)

    def test_the_size_limit_stops_the_copy(self):
        with mock.patch.object(files, "MAX_TOTAL_BYTES", 5):
            self.assertEqual(self.fill(fake_gh({"a": "123", "b": "456"}))[1], ["a"])

    def test_files_gh_does_not_list_count_as_left_out(self):
        self.assertIn("1 of 140 (139 left out", self.fill(fake_gh({"a": "1"}, changedFiles=140))[0])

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
            self.assertEqual(files.Gh()(["pr"], cwd="/c"), b"x")
        self.assertEqual(run.call_args.kwargs["cwd"], "/c")
        env = run.call_args.kwargs["env"]
        self.assertEqual([k for k in env if k in ("GH_REPO", "GH_HOST") or k.startswith("GIT_")], [])
        self.assertEqual(env["GH_TOKEN"], "t")
        with mock.patch.object(files.subprocess, "run", return_value=mock.Mock(returncode=1, stdout=b"x")):
            self.assertIsNone(files.Gh()(["pr"]))
        with mock.patch.object(files.subprocess, "run", side_effect=FileNotFoundError):
            self.assertIsNone(files.Gh()(["pr"]))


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
                ("gh", head + '[ -f "$D/norepo" ] && [ "$1" = repo ] && exit 1\n[ "$1 $2" = "pr view" ] && echo x >> "$D/looks"\n'
                 '[ -f "$D/pr.json" ] && [ "$1 $2" = "pr view" ] && echo "{\\"url\\": \\"https://$4/pull/$5\\", '
                 '\\"headRefOid\\": \\"%s\\", \\"baseRefOid\\": \\"%s\\", \\"files\\": [{\\"path\\": \\"x.py\\"}], '
                 '\\"changedFiles\\": 1}" && exit 0\n'
                 '[ -f "$D/moves" ] && [ "$(wc -l < "$D/looks" 2>/dev/null)" -gt 1 ] && [ "$1 $2" = "pr view" ] && '
                 'echo "{\\"url\\": \\"https://$4/pull/$5\\", \\"headRefOid\\": \\"%s\\", \\"baseRefOid\\": \\"%s\\", '
                 '\\"files\\": [], \\"changedFiles\\": 0}" && exit 0\n' % (HEAD, BASE, MOVED, BASE) + 'echo "$* | ${GH_REPO:-}${GH_HOST:-}${GIT_DIR:-} | $PWD" >> "$D/gh.log"\n' + stub + '[ "$2" = graphql ] && { cat "$D/pr.json" 2>/dev/null; exit 0; }\n'
                 'cat "$D/pr.diff" 2>/dev/null || echo "diff --git a/x b/x"\n'),
                ("codex", head + stub + 'ls > "$D/saw"; pwd > "$D/cwd"\n'
                 'while [ $# -gt 0 ]; do [ "$1" = "-o" ] && echo VERDICT > "$2"; shift; done\n')):
            (self.dir / name).write_text(body)
            (self.dir / name).chmod(0o755)

    def review(self, *args, cwd=None, script=ROOT / "src/sandbox/review-pr.sh", **env):
        r = subprocess.run(["bash", str(script), *args], capture_output=True, text=True,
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

    def test_an_install_without_git_reviews_a_named_repo(self):
        engine = self.dir / "engine"
        for name in ("src/sandbox/review-pr.sh", "src/sandbox/review_pr_files.py", "src/sandbox/codex-bounded.sh",
                     "src/policy/confined_codex.py", "scripts/python-binary.sh"):
            (engine / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / name, engine / name)
        (self.dir / "norepo").touch()       # `gh repo view` fails, as it does without a git remote
        r, log = self.review("o/r#7", script=engine / "src/sandbox/review-pr.sh")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("VERDICT", r.stdout)
        self.assertNotIn("repo view", log)
        r, _ = self.review("7", "--non-owner", script=engine / "src/sandbox/review-pr.sh")
        self.assertEqual(r.returncode, 2)
        self.assertIn("no git remote", r.stderr)

    def test_the_mechanical_checks_read_the_prs_file_not_the_callers(self):
        here = self.dir / "here"
        here.mkdir()
        (here / "x.py").write_text("ok = 1\n")
        body = "# one\n# two\n# three\nx = 1\n"
        (self.dir / "pr.json").write_text(json.dumps({"data": {"repository": {"f0": {"text": body, "isTruncated": False}}}}))
        blob = hashlib.sha1(b"blob %d\0" % len(body) + body.encode()).hexdigest()
        (self.dir / "pr.diff").write_text("diff --git a/x.py b/x.py\nindex 0000000..%s 100644\n--- /dev/null\n+++ b/x.py\n@@ -0,0 +1,4 @@\n" % blob
                                          + "".join("+" + line + "\n" for line in body.splitlines()))
        r, _ = self.review("7", cwd=here)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("x.py:1 comment block is 3 lines", r.stdout)

    def test_a_non_owner_cannot_name_another_repo(self):
        for args in (("o/private#7", "--non-owner"), ("7", "--non-owner", "--repo", "o/private"),
                     ("7", "--repo", "o/private", "--non-owner")):
            with self.subTest(args=args):
                r, log = self.review(*args)
                self.assertEqual((r.returncode, log), (2, ""))
                self.assertIn("only this checkout's repo", r.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
