#!/usr/bin/env python3
"""flaky-to-author.py: a flaky test goes to the test's author, never to the owner.

- The scenario is located in the file (a Python def/class by indentation, a quoted JS/TS test
  name by its brackets, a defineSurface() object key to the end of its value); a scenario not in
  the file names no author (exit 3).
- The author is the login with the most blamed lines of the scenario; a tie goes to the login
  that wrote its first line; bots and unlinked commits count for nobody (none left: exit 3).
- The tracker is the open issue whose hidden key names exactly this repo, file and scenario, also
  for --issue N (else exit 6, nothing written); --run must be an Actions run permalink in --repo,
  and only the link rebuilt from its ids is published.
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
import subprocess
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("flaky_to_author", REPO / "skills" / "flaky-to-author" / "scripts" / "flaky-to-author.py")
fta = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fta)
KEY = fta.make_key("o/r", "tests/t.test.py", "test_slow_poll")
SHA = "0123456789abcdef0123456789abcdef01234567"

PY_FILE = """import unittest


class T(unittest.TestCase):
    @staticmethod
    def test_helper():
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

SURFACE_FILE = """import { defineSurface } from '@acceptance/harness';

const makeFlow = (destination) => ({ run: async (t) => t.check('ok', true) });

defineSurface('sample-surface', {
  byCard: makeFlow('dm'),
  inline: {
    desktop: true,
    run: async (t) => {
      t.check('x', { nested: 1 });
    },
  },
  shorthand,
  byInvoice: makeFlow('room'),
});
"""

RUN = "https://github.com/o/r/actions/runs/123"
BLAME_SHA = "a" * 40
DECORATOR_SHA = "b" * 40
ROSTER = {
    "alice": {"gh": "alice-gh", "stand": "@alice-agent:example.com", "room": "!room:example.com",
              "allowlisted": True},
    "carol": {"github": "carol-gh", "human": "@carol:example.com"},
}


class FakeGh:
    """Answers gh argv by route; records every write."""

    def __init__(self, text=PY_FILE, ranges=None, search=(), assignable=True, issues=None, comments=(), commit_message=""):
        self.text, self.ranges, self.search = text, ranges or [], list(search)
        self.issues, self.comments = issues or {}, list(comments)
        self.commit_message = commit_message
        self.assignable, self.writes, self.calls = assignable, [], []

    def __call__(self, args):
        self.calls.append(args)
        joined = " ".join(args)
        if args[:2] == ["api", "repos/o/r"]:
            return "main\n"
        if args[:2] == ["api", "repos/o/r/commits/main"]:
            return SHA + "\n"
        if "contents/" in joined:
            return self.text
        if args[:2] == ["api", "graphql"]:
            return json.dumps({"data": {"repository": {"object": {"blame": {"ranges": [
                {"startingLine": a, "endingLine": b,
                 "commit": {"oid": oid[0] if oid else BLAME_SHA,
                            "author": {"user": {"login": who} if who else None}}}
                for a, b, who, *oid in self.ranges]}}}}})
        if args[:2] == ["api", f"repos/o/r/commits/{BLAME_SHA}"]:
            return json.dumps({"commit": {"message": self.commit_message}})
        if args[:2] == ["api", f"repos/o/r/commits/{DECORATOR_SHA}"]:
            return json.dumps({"commit": {"message": "Add decorator\n\nStand: @backup:example.com"}})
        if "search/issues" in joined:
            return json.dumps({"items": self.search})
        if args[1].endswith("/comments?per_page=100"):
            return json.dumps(self.comments)
        if args[0] == "api" and args[1] in self.issues:
            return json.dumps(self.issues[args[1]])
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
        self.assertEqual(fta.locate(PY_FILE, "test_helper"), (5, 7))

    def test_quoted_name_runs_until_its_brackets_close(self):
        self.assertEqual(fta.locate(TS_FILE, "drains the queue"), (3, 7))
        self.assertEqual(fta.locate(TS_FILE, "other"), (9, 9))

    def test_a_one_line_def_ends_on_its_line(self):
        src = "class T:\n    def test_a(self): pass\n    def test_b(self):\n        pass\n"
        self.assertEqual(fta.locate(src, "test_a"), (2, 2))
        self.assertEqual(fta.locate(src, "test_b"), (3, 4))

    def test_a_multiline_decorator_belongs_to_the_def(self):
        src = ("class T:\n    def test_a(self):\n        x()\n\n    @mock.patch(\n        \"m(\",\n"
               "    )\n    @other\n    def test_b(self):\n        y = \")\"\n        z()\n")
        self.assertEqual(fta.locate(src, "test_b"), (5, 11))
        self.assertEqual(fta.locate(src, "test_a"), (2, 3))

    def test_brackets_in_strings_and_comments_do_not_count(self):
        src = 'test("a", () => {\n  s = "})";\n  t = \'\\\'(\';\n  f(); // }\n});\ntest("b", () => {});\n'
        self.assertEqual(fta.locate(src, "a"), (1, 5))
        self.assertEqual(fta.locate("test('x', () => {\n  f(\n", "x"), (1, 2))

    def test_parameterized_titles_are_found_by_the_shared_rule(self):
        src = ('test.each([\n  [1, 2],\n])("adds %i", (a, b) => {\n  expect(a).toBe(b);\n});\n'
               '@pytest.mark.parametrize("x", [1, 2], ids=["one", "two"])\ndef test_p(x):\n    pass\n'
               'CASES = [pytest.param(3, id="three")]\n')
        self.assertEqual(fta.locate(src, "adds %i"), (1, 5))
        self.assertEqual(fta.locate(src, "two"), (6, 6))
        self.assertEqual(fta.locate(src, "three"), (9, 9))
        self.assertEqual(fta.locate(src, "test_p"), (6, 8))
        self.assertIsNone(fta.locate("x = 'some string'\n", "some string"))

    def test_a_prefix_is_not_the_scenario(self):
        self.assertIsNone(fta.locate(PY_FILE, "test_slow"))

    def test_an_object_key_scenario_runs_until_its_value_ends(self):
        self.assertEqual(fta.locate(SURFACE_FILE, "byInvoice"), (14, 14))
        self.assertEqual(fta.locate(SURFACE_FILE, "inline"), (7, 12))
        self.assertEqual(fta.locate(SURFACE_FILE, "shorthand"), (13, 13))
        self.assertIsNone(fta.locate(SURFACE_FILE, "nested"))
        src = "defineSurface('s', {\n  a: {\n    run: () => /x\\/\\//.test(y),\n  },\n  b: run,\n});\n"
        self.assertEqual(fta.locate(src, "a"), (2, 4))
        self.assertEqual(fta.locate(src, "b"), (5, 5))
        src = "defineSurface('s', {\n  a: () => {\n    if (x) /[}]/.test(y);\n  },\n  b: run,\n});\n"
        self.assertEqual((fta.locate(src, "a"), fta.locate(src, "b")), ((2, 4), (5, 5)))
        src = "const shared = { byCard: old };\ndefineSurface('s', {\n  ...shared,\n  byCard: replacement,\n});\n"
        self.assertEqual(fta.locate(src, "byCard"), (4, 4))
        shadowed = ("const cases = { byCard: old };\nfunction f() {\n  const cases = importedCases;\n"
                    "  defineSurface('s', cases);\n}\n")
        self.assertIsNone(fta.locate(shadowed, "byCard"))

    def test_a_key_whose_lines_cant_be_read_is_refused(self):
        overridable = "defineSurface('s', {\n  byCard: oldFlow,\n  ...imported,\n  byInvoice: run,\n});\n"
        generic = ("defineSurface('s', {\n  byCard: makeFlow<Context,\n    Extra>({\n      run: () => go(),\n"
                   "    }),\n  byInvoice: run,\n});\n")
        for src, why in ((overridable, "may replace it"), (generic, "type arguments")):
            with self.assertRaises(fta.UncertainScenario) as caught:
                fta.locate(src, "byCard")
            self.assertIn(why, str(caught.exception))
        self.assertEqual(fta.locate(overridable, "byInvoice"), (4, 4))
        phantom = "defineSurface('s', {\n  byCard: make<A, Phantom, B>({ run }),\n  byInvoice: run,\n});\n"
        for name in ("Phantom", "byInvoice"):
            with self.assertRaises(fta.UncertainScenario):
                fta.locate(phantom, name)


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
        self.assertIn("cite: flaky: o/r#77 tests/t.test.py::test_slow_poll", out)
        ask = next(l for l in out.splitlines() if l.startswith("ask: "))
        self.assertIn("notify_reviewers.py --reviewers alice --kind ask --repo o/r", ask)
        self.assertIn("issues/77", ask)
        self.assertTrue(ask.endswith("--send"))
        create = gh.writes[0]
        fields = dict(a.split("=", 1) for a in create if "=" in a)
        self.assertEqual(fields["assignees[]"], "alice-gh")
        self.assertIn(RUN, fields["body"])
        self.assertTrue(fta.key_matches(fta.read_key(fields["body"]), "o/r", "tests/t.test.py",
                                        "test_slow_poll"))
        self.assertIsNone(fta._PRIVATE.search(fields["body"] + fields["title"]))

    def test_the_file_read_and_the_blame_use_the_same_commit(self):
        gh = FakeGh(ranges=[(1, 20, "alice-gh")])
        rc, out, _ = run(BASE + ["--dry-run"], gh)
        self.assertEqual(rc, 0)
        contents = next(c for c in gh.calls if "contents/" in " ".join(c))
        blame = next(c for c in gh.calls if c[:2] == ["api", "graphql"])
        self.assertTrue(contents[-1].endswith(f"?ref={SHA}"), contents)
        self.assertIn(f"ref={SHA}", blame)
        self.assertIn(f"on main at {SHA[:12]}", out)
        bad = FakeGh(ranges=[(1, 20, "alice-gh")])
        bad_call = bad.__call__

        def not_a_sha(args):
            return "main\n" if "commits/" in args[1] else bad_call(args)
        rc, _, err = run(BASE, not_a_sha)
        self.assertEqual(rc, 1)
        self.assertIn("did not resolve to a commit sha", err)

    def test_a_shell_check_is_filed_and_cited_under_the_title_the_file_gives_it(self):
        text = ("#!/usr/bin/env bash\n"
                'check() { if [ "$1" = 0 ]; then echo "  ok  $2"; else echo "  FAIL $2"; fi; }\n\n'
                'out="$(launch)"\ncheck $? "skips the wait (${s}s elapsed)"\n\ncheck $? "keeps the URL"\n')
        argv = ["--repo", "o/r", "--test-file", "tests/t.test.sh", "--run", RUN, "--scenario"]
        title = "skips the wait (…s elapsed)"
        for name in ("skips the wait (6s elapsed)", title):
            gh = FakeGh(ranges=[(1, 3, "alice-gh"), (4, 5, "bob"), (6, 9, "alice-gh")])
            gh.text = text
            rc, out, err = run([*argv, name], gh, roster={"bob": {**ROSTER["alice"], "github": "bob"}})
            self.assertIn("scenario: tests/t.test.sh:4-5 on main", out, err)
            self.assertIn("author: bob (2 of 2 lines", out)
            self.assertIn(f"cite: flaky: o/r#77 tests/t.test.sh::{title}\n", out)
            body = dict(a.split("=", 1) for a in gh.writes[0] if "=" in a)["body"]
            self.assertTrue(fta.key_matches(fta.read_key(body), "o/r", "tests/t.test.sh", title))
        gh = FakeGh(ranges=[(1, 9, "bob")])
        gh.text = text
        rc, _, err = run([*argv, "skips the wait"], gh)
        self.assertEqual((rc, gh.writes), (3, []), "part of a title names no check")
        self.assertIn("no scenario 'skips the wait'", err)

    CHECK_PY = ("def check(name: str, cond: bool, detail: str = '') -> None:\n"
                "    print(('  ok   ' if cond else '  FAIL ') + name + (f' — {detail}' if detail else ''))\n\n\n"
                "def scenario(h):\n"
                "    pid = claim(h)\n"
                '    check("the claim still names the dead watcher",\n'
                "          pid == str(h.pid), pid)\n\n"
                '    check(f"stops within {limit}s of the signal", stopped(h))\n')

    def test_a_python_check_is_filed_and_cited_by_its_title(self):
        argv = ["--repo", "o/r", "--test-file", "tests/t.test.py", "--run", RUN, "--scenario"]
        for name, title, lines, count in (
                ("the claim still names the dead watcher",) * 2 + ("5-8", 4),
                ("stops within 15s of the signal", "stops within …s of the signal", "10-10", 1)):
            gh = FakeGh(ranges=[(1, 4, "alice-gh"), (5, 10, "bob")])
            gh.text = self.CHECK_PY
            rc, out, err = run([*argv, name], gh, roster={"bob": {**ROSTER["alice"], "github": "bob"}})
            self.assertIn(f"scenario: tests/t.test.py:{lines} on main", out, err)
            self.assertIn(f"author: bob ({count} of {count} lines", out)
            self.assertIn(f"cite: flaky: o/r#77 tests/t.test.py::{title}\n", out)
        gh = FakeGh(ranges=[(1, 9, "bob")])
        gh.text = self.CHECK_PY
        rc, _, err = run([*argv, "the claim still names"], gh)
        self.assertEqual((rc, gh.writes), (3, []), "part of a title names no check")

    def test_a_row_of_a_case_table_is_filed_and_cited_by_its_title(self):
        gh = FakeGh(ranges=[(1, 2, "alice-gh"), (3, 4, "bob"), (5, 9, "alice-gh")])
        gh.text = ("CASES = [\n    ('keeps it', 1),\n    ('4) drops it: no tunnel',\n     2),\n]\n"
                   "for name, n in CASES:\n    status = 'PASS' if run(n) else 'FAIL'\n    print(f'  {status} {name} ({n})')\n")
        rc, out, err = run(["--repo", "o/r", "--test-file", "tests/t.test.py", "--run", RUN,
                            "--scenario", "4) drops it: no tunnel"], gh, roster={"bob": {**ROSTER["alice"], "github": "bob"}})
        self.assertIn("scenario: tests/t.test.py:3-4 on main", out, err)
        self.assertIn("author: bob (2 of 2 lines", out)
        self.assertIn("cite: flaky: o/r#77 tests/t.test.py::4) drops it: no tunnel\n", out)

    def test_dry_run_writes_nothing(self):
        gh = FakeGh(ranges=[(1, 20, "alice-gh")])
        rc, out, _ = run(BASE + ["--dry-run"], gh)
        self.assertEqual(rc, 0)
        self.assertEqual(gh.writes, [])
        self.assertIn("dry run: would open", out)
        self._preview_only(out)
        gh = FakeGh(ranges=[(1, 20, "alice-gh")], search=[
            {"number": 9, "state": "open", "title": "flaky: test_slow_poll", "html_url": "u9",
             "assignees": [], "body": KEY}])
        rc, out, _ = run(BASE + ["--dry-run"], gh)
        self.assertEqual((rc, gh.writes), (0, []))
        self.assertIn("issue: u9", out)
        self._preview_only(out)

    def _preview_only(self, out):
        self.assertIn("ask (dry run — not sent, not assigned): ", out)
        self.assertNotIn("--send", out)
        self.assertNotIn("assigned to you", out)
        self.assertNotIn("cite: ", out)

    def test_an_open_issue_is_reused_assigned_and_told_of_the_run(self):
        other_file = fta.make_key("o/r", "tests/other.test.py", "test_slow_poll")
        gh = FakeGh(ranges=[(1, 20, "alice-gh")], search=[
            {"number": 7, "state": "open", "title": "flaky: test_slow_poll", "html_url": "u7"},
            {"number": 8, "state": "open", "title": "flaky: test_slow_poll", "html_url": "u8",
             "body": other_file},
            {"number": 9, "state": "open", "title": "flaky: test_slow_poll in tests/t.test.py",
             "html_url": "u9", "assignees": [], "body": KEY}])
        rc, out, _ = run(BASE, gh, dup=(1, "should not run"))
        self.assertEqual(rc, 0)
        self.assertIn("issue: u9 (assigned to alice-gh)", out)
        self.assertTrue(gh.writes[0][3].endswith("/issues/9/assignees"))
        self.assertIn(f"body=Failed again: {RUN}", gh.writes[1])

    def test_a_run_already_on_the_tracker_gets_no_second_comment(self):
        hit = {"number": 9, "state": "open", "title": "flaky: test_slow_poll", "html_url": "u9",
               "assignees": [{"login": "alice-gh"}], "body": KEY}
        gh = FakeGh(ranges=[(1, 20, "alice-gh")], search=[hit],
                    comments=[{"body": f"Failed again: {RUN}?check_suite_focus=true"}])
        self.assertEqual(run(BASE, gh)[0], 0)
        self.assertEqual(gh.writes, [])

    def test_issue_n_must_be_this_scenarios_open_tracker(self):
        base = {"number": 9, "state": "open", "html_url": "u9", "assignees": [], "body": KEY}
        bad = {"another scenario": {**base, "body": fta.make_key("o/r", "tests/t.test.py", "test_other")},
               "another file": {**base, "body": fta.make_key("o/r", "tests/x.test.py", "test_slow_poll")},
               "no flaky key": {**base, "body": "flaky, see logs"},
               "not open": {**base, "state": "closed"},
               "pull request": {**base, "pull_request": {}}}
        for why, issue in bad.items():
            gh = FakeGh(ranges=[(1, 20, "alice-gh")], issues={"repos/o/r/issues/9": issue})
            rc, out, err = run(BASE + ["--issue", "9"], gh)
            self.assertEqual((rc, gh.writes), (6, []), why)
            self.assertNotIn("ask: ", out)
            self.assertIn("is not the open tracker", err)
        # A keyless tracker is told the exact line that adopts it.
        self.assertIn(KEY, fta.tracker_problem(bad["no flaky key"], "o/r", "tests/t.test.py", "test_slow_poll"))
        gh = FakeGh(ranges=[(1, 20, "alice-gh")], issues={"repos/o/r/issues/9": base})
        rc, out, _ = run(BASE + ["--issue", "9"], gh)
        self.assertEqual(rc, 0)
        self.assertIn("issue: u9 (assigned to alice-gh)", out)

    def test_the_run_is_a_permalink_in_the_repo_rebuilt_from_its_ids(self):
        gh = FakeGh(ranges=[(1, 20, "alice-gh")])
        messy = "https://github.com/O/R/actions/runs/123/job/456/?pr=9#step:3:1"
        rc, out, _ = run(BASE[:-1] + [messy], gh)
        self.assertEqual(rc, 0)
        body = dict(a.split("=", 1) for a in gh.writes[0] if "=" in a)["body"]
        self.assertIn("Failing run: https://github.com/o/r/actions/runs/123/job/456\n", body)
        self.assertNotIn("pr=9", body + out)
        self.assertNotIn("step:3", body + out)
        for bad in ("https://github.com/x/y/actions/runs/123", "http://github.com/o/r/actions/runs/1",
                    "https://github.com/o/r/pull/5", "https://evil.example/o/r/actions/runs/1",
                    "https://github.com/o/r/actions/runs/1/attempts/2"):
            gh = FakeGh()
            self.assertEqual(run(BASE[:-1] + [bad], gh)[0], 1, bad)
            self.assertEqual(gh.calls, [])

    def test_a_gate_that_does_not_pass_opens_nothing(self):
        for dup in ((1, "DO NOT FILE #5"), (2, "CANNOT ANSWER")):
            gh = FakeGh(ranges=[(1, 20, "alice-gh")])
            rc, out, err = run(BASE, gh, dup=dup)
            self.assertEqual((rc, gh.writes), (5, []))
            self.assertIn("--issue N", err)
        gh = FakeGh(ranges=[(1, 20, "alice-gh")])
        rc, _, _ = run(BASE + ["--not-a-duplicate", "unrelated"], gh, dup=(1, "x"))
        self.assertEqual((rc, len(gh.writes)), (0, 1))

    def test_an_object_key_scenario_names_its_author(self):
        gh = FakeGh(text=SURFACE_FILE, ranges=[(1, 13, "bob"), (14, 14, "alice-gh"), (15, 16, "bob")])
        rc, out, err = run(["--repo", "o/r", "--test-file", "acceptance/s/page.jsx", "--scenario",
                            "byInvoice", "--run", RUN], gh)
        self.assertEqual(rc, 0, err)
        self.assertIn("author: alice-gh (1 of 1 lines", out)
        self.assertIn("cite: flaky: o/r#77 acceptance/s/page.jsx::byInvoice", out)

    def test_no_author_exits_3(self):
        rc, _, err = run(BASE, FakeGh(ranges=[(1, 20, "")]))
        self.assertEqual(rc, 3)
        self.assertIn("no author can be named", err)
        rc, _, _ = run(BASE[:-3] + ["missing_one", "--run", RUN], FakeGh())
        self.assertEqual(rc, 3)

    def test_a_key_a_later_spread_may_replace_names_no_author(self):
        src = "defineSurface('s', {\n  byCard: oldFlow,\n  ...imported,\n  byInvoice: run,\n});\n"
        gh = FakeGh(text=src, ranges=[(1, 5, "alice-gh")])
        rc, out, err = run(["--repo", "o/r", "--test-file", "acceptance/s/page.jsx", "--scenario", "byCard",
                            "--run", RUN], gh)
        self.assertEqual((rc, out, gh.writes), (3, "", []))
        self.assertIn("which may replace it or hide where it ends; no author can be named", err)

    def test_a_key_behind_spaced_type_arguments_names_no_author(self):
        src = ("defineSurface('s', {\n  byCard: makeFlow <Context, Extra>({\n    run: async (t) => {\n"
               "      await t.check('ok', true);\n    },\n  }),\n  byInvoice: run,\n});\n")
        for scenario in ("byCard", "byInvoice"):
            gh = FakeGh(text=src, ranges=[(1, 1, "bob"), (2, 6, "alice-gh"), (7, 8, "bob")])
            rc, out, err = run(["--repo", "o/r", "--test-file", "acceptance/s/page.tsx", "--scenario", scenario,
                                "--run", RUN], gh)
            self.assertEqual((rc, out, gh.writes), (3, "", []), scenario)
            self.assertIn("no author can be named", err)
            self.assertFalse(any(c[:2] == ["api", "graphql"] for c in gh.calls), "no blame on a guess")

    def test_a_key_behind_nested_spaced_type_arguments_names_no_author(self):
        src = ("defineSurface('s', {\n  byCard: make <A <B <C>>, Extra>({\n    run: async (t) => {\n"
               "      await t.check('ok', true);\n    },\n  }),\n  byInvoice: run,\n});\n")
        for scenario in ("byCard", "byInvoice"):
            gh = FakeGh(text=src, ranges=[(1, 1, "bob"), (2, 6, "alice-gh"), (7, 8, "bob")])
            rc, out, err = run(["--repo", "o/r", "--test-file", "acceptance/s/page.tsx", "--scenario", scenario,
                                "--run", RUN], gh)
            self.assertEqual((rc, out, gh.writes), (3, "", []), scenario)
            self.assertIn("no author can be named", err)

    def test_a_key_after_two_comparisons_names_its_author(self):
        src = ("defineSurface('s', {\n  first: count < limit,\n  second: total > floor,\n"
               "  checkout: run,\n});\n")
        gh = FakeGh(text=src, ranges=[(1, 3, "bob"), (4, 4, "alice-gh"), (5, 5, "bob")])
        rc, out, err = run(["--repo", "o/r", "--test-file", "acceptance/s/page.tsx", "--scenario", "checkout",
                            "--run", RUN], gh)
        self.assertEqual(rc, 0, err)
        self.assertIn("author: alice-gh (1 of 1 lines", out)
        self.assertIn("cite: flaky: o/r#77 acceptance/s/page.tsx::checkout", out)

    def test_a_title_two_scenarios_share_names_no_author(self):
        dup = 'test("same", () => {\n  a();\n});\ntest.skip("same", () => {});\n'
        with self.assertRaises(fta.AmbiguousScenario) as caught:
            fta.locate(dup, "same")
        self.assertEqual(caught.exception.lines, [1, 4])
        gh = FakeGh(text=dup, ranges=[(1, 4, "alice-gh")])
        rc, out, err = run(["--repo", "o/r", "--test-file", "tests/q.test.ts", "--scenario", "same",
                            "--run", RUN], gh)
        self.assertEqual((rc, out, gh.writes), (3, "", []))
        self.assertIn("2 scenarios in tests/q.test.ts on main are titled 'same' (lines 1, 4)", err)
        self.assertFalse(any(c[:2] == ["api", "graphql"] for c in gh.calls), "no blame on a guess")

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



class SharedLogin(unittest.TestCase):
    roster = {
        "shared": {"gh": "shared", "human": "@owner:example.com",
                   "identity_caveat": "Shared GitHub login"},
        "reviewer": {"stand": "@reviewer:example.com", "human": "@owner:example.com",
                     "room": "!room:example.com", "stand_label": "Echo Act Mini"},
        "backup": {"stand": "@backup:example.com", "room": "!room:example.com"},
        "other": {"stand": "@other:example.com", "room": "!other:example.com",
                  "human": "@other-human:example.com"},
    }

    def invoke(self, message, default="", roster=None):
        gh = FakeGh(ranges=[(1, 20, "shared")], commit_message=message)
        with mock.patch.object(fta, "shared_default", return_value=default):
            rc, out, err = run(BASE, gh, roster=roster if roster is not None else self.roster)
        return rc, out, err, gh

    def test_blame_commit_stand_beats_default(self):
        rc, out, err, gh = self.invoke(
            "Add test\n\nStand: Echo Act Mini\nSigned-off-by: Someone <a@example.com>", "backup")
        self.assertEqual(rc, 0, err)
        self.assertIn("agent: @reviewer:example.com (roster key reviewer) via Stand trailer", out)
        self.assertIn(f"repos/o/r/commits/{BLAME_SHA}", [a[1] for a in gh.calls])
        self.assertIn("assignees[]=shared", gh.writes[0])
        self.assertIn("with nothing after the scenario name", out)

    # Sanitized structure of GitHub squash 3e2afaae: repeated Stand lines
    # within squashed commit bodies, then GitHub's own attribution footer.
    squash = (
        "Change tests (#123)\n\n* Add the scenario\n\n"
        "Stand: Reviewer (@reviewer:example.com)\nOther-Trailer: first\n\n"
        "* Rename the fixture\n\n"
        "Stand: REVIEWER (@REVIEWER:EXAMPLE.COM)\nOther-Trailer: second\n\n"
        "---------\n\nCo-authored-by: Example <fixture@example.invalid>"
    )

    def test_github_squash_with_agreeing_stands_selects_the_agent(self):
        rc, out, err, _ = self.invoke(self.squash, "backup")
        self.assertEqual(rc, 0, err)
        self.assertIn("agent: @reviewer:example.com (roster key reviewer) via Stand trailer", out)

    def test_conflicting_squashed_stands_keep_exit_4_without_default(self):
        text = self.squash.replace("@REVIEWER:EXAMPLE.COM", "@other:example.com")
        rc, out, err, _ = self.invoke(text)
        self.assertEqual(rc, 4, out)
        self.assertIn("agent: NONE", err)
        self.assertNotIn("ask:", out)

    def test_ordinary_body_is_not_a_trailer(self):
        text = self.squash.replace("---------\n\n", "")
        rc, out, err, _ = self.invoke(text)
        self.assertEqual(rc, 4, out)
        self.assertIn("agent: NONE", err)

    def test_shared_blame_uses_definition_commit_not_decorator_commit(self):
        gh = FakeGh(ranges=[(5, 5, "shared", DECORATOR_SHA), (6, 7, "shared", BLAME_SHA)],
                    commit_message="Add test\n\nStand: Echo Act Mini")
        argv = ["test_helper" if value == "test_slow_poll" else value for value in BASE]
        rc, out, err = run(argv, gh, roster=self.roster)
        self.assertEqual(rc, 0, err)
        self.assertIn("agent: @reviewer:example.com (roster key reviewer) via Stand trailer", out)
        self.assertNotIn(f"repos/o/r/commits/{DECORATOR_SHA}", [a[1] for a in gh.calls])

    def test_author_tie_prefers_the_declaration_over_a_decorator(self):
        ranges = [(5, 5, "decorator"), (6, 6, "author")]
        self.assertEqual(fta.name_author(ranges, 5, 6, declaration=6)[0], "author")

    def test_bad_blame_oid_and_missing_commit_fall_back_without_guessing(self):
        def gh(args):
            raise fta.GhError("commit not readable")
        self.assertEqual(fta.commit_stand(gh, "o/r", BLAME_SHA), "")
        self.assertEqual(fta.commit_stand(lambda args: self.fail(args), "o/r", "not-an-oid"), "")

    def test_no_trailer_uses_the_default_but_does_not_claim_authorship(self):
        rc, out, err, _ = self.invoke("Add test\n\nNo attribution attached.", "backup")
        self.assertEqual(rc, 0, err)
        self.assertIn("via shared-login manifest default", out)
        self.assertIn("default triage agent", out)
        self.assertNotIn("you as its author", out)

    def test_unmatched_or_unrelated_trailer_uses_the_default(self):
        for label in ("not-in-roster", "@other:example.com"):
            rc, out, err, _ = self.invoke(f"Add test\n\nStand: {label}", "backup")
            self.assertEqual(rc, 0, err)
            self.assertIn("agent: @backup:example.com", out)

    def test_no_valid_trailer_or_default_keeps_exit_4(self):
        for message in ("Add test\n\nNo attribution attached.",
                        "Stand: Echo Act Mini\n\nThis is body prose.",
                        "Add test\n\nStand: Echo Act Mini\nStand: @reviewer:example.com"):
            rc, out, err, gh = self.invoke(message)
            self.assertEqual(rc, 4, out)
            self.assertIn("agent: NONE", err)
            self.assertIn("assignees[]=shared", gh.writes[0])
            self.assertNotIn("ask:", out)

    def test_explicit_refusal_does_not_fall_back(self):
        roster = dict(self.roster, shared=dict(self.roster["shared"], allowlisted=False))
        rc, out, err, gh = self.invoke("Add test\n\nStand: Echo Act Mini", "backup", roster)
        self.assertEqual(rc, 4, err)
        self.assertNotIn(f"repos/o/r/commits/{BLAME_SHA}", [a[1] for a in gh.calls])

    def test_the_default_is_read_from_the_manifest(self):
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as d:
            root = Path(d)
            (root / "manifest.json").write_text('{"config":{"default_shared_login_agent":"backup"}}')
            with mock.patch.object(fta, "__file__", str(root / "scripts" / "flaky-to-author.py")):
                self.assertEqual(fta.shared_default(), "backup")

    def test_blame_commit_takes_a_unique_plurality_and_refuses_a_tie(self):
        author = "shared"
        ranges = [(1, 2, "other", "x"), (3, 10, author, "aaa"), (11, 20, author, "bbb")]
        self.assertEqual(fta.blame_commit(ranges, author, 1, 20), "bbb")
        self.assertEqual(fta.blame_commit(ranges, author, 1, 18), "")

    def test_commit_stand_reads_nothing_from_a_message_that_is_not_a_trailer_block(self):
        oid = "a" * 40
        for message in (123, "Stand: Echo Act Mini"):
            gh = lambda args, message=message: json.dumps({"commit": {"message": message}})  # noqa: E731
            self.assertEqual(fta.commit_stand(gh, "o/r", oid), "")

    def test_shared_default_is_blank_without_a_readable_manifest(self):
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as d:
            root = Path(d)
            fake = str(root / "scripts" / "flaky-to-author.py")
            with mock.patch.object(fta, "__file__", fake):
                self.assertEqual(fta.shared_default(), "")
            (root / "manifest.json").write_text("not json")
            with mock.patch.object(fta, "__file__", fake):
                self.assertEqual(fta.shared_default(), "")

class Wrappers(unittest.TestCase):
    """The real gh, duplicate-check and roster seams, with subprocess mocked."""

    def test_run_gh(self):
        ok = mock.Mock(returncode=0, stdout="out", stderr="")
        with mock.patch.object(fta.subprocess, "run", return_value=ok) as run_:
            self.assertEqual(fta.run_gh(["api", "x"]), "out")
        self.assertEqual(run_.call_args[0][0], ["gh", "api", "x"])
        bad = mock.Mock(returncode=1, stdout="", stderr="nope")
        with mock.patch.object(fta.subprocess, "run", return_value=bad), \
                self.assertRaisesRegex(fta.GhError, "rc=1 nope"):
            fta.run_gh(["api", "x"])
        for exc in (OSError("no gh"), subprocess.TimeoutExpired("gh", 60)):
            with mock.patch.object(fta.subprocess, "run", side_effect=exc), \
                    self.assertRaises(fta.GhError):
                fta.run_gh(["api", "x"])

    def test_unparseable_answer_is_a_gh_error(self):
        with self.assertRaisesRegex(fta.GhError, "unparseable"):
            fta._json(lambda args: "not json", ["api", "x"])

    def test_run_dup_check(self):
        done = mock.Mock(returncode=1, stdout="DO NOT FILE\n", stderr="warn\n")
        with mock.patch.object(fta.subprocess, "run", return_value=done) as run_:
            self.assertEqual(fta.run_dup_check("o/r", "t"), (1, "DO NOT FILE\nwarn"))
        argv = run_.call_args[0][0]
        self.assertEqual(argv[1:], [str(fta.DUP_CHECK), "--repo", "o/r", "--title", "t"])
        with mock.patch.object(fta, "DUP_CHECK", Path("/nonexistent/gh-duplicate-check.py")):
            rc, why = fta.run_dup_check("o/r", "t")
        self.assertEqual(rc, 2)
        self.assertIn("not installed", why)

    def test_load_notify_is_the_reviewer_notifier(self):
        nr = fta.load_notify()
        for name in ("load_roster", "resolve", "roster_login"):
            self.assertTrue(callable(getattr(nr, name)), name)

    def test_the_default_roster_loader_is_notify_reviewers(self):
        fake = mock.Mock(load_roster=mock.Mock(return_value=ROSTER), resolve=fta.load_notify().resolve,
                         roster_login=fta.load_notify().roster_login)
        with mock.patch.object(fta, "load_notify", return_value=fake):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = fta.main(BASE, gh=FakeGh(ranges=[(1, 20, "alice-gh")]),
                              dup_check=lambda r, t: (0, ""))
        self.assertEqual(rc, 0, err.getvalue())
        fake.load_roster.assert_called_once_with()

    def test_an_unreadable_roster_is_no_agent(self):
        def boom():
            raise SystemExit("no roster at any host")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = fta.main(BASE, gh=FakeGh(ranges=[(1, 20, "alice-gh")]), dup_check=lambda r, t: (0, ""),
                          roster_loader=boom)
        self.assertEqual(rc, 4)
        self.assertIn("roster unreadable: no roster at any host", err.getvalue())

    def test_a_blame_answer_without_ranges_is_a_gh_error(self):
        with self.assertRaisesRegex(fta.GhError, "no ranges"):
            fta.blame_lines(lambda args: '{"data": {"repository": null}}', "o/r", "main", "t.py")

    def test_a_run_in_the_body_needs_no_comment_lookup(self):
        def no_calls(args):
            raise AssertionError(args)
        self.assertTrue(fta.run_recorded(no_calls, "o/r", {"number": 9, "body": f"run {RUN}"}, RUN))

    def test_the_ask_carries_the_task_id(self):
        cmd = fta.notify_command("alice", "o/r", "look", task="task-1")
        self.assertIn("--task task-1 --send", cmd)

    def test_github_down_while_naming_the_author_exits_1(self):
        def down(args):
            raise fta.GhError("gh api: rc=1 down")
        rc, _, err = run(BASE, down)
        self.assertEqual(rc, 1)
        self.assertIn("GitHub could not answer", err)

    def test_github_down_while_filing_exits_1_and_prints_no_ask(self):
        gh = FakeGh(ranges=[(1, 20, "alice-gh")])
        real = gh.__call__

        def flaky_search(args):
            if "search/issues" in " ".join(args):
                raise fta.GhError("search down")
            return real(args)
        rc, out, err = run(BASE, flaky_search)
        self.assertEqual(rc, 1)
        self.assertNotIn("ask: ", out)
        self.assertNotIn("cite: ", out)


if __name__ == "__main__":
    unittest.main()
