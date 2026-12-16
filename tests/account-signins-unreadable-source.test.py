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


class Said:
    """One CLI run: its exit code, its JSON, and every character it wrote to stdout and stderr."""

    def __init__(self, module, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.rc = module.main(argv)
        self.text = out.getvalue() + err.getvalue()
        self.json = json.loads(out.getvalue())


class Sources(one.Keychain):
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
        acc._import_once(self.ws, mark.name, [self.store], lambda todo: xs.import_desktop(self.ws, todo))
        self.assertFalse(mark.exists(), "tried again on the next card")
        self.copy(self.ka, suite.A)
        acc._import_once(self.ws, mark.name, [self.store], lambda todo: xs.import_desktop(self.ws, todo))
        self.assertTrue(mark.exists())
        self.assertEqual([s["key"] for s in xs.saved(self.ws)], [self.ka])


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
        acc._import_once(self.ws, mark.name, [self.store], lambda todo: cs.import_desktop(self.ws, todo[0]))
        self.assertFalse(mark.exists(), "tried again on the next card")
        self.index.write_text(whole)
        acc._import_once(self.ws, mark.name, [self.store], lambda todo: cs.import_desktop(self.ws, todo[0]))
        self.assertTrue(mark.exists())
        self.assertEqual(set(cs._index(self.ws)), {cs.account_digest(ACCT_A)})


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
        self.assertEqual(src.read_json(self.app), (src.MALFORMED, None))
        with mock.patch.object(Path, "read_text", side_effect=OSError(5, "tok-SECRET-in-an-error")):
            self.assertEqual(src.read_json(path), (src.UNREADABLE, None))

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
