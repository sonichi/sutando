#!/usr/bin/env python3
"""A signed-out self-run Claude core signed in again from any device (account-switch "Sign in again").

- The signed-out account card offers "Sign in again" first; a card for a core that is signed in does not.
- The tap is the Add account sign-in (its own folder, the encrypted code box) whose result is also put in
  the core's folder: the same account's expired sign-in is replaced, another account is saved and put in use.
- A refused code or a sign-in that changed underneath leaves the core's folder as it was.
- A core whose sign-in is a plain file, one the desktop switches, one signing with an API key, or a Codex core
  is not offered it; a sign-in that finds an API key in use is saved, not put in use.
- put_in_use refuses, changing nothing in the core, on each check it makes (PutInUse).

Fakes as in account-card-add.test.py: `claude` and `security` on PATH, the Action call, the core's row.

Run: python3 tests/account-card-sign-in-again.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import importlib.util
import json
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("account_card_add_suite", ROOT / "tests" / "account-card-add.test.py")
adds = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(adds)
suite, acc, ac = adds.suite, adds.acc, adds.ac
claude_add, signins = adds.claude_add, adds.signins

EXPIRED_A = dict(suite.OAUTH_A, expiresAt=1)


class SignInAgain(adds.AddBase):
    """The core on A, its sign-in expired; the owner signs in again from the signed-out card."""

    def setUp(self):
        super().setUp()
        self.sign_in(suite.ACCT_A, EXPIRED_A)

    def signed_out_card(self):
        rc, out = self.run_(["post", "--room", suite.DM, "--signed-out"])
        self.assertEqual(rc, 0, out)
        return self.fake.cards()[-1], f"$card{len(self.fake.cards())}"

    def again(self, **kw):
        _, event = self.signed_out_card()
        kw.setdefault("source_message_id", "$again")
        return self.tap(acc.SIGNIN_WORDS, event=event, **kw)

    def test_only_a_signed_out_card_offers_sign_in_again_first(self):
        card, _ = self.signed_out_card()
        labels = [b["label"] for b in card["buttons"]]
        self.assertEqual(labels[0], acc.SIGNIN_WORDS)
        self.assertEqual(card["buttons"][0]["command"], ac.reply(acc.KIND, acc.TARGET, acc.SIGNIN))
        self.assertEqual(card["buttons"][0]["style"], "primary")
        self.assertEqual(card["buttons"][labels.index(acc.ADD_WORDS)]["style"], "secondary")
        menu = [c for c in self.fake.cards() if c["id"] == acc.CARD_ID][0]
        self.assertNotIn(acc.SIGNIN_WORDS, [b["label"] for b in menu["buttons"]])

    def test_the_same_account_is_signed_in_again_in_the_cores_folder(self):
        (self.mode.parent / "claude-as").write_text(json.dumps(suite.ACCT_A))
        mcp_before = {k: v for k, v in json.loads(self.item(self.service)).items() if k != "claudeAiOauth"}
        rc, out = self.again()
        self.assertEqual((rc, out["status"]), (0, "started"), out)
        card, _ = self.code_card()
        self.assertEqual((card["header"]["title"], card["text"]), (acc.SIGNIN_WORDS, acc.RENEW_TEXT))
        rc, out = self.submit()
        self.assertEqual((rc, out["status"]), (0, "done"), out)
        self.assertEqual(out["say"], signins.RENEWED.format(label="alice@example.com · Acme"))
        self.assertEqual(self.live_oauth(), adds.OAUTH_C, "the core's folder holds the new sign-in")
        self.assertEqual({k: v for k, v in json.loads(self.item(self.service)).items() if k != "claudeAiOauth"},
                         mcp_before, "the rest of the item is kept")
        key = signins.account_digest(suite.ACCT_A)
        self.assertEqual(json.loads(self.item(signins.SAVED_SERVICE, key)), adds.OAUTH_C,
                         "the saved copy is the new sign-in, never the expired one")
        self.assertEqual(self.identity(), suite.ACCT_A)
        self.left_nothing()
        done = self.fake.cards()[-1]
        self.assertEqual((done["id"], done["state"], done["header"]["title"]), (acc.ADD_CARD_ID, "done", acc.SIGNIN_WORDS))

    def test_another_account_is_saved_and_put_in_use(self):
        rc, out = self.again()
        rc, out = self.submit()
        self.assertEqual((rc, out["status"]), (0, "done"), out)
        self.assertEqual(self.live_oauth(), adds.OAUTH_C)
        self.assertEqual(self.identity(), signins._identity(adds.ACCT_C))
        saved = json.loads((self.ws / "state" / "claude-signins.json").read_text())["accounts"]
        self.assertIn(signins.account_digest(suite.ACCT_A), saved, "the account left stays saved")

    def test_a_refused_code_changes_nothing_in_the_core(self):
        before = (self.item(self.service), (self.cdir / ".claude.json").read_text())
        self.again()
        rc, out = self.submit(adds.WRONG)
        self.assertEqual(rc, 1)
        self.assertIn("Tap Sign in again", out["say"])
        self.assertNotIn("Add account", out["say"])
        self.assertEqual((self.item(self.service), (self.cdir / ".claude.json").read_text()), before)
        self.left_nothing()

    def test_cancel_names_its_own_card(self):
        self.again()
        _, eid = self.code_card()
        rc, out = self.tap(acc.CANCEL_WORDS, event=eid, card_id=acc.ADD_CARD_ID, source_message_id="$cancel")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.fake.cards()[-1]["header"]["title"], acc.SIGNIN_WORDS)

    def test_a_sign_in_whose_saved_copy_changed_is_not_put_in_use(self):
        (self.mode.parent / "claude-as").write_text(json.dumps(suite.ACCT_A))
        before = self.item(self.service)
        real = signins.put_in_use
        with mock.patch.object(signins, "put_in_use",
                               lambda ws, cdir, key, fp, start: real(ws, cdir, key, "0" * 16, start)):
            self.again()
            rc, out = self.submit()
        self.assertEqual(rc, 1)
        self.assertIn("its saved copy changed meanwhile", out["say"])
        self.assertEqual(self.item(self.service), before)
        self.assertEqual(self.fake.cards()[-1]["state"], "error")

    def test_a_core_sign_in_changed_during_the_sign_in_is_never_overwritten(self):
        self.again()
        # A switch elsewhere while the sign-in page is open: the core's item now holds B.
        self.sign_in(suite.ACCT_B, suite.OAUTH_B)
        before = (self.item(self.service), (self.cdir / ".claude.json").read_text())
        rc, out = self.submit()
        self.assertEqual(rc, 1, out)
        self.assertIn("changed while you were signing in", out["say"])
        self.assertEqual((self.item(self.service), (self.cdir / ".claude.json").read_text()), before,
                         "the core's item and settings are untouched")
        self.assertEqual(json.loads(self.item(signins.SAVED_SERVICE, signins.account_digest(adds.ACCT_C))),
                         adds.OAUTH_C, "the new sign-in is saved")
        self.assertEqual(self.fake.cards()[-1]["state"], "error")
        self.left_nothing()

    def test_the_start_mark_is_a_hash_never_the_item(self):
        self.again()
        mode = (self.signin_dir / claude_add.MODE_FILE).read_text()
        self.assertRegex(mode, r"^renew [0-9a-f]{16}$")
        self.assertEqual(claude_add.started_mark(self.signin_dir), signins.live_mark(self.cdir))

    def test_a_plain_add_of_the_account_in_use_still_adds_nothing(self):
        (self.mode.parent / "claude-as").write_text(json.dumps(suite.ACCT_A))
        self.add()
        self.assertEqual(self.submit()[1]["say"], claude_add.IN_USE)

    def test_no_sign_in_again_where_it_would_not_reach_the_sessions(self):
        cur = {"runtime": "claude", "local": True, "blocked": False}
        self.assertTrue(acc.signin_here(cur, True))
        self.assertFalse(acc.signin_here(cur, False))
        self.assertFalse(acc.signin_here(dict(cur, blocked=True), True), "a plain-text sign-in file")
        self.assertFalse(acc.signin_here(dict(cur, local=False), True), "a core the desktop switches")
        self.assertFalse(acc.signin_here(dict(cur, runtime="codex"), True))
        self.assertFalse(acc.signin_here(dict(cur, helper=True), True), "requests go through an API key")

    def test_an_api_key_helper_keeps_the_signed_out_card_from_offering_it(self):
        (self.cdir / "settings.json").write_text(json.dumps({"apiKeyHelper": "my-own-helper"}))
        card, _ = self.signed_out_card()
        self.assertNotIn(acc.SIGNIN_WORDS, [b["label"] for b in card["buttons"]])

    def test_a_sign_in_that_finds_an_api_key_in_use_is_saved_and_not_put_in_use(self):
        self.again()
        (self.cdir / "settings.json").write_text(json.dumps({"apiKeyHelper": "my-own-helper"}))
        before = self.item(self.service)
        rc, out = self.submit()
        self.assertEqual(rc, 1, out)
        self.assertEqual(out["say"], claude_add.HELPER.format(label="carol@example.org · Carol Co"))
        self.assertNotIn("Signed in again", out["say"])
        self.assertEqual(self.item(self.service), before)
        self.assertEqual(json.loads(self.item(signins.SAVED_SERVICE, signins.account_digest(adds.ACCT_C))),
                         adds.OAUTH_C)

    def test_a_core_item_that_cannot_be_read_starts_no_sign_in(self):
        _, event = self.signed_out_card()
        with mock.patch.object(signins, "live_mark", side_effect=signins.KeychainError("security exited 1")):
            rc, out = self.tap(acc.SIGNIN_WORDS, event=event, source_message_id="$again-unread")
        self.assertEqual(rc, 1)
        self.assertIn("the core's sign-in could not be read", out["say"])
        self.assertEqual(self.logins(), [], "no sign-in was started")


class PutInUse(suite.SelfRunBase):
    """claude_signins.put_in_use on its own: the core on A, carol's new sign-in saved, each check refusing."""

    def setUp(self):
        super().setUp()
        self.key = signins.account_digest(adds.ACCT_C)
        signins._keep(self.ws, signins._index(self.ws), self.key, signins._identity(adds.ACCT_C), adds.OAUTH_C)
        self.fp = signins._fp(adds.OAUTH_C)
        self.start = signins.live_mark(self.cdir)
        self.before = (self.item(self.service), (self.cdir / ".claude.json").read_text())

    def put(self, **kw):
        return signins.put_in_use(self.ws, self.cdir, kw.get("key", self.key), kw.get("fp", self.fp),
                                  kw.get("start", self.start))

    def untouched(self):
        self.assertEqual((self.item(self.service), (self.cdir / ".claude.json").read_text()), self.before)

    def test_it_puts_the_new_sign_in_in_use(self):
        ok, words = self.put()
        self.assertTrue(ok, words)
        self.assertEqual(self.live_oauth(), adds.OAUTH_C)
        self.assertEqual(self.identity(), signins._identity(adds.ACCT_C))

    def test_the_mark_is_bound_to_the_folder(self):
        other = self.cdir.parent / "other-core"
        other.mkdir()
        same = [dict(i, s=signins.keychain_service(str(other))) for i in self.items() if i["s"] == self.service]
        self.keychain.write_text(json.dumps(self.items() + same))
        self.assertEqual(self.item(signins.keychain_service(str(other))), self.item(self.service), "the same item")
        self.assertNotEqual(signins.live_mark(other), self.start)
        (other / ".claude.json").write_text((self.cdir / ".claude.json").read_text())
        ok, words = signins.put_in_use(self.ws, other, self.key, self.fp, self.start)
        self.assertFalse(ok)
        self.assertIn("changed while you were signing in", words)

    def test_refusals_change_nothing_in_the_core(self):
        cases = {
            "gone": (dict(key="0" * 16), "no longer saved here"),
            "saved copy": (dict(fp="0" * 16), "its saved copy changed meanwhile"),
            "no start": (dict(start=""), "changed while you were signing in"),
            "live item": (dict(start="f" * 16), "changed while you were signing in"),
        }
        for name, (kw, said) in cases.items():
            with self.subTest(name):
                ok, words = self.put(**kw)
                self.assertFalse(ok)
                self.assertIn(said, words)
                self.untouched()

    def test_a_plain_text_sign_in_file_is_refused(self):
        (self.cdir / ".credentials.json").write_text("{}")
        self.before = (self.item(self.service), (self.cdir / ".claude.json").read_text())
        self.assertEqual(self.put(), (False, signins.CREDENTIALS_BLOCK))
        self.untouched()

    def test_a_folder_with_no_item_is_refused(self):
        self.keychain.write_text(json.dumps([i for i in self.items() if i["s"] != self.service]))
        self.assertEqual(signins.live_mark(self.cdir), signins._mark_of(self.service, None))
        ok, words = self.put(start=signins.live_mark(self.cdir))
        self.assertFalse(ok)
        self.assertIn("no Claude Code sign-in in the Keychain I can replace", words)
        self.assertIsNone(self.item(self.service))

    def test_an_unreadable_keychain_is_refused(self):
        with mock.patch.object(signins, "_read", side_effect=signins.KeychainError("security exited 1")):
            ok, words = self.put()
        self.assertFalse(ok)
        self.assertIn("the Keychain could not be read", words)
        with mock.patch.object(signins, "_account_attr", side_effect=signins.KeychainError("security exited 1")):
            ok, words = self.put()
        self.assertFalse(ok)
        self.assertIn("the Keychain could not be read", words)
        self.untouched()

    def test_an_item_rewritten_while_saving_is_left_alone(self):
        real, reads = signins._live_blob, []

        def live(cdir):
            reads.append(1)
            blob = real(cdir)
            return blob if len(reads) == 1 else blob + " "
        with mock.patch.object(signins, "_live_blob", live):
            ok, words = self.put()
        self.assertFalse(ok)
        self.assertIn("changed while I was saving it", words)
        self.untouched()

    def test_a_write_that_fails_is_undone_or_never_made(self):
        real = signins._write

        def refuse(service, account, secret, **kw):
            if service == self.service:
                raise signins.Unwritable("too large to write safely")
            return real(service, account, secret, **kw)
        with mock.patch.object(signins, "_write", refuse):
            ok, words = self.put()
        self.assertFalse(ok)
        self.assertIn("the sign-in is too large to write safely", words)
        self.assertIn("type /login in the terminal this agent runs in", words)
        self.untouched()
        calls = []

        def write(service, account, secret, **kw):
            if service == self.service:
                calls.append(service)
                if len(calls) == 1:
                    raise signins.KeychainError("it did not read back")
            return real(service, account, secret, **kw)
        with mock.patch.object(signins, "_write", write):
            ok, words = self.put()
        self.assertFalse(ok)
        self.assertIn("the write failed", words)
        self.assertTrue(words.endswith("Nothing changed."), words)
        self.untouched()

    def test_settings_that_cannot_be_updated_put_the_item_back(self):
        with mock.patch.object(signins, "_put_identity", side_effect=OSError("read-only")):
            ok, words = self.put()
        self.assertFalse(ok)
        self.assertIn("the folder's settings could not be updated", words)
        self.untouched()

    def test_a_lost_saved_time_still_puts_it_in_use(self):
        real, writes = signins._write_index, []

        def write_index(ws, accounts):
            writes.append(1)
            if any(isinstance(v.get("at"), int) and k == self.key for k, v in accounts.items()) and len(writes) > 1:
                raise OSError("disk full")
            return real(ws, accounts)
        with mock.patch.object(signins, "_write_index", write_index):
            ok, words = self.put()
        self.assertTrue(ok, words)
        self.assertEqual(self.live_oauth(), adds.OAUTH_C)

    def test_a_lock_that_cannot_be_taken_changes_nothing(self):
        with mock.patch.object(signins, "_locked", side_effect=OSError("no lock")):
            ok, words = self.put()
        self.assertFalse(ok)
        self.assertIn("OSError", words)
        self.untouched()


if __name__ == "__main__":
    unittest.main()
