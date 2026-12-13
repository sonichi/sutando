#!/usr/bin/env python3
"""flaky-to-author.py: a flaky test goes to the test's author, never to the owner.

- The scenario is located in the file (a Python def/class by indentation, a quoted JS/TS test
  name by its brackets); a scenario not in the file names no author (exit 3).
- The author is the login with the most blamed lines of the scenario; a tie goes to the login
  that wrote its first line; bots and unlinked commits count for nobody (none left: exit 3).
- An open flaky issue is reused and assigned; else the duplicate-check gate runs and a new issue
  is opened, assigned, linking the run; a gate that does not pass opens nothing (exit 5).
- --dry-run writes nothing to GitHub. The author's agent comes from the roster, with the exact
  notify_reviewers.py command; no agent exits 4. Public text carries no local path or room id.
All GitHub calls are fakes; nothing here touches the network or a live roster.
"""
import contextlib
import importlib.util
import io
import json
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("flaky_to_author", REPO / "scripts" / "flaky-to-author.py")
fta = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fta)

PY_FILE = """import unittest


class T(unittest.TestCase):
    @staticmethod
    def helper():
        pass

    def test_slow_poll(
        self,
    ):
        x = 1

        self.assertEqual(x, 1)

    def test_other(self):
        pass
"""

TS_FILE = """import { test } from "node:test";

test("drains the queue", async () => {
  await run({
    a: 1,
  });
});

test("other", () => {});
"""

RUN = "https://github.com/o/r/actions/runs/123"
ROSTER = {
    "alice": {"gh": "alice-gh", "stand": "@alice-agent:example.com", "room": "!room:example.com",
              "allowlisted": True},
    "carol": {"github": "carol-gh", "human": "@carol:example.com"},
}


class FakeGh:
    """Answers gh argv by route; records every write."""

    def __init__(self, text=PY_FILE, ranges=None, search=(), assignable=True):
        self.text, self.ranges, self.search = text, ranges or [], list(search)
        self.assignable, self.writes, self.calls = assignable, [], []

    def __call__(self, args):
        self.calls.append(args)
        joined = " ".join(args)
        if args[:2] == ["api", "repos/o/r"]:
            return "main\n"
        if "contents/" in joined:
            return self.text
        if args[:2] == ["api", "graphql"]:
            return json.dumps({"data": {"repository": {"object": {"blame": {"ranges": [
                {"startingLine": a, "endingLine": b,
                 "commit": {"oid": "x", "author": {"user": {"login": who} if who else None}}}
                for a, b, who in self.ranges]}}}}})
        if "search/issues" in joined:
            return json.dumps({"items": self.search})
        if "-X" in args and "POST" in args:
            self.writes.append(args)
            fields = dict(a.split("=", 1) for a in args if "=" in a)
            who = fields.get("assignees[]")
            if args[3].endswith("/issues"):
                return json.dumps({"number": 77, "html_url": "https://github.com/o/r/issues/77",
                                   "body": fields.get("body"),
                                   "assignees": [{"login": who}] if self.assignable else []})
            if args[3].endswith("/assignees"):
                return json.dumps({"number": 9, "assignees": [{"login": who}] if self.assignable else []})
            return "{}"
        raise AssertionError(f"unexpected gh call {args}")


def run(argv, gh, dup=(0, "NO CANDIDATE"), roster=ROSTER):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = fta.main(argv, gh=gh, dup_check=lambda repo, title: dup, roster_loader=lambda: roster)
    return rc, out.getvalue(), err.getvalue()


BASE = ["--repo", "o/r", "--test-file", "tests/t.test.py", "--scenario", "test_slow_poll", "--run", RUN]


class Locate(unittest.TestCase):
    def test_python_def_runs_to_its_dedent_past_a_multiline_signature(self):
        self.assertEqual(fta.locate(PY_FILE, "test_slow_poll"), (9, 14))

    def test_decorators_belong_to_the_def(self):
        self.assertEqual(fta.locate(PY_FILE, "helper"), (5, 7))

    def test_quoted_name_runs_until_its_brackets_close(self):
        self.assertEqual(fta.locate(TS_FILE, "drains the queue"), (3, 7))
        self.assertEqual(fta.locate(TS_FILE, "other"), (9, 9))

    def test_a_prefix_is_not_the_scenario(self):
        self.assertIsNone(fta.locate(PY_FILE, "test_slow"))


class NameAuthor(unittest.TestCase):
    def test_most_lines_wins(self):
        who, counts = fta.name_author([(1, 10, "bob"), (11, 12, "alice-gh")], 9, 14)
        self.assertEqual((who, counts), ("bob", {"bob": 2, "alice-gh": 2}))
        who, _ = fta.name_author([(1, 9, "bob"), (10, 14, "alice-gh")], 9, 14)
        self.assertEqual(who, "alice-gh")

    def test_a_tie_goes_to_the_first_lines_login(self):
        self.assertEqual(fta.name_author([(9, 10, "zed"), (11, 12, "amy")], 9, 12)[0], "zed")

    def test_bots_and_unlinked_commits_count_for_nobody(self):
        who, counts = fta.name_author([(9, 13, "dependabot[bot]"), (14, 14, "amy")], 9, 14)
        self.assertEqual((who, counts), ("amy", {"amy": 1}))
        self.assertEqual(fta.name_author([(1, 20, "")], 9, 14), ("", {}))


class EndToEnd(unittest.TestCase):
    def test_opens_an_assigned_issue_and_prints_the_agent_and_the_ask(self):
        gh = FakeGh(ranges=[(1, 11, "alice-gh"), (12, 20, "bob")])
        rc, out, err = run(BASE, gh)
        self.assertEqual(rc, 0, err)
        self.assertIn("author: alice-gh (3 of 6 lines", out)
        self.assertIn("issue: https://github.com/o/r/issues/77 (opened, assigned to alice-gh)", out)
        self.assertIn("agent: @alice-agent:example.com (roster key alice)", out)
        ask = next(l for l in out.splitlines() if l.startswith("ask: "))
        self.assertIn("notify_reviewers.py --reviewers alice --kind ask --repo o/r", ask)
        self.assertIn("issues/77", ask)
        self.assertTrue(ask.endswith("--send"))
        create = gh.writes[0]
        fields = dict(a.split("=", 1) for a in create if "=" in a)
        self.assertEqual(fields["assignees[]"], "alice-gh")
        self.assertIn(RUN, fields["body"])
        self.assertIsNone(fta._PRIVATE.search(fields["body"] + fields["title"]))

    def test_dry_run_writes_nothing(self):
        gh = FakeGh(ranges=[(1, 20, "alice-gh")])
        rc, out, _ = run(BASE + ["--dry-run"], gh)
        self.assertEqual(rc, 0)
        self.assertEqual(gh.writes, [])
        self.assertIn("dry run: would open", out)
        gh = FakeGh(ranges=[(1, 20, "alice-gh")], search=[
            {"number": 9, "title": "Flaky test: test_slow_poll in x", "html_url": "u9", "assignees": []}])
        rc, out, _ = run(BASE + ["--dry-run"], gh)
        self.assertEqual((rc, gh.writes), (0, []))

    def test_an_open_issue_is_reused_assigned_and_told_of_the_run(self):
        gh = FakeGh(ranges=[(1, 20, "alice-gh")], search=[
            {"number": 8, "title": "test_slow_poll is slow", "html_url": "u8"},
            {"number": 9, "title": "Flaky test: test_slow_poll in x", "html_url": "u9", "assignees": []}])
        rc, out, _ = run(BASE, gh, dup=(1, "should not run"))
        self.assertEqual(rc, 0)
        self.assertIn("issue: u9 (assigned to alice-gh)", out)
        self.assertTrue(gh.writes[0][3].endswith("/issues/9/assignees"))
        self.assertIn(f"body=Failed again: {RUN}", gh.writes[1])

    def test_a_gate_that_does_not_pass_opens_nothing(self):
        for dup in ((1, "DO NOT FILE #5"), (2, "CANNOT ANSWER")):
            gh = FakeGh(ranges=[(1, 20, "alice-gh")])
            rc, out, err = run(BASE, gh, dup=dup)
            self.assertEqual((rc, gh.writes), (5, []))
            self.assertIn("--issue N", err)
        gh = FakeGh(ranges=[(1, 20, "alice-gh")])
        rc, _, _ = run(BASE + ["--not-a-duplicate", "unrelated"], gh, dup=(1, "x"))
        self.assertEqual((rc, len(gh.writes)), (0, 1))

    def test_no_author_exits_3(self):
        rc, _, err = run(BASE, FakeGh(ranges=[(1, 20, "")]))
        self.assertEqual(rc, 3)
        self.assertIn("no author can be named", err)
        rc, _, _ = run(BASE[:-3] + ["missing_one", "--run", RUN], FakeGh())
        self.assertEqual(rc, 3)

    def test_an_author_with_no_agent_exits_4_after_filing(self):
        for login in ("nobody", "carol-gh"):
            gh = FakeGh(ranges=[(1, 20, login)])
            rc, out, err = run(BASE, gh)
            self.assertEqual(rc, 4, err)
            self.assertIn("agent: NONE", err)
            self.assertIn("opened, assigned", out)
            self.assertNotIn("ask: ", out)

    def test_an_unassignable_author_fails_loud(self):
        rc, _, err = run(BASE, FakeGh(ranges=[(1, 20, "alice-gh")], assignable=False))
        self.assertEqual(rc, 1)
        self.assertIn("did not assign alice-gh", err)

    def test_private_text_is_refused_before_any_call(self):
        gh = FakeGh()
        home = "/" + "Users" + "/someone/x.test.py"
        for argv in (["--repo", "o/r", "--test-file", "tests/x", "--scenario", "!abc:example.com", "--run", RUN],
                     ["--repo", "o/r", "--test-file", home, "--scenario", "s", "--run", RUN]):
            rc, _, _ = run(argv, gh)
            self.assertEqual(rc, 1)
        self.assertEqual(gh.calls, [])


if __name__ == "__main__":
    unittest.main()
