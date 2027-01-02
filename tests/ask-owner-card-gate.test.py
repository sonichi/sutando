#!/usr/bin/env python3
"""The owner-card gate (skills/owner-ask-gate): a lint on a card's shape, off until a computer turns it on.

Through scripts/ask-owner.py with the shipped skills, a temp workspace, no network.
Off (the default): nothing is refused and nothing is printed, whatever the card.
On (OWNER_CARD_GATE=on):
- a 262-word merge card whose Approve says only "Merge it" is refused (exit 3, nothing recorded) for
  its length and for the button, and not for a missing recommendation: it had one, first;
- a short merge card with the full Approve sentence and when users get it, which says only what the
  change is good for, is refused for the missing what-was-changed line;
- a compliant short merge card goes on, and the owner's context gains the when-users-get-it line;
- a card read as a merge ask needs --changes, --code and --code-short, as a declared one does;
- the what-was-changed line is accepted bold or plain, any case, behind a list marker, and as short
  as one clause that names its file; one that comes late or says nothing is refused, and so is a
  block that names no file before its first blank line ("and/or" and a link are not files);
- an ordinary question is never refused for length: over the target it is sent with a warning; more
  than three buttons is refused;
- words are counted in any script, and a card in another language with its own configured wording goes on;
- a card that is not a merge ask may link several pull requests; a merge card may not, unless
  --work-together says why, and then each pull request carries its own version and adds 30 words;
- the Approve text must start with the required sentence; ", and …" or a further sentence may follow;
- a test-site-only merge is refused without reading as permission to merge, and goes on when
  --users-get-it says why the owner is still needed;
- --kind other switches the merge rules off for a card whose question merely says merge;
- an owner card runs the whole way to the queued message, and a refused one leaves nothing.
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
skill_roots = sys.modules["skill_roots"]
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
DIFFERENT = "so that a sync takes 60 seconds, not 90"
CODE = ("--pr", "example-org/example-repo#101", "--code", "sync_step.py: reads a folder per file -> reads it once",
        "--code-short", "sync_step.py reads each folder once")
MERGE = ("--kind", "merge", "--changes", DIFFERENT, "--default", SENTENCE, "--reason", "it saves time on every sync",
         "--option", NOT_NOW, "--users-get-it", "next release", "--acts-on-answer", "self", *CODE)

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
        "Not now=nothing is merged and I wait", "--kind", "merge", "--changes", DIFFERENT,
        "--users-get-it", "next release", "--acts-on-answer", "self", *CODE)


class Proceeded(Exception):
    """Raised at the store lookup that follows the gates: the card went on."""


def but(flag, *value, base=MERGE):
    """`base` without `flag` and its value, then `flag` with `value` when one is given."""
    args = list(base)
    at = args.index(flag)
    return tuple(args[:at] + args[at + 2:]) + ((flag, *value) if value else ())


class _Gate(unittest.TestCase):
    SWITCH = "on"

    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="ask-owner-card-"))
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        clean = {k: v for k, v in os.environ.items()
                 if not k.startswith("OWNER_CARD_") and k != "SUTANDO_WORKER_ID"}
        if self.SWITCH:
            clean["OWNER_CARD_GATE"] = self.SWITCH
        patch = mock.patch.dict(os.environ, clean, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        size = {"files": 2, "added": 5, "removed": 1}
        pulls = mock.patch.object(ask_owner, "read_pulls", lambda refs: [size] * len(refs))
        pulls.start()
        self.addCleanup(pulls.stop)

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

    def goes_on(self, *argv):
        self.assertEqual(self.ask(*argv), ("proceeded", ""))

    def merge(self, *context_lines, extra=(), base=MERGE):
        return (QUESTION, "--context", "\n".join(context_lines), *base, *extra)


class OffByDefault(_Gate):
    SWITCH = ""

    def test_the_shipped_skill_declares_the_gate_and_ships_it_off(self):
        self.assertIn(REPO / "skills" / "owner-ask-gate" / "scripts" / "owner_card_gate.py",
                      ask_owner.resolve_gates(self.ws))
        import json
        self.assertEqual(json.loads(gate.MANIFEST.read_text())["config"]["OWNER_CARD_GATE"], "off")

    def test_off_nothing_is_refused_or_printed(self):
        self.goes_on(*LONG)
        self.goes_on("Log in now?", "--context", "word " * 400)
        self.goes_on("Which plan?", "--option", "A=one", "--option", "B=two", "--option", "C=three",
                     "--option", "D=four", "--acts-on-answer", "self")
        os.environ["OWNER_CARD_MAX_WORDS"] = "many"
        self.goes_on("Log in now?")


class CardGate(_Gate):
    def test_the_long_merge_card_is_refused_for_length_and_button_not_recommendation(self):
        card = {"question": LONG[0], "context": LONG_CONTEXT, "default": "Merge it",
                "reason": LONG[6], "options": [("Not now", "nothing is merged and I wait")],
                "users_get_it": "next release", "changes": DIFFERENT}
        self.assertEqual(gate.word_count(gate.card_text(card)), 262)
        err = self.refused(*LONG)
        self.assertIn("- too long: 262 words", err)
        self.assertIn("the limit is 200 words:", err)
        self.assertIn(f'- Approve says "Merge it": for a merge, --default must start with "{SENTENCE}"', err)
        self.assertNotIn("recommendation", err)
        self.assertIn('the page "How to ask the owner: the short version"', err)
        self.assertIn("This checks the card's shape only", err)

    def test_a_short_merge_card_that_only_says_what_it_is_good_for_is_refused(self):
        err = self.refused(*self.merge(GOOD_FOR, STATE))
        self.assertIn("- no line says what was changed: start --context with a line `What was changed: …`", err)
        self.assertEqual(err.count("\n- "), 1, err)

    def test_a_compliant_short_merge_card_goes_on(self):
        self.goes_on(*self.merge(CHANGED, GOOD_FOR, STATE))
        self.assertEqual(ask_owner.shown_context(*self.shown.args).splitlines()[-1], "Users get it: next release")

    def test_the_changed_line_is_accepted_bold_plain_and_behind_a_marker(self):
        for lead in ("**What was changed:**", "**What was changed**:", "what was changed:",
                     "- What was changed:", "  * **WHAT WAS CHANGED:**"):
            with self.subTest(lead=lead):
                self.goes_on(*self.merge(f"{lead}{SAID}\n{FILES}", GOOD_FOR, STATE))

    def test_a_concise_change_line_that_names_its_file_goes_on(self):
        self.goes_on(*self.merge("What was changed: Reject expired tokens in `oauth_grants.py`", "", STATE))
        self.goes_on(*self.merge("What was changed: reject expired tokens in src/oauth_grants.py.", "", STATE))

    def test_a_changed_line_that_is_late_or_empty_is_refused(self):
        self.assertIn("comes after other details: make it the first line", self.refused(*self.merge(GOOD_FOR, CHANGED, STATE)))
        self.assertIn("line says nothing", self.refused(*self.merge("What was changed:", FILES, STATE)))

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
                self.goes_on(*self.merge(f"What was changed:{SAID}", named, "", STATE))

    def test_the_reference_card_fits_the_limit(self):
        context = ("What was changed: the benchmark script, which times and grades our agents' answers.\n"
                   "- `scripts/example_bench.py`: a test case can now set a time limit. A slower answer fails.\n"
                   "- Docs and tests for it.\n\nCases without a limit are graded as before.\n"
                   "Worst case: a limit set too low fails a correct answer; removing it from that case undoes "
                   f"it.\n{STATE}")
        ask = ("Merge the benchmark change that lets a test case set a time limit?", "--context", context, *MERGE)
        self.goes_on(*ask)
        card = {"question": ask[0], "context": context, "default": SENTENCE, "reason": MERGE[7],
                "options": [tuple(NOT_NOW.split("=", 1))], "users_get_it": "next release", "changes": DIFFERENT}
        self.assertLess(gate.word_count(gate.card_text(card)), 140)

    def test_the_backstop_reads_a_linked_merge_question_as_a_merge_ask(self):
        self.goes_on(*self.merge(CHANGED, STATE, base=but("--kind")))
        err = self.refused(*self.merge(CHANGED, STATE, base=but("--default", "Merge it", base=but("--kind"))))
        self.assertIn('Approve says "Merge it"', err)

    def test_an_ordinary_question_is_never_refused_for_length(self):
        self.goes_on("Send the draft to the client?", "--context", "They asked for it by Friday.",
                     "--default", "send it", "--option", "Not now=nothing is sent", "--acts-on-answer", "self")
        self.assertEqual(ask_owner.shown_context(*self.shown.args), "They asked for it by Friday.")
        self.goes_on("Which draft?", "--option", "A=the short one", "--option", "B=the long one",
                     "--acts-on-answer", "self")
        self.goes_on("Merge #12?", "--default", "merge it", "--option", "Hold=wait", "--acts-on-answer", "self")
        rc, err = self.ask("Log in now?", "--context", "word " * 200)
        self.assertEqual(rc, "proceeded")
        self.assertTrue(err.startswith('ask-owner: warning, sent anyway (the page "How to ask the owner: the '
                                       'short version"): too long: 203 words ('), err)
        self.assertIn("and the limit is 200 words: leave out history", err)
        self.assertEqual(err.count("\n"), 1, "one line")

    def test_more_buttons_than_can_be_shown_is_refused(self):
        err = self.refused("Which plan?", "--default", "plan one", "--option", "Two=plan two", "--option",
                           "Three=plan three", "--option", "Four=plan four", "--acts-on-answer", "self")
        self.assertIn("- 4 buttons, and the most is 3", err)

    def test_words_are_counted_in_any_script(self):
        self.assertEqual(gate.word_count("Объединить изменение, которое ускоряет синхронизацию?"), 5)
        self.assertEqual(gate.word_count("¿Fusionar el cambio — que acelera la sincronización?"), 7)
        self.assertEqual(gate.word_count("合并让同步更快的改动"), 5)
        self.assertEqual(gate.word_count("同期を速くする変更 scripts/sync_step.py を入れますか"), 9)
        self.assertEqual(gate.word_count("รวมการเปลี่ยนแปลงนี้"), 10)
        rc, err = self.ask("现在登录吗？", "--context", "字" * 500)
        self.assertEqual(rc, "proceeded")
        self.assertIn("too long: 253 words", err)

    def test_a_card_in_another_language_goes_on_with_its_own_wording(self):
        os.environ["OWNER_CARD_CHANGED_PREFIX"] = "改了什么："
        os.environ["OWNER_CARD_MERGE_APPROVE"] = "我合并这个版本，或者只有在改动相同的情况下合并更新的版本。"
        context = f"改了什么：同步步骤现在每个文件夹只读一次。\n- `scripts/sync_step.py`：遍历移出了循环。\n\n负责人已批准，检查全部通过。{LINK} at 1a2b3c4d"
        ask = ("合并让同步更快的改动？", "--context", context, "--kind", "merge", "--default",
               os.environ["OWNER_CARD_MERGE_APPROVE"], "--reason", "每次同步都省时间", "--option",
               "暂不=不合并", "--changes", "这样同步要 60 秒，而不是 90 秒", "--users-get-it", "下个版本", "--acts-on-answer", "self", *CODE)
        self.goes_on(*ask)
        self.assertIn("- no line says what was changed", self.refused(*ask[:2], context.split("\n\n")[1], *ask[3:]))

    def test_a_card_that_is_not_a_merge_ask_may_link_several_pull_requests(self):
        ask = ("May I approve the fix for workspace syncing?", "--context",
               f"{CHANGED}\nThis is approval only; nothing is merged. It builds on {OTHER}.\n{STATE}", "--default",
               "I approve this version", "--reason", "it is the only thing missing", "--option",
               "Not now=I do not approve it", "--acts-on-answer", "self")
        self.goes_on(*ask)
        self.goes_on("Which of the two fixes should we keep?", "--context",
                     f"What was changed: both edit `scripts/sync_step.py`.\n\n{LINK} and {OTHER}", "--default",
                     "keep the first", "--reason", "it is smaller", "--option", "Second=keep the second",
                     "--acts-on-answer", "self")
        err = self.refused(*ask[:3], "--option", "Yes=I approve it", "--option", "Not now=I do not")
        self.assertIn("- no recommendation: give the action you recommend as --default", err)
        err = self.refused(*but("--reason", base=ask))
        self.assertIn("- the recommendation has no reason: add --reason", err)

    def test_a_merge_card_with_several_pull_requests_needs_a_reason_and_each_version(self):
        both = f"A code owner approved both, and all checks pass. {LINK} at 1a2b3c4d and {OTHER} at 5e6f7a8b"
        err = self.refused(*self.merge(CHANGED, both))
        self.assertIn("- 2 pull requests on one merge card (example-org/example-repo#101, example-org/example-repo#102)", err)
        self.assertIn("--work-together", err)
        together = ("--work-together", "the second reads the list the first writes; merge 101 first")
        self.goes_on(*self.merge(CHANGED, both, extra=together))
        self.assertIn("These work together: the second reads", ask_owner.shown_context(*self.shown.args))
        one = f"All checks pass. {LINK} at 1a2b3c4d and {OTHER}"
        err = self.refused(*self.merge(CHANGED, one, extra=together))
        self.assertIn("- the link to example-org/example-repo#102 has no version", err)
        self.assertNotIn("#101 has no version", err)
        far = f"All checks pass on 5e6f7a8b. {LINK} at 1a2b3c4d and {OTHER}"
        self.assertIn("#102 has no version", self.refused(*self.merge(CHANGED, far, extra=together)))
        self.goes_on(*self.merge(CHANGED, STATE, f"The discussion is at {LINK}#discussion_r1."))
        for form in (f"{LINK}@1a2b3c4d", f"{LINK}/commits/1a2b3c4d", f"{LINK} at `1a2b3c4d`", f"{LINK} 1a2b3c4d"):
            with self.subTest(form=form):
                self.goes_on(*self.merge(CHANGED, f"All checks pass. {form}"))

    def test_each_further_pull_request_allows_more_words_only_with_work_together(self):
        def card(pad, *links, extra=()):
            state = " and ".join(f"{u} at 1a2b3c4d" for u in links)
            return self.merge(CHANGED, "", "word " * pad, f"All checks pass. {state}", extra=extra)
        together = ("--work-together", "the second reads the list the first writes")
        base = gate.word_count(gate.card_text({
            "question": QUESTION, "context": f"{CHANGED}\nAll checks pass. {LINK} at 1a2b3c4d and {OTHER} at 1a2b3c4d",
            "default": SENTENCE, "reason": MERGE[7], "options": [tuple(NOT_NOW.split("=", 1))],
            "users_get_it": "next release", "changes": DIFFERENT, "work_together": together[1]}))
        self.goes_on(*card(230 - base, LINK, OTHER, extra=together))
        err = self.refused(*card(231 - base, LINK, OTHER, extra=together))
        self.assertIn("- too long: 231 words", err)
        self.assertIn("the limit is 230 words for a card with 2 pull requests", err)
        err = self.refused(*card(231 - base, LINK, OTHER))
        self.assertIn("the limit is 200 words:", err)
        third = "https://github.com/example-org/example-repo/pull/103"
        err = self.refused(*card(300, LINK, OTHER, third, extra=together))
        self.assertIn("the limit is 260 words for a card with 3 pull requests", err)
        self.assertIn("the limit is 200 words:", self.refused(*card(300, LINK, extra=together)))

    def test_the_approve_text_starts_with_the_sentence(self):
        def approve(said):
            return self.ask(*self.merge(CHANGED, STATE, base=but("--default", said)))
        for said in ("I merge this version, or a newer one only if the PR's own changes are the same, and tell you when it's done.",
                     "I merge this version, or a newer one only if the PR's own changes are the same",
                     "I merge this version, or a newer one only if the PR’s own changes are the same",
                     "  i merge this  version, or a newer one only if the pull request's own changes are the same.",
                     f"{SENTENCE} Then I tell you it is done."):
            with self.subTest(said=said):
                self.assertEqual(approve(said), ("proceeded", ""))
        for said in ("I merge this version and tell you when it's done.", f"Recommended. {SENTENCE}",
                     f"Never mind what follows: {SENTENCE}", SENTENCE[:-1] + ", but only after I rewrite it",
                     SENTENCE[:-1] + " or not"):
            with self.subTest(said=said):
                rc, err = approve(said)
                self.assertEqual(rc, 3)
                self.assertIn("for a merge, --default must start with", err)

    def test_a_test_site_only_merge_is_refused_without_reading_as_permission(self):
        err = self.refused(*self.merge(CHANGED, STATE, base=but("--users-get-it", "Test site only")))
        self.assertIn("- this reaches the test site only, which does not need the owner's card: use the "
                      "authorised driver and the normal gates. This is not permission to merge.", err)
        self.assertNotIn("merge it yourself", err)
        sensitive = but("--users-get-it", "test site only; it changes who can sign in")
        self.goes_on(*self.merge(CHANGED, STATE, base=sensitive))
        self.assertEqual(ask_owner.shown_context(*self.shown.args).splitlines()[-1],
                         "Users get it: test site only; it changes who can sign in")

    def test_a_card_read_as_a_merge_ask_says_what_changes_too(self):
        self.goes_on(*self.merge(CHANGED, STATE, base=but("--kind")))
        err = self.refused(*self.merge(CHANGED, STATE, base=but("--code", base=but("--changes", base=but("--kind")))))
        self.assertIn("- it does not say what changes: pass --kind merge with --changes, --code\n", err)
        self.assertIn("pass --kind other", err)
        for part in ("--changes", "--code", "--code-short"):
            err = self.refused(*self.merge(CHANGED, STATE, base=but(part)))
            self.assertEqual((err.count("\n- "), err.count(f"Pass {part} ")), (1, 1), err)

    def test_merge_asks_the_owner_cannot_answer_in_one_tap(self):
        err = self.refused(*self.merge(CHANGED, STATE, base=but("--users-get-it")))
        self.assertIn("- it does not say when users get the change: pass --users-get-it", err)
        for no_version in (f"All checks pass. {LINK}", f"All checks pass. {LINK} on 20261223"):
            self.assertIn("- the link to example-org/example-repo#101 has no version",
                          self.refused(*self.merge(CHANGED, no_version)))
        err = self.refused(*self.merge("What was changed: `scripts/sync_step.py` reads each folder once.",
                                       "All checks pass on 1a2b3c4d."))
        self.assertIn("- no link to the pull request", err)
        err = self.refused(*self.merge(CHANGED, STATE, base=but("--acts-on-answer")))
        self.assertIn("- it does not say that you merge it: pass --acts-on-answer self", err)

    def test_kind_other_switches_the_merge_rules_off(self):
        ask = ("Undo yesterday's merge?", "--context", f"{CHANGED}\nIt broke sign-in. {LINK}", "--default",
               "I revert it", "--reason", "sign-in is down", "--option", "Not now=it stays",
               "--acts-on-answer", "self")
        self.assertIn("for a merge, --default must start with", self.refused(*ask))
        self.assertIn("If this does not ask to merge, pass --kind other", self.refused(*ask))
        self.assertNotIn("--kind other", self.refused(*ask, "--kind", "merge", "--changes", DIFFERENT))
        self.goes_on(*ask, "--kind", "other")

    def test_limits_and_wording_come_from_config(self):
        os.environ["OWNER_CARD_MAX_WORDS"] = "20"
        os.environ["OWNER_CARD_RULES_PAGE"] = "Our asking rules"
        err = self.refused(*self.merge(CHANGED, STATE))
        self.assertIn("the limit is 20 words", err)
        self.assertIn('the page "Our asking rules"', err)
        os.environ["OWNER_CARD_MAX_WORDS"] = "many"
        rc, err = self.ask("Log in now?")
        self.assertEqual(rc, 4, err)
        self.assertIn("QUESTION GATE UNAVAILABLE", err)


class WholePath(_Gate):
    """No stub after the gates: with only this skill installed, the ask is queued for the owner's DM."""

    def setUp(self):
        super().setUp()
        (self.ws / "results").mkdir()
        skills = self.ws / "only-this-skill"
        skills.mkdir()
        (skills / "owner-ask-gate").symlink_to(REPO / "skills" / "owner-ask-gate", target_is_directory=True)
        patch = mock.patch.object(skill_roots, "REPO_SKILLS", skills)
        patch.start()
        self.addCleanup(patch.stop)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = ask_owner.main([*argv, "--workspace", str(self.ws)])
        return rc, out.getvalue(), err.getvalue()

    def queued(self):
        return sorted((self.ws / "results").glob("proactive-*.txt"))

    def test_an_owner_card_is_queued_with_every_line_the_gate_checked(self):
        rc, out, err = self.run_cli(*self.merge(CHANGED, GOOD_FOR, STATE))
        self.assertEqual(rc, 0, err)
        self.assertIn("sent: queued owner-dm", out)
        [f] = self.queued()
        body = f.read_text()
        self.assertIn(f"{QUESTION[:-1]}, {DIFFERENT}?\n\nWhat changes in the code:\n- sync_step.py: ", body)
        self.assertIn(f"2 files, +5 -1\n\nWhat was changed:{SAID}\n- `scripts/sync_step.py`", body)
        self.assertIn(f"{LINK} at 1a2b3c4d\nUsers get it: next release\n", body)
        self.assertIn(f"- Approve: {SENTENCE}\n- Not now: nothing is merged, and I do not ask again\n", body)

    def test_a_refused_owner_card_queues_and_records_nothing(self):
        rc, out, err = self.run_cli(*LONG)
        self.assertEqual((rc, out), (3, ""))
        self.assertIn("- too long: 262 words", err)
        self.assertEqual(self.queued(), [])
        self.assertFalse((self.ws / "state").exists(), "no record of any kind")

    def test_an_ordinary_long_question_is_queued_with_a_warning(self):
        rc, out, err = self.run_cli("Log in now?", "--context", "word " * 200)
        self.assertEqual(rc, 0, err)
        self.assertIn("warning, sent anyway", err)
        self.assertEqual(len(self.queued()), 1)


if __name__ == "__main__":
    unittest.main()
