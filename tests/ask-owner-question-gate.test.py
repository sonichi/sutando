#!/usr/bin/env python3
"""ask-owner applies the owner-question gate an installed skill declares, and only that.

- Skill absent (no `owner_question_gate` in either root): a question that mentions a flaky test is
  asked exactly as before, with nothing about a gate on stderr.
- Skill present (the shipped skills/flaky-to-author, found by the manifest field): the same question
  is refused, exit 3, its reason on stderr naming the skill's command, and nothing is recorded.
- `--question-gate <path>` overrides the scan; a gate that raises is reported and not obeyed.
In-process, a temp workspace, no network: the shipped gate refuses this question before any call.
"""
import contextlib
import importlib.util
import io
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
        found = skill_roots.declared(ask_owner.GATE, self.ws)
        self.assertEqual(found.script, REPO / "skills" / "flaky-to-author" / "scripts" / "flaky_gate.py")

    def test_with_the_skill_present_its_gate_refuses(self):
        rc, err = self.ask()
        self.assertEqual(rc, 3)
        self.assertIn("python3 skills/flaky-to-author/scripts/flaky-to-author.py --repo", err)
        self.assertEqual(list(self.ws.rglob("*")), [], "nothing recorded or queued")

    def test_with_the_skill_absent_ask_owner_is_unchanged(self):
        empty = self.ws / "no-skills"
        empty.mkdir()
        with mock.patch.object(skill_roots, "REPO_SKILLS", empty):
            self.assertIsNone(skill_roots.declared(ask_owner.GATE, self.ws).script)
            rc, err = self.ask()
        self.assertEqual((rc, err), ("proceeded", ""))

    def test_an_override_gate_is_used_and_a_broken_one_is_not_obeyed(self):
        ok = self.ws / "allow.py"
        ok.write_text("def refusal(question, context):\n    return ''\n")
        self.assertEqual(self.ask("--question-gate", str(ok)), ("proceeded", ""))
        no = self.ws / "deny.py"
        no.write_text("def refusal(question, context):\n    return 'not today'\n")
        self.assertEqual(self.ask("--question-gate", str(no)), (3, "not today\n"))
        broken = self.ws / "broken.py"
        broken.write_text("raise ImportError('boom')\n")
        rc, err = self.ask("--question-gate", str(broken))
        self.assertEqual(rc, "proceeded")
        self.assertIn("failed (ImportError: boom); asking without it", err)

    def test_two_declarers_are_reported_and_neither_is_obeyed(self):
        found = skill_roots.Declaration(None, "more than one skill declares owner_question_gate")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(ask_owner.gate_refusal(QUESTION, None, found), "")
        self.assertIn("no question gate used (more than one skill declares", err.getvalue())


if __name__ == "__main__":
    unittest.main()
