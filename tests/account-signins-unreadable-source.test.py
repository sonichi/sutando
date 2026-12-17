#!/usr/bin/env python3
"""`import-desktop` tells a source that is not there from one it could not use (desktop_source.py).

The caller treats an answer with nothing retryable in `left` as "this folder is done". A folder that could
not be listed, a file or index that could not be read, and one that was not what the desktop app writes all
answered like an empty folder, so the accounts in them were never imported.

- A source that is not there: nothing to import, nothing left.
- One that is there and cannot be listed or read: left, `retry: true`, `reason: "unreadable"`.
- One that is not JSON, or JSON of another shape: left, `retry: true`, `reason: "malformed"`.
- The readable copies of the same run are still imported, and a repaired source is imported on the next run.
- An unreadable source is not counted as a removed account, and a removed account is still not re-added.
- The answer names the source by its file name: no path, no content, no token, on stdout or stderr.
- Only a regular file is opened: a folder, pipe, socket or device under a source's name is malformed, unread,
  so a pipe cannot hold the import up; a link is followed, and one whose target is missing is unreadable.
- The card tries a folder with a malformed source again only once something in the folder has changed, and one
  with an unreadable source also after a minute, whatever has changed; a repair made while the import ran, or
  too soon after a write to tell, is never recorded as the broken state.
- The same for a Codex core's files and a Claude core's index.

The Keychain is the account-card suite's fake `security`; the profile endpoint is a stand-in. No network.

Run: python3 tests/account-signins-unreadable-source.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import contextlib
import importlib.util
import io
import json
import os
import signal
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("one_store_suite", ROOT / "tests" / "account-signins-one-store.test.py")
one = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(one)
suite, cs, xs = one.suite, one.cs, one.xs

ACCT_A, ACCT_B, oauth = one.ACCT_A, one.ACCT_B, one.oauth
UNREADABLE = "it could not be read"
MALFORMED = "it is not what the desktop app keeps there"
CLEAN = {"ok": True, "imported": [], "duplicates": 0, "left": [], "retired": 0, "forgotten": 0}
ROOT_USER = hasattr(os, "geteuid") and os.geteuid() == 0


def left(field, name, reason):
    return {field: name, "why": UNREADABLE if reason == "unreadable" else MALFORMED, "retry": True, "reason": reason}


@contextlib.contextmanager
def within(seconds=10):
    """Fail, not hang, when the body blocks (a read of a pipe nobody writes to)."""
    def late(*_):
        raise AssertionError("the import blocked on a source it should not have opened")
    before = signal.signal(signal.SIGALRM, late)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, before)


PIPES = hasattr(os, "mkfifo") and hasattr(signal, "SIGALRM")


class Said:
    """One CLI run: its exit code, its JSON, and every character it wrote to stdout and stderr."""

    def __init__(self, module, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.rc = module.main(argv)
        self.text = out.getvalue() + err.getvalue()
        self.json = json.loads(out.getvalue())


class Sources(one.Keychain):
    def setUp(self):
        super().setUp()
        self.t = time.time() + 10          # the card's clock: past the moment a fresh file's snapshot is kept
        self.now = lambda: self.t

    def locked(self, path):
        """`path` with no permissions, restored at the end so the folder can be removed."""
        mode = path.stat().st_mode
        path.chmod(0)
        self.addCleanup(path.chmod, mode)

    def names_nothing_private(self, said, *secrets):
        for s in (*secrets, "tok-SECRET-", str(self.app), str(self.ws), str(Path.home())):
            self.assertNotIn(s, said.text)


class Codex(Sources):
    def setUp(self):
        super().setUp()
        self.store = self.app / "accounts" / "codex"
        self.store.mkdir(parents=True)
        self.ka, self.kb, self.kc = (xs.identity(t)[0] for t in (suite.A, suite.B, suite.C))
        self.argv = ["--workspace", str(self.ws), "import-desktop", str(self.store)]

    def copy(self, key, text, store=None):
        path = (store or self.store) / f"{key}.json"
        path.write_text(json.dumps({"label": "x", "auth": text}))
        return path

    def run_import(self, *more):
        return Said(xs, self.argv + list(more))

    def test_a_folder_that_is_not_there_has_nothing_to_import(self):
        said = Said(xs, ["--workspace", str(self.ws), "import-desktop", str(self.app / "none")])
        self.assertEqual((said.rc, said.json), (0, CLEAN))
        self.assertEqual(self.run_import().json, CLEAN, "an empty folder too")

    @unittest.skipIf(ROOT_USER, "root reads through permissions")
    def test_a_folder_that_cannot_be_listed_is_left_and_the_other_folder_is_imported(self):
        other = self.app / "accounts" / "codex-external" / "abc"
        other.mkdir(parents=True)
        self.copy(self.ka, suite.A)
        self.copy(self.kb, suite.B, other)
        self.locked(self.store)
        said = self.run_import(str(other))
        self.assertEqual((said.rc, said.json), (0, dict(CLEAN, imported=["bob@work.io"],
                                                        left=[left("file", "codex", "unreadable")])))
        self.names_nothing_private(said)

    def test_a_file_where_the_folder_should_be_is_left(self):
        self.store.rmdir()
        self.store.write_text("not a folder")
        self.assertEqual(self.run_import().json, dict(CLEAN, left=[left("file", "codex", "malformed")]))

    @unittest.skipIf(ROOT_USER, "root reads through permissions")
    def test_a_file_that_cannot_be_read_is_left_and_the_others_are_imported(self):
        self.locked(self.copy(self.ka, suite.A))
        self.copy(self.kb, suite.B)
        said = self.run_import("--retire")
        self.assertEqual((said.rc, said.json), (0, dict(CLEAN, imported=["bob@work.io"], retired=1,
                                                        left=[left("file", f"{self.ka}.json", "unreadable")])))
        self.assertTrue((self.store / f"{self.ka}.json").exists(), "the file it could not read stays")
        self.assertEqual([s["key"] for s in xs.saved(self.ws)], [self.kb])
        self.names_nothing_private(said)

    def test_a_file_that_is_not_json_is_left_as_malformed_and_the_others_are_imported(self):
        bad = self.store / f"{self.ka}.json"
        bad.write_text(json.dumps({"label": "x", "auth": suite.A})[:-9])     # cut short: a token, no closing
        self.copy(self.kb, suite.B)
        said = self.run_import("--retire")
        self.assertEqual((said.rc, said.json), (0, dict(CLEAN, imported=["bob@work.io"], retired=1,
                                                        left=[left("file", bad.name, "malformed")])))
        self.assertTrue(bad.exists(), "the file it could not take stays")
        self.names_nothing_private(said, suite.SECRET_A)

    def test_json_of_another_shape_is_left_as_malformed(self):
        shapes = ({"label": "x"}, {"auth": suite.A}, {"label": 1, "auth": suite.A}, {"label": "x", "auth": {"t": 1}},
                  [suite.A], suite.A, None)
        for shape in shapes:
            with self.subTest(shape=type(shape).__name__ if not isinstance(shape, dict) else sorted(shape)):
                (self.store / f"{self.ka}.json").write_text(json.dumps(shape))
                said = self.run_import()
                self.assertEqual(said.json, dict(CLEAN, left=[left("file", f"{self.ka}.json", "malformed")]))
                self.names_nothing_private(said, suite.SECRET_A)
        (self.store / f"{self.ka}.json").write_bytes(b"\xff\xfe\x00not text")
        self.assertEqual(self.run_import().json["left"], [left("file", f"{self.ka}.json", "malformed")])
        (self.store / f"{self.ka}.json").unlink()
        (self.store / f"{self.ka}.json").mkdir()
        self.assertEqual(self.run_import().json["left"], [left("file", f"{self.ka}.json", "malformed")])

    def test_a_removed_account_is_counted_and_an_unusable_file_is_still_reported(self):
        self.copy(self.ka, suite.A)
        self.assertEqual(self.run_import().json["imported"], ["alice@example.com"])
        self.assertTrue(xs.forget(self.ws, self.ka)[0])
        (self.store / f"{self.kb}.json").write_text("{")
        self.copy(self.kc, suite.C)
        said = self.run_import()
        self.assertEqual(said.json, dict(CLEAN, imported=["carol@example.org"], forgotten=1,
                                         left=[left("file", f"{self.kb}.json", "malformed")]))
        self.assertEqual([s["key"] for s in xs.saved(self.ws)], [self.kc], "the removed account stays removed")

    def test_a_repaired_file_is_imported_on_the_next_run(self):
        (self.store / f"{self.ka}.json").write_text("{")
        self.assertEqual(self.run_import().json["left"], [left("file", f"{self.ka}.json", "malformed")])
        self.copy(self.ka, suite.A)
        self.assertEqual(self.run_import().json, dict(CLEAN, imported=["alice@example.com"]))
        self.assertEqual(self.run_import().json, dict(CLEAN, duplicates=1))

    def test_the_card_does_not_mark_a_folder_done_while_a_file_in_it_cannot_be_used(self):
        acc = suite.acc
        mark = self.ws / "state" / "codex-signins-imported.json"
        (self.store / f"{self.ka}.json").write_text("{")
        self.copy(self.kb, suite.B)
        runs = []

        def importer(todo):
            runs.append(todo)
            return xs.import_desktop(self.ws, todo)
        for _ in range(3):                                              # each card
            acc._import_once(self.ws, mark.name, [self.store], importer, now=self.now)
        self.t += 86400
        acc._import_once(self.ws, mark.name, [self.store], importer, now=self.now)
        self.assertEqual(json.loads(mark.read_text())["stores"], [], "not done")
        self.assertEqual(len(runs), 1, "not run again while the file it could not use is as it was")
        self.assertNotIn(self.ka, mark.read_text(), "the record names no file")
        self.assertEqual([s["key"] for s in xs.saved(self.ws)], [self.kb])
        self.assertNotIn("tok-SECRET-", mark.read_text())
        self.copy(self.ka, suite.A)                                     # repaired
        for _ in range(2):
            acc._import_once(self.ws, mark.name, [self.store], importer, now=self.now)
        self.assertEqual(len(runs), 2)
        self.assertEqual(json.loads(mark.read_text()), {"stores": [str(self.store)], "left": 0})
        self.assertEqual(sorted(s["key"] for s in xs.saved(self.ws)), sorted([self.ka, self.kb]))

    def test_the_card_tries_again_when_another_copy_arrives_and_keeps_a_passing_error_unrecorded(self):
        acc = suite.acc
        mark = self.ws / "state" / "codex-signins-imported.json"
        other = self.app / "accounts" / "codex-external" / "abc"
        other.mkdir(parents=True)
        (other / f"{self.ka}.json").write_text("{")
        runs = []

        def importer(todo):
            runs.append(todo)
            return xs.import_desktop(self.ws, todo)
        acc._import_once(self.ws, mark.name, [self.store, other], importer, now=self.now)
        acc._import_once(self.ws, mark.name, [self.store, other], importer, now=self.now)
        self.assertEqual(len(runs), 1)
        self.copy(self.kb, suite.B)                                     # a new copy beside the unusable one
        acc._import_once(self.ws, mark.name, [self.store, other], importer, now=self.now)
        self.assertEqual((runs[-1], [s["key"] for s in xs.saved(self.ws)]), ([self.store], [self.kb]))
        record = json.loads(mark.read_text())
        self.assertEqual((record["stores"], sorted(record["waiting"])), ([str(self.store)], [str(other)]))
        mark.write_text(json.dumps(dict(record, waiting=[])))            # a record of another shape waits for nothing
        passing = {"left": [{"file": "x.json", "why": "the Keychain refused it", "retry": True},
                            {"file": "y.json", "why": MALFORMED, "retry": True, "reason": "malformed"}]}
        acc._import_once(self.ws, mark.name, [self.store, other], lambda todo: passing, now=self.now)
        self.assertEqual(json.loads(mark.read_text())["waiting"], [], "a passing error writes nothing")

    def card(self, mark, runs, after=0):
        """One card `after` seconds on: the count of imports run so far."""
        self.t += after
        suite.acc._import_once(self.ws, mark.name, [self.store],
                               lambda todo: runs.append(todo) or xs.import_desktop(self.ws, todo), now=self.now)
        return len(runs)

    def test_a_file_that_becomes_readable_with_nothing_changed_is_imported_after_the_wait_not_before(self):
        wait, src = suite.acc.UNREADABLE_RETRY_S, xs.desktop_source
        mark = self.ws / "state" / "codex-signins-imported.json"
        bad = self.copy(self.ka, suite.A)
        real_open, busy, runs = os.open, [True], []

        def opener(path, *a, **kw):
            if busy[0] and Path(path) == bad:
                raise PermissionError(13, "busy")
            return real_open(path, *a, **kw)
        with mock.patch.object(src.os, "open", side_effect=opener):
            self.assertEqual(self.card(mark, runs), 1)
            self.assertEqual(self.card(mark, runs, wait - 1), 1, "not before the wait is over")
            self.assertEqual(self.card(mark, runs, 1), 2, "tried again though nothing about the file changed")
            busy[0] = False                                            # readable now; no metadata changed
            self.assertEqual(self.card(mark, runs, wait - 1), 2)
            self.assertEqual(xs.saved(self.ws), [])
            self.assertEqual(self.card(mark, runs, 1), 3)
        self.assertEqual([s["key"] for s in xs.saved(self.ws)], [self.ka])
        self.assertEqual(json.loads(mark.read_text()), {"stores": [str(self.store)], "left": 0})

    def test_a_clock_set_back_or_a_record_out_of_shape_never_holds_a_folder_back(self):
        mark = self.ws / "state" / "codex-signins-imported.json"
        (self.store / f"{self.ka}.json").write_text("{")
        runs = []
        self.assertEqual((self.card(mark, runs), self.card(mark, runs)), (1, 1))
        held = json.loads(mark.read_text())["waiting"][str(self.store)]
        self.assertEqual(sorted(held), ["at", "sig"])
        shapes = ("x", {"sig": held["sig"]}, {"at": self.t}, {"sig": held["sig"], "at": self.t, "again": "soon"},
                  {"sig": held["sig"], "at": self.t + 500, "again": self.t + 560})   # written by a clock since set back
        for n, shape in enumerate(shapes, 2):
            with self.subTest(shape=shape):
                mark.write_text(json.dumps({"stores": [], "waiting": {str(self.store): shape}}))
                self.assertEqual(self.card(mark, runs), n)

    def test_a_repair_made_while_the_import_ran_is_not_recorded_as_the_broken_file(self):
        acc = suite.acc
        mark = self.ws / "state" / "codex-signins-imported.json"
        (self.store / f"{self.ka}.json").write_text("{")
        runs = []

        def importer(todo):
            runs.append(todo)
            got = xs.import_desktop(self.ws, todo)
            if len(runs) == 1:
                self.copy(self.ka, suite.A)                             # repaired after the read, before the snapshot
            return got
        acc._import_once(self.ws, mark.name, [self.store], importer, now=self.now)
        self.assertEqual(xs.saved(self.ws), [])
        self.assertNotIn("waiting", json.loads(mark.read_text()))
        acc._import_once(self.ws, mark.name, [self.store], importer, now=self.now)
        self.assertEqual(([s["key"] for s in xs.saved(self.ws)], len(runs)), ([self.ka], 2), "imported on the next card")

    def test_a_snapshot_taken_too_soon_after_a_write_is_not_kept(self):
        mark = self.ws / "state" / "codex-signins-imported.json"
        (self.store / f"{self.ka}.json").write_text("{")
        self.t, runs = time.time(), []                                  # the card's clock is the file's: just written
        self.assertEqual((self.card(mark, runs), self.card(mark, runs)), (1, 2),
                         "a repair in the same clock tick could not be told apart, so it is tried again")

    @unittest.skipIf(ROOT_USER, "root reads through permissions")
    def test_a_folder_that_cannot_be_listed_is_tried_again_after_the_wait(self):
        wait = suite.acc.UNREADABLE_RETRY_S
        mark = self.ws / "state" / "codex-signins-imported.json"
        self.copy(self.ka, suite.A)
        mode = self.store.stat().st_mode
        self.store.chmod(0)
        self.addCleanup(self.store.chmod, mode)
        runs = []
        self.assertEqual((self.card(mark, runs), self.card(mark, runs, 1), self.card(mark, runs, wait)), (1, 1, 2))
        mark.write_text(json.dumps({"stores": [], "waiting": {str(self.store): {"at": self.t}}}))
        self.assertEqual(self.card(mark, runs), 3, "a record with no snapshot and no time to try again holds nothing")
        self.store.chmod(mode)
        self.assertEqual(self.card(mark, runs, wait), 4)
        self.assertEqual([s["key"] for s in xs.saved(self.ws)], [self.ka])

    @unittest.skipUnless(PIPES, "no named pipes here")
    def test_a_pipe_under_a_copys_name_is_left_unopened_and_the_others_are_imported(self):
        os.mkfifo(self.store / f"{self.ka}.json")
        self.copy(self.kb, suite.B)
        with within():
            said = self.run_import("--retire")
        self.assertEqual((said.rc, said.json), (0, dict(CLEAN, imported=["bob@work.io"], retired=1,
                                                        left=[left("file", f"{self.ka}.json", "malformed")])))

    def test_a_link_is_followed_to_a_regular_file_and_one_to_nothing_is_unreadable(self):
        kept = self.app / "elsewhere.json"
        kept.write_text(json.dumps({"label": "x", "auth": suite.A}))
        (self.store / f"{self.ka}.json").symlink_to(kept)
        (self.store / f"{self.kb}.json").symlink_to(self.app / "gone.json")
        (self.store / f"{self.kc}.json").symlink_to(self.app)           # a folder
        said = self.run_import()
        wanted = [left("file", f"{self.kb}.json", "unreadable"), left("file", f"{self.kc}.json", "malformed")]
        self.assertEqual(said.json, dict(CLEAN, imported=["alice@example.com"],
                                         left=sorted(wanted, key=lambda x: x["file"])))
        self.names_nothing_private(said)


class Claude(one.ClaudeBase, Sources):
    def setUp(self):
        super().setUp()
        self.index = self.store / "index.json"
        self.argv = ["--workspace", str(self.ws), "import-desktop", str(self.store)]
        self.whole = left("key", "index.json", "malformed")

    def run_import(self, *more):
        return Said(cs, self.argv + list(more))

    def test_an_index_that_is_not_there_has_nothing_to_import(self):
        said = self.run_import()
        self.assertEqual((said.rc, said.json), (0, CLEAN))
        said = Said(cs, ["--workspace", str(self.ws), "import-desktop", str(self.app / "none")])
        self.assertEqual((said.rc, said.json), (0, CLEAN))

    def test_an_index_that_is_not_json_is_left_not_read_as_empty(self):
        self.desktop("a" * 16, "alice@example.com", oauth("a1"), meta=ACCT_A, proven=ACCT_A)
        whole = self.index.read_text()
        for text in (whole[:-3], "", "[]", '"alice@example.com"', "null"):
            with self.subTest(text=text[:12]):
                self.index.write_text(text)
                said = self.run_import("--retire")
                self.assertEqual((said.rc, said.json), (0, dict(CLEAN, left=[self.whole])))
                self.assertEqual(self.index.read_text(), text, "left exactly as it is")
                self.names_nothing_private(said, "alice")
        self.assertEqual(cs._index(self.ws), {})

    @unittest.skipIf(ROOT_USER, "root reads through permissions")
    def test_an_index_that_cannot_be_read_is_left(self):
        self.desktop("a" * 16, "alice@example.com", oauth("a1"), meta=ACCT_A, proven=ACCT_A)
        self.locked(self.index)
        said = self.run_import()
        self.assertEqual((said.rc, said.json), (0, dict(CLEAN, left=[left("key", "index.json", "unreadable")])))
        self.names_nothing_private(said, "alice")

    def test_an_entry_out_of_shape_is_reported_and_the_others_are_imported(self):
        self.desktop("a" * 16, "alice@example.com", oauth("a1"), meta=ACCT_A, proven=ACCT_A)
        for bad in ({"b" * 16: {"label": "bob@work.io"}}, {"bob@work.io": "bob@work.io"}):
            with self.subTest(bad=sorted(bad)):
                self.index.write_text(json.dumps({**json.loads(self.index.read_text()), **bad}))
                said = self.run_import()
                self.assertEqual(said.json["left"], [self.whole])
                self.assertEqual(len(cs._index(self.ws)), 1)
                self.names_nothing_private(said, "bob@work.io")
        self.assertEqual(Said(cs, self.argv).json, dict(CLEAN, duplicates=1, left=[self.whole]))

    def test_retire_keeps_an_entry_it_could_not_use_so_it_is_reported_again(self):
        self.desktop("a" * 16, "alice@example.com", oauth("a1"), meta=ACCT_A, proven=ACCT_A)
        bad = {"b" * 16: ["bob@work.io"]}
        self.index.write_text(json.dumps({**json.loads(self.index.read_text()), **bad}))
        said = self.run_import("--retire")
        self.assertEqual(said.json, dict(CLEAN, imported=["alice@example.com · Acme"], retired=1, left=[self.whole]))
        self.assertEqual(json.loads(self.index.read_text()), bad)
        self.assertEqual(self.run_import("--retire").json, dict(CLEAN, left=[self.whole]))

    def test_a_removed_account_is_counted_and_an_unusable_entry_is_still_reported(self):
        self.desktop("a" * 16, "alice@example.com", oauth("a1"), meta=ACCT_A, proven=ACCT_A)
        self.assertEqual(len(self.run_import().json["imported"]), 1)
        cdir = self.ws.parent / "claude-core"
        cdir.mkdir()
        said = Said(cs, ["--workspace", str(self.ws), "--config-dir", str(cdir), "forget", cs.account_digest(ACCT_A)])
        self.assertEqual(said.rc, 0, said.json)
        self.desktop("c" * 16, "bob@work.io", oauth("b1"), meta=ACCT_B, proven=ACCT_B)
        self.index.write_text(json.dumps({**json.loads(self.index.read_text()), "b" * 16: 7}))
        said = self.run_import()
        self.assertEqual(said.json, dict(CLEAN, imported=["bob@work.io"], forgotten=1, left=[self.whole]))
        self.assertEqual(set(cs._index(self.ws)), {cs.account_digest(ACCT_B)}, "the removed account stays removed")

    def test_a_repaired_index_is_imported_on_the_next_run(self):
        self.desktop("a" * 16, "alice@example.com", oauth("a1"), meta=ACCT_A, proven=ACCT_A)
        whole = self.index.read_text()
        self.index.write_text(whole[:-1])
        self.assertEqual(self.run_import().json, dict(CLEAN, left=[self.whole]))
        self.index.write_text(whole)
        self.assertEqual(self.run_import().json, dict(CLEAN, imported=["alice@example.com · Acme"]))
        self.assertEqual(self.run_import().json, dict(CLEAN, duplicates=1))

    def test_the_card_does_not_mark_the_folder_done_while_its_index_cannot_be_used(self):
        acc = suite.acc
        mark = self.ws / "state" / "claude-signins-imported.json"
        self.desktop("a" * 16, "alice@example.com", oauth("a1"), meta=ACCT_A, proven=ACCT_A)
        whole = self.index.read_text()
        self.index.write_text("{")
        runs = []

        def importer(todo):
            runs.append(todo)
            return cs.import_desktop(self.ws, todo[0])
        for _ in range(3):                                              # each card
            acc._import_once(self.ws, mark.name, [self.store], importer, now=self.now)
        self.assertEqual((json.loads(mark.read_text())["stores"], len(runs)), ([], 1))
        self.index.write_text(whole)
        for _ in range(2):
            acc._import_once(self.ws, mark.name, [self.store], importer, now=self.now)
        self.assertEqual(len(runs), 2)
        self.assertEqual(json.loads(mark.read_text()), {"stores": [str(self.store)], "left": 0})
        self.assertEqual(set(cs._index(self.ws)), {cs.account_digest(ACCT_A)})

    def test_one_entry_out_of_shape_does_not_read_the_keychain_again_on_every_card(self):
        acc = suite.acc
        mark = self.ws / "state" / "claude-signins-imported.json"
        self.desktop("a" * 16, "alice@example.com", oauth("a1"), meta=ACCT_A, proven=ACCT_A)
        self.index.write_text(json.dumps({**json.loads(self.index.read_text()), "b" * 16: 7}))
        for _ in range(3):
            acc._import_once(self.ws, mark.name, [self.store], lambda todo: cs.import_desktop(self.ws, todo[0]), now=self.now)
        reads = self.log.read_text().count(cs.DESKTOP_PREFIX + "a" * 16)
        self.assertEqual((reads, len(self.asked)), (1, 1), "the readable copy is read once, not on each card")
        self.assertEqual(set(cs._index(self.ws)), {cs.account_digest(ACCT_A)})

    @unittest.skipUnless(PIPES, "no named pipes here")
    def test_a_pipe_or_a_folder_where_the_index_belongs_is_left_unopened(self):
        os.mkfifo(self.index)
        with within():
            self.assertEqual(self.run_import().json, dict(CLEAN, left=[self.whole]))
        self.index.unlink()
        self.index.mkdir()
        self.assertEqual(self.run_import().json, dict(CLEAN, left=[self.whole]))

    def test_a_linked_index_is_followed_and_one_linked_to_nothing_is_unreadable(self):
        self.desktop("a" * 16, "alice@example.com", oauth("a1"), meta=ACCT_A, proven=ACCT_A)
        kept = self.app / "elsewhere.json"
        self.index.rename(kept)
        self.index.symlink_to(self.app / "gone.json")
        said = self.run_import()
        self.assertEqual(said.json, dict(CLEAN, left=[left("key", "index.json", "unreadable")]))
        self.index.unlink()
        self.index.symlink_to(kept)
        self.assertEqual(self.run_import().json, dict(CLEAN, imported=["alice@example.com · Acme"]))

    def test_retire_never_writes_over_a_record_of_retired_entries_it_cannot_read(self):
        self.desktop("a" * 16, "alice@example.com", oauth("a1"), meta=ACCT_A, proven=ACCT_A)
        retired, whole = self.store / "index.migrated.json", self.index.read_text()
        for text in ('{"cccccccccccccccc": "carol@exam', "[]"):
            with self.subTest(text=text):
                retired.write_text(text)
                said = self.run_import("--retire")
                self.assertEqual((said.json["retired"], said.json["left"]),
                                 (0, [left("key", "index.migrated.json", "malformed")]))
                self.assertEqual((retired.read_text(), self.index.read_text()), (text, whole))
                self.names_nothing_private(said, "carol")
        earlier = {"c" * 16: "carol@example.org", "d" * 16: ["out of shape"]}
        retired.write_text(json.dumps(earlier))
        said = self.run_import("--retire")
        self.assertEqual((said.json["retired"], said.json["left"]), (1, []))
        self.assertEqual(json.loads(retired.read_text()), {**earlier, "a" * 16: "alice@example.com"})


class Reader(Sources):
    """desktop_source: the one read both importers classify a source with."""

    def setUp(self):
        super().setUp()
        import desktop_source
        self.src = desktop_source

    def test_what_a_file_reads_as(self):
        src, path = self.src, self.app / "x.json"
        self.assertEqual(src.read_json(path), (src.ABSENT, None))
        path.write_text('{"a": 1}')
        self.assertEqual(src.read_json(path), (src.OK, {"a": 1}))
        self.assertEqual(src.read_json(path, lambda d: "b" in d), (src.MALFORMED, None))
        path.write_text("[" * 100000)
        self.assertEqual(src.read_json(path), (src.MALFORMED, None))
        self.assertEqual(src.read_json(self.app), (src.MALFORMED, None), "a folder")
        path.write_bytes(b"\xff\xfe")
        self.assertEqual(src.read_json(path), (src.MALFORMED, None))
        for fails, state in ((OSError(5, "tok-SECRET-in-an-error"), src.UNREADABLE), (FileNotFoundError(), src.ABSENT)):
            with mock.patch.object(src.os, "open", side_effect=fails):
                self.assertEqual(src.read_json(path), (state, None))
        with mock.patch.object(src.os, "fstat", side_effect=OSError(5, "io")):
            self.assertEqual(src.read_json(path), (src.UNREADABLE, None))
        with mock.patch.object(src.os, "lstat", side_effect=OSError(5, "io")):
            self.assertEqual(src.read_json(path), (src.UNREADABLE, None))
        self.assertEqual(src.read_json(path / "under-a-file"), (src.UNREADABLE, None))

    def test_a_link_reads_as_what_it_names(self):
        src, real, link = self.src, self.app / "real.json", self.app / "link.json"
        real.write_text('{"a": 1}')
        link.symlink_to(real)
        self.assertEqual(src.read_json(link), (src.OK, {"a": 1}))
        real.unlink()
        self.assertEqual(src.read_json(link), (src.UNREADABLE, None), "the link is there, its target is not")
        link.unlink()
        link.symlink_to(self.app)
        self.assertEqual(src.read_json(link), (src.MALFORMED, None))
        link.unlink()
        link.symlink_to(link)                                           # a loop
        self.assertEqual(src.read_json(link), (src.UNREADABLE, None))

    @unittest.skipUnless(PIPES, "no named pipes here")
    def test_a_pipe_is_never_read_even_when_it_takes_a_files_place_after_the_check(self):
        src, pipe = self.src, self.app / "pipe.json"
        os.mkfifo(pipe)
        opened = []
        real_open = os.open
        with within(), mock.patch.object(src.os, "open", side_effect=lambda *a, **k: opened.append(a) or real_open(*a, **k)):
            self.assertEqual(src.read_json(pipe), (src.MALFORMED, None))
        self.assertEqual(opened, [], "not opened")
        with within(), mock.patch.object(src, "_kind", return_value=src.OK):   # swapped in after the check
            self.assertEqual(src.read_json(pipe), (src.MALFORMED, None))

    def test_a_snapshot_changes_with_the_folder_or_anything_in_it_and_holds_no_name(self):
        src, path = self.src, self.app / "k.json"
        self.assertEqual(src.snapshot(self.app / "none"), (None, 0))
        path.write_text("{")
        first, newest = src.snapshot(self.app)
        self.assertEqual((first, newest), src.snapshot(self.app))
        self.assertEqual((len(first), newest), (32, max(path.stat().st_ctime_ns, self.app.stat().st_ctime_ns)))
        self.assertNotIn("k.json", first)
        path.write_text("{}")
        second = src.snapshot(self.app)[0]
        self.assertNotEqual(second, first)
        (self.app / "new.json").write_text("")
        third = src.snapshot(self.app)[0]
        self.assertNotEqual(third, second, "a new file")
        (self.app / "gone").symlink_to(self.app / "nothing")           # an entry that cannot be read is still counted
        self.assertNotEqual(src.snapshot(self.app)[0], third)
        with mock.patch.object(src.os, "stat", side_effect=OSError(5, "io")):
            self.assertEqual(src.snapshot(self.app), (None, 0))

    def test_what_a_folder_lists_as(self):
        src = self.src
        self.assertEqual(src.listing(self.app / "none"), (src.ABSENT, []))
        (self.app / "b").write_text("")
        (self.app / "a").write_text("")
        self.assertEqual(src.listing(self.app), (src.OK, [self.app / "a", self.app / "b"]))
        self.assertEqual(src.listing(self.app / "a"), (src.MALFORMED, []))
        with mock.patch.object(Path, "iterdir", side_effect=OSError(5, "io")):
            self.assertEqual(src.listing(self.app), (src.UNREADABLE, []))

    def test_an_entry_names_the_file_only(self):
        got = self.src.left("file", self.app / "deep" / "k.json", self.src.UNREADABLE)
        self.assertEqual(got, {"file": "k.json", "why": UNREADABLE, "retry": True, "reason": "unreadable"})


if __name__ == "__main__":
    unittest.main()
