#!/usr/bin/env python3
"""ask-owner refuses a flaky-test question unless it cites a flaky issue that has an assignee.

- The matcher: flaky / flakey / flake(s) / flaked / flakiness, in the question or --context;
  "flak" inside another word does not count.
- Cited issues: github.com issue URLs and OWNER/NAME#N; a pull URL is not an issue.
- It goes on only when a cited issue is that flake's tracker: open, assigned, carrying a flaky key
  for the scenario and file the question names, and recording every run the question cites. An
  assigned but unrelated issue, a keyless one, or one GitHub cannot be asked about is refused
  (exit 3, stderr names flaky-to-author.py); nothing is sent or recorded, and the workspace is
  never resolved. A question with no flaky mention goes on as before.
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

import sys
sys.path.insert(0, str(REPO / "src"))
from flaky_key import make_key  # noqa: E402

ISSUE = "https://github.com/o/r/issues/12"
RUN = "https://github.com/o/r/actions/runs/55"
NAMED = f"Merge despite the flaky test_slow_poll in tests/t.test.py? {ISSUE}"


def tracker(state="open", assignees=("amy",), key=("o/r", "tests/t.test.py", "test_slow_poll"),
            body_extra="", pull=False):
    issue = {"state": state, "assignees": [{"login": a} for a in assignees],
             "body": f"Failing run: {RUN}\n" + (make_key(*key) if key else "") + body_extra}
    if pull:
        issue["pull_request"] = {}
    return issue


class Proceeded(Exception):
    """Raised where ask-owner would resolve the workspace: the gate let the question through."""


def run(argv, issues=None, comments=None, gh_error=None):
    seen = []

    def fake(path):
        seen.append(path)
        if gh_error:
            raise gh_error
        if path.endswith("/comments?per_page=100"):
            return (comments or {}).get(path.split("/comments")[0], [])
        return (issues or {})[path]

    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(ask_owner, "gh_json", fake), \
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


class GhJson(unittest.TestCase):
    def test_reads_json_and_raises_on_failure(self):
        done = mock.Mock(returncode=0, stdout='{"state": "open"}', stderr="")
        with mock.patch.object(ask_owner.subprocess, "run", return_value=done) as run_:
            self.assertEqual(ask_owner.gh_json("repos/o/r/issues/12"), {"state": "open"})
        self.assertEqual(run_.call_args[0][0], ["gh", "api", "repos/o/r/issues/12"])
        failed = mock.Mock(returncode=1, stdout="", stderr="boom")
        with mock.patch.object(ask_owner.subprocess, "run", return_value=failed), \
                self.assertRaises(RuntimeError):
            ask_owner.gh_json("repos/o/r/issues/12")


I12 = "repos/o/r/issues/12"


class Gate(unittest.TestCase):
    def test_no_issue_cited_is_refused(self):
        rc, err, seen = run(["Rerun the flaky gateway test?"])
        self.assertEqual((rc, seen), (3, []))
        self.assertIn("scripts/flaky-to-author.py --repo", err)
        self.assertIn("Nothing was sent", err)

    def test_the_tracker_of_the_named_scenario_goes_on(self):
        rc, err, _ = run([NAMED], issues={I12: tracker()})
        self.assertEqual(rc, "proceeded", err)
        rc, err, _ = run(["Merge despite the flake?", "--context",
                          "test_slow_poll in tests/t.test.py, o/r#3 and o/r#12"],
                         issues={"repos/o/r/issues/3": tracker(key=None), I12: tracker()})
        self.assertEqual(rc, "proceeded", err)

    def test_an_assigned_but_unrelated_issue_is_refused(self):
        rc, err, _ = run([NAMED], issues={I12: tracker(key=("o/r", "tests/t.test.py", "test_other"))})
        self.assertEqual(rc, 3)
        self.assertIn("tracks test_other in tests/t.test.py", err)
        rc, err, _ = run([NAMED], issues={I12: tracker(key=None)})
        self.assertEqual(rc, 3)
        self.assertIn("no flaky key", err)
        rc, err, _ = run([NAMED], issues={I12: tracker(key=("o/r", "tests/other.test.py", "test_slow_poll"))})
        self.assertEqual(rc, 3)

    def test_the_question_must_name_the_scenario_and_file(self):
        for q in (f"Merge despite the flaky test? {ISSUE}",
                  f"Merge despite the flaky test_slow_poll? {ISSUE}",
                  f"Merge despite the flaky test_slow_poll_two in tests/t.test.py? {ISSUE}"):
            rc, err, _ = run([q], issues={I12: tracker()})
            self.assertEqual(rc, 3, q)
            self.assertIn("does not name that scenario and file", err)

    def test_closed_unassigned_pull_or_foreign_key_is_refused(self):
        cases = {"is not open": tracker(state="closed"), "has no assignee": tracker(assignees=()),
                 "is a pull request": tracker(pull=True),
                 "another repo": tracker(key=("x/y", "tests/t.test.py", "test_slow_poll"))}
        for want, issue in cases.items():
            rc, err, _ = run([NAMED], issues={I12: issue})
            self.assertEqual(rc, 3, want)
            self.assertIn(want, err)

    def test_a_cited_run_must_be_recorded_on_the_tracker(self):
        other = "https://github.com/o/r/actions/runs/99"
        rc, err, _ = run([NAMED + f" run {other}"], issues={I12: tracker()})
        self.assertEqual(rc, 3)
        self.assertIn(f"does not record the run {other}", err)
        rc, err, _ = run([NAMED + f" run {other}?pr=1"], issues={I12: tracker()},
                         comments={I12: [{"body": f"Failed again: {other}"}]})
        self.assertEqual(rc, "proceeded", err)
        rc, err, _ = run([NAMED + f" run {RUN}"], issues={I12: tracker()})
        self.assertEqual(rc, "proceeded", err)

    def test_an_unanswered_check_is_refused(self):
        rc, err, _ = run([NAMED], gh_error=RuntimeError("down"))
        self.assertEqual(rc, 3)
        self.assertIn("o/r#12 could not be checked", err)

    def test_a_question_without_flaky_is_unchanged(self):
        rc, _, seen = run(["Merge #123 despite the absent CLA check?"])
        self.assertEqual((rc, seen), ("proceeded", []))


if __name__ == "__main__":
    unittest.main()
