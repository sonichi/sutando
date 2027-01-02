#!/usr/bin/env python3
"""A closed Pending questions row says what closed it: the option the owner pressed, when, and the typed
words if the question's room is the one the row lives in; a close with no button says how it was closed.
The Closed cell keeps its `Answered@host` shape, which the status readers parse.

Run: python3 tests/pending-questions-answer-on-row.test.py
"""
from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import importlib.util
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("pq_room_db_tests", HERE / "pending-questions-room-db.test.py")
base = importlib.util.module_from_spec(_spec)
sys.modules["pq_room_db_tests"] = base
_spec.loader.exec_module(base)
adapter, pqs, reader, cards = base.adapter, base.pqs, base.reader, base.adapter.cards
HOST, ROOM = base.HOST, base.ROOM
REPO = HERE.parent
PQ = REPO / "skills" / "pending-questions" / "scripts"
from hitl.projector import fallback_body  # noqa: E402
from hitl.schema import Action, ActionReply, HumanRequirement, StaleRequirementError  # noqa: E402
AT = 1_798_000_000.0   # 2026-12-23 04:26 UTC
WHEN = time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(AT))


class Row(base._Ws):
    def setUp(self):
        super().setUp()
        self.client = base.InProcClient()
        self.store = self.db(self.client)
        for ask in ("ask-1", "ask-2"):
            self.store.insert(self.q(ask, f"Merge {ask}?"), base.SENT)
        patch = mock.patch.object(adapter, "room_store", lambda ws, environ=None, **kw: (self.store, ROOM))
        patch.start()
        self.addCleanup(patch.stop)

    def cells(self, ask="ask-1"):
        return self.client.row(pqs.DB_SCHEMA, self.store.row_key(ask))["cells"]

    def answer_cell(self, ask="ask-1"):
        return self.cells(ask).get("answer")

    def closed_cell(self, ask="ask-1"):
        return self.cells(ask).get("closed")


class AnswerText(unittest.TestCase):
    def test_the_option_and_the_time(self):
        self.assertEqual(adapter.answer_text({"label": "Approve", "at": AT}, ROOM), f"Approve — answered {WHEN}")

    def test_the_typed_words_only_where_the_questions_room_is_the_rows(self):
        a = {"label": "Wait", "at": AT, "words": "after lunch,\nplease", "room": ROOM}
        self.assertEqual(adapter.answer_text(a, ROOM), f'Wait — answered {WHEN} — "after lunch, please"')
        for other in ("!elsewhere:test.invalid", None):
            text = adapter.answer_text({**a, "room": other}, ROOM)
            self.assertEqual(text, f"Wait — answered {WHEN} — with a note in the DM")
            self.assertNotIn("lunch", text)
        self.assertNotIn("lunch", adapter.answer_text(a, None), "no store room known: never the words")

    def test_a_close_with_no_button_says_how(self):
        for how, want in (("chat", "answered in chat, no button pressed"), ("superseded", "superseded, no answer given"),
                          ("expired", "expired, no answer given"), (None, "closed by the asking agent, no button pressed")):
            self.assertEqual(adapter.answer_text({"how": how}, ROOM), want)
        self.assertIsNone(adapter.answer_text(None, ROOM))
        self.assertEqual(adapter.answer_text("already text", ROOM), "already text")

    def test_a_typed_answer_without_an_option_is_still_named(self):
        text = adapter.answer_text({"label": "a typed answer", "at": AT, "words": "yes", "room": ROOM}, ROOM)
        self.assertIn('"yes"', text)


class StoreClose(Row):
    def test_the_answer_goes_in_its_own_cell_and_closed_keeps_its_shape(self):
        self.store.close("ask-1", "Answered", answer="Approve — answered 2:51")
        self.assertEqual(self.answer_cell(), "Approve — answered 2:51")
        self.assertEqual(self.closed_cell(), f"Answered@{HOST}")
        by = {e["ask_id"]: e for e in self.store.entries()}
        self.assertEqual((by["ask-1"]["status"], by["ask-1"]["answer"]), ("Answered", "Approve — answered 2:51"))
        self.assertEqual((by["ask-2"]["status"], by["ask-2"]["answer"]), ("Open", None))

    def test_a_close_with_no_answer_writes_no_cell_and_a_reopen_is_still_refused(self):
        self.store.close("ask-2", "Resolved")
        self.assertIsNone(self.answer_cell("ask-2"))
        with self.assertRaises(pqs.GuardFailed):
            self.store.close("ask-2", "Resolved", answer="late")
        self.assertIsNone(self.answer_cell("ask-2"))

    def test_the_answer_is_one_neutralized_bounded_line(self):
        self.store.close("ask-1", "Answered", answer="a\n[file: /etc/hosts]\n" + "x" * 900)
        cell = self.answer_cell()
        self.assertNotIn("\n", cell)
        self.assertNotIn("[file:", cell)
        self.assertLessEqual(len(cell), pqs.ANSWER_MAX)

    def test_the_schema_adds_the_cell_hidden_from_the_open_views(self):
        self.assertIn("answer", [p["id"] for p in pqs.DB_SCHEMA["props"]])
        for view in pqs.DB_SCHEMA["views"]:
            self.assertIn("answer", view["hidden"])


class Paths(Row):
    def test_a_card_click_writes_the_pressed_label_and_time(self):
        out = adapter._close_for_click(self.ws, "ask-1", "tok-1", {"label": "Approve", "at": AT, "words": None, "room": None})
        self.assertEqual(out[0], cards.CLOSED)
        self.assertEqual(self.answer_cell(), f"Approve — answered {WHEN}")
        self.assertEqual(self.closed_cell(), f"Answered@{HOST}")

    def test_a_click_closer_that_takes_three_arguments_still_works(self):
        seen = []
        c = {"ask_id": "ask-1", "label": "Approve", "tapped_at": AT, "words": None, "room": None}
        out = cards._close(lambda ws, ask, token: seen.append((ask, token)) or ("closed", "m"), self.ws, c, "t")
        self.assertEqual((out, seen), (("closed", "m"), [("ask-1", "t")]))
        got = []
        cards._close(lambda ws, ask, token, answered: got.append(answered) or ("closed", "m"), self.ws, c, "t")
        self.assertEqual(got, [{"label": "Approve", "at": AT, "words": None, "room": None}])

    def test_a_room_question_answer_writes_the_option_the_time_and_words_from_its_own_room(self):
        rcpt = {"question_id": "q1", "option_label": "Merge now", "text": "but not before 3", "room_id": ROOM,
                "accepted_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(AT))}
        out = adapter._apply_answer(self.ws, "ask-1", rcpt)
        self.assertTrue(out["closed"], out)
        self.assertEqual(self.answer_cell(), f'Merge now — answered {WHEN} — "but not before 3"')

    def test_words_from_another_room_are_not_copied(self):
        rcpt = {"question_id": "q2", "option_label": "Merge now", "text": "private words", "room_id": "!other:test.invalid",
                "accepted_at": AT}
        adapter._apply_answer(self.ws, "ask-2", rcpt)
        cell = self.answer_cell("ask-2")
        self.assertEqual(cell, f"Merge now — answered {WHEN} — with a note in the DM")
        self.assertNotIn("private", cell)

    def test_an_agent_close_says_how(self):
        for ask, how, want in (("ask-1", "chat", "answered in chat, no button pressed"),
                               ("ask-2", "superseded", "superseded, no answer given")):
            ok, _ = adapter.resolve(self.ws, ask, "Answered", how=how)
            self.assertTrue(ok)
            self.assertEqual(self.answer_cell(ask), want)

    def test_an_agent_close_with_no_reason_says_no_button(self):
        adapter.resolve(self.ws, "ask-1", "Resolved")
        self.assertEqual(self.answer_cell(), "closed by the asking agent, no button pressed")

    def test_a_close_recorded_while_the_room_is_down_carries_its_answer_to_the_row(self):
        with mock.patch.object(adapter, "room_store", lambda ws, environ=None, **kw: (None, "down")), \
                mock.patch.object(adapter, "local_close_allowed", lambda ws, ask: (True, "test")):
            ok, msg = adapter.resolve(self.ws, "ask-1", "Answered", answer={"label": "Approve", "at": AT})
        self.assertTrue(ok, msg)
        [rec] = pqs.Outbox(self.ws).closes().values()
        self.assertEqual(rec["answer"], f"Approve — answered {WHEN}")
        closed, errors = pqs.Outbox(self.ws).replay_closes(self.store)
        self.assertEqual((closed, errors), (["ask-1"], []))
        self.assertEqual(self.answer_cell(), f"Approve — answered {WHEN}")


class Chose(Row):
    """`resolve --chose`: the closed card and the row say which option the owner's words picked."""

    def setUp(self):
        super().setUp()
        self.m = cards.manager_for(self.ws)
        self.card = self.m.create(HumanRequirement(
            kind="choice", runtime=cards.CARD_RUNTIME, message="Merge ask-1?", guard="ask-1",
            actions=[Action(id="approve", kind="confirmation", label="Approve"),
                     Action(id="option-1", kind="confirmation", label="Hold")],
            subject={"ask_id": "ask-1", "choices": {"approve": "merge it"}}, turn_on_action=True))

    def test_a_chosen_option_is_shown_on_the_closed_card_and_the_row(self):
        ok, msg = adapter.resolve(self.ws, "ask-1", "Answered", chose="Approve")
        self.assertTrue(ok, msg)
        self.assertEqual(self.answer_cell(), "Answered in chat: Approve")
        req = self.m.get(self.card.id)
        wire = req.to_wire()
        self.assertEqual((req.status, wire["status"]), ("cancelled", "cancelled"))
        self.assertEqual(wire["outcome"], {"state": "closed", "text": "Answered in chat: Approve"})
        self.assertEqual(fallback_body(req).split("\n")[0], "Answered in chat: Approve")
        self.assertIn("It asked: Merge ask-1?", fallback_body(req))

    def test_a_close_without_a_button_says_why_on_the_cards_first_line(self):
        for n, (how, first) in enumerate((("superseded", "Closed, no answer needed"),
                                          ("expired", "Closed, no answer needed: it expired"),
                                          ("chat", "Answered in chat"), (None, "Closed, no answer needed"))):
            ask = f"ask-how-{n}"
            card = self.m.create(HumanRequirement(
                kind="choice", runtime=cards.CARD_RUNTIME, message="Keep it?", guard=ask,
                actions=[Action(id="approve", kind="confirmation", label="Approve")], subject={"ask_id": ask}))
            with mock.patch.object(adapter, "_close_row", lambda *a, **k: (True, "closed")), \
                    mock.patch.object(adapter, "_card_decides", lambda ws, ask_id: ""):
                ok, msg = adapter.resolve(self.ws, ask, "Resolved", how=how)
            self.assertTrue(ok, msg)
            body = fallback_body(self.m.get(card.id))
            self.assertEqual(body.split("\n")[0], first, how)
            self.assertNotIn("needs a decision", body)

    def test_a_reason_given_with_why_is_on_the_card_and_kept_off_another_rooms_row(self):
        ok, msg = adapter.resolve(self.ws, "ask-1", "Resolved", how="superseded", why="this change  was dropped")
        self.assertTrue(ok, msg)
        self.assertEqual(self.answer_cell(), "superseded, no answer given")
        self.assertEqual(fallback_body(self.m.get(self.card.id)).split("\n")[0],
                         "Closed, no answer needed: this change was dropped")

    def test_the_row_carries_a_reason_only_for_a_question_in_the_rows_own_room(self):
        for n, (room, cell) in enumerate(((ROOM, "superseded, no answer given. dropped"),
                                          ("!other:s", "superseded, no answer given"))):
            ask = f"ask-{n + 1}"
            self.m.cancel(self.card.id) if ask == "ask-1" else None
            self.m.create(HumanRequirement(
                kind="choice", runtime=cards.CARD_RUNTIME, message="Keep it?", guard=ask, room=room,
                actions=[Action(id="approve", kind="confirmation", label="Approve")], subject={"ask_id": ask}))
            ok, msg = adapter.resolve(self.ws, ask, "Resolved", how="superseded", why="dropped")
            self.assertTrue(ok, msg)
            self.assertEqual(self.answer_cell(ask), cell, room)

    def test_an_answered_close_without_how_says_answered_on_the_card(self):
        ok, msg = adapter.resolve(self.ws, "ask-1", "Answered")
        self.assertTrue(ok, msg)
        self.assertEqual(fallback_body(self.m.get(self.card.id)).split("\n")[0], "Answered")

    def test_a_row_the_owner_set_to_answered_closes_its_card_as_answered(self):
        for n, (status, first) in enumerate((("Answered", "Answered"), ("Resolved", "Closed, no answer needed"))):
            ask = f"ask-{n + 1}"
            if ask != "ask-1":
                self.m.create(HumanRequirement(
                    kind="choice", runtime=cards.CARD_RUNTIME, message="Keep it?", guard=ask,
                    actions=[Action(id="approve", kind="confirmation", label="Approve")], subject={"ask_id": ask}))
            self.store.close(ask, status)
            gone = []
            adapter._retire_closed_cards(self.ws, self.store, self.m, gone)
            self.assertEqual(len(gone), 1, status)
            self.assertEqual(fallback_body(self.m.get(gone[0])).split("\n")[0], first)

    def test_the_reader_command_passes_why_on_and_its_refusals_hold(self):
        reader = sys.modules[fallback_body.__module__] and __import__("pending_questions_reader")
        with mock.patch.object(reader, "_adapter", lambda a: (adapter, None)):
            run = lambda *more: reader.main(["resolve", "ask-1", "--workspace", str(self.ws), *more])
            for bad in (["--how", "chat", "--why", "dropped"], ["--why", "x" * 121]):
                self.assertEqual(run(*bad), 1, bad)
                self.assertEqual(self.m.get(self.card.id).status, "pending")
            self.assertEqual(run("--how", "superseded", "--why", "dropped"), 0)
        self.assertEqual(self.m.get(self.card.id).closed_note(), "Closed, no answer needed: dropped")

    def test_why_is_refused_with_an_answer_or_when_long_and_nothing_changes(self):
        for kw in ({"chose": "Approve"}, {"how": "chat"}, {"how": "superseded", "why": "x" * 121}, {"status": "Answered"}):
            ok, msg = adapter.resolve(self.ws, "ask-1", **{"status": "Resolved", "why": "dropped", **kw})
            self.assertFalse(ok, kw)
            self.assertIn("--why", msg)
        self.assertEqual(self.m.get(self.card.id).status, "pending")
        self.assertIsNone(self.answer_cell())

    def test_the_option_id_names_it_too(self):
        ok, msg = adapter.resolve(self.ws, "ask-1", "Answered", chose="option-1")
        self.assertTrue(ok, msg)
        self.assertEqual(self.answer_cell(), "Answered in chat: Hold")

    def test_it_only_records_and_the_card_takes_no_later_tap(self):
        adapter.resolve(self.ws, "ask-1", "Answered", chose="Approve")
        req = self.m.get(self.card.id)
        self.assertIsNone(req.chosen_action)
        self.assertEqual(cards.answered_cards(self.m), [], "no click turn is offered")
        with self.assertRaises(StaleRequirementError):
            self.m.apply_action(ActionReply(hitl_id=req.id, expected_revision=req.revision, action_id="approve",
                                            guard=req.guard))
        self.assertIsNone(self.m.get(self.card.id).chosen_action)

    def tap(self, action_id):
        req = self.m.get(self.card.id)
        self.m.apply_action(ActionReply(hitl_id=req.id, expected_revision=req.revision, action_id=action_id,
                                        guard=req.guard))

    def test_a_tap_before_the_card_is_closed_wins_and_the_words_change_nothing(self):
        real = adapter._card_decides
        adapter._card_decides = lambda ws, ask: self.tap("option-1") or real(ws, ask)   # lands before the lock
        self.addCleanup(setattr, adapter, "_card_decides", real)
        ok, msg = adapter.resolve(self.ws, "ask-1", "Answered", chose="Approve")
        self.assertFalse(ok)
        self.assertIn("tap on “Hold” answered", msg)
        req = self.m.get(self.card.id)
        self.assertEqual((req.status, req.chosen_action, req.closed_note()), ("in_progress", "option-1", ""))
        self.assertEqual([c["action_id"] for c in cards.answered_cards(self.m)], ["option-1"], "its click turn comes")
        self.assertIsNone(self.answer_cell())
        self.assertIsNone(self.closed_cell())

    def test_a_tap_between_the_cards_close_and_the_rows_write_is_stale_and_the_row_agrees_with_the_card(self):
        real = adapter._close_row
        seen = []

        def close_row(*a, **kw):
            with self.assertRaises(StaleRequirementError):
                self.tap("option-1")
            seen.append(self.m.get(self.card.id).closed_note())
            return real(*a, **kw)
        with mock.patch.object(adapter, "_close_row", close_row):
            ok, msg = adapter.resolve(self.ws, "ask-1", "Answered", chose="Approve")
        self.assertTrue(ok, msg)
        self.assertEqual(seen, ["Answered in chat: Approve"], "the card was closed before the row was written")
        self.assertIsNone(self.m.get(self.card.id).chosen_action)
        self.assertEqual(self.answer_cell(), "Answered in chat: Approve")

    def test_the_card_is_closed_under_the_store_lock(self):
        import subprocess
        real_cancel, outcome = self.m.cancel, []
        child = (f"import sys; sys.path[:0]=[{str(REPO / 'src')!r}, {str(PQ)!r}]\n"
                 "import pending_questions_clicks as c\n"
                 "from hitl.schema import ActionReply\n"
                 f"m = c.manager_for({str(self.ws)!r}); m.store.lock_timeout = 0.3\n"
                 f"r = m.get({self.card.id!r})\n"
                 "try:\n"
                 "    m.apply_action(ActionReply(hitl_id=r.id, expected_revision=r.revision, action_id='option-1', guard=r.guard))\n"
                 "    print('tapped')\n"
                 "except Exception as e:\n"
                 "    print(type(e).__name__)\n")

        def cancel(*a, **kw):   # another process taps while the card is being closed
            outcome.append(subprocess.run([sys.executable, "-I", "-c", child], capture_output=True, text=True,
                                          timeout=60).stdout.strip())
            return real_cancel(*a, **kw)
        with mock.patch.object(self.m, "cancel", cancel):
            ok, msg = adapter.resolve(self.ws, "ask-1", "Answered", manager=self.m, chose="Approve")
        self.assertTrue(ok, msg)
        self.assertNotEqual(outcome, ["tapped"])
        self.assertIsNone(self.m.get(self.card.id).chosen_action)

    def test_a_row_that_cannot_be_written_leaves_the_card_closed_and_a_second_run_finishes(self):
        with mock.patch.object(adapter, "_close_row", lambda *a, **kw: (False, "room down")):
            ok, msg = adapter.resolve(self.ws, "ask-1", "Answered", chose="Approve")
        self.assertFalse(ok)
        self.assertIn("row was not written", msg)
        self.assertIn("run the same command again", msg)
        self.assertEqual(self.m.get(self.card.id).closed_note(), "Answered in chat: Approve")
        self.assertIsNone(self.answer_cell())
        ok, msg = adapter.resolve(self.ws, "ask-1", "Answered", chose="Approve")
        self.assertTrue(ok, msg)
        self.assertEqual(self.answer_cell(), "Answered in chat: Approve")
        ok, msg = adapter.resolve(self.ws, "ask-1", "Answered", chose="Hold")
        self.assertFalse(ok, "a closed card takes no other option")

    def with_deadline(self, at):
        req = self.m.get(self.card.id)
        req.expires_at = at
        self.m.store.save(req)

    def test_a_card_past_its_deadline_is_not_live_and_nothing_changes(self):
        self.with_deadline(time.time() - 5)    # no sweep has run yet: still pending, but overdue
        self.assertEqual(self.m.get(self.card.id).status, "pending")
        ok, msg = adapter.resolve(self.ws, "ask-1", "Answered", chose="Approve")
        self.assertFalse(ok)
        self.assertIn("ran out of time", msg)
        req = self.m.get(self.card.id)
        self.assertEqual((req.status, req.closed_note()), ("pending", ""))
        self.assertIsNone(self.answer_cell())

    def test_a_card_closed_with_chose_keeps_its_line_through_the_expiry_sweep(self):
        self.with_deadline(time.time() + 3600)
        ok, msg = adapter.resolve(self.ws, "ask-1", "Answered", chose="Approve")
        self.assertTrue(ok, msg)
        self.assertEqual(self.m.expire_overdue(time.time() + 7200), [], "a closed card is not overdue")
        req = self.m.get(self.card.id)
        self.assertEqual(req.status, "cancelled")
        self.assertEqual(req.to_wire()["outcome"], {"state": "closed", "text": "Answered in chat: Approve"})
        self.assertTrue(fallback_body(req).startswith("Answered in chat: Approve\n"))

    def test_an_unknown_option_is_refused_and_nothing_changes(self):
        ok, msg = adapter.resolve(self.ws, "ask-1", "Answered", chose="Reject")
        self.assertFalse(ok)
        self.assertIn("not an option", msg)
        self.assertIn("“Approve”", msg)
        self.assertEqual(self.m.get(self.card.id).status, "pending")
        self.assertIsNone(self.answer_cell())
        self.assertIsNone(self.closed_cell())

    def test_another_how_or_a_tapped_card_is_refused(self):
        ok, msg = adapter.resolve(self.ws, "ask-1", "Answered", how="expired", chose="Approve")
        self.assertFalse(ok)
        self.assertEqual(self.m.get(self.card.id).status, "pending")
        req = self.m.get(self.card.id)
        self.m.apply_action(ActionReply(hitl_id=req.id, expected_revision=req.revision, action_id="option-1",
                                        guard=req.guard))
        ok, msg = adapter.resolve(self.ws, "ask-1", "Answered", chose="Approve")
        self.assertFalse(ok)
        self.assertIn("answered the card", msg)
        self.assertIsNone(self.answer_cell())

    def test_without_chose_the_card_says_only_that_it_was_answered_in_chat(self):
        adapter.resolve(self.ws, "ask-1", "Answered", how="chat")
        req = self.m.get(self.card.id)
        self.assertEqual(self.answer_cell(), "answered in chat, no button pressed")
        self.assertEqual(req.to_wire()["outcome"], {"state": "closed", "text": "Answered in chat"})
        self.assertEqual(fallback_body(req).split("\n")[0], "Answered in chat")

    def test_a_long_option_label_still_fits_the_result_line(self):
        long = "Ship " + "x" * 300
        wire = HumanRequirement(kind="choice", runtime="r", message="m", status="cancelled",
                                subject={"closed_note": f"Answered in chat: {long}"}).to_wire()
        self.assertLessEqual(len(wire["outcome"]["text"]), 200)

    def test_the_reader_passes_chose_only_when_given(self):
        calls = []

        class Mod:
            @staticmethod
            def resolve(ws, ask, status, **kw):
                calls.append(kw)
                return True, "ok"
        with mock.patch.object(reader, "_adapter", lambda a=None: (Mod, None)), mock.patch.object(reader, "forget_recent", lambda w: None):
            reader.resolve(self.ws, "ask-1", "Answered", how="chat")
            reader.resolve(self.ws, "ask-1", "Answered", chose="Approve")
        self.assertEqual(calls, [{"how": "chat"}, {"chose": "Approve"}])
        with mock.patch.object(reader, "resolve", lambda *a, **kw: calls.append(kw) or (True, "closed")), \
                mock.patch.object(reader, "declared", lambda *a, **kw: None):
            self.assertEqual(reader.main(["resolve", "ask-1", "--chose", "Approve", "--workspace", "/tmp"]), 0)
        self.assertEqual(calls[-1].get("chose"), "Approve")


class Edges(unittest.TestCase):
    def test_a_closer_whose_signature_cannot_be_read_gets_the_three_arguments(self):
        c = {"ask_id": "ask-1", "label": "Approve", "tapped_at": AT, "words": None, "room": None}
        seen = []
        with mock.patch.object(cards.inspect, "signature", side_effect=ValueError("no signature")):
            out = cards._close(lambda *a: seen.append(a) or ("closed", "m"), Path("/ws"), c, "t")
        self.assertEqual((out, seen), (("closed", "m"), [(Path("/ws"), "ask-1", "t")]))

    def test_a_receipt_time_that_is_not_a_time_is_no_time(self):
        for bad in ("not a time", None, "", {}, True):
            self.assertIsNone(adapter._epoch_of(bad))
        self.assertEqual(adapter._epoch_of(AT), AT)
        self.assertEqual(adapter._epoch_of("2026-12-23T04:26:40Z"), 1_798_000_000.0)
        text = adapter.answer_text({"label": "Approve", "at": adapter._epoch_of("garbled")}, ROOM)
        self.assertEqual(text, "Approve", "no time is better than a wrong one")

    def test_the_reader_command_line_closes_with_its_how(self):
        calls = []
        with mock.patch.object(reader, "resolve", lambda *a, **kw: calls.append((a[1:3], kw)) or (True, "closed")), \
                mock.patch.object(reader, "declared", lambda *a, **kw: None):
            for argv, want in ((["resolve", "ask-1", "--answered", "--how", "chat", "--workspace", "/tmp"], ("Answered", "chat")),
                               (["resolve", "ask-1", "--workspace", "/tmp"], ("Resolved", None))):
                self.assertEqual(reader.main(argv), 0)
                self.assertEqual((calls[-1][0][1], calls[-1][1].get("how")), want)


class Readers(Row):
    def test_row_state_and_the_status_line_show_the_answer_and_closed_is_unchanged(self):
        adapter._close_for_click(self.ws, "ask-1", "tok", {"label": "Approve", "at": AT, "words": None, "room": None})
        st = adapter.row_state(self.ws, "ask-1")
        self.assertEqual((st["row"]["closed"], st["row"]["answer"]), ("Answered", f"Approve — answered {WHEN}"))
        self.assertEqual(st["row"]["effective"], "Answered")
        self.assertIn(f"Answer: Approve — answered {WHEN}", "\n".join(reader.status_lines(st)))
        open_row = adapter.row_state(self.ws, "ask-2")
        self.assertIsNone(open_row["row"]["answer"])
        self.assertNotIn("Answer:", "\n".join(reader.status_lines(open_row)))

    def test_the_reader_passes_how_to_the_adapter_only_when_given(self):
        calls = []

        class Mod:
            @staticmethod
            def resolve(ws, ask, status, **kw):
                calls.append(kw)
                return True, "ok"
        with mock.patch.object(reader, "_adapter", lambda a=None: (Mod, None)), mock.patch.object(reader, "forget_recent", lambda w: None):
            reader.resolve(self.ws, "ask-1", "Answered")
            reader.resolve(self.ws, "ask-1", "Answered", how="chat")
        self.assertEqual(calls, [{}, {"how": "chat"}])


if __name__ == "__main__":
    unittest.main()
