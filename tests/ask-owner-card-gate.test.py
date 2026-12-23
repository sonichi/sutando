#!/usr/bin/env python3
"""ask-owner refuses, at send time, a card whose form breaks the asking rules (skills/owner-ask-gate).

Through scripts/ask-owner.py with the shipped skills, a temp workspace, no network:
- a 253-word merge card whose Approve says only "Merge it" is refused (exit 3, nothing recorded) for
  its length and for the button, and not for a missing recommendation: it had one, first;
- a short merge card with the full Approve sentence and when users get it, which says only what the
  change is good for, is refused for the missing what-was-changed line;
- a compliant short merge card goes on, and the owner's context gains the when-users-get-it line;
- the what-was-changed line is accepted bold or plain, any case, behind a list marker; one that comes
  late, is too short or repeats the question is refused, and so is a block that names no file before
  its first blank line (a link is not a file);
- the reference card, with its file lines, recommendation, state and Approve sentence, fits the limit;
- a question that is not a merge ask and is under the limit goes on unchanged;
- two pull requests on one card are refused unless --work-together says why;
- a merge that reaches only the test site, one with no version, and one another agent drives are refused;
- --kind other switches the merge rules off for a card whose question merely says merge;
- a card that may carry several pull requests gets 30 more words for each further one, and the
  refusal names the limit that applied;
- the Approve sentence is matched when more words follow it in place of its full stop;
- limits come from the manifest config, and the switch turns the gate off.
"""
import contextlib
import importlib.util
import io
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("ask_owner_card_gate_cli", REPO / "scripts" / "ask-owner.py")
ask_owner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ask_owner)
_gspec = importlib.util.spec_from_file_location(
    "owner_card_gate_t", REPO / "skills" / "owner-ask-gate" / "scripts" / "owner_card_gate.py")
gate = importlib.util.module_from_spec(_gspec)
_gspec.loader.exec_module(gate)

LINK = "https://github.com/example-org/example-repo/pull/101"
OTHER = "https://github.com/example-org/example-repo/pull/102"
SENTENCE = "I merge this version, or a newer one only if the PR's own changes are the same."
SAID = " the sync step, which copies a workspace between computers, now reads each folder once."
FILES = "- `scripts/sync_step.py`: the folder walk moved out of the loop.\n- Docs and tests for it.\n"
CHANGED = f"What was changed:{SAID}\n{FILES}"
GOOD_FOR = "Syncing a workspace takes about a third less time, which helps reach the five-minute target."
STATE = f"A code owner approved this version, and all checks pass. {LINK} at 1a2b3c4d"
QUESTION = "Merge the change that makes workspace syncing faster?"
NOT_NOW = "Not now=nothing is merged, and I do not ask again"
MERGE = ("--kind", "merge", "--default", SENTENCE, "--reason", "it saves time on every sync",
         "--option", NOT_NOW, "--users-get-it", "next release", "--acts-on-answer", "self")

LONG_CONTEXT = " ".join([
    "This pull request has been through four rounds of review since Monday.",
    "In the first round the reviewer asked for the folder walk to be moved out of the loop, which was done.",
    "In the second round a test that waited on a timer was replaced with one that waits on the file itself.",
    "In the third round the reviewer found that a renamed computer would keep its old name for one sync, and",
    "we agreed that this is acceptable because the next sync picks up the new name.",
    "The full suite ran three times; the first run had one unrelated failure in a gateway test that passed",
    "when it was run again, and the second and third runs were clean on every leg.",
    "The numbers are these: the sync step went from about ninety seconds to about sixty, and seven",
    "of the slowest test files went from about forty seconds each to about ten.",
    "The repository rule asks for one approval from a code owner, and that approval was given on the",
    "current version after the last update.",
    "There is a second pull request that builds on this one, and it is not part of this question.",
    "If something goes wrong after the merge, reverting one commit undoes it.",
    STATE,
])
LONG = (QUESTION, "--context", LONG_CONTEXT, "--default", "Merge it", "--reason",
        "it is approved, green and saves time on every run", "--option",
        "Not now=nothing is merged and I wait", "--kind", "merge",
        "--users-get-it", "next release", "--acts-on-answer", "self")


class Proceeded(Exception):
    """Raised at the store lookup that follows the gates, carrying nothing: the card went on."""


class CardGate(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="ask-owner-card-"))
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        clean = {k: v for k, v in os.environ.items() if not k.startswith("OWNER_CARD_")}
        patch = mock.patch.dict(os.environ, clean, clear=True)
        patch.start()
        self.addCleanup(patch.stop)

    def ask(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(ask_owner.reader, "_adapter", side_effect=Proceeded), \
                mock.patch.object(ask_owner, "shown_context", wraps=ask_owner.shown_context) as shown, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = ask_owner.main([*argv, "--workspace", str(self.ws)])
            except Proceeded:
                rc = "proceeded"
        self.shown = shown.call_args
        return rc, err.getvalue()

    def refused(self, *argv):
        rc, err = self.ask(*argv)
        self.assertEqual(rc, 3, err)
        self.assertIn("Nothing was sent or recorded", err)
        self.assertEqual(list(self.ws.rglob("*")), [], "nothing recorded or queued")
        return err

    def merge(self, *context_lines, extra=(), base=MERGE):
        return (QUESTION, "--context", "\n".join(context_lines), *base, *extra)

    def test_the_shipped_skill_declares_the_gate(self):
        self.assertIn(REPO / "skills" / "owner-ask-gate" / "scripts" / "owner_card_gate.py",
                      ask_owner.resolve_gates(self.ws))

    def test_the_long_merge_card_is_refused_for_length_and_button_not_recommendation(self):
        card = {"question": LONG[0], "context": LONG_CONTEXT, "default": "Merge it",
                "reason": LONG[6], "options": [("Not now", "nothing is merged and I wait")],
                "users_get_it": "next release"}
        self.assertEqual(len(gate.card_text(card).split()), 253)
        err = self.refused(*LONG)
        self.assertIn("- too long: 253 words", err)
        self.assertIn("the limit is 200 words", err)
        self.assertIn(f'- Approve says "Merge it": for a merge, --default must say "{SENTENCE}"', err)
        self.assertNotIn("recommendation", err)
        self.assertIn('the page "How to ask the owner: the short version"', err)
        self.assertIn("Not checked here", err)

    def test_a_short_merge_card_that_only_says_what_it_is_good_for_is_refused(self):
        err = self.refused(*self.merge(GOOD_FOR, STATE))
        self.assertIn("- no line says what was changed: start --context with a line `What was changed: …`", err)
        self.assertEqual(err.count("\n- "), 1, err)

    def test_a_compliant_short_merge_card_goes_on(self):
        self.assertEqual(self.ask(*self.merge(CHANGED, GOOD_FOR, STATE)), ("proceeded", ""))
        self.assertEqual(ask_owner.shown_context(*self.shown.args).splitlines()[-1], "Users get it: next release")

    def test_the_changed_line_is_accepted_bold_plain_and_behind_a_marker(self):
        for lead in ("**What was changed:**", "**What was changed**:", "what was changed:",
                     "- What was changed:", "  * **WHAT WAS CHANGED:**"):
            with self.subTest(lead=lead):
                self.assertEqual(self.ask(*self.merge(f"{lead}{SAID}\n{FILES}", GOOD_FOR, STATE)), ("proceeded", ""))

    def test_a_changed_block_that_names_no_file_is_refused(self):
        want = ("- no file is named under `What was changed:`: name the main files changed, one line each, "
                "with what was edited in each")
        self.assertIn(want, self.refused(*self.merge(f"What was changed:{SAID}", GOOD_FOR, STATE)))
        late = self.merge(f"What was changed:{SAID}", "", "It touches scripts/sync_step.py.", STATE)
        self.assertIn(want, self.refused(*late))
        for plain in ("- the walk and/or the loop moved, in 10.5s.", f"- see {LINK}/files for the walk.",
                      "- the walk moved, e.g. out of the loop."):
            with self.subTest(plain=plain):
                self.assertIn(want, self.refused(*self.merge(f"What was changed:{SAID}", plain, "", STATE)))
        for named in ("- sync_step.py: the folder walk moved.", "- `src/sync`: the folder walk moved.",
                      "- `Makefile`: a new target.", "- skills/sync/SKILL.md: the new step.",
                      "The walk moved out of the loop in scripts/sync_step.py."):
            with self.subTest(named=named):
                self.assertEqual(self.ask(*self.merge(f"What was changed:{SAID}", named, "", STATE)), ("proceeded", ""))
        os.environ["OWNER_CARD_CHANGED_FILES"] = "off"
        self.assertEqual(self.ask(*self.merge(f"What was changed:{SAID}", GOOD_FOR, STATE)), ("proceeded", ""))

    def test_the_reference_card_fits_the_limit(self):
        context = ("What was changed: the benchmark script, which times and grades our agents' answers.\n"
                   "- `scripts/example_bench.py`: a test case can now set a time limit. A slower answer fails.\n"
                   "- Docs and tests for it.\n\nCases without a limit are graded as before.\n"
                   "Worst case: a limit set too low fails a correct answer; removing it from that case undoes "
                   f"it.\n{STATE}")
        ask = ("Merge the benchmark change that lets a test case set a time limit?", "--context", context, *MERGE)
        self.assertEqual(self.ask(*ask), ("proceeded", ""))
        card = {"question": ask[0], "context": context, "default": SENTENCE, "reason": MERGE[5],
                "options": [tuple(NOT_NOW.split("=", 1))], "users_get_it": "next release"}
        self.assertLess(len(gate.card_text(card).split()), 140)

    def test_a_changed_line_that_is_late_short_or_the_question_again_is_refused(self):
        self.assertIn("comes after other details: make it the first line", self.refused(*self.merge(GOOD_FOR, CHANGED, STATE)))
        self.assertIn("has 3 words, and needs at least 8",
                      self.refused(*self.merge("What was changed: the sync script", FILES, STATE)))
        again = "What was changed: the change that makes workspace syncing faster, merge the change that makes syncing faster"
        self.assertIn("only repeats the question", self.refused(*self.merge(again, FILES, STATE)))

    def test_the_backstop_reads_a_linked_merge_question_as_a_merge_ask(self):
        base = tuple(a for a in MERGE if a not in ("--kind", "merge"))
        self.assertEqual(self.ask(*self.merge(CHANGED, STATE, base=base)), ("proceeded", ""))
        err = self.refused(QUESTION, "--context", f"{CHANGED}\n{STATE}", "--default", "Merge it",
                           "--reason", "it saves time", "--option", NOT_NOW, "--users-get-it", "next release",
                           "--acts-on-answer", "self")
        self.assertIn('Approve says "Merge it"', err)

    def test_a_question_that_is_not_a_merge_ask_goes_on_unchanged(self):
        self.assertEqual(self.ask("Send the draft to the client?", "--context", "They asked for it by Friday.",
                                  "--default", "send it", "--option", "Not now=nothing is sent",
                                  "--acts-on-answer", "self"), ("proceeded", ""))
        self.assertEqual(ask_owner.shown_context(*self.shown.args), "They asked for it by Friday.")
        self.assertEqual(self.ask("Which draft?", "--option", "A=the short one", "--option", "B=the long one",
                                  "--acts-on-answer", "self"), ("proceeded", ""))
        self.assertEqual(self.ask("Merge #12?", "--default", "merge it", "--option", "Hold=wait",
                                  "--acts-on-answer", "self"), ("proceeded", ""))
        self.assertEqual(self.ask("Startup stopped: log in now?"), ("proceeded", ""))

    def test_an_approval_ask_that_links_a_pull_request_is_not_a_merge_ask(self):
        ask = ("May I approve the fix for workspace syncing?", "--context",
               f"{CHANGED}\nThis is approval only; nothing is merged.\n{STATE}", "--default",
               "I approve this version", "--reason", "it is the only thing missing", "--option",
               "Not now=I do not approve it", "--acts-on-answer", "self")
        self.assertEqual(self.ask(*ask), ("proceeded", ""))
        err = self.refused(*ask[:3], "--option", "Yes=I approve it", "--option", "Not now=I do not")
        self.assertIn("- no recommendation: give the action you recommend as --default", err)
        err = self.refused(*[a for a in ask if a not in ("--reason", "it is the only thing missing")])
        self.assertIn("- the recommendation has no reason: add --reason", err)

    def test_two_pull_requests_on_one_card_need_a_reason_to_share_it(self):
        lines = (CHANGED, f"A code owner approved both, and all checks pass. {LINK} at 1a2b3c4d and {OTHER} at 5e6f7a8b")
        err = self.refused(*self.merge(*lines))
        self.assertIn("- 2 pull requests on one card (example-org/example-repo#101, example-org/example-repo#102)", err)
        self.assertIn("--work-together", err)
        together = ("--work-together", "the second reads the list the first writes; merge 101 first")
        self.assertEqual(self.ask(*self.merge(*lines, extra=together)), ("proceeded", ""))
        self.assertIn("These work together: the second reads", ask_owner.shown_context(*self.shown.args))
        same = self.merge(CHANGED, STATE, f"The discussion is at {LINK}#discussion_r1.")
        self.assertEqual(self.ask(*same), ("proceeded", ""))

    def test_merge_asks_the_owner_is_not_needed_for_or_cannot_answer_in_one_tap(self):
        def but(flag, *value):
            base = list(MERGE)
            at = base.index(flag)
            return tuple(base[:at] + base[at + 2:]) + ((flag, *value) if value else ())
        err = self.refused(*self.merge(CHANGED, STATE, base=but("--users-get-it", "Test site only")))
        self.assertIn("a merge that reaches only the test site does not need the owner", err)
        err = self.refused(*self.merge(CHANGED, STATE, base=but("--users-get-it")))
        self.assertIn("- it does not say when users get the change: pass --users-get-it", err)
        for no_version in (f"All checks pass. {LINK}", f"All checks pass. {LINK} on 20261223"):
            self.assertIn("- the link has no version", self.refused(*self.merge(CHANGED, no_version)))
        err = self.refused(*self.merge(CHANGED, "All checks pass on 1a2b3c4d."))
        self.assertIn("- no link to the pull request", err)
        err = self.refused(*self.merge(CHANGED, STATE, base=but("--acts-on-answer")))
        self.assertIn("- it does not say that you merge it: pass --acts-on-answer self", err)

    def test_each_further_pull_request_allows_more_words_only_with_work_together(self):
        def card(pad, *links, extra=()):
            state = " and ".join(f"{u} at 1a2b3c4d" for u in links)
            return self.merge(CHANGED, "", "word " * pad, f"All checks pass. {state}", extra=extra)
        together = ("--work-together", "the second reads the list the first writes")
        base = len(gate.card_text({"question": QUESTION, "context": "\n".join([CHANGED, "", "", f"All checks pass. {LINK} at 1a2b3c4d and {OTHER} at 5e6f7a8b"]),
                                   "default": SENTENCE, "reason": MERGE[5], "options": [tuple(NOT_NOW.split("=", 1))],
                                   "users_get_it": "next release", "work_together": together[1]}).split())
        self.assertEqual(self.ask(*card(230 - base, LINK, OTHER, extra=together)), ("proceeded", ""))
        err = self.refused(*card(231 - base, LINK, OTHER, extra=together))
        self.assertIn("- too long: 231 words", err)
        self.assertIn("the limit is 230 words for a card with 2 pull requests", err)
        err = self.refused(*card(231 - base, LINK, OTHER))
        self.assertIn("the limit is 200 words:", err)
        self.assertIn("- 2 pull requests on one card", err)
        third = "https://github.com/example-org/example-repo/pull/103"
        err = self.refused(*card(300, LINK, OTHER, third, extra=together))
        self.assertIn("the limit is 260 words for a card with 3 pull requests", err)
        err = self.refused(*card(300, LINK, extra=together))
        self.assertIn("the limit is 200 words:", err)

    def test_the_approve_sentence_may_run_on_in_place_of_its_full_stop(self):
        def approve(said):
            base = list(MERGE)
            base[base.index("--default") + 1] = said
            return self.ask(*self.merge(CHANGED, STATE, base=tuple(base)))
        for said in ("I merge this version, or a newer one only if the PR's own changes are the same, and tell you when it's done.",
                     "I merge this version, or a newer one only if the PR's own changes are the same",
                     "I merge this version, or a newer one only if the PR\u2019s own changes are the same",
                     "i merge this  version, or a newer one only if the pull request's own changes are the same.",
                     f"Recommended. {SENTENCE}"):
            with self.subTest(said=said):
                self.assertEqual(approve(said), ("proceeded", ""))
        rc, err = approve("I merge this version and tell you when it's done.")
        self.assertEqual(rc, 3)
        self.assertIn("for a merge, --default must say", err)

    def test_kind_other_switches_the_merge_rules_off(self):
        ask = ("Undo yesterday's merge?", "--context", f"{CHANGED}\nIt broke sign-in. {LINK}", "--default",
               "I revert it", "--reason", "sign-in is down", "--option", "Not now=it stays",
               "--acts-on-answer", "self")
        self.assertIn("for a merge, --default must say", self.refused(*ask))
        self.assertEqual(self.ask(*ask, "--kind", "other"), ("proceeded", ""))

    def test_too_many_buttons_and_any_long_question_are_refused(self):
        err = self.refused("Which plan?", "--default", "plan one", "--option", "Two=plan two", "--option",
                           "Three=plan three", "--option", "Four=plan four", "--acts-on-answer", "self")
        self.assertIn("- 4 buttons, and the most is 3", err)
        err = self.refused("Log in now?", "--context", "word " * 200)
        self.assertIn("- too long: 203 words", err)

    def test_limits_wording_and_the_switch_come_from_config(self):
        os.environ["OWNER_CARD_MAX_WORDS"] = "20"
        os.environ["OWNER_CARD_RULES_PAGE"] = "Our asking rules"
        err = self.refused("Send the draft to the client?", "--context", "word " * 20)
        self.assertIn("the limit is 20 words", err)
        self.assertIn('the page "Our asking rules"', err)
        os.environ["OWNER_CARD_RECOMMENDATION_SCOPE"] = "all"
        self.assertIn("- no recommendation", self.refused("Which draft?", "--option", "A=short", "--option", "B=long"))
        os.environ["OWNER_CARD_MAX_WORDS"] = "many"
        rc, err = self.ask("Log in now?")
        self.assertEqual(rc, 4, err)
        self.assertIn("QUESTION GATE UNAVAILABLE", err)
        os.environ["OWNER_CARD_GATE"] = "off"
        self.assertEqual(self.ask(*LONG), ("proceeded", ""))


if __name__ == "__main__":
    unittest.main()
