#!/usr/bin/env python3
"""A saved sign-in the owner removed stays removed (skills/account-switch/scripts/forgotten_signins.py).

The desktop app runs `import-desktop` at each start and, for Claude, keeps its own old copies in place, so
an account removed from the engine's store was added again from that copy at the next start.

- `forget` records the account's store key; `import-desktop` then skips the desktop's copy of it and
  counts it in `forgotten`. No field the desktop already reads changes.
- Signing in to that account again on purpose (`save-current`, `adopt`) takes it off the record, and a
  later import neither removes it nor adds a second copy.
- Two organisations under one email are two keys: removing one does not hold back the other.
- A record that cannot be read is never written over: an import adds nothing new (left, `retry`) and
  deletes nothing, and the next `forget` is refused with nothing removed, so no earlier removal is lost.
- The record has no cap: a key is kept while its account stays removed.
- The same for a Codex core's store.

The Keychain is the account-card suite's fake `security`; the profile endpoint is a stand-in. No network.

Run: python3 tests/account-signins-forgotten.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import contextlib
import importlib.util
import io
import json
import stat
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("one_store_suite", ROOT / "tests" / "account-signins-one-store.test.py")
one = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(one)
suite, cs, xs = one.suite, one.cs, one.xs

import forgotten_signins as gone  # noqa: E402 - on the path through the suite's account_card import

ACCT_A, ACCT_A2, ACCT_B, oauth = one.ACCT_A, one.ACCT_A2, one.ACCT_B, one.oauth
KA, KA2, KB = (cs.account_digest(a) for a in (ACCT_A, ACCT_A2, ACCT_B))


def cli(module, argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = module.main(argv)
    return rc, json.loads(out.getvalue())


class Claude(one.ClaudeBase):
    def setUp(self):
        super().setUp()
        self.cdir = self.ws.parent / "claude-core"
        self.cdir.mkdir()
        self.record = gone.path_of(self.ws, "claude")
        # The desktop's old copies: alice in two organisations, and bob.
        self.desktop("a" * 16, "alice@example.com", oauth("a1"), meta=ACCT_A, proven=ACCT_A)
        self.desktop("b" * 16, "alice@example.com", oauth("a2"), meta=ACCT_A2, proven=ACCT_A2)
        self.desktop("c" * 16, "bob@work.io", oauth("b1"), meta=ACCT_B, proven=ACCT_B)
        first = cs.import_desktop(self.ws, self.store)
        self.assertEqual((len(first["imported"]), first["forgotten"]), (3, 0))

    def sign_in(self, folder, acct, token):
        """`folder` signed in as Claude Code leaves it: the identity in .claude.json, the token in its item."""
        folder.mkdir(exist_ok=True)
        (folder / ".claude.json").write_text(json.dumps({"oauthAccount": acct}))
        self.put_item(cs.keychain_service(str(folder)), json.dumps({"claudeAiOauth": token}))

    def saved(self):
        return set(cs._index(self.ws))

    def test_a_removed_account_is_not_added_again_from_the_desktops_copy(self):
        rc, out = cli(cs, ["--workspace", str(self.ws), "--config-dir", str(self.cdir), "forget", KA])
        self.assertEqual((rc, out["ok"]), (0, True), out)
        self.assertEqual(set(gone.read(self.record)), {KA})
        self.assertEqual(stat.S_IMODE(self.record.stat().st_mode), 0o600)
        self.assertNotIn("alice", self.record.read_text())
        for _ in range(2):                                             # each start of the desktop app
            rc, got = cli(cs, ["--workspace", str(self.ws), "import-desktop", str(self.store)])
            self.assertEqual(rc, 0)
            self.assertEqual(got, {"ok": True, "imported": [], "duplicates": 2, "left": [], "retired": 0,
                                   "forgotten": 1})
            self.assertEqual(self.saved(), {KA2, KB})
        self.assertFalse([i for i in self.items() if i["s"] == cs.SAVED_SERVICE and i["a"] == KA])
        self.assertTrue([i for i in self.items() if i["s"] == cs.DESKTOP_PREFIX + "a" * 16], "the desktop's copy is kept")
        self.assertEqual(len(self.asked), 4, "a copy skipped as removed is asked about once, then remembered")
        self.no_secret_in_files("tok-SECRET-")

    def test_retire_leaves_the_removed_accounts_entry_in_the_desktops_index(self):
        cs.forget(self.ws, self.cdir, KA)
        got = cs.import_desktop(self.ws, self.store, retire=True)
        self.assertEqual((got["imported"], got["forgotten"], got["retired"], got["left"]), ([], 1, 2, []))
        self.assertEqual(set(json.loads((self.store / "index.json").read_text())), {"a" * 16})

    def test_removing_one_organisation_does_not_hold_back_the_other(self):
        cs.forget(self.ws, self.cdir, KA)
        cs.forget(self.ws, self.cdir, KB)
        accounts = cs._index(self.ws)
        cs._delete(cs.SAVED_SERVICE, KA2)                               # the other organisation's copy lost, not removed
        accounts.pop(KA2)
        cs._write_index(self.ws, accounts)
        got = cs.import_desktop(self.ws, self.store)
        self.assertEqual((got["imported"], got["forgotten"]), (["alice@example.com · Personal"], 2))
        self.assertEqual(self.saved(), {KA2})

    def test_signing_in_to_it_again_brings_it_back_and_a_later_import_keeps_it(self):
        cs.forget(self.ws, self.cdir, KA)
        self.sign_in(self.cdir, ACCT_A, oauth("a-new"))
        rc, out = cli(cs, ["--workspace", str(self.ws), "--config-dir", str(self.cdir), "save-current"])
        self.assertEqual((rc, out["current"]), (0, KA))
        self.assertIn(KA, self.saved())
        self.assertEqual(gone.read(self.record), {})
        got = cs.import_desktop(self.ws, self.store)
        self.assertEqual((got["imported"], got["duplicates"], got["forgotten"]), ([], 3, 0))
        self.assertEqual(json.loads(self.read_saved(KA)), oauth("a-new"), "the new sign-in is the one kept")

    def test_adding_it_again_from_the_card_brings_it_back(self):
        cs.forget(self.ws, self.cdir, KA)
        staging = self.ws.parent / "staging"
        self.sign_in(staging, ACCT_A, oauth("a-added"))
        got = cs.adopt(self.ws, staging, self.cdir)
        self.assertEqual(got["key"], KA)
        self.assertEqual(gone.read(self.record), {})
        self.assertEqual(cs.import_desktop(self.ws, self.store)["forgotten"], 0)
        self.assertIn(KA, self.saved())

    def test_a_record_that_cannot_be_read_adds_nothing_and_deletes_nothing(self):
        cs.forget(self.ws, self.cdir, KA)
        self.record.write_text("{not json")
        items = self.items()
        got = cs.import_desktop(self.ws, self.store, retire=True)
        self.assertEqual((got["imported"], got["forgotten"], got["duplicates"], got["retired"]), ([], 0, 2, 2))
        self.assertEqual(got["left"], [{"key": "a" * 16, "why": gone.UNREAD, "retry": True}])
        self.assertEqual(self.saved(), {KA2, KB})
        self.assertEqual({(i["s"], i["a"]) for i in items}, {(i["s"], i["a"]) for i in self.items()}, "nothing deleted")
        self.assertIn("a" * 16, json.loads((self.store / "index.json").read_text()), "left for a later run")

    def test_a_removal_never_writes_over_a_record_it_cannot_read(self):
        cs.forget(self.ws, self.cdir, KA)
        self.record.write_text("{not json")
        items = self.items()
        rc, out = cli(cs, ["--workspace", str(self.ws), "--config-dir", str(self.cdir), "forget", KB])
        self.assertEqual((rc, out), (1, {"ok": False, "say": gone.NOT_REMOVED}))
        self.assertEqual(self.record.read_text(), "{not json", "the record is left exactly as it is")
        self.assertEqual(self.saved(), {KA2, KB}, "nothing was removed")
        self.assertEqual(items, self.items())
        for _ in range(2):                                             # the next starts of the desktop app
            got = cs.import_desktop(self.ws, self.store)
            self.assertEqual((got["imported"], [x["key"] for x in got["left"]]), ([], ["a" * 16]))
            self.assertEqual(self.saved(), {KA2, KB}, "the account removed before the damage did not come back")
        # Put right by hand (here: the record as it was), removals and imports go on, the earlier one still held.
        self.record.write_text(json.dumps({"v": 1, "keys": {KA: 1}}))
        self.assertTrue(cs.forget(self.ws, self.cdir, KB)[0])
        got = cs.import_desktop(self.ws, self.store)
        self.assertEqual((got["imported"], got["forgotten"], got["left"]), ([], 2, []))
        self.assertEqual(self.saved(), {KA2})

    def test_a_removal_that_cannot_be_recorded_removes_nothing(self):
        self.record.parent.joinpath(self.record.name).mkdir()           # a folder where the record goes
        ok, words = cs.forget(self.ws, self.cdir, KA)
        self.assertEqual((ok, words.endswith("It is still saved.")), (False, True))
        self.assertIn(KA, self.saved())
        self.assertTrue([i for i in self.items() if i["s"] == cs.SAVED_SERVICE and i["a"] == KA])

    def test_the_oldest_removal_is_still_held_after_many_more(self):
        cs.forget(self.ws, self.cdir, KA)                               # the oldest, its desktop copy still there
        cs.forget(self.ws, self.cdir, KB)
        for n in range(250):                                            # more than any cap this record once had
            gone.add(self.record, f"{n:016x}")
        kept = gone.read(self.record)
        self.assertEqual(len(kept), 252)
        self.assertLess(self.record.stat().st_size, 252 * 40)
        got = cs.import_desktop(self.ws, self.store)
        self.assertEqual((got["imported"], got["forgotten"]), ([], 2))
        self.assertEqual(self.saved(), {KA2})

    def test_what_the_record_reads_as(self):
        self.assertEqual(gone.read(self.ws / "state" / "absent.json"), {})
        path = self.ws / "state" / "odd.json"
        path.write_text(json.dumps({"v": 1, "keys": []}))
        self.assertIsNone(gone.read(path))
        with self.assertRaises(gone.Unreadable):
            gone.add(path, KA)
        gone.clear(path, KA)
        self.assertEqual(json.loads(path.read_text()), {"v": 1, "keys": []}, "never written over")

    def test_an_account_saved_again_stays_saved_when_the_record_cannot_be_updated(self):
        cs.forget(self.ws, self.cdir, KA)
        self.sign_in(self.cdir, ACCT_A, oauth("a-new"))
        with mock.patch.object(gone, "_write", side_effect=OSError("read-only")):
            cs.save_current(self.ws, self.cdir)
        self.assertIn(KA, self.saved())
        self.assertEqual(cs.import_desktop(self.ws, self.store)["imported"], [], "a listed account is not consulted")


class Codex(one.Keychain):
    def setUp(self):
        super().setUp()
        self.store = self.app / "accounts" / "codex"
        self.store.mkdir(parents=True)
        self.ka, self.kb = xs.identity(suite.A)[0], xs.identity(suite.B)[0]
        for key, text in ((self.ka, suite.A), (self.kb, suite.B)):
            (self.store / f"{key}.json").write_text(json.dumps({"label": "x", "auth": text}))
        self.assertEqual(len(xs.import_desktop(self.ws, [self.store])["imported"]), 2)
        self.record = gone.path_of(self.ws, "codex")

    def test_a_removed_account_is_not_added_again_from_the_desktops_file(self):
        rc, out = cli(xs, ["--workspace", str(self.ws), "forget", self.ka])
        self.assertEqual((rc, out["ok"]), (0, True), out)
        for retire in (False, True):
            got = xs.import_desktop(self.ws, [self.store], retire=retire)
            self.assertEqual((got["imported"], got["forgotten"], got["left"]), ([], 1, []))
            self.assertEqual([s["key"] for s in xs.saved(self.ws)], [self.kb])
        self.assertTrue((self.store / f"{self.ka}.json").exists(), "the desktop's file is left where it is")
        rc, got = cli(xs, ["--workspace", str(self.ws), "import-desktop", str(self.store)])
        self.assertEqual(got, {"ok": True, "imported": [], "duplicates": 0, "left": [], "retired": 0, "forgotten": 1})

    def test_signing_in_to_it_again_brings_it_back(self):
        xs.forget(self.ws, self.ka)
        self.assertTrue(xs.save_current(self.ws, suite.A))
        self.assertEqual(gone.read(self.record), {})
        got = xs.import_desktop(self.ws, [self.store])
        self.assertEqual((got["duplicates"], got["forgotten"]), (2, 0))
        self.assertEqual(sorted(s["key"] for s in xs.saved(self.ws)), sorted([self.ka, self.kb]))

    def test_a_record_that_cannot_be_read_adds_nothing_and_deletes_nothing(self):
        xs.forget(self.ws, self.ka)
        self.record.write_text("[]")
        rc, out = cli(xs, ["--workspace", str(self.ws), "forget", self.kb])
        self.assertEqual((rc, out), (1, {"ok": False, "say": gone.NOT_REMOVED}))
        self.assertEqual(self.record.read_text(), "[]", "the record is left exactly as it is")
        got = xs.import_desktop(self.ws, [self.store], retire=True)
        self.assertEqual((got["imported"], got["forgotten"]), ([], 0))
        self.assertEqual(got["left"], [{"file": f"{self.ka}.json", "why": gone.UNREAD, "retry": True}])
        self.assertTrue((self.store / f"{self.ka}.json").exists())
        self.assertEqual([s["key"] for s in xs.saved(self.ws)], [self.kb], "neither removed nor brought back")


if __name__ == "__main__":
    unittest.main()
