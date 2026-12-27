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
