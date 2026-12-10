#!/usr/bin/env python3
"""A signed-out self-run Claude core signed in again from any device (account-switch "Sign in again").

- The signed-out account card offers "Sign in again" first; a card for a core that is signed in does not.
- The tap is the Add account sign-in (its own folder, the encrypted code box) whose result is also put in
  the core's folder: the same account's expired sign-in is replaced, another account is saved and put in use.
- A refused code or a sign-in that changed underneath leaves the core's folder as it was.
- A core whose sign-in is a plain file, one the desktop switches, or a Codex core is not offered it.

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


if __name__ == "__main__":
    unittest.main()
