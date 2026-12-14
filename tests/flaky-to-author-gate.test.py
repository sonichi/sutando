#!/usr/bin/env python3
"""The flaky-to-author skill's owner-question gate (flaky_gate.refusal) refuses a flaky-test
question unless every flake it is about cites its own tracker. ask-owner's wiring of the gate is
pinned in tests/ask-owner-question-gate.test.py.

- The matcher: flaky / flakey / flake(s) / flaked / flakiness in prose, in the question or
  --context; a path or file name holding the word (flaky-to-author.py) is not a mention,
  nor is "flak" inside another word.
- A flake is cited only as a line `flaky: OWNER/NAME#N FILE::SCENARIO` (the scenario runs to the
  end of the line). Each cited issue must be an
  open, assigned issue whose flaky key names exactly that repo, file and scenario; a test file or
  test_* name outside the cite lines, or an Actions run no tracker records, refuses. So a valid
  tracker in background context cannot clear a question about another flake, and a question about
  several flakes needs a tracker for each. The cited file's own scenario list (read from GitHub)
  decides which other scenarios the prose may not name: a second JS/TS title in the same file
  needs its own cite line, quoted or not; a title under 4 characters counts only when quoted.
- A refusal names the flaky-to-author.py command; a question with no flaky mention passes.
GitHub is a fake; no network.
"""
import contextlib
import importlib.util
import io
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
SKILL = REPO / "skills" / "flaky-to-author" / "scripts"
_spec = importlib.util.spec_from_file_location("flaky_gate", SKILL / "flaky_gate.py")
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)
make_key = gate.sys.modules["flaky_key"].make_key

RUN = "https://github.com/o/r/actions/runs/55"
A = ("o/r", "tests/t.test.py", "test_slow_poll")
B = ("o/r", "tests/u.test.py", "test_other")
CITE_A = "flaky: o/r#12 tests/t.test.py::test_slow_poll"
CITE_B = "flaky: o/r#13 tests/u.test.py::test_other"
NAMED = f"Merge despite the flaky test below?\n{CITE_A}"


I12, I13 = "repos/o/r/issues/12", "repos/o/r/issues/13"


def tracker(state="open", assignees=("amy",), key=A, body_extra="", pull=False):
    issue = {"state": state, "assignees": [{"login": a} for a in assignees],
             "body": f"Failing run: {RUN}\n" + (make_key(*key) if key else "") + body_extra}
    if pull:
        issue["pull_request"] = {}
    return issue


FILES = {"repos/o/r/contents/tests/t.test.py": "def test_slow_poll():\n    pass\n",
         "repos/o/r/contents/tests/u.test.py": "def test_other():\n    pass\n"}
JS_FILE = ('import { test } from "node:test";\n'
           'test("drains the queue", async () => {});\n'
           'test("retries once", () => {});\n'
           'it("ok", () => {});\n')


def run(argv, issues=None, comments=None, gh_error=None, files=None):
    seen = []

    def fake(path):
        seen.append(path)
        if gh_error:
            raise gh_error
        if path.endswith("/comments?per_page=100"):
            return (comments or {}).get(path.split("/comments")[0], [])
        return (issues or {})[path]

    out, err = io.StringIO(), io.StringIO()
    def fake_text(path):
        seen.append(path)
        if path not in (files or FILES):
            raise RuntimeError("404")
        return (files or FILES)[path]

    question = argv[0]
    context = argv[argv.index("--context") + 1] if "--context" in argv else None
    with mock.patch.object(gate, "gh_json", fake), mock.patch.object(gate, "gh_text", fake_text), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        why = gate.refusal(question, context)
    # 3 / "proceeded" mirror what ask-owner does with the answer (exit 3, or asks).
    return (3 if why else "proceeded"), why, seen


class Matcher(unittest.TestCase):
    def test_flaky_words(self):
        for text in ("a flaky test", "Flakey suite", "one flake", "it flaked twice", "flakes in CI",
                     "test flakiness", "is it flaky?", "the test is flaky.", "(flaky)"):
            self.assertTrue(gate.mentions_flaky(text), text)
        for text in ("snowflake ids", "unflakeable", "merge #12?", "", "flake8 config"):
            self.assertFalse(gate.mentions_flaky(text), text)
        self.assertTrue(gate.mentions_flaky("merge?", "CI is flaky"))

    def test_a_path_is_not_a_mention(self):
        for text in ("skills/flaky-to-author/scripts/flaky-to-author.py", "tests/flaky-to-author.test.py",
                     "skills/flaky-to-author/scripts/flaky_key.py",
                     "conflict in ./flaky.py and docs/flaky/notes.md", "skills/x/flakes-list.txt"):
            self.assertFalse(gate.mentions_flaky(text), text)


class NameTokens(unittest.TestCase):
    CORE = ("Merge #7271 flaky-to-author: a shared GitHub login resolves its agent from the blame "
            "commit?\nChanged skills/flaky-to-author/scripts/flaky_gate.py")

    def test_the_core_merge_card_is_not_refused(self):
        rc, err, seen = run([self.CORE])
        self.assertEqual((rc, seen), ("proceeded", []), err)

    def test_names_refs_code_and_urls_are_not_mentions(self):
        for text in ("flaky_gate.py moved", "test-flaky-x and flaky-key", "branch fix/flaky-gate",
                     "see `the flaky one` here", "```\nthe flaky test\n```", "https://github.com/o/r/pull/7271/flaky",
                     "https://github.com/o/r/issues/9", 'PR #7271 "a flaky title" merge?',
                     "#7271 flaky-to-author: x, y"):
            self.assertFalse(gate.mentions_flaky(text), text)

    def test_a_bare_word_still_triggers(self):
        for text in ("Can we rerun the flaky test in CI?", "the flakes again", "flakiness is up",
                     "flaky-to-author PR is in, and also the flaky test", "x. It is flaky.",
                     "see #7271 and the flaky test", "`code` then flake"):
            self.assertTrue(gate.mentions_flaky(text), text)

    def test_gate_outcomes(self):
        rc, err, _ = run(["Can we rerun the flaky test in CI?"])
        self.assertEqual(rc, 3, err)
        rc, err, _ = run([self.CORE + "\nand also the flaky test"])
        self.assertEqual(rc, 3, err)
        rc, err, _ = run([f"flaky-to-author PR merge?\n{CITE_A}"], issues={I12: tracker()})
        self.assertEqual(rc, "proceeded", err)


class GhJson(unittest.TestCase):
    def test_reads_json_and_raises_on_failure(self):
        done = mock.Mock(returncode=0, stdout='{"state": "open"}', stderr="")
        with mock.patch.object(gate.subprocess, "run", return_value=done) as run_:
            self.assertEqual(gate.gh_json("repos/o/r/issues/12"), {"state": "open"})
        self.assertEqual(run_.call_args[0][0], ["gh", "api", "repos/o/r/issues/12"])
        failed = mock.Mock(returncode=1, stdout="", stderr="boom")
        with mock.patch.object(gate.subprocess, "run", return_value=failed), \
                self.assertRaises(RuntimeError):
            gate.gh_json("repos/o/r/issues/12")



class Gate(unittest.TestCase):
    def test_no_flake_cited_is_refused(self):
        for q in ("Rerun the flaky gateway test?",
                  "Merge despite the flaky test_slow_poll in tests/t.test.py? https://github.com/o/r/issues/12"):
            rc, err, seen = run([q], issues={I12: tracker()})
            self.assertEqual((rc, seen), (3, []), q)
            self.assertIn("skills/flaky-to-author/scripts/flaky-to-author.py --repo", err)
            self.assertIn("`flaky: OWNER/NAME#N FILE::SCENARIO`", err)
            self.assertIn("Nothing was sent", err)

    def test_the_cited_tracker_goes_on(self):
        rc, err, _ = run([NAMED], issues={I12: tracker()})
        self.assertEqual(rc, "proceeded", err)
        rc, err, _ = run(["Merge despite the flake?", "--context", CITE_A], issues={I12: tracker()})
        self.assertEqual(rc, "proceeded", err)

    def test_a_tracker_for_another_flake_is_refused(self):
        for key, want in ((B, "tracks tests/u.test.py::test_other"), (None, "no flaky key"),
                          (("o/r", "tests/x.test.py", "test_slow_poll"), "tracks tests/x.test.py"),
                          (("x/y", *A[1:]), "tracks")):
            rc, err, _ = run([NAMED], issues={I12: tracker(key=key)})
            self.assertEqual(rc, 3, key)
            self.assertIn(want, err)

    def test_a_valid_tracker_in_background_cannot_clear_another_flake(self):
        q = ("Can we skip the flaky test_other in tests/u.test.py for the release?",
             "--context", f"Background: a similar one is tracked.\n{CITE_A}")
        rc, err, _ = run(list(q), issues={I12: tracker()})
        self.assertEqual(rc, 3)
        self.assertIn("names tests/u.test.py, test_other, which no flaky line covers", err)

    def test_every_flake_of_a_mixed_question_needs_its_tracker(self):
        q = f"Two flaky tests block the release; skip both?\n{CITE_A}\n{CITE_B}"
        rc, err, _ = run([q], issues={I12: tracker(), I13: tracker(key=B, assignees=())})
        self.assertEqual(rc, 3)
        self.assertIn("o/r#13 has no assignee", err)
        rc, err, _ = run([q], issues={I12: tracker(), I13: tracker(key=B)})
        self.assertEqual(rc, "proceeded", err)

    def test_closed_unassigned_or_pull_is_refused(self):
        cases = {"is not open": tracker(state="closed"), "has no assignee": tracker(assignees=()),
                 "is a pull request": tracker(pull=True)}
        for want, issue in cases.items():
            rc, err, _ = run([NAMED], issues={I12: issue})
            self.assertEqual(rc, 3, want)
            self.assertIn(want, err)

    def test_a_cited_run_must_be_recorded_on_a_tracker(self):
        other = "https://github.com/o/r/actions/runs/99"
        rc, err, _ = run([NAMED + f"\nrun {other}"], issues={I12: tracker()})
        self.assertEqual(rc, 3)
        self.assertIn(f"no cited tracker records the run {other}", err)
        rc, err, _ = run([NAMED + f"\nrun {other}?pr=1"], issues={I12: tracker()},
                         comments={I12: [{"body": f"Failed again: {other}"}]})
        self.assertEqual(rc, "proceeded", err)
        rc, err, _ = run([NAMED + f"\nrun {RUN}"], issues={I12: tracker()})
        self.assertEqual(rc, "proceeded", err)
        rc, err, _ = run([NAMED + "\nhttps://github.com/x/y/actions/runs/1"], issues={I12: tracker()})
        self.assertEqual(rc, 3, "a run in another repo is another flake")

    def test_an_unanswered_check_is_refused(self):
        rc, err, _ = run([NAMED], gh_error=RuntimeError("down"))
        self.assertEqual(rc, 3)
        self.assertIn("o/r#12 could not be checked", err)
        calls = []

        def comments_down(path):
            calls.append(path)
            if "comments" in path:
                raise RuntimeError("down")
            return tracker()

        with mock.patch.object(gate, "gh_json", comments_down), \
                mock.patch.object(gate, "gh_text", lambda path: FILES[path]):
            why = gate.refusal(NAMED, "https://github.com/o/r/actions/runs/99")
        self.assertIn("o/r#12 could not be checked", why)

    def test_a_second_js_scenario_in_the_same_file_needs_its_own_tracker(self):
        files = {"repos/o/r/contents/tests/q.test.ts": JS_FILE}
        key = ("o/r", "tests/q.test.ts", "drains the queue")
        cite = "flaky: o/r#12 tests/q.test.ts::drains the queue"
        for prose in ("Both flaky; the retries once test fails too. Skip both?",
                      'Skip the flaky "Retries Once" as well?', "Is the flaky `ok` one related?"):
            rc, err, _ = run([f"{prose}\n{cite}"], issues={I12: tracker(key=key)}, files=files)
            self.assertEqual(rc, 3, prose)
            self.assertIn("in tests/q.test.ts, which no flaky line covers", err)
        rc, err, _ = run([f"Skip the flaky test below? It is ok to wait.\n{cite}"],
                         issues={I12: tracker(key=key)}, files=files)
        self.assertEqual(rc, "proceeded", err)
        cite2 = "flaky: o/r#13 tests/q.test.ts::retries once"
        rc, err, _ = run([f"Two flaky; retries once fails too. Skip both?\n{cite}\n{cite2}"],
                         issues={I12: tracker(key=key), I13: tracker(key=(*key[:2], "retries once"))},
                         files=files)
        self.assertEqual(rc, "proceeded", err)

    def test_a_parameterized_sibling_needs_its_own_tracker(self):
        files = {"repos/o/r/contents/tests/q.test.ts": JS_FILE + 'test.each([[1]])("parses %i", () => {});\n',
                 "repos/o/r/contents/tests/p_test.py": ('@pytest.mark.parametrize("x", [1], ids=["cold cache"])\n'
                                                        "def test_p(x):\n    pass\ndef test_q():\n    pass\n")}
        cases = (("tests/q.test.ts", "drains the queue", "The parses %i case is flaky too. Skip both?"),
                 ("tests/p_test.py", "test_q", "The flaky cold cache case too?"))
        for file, scenario, prose in cases:
            cite = f"flaky: o/r#12 {file}::{scenario}"
            rc, err, _ = run([f"{prose}\n{cite}"], issues={I12: tracker(key=("o/r", file, scenario))}, files=files)
            self.assertEqual(rc, 3, prose)
            self.assertIn(f"in {file}, which no flaky line covers", err)

    def test_an_unreadable_cited_file_is_refused(self):
        rc, err, _ = run([NAMED], issues={I12: tracker()}, files={"other": ""})
        self.assertEqual(rc, 3)
        self.assertIn("tests/t.test.py could not be read", err)

    def test_gh_text_reads_raw(self):
        done = mock.Mock(returncode=0, stdout="text", stderr="")
        with mock.patch.object(gate.subprocess, "run", return_value=done) as run_:
            self.assertEqual(gate.gh_text("repos/o/r/contents/f"), "text")
        self.assertEqual(run_.call_args[0][0][:4], ["gh", "api", "-H", "Accept: application/vnd.github.raw"])
        with mock.patch.object(gate.subprocess, "run",
                               return_value=mock.Mock(returncode=1, stdout="", stderr="x")), \
                self.assertRaises(RuntimeError):
            gate.gh_text("repos/o/r/contents/f")

    def test_a_question_without_flaky_is_unchanged(self):
        rc, _, seen = run(["Merge #123 despite the absent CLA check?"])
        self.assertEqual((rc, seen), ("proceeded", []))

    def test_a_path_only_mention_goes_on(self):
        proposal = ("Engine update conflict.\nskills/flaky-to-author/scripts/flaky-to-author.py: hand-merged\n"
                    "tests/flaky-to-author.test.py: kept both\nskills/flaky-to-author/scripts/flaky_key.py: theirs")
        rc, _, seen = run(["Engine update conflict — proposal ready", "--context", proposal])
        self.assertEqual((rc, seen), ("proceeded", []))


if __name__ == "__main__":
    unittest.main()
