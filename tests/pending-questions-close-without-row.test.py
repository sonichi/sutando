#!/usr/bin/env python3
"""A local close whose row the room never shows is put aside after a number of tries, and a file no record can be
read from is named once, not on every run. No real room."""
import contextlib
import importlib
import importlib.util
import io
import json
import os
import threading
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("rdb", REPO / "tests" / "pending-questions-room-db.test.py")
rdb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rdb)
pqs, HOST, SENT = rdb.pqs, rdb.HOST, rdb.SENT
pqo = importlib.import_module("pending_questions_outbox")


class CloseWithoutRow(rdb._Ws):
    def setUp(self):
        super().setUp()
        self.room = rdb.fake_client.FakeDoc()
        self.ob = pqs.Outbox(self.ws)

    def store(self, **kw):
        return self.db(rdb.InProcClient(self.room, **kw))

    def run_once(self, store=None):
        """(what the pass did, what it said on stderr); each run is a new process in real life, so a new store."""
        with contextlib.redirect_stderr(io.StringIO()) as err:
            return pqs.reconcile_pending(store or self.store(), self.ws, HOST), err.getvalue()

    def an_hour_a_run(self):
        patch = mock.patch.object(pqo, "NO_ROW_EVERY_SEC", 0)
        patch.start()
        self.addCleanup(patch.stop)

    def test_it_is_dropped_after_so_many_tries_with_one_line(self):
        self.an_hour_a_run()
        self.store().insert(self.q("ask-1"), SENT)
        for ask_id in ("ask-", "ask", "ask-1"):
            self.ob.close(ask_id, "Answered" if ask_id == "ask-" else "Resolved")
        said = [self.run_once()[1] for _ in range(pqo.NO_ROW_TRIES + 2)]
        self.assertEqual(sorted(self.ob.closes()), [])
        lines = "".join(said).splitlines()
        self.assertEqual(lines, [
            "pending-questions: dropped the close of ask- (Answered): the room showed no row of this host "
            "for it; kept as closed/dropped/ask-.json",
            "pending-questions: dropped the close of ask (Resolved): the room showed no row of this host "
            "for it; kept as closed/dropped/ask.json"])
        self.assertEqual([n for n, text in enumerate(said, 1) if text], [pqo.NO_ROW_TRIES])
        self.assertEqual(self.store().status_of("ask-1"), "Resolved", "the one that has a row is applied")
        self.assertEqual(self.run_once()[0]["errors"], [])

    def test_quick_runs_count_once_an_hour(self):
        self.store().insert(self.q("ask-1"), SENT)
        self.ob.close("ask-gone", "Resolved")
        for _ in range(pqo.NO_ROW_TRIES + 2):
            self.run_once()
        self.assertEqual(self.ob.closes()["ask-gone"]["no_row"], 1)

    def answer_while_counting(self, ask_id):
        """One run, during whose count the owner's answer is saved by somebody else: once the record was read."""
        real, saved = pqo._iso, []

        def iso(now=None):
            if not saved and threading.current_thread() is threading.main_thread():
                saved.append(threading.Thread(target=pqs.Outbox(self.ws).close, args=(ask_id, "Answered"),
                                              kwargs={"answer": "Yes, on Friday"}))
                saved[0].start()
                saved[0].join(0.5)
            return real(now)
        with mock.patch.object(pqo, "_iso", iso):
            self.run_once()
        self.assertTrue(saved, "the answer came while the close was counted")
        saved[0].join(20)

    def test_an_answer_saved_while_an_old_close_is_counted_stays(self):
        self.an_hour_a_run()
        self.store().insert(self.q("ask-1"), SENT)
        for name, runs in (("ask-first", 0), ("ask-last", pqo.NO_ROW_TRIES - 1)):
            with self.subTest(name):
                self.ob.close(name, "Resolved")
                for _ in range(runs):
                    self.run_once()
                self.answer_while_counting(name)
                kept = self.ob.closes().get(name) or {}
                self.assertEqual((kept.get("status"), kept.get("answer")), ("Answered", "Yes, on Friday"))

    def before_the_count(self, change):
        """One run in which `change` happens after the closes were tried and before any is counted."""
        store = self.store()
        with mock.patch.object(store, "saw_own_rows", lambda: change() or True):
            return self.run_once(store)

    def test_only_the_close_that_was_tried_is_counted(self):
        self.store().insert(self.q("ask-1"), SENT)
        self.ob.close("ask-gone", "Resolved")
        self.before_the_count(lambda: self.ob.close("ask-gone", "Answered", answer="Yes") and None)
        self.assertNotIn("no_row", self.ob.closes()["ask-gone"])

    def test_a_close_another_pass_has_just_removed_is_skipped(self):
        self.store().insert(self.q("ask-1"), SENT)
        for ask_id in ("ask-gone", "ask-here"):
            self.ob.close(ask_id, "Resolved")
        self.before_the_count(lambda: self.ob.delete_close("ask-gone"))
        self.assertEqual({i: r.get("no_row") for i, r in self.ob.closes().items()}, {"ask-here": 1})

    def test_a_dropped_close_is_put_aside_with_its_answer(self):
        """A second one of the same question doesn't take the place of the first."""
        self.an_hour_a_run()
        self.store().insert(self.q("ask-1"), SENT)
        for answer in ("Yes", "No"):
            self.ob.close("ask-gone", "Answered", answer=answer)
            for _ in range(pqo.NO_ROW_TRIES):
                self.run_once()
        self.assertEqual(self.ob.closes(), {})
        aside = sorted((self.ob.closed_dir / "dropped").iterdir())
        self.assertEqual(sorted(json.loads(p.read_text())["answer"] for p in aside), ["No", "Yes"])

    def test_a_close_that_cannot_be_counted_is_an_error_and_the_run_goes_on(self):
        self.store().insert(self.q("ask-1"), SENT)
        self.ob.close("ask-gone", "Resolved")
        with mock.patch.object(pqo._Records, "write", side_effect=OSError("disk full")):
            did, _said = self.run_once()
        self.assertIn("close ask-gone: not counted: OSError: disk full", did["errors"])

    def test_a_row_that_shows_up_late_still_takes_its_close(self):
        self.an_hour_a_run()
        self.store().insert(self.q("ask-1"), SENT)
        self.ob.close("ask-late", "Answered", answer="Yes")
        for _ in range(pqo.NO_ROW_TRIES - 1):
            self.run_once()
        self.store().insert(self.q("ask-late"), SENT)
        self.assertEqual(self.run_once()[0]["closed"], ["ask-late"])
        self.assertEqual(self.store().status_of("ask-late"), "Answered")

    def test_a_view_that_proves_nothing_is_not_counted(self):
        """No row of this host at all, a room that can't be reached, and a question still held here."""
        self.an_hour_a_run()
        self.ob.close("ask-gone", "Resolved")
        for _ in range(pqo.NO_ROW_TRIES + 1):
            self.run_once()
        self.db(rdb.InProcClient(self.room), host="other-host").insert(self.q("ask-theirs"), SENT)
        self.run_once()
        self.store().insert(self.q("ask-1"), SENT)
        for _ in range(pqo.NO_ROW_TRIES + 1):
            self.run_once(self.store(fail="down"))
        self.assertNotIn("no_row", self.ob.closes()["ask-gone"])
        self.ob.save(self.q("ask-held"), SENT)
        self.ob.close("ask-held", "Resolved")
        for _ in range(pqo.NO_ROW_TRIES + 1):
            self.run_once(self.store(fail_ops=("add_row",)))
        self.assertEqual(sorted(self.ob.closes()), ["ask-held"])
        self.assertNotIn("no_row", self.ob.closes()["ask-held"])

    def while_confirming(self, do):
        """A store that has closed the rows; `do` runs once they are read back, before their records go."""
        store = self.store()
        real = store.fresh_rows
        store.fresh_rows = lambda: (real(), do())[0]
        return store

    def dropped(self):
        return [json.loads(p.read_text())["answer"] for p in sorted((self.ob.closed_dir / "dropped").glob("*"))]

    def test_an_answer_saved_while_an_older_close_is_applied_is_kept(self):
        self.store().insert(self.q("ask-1"), SENT)
        self.ob.close("ask-1", "Resolved")
        did, said = self.run_once(self.while_confirming(
            lambda: pqs.Outbox(self.ws).close("ask-1", "Answered", answer="Yes, on Friday")))
        self.assertEqual((did["closed"], did["errors"], said), (["ask-1"], [], ""))
        self.assertEqual(self.ob.closes()["ask-1"]["answer"], "Yes, on Friday")
        did, said = self.run_once()
        self.assertEqual((did["closed"], did["errors"], self.ob.closes(), self.dropped()),
                         (["ask-1"], [], {}, ["Yes, on Friday"]))
        self.assertEqual(said, "pending-questions: the row of ask-1 was closed without the answer saved here; "
                               "kept as closed/dropped/ask-1.json\n")
        self.assertEqual(self.store().status_of("ask-1"), "Resolved", "the closed row stays as it is")
        self.assertEqual(self.run_once()[1], "")

    def test_an_answer_saved_while_the_older_record_is_removed_is_kept(self):
        self.store().insert(self.q("ask-1"), SENT)
        self.ob.close("ask-1", "Resolved")
        real, saved = pqo.Outbox.delete_close, []

        def delete_close(ob, ask_id):
            saved.append(threading.Thread(target=pqs.Outbox(self.ws).close, args=(ask_id, "Answered"),
                                          kwargs={"answer": "Yes, on Friday"}))
            saved[0].start()
            saved[0].join(0.5)
            real(ob, ask_id)
        with mock.patch.object(pqo.Outbox, "delete_close", delete_close):
            self.run_once()
        saved[0].join(20)
        self.assertEqual(self.ob.closes()["ask-1"]["answer"], "Yes, on Friday")

    def test_a_close_whose_answer_the_row_shows_or_that_has_none_goes(self):
        """The first run closed the row and could not remove the record; the second finds it closed."""
        for ask_id, status, answer in (("ask-1", "Answered", "Yes,\n on  Friday"), ("ask-2", "Answered", ""),
                                       ("ask-3", "Resolved", "superseded, no answer given")):
            self.store().insert(self.q(ask_id), SENT)
            self.store().close(ask_id, "Answered", answer=answer if ask_id == "ask-1" else "No")
            self.ob.close(ask_id, status, answer=answer)
        did, said = self.run_once()
        self.assertEqual((sorted(did["closed"]), did["errors"], said), (["ask-1", "ask-2", "ask-3"], [], ""))
        self.assertEqual((self.ob.closes(), self.dropped()), ({}, []))

    def test_the_answer_on_another_computers_row_does_not_count(self):
        self.store().insert(self.q("ask-1"), SENT)
        self.store().close("ask-1", "Resolved")
        other = self.db(rdb.InProcClient(self.room), host="other-host")
        other.insert(self.q("ask-1"), SENT)
        other.close("ask-1", "Answered", answer="Yes")
        self.ob.close("ask-1", "Answered", answer="Yes")
        self.run_once()
        self.assertEqual((self.ob.closes(), self.dropped()), ({}, ["Yes"]))

    def test_a_record_removed_meanwhile_is_no_error(self):
        self.store().insert(self.q("ask-1"), SENT)
        self.ob.close("ask-1", "Resolved")
        did, _said = self.run_once(self.while_confirming(lambda: self.ob.delete_close("ask-1")))
        self.assertEqual((did["closed"], did["errors"]), (["ask-1"], []))

    def test_an_unreadable_file_is_named_once_and_again_when_it_changed(self):
        self.ob.closed_dir.mkdir(parents=True)
        held, closed = self.ob.dir / "ask-bad.json", self.ob.closed_dir / "ask-shut.json"
        for path in (held, closed):
            path.write_text("not json")
        self.assertEqual(sorted(line.split()[1] for line in self.run_once()[1].splitlines()),
                         ["ask-bad.json", "ask-shut.json"])
        self.assertEqual(self.run_once()[1], "")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            pqs.outbox_items(self.ws)
        self.assertEqual(err.getvalue(), "", "a reader doesn't say it again either")
        held.write_text("still not json")
        os.utime(held, ns=(1, 1))
        self.assertEqual([line.split()[1] for line in self.run_once()[1].splitlines()], ["ask-bad.json"])
        self.assertTrue(held.exists() and closed.exists(), "never deleted")

    def test_a_count_that_is_no_number_starts_again(self):
        self.store().insert(self.q("ask-1"), SENT)
        path = self.ob.close("ask-gone", "Resolved")
        path.write_text(path.read_text().replace('"note"', '"no_row": "x", "note"'))
        self.run_once()
        self.assertEqual(self.ob.closes()["ask-gone"]["no_row"], 1)
        self.assertIsNone(self.ob.close_has_no_row({"ask_id": "ask-never-closed"}), "nothing to count")

    def test_a_file_that_vanishes_while_it_is_read_is_named_once(self):
        """It was listed, and another process put it away before it was read."""
        self.ob.closed_dir.mkdir(parents=True)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            for _ in range(2):
                self.assertIsNone(self.ob._held.read_file(self.ob.dir / "ask-gone.json"))
                self.ob.said_skipped()
        self.assertEqual([line.split()[1] for line in err.getvalue().splitlines()], ["ask-gone.json"])

    def test_a_note_that_cannot_be_kept_is_an_error_and_the_file_is_named_again(self):
        self.ob.closed_dir.mkdir(parents=True)
        (self.ob.dir / "ask-bad.json").write_text("not json")
        with mock.patch.object(pqo, "write_text_whole", side_effect=OSError("disk full")):
            did, said = self.run_once()
        self.assertEqual(did["errors"], ["unreadable files: OSError: disk full"])
        for text in (said, self.run_once()[1]):
            self.assertIn("ask-bad.json", text)
        self.assertEqual(self.run_once()[1], "")


if __name__ == "__main__":
    unittest.main()
