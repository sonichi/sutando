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
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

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
                "    return '|'.join([card['default'], card['kind'], card['users_get_it'], card['changes'], "
                "card['acts_on_answer'], card['options'][0][0]])\n")
        with self.without_shipped_skills():
            self.owner_skill("card", gate=gate)
            rc, err = self.ask("--default", "do it", "--kind", "merge", "--users-get-it", "next release",
                               "--changes", "so that it is fast", *CODE, "--pr", "acme/shop#1", "--acts-on-answer", "self", "--option", "Not now=nothing happens")
        self.assertEqual((rc, err), (3, "do it|merge|next release|so that it is fast|self|Not now\n"))


def ask_owner_main(case, argv):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(ask_owner.reader, "_adapter", side_effect=Proceeded), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = ask_owner.main([*argv, "--workspace", str(case.ws)])
        except Proceeded:
            rc = "proceeded"
    return rc, err.getvalue()


CODE = ("--code", "sync.py: reads each folder once per file -> reads each folder once",
        "--code", "docs: nothing about it -> one line", "--code-short", "sync.py now reads each folder once.")


PULL = {"files": 16, "added": 1639, "removed": 45}


class SeenOnTheCard(unittest.TestCase):
    """What the owner sees of a merge card before they open "Details"."""

    CARDS = (
        ("Merge the Windows change (#8066)?",
         "so that under Git Bash on Windows the monitor sees that the agent is running, instead of \"unknown\" or \"stopped\"",
         "Merge the Windows change (#8066), so that under Git Bash on Windows the monitor sees that the agent is running, "
         "instead of \"unknown\" or \"stopped\"?"),
        ("Merge the faster sync (#12) and a small test repair (#13)?",
         "so that a workspace is copied to your other computer in one minute, instead of after two",
         "Merge the faster sync (#12) and a small test repair (#13), so that a workspace is copied to your other computer "
         "in one minute, instead of after two?"),
        ("Merge the rule that every merge card says what changes (#8070)?",
         "so that you read it in the question itself, instead of behind Details",
         "Merge the rule that every merge card says what changes (#8070), so that you read it in the question itself, "
         "instead of behind Details?"),
        ("Merge #8066?", "which nobody notices yet and which prepares running Sutando in Git Bash on Windows",
         "Merge #8066, which nobody notices yet and which prepares running Sutando in Git Bash on Windows?"),
        ("合并 #8066？", "这样同步只要一分钟，而不是两分钟。", "合并 #8066，这样同步只要一分钟，而不是两分钟？"),
    )

    given = ("--pr", "acme/shop#1", *CODE)

    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="seen-on-card-"))
        self.pull = PULL
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        sys.path.insert(0, str(REPO / "skills" / "pending-questions" / "scripts"))
        self.addCleanup(sys.path.remove, str(REPO / "skills" / "pending-questions" / "scripts"))

    def ask(self, question, *more, waiting=()):
        """(exit code, what was printed, the card's message or None) with a store that only takes the question."""
        import pending_questions_ask as pq
        store, out = mock.Mock(), io.StringIO()
        store.room_store.return_value = (None, "none here")
        store.ask_owner.return_value = {"ask_id": "q9", "card": "c1", "record": "here"}
        store.report_lines.return_value = []
        with mock.patch.object(ask_owner.reader, "_adapter", return_value=(store, "")), \
                mock.patch.object(ask_owner.reader, "gather", return_value={"waiting": list(waiting), "unavailable": False}), \
                mock.patch.object(ask_owner, "read_pulls", lambda refs: [self.pull] * len(refs)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = ask_owner.main([question, "--kind", "merge", "--context", "Approved and green.", "--default", "I merge it",
                                 "--reason", "small", "--acts-on-answer", "self", "--workspace", str(self.ws), *self.given, *more])
        call = store.ask_owner.call_args
        self.asked = call and call.args[0]
        if not call:
            return rc, out.getvalue(), None
        self.sent = (call.args[0], *(call.kwargs[k] for k in ("context", "default_action", "reason", "options")))
        self.wire = pq.build_card("q9", *self.sent[:2], "host", *self.sent[2:], approve_note=call.kwargs["approve_note"]).to_wire()
        return rc, out.getvalue(), self.wire["message"]

    def test_a_merge_ask_without_a_part_is_refused_with_no_gate_at_all(self):
        whole = {"--changes": "so that it is fast", "--code": "sync.py: slow -> fast", "--code-short": "sync.py is fast",
                 "--pr": "acme/shop#1", "--default": "I merge it"}
        for part, wrong in (("--changes", None), ("--changes", "  "), ("--changes", "."), ("--changes", "so that <after>, instead of <before>"),
                            ("--code", None), ("--code", "sync.py is fast"), ("--code", "sync.py: -> fast"),
                            ("--code", "<part>: <before> -> <after>"), ("--code", "sync.py: slow\n-> fast"),
                            ("--code-short", None), ("--code-short", " "), ("--code-short", "one\ntwo"),
                            ("--pr", None), ("--default", None)):
            with self.subTest(part=part, wrong=wrong):
                flags = [x for k, v in {**whole, part: wrong}.items() if v is not None for x in (k, v)]
                rc, out = self.bare("--kind", "merge", "--option", "Hold=wait", *flags)
                self.assertEqual(rc, 3, out)
                self.assertIn(part, out)
                self.assertIn("Nothing was sent or recorded", out)
                self.assertEqual(out.count("\n- "), 1, "only what is missing")
                self.assertEqual(list(self.ws.rglob("*")), [])
        self.assertEqual(self.bare("--kind", "other")[0], 0)
        self.assertEqual(self.bare()[0], 0)
        with self.assertRaises(SystemExit):
            self.bare("--pr", "the big one")

    def bare(self, *argv):
        """An ask with no store, and with nothing passed for it."""
        out = io.StringIO()
        with mock.patch.object(ask_owner.reader, "_adapter", return_value=(None, "none")), \
                mock.patch.object(ask_owner, "read_pulls", lambda refs: [PULL] * len(refs)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            return ask_owner.main(["Merge it?", *argv, "--workspace", str(self.ws)]), out.getvalue()

    def test_the_size_is_what_github_says_and_a_github_that_hangs_costs_one_limit(self):
        gh = self.ws / "gh"
        pulls = [("acme/shop", n) for n in range(5)]
        with mock.patch.dict(os.environ, {"PATH": f"{self.ws}:{os.environ['PATH']}"}):
            for says, read in (('echo \'{"files": 16, "added": 1639, "removed": 45}\'', PULL), ("exit 1", {}),
                               ("echo no", {}), ("echo '{}'", {})):
                gh.write_text(f"#!/bin/bash\n{says}\n")
                gh.chmod(0o755)
                self.assertEqual(ask_owner.read_pulls(pulls[:2]), [read] * 2, says)
            gh.write_text("#!/bin/bash\nexec sleep 20\n")
            start = time.monotonic()
            self.assertEqual(ask_owner.read_pulls(pulls, limit=1), [{}] * 5)
            self.assertLess(time.monotonic() - start, 4)
        with mock.patch.dict(os.environ, {"PATH": str(self.ws / "none")}):
            self.assertEqual(ask_owner.read_pulls(pulls[:1]), [{}])
        self.assertLessEqual(ask_owner.READ_LIMIT_S, 5)

    def test_the_change_is_in_the_line_the_owner_sees(self):
        from hitl.held import headline
        self.assertEqual(self.ask(self.CARDS[0][0], "--changes", "so that it is fast", "--context", "")[0], 0)
        for question, changes, seen in self.CARDS:
            with self.subTest(question):
                rc, out, card = self.ask(question, "--changes", changes)
                self.assertEqual((rc, headline(card)), (0, seen), out)
                self.assertEqual(card.count(seen[-30:]), 1, "said once")

    def test_the_code_stands_above_the_buttons_and_whole_under_details(self):
        from hitl import held
        _, _, card = self.ask("Merge #1?", "--changes", "so that it is fast")
        note = "Code: 16 files, +1,639 -45. sync.py now reads each folder once. All parts under Details."
        self.assertEqual(self.wire["subject"]["effects"], {"approve": note})
        self.assertIn("approve", [a["id"] for a in self.wire["actions"]])
        self.assertTrue(card.startswith(
            "Merge #1, so that it is fast?\n\nWhat changes in the code:\n- sync.py: reads each folder once per file -> reads each "
            "folder once\n- docs: nothing about it -> one line\nacme/shop#1: 16 files, +1,639 -45\n\nApproved and green."), card)
        self.ask("Merge both?", "--changes", "so that it is fast", "--pr", "acme/shop#2")
        self.assertIn("Code: 32 files, +3,278 -90 in 2 pull requests. ", self.wire["subject"]["effects"]["approve"])
        self.ask("Merge #1?", "--changes", "so that it is fast", "--pr", "https://github.com/Acme/Shop/pull/1")
        self.assertIn("Code: 16 files, +1,639 -45. ", self.wire["subject"]["effects"]["approve"], "named twice, counted once")
        self.pull = {}
        rc, out, card = self.ask("Merge #1?", "--changes", "so that it is fast")
        self.assertEqual(rc, 0, "a card never waits for GitHub")
        self.assertIn("Code: size unknown. sync.py", self.wire["subject"]["effects"]["approve"])
        room = held.CLIENT_LINE_MAX - held.units("Code: size unknown. . All parts under Details.")
        for length, rc in ((room, 0), (room + 1, 3)):
            got, out, card = self.ask("Merge #1?", "--changes", "so that it is fast", "--code-short", "x" * length)
            self.assertEqual(got, rc, out)
        self.assertIn("--code-short is 1 characters too long", out)
        self.assertIsNone(card, "refused, never cut")

    def test_in_a_room_question_the_code_follows_the_question(self):
        import pending_questions_ask as pq
        self.ask("Merge #1?", "--changes", "so that it is fast")
        dest = pq.Destination(bridge=pq.CARD_BRIDGE, channel="!r:x", question={
            "task_id": "t", "execution_generation": 1, "owner": "@o:x", "reply_to": None, "thread_root": None})
        lines = pq.room_question_call("q9", *self.sent[:4], self.sent[4], dest, "m" * 32)["arguments"]["prompt"].split("\n")
        self.assertEqual(lines[0], "Merge #1, so that it is fast?")
        self.assertEqual(lines[2], "What changes in the code:")
        self.assertLess(lines.index("What changes in the code:"), lines.index("Approved and green."))

    def test_a_line_that_would_be_folded_or_is_too_long_is_refused(self):
        question, changes, _ = self.CARDS[0]
        links = "Merge the fix (https://github.com/acme/shop/pull/12) and a test repair (https://github.com/acme/shop/pull/13)?"
        for asked, said, why in ((question, f"{changes}. On a Mac nothing changes", "only up to"),
                                 ("Merge the Windows change (#8066)? It is small, and it is one step of several.", changes, "only up to"),
                                 (question, "so that it is fast,\ninstead of slow", "line break"),
                                 ("Merge it?\n\nIt is small", "so that it is fast, instead of slow", "line break"),
                                 (links, changes, "characters")):
            with self.subTest(asked + said):
                rc, out, card = self.ask(asked, "--changes", said)
                self.assertEqual((rc, card), (3, None))
                self.assertIn(why, out)
                self.assertIn("Nothing was sent or recorded", out)
                self.assertIn("for example", out)
                self.assertEqual(list(self.ws.rglob("*")), [])
        self.assertEqual(self.ask("Merge it? It is small.", "--changes", "so that it is fast")[0], 0, "short: shown whole")

    def test_an_open_card_is_found_however_its_change_was_worded(self):
        question, changes, seen = self.CARDS[1]
        old, new = {"ask_id": "q1", "title": question}, {"ask_id": "q1", "title": seen}
        cut = {"ask_id": "q1", "title": seen[:120]}
        for card in (old, new, cut):
            rc, out, sent = self.ask(question, "--changes", changes, "--unless-open", waiting=[card])
            self.assertEqual((rc, sent), (0, None))
            self.assertIn("already open: [q1]", out)
        self.assertEqual(self.ask(question, "--changes", changes)[0], 0)
        other = "so that nobody waits for the slowest answer"
        asked = {"ask_id": "q9", "title": self.asked, "body": self.wire["message"]}
        self.assertIsNone(self.ask(question, "--changes", other, "--unless-open", waiting=[asked])[2])
        longer = {"ask_id": "q2", "title": "Merge #1, #2 and #3?", "body": "acme/shop#1: 1 file\nacme/shop#2: 1 file"}
        self.assertIsNotNone(self.ask("Merge #1?", "--changes", other, "--unless-open", waiting=[longer])[2], "another card")

    def test_a_card_about_another_pull_request_is_never_taken_for_this_one(self):
        quiet = "which nobody notices yet and which prepares the next release"
        ask = ("Merge the version bump?", "--changes", quiet)
        self.ask(*ask)
        for title in (self.asked, ask[0], self.asked[:120]):
            there = {"ask_id": "q1", "title": title, "body": self.wire["message"].replace("shop#1:", "shop#12:")}
            self.assertIsNotNone(self.ask(*ask, "--unless-open", waiting=[there])[2], title)

    def test_questions_that_differ_only_after_120_characters_are_two(self):
        long = "Merge the change that copies every folder of a workspace to the owner's other computer once per pass and not per file, "
        self.assertGreaterEqual(len(long), 118)
        self.ask(long + "for the Mac?", "--changes", "so that it is fast")
        there = {"ask_id": "q1", "title": self.asked, "body": self.wire["message"]}
        same = self.ask(long + "for the Mac?", "--changes", "so that it is fast", "--unless-open", waiting=[there])
        self.assertIsNone(same[2], same[1])
        self.assertIsNotNone(self.ask(long + "for Linux?", "--changes", "so that it is fast", "--unless-open", waiting=[there])[2])

    def test_a_line_of_the_context_does_not_count_as_a_pull_request(self):
        ask = ("Merge #1?", "--changes", "so that it is fast", "--context", "acme/shop#9: a later step")
        self.ask(*ask)
        there = {"ask_id": "q1", "title": self.asked, "body": self.wire["message"]}
        self.assertIsNone(self.ask(*ask, "--unless-open", waiting=[there])[2])

    def test_no_title_or_text_loses_the_change(self):
        import pending_questions_outbox as outbox
        _, changes, seen = self.CARDS[0]
        self.assertEqual(outbox.one_line_title(seen), seen)
        with mock.patch.object(ask_owner.reader, "_adapter", return_value=(None, "none")), \
                mock.patch.object(ask_owner, "read_pulls", lambda refs: [PULL]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            ask_owner.main([self.CARDS[0][0], "--kind", "merge", "--changes", changes, *self.given, "--workspace", str(self.ws)])
        text, = (self.ws / "results").glob("proactive-*.txt")
        self.assertIn(seen, text.read_text())
        record, = (self.ws / "state" / "ask-owner").glob("*.json")
        self.assertEqual(json.loads(record.read_text())["title"], seen)


if __name__ == "__main__":
    unittest.main()
