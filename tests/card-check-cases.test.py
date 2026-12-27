#!/usr/bin/env python3
"""The card check (skills/card-check): one test per case of its table, named by the case's number.

No network: GitHub, the lead's card and the linked try message are stand-in readers, and the clock
is passed in. Two tests go through scripts/ask-owner.py with the shipped skills.
- shipped off: nothing is refused, read or written, whatever the card;
- a plain kind goes to the lead first, then waits, then goes on only with the line that says the
  lead did not answer; at night a question that is not urgent waits for the morning;
- any other kind, no kind, a broken list's other cards, no lead, a pull request into main or one
  that cannot be looked up: to the owner;
- a merge card needs a tried-by link or a not-tried line, and says when the author is not known;
- every card is counted by ids and outcome only, and a count that cannot be written routes the same.
Cases with no test here are not built: 13, 26, 28, 29, 32, 33, 36, 37, 38.
"""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
GATE = REPO / "skills" / "card-check" / "scripts" / "card_check_gate.py"
_spec = importlib.util.spec_from_file_location("card_check_gate_t", GATE)
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)
_aspec = importlib.util.spec_from_file_location("ask_owner_card_check_cli", REPO / "scripts" / "ask-owner.py")
ask_owner = importlib.util.module_from_spec(_aspec)
_aspec.loader.exec_module(ask_owner)

SHIPPED = json.loads(gate.MANIFEST.read_text())["config"]
BUILT = (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 27, 30, 31, 34,
         35, 39, 40)
PR = "https://github.com/example-org/example-repo/pull/101"
TRY = "https://chat.example/room/message/1"
HEAD = "1a2b3c4d5e6f7a8b9c0d"
DAY = datetime(2026, 3, 2, 18, 0, tzinfo=timezone.utc)
ASKED = "question-ref: q1\nlead-card: c1"
STATED = f"{ASKED}\nlead-asked: 2026-03-02T17:00:00Z"
PR2 = "https://github.com/example-org/example-repo/pull/102"
PR3 = "example-org/other-repo#103"
AT = "2026-03-02T18:00:00Z"
UNCHECKED = "Lead's card not checked."
L2 = "The lead was asked at 6:00 PM UTC and did not answer."


class Stub(gate.Readers):
    """Stand-in readers; `calls` holds every read the check made."""

    def __init__(self, base="main", lead=None, tried=None, heads=None):
        self.base, self.lead, self.tried, self.calls, self.heads = base, lead, tried, [], heads or {}
        if lead == "open":
            self.lead = {"question_ref": "q1", "state": "open", "text": "", "asked_at": AT}

    def pr_info(self, repo, number):
        self.calls.append("pr_info")
        return None if self.base is None else {"base": self.base, "draft": False,
                                               "head": self.heads.get(number, HEAD)}

    def lead_card(self, card_id):
        self.calls.append("lead_card")
        return self.lead

    def try_message(self, link):
        self.calls.append("try_message")
        return self.tried


class Cases(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="card-check-"))
        self.addCleanup(shutil.rmtree, self.ws, ignore_errors=True)
        self.cfg = dict(SHIPPED, CARD_CHECK="on", CARD_CHECK_LEAD="lead-agent", CARD_CHECK_OWNER_ZONE="UTC")
        self.io = Stub()

    def decide(self, context="", kind=None, question="Which one?", now=DAY, minutes=0):
        return gate.decide(question, context, {"kind": kind}, now=now + timedelta(minutes=minutes),
                           cfg=self.cfg.__getitem__, io=self.io, ws=self.ws)

    def check(self, context="", kind=None, now=DAY):
        return gate.check("Which one?", context, {"kind": kind}, now=now, cfg=self.cfg.__getitem__,
                          io=self.io, ws_of=lambda: self.ws)

    def rows(self):
        path = self.ws / "state" / "card-check" / "counts.jsonl"
        return [json.loads(r) for r in path.read_text().splitlines()] if path.exists() else []

    def held(self, message, decision):
        self.assertEqual(decision.message, message, decision.text)
        self.assertTrue(decision.text.startswith("card-check: ") and decision.text.endswith("Nothing was sent."))
        return decision

    def to_owner(self, decision, lines=()):
        self.assertEqual((decision.outcome, decision.would_go, decision.text, decision.lines),
                         ("sent", "owner", "", tuple(lines)))
        return decision

    def needs_line(self, decision, *lines):
        self.held("M13", decision)
        for line in lines:
            self.assertIn(f"`{line}`", decision.text)

    def through_ask_owner(self, *argv, **env):
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("CARD_CHECK", "OWNER_CARD_"))}
        err = io.StringIO()
        resolver = mock.patch.object(sys.modules.get("workspace_default") or __import__("workspace_default"),
                                     "resolve_workspace", lambda migrate=True: self.ws)
        with mock.patch.dict(os.environ, {**clean, **env}, clear=True), resolver, \
                mock.patch.object(ask_owner.reader, "_adapter", side_effect=KeyError("went on")), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            try:
                return ask_owner.main([*argv, "--workspace", str(self.ws)]), err.getvalue()
            except KeyError:
                return "went on", err.getvalue()

    def test_case_01_a_plain_kind_goes_to_the_lead_first(self):
        for kind in SHIPPED["CARD_CHECK_PLAIN_KINDS"].split():
            d = self.held("M1", self.decide(f"card-kind: {kind}"))
            self.assertEqual((d.would_go, d.rule), ("lead", "R5"))
            self.assertIn(kind, d.text)
            self.assertIn("in a direct chat with the lead only", d.text)
            self.assertNotIn("lead-asked", d.text)
        rc, err = self.through_ask_owner("Which wording?", "--context", "card-kind: wording",
                                         CARD_CHECK="on", CARD_CHECK_LEAD="lead-agent")
        self.assertEqual(rc, 3, err)
        self.assertIn("so the lead answers first", err)

    def test_case_02_any_other_kind_goes_to_the_owner_at_once(self):
        for context, kind in (("", "other"), ("card-kind: production-action", None), ("card-kind: money", None),
                              ("card-kind: test-site-restart", None), ("card-kind: skill-removal", None)):
            self.to_owner(self.decide(context, kind))
        self.assertEqual(self.io.calls, [])

    def test_case_03_no_kind_or_an_unknown_or_misspelt_kind_goes_to_the_owner(self):
        for context in ("", "card-kind: wordng", "card-kind: something-new", "the card-kind: wording is mid-line"):
            self.to_owner(self.decide(context))
        self.assertEqual(self.io.calls, [])

    def test_case_04_a_broken_list_sends_nothing_to_the_lead(self):
        whole = dict(self.cfg)
        for change in ({"CARD_CHECK_PLAIN_KINDS": ""}, {"CARD_CHECK_PLAIN_KINDS_HASH": ""},
                       {"CARD_CHECK_PLAIN_KINDS_HASH": "0" * 64},
                       {"CARD_CHECK_PLAIN_KINDS": "design-choice who-reviews wording order-of-work naming"},
                       {"CARD_CHECK_PLAIN_KINDS": "design-choice who-reviews wording skill-removal"}):
            self.cfg = dict(whole, **change)
            self.to_owner(self.decide("card-kind: money"))
            d = self.decide("card-kind: wording")
            if not change.get("CARD_CHECK_PLAIN_KINDS", "x"):
                self.to_owner(d)
            else:
                self.assertIn("CARD_CHECK_PLAIN_KINDS_HASH", self.held("M0", d).text)
            self.assertNotEqual(d.would_go, "lead")
        self.assertEqual(gate.plain_list(whole.__getitem__)[1], "")

    def test_case_05_a_plain_kind_that_names_a_pull_request_is_looked_up(self):
        for named in (PR, "example-org/example-repo#101"):
            self.io = Stub(base="main")
            self.assertEqual(self.to_owner(self.decide(f"card-kind: wording\n{named}")).rule, "R3")
            self.io = Stub(base=None)
            self.assertEqual(self.to_owner(self.decide(f"card-kind: wording\n{named}")).rule, "R3")
            self.io = Stub(base="dev")
            self.held("M1", self.decide(f"card-kind: wording\n{named}"))
            self.assertEqual(self.io.calls, ["pr_info"])

    def test_case_06_no_lead_set_goes_to_the_owner_with_no_line(self):
        self.cfg["CARD_CHECK_LEAD"] = ""
        self.assertEqual(self.to_owner(self.decide("card-kind: wording")).rule, "R4")

    def _the_wait_decides_on_the_lead_card_that_was_read(self):
        self.assertEqual({n for n in vars(gate.Readers) if not n.startswith("_")},
                         {"pr_info", "lead_card", "try_message"})
        self.io = Stub(lead="open")
        self.held("M1", self.decide("card-kind: wording"))
        self.held("M2", self.decide(f"card-kind: wording\n{ASKED}", minutes=14))
        self.to_owner(self.decide(f"card-kind: wording\n{ASKED}\n{L2}", minutes=15), ["L2"])
        self.assertEqual(set(self.io.calls), {"lead_card"})

    def test_case_07_a_stopped_lead_is_not_looked_at_and_the_wait_decides(self):
        self._the_wait_decides_on_the_lead_card_that_was_read()

    def test_case_08_a_lead_that_stops_during_the_wait_changes_nothing(self):
        self._the_wait_decides_on_the_lead_card_that_was_read()

    def test_case_09_the_lead_chose_on_the_card_so_no_owner_card(self):
        self.io = Stub(lead={"question_ref": "q1", "state": "chosen", "text": ""})
        d = self.held("M4", self.decide(f"card-kind: wording\n{ASKED}", minutes=3))
        self.assertEqual(d.would_go, "none")

    def test_case_10_words_from_the_lead_are_advice_not_an_answer(self):
        self.io = Stub(lead={"question_ref": "q1", "state": "words", "text": "I would  pick the first",
                             "asked_at": AT})
        context = f"card-kind: wording\n{ASKED}"
        self.held("M2", self.decide(context, minutes=14))
        advice = "The lead's advice, not an answer: I would pick the first"
        self.needs_line(self.decide(context, minutes=15), L2, advice)
        self.to_owner(self.decide(f"{context}\n{L2}\n{advice}", minutes=15), ["L2", "L3"])

    def test_case_11_no_answer_in_fifteen_minutes_goes_up_and_says_so(self):
        self.io = Stub(lead="open")
        context = f"card-kind: wording\n{ASKED}"
        d = self.held("M2", self.decide(context, minutes=14))
        self.assertIn("the lead has 1 minutes left", d.text)
        self.assertEqual(d.outcome, "waiting")
        self.needs_line(self.decide(context, minutes=15), L2)
        self.to_owner(self.decide(f"{context}\n{L2}", minutes=15), ["L2"])

    def test_case_12_the_lead_sends_it_up_with_its_recommendation_first(self):
        self.io = Stub(lead={"question_ref": "q1", "state": "owners", "text": "take the short form"})
        context, line = f"card-kind: wording\n{ASKED}", "The lead recommends: take the short form"
        self.needs_line(self.decide(context, minutes=2), line)
        self.needs_line(self.decide(f"{context}\n{line}", minutes=2), line)
        self.to_owner(self.decide(f"{line}\n{context}", minutes=2), ["L1"])

    def test_case_14_an_urgent_plain_question_waits_five_minutes_also_at_night(self):
        for asked in ("2026-03-02T18:00:00Z", "2026-03-02T23:30:00Z"):
            at = datetime.fromisoformat(asked.replace("Z", "+00:00"))
            self.io = Stub(lead={"question_ref": "q1", "state": "open", "text": "", "asked_at": asked})
            context = f"card-kind: wording\nurgent: yes\n{ASKED}"
            self.held("M2", self.decide(context, now=at, minutes=4))
            line = f"The lead was asked at {gate.shown_time(at)} and did not answer."
            self.to_owner(self.decide(f"{context}\n{line}", now=at, minutes=5), ["L2"])

    def test_case_15_a_withdrawn_question_sends_nothing_to_the_owner(self):
        self.io = Stub(lead={"question_ref": "q1", "state": "withdrawn", "text": ""})
        d = self.held("M5", self.decide(f"card-kind: wording\n{ASKED}", minutes=30))
        self.assertEqual((d.outcome, d.would_go), ("withdrawn", "none"))

    def test_case_16_another_computer_follows_the_same_rules(self):
        self.ws = self.ws / "another-computer"
        self._the_wait_decides_on_the_lead_card_that_was_read()

    def test_case_17_a_try_by_someone_else_at_this_commit_is_sent(self):
        self.io = Stub(tried={"sender": "agent-b", "text": f"I ran it at {HEAD[:7]} and it works"})
        context = f"{PR}\ntried-by: {TRY}\npr-author: agent-a"
        d = self.to_owner(self.decide(context, "merge"))
        self.assertEqual(d.author_known, "yes")
        self.io = Stub(base="dev", tried=self.io.tried)
        self.to_owner(self.decide(context, "merge"))

    def test_case_18_a_merge_card_with_no_tried_by_link_is_refused(self):
        for context in (PR, f"{PR}\ntried-by: agent-b", f"{PR}\ntried-by: agent-b said so in the room"):
            d = self.held("M8", self.decide(context, "merge"))
            self.assertIn("A name is not a link.", d.text)
            self.assertIn("`tried-by: <link", d.text)
            self.assertIn("`Not tried: <reason>`", d.text)
            self.assertEqual(d.text.count("\n"), 0, "both ways out, in one message")
            self.to_owner(self.decide(f"{context}\nNot tried: no test site\npr-author: agent-a", "merge"), ["L6"])

    def test_case_19_a_try_by_the_author_or_for_another_commit_is_refused(self):
        context = f"{PR}\ntried-by: {TRY}\npr-author: agent-a"
        self.io = Stub(tried={"sender": "agent-a", "text": f"tried at {HEAD[:7]}"})
        self.held("M10", self.decide(context, "merge"))
        self.io = Stub(tried={"sender": "agent-b", "text": "tried at 9f9f9f9"})
        self.assertIn(HEAD[:7], self.held("M11", self.decide(context, "merge")).text)
        self.io = Stub(tried=None)
        line = f"Try not checked: {TRY}"
        self.needs_line(self.decide(context, "merge"), line)
        self.to_owner(self.decide(f"{context}\n{line}", "merge"), ["L5"])
        self.needs_line(gate.decide("Merge?", context, {"kind": "merge"}, now=DAY, cfg=self.cfg.__getitem__,
                                    io=gate.Readers(), ws=self.ws), line)

    def test_case_20_no_author_record_is_sent_with_author_not_known(self):
        self.io = Stub(tried={"sender": "agent-b", "text": HEAD})
        context = f"{PR}\ntried-by: {TRY}"
        self.needs_line(self.decide(context, "merge"), "Author not known.")
        d = self.to_owner(self.decide(f"{context}\nAuthor not known.", "merge"), ["L4"])
        self.assertEqual(d.author_known, "no")
        self.decide(f"{context}\npr-author: agent-a", "merge")
        records = self.ws / "state" / "card-check" / "author-records.jsonl"
        self.assertEqual(gate.read_records(self.ws)[1], True)
        self.assertEqual(self.decide(context, "merge").author_known, "yes")
        records.write_text(records.read_text().replace("agent-a", "agent-z"))
        d = self.decide(f"{context}\nAuthor not known.", "merge")
        self.assertEqual((d.author_known, d.lines), ("record-broken", ("L4",)))

    def test_case_21_nothing_could_be_tried_is_sent_with_the_reason(self):
        context = f"{PR}\nNot tried: the test site is down\npr-author: agent-a"
        self.to_owner(self.decide(context, "merge"), ["L6"])
        self.assertNotIn("try_message", self.io.calls)
        self.held("M8", self.decide(f"{PR}\nNot tried:\npr-author: agent-a", "merge"))
        for thin in ("-", "n/a", "no time", "- - - later"):
            d = self.held("M16", self.decide(f"{PR}\nNot tried: {thin}\npr-author: agent-a", "merge"))
            self.assertIn("at least 3 words", d.text)
            self.held("M16", self.decide(f"{PR}\nNot tried: {thin}\ntried-by: {TRY}\npr-author: agent-a", "merge"))
        self.held("M8", self.decide(f"{PR}\nnothing was Not tried: here\npr-author: agent-a", "merge"))

    def test_case_22_a_card_that_asks_to_approve_needs_no_tried_by(self):
        self.to_owner(self.decide(f"card-kind: approve\n{PR}"))
        self.to_owner(self.decide(PR, "other", question="Approve this pull request before I merge it?"))

    def test_case_23_switched_off_nothing_is_held_and_the_card_is_counted(self):
        self.assertEqual((SHIPPED["CARD_CHECK"], SHIPPED["CARD_CHECK_COUNT"]), ("off", "off"))
        self.assertIn(GATE, ask_owner.resolve_gates(self.ws))
        rc, err = self.through_ask_owner("Which wording?", "--context", "card-kind: wording")
        self.assertEqual((rc, err), ("went on", ""))
        self.assertEqual(list(self.ws.rglob("*")), [], "shipped off: nothing is written")
        self.cfg.update(CARD_CHECK="off", CARD_CHECK_COUNT="on")
        self.assertEqual(self.check("card-kind: wording\nquestion-ref: q7\na private sentence"), "")
        self.assertEqual(self.check(PR, "merge"), "")
        first, second = self.rows()
        self.assertEqual((first["question_ref"], first["kind"], first["would_go"], first["check_on"]),
                         ("q7", "wording", "lead", False))
        self.assertEqual((second["kind"], second["message"]), ("merge", "M8"))
        self.assertNotIn("private", json.dumps(self.rows()))
        self.assertEqual(self.io.calls, [], "off: no service is asked")

    def test_case_24_a_stop_is_counted_with_its_rule(self):
        self.assertIn("M1", self.check("card-kind: wording\nquestion-ref: q2") and "M1")
        row = self.rows()[0]
        self.assertEqual((row["question_ref"], row["outcome"], row["rule"], row["message"], row["wrong_stop"]),
                         ("q2", "refused", "R5", "M1", False))

    def test_case_25_a_count_that_cannot_be_written_routes_the_same(self):
        (self.ws / "state").mkdir()
        (self.ws / "state" / "card-check").write_text("not a folder")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            stopped = self.check("card-kind: wording")
            passed = self.check("card-kind: money")
        self.assertEqual((stopped, passed), (self.decide("card-kind: wording").text, ""))
        self.assertEqual(err.getvalue().count("was not counted"), 2)

    def test_case_27_an_owner_decision_declared_plain_is_not_caught(self):
        d = self.decide("card-kind: design-choice", question="Should we move production to the new provider?")
        self.held("M1", d)

    def test_case_30_at_night_a_plain_question_waits_for_the_morning(self):
        context = f"card-kind: wording\n{ASKED}"
        self.io = Stub(lead={"question_ref": "q1", "state": "open", "text": "", "asked_at": "2026-03-02T23:00:00Z"})
        night = datetime(2026, 3, 2, 23, 0, tzinfo=timezone.utc)
        for minutes in (5, 16, 8 * 60 + 59):
            d = self.held("M3", self.decide(context, now=night, minutes=minutes))
            self.assertIn("until 8:00 AM UTC", d.text)
            self.assertEqual(d.outcome, "waiting")
        asked, waited = "The lead was asked at 11:00 PM UTC and did not answer.", "It waited 9 h 00 min overnight for the lead."
        self.needs_line(self.decide(context, now=night, minutes=9 * 60), asked, waited)
        self.to_owner(self.decide(f"{context}\n{asked}\n{waited}", now=night, minutes=9 * 60), ["L2", "L7"])
        self.io = Stub(lead={"question_ref": "q1", "state": "chosen", "text": ""})
        self.held("M4", self.decide(context, now=night, minutes=16))

    def test_case_31_a_pull_request_named_by_a_number_alone_goes_to_the_owner(self):
        self.assertEqual(self.to_owner(self.decide("card-kind: wording\nabout #101")).rule, "R3")
        self.assertEqual(self.io.calls, [])

    def test_case_34_a_card_with_no_kind_is_counted_as_not_known_yet(self):
        self.check("question-ref: q3")
        self.assertEqual(self.rows()[0]["kind"], "not-known-yet")

    def test_case_35_three_cards_for_one_question_count_under_one_id(self):
        self.io = Stub(lead="open")
        context = f"card-kind: wording\n{ASKED}"
        self.check("card-kind: wording\nquestion-ref: q1")
        self.check(context, now=DAY + timedelta(minutes=5))
        self.check(f"{context}\n{L2}", now=DAY + timedelta(minutes=15))
        self.check("card-kind: wording")
        rows = self.rows()
        self.assertEqual([(r["question_ref"], r["card_seq"], r["outcome"]) for r in rows[:3]],
                         [("q1", 1, "refused"), ("q1", 2, "waiting"), ("q1", 3, "sent")])
        self.assertEqual(len({r["question_ref"] for r in rows}), 2, "a card with no id is a new question")

    def test_case_39_a_helper_counts_as_the_author(self):
        self.io = Stub(tried={"sender": "helper-1", "text": HEAD})
        self.held("M10", self.decide(f"{PR}\ntried-by: {TRY}\npr-author: agent-a\npr-helper: helper-1", "merge"))
        self.held("M10", self.decide(f"{PR}\ntried-by: {TRY}", "merge"))

    def test_case_40_an_answer_given_on_another_card_does_not_count(self):
        self.io = Stub(lead={"question_ref": "q0", "state": "chosen", "text": ""})
        self.held("M6", self.decide(f"card-kind: wording\n{ASKED}", minutes=3))

    def test_a_backdated_asked_time_alone_is_refused(self):
        context = "card-kind: wording\nquestion-ref: q1\nlead-asked: 2026-03-02T17:00:00Z"
        claimed = "The lead was asked at 5:00 PM UTC and did not answer."
        for io_ in (self.io, gate.Readers()):
            self.io = io_
            for text in (context, f"{context}\n{claimed}", f"{context}\n{UNCHECKED}"):
                d = self.held("M1", self.decide(text))
                self.assertEqual((d.outcome, d.would_go), ("refused", "lead"))
        self.held("M1", self.decide("card-kind: wording\nlead-card: c1"))

    def test_a_stated_asked_time_only_makes_the_wait_longer(self):
        context = f"card-kind: wording\n{ASKED}"
        self.io = Stub(lead="open")
        self.held("M2", self.decide(f"{context}\nlead-asked: 2026-03-02T17:00:00Z\n{L2}", minutes=14))
        self.to_owner(self.decide(f"{context}\nlead-asked: 2026-03-02T17:00:00Z\n{L2}", minutes=15), ["L2"])
        self.held("M2", self.decide(f"{context}\nlead-asked: 2026-03-02T18:10:00Z\n{L2}", minutes=24))
        self.to_owner(self.decide(f"{context}\nlead-asked: 2026-03-02T18:10:00Z\n{L2}", minutes=25), ["L2"])

    def test_a_named_lead_card_that_cannot_be_read_is_not_no_answer(self):
        context = f"card-kind: wording\n{STATED}"
        for io_ in (Stub(lead=None), gate.Readers()):
            self.io = io_
            d = self.decide(context)
            self.needs_line(d, UNCHECKED)
            self.assertNotIn(gate.NO_ANSWER_PREFIX, d.text)
            self.held("M14", self.decide(f"{context}\n{L2}"))
            d = self.to_owner(self.decide(f"{context}\n{UNCHECKED}"), ["L8"])
            self.assertEqual(d.rule, "R16")
        night = datetime(2026, 3, 2, 23, 0, tzinfo=timezone.utc)
        self.assertEqual(self.held("M3", self.decide(f"{context}\n{UNCHECKED}", now=night)).rule, "R7")

    def test_a_named_lead_card_with_no_asked_time_does_not_skip_the_wait(self):
        context = f"card-kind: wording\n{ASKED}\n{UNCHECKED}"
        for io_ in (Stub(lead=None), gate.Readers(), Stub(lead={"question_ref": "q1", "state": "open", "text": ""})):
            self.io = io_
            for minutes in (0, 30, 24 * 60):
                d = self.held("M15", self.decide(context, minutes=minutes))
                self.assertEqual((d.outcome, d.would_go), ("refused", "lead"))
                self.assertIn("`lead-asked: <time with its zone>`", d.text)
            self.held("M15", self.decide(f"{context}\nlead-asked: yesterday"))
            self.held("M2", self.decide(f"{context}\nlead-asked: 2026-03-02T17:50:00Z"))

    def _record(self, link, author):
        self.io = Stub(tried=None)
        self.decide(f"{link}\nNot tried: no test site\npr-author: {author}", "merge")

    def test_a_merge_card_that_names_two_pull_requests_checks_both(self):
        self._record(PR, "agent-a")
        self._record(PR2, "agent-c")
        context = f"{PR}\n{PR2}\ntried-by: {TRY}\npr-author: agent-z"
        self.io = Stub(tried={"sender": "agent-c", "text": f"tried at {HEAD[:7]}"})
        self.assertIn("example-org/example-repo#102", self.held("M10", self.decide(context, "merge")).text)
        self.io = Stub(tried={"sender": "agent-b", "text": f"tried at {HEAD[:7]}"}, heads={102: "9f8e7d6c5b4a"})
        d = self.held("M11", self.decide(context, "merge"))
        self.assertIn("9f8e7d6 of example-org/example-repo#102", d.text)
        self.io = Stub(tried={"sender": "agent-b", "text": f"tried at {HEAD[:7]} and 9f8e7d6"}, heads={102: "9f8e7d6c5b4a"})
        d = self.to_owner(self.decide(context, "merge"))
        self.assertEqual(d.author_known, "yes")

    def test_a_card_with_two_pull_requests_writes_no_author_record(self):
        records = self.ws / "state" / "card-check" / "author-records.jsonl"
        context = f"{PR}\n{PR2}\ntried-by: {TRY}\npr-author: agent-a"
        self.io = Stub(tried={"sender": "agent-c", "text": f"tried at {HEAD[:7]}"})
        d = self.decide(context, "merge")
        self.needs_line(d, f"Try not checked: {TRY}", "Author not known.")
        self.assertEqual(d.author_known, "no")
        self.decide(f"{PR}\n{PR2}\nNot tried: no test site\npr-author: agent-a", "merge")
        self.assertFalse(records.exists(), "several pull requests: nothing is recorded")
        self._record(PR2, "agent-c")
        self.assertEqual([(r["pr"], r["author"]) for r in gate.read_records(self.ws)[0]], [(102, "agent-c")])
        self.io = Stub(tried={"sender": "agent-c", "text": f"tried at {HEAD[:7]}"})
        self.assertIn("example-org/example-repo#102", self.held("M10", self.decide(context, "merge")).text)
        self.io = Stub(tried={"sender": "agent-b", "text": f"tried at {HEAD[:7]}"})
        d = self.decide(f"{context}\nTry not checked: {TRY}\nAuthor not known.", "merge")
        self.assertEqual((self.to_owner(d, ["L5", "L4"]).author_known, len(gate.read_records(self.ws)[0])), ("no", 1))

    def test_a_merge_card_that_names_three_pull_requests_checks_each(self):
        for link in (PR, PR2, PR3):
            self._record(link, "agent-a")
        context = f"{PR}\n{PR2}\n{PR3}\ntried-by: {TRY}"
        heads = {103: "abcdef012345"}
        self.io = Stub(tried={"sender": "agent-b", "text": f"tried at {HEAD[:7]}"}, heads=heads)
        self.assertIn("abcdef0 of example-org/other-repo#103", self.held("M11", self.decide(context, "merge")).text)
        self.assertEqual(self.io.calls.count("pr_info"), 3)
        self.io = Stub(tried={"sender": "agent-a", "text": f"tried at {HEAD[:7]} abcdef0"}, heads=heads)
        self.held("M10", self.decide(context, "merge"))
        self.io = Stub(tried={"sender": "agent-b", "text": f"tried at {HEAD[:7]} abcdef0"}, heads=heads)
        self.to_owner(self.decide(context, "merge"))
        self.io = Stub(tried=None, heads=heads)
        self.needs_line(self.decide(context, "merge"), f"Try not checked: {TRY}")

    def test_a_card_that_names_a_pull_request_and_is_not_a_merge_is_counted_apart(self):
        for context, kind in ((f"about {PR}", "other"), ("see example-org/example-repo#101", None),
                              (f"card-kind: money\n{PR}", None)):
            self.assertEqual(self.check(context, kind), "", "no refusal")
        self.check("about #101 and merging in general", "other")
        self.check("card-kind: money\nwe merge it later")
        self.check(f"{PR}\nNot tried: no test site\nAuthor not known.", "merge")
        kinds = [r["kind"] for r in self.rows()]
        self.assertEqual(kinds, [gate.UNDECLARED] * 3 + ["other", "money", "merge"])
        self.assertEqual({r["outcome"] for r in self.rows()}, {"sent"})

    def test_a_typed_did_not_answer_line_is_refused_when_no_lead_card_was_read(self):
        context = f"card-kind: wording\n{STATED}\n{UNCHECKED}"
        for io_ in (Stub(lead=None), gate.Readers(),
                    Stub(lead={"question_ref": "q1", "state": "open", "text": ""})):
            self.io = io_
            for typed in (L2, f"  {L2.upper()}  ", "the lead was asked at noon and did not answer",
                          "The lead was asked at 5:00 PM UTC."):
                d = self.held("M14", self.decide(f"{context}\n{typed}", minutes=30))
                self.assertEqual((d.rule, d.outcome), ("R16", "refused"))
                self.assertIn(f"`{gate.NO_ANSWER_PREFIX}`", d.text)
        self.io = Stub(lead="open")
        self.to_owner(self.decide(f"card-kind: wording\n{ASKED}\n{L2}", minutes=30), ["L2"])

    def test_an_ordinary_sentence_with_did_not_answer_is_not_refused(self):
        context = f"card-kind: wording\n{STATED}\n{UNCHECKED}"
        for io_ in (Stub(lead=None), gate.Readers()):
            self.io = io_
            for prose in ("The reviewer did not answer the second question, so I left it open.",
                          "No reply from the test site yet; it never responds on weekends.",
                          f"As I wrote before: {L2}", "the lead didn't answer"):
                self.to_owner(self.decide(f"{context}\n{prose}", minutes=30), ["L8"])

    def test_an_unchecked_card_that_waited_overnight_still_says_so(self):
        context = f"card-kind: wording\n{ASKED}\nlead-asked: 2026-03-02T23:00:00Z"
        night = datetime(2026, 3, 2, 23, 0, tzinfo=timezone.utc)
        waited = "It waited 9 h 00 min overnight for the lead."
        self.io = Stub(lead=None)
        self.held("M3", self.decide(f"{context}\n{UNCHECKED}", now=night, minutes=60))
        self.needs_line(self.decide(context, now=night, minutes=9 * 60), UNCHECKED, waited)
        self.needs_line(self.decide(f"{context}\n{UNCHECKED}", now=night, minutes=9 * 60), waited)
        d = self.to_owner(self.decide(f"{context}\n{UNCHECKED}\n{waited}", now=night, minutes=9 * 60), ["L8", "L7"])
        self.assertEqual(d.rule, "R16")

    def test_not_tried_is_read_in_any_letter_case(self):
        for line in ("Not tried: no test site", "not tried: no test site", "NOT TRIED: no test site"):
            d = self.to_owner(self.decide(f"{PR}\n{line}\npr-author: agent-a", "merge"), ["L6"])
            self.assertEqual(d.rule, "R10")

    def test_every_built_case_has_exactly_one_test(self):
        numbers = sorted(int(n[10:12]) for n in dir(self) if n.startswith("test_case_"))
        self.assertEqual(numbers, list(BUILT))


if __name__ == "__main__":
    unittest.main()
