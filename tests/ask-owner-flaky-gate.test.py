#!/usr/bin/env python3
"""ask-owner refuses a flaky-test question unless it cites a flaky issue that has an assignee.

- The matcher: flaky / flakey / flake(s) / flaked / flakiness, in the question or --context;
  "flak" inside another word does not count.
- Cited issues: github.com issue URLs and OWNER/NAME#N; a pull URL is not an issue.
- Refused (exit 3, stderr names flaky-to-author.py) when nothing is cited, when no cited issue has
  an assignee, or when GitHub cannot be asked; nothing is sent or recorded, and the workspace is
  never resolved. A question with an assigned issue, or with no flaky mention, goes on as before.
GitHub is a fake; no network.
"""
import contextlib
import importlib.util
import io
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("ask_owner_flaky", REPO / "scripts" / "ask-owner.py")
ask_owner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ask_owner)

ISSUE = "https://github.com/o/r/issues/12"


class Proceeded(Exception):
    """Raised where ask-owner would resolve the workspace: the gate let the question through."""


def run(argv, assignees=None, gh_error=None):
    seen = []

    def fake(repo, number):
        seen.append((repo, number))
        if gh_error:
            raise gh_error
        return (assignees or {}).get((repo, number), [])

    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(ask_owner, "issue_assignees", fake), \
            mock.patch("workspace_default.resolve_workspace", side_effect=Proceeded), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = ask_owner.main(argv)
        except Proceeded:
            rc = "proceeded"
    return rc, err.getvalue(), seen


class Matcher(unittest.TestCase):
    def test_flaky_words(self):
        for text in ("a flaky test", "Flakey suite", "one flake", "it flaked twice", "flakes in CI",
                     "test flakiness"):
            self.assertTrue(ask_owner.mentions_flaky(text), text)
        for text in ("snowflake ids", "unflakeable", "merge #12?", ""):
            self.assertFalse(ask_owner.mentions_flaky(text), text)
        self.assertTrue(ask_owner.mentions_flaky("merge?", "CI is flaky"))

    def test_cited_issues(self):
        self.assertEqual(ask_owner.cited_issues(f"see {ISSUE} and a/b#7", "o/r#12"),
                         [("o/r", 12), ("a/b", 7)])
        self.assertEqual(ask_owner.cited_issues("https://github.com/o/r/pull/5 and #9"), [])


class IssueAssignees(unittest.TestCase):
    def _gh(self, rc, stdout):
        done = mock.Mock(returncode=rc, stdout=stdout, stderr="boom")
        return mock.patch.object(ask_owner.subprocess, "run", return_value=done)

    def test_reads_logins_and_a_pull_request_has_none(self):
        with self._gh(0, '{"assignees": [{"login": "amy"}]}') as run_:
            self.assertEqual(ask_owner.issue_assignees("o/r", 12), ["amy"])
        self.assertEqual(run_.call_args[0][0], ["gh", "api", "repos/o/r/issues/12"])
        with self._gh(0, '{"pull_request": {}, "assignees": [{"login": "amy"}]}'):
            self.assertEqual(ask_owner.issue_assignees("o/r", 12), [])
        with self._gh(1, ""), self.assertRaises(RuntimeError):
            ask_owner.issue_assignees("o/r", 12)


class Gate(unittest.TestCase):
    def test_no_issue_cited_is_refused(self):
        rc, err, seen = run(["Rerun the flaky gateway test?"])
        self.assertEqual((rc, seen), (3, []))
        self.assertIn("scripts/flaky-to-author.py --repo", err)
        self.assertIn("Nothing was sent", err)

    def test_an_unassigned_issue_is_refused(self):
        rc, err, seen = run(["Merge despite the flake?", "--context", f"tracked in {ISSUE}"])
        self.assertEqual((rc, seen), (3, [("o/r", 12)]))
        self.assertIn("no cited issue has an assignee", err)

    def test_an_unanswered_check_is_refused(self):
        rc, err, _ = run([f"Flaky: {ISSUE} ok to merge?"], gh_error=RuntimeError("down"))
        self.assertEqual(rc, 3)
        self.assertIn("GitHub could not check o/r#12", err)

    def test_an_assigned_issue_goes_on(self):
        rc, _, _ = run([f"Merge despite the flaky test? {ISSUE}"], assignees={("o/r", 12): ["amy"]})
        self.assertEqual(rc, "proceeded")
        rc, _, _ = run(["Merge despite flaky o/r#3 and o/r#12?"], assignees={("o/r", 12): ["amy"]})
        self.assertEqual(rc, "proceeded")

    def test_a_question_without_flaky_is_unchanged(self):
        rc, _, seen = run(["Merge #123 despite the absent CLA check?"])
        self.assertEqual((rc, seen), ("proceeded", []))


if __name__ == "__main__":
    unittest.main()
