#!/usr/bin/env python3
"""codeowner_route.py answers, for one PR, which code-owner approvals are still missing
and who can give each, never naming the author under any of that actor's logins.

Every gh call is stubbed here: nothing reaches GitHub.

Run: python3 tests/codeowner-route.test.py   (stdlib only)
"""
import contextlib
import importlib.util
import io
import json
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = (Path(__file__).resolve().parent.parent / "skills"
          / "collaboration-intelligence" / "scripts" / "codeowner_route.py")
OWNERS = "/ci/ @ann @bea @cy\n/docs/ @org/writers\n"
HEAD, OLD = "b" * 40, "a" * 40


def _load():
    spec = importlib.util.spec_from_file_location("_codeowner_route", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _R:
    def __init__(self, rc=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


class FakeGitHub:
    def __init__(self, files, author="cy", reviews=(), rules="true\n", codeowners=OWNERS, fail=(),
                 verdict='{"reviewDecision": "REVIEW_REQUIRED", "mergeStateStatus": "BLOCKED"}'):
        self.files, self.author, self.reviews = files, author, reviews
        self.rules, self.codeowners, self.fail, self.verdict = rules, codeowners, fail, verdict

    def __call__(self, argv, **kw):
        if argv[1:3] == ["pr", "view"]:
            assert argv[3:] == ["7", "-R", "o/r", "--json", "reviewDecision,mergeStateStatus"], argv
            return _R(rc=1, err="gh: Server Error (HTTP 502)") if self.verdict is None else _R(out=self.verdict)
        path = next(a for a in argv[1:] if a.startswith("repos/"))
        if any(key in path for key in self.fail):
            return _R(rc=1, err="gh: Server Error (HTTP 502)")
        if path == "repos/o/r/pulls/7":
            return _R(out=f"release/1.x\t{self.author}\t{len(self.files)}\t{HEAD}\n")
        if path == "repos/o/r/pulls/7/files":
            return _R(out="".join(f + "\n" for f in self.files))
        if path == "repos/o/r/pulls/7/reviews":
            return _R(out="".join(f"{r[0]}\t{r[1]}\t{(r[2:] or (HEAD,))[0]}\n" for r in self.reviews))
        if path == "repos/o/r/contents/.github/CODEOWNERS?ref=release%2F1.x" and self.codeowners:
            return _R(out=self.codeowners)
        if "/contents/" in path:
            return _R(rc=1, err="gh: Not Found (HTTP 404)")
        if path == "repos/o/r/rules/branches/release%2F1.x":
            return _R(out=self.rules)
        return _R(rc=1, err="unexpected call")


class Route(unittest.TestCase):
    def setUp(self):
        self.mod = _load()

    def run_cli(self, gh, *extra, roster=None):
        def load_roster():
            if roster is None:
                raise SystemExit("no roster at any host")
            return roster
        out = io.StringIO()
        with patch.object(self.mod.nr.subprocess, "run", gh), \
             patch.object(self.mod.nr, "load_roster", load_roster), \
             contextlib.redirect_stdout(out):
            rc = self.mod.main(["o/r", "7", *extra])
        return rc, json.loads(out.getvalue())

    def test_it_names_what_is_missing_and_who_can_give_it(self):
        rc, got = self.run_cli(FakeGitHub(["ci/a.yml", "ci/b.yml", "docs/x.md", "src/free.py"]), roster={})
        self.assertEqual(rc, 0)
        self.assertEqual(got, {
            "repo": "o/r", "pr": "7", "required": True, "required_source": "rulesets",
            "review_decision": "REVIEW_REQUIRED", "merge_state": "BLOCKED", "map": "read",
            "base": "release/1.x", "head": HEAD,
            "author": "cy", "author_logins": ["cy"], "codeowners": ".github/CODEOWNERS",
            "missing": [
                {"files": ["ci/a.yml", "ci/b.yml"], "owners": ["@ann", "@bea", "@cy"], "can_approve": ["ann", "bea"],
                 "approved_earlier": []},
                {"files": ["docs/x.md"], "owners": ["@org/writers"], "can_approve": [], "approved_earlier": []},
            ]})

    def test_an_old_approval_on_a_new_head_is_asked_for_again_and_githubs_verdict_is_reported(self):
        gh = FakeGitHub(["ci/a.yml"], reviews=[("bea", "APPROVED", OLD), ("ann", "COMMENTED", HEAD)])
        got = self.run_cli(gh, roster={})[1]
        self.assertEqual(got["missing"], [{"files": ["ci/a.yml"], "owners": ["@ann", "@bea", "@cy"],
                                           "can_approve": ["ann", "bea"], "approved_earlier": ["bea"]}])
        self.assertEqual(got["review_decision"], "REVIEW_REQUIRED")
        # Nothing missing here is not GitHub's approval: the caller reads the decision.
        got = self.run_cli(FakeGitHub(["ci/a.yml"], reviews=[("bea", "APPROVED")]), roster={})[1]
        self.assertEqual((got["missing"], got["review_decision"]), ([], "REVIEW_REQUIRED"))

    def test_githubs_verdict_unread_is_null_and_no_review_rule_is_NONE(self):
        for verdict, want in ((None, (None, None)), ("not json", (None, None)), ("[]", (None, None)),
                              ('{"reviewDecision": "", "mergeStateStatus": "CLEAN"}', ("NONE", "CLEAN")),
                              ('{"reviewDecision": "APPROVED", "mergeStateStatus": ""}', ("APPROVED", None))):
            got = self.run_cli(FakeGitHub([], verdict=verdict), roster={})[1]
            self.assertEqual((got["review_decision"], got["merge_state"]), want, verdict)

    def test_an_owners_approval_clears_its_files_only(self):
        gh = FakeGitHub(["ci/a.yml", "docs/x.md"], reviews=[("Bea", "APPROVED")])
        got = self.run_cli(gh, roster={})[1]
        self.assertEqual([m["files"] for m in got["missing"]], [["docs/x.md"]])

    def test_the_author_never_counts_under_any_login_of_the_same_actor(self):
        roster = {"cy": {"gh": "cy", "same_actor_as": "cy-agent"}, "cy-agent": {"gh": "ann", "same_actor_as": "cy"}}
        gh = FakeGitHub(["ci/a.yml"], reviews=[("ann", "APPROVED")])
        got = self.run_cli(gh, roster=roster)[1]
        self.assertEqual(got["author_logins"], ["ann", "cy"])
        self.assertEqual(got["missing"][0]["can_approve"], ["bea"])
        # Without the map only the PR's own login is excluded, and the answer says so.
        for extra, note in ((("--no-roster",), "not read (--no-roster)"), ((), "not read (no roster at any host)")):
            rc, got = self.run_cli(gh, *extra, roster=None)
            self.assertEqual((rc, got["map"], got["author_logins"], got["missing"]), (0, note, ["cy"], []))

    def test_no_file_or_no_owned_path_means_nothing_is_missing_and_no_review_read(self):
        for gh in (FakeGitHub(["ci/a.yml"], codeowners=""), FakeGitHub(["src/free.py"])):
            gh.fail = ("/reviews",)
            rc, got = self.run_cli(gh, roster={})
            self.assertEqual((rc, got["missing"]), (0, []))
        self.assertIsNone(self.run_cli(FakeGitHub(["ci/a.yml"], codeowners=""), roster={})[1]["codeowners"])

    def test_whether_the_base_requires_it_is_reported_and_unknown_stays_unknown(self):
        self.assertIs(self.run_cli(FakeGitHub([], rules="false\n"), roster={})[1]["required"], False)
        self.assertIsNone(self.run_cli(FakeGitHub([], rules="?\n"), roster={})[1]["required"])
        self.assertIsNone(self.run_cli(FakeGitHub([], fail=("/rules/",)), roster={})[1]["required"])

    def test_an_unreadable_pr_is_exit_2_and_never_nothing_missing(self):
        for key in ("pulls/7", "/files", "/reviews", "/contents/"):
            with self.subTest(key):
                rc, got = self.run_cli(FakeGitHub(["ci/a.yml"], fail=(key,)), roster={})
                self.assertEqual(rc, 2)
                self.assertIn("HTTP 502", got["error"])
                self.assertNotIn("missing", got)


if __name__ == "__main__":
    unittest.main(verbosity=2)
