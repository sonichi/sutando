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
  needs its own cite line, quoted or not; a title under 4 characters counts only when quoted, and
  one of up to three plain words only when the prose marks it as a test.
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


I12, I13 = "repos/o/r/issues/12", "repos/o/r/issues/13"


class Gate(unittest.TestCase):
    def test_no_flake_cited_is_refused(self):
        for q in ("Rerun the flaky gateway test?",
                  "Merge despite the flaky test_slow_poll in tests/t.test.py? https://github.com/o/r/issues/12"):
            rc, err, seen = run([q], issues={I12: tracker()})
            self.assertEqual((rc, seen), (3, []), q)
            self.assertIn("skills/flaky-to-author/scripts/flaky-to-author.py --repo", err)
            self.assertIn("`flaky: OWNER/NAME#N FILE::SCENARIO`", err)
            self.assertIn("Nothing was sent", err)

    def test_trailing_prose_is_refused_with_the_cite_hint(self):
        rc, err, _ = run([f"{NAMED} Can we rerun?"], issues={I12: tracker()})
        self.assertEqual(rc, 3)
        self.assertIn("Put each flaky: line on its own line, with nothing after the scenario name", err)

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

    SHELL = ("#!/usr/bin/env bash\n"
             'check() { if [ "$1" = 0 ]; then echo "  ok  $2"; else echo "  FAIL $2"; fi; }\n'
             'check $? "skips the wait (fast path, ${s}s elapsed)"\n\ncheck $? "keeps the caller\'s URL"\n')
    SHELL_KEY = ("o/r", "tests/route.test.sh", "skips the wait (fast path, …s elapsed)")
    SHELL_CITE = f"flaky: o/r#12 {SHELL_KEY[1]}::{SHELL_KEY[2]}"

    def shell(self, question, **kw):
        return run([question], issues={I12: tracker(**{"key": self.SHELL_KEY, **kw})},
                   files={"repos/o/r/contents/tests/route.test.sh": self.SHELL})

    def test_a_shell_flake_with_its_own_tracker_goes_on(self):
        rc, err, _ = self.shell(f"Merge despite the flaky test below?\n{self.SHELL_CITE}")
        self.assertEqual(rc, "proceeded", err)

    def test_an_uncited_shell_flake_is_still_refused(self):
        for question in ("Merge despite the flaky check 'skips the wait (fast path, 6s elapsed)'?",
                         "Merge despite the flaky tests/route.test.sh?",
                         "Merge despite the flaky check in tests/route.test.sh, skips the wait (fast path, 6s elapsed)? "
                         "https://github.com/o/r/issues/12"):
            rc, err, _ = self.shell(question)
            self.assertEqual(rc, 3, question)
            self.assertIn("names no flake as a line", err)

    def test_a_shell_cite_is_held_to_its_tracker_like_any_other(self):
        ask = "Merge despite the flaky test below?\n"
        for cite, kw, why in (
                (self.SHELL_CITE.replace("…", "6"), {}, "not tests/route.test.sh::skips the wait (fast path, 6s"),
                (self.SHELL_CITE, {"state": "closed"}, "is not open"),
                (self.SHELL_CITE, {"assignees": ()}, "has no assignee"),
                (self.SHELL_CITE, {"key": None}, "no flaky key"),
                (f"flaky: o/r#12 {self.SHELL_KEY[1]}::keeps the caller's URL", {}, "tracks tests/route.test.sh::skips")):
            rc, err, _ = self.shell(ask + cite, **kw)
            self.assertEqual(rc, 3, cite)
            self.assertIn(why, err)

    def test_a_cited_shell_file_that_cannot_be_read_as_shell_refuses(self):
        ask = f"Merge despite the flaky test below?\n{self.SHELL_CITE}"
        for broken in ('echo "never closed\n', "x=$(never closed\n", "y='never closed\n"):
            rc, err, _ = run([ask], issues={I12: tracker(key=self.SHELL_KEY)},
                             files={"repos/o/r/contents/tests/route.test.sh": self.SHELL + broken})
            self.assertEqual(rc, 3, broken)
            self.assertIn("tests/route.test.sh could not be read as a shell script", err)

    def test_a_shell_cite_the_file_does_not_list_refuses(self):
        path, title = "repos/o/r/contents/tests/route.test.sh", "keeps the caller's URL"
        call = f'check $? "{title}"\ncheck $? "another check"\n'
        reporter = self.SHELL.splitlines(keepends=True)[1]
        files = {"the reporter comes from another file": "#!/bin/bash\n. ./lib.sh\n" + call,
                 "a shift is taken for a heredoc": "#!/bin/bash\n" + reporter + "(( y = 1 << 2 ))\n" + call,
                 "no shebang": reporter + call,
                 "CRLF line ends": ("#!/bin/bash\n" + reporter + call).replace("\n", "\r\n")}
        for prose in ("another check failed too. Merge despite the flaky test?", "Merge despite the flaky test below?"):
            for what, source in files.items():
                with self.subTest(what=what, prose=prose):
                    rc, err, _ = run([f"{prose}\nflaky: o/r#12 tests/route.test.sh::{title}"], files={path: source},
                                     issues={I12: tracker(key=("o/r", "tests/route.test.sh", title))})
                    self.assertEqual(rc, 3)
                    self.assertIn("so its other checks are unknown", err)

    def test_other_languages_keep_their_rule_for_a_cite_the_file_does_not_list(self):
        cite = "flaky: o/r#12 tests/t.test.py::test_renamed_since"
        rc, err, _ = run([f"Merge despite the flaky test below?\n{cite}"],
                         issues={I12: tracker(key=("o/r", "tests/t.test.py", "test_renamed_since"))})
        self.assertEqual(rc, "proceeded", err)

    def test_another_shell_check_of_a_cited_file_needs_its_own_tracker(self):
        rc, err, _ = self.shell(f"The flaky keeps the caller's URL check failed too. Merge?\n{self.SHELL_CITE}")
        self.assertEqual(rc, 3)
        self.assertIn("in tests/route.test.sh, which no flaky line covers", err)
        cite = f"flaky: o/r#12 {self.SHELL_KEY[1]}::keeps the caller's URL"
        for printed in ("skips the wait (fast path, 6s elapsed)", "skips the wait (fast path, …s elapsed)"):
            rc, err, _ = self.shell(f"A flaky check: {printed}. Merge?\n{cite}",
                                    key=(*self.SHELL_KEY[:2], "keeps the caller's URL"))
            self.assertEqual(rc, 3, printed)
            self.assertIn("which no flaky line covers", err)

    def ordinary(self, prose):
        path, cited = "tests/restart.test.sh", "a live holder past the limit was NOT reaped"
        source = self.SHELL + "".join(f'check $? "{t}"\n' for t in (
            cited, "restarted", "did not restart", "the lock names the run that restarted"))
        return run([f"{prose}\nflaky: o/r#12 {path}::{cited}"], issues={I12: tracker(key=("o/r", path, cited))},
                   files={f"repos/o/r/contents/{path}": source})[:2]

    def test_an_ordinary_title_in_plain_prose_is_not_a_test(self):
        for prose in ("Merge this? It stops your agent from being restarted twice at once. It also fixes a flaky test.",
                      "Merge? The old core did not restart, so the flaky test below was right. Restarted cores are fine.",
                      "The fix for the flaky tests/restart.test.sh is ready. An agent restarted by hand is unaffected.",
                      "The flaky test's own agent's restarted; it's fine."):
            with self.subTest(prose=prose):
                rc, err = self.ordinary(prose)
                self.assertEqual(rc, "proceeded", err)

    def test_an_ordinary_title_marked_as_a_test_needs_its_own_tracker(self):
        for prose in ("Flaky too: `restarted` in tests/restart.test.sh. Merge?", "The flaky `restarted` one too?",
                      'Is "Restarted" flaky as well?', "Flaky: \u201crestarted\u201d too. Merge?",
                      "Another flake: restarted in tests/restart.test.sh. Merge?",
                      "Another flake: tests/restart.test.sh, restarted. Merge?",
                      "Another flake: tests/restart.test.sh::restarted. Merge?",
                      "The restarted check flaked. Merge?", "The check restarted broke once more. Merge?",
                      "A flake: the scenario did not restart. Merge?", "A flake in the check named restarted. Merge?",
                      "One flake; did not restart also failed. Merge?", "The flaky restarted, too. Merge?"):
            with self.subTest(prose=prose):
                rc, err = self.ordinary(prose)
                self.assertEqual(rc, 3)
                self.assertIn("in tests/restart.test.sh, which no flaky line covers", err)

    def test_a_long_title_in_plain_prose_still_needs_its_own_tracker(self):
        rc, err = self.ordinary("One flake more, and the lock names the run that restarted. Merge?")
        self.assertEqual(rc, 3)
        self.assertIn("names the lock names the run that restarted in tests/restart.test.sh", err)

    def test_a_define_surface_sibling_after_a_regex_needs_its_own_tracker(self):
        for regex in ("if (x) /[}]/.test(y);", "return /* hi */ /[}]/.test(x);",
                      "if (/[(]/.test(s)) /[}]/.test(y);", "return <div>Don't wait</div>;", "const r = n++ / (t / 100);",
                      "const pct = count! / (total / 100);"):
            page = (f"const identity = <T>(x: T) => x;\nconst cases = {{\n"
                    f"  byCard: {{ run: () => {{ {regex} }} }},\n  byInvoice: run,\n}};\ndefineSurface('pay', cases,);\n")
            files = {"repos/o/r/contents/acceptance/pay/page.jsx": page}
            cite = "flaky: o/r#12 acceptance/pay/page.jsx::byCard"
            rc, err, _ = run([f"The flaky byInvoice scenario fails too. Skip both?\n{cite}"],
                             issues={I12: tracker(key=("o/r", "acceptance/pay/page.jsx", "byCard"))}, files=files)
            self.assertEqual(rc, 3, regex)
            self.assertIn("it names byInvoice in acceptance/pay/page.jsx, which no flaky line covers", err)

    def test_a_key_a_spread_may_override_still_needs_its_own_tracker(self):
        page = "defineSurface('pay', {\n  byCard: oldFlow,\n  ...imported,\n  byInvoice: run,\n});\n"
        files = {"repos/o/r/contents/acceptance/pay/page.jsx": page}
        cite = "flaky: o/r#12 acceptance/pay/page.jsx::byInvoice"
        rc, err, _ = run([f"The flaky byCard scenario fails too. Skip both?\n{cite}"],
                         issues={I12: tracker(key=("o/r", "acceptance/pay/page.jsx", "byInvoice"))}, files=files)
        self.assertEqual(rc, 3)
        self.assertIn("it names byCard in acceptance/pay/page.jsx, which no flaky line covers", err)

    def test_a_key_of_a_changed_named_object_still_needs_its_own_tracker(self):
        page = ("const cases = { byCard: oldFlow, byInvoice: run };\ncases.byCard = replacement;\n"
                "defineSurface('pay', cases);\n")
        files = {"repos/o/r/contents/acceptance/pay/page.jsx": page}
        cite = "flaky: o/r#12 acceptance/pay/page.jsx::byInvoice"
        rc, err, _ = run([f"The flaky byCard scenario fails too. Skip both?\n{cite}"],
                         issues={I12: tracker(key=("o/r", "acceptance/pay/page.jsx", "byInvoice"))}, files=files)
        self.assertEqual(rc, 3)
        self.assertIn("it names byCard in acceptance/pay/page.jsx, which no flaky line covers", err)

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
