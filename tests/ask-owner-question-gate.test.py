#!/usr/bin/env python3
"""ask-owner applies every owner-question gate an installed skill declares, and only those.

- Skill absent (no `owner_question_gate` in either root): a question that mentions a flaky test is
  asked exactly as before, with nothing about a gate on stderr.
- Skill present (the shipped skills/flaky-to-author, found by the manifest field): the same question
  is refused, exit 3, its reason on stderr naming the skill's command, and nothing is recorded.
- `--question-gate <path>` adds one more gate to the declared ones; it replaces none.
- A gate that is configured but cannot run holds the question with exit 4 and nothing recorded: any
  declared gate whose script is missing (an incomplete install), even beside a working one, a gate
  that fails to load, one that raises. With no gate intentionally, an unrelated question still goes
  through.
- Several declarers all run: any refusal refuses, and each reason is printed. A gate whose `refusal`
  takes a third argument gets the card; a two-argument gate is called as before.
In-process, a temp workspace, no network: the shipped gate refuses this question before any call.
"""
import contextlib
import importlib.util
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("ask_owner_gate", REPO / "scripts" / "ask-owner.py")
ask_owner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ask_owner)
skill_roots = sys.modules["skill_roots"]

QUESTION = "Rerun the flaky gateway test and merge?"


class Proceeded(Exception):
    """Raised at the store lookup that follows the gate: the question went on to be asked."""


class QuestionGate(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="ask-owner-gate-"))
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)

    def ask(self, *extra):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(ask_owner.reader, "_adapter", side_effect=Proceeded), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = ask_owner.main([QUESTION, "--workspace", str(self.ws), *extra])
            except Proceeded:
                rc = "proceeded"
        return rc, err.getvalue()

    def test_the_shipped_skill_declares_the_gate(self):
        self.assertIn(REPO / "skills" / "flaky-to-author" / "scripts" / "flaky_gate.py",
                      ask_owner.resolve_gates(self.ws))

    def test_with_the_skill_present_its_gate_refuses(self):
        rc, err = self.ask()
        self.assertEqual(rc, 3)
        self.assertIn("python3 skills/flaky-to-author/scripts/flaky-to-author.py --repo", err)
        self.assertEqual(list(self.ws.rglob("*")), [], "nothing recorded or queued")

    def without_shipped_skills(self):
        empty = self.ws / "no-skills"
        empty.mkdir(exist_ok=True)
        return mock.patch.object(skill_roots, "REPO_SKILLS", empty)

    def owner_skill(self, name, gate=None, write_script=True):
        d = self.ws / "skills" / name
        (d / "scripts").mkdir(parents=True)
        (d / "manifest.json").write_text(json.dumps({"name": name, "owner_question_gate": "scripts/gate.py"}))
        if write_script:
            (d / "scripts" / "gate.py").write_text(gate or "def refusal(question, context):\n    return ''\n")

    def assert_held(self, rc, err, want):
        self.assertEqual(rc, 4, err)
        self.assertIn("QUESTION GATE UNAVAILABLE", err)
        self.assertIn(want, err)
        self.assertIn("Nothing was sent or recorded", err)
        self.assertFalse((self.ws / "results").exists() or (self.ws / "state").exists())

    def test_with_the_skill_absent_ask_owner_is_unchanged(self):
        with self.without_shipped_skills():
            self.assertEqual(ask_owner.resolve_gates(self.ws), [])
            self.assertEqual(self.ask(), ("proceeded", ""))
            rc, err = ask_owner_main(self, ["Merge #123 despite the absent CLA check?"])
        self.assertEqual((rc, err), ("proceeded", ""))

    def test_an_override_gate_is_added_and_replaces_none(self):
        ok = self.ws / "allow.py"
        ok.write_text("def refusal(question, context):\n    return ''\n")
        no = self.ws / "deny.py"
        no.write_text("def refusal(question, context):\n    return 'not today'\n")
        rc, err = self.ask("--question-gate", str(ok))
        self.assertEqual(rc, 3, "the declared gate still refuses")
        self.assertIn("flaky-to-author.py --repo", err)
        with self.without_shipped_skills():
            self.assertEqual(self.ask("--question-gate", str(ok)), ("proceeded", ""))
            self.assertEqual(self.ask("--question-gate", str(no)), (3, "not today\n"))
            self.owner_skill("declared", gate="def refusal(question, context):\n    return 'declared says no'\n")
            self.assertEqual(self.ask("--question-gate", str(no)), (3, "declared says no\nnot today\n"))

    def test_an_incomplete_install_holds_the_question(self):
        with self.without_shipped_skills():
            self.owner_skill("half", write_script=False)
            rc, err = self.ask()
        self.assert_held(rc, err, "half declares owner_question_gate but its script is missing")
        rc, err = self.ask("--question-gate", str(self.ws / "gone.py"))
        self.assert_held(rc, err, "gone.py is not a file")

    def test_a_working_declaration_does_not_mask_an_incomplete_one(self):
        with self.without_shipped_skills():
            self.owner_skill("works")
            self.owner_skill("half", write_script=False)
            rc, err = self.ask()
        self.assert_held(rc, err, "half declares owner_question_gate but its script is missing")
        rc, err = self.ask()
        self.assert_held(rc, err, "half declares owner_question_gate")

    def test_a_gate_that_fails_to_load_holds_the_question(self):
        with self.without_shipped_skills():
            self.owner_skill("broken", gate="raise ImportError('boom')\n")
            rc, err = self.ask()
        self.assert_held(rc, err, "failed (ImportError: boom)")
        with self.without_shipped_skills():
            shutil.rmtree(self.ws / "skills")
            self.owner_skill("nofunc", gate="X = 1\n")
            rc, err = self.ask()
        self.assert_held(rc, err, "failed (AttributeError")

    def test_a_gate_that_raises_holds_the_question(self):
        with self.without_shipped_skills():
            self.owner_skill("raises", gate="def refusal(question, context):\n    raise RuntimeError('down')\n")
            rc, err = self.ask()
        self.assert_held(rc, err, "failed (RuntimeError: down)")

    def test_two_declarers_both_run(self):
        with self.without_shipped_skills():
            self.owner_skill("one")
            self.owner_skill("two")
            self.assertEqual(self.ask(), ("proceeded", ""))
            shutil.rmtree(self.ws / "skills")
            self.owner_skill("one", gate="def refusal(question, context):\n    return 'one says no'\n")
            self.owner_skill("two", gate="def refusal(question, context):\n    return 'two says no'\n")
            self.assertEqual(self.ask(), (3, "one says no\ntwo says no\n"))
            shutil.rmtree(self.ws / "skills")
            self.owner_skill("one")
            self.owner_skill("two", gate="def refusal(question, context):\n    return 'two says no'\n")
            self.assertEqual(self.ask(), (3, "two says no\n"))

    def test_a_gate_that_takes_the_card_gets_it(self):
        gate = ("def refusal(question, context, card):\n"
                "    return '|'.join([card['default'], card['kind'], card['users_get_it'], "
                "card['acts_on_answer'], card['options'][0][0]])\n")
        with self.without_shipped_skills():
            self.owner_skill("card", gate=gate)
            rc, err = self.ask("--default", "do it", "--kind", "merge", "--users-get-it", "next release",
                               "--acts-on-answer", "self", "--option", "Not now=nothing happens")
        self.assertEqual((rc, err), (3, "do it|merge|next release|self|Not now\n"))


def ask_owner_main(case, argv):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(ask_owner.reader, "_adapter", side_effect=Proceeded), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = ask_owner.main([*argv, "--workspace", str(case.ws)])
        except Proceeded:
            rc = "proceeded"
    return rc, err.getvalue()


class NamedPullRequests(unittest.TestCase):
    """--pr writes down which pull requests the owner was asked about, and only once he was asked."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = Path(self.tmp.name)
        empty = self.ws / "no-skills"
        empty.mkdir()
        patch = mock.patch.object(skill_roots, "REPO_SKILLS", empty)
        patch.start()
        self.addCleanup(patch.stop)

    def ask(self, *more, head="h1", kind=("--kind", "merge")):
        self.out = io.StringIO()
        with contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.out), \
                mock.patch.object(ask_owner.owner_asks, "head_sha", lambda repo, number: head):
            rc = ask_owner.main(["Merge both?", "--workspace", str(self.ws), *kind, *more])
        self.rows = ask_owner.owner_asks.read_rows(self.ws / "state" / "owner-asks.jsonl")
        return rc, [(r["repo"], r["pr"]) for r in self.rows]

    def test_one_card_may_cover_several(self):
        self.assertEqual(self.ask("--pr", "https://github.com/Acme/Shop/pull/12", "--pr", "acme/shop#13"),
                         (0, [("acme/shop", 12), ("acme/shop", 13)]))
        self.assertEqual([(r["kind"], r["sha"]) for r in self.rows], [("merge", "h1")] * 2)

    def test_the_kind_is_kept_and_a_missing_one_is_said(self):
        self.ask("--pr", "acme/shop#1", kind=())
        self.ask("--pr", "acme/shop#1", kind=("--kind", "other"))
        self.assertEqual([r["kind"] for r in self.rows], ["", "other"])
        self.ask("--pr", "acme/shop#1", kind=())
        self.assertIn("only with --kind merge", self.out.getvalue())

    def test_an_open_card_keeps_its_time_and_its_commits(self):
        open_card = {"ask_id": "q1", "title": "Merge both?", "asked_at": 1_790_000_000.0}
        store = mock.Mock(ask_owner=None)
        with mock.patch.object(ask_owner.reader, "_adapter", return_value=(store, "")), \
                mock.patch.object(ask_owner.reader, "open_duplicate", return_value=open_card):
            self.ask("--pr", "acme/shop#1", "--unless-open", head="h2")
            row, = self.rows
            self.assertEqual((row["ts"], row["sha"], row["ask_id"]), ("2026-09-21T14:13:20Z", "", "q1"))
            self.assertIn("the owner was not asked about the commits acme/shop#1 has now", self.out.getvalue())
            self.ask("--pr", "acme/shop#1", "--unless-open", head="h2")
            self.assertEqual(len(self.rows), 1, "the card that is open has its row")
            ask_owner.owner_asks.record(self.ws / "state" / "owner-asks.jsonl", "q1", [("acme/shop", 2, "h2")], kind="merge")
            self.ask("--pr", "acme/shop#2", "--unless-open", head="h2")
            self.assertNotIn("was not asked", self.out.getvalue(), "the same commits")

    def test_nothing_is_written_without_it_or_when_the_ask_is_refused_or_not_sent(self):
        self.assertEqual(self.ask(), (0, []))
        gate = self.ws / "deny.py"
        gate.write_text("def refusal(question, context):\n    return 'no'\n")
        self.assertEqual(self.ask("--pr", "acme/shop#1", "--question-gate", str(gate)), (3, []))
        with mock.patch.object(ask_owner, "write_text_whole", side_effect=OSError("full")):
            self.assertEqual(self.ask("--pr", "acme/shop#1"), (0, []))

    def test_a_ledger_that_cannot_be_written_never_fails_the_ask(self):
        with mock.patch.object(ask_owner.owner_asks, "record", side_effect=OSError("full")):
            self.assertEqual(self.ask("--pr", "acme/shop#1"), (0, []))

    def test_a_text_that_names_no_pull_request_is_refused(self):
        with self.assertRaises(SystemExit):
            self.ask("--pr", "the big one")


if __name__ == "__main__":
    unittest.main()
