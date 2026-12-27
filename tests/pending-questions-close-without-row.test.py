#!/usr/bin/env python3
"""A local close whose row the room never shows is given up after a number of tries, and a file no record can be
read from is named once, not on every run. No real room."""
import contextlib
import importlib
import importlib.util
import io
import os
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
            "pending-questions: dropped the close of ask- (Answered): the room never showed a row for it",
            "pending-questions: dropped the close of ask (Resolved): the room never showed a row for it"])
        self.assertEqual([n for n, text in enumerate(said, 1) if text], [pqo.NO_ROW_TRIES])
        self.assertEqual(self.store().status_of("ask-1"), "Resolved", "the one that has a row is applied")
        self.assertEqual(self.run_once()[0]["errors"], [])

    def test_quick_runs_count_once_an_hour(self):
        self.store().insert(self.q("ask-1"), SENT)
        self.ob.close("ask-gone", "Resolved")
        for _ in range(pqo.NO_ROW_TRIES + 2):
            self.run_once()
        self.assertEqual(self.ob.closes()["ask-gone"]["no_row"], 1)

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
        self.assertFalse(self.ob.close_has_no_row("ask-never-closed"), "nothing to count")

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
