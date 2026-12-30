#!/usr/bin/env python3
"""A worker's own Claude folder and the core's saved sign-ins (skills/account-switch/scripts/claude_signins.py).

- A worker folder with no sign-in takes a saved account; a failed switch leaves no sign-in and no name there.
- An account a worker leaves joins the saved list only on the owner's "save", also when it was removed before;
  a listed one has its copy renewed as for the core.
- An account in use in one folder is not put in another, whichever side asks; another organisation is allowed.
- An account in use in a worker's folder is not forgotten until the worker has left it.
- `sign_out` frees a removed worker's account, asking first when that is its only copy; a signed-out core can switch.
- A later sign-in saved for an account is never written over with a worker's older one, and reaches that worker.
- `list` names each account's email and who uses it, with no secret; the version says this engine can.

Fakes: `security` on PATH, the profile endpoint. No network, no real Keychain.

Run: python3 tests/account-signins-worker-folders.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import contextlib
import importlib.util
import io
import json
import os
import shutil
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("one_store_suite", ROOT / "tests" / "account-signins-one-store.test.py")
one = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(one)
cs = one.cs

A, A2, B = one.ACCT_A, one.ACCT_A2, one.ACCT_B
KA, KA2, KB = (cs.account_digest(x) for x in (A, A2, B))
W1, W2 = "1" * 32, "2" * 32


def signin(tag):
    return dict(one.oauth(tag), expiresAt=int(time.time() * 1000) + 3_600_000)


class Folders(one.ClaudeBase):
    def setUp(self):
        super().setUp()
        self.core = self.app / "claude-core"
        self.w1, self.w2 = (self.app / "claude-core-workers" / w for w in (W1, W2))
        for d in (self.core, self.w1, self.w2):
            d.mkdir(parents=True)
            (d / ".claude.json").write_text(json.dumps({"theme": "dark"}))
        self.posted = mock.patch.object(cs, "_token_post", side_effect=AssertionError("no refresh expected"))
        self.posted.start()
        self.addCleanup(self.posted.stop)

    def save(self, acct, tag):
        cs._keep(self.ws, cs._index(self.ws), cs.account_digest(acct), cs._identity(acct), signin(tag))

    def live(self, folder, acct, tag):
        self.put_item(cs.keychain_service(str(folder)), json.dumps({"claudeAiOauth": signin(tag), "mcpOAuth": {"s": 1}}))
        (folder / ".claude.json").write_text(json.dumps({"theme": "dark", "oauthAccount": acct}))

    def token(self, folder):
        got = [i["p"] for i in self.items() if i["s"] == cs.keychain_service(str(folder))]
        return json.loads(got[0])["claudeAiOauth"]["accessToken"] if got else None

    def state(self):
        """Everything a refused switch must leave alone, the saved copies' last-used times included."""
        files = [f for f in [*self.app.rglob("*"), *self.ws.rglob("*")] if f.is_file() and f.suffix != ".lock"]
        return sorted(map(json.dumps, self.items())), {str(f): f.read_bytes() for f in files}

    def refused(self, call):
        before = self.state()
        ok, words = call()
        self.assertIs(ok, False, words)
        self.assertEqual(self.state(), before, "a refusal changes nothing")
        return words

    def cli(self, folder, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cs.main(["--workspace", str(self.ws), "--config-dir", str(folder), *argv])
        self.assertNotIn("tok-SECRET-", out.getvalue())
        return rc, json.loads(out.getvalue())


class FirstAccount(Folders):
    def test_a_folder_with_no_sign_in_takes_a_saved_account(self):
        self.save(A, "a")
        ok, words = cs.switch(self.ws, self.w1, KA)
        self.assertIs(ok, True, words)
        self.assertNotIn("wasn't saved", words, "there was no sign-in to leave")
        self.assertEqual(self.token(self.w1), signin("a")["accessToken"])
        self.assertEqual(json.loads((self.w1 / ".claude.json").read_text()), {"theme": "dark", "oauthAccount": A})
        self.assertIsNone(self.token(self.core))

    def test_a_failed_write_leaves_no_sign_in_and_no_name(self):
        self.save(A, "a")
        real, service = cs._write, cs.keychain_service(str(self.w1))

        def written_then_unconfirmed(where, *args, **kw):
            real(where, *args, **kw)
            if where == service:
                raise cs.KeychainError("it did not read back")

        with mock.patch.object(cs, "_write", side_effect=written_then_unconfirmed):
            words = self.refused(lambda: cs.switch(self.ws, self.w1, KA))
        self.assertTrue(cs.left_unchanged(False, words), words)

    def test_a_settings_write_that_failed_before_its_rename_is_undone(self):
        self.save(A, "a")
        with mock.patch.object(cs, "_put_identity", side_effect=OSError("no")):
            words = self.refused(lambda: cs.switch(self.ws, self.w1, KA))
        self.assertTrue(cs.left_unchanged(False, words), words)

    def test_the_core_signed_out_takes_a_saved_account_again(self):
        self.save(B, "b")
        (self.core / ".claude.json").write_text("{}")
        ok, words = cs.switch(self.ws, self.core, KB)
        self.assertIs(ok, True, words)
        self.assertNotIn("wasn't saved", words)
        self.assertEqual(self.token(self.core), signin("b")["accessToken"])

    def test_a_core_that_names_an_account_with_no_item_may_read_its_sign_in_elsewhere(self):
        self.save(B, "b")
        (self.core / ".claude.json").write_text(json.dumps({"oauthAccount": A}))
        self.assertIn("may not read one there", self.refused(lambda: cs.switch(self.ws, self.core, KB)))

    def test_a_refusal_names_no_account_kept_where_there_was_none(self):
        cs._keep(self.ws, cs._index(self.ws), KA, cs._identity(A), dict(signin("a"), expiresAt=1))
        for posted in ({"side_effect": OSError("no")}, {"return_value": (400, b'{"error":"invalid_grant"}')}):
            with mock.patch.object(cs, "_token_post", **posted):
                ok, words = cs.switch(self.ws, self.w1, KA)
            self.assertIs(ok, False)
            self.assertNotIn("kept the account", words)
            self.assertTrue(cs.left_unchanged(ok, words), words)
        (self.w1 / cs.CREDENTIALS_FILE).write_text("{}")
        self.assertIn("This worker's folder", self.refused(lambda: cs.switch(self.ws, self.w1, KA)))

    def test_an_undo_leaves_a_login_made_meanwhile(self):
        self.save(A, "a")
        real, service = cs._write, cs.keychain_service(str(self.w1))

        def then_a_login(where, *args, **kw):
            real(where, *args, **kw)
            if where == service:
                self.drop_item(service)
                self.live(self.w1, B, "b-login")
                raise cs.KeychainError("it did not read back")

        with mock.patch.object(cs, "_write", side_effect=then_a_login):
            ok, words = cs.switch(self.ws, self.w1, KA)
        self.assertIs(ok, False)
        self.assertEqual(self.token(self.w1), signin("b-login")["accessToken"])
        self.assertFalse(cs.left_unchanged(ok, words), words)

    def test_an_api_key_set_for_the_folder_is_said(self):
        self.save(A, "a")
        (self.w1 / "settings.json").write_text(json.dumps({"apiKeyHelper": "x"}))
        ok, words = cs.switch(self.ws, self.w1, KA)
        self.assertIs(ok, True, words)
        self.assertIn("API key", words)
        self.assertNotIn(cs.ADOPT, words)


class UndoMeetsAnotherSignIn(Folders):
    """Another program writes the folder's item just after the switch did, before the check that reads it back."""

    def setUp(self):
        super().setUp()
        for acct, tag in ((A, "a"), (B, "b")):
            self.save(acct, tag)
            self.answers[signin(tag)["accessToken"]] = acct

    def switched(self, folder, meanwhile):
        """A switch of `folder` from B to A, with `meanwhile` run right after its own write."""
        self.live(folder, B, "b")
        real, service, done = cs._write, cs.keychain_service(str(folder)), []

        def write(where, *args, **kw):
            real(where, *args, **kw)
            if where == service and not done:
                done.append(meanwhile())
                raise cs.KeychainError("it did not read back")

        with mock.patch.object(cs, "_write", side_effect=write):
            ok, words = cs.switch(self.ws, folder, KA)
        self.assertIs(ok, False, words)
        return words

    def item(self, folder, oauth):
        self.drop_item(cs.keychain_service(str(folder)))
        self.put_item(cs.keychain_service(str(folder)), json.dumps({"claudeAiOauth": oauth}))

    def test_a_new_or_refreshed_sign_in_stays_and_is_said(self):
        def login(folder):
            self.drop_item(cs.keychain_service(str(folder)))
            self.live(folder, A2, "new-login")
        for folder in (self.core, self.w1):
            for tag, meanwhile, named in (("new-login", lambda: login(folder), A2),
                                          ("a-refreshed", lambda: self.item(folder, signin("a-refreshed")), B)):
                with self.subTest(folder=folder.name, tag=tag):
                    words = self.switched(folder, meanwhile)
                    self.assertEqual(self.token(folder), signin(tag)["accessToken"])
                    self.assertEqual(json.loads((folder / ".claude.json").read_text())["oauthAccount"], named)
                    self.assertTrue(words.endswith(cs.LEFT_ANOTHER), words)
                    self.assertFalse(cs.left_unchanged(False, words), words)
                self.drop_item(cs.keychain_service(str(folder)))
                (folder / ".claude.json").write_text("{}")

    def test_the_one_it_wrote_or_a_broken_or_missing_one_is_put_back(self):
        service = cs.keychain_service(str(self.w1))

        def broken():
            self.drop_item(service)
            self.put_item(service, "{broken")
        for meanwhile in (lambda: None, broken, lambda: self.drop_item(service)):
            words = self.switched(self.w1, meanwhile)
            self.assertEqual(self.token(self.w1), signin("b")["accessToken"])
            self.assertTrue(cs.left_unchanged(False, words), words)
            self.drop_item(service)

    def test_the_previous_one_already_back_with_a_newer_access_token_is_left_as_it_is(self):
        newer = dict(signin("b"), accessToken="tok-SECRET-b-newer")
        words = self.switched(self.w1, lambda: self.item(self.w1, newer))
        self.assertEqual(self.token(self.w1), "tok-SECRET-b-newer")
        self.assertTrue(cs.left_unchanged(False, words), words)

    def test_a_login_made_while_the_settings_could_not_be_written_keeps_its_own_name(self):
        self.live(self.w1, B, "b")

        def login(*_a):
            self.drop_item(cs.keychain_service(str(self.w1)))
            self.live(self.w1, A2, "new-login")
            raise OSError("no")
        with mock.patch.object(cs, "_put_identity", side_effect=login) as put:
            ok, words = cs.switch(self.ws, self.w1, KA)
        self.assertIs(ok, False)
        self.assertTrue(words.endswith(cs.LEFT_ANOTHER), words)
        self.assertEqual(put.call_count, 1, "the name is not put back over the new login's")
        self.assertEqual(self.token(self.w1), signin("new-login")["accessToken"])


class SignedInAgain(Folders):
    """The worker holds B's old sign-in; the owner has signed B in again since."""

    def setUp(self):
        super().setUp()
        self.save(A, "a")
        self.save(B, "b-old")
        self.live(self.w1, B, "b-old")
        staging = self.app / "staging"
        staging.mkdir()
        self.live(staging, B, "b-new")
        cs.adopt(self.ws, staging, self.core)

    def saved_b(self):
        return json.loads(self.read_saved(KB))["accessToken"]

    def test_the_worker_gets_the_new_one_by_picking_the_account(self):
        ok, words = cs.switch(self.ws, self.w1, KB)
        self.assertIs(ok, True, words)
        self.assertNotIn("wasn't saved", words)
        self.assertEqual((self.saved_b(), self.token(self.w1)), (signin("b-new")["accessToken"],) * 2)
        self.assertIsNone(cs.switch(self.ws, self.w1, KB)[0], "and then it is on it")

    def test_leaving_reading_and_signing_out_keep_the_new_one(self):
        for go in (lambda: cs.save_current(self.ws, self.w1), lambda: cs.switch(self.ws, self.w1, KA),
                   lambda: cs.sign_out(self.ws, self.w1)):
            self.live(self.w1, B, "b-old")
            go()
            self.assertEqual(self.saved_b(), signin("b-new")["accessToken"])

    def test_a_sign_in_the_worker_renewed_itself_is_kept_not_replaced(self):
        self.live(self.w1, B, "b-rotated")
        self.answers[signin("b-rotated")["accessToken"]] = B
        self.assertIsNone(cs.switch(self.ws, self.w1, KB)[0])
        self.assertEqual((self.saved_b(), self.token(self.w1)), (signin("b-rotated")["accessToken"],) * 2)

    def test_one_no_saved_copy_knows_is_replaced_only_on_the_owners_word(self):
        self.live(self.w1, B, "b-dead-unknown")
        self.assertIsNone(cs.switch(self.ws, self.w1, KB)[0])
        self.assertEqual(self.token(self.w1), signin("b-dead-unknown")["accessToken"])
        self.assertIs(cs.switch(self.ws, self.w1, KB, unsaved="leave")[0], True)
        self.assertEqual((self.saved_b(), self.token(self.w1)), (signin("b-new")["accessToken"],) * 2)


class Leaving(Folders):
    def setUp(self):
        super().setUp()
        self.save(A, "a")
        self.live(self.w1, B, "b")

    def test_an_unsaved_account_is_asked_about_and_each_answer_does_what_it_says(self):
        words = self.refused(lambda: cs.switch(self.ws, self.w1, KA))
        self.assertTrue(cs.said_unsaved(words) and cs.left_unchanged(False, words), words)
        self.assertIn("bob@work.io", words)
        rc, out = self.cli(self.w1, "switch", KA)
        self.assertEqual((rc, out["ok"], out["unsaved"], out["unchanged"]), (1, False, True, True))

        rc, out = self.cli(self.w1, "switch", KA, "--unsaved", "leave")
        self.assertEqual((rc, out["ok"], out["unsaved"]), (0, True, False))
        self.assertIn("wasn't saved", out["say"])
        self.assertEqual(set(cs._index(self.ws)), {KA})
        self.assertEqual(self.token(self.w1), signin("a")["accessToken"])

    def test_save_adds_it_to_the_list_and_then_switches(self):
        ok, words = cs.switch(self.ws, self.w1, KA, unsaved="save")
        self.assertIs(ok, True, words)
        self.assertEqual(set(cs._index(self.ws)), {KA, KB})
        self.assertEqual(json.loads(self.read_saved(KB))["accessToken"], signin("b")["accessToken"])

    def test_a_removed_account_comes_back_only_on_save(self):
        self.save(B, "b")
        (self.w1 / ".claude.json").write_text("{}")
        self.put_item(cs.keychain_service(str(self.w1)), "{}")
        self.assertIs(cs.forget(self.ws, self.core, KB)[0], True)
        self.live(self.w1, B, "b")
        note = cs.forgotten_signins.path_of(self.ws, "claude")
        self.assertTrue(cs.said_unsaved(self.refused(lambda: cs.switch(self.ws, self.w1, KA))))
        self.assertIn(KB, cs.forgotten_signins.read(note))
        self.assertIs(cs.switch(self.ws, self.w1, KA, unsaved="save")[0], True)
        self.assertNotIn(KB, cs.forgotten_signins.read(note))

    def test_a_listed_account_has_its_copy_renewed_without_a_question(self):
        self.save(B, "b")
        renewed = dict(signin("b"), accessToken="tok-SECRET-b-renewed")
        self.put_item(cs.keychain_service(str(self.w1)), json.dumps({"claudeAiOauth": renewed}))
        self.assertIs(cs.switch(self.ws, self.w1, KA)[0], True)
        self.assertEqual(json.loads(self.read_saved(KB))["accessToken"], "tok-SECRET-b-renewed")

    def test_a_sign_in_that_names_no_account_can_be_left_but_not_saved(self):
        (self.w1 / ".claude.json").write_text("{}")
        self.assertTrue(cs.said_unsaved(self.refused(lambda: cs.switch(self.ws, self.w1, KA))))
        self.assertEqual(self.refused(lambda: cs.switch(self.ws, self.w1, KA, unsaved="save")), cs.UNNAMED)
        self.assertIs(cs.switch(self.ws, self.w1, KA, unsaved="leave")[0], True)

    def test_one_that_cannot_be_renewed_is_asked_about_and_can_only_be_left(self):
        once = dict(signin("b"), refreshToken="")
        self.put_item(cs.keychain_service(str(self.w1)), json.dumps({"claudeAiOauth": once}))
        self.assertEqual(cs.users(self.ws, self.core), {KB: [W1]})
        self.assertTrue(cs.said_unsaved(self.refused(lambda: cs.switch(self.ws, self.w1, KA))))
        self.assertEqual(self.refused(lambda: cs.switch(self.ws, self.w1, KA, unsaved="save")), cs.UNNAMED)
        self.assertIn("wasn't saved", cs.switch(self.ws, self.w1, KA, unsaved="leave")[1])

    def test_an_item_with_no_sign_in_in_it_leaves_nothing_behind(self):
        self.put_item(cs.keychain_service(str(self.w1)), json.dumps({"mcpOAuth": {"s": 1}}))
        ok, words = cs.switch(self.ws, self.w1, KA)
        self.assertIs(ok, True, words)
        self.assertNotIn("wasn't saved", words)

    def test_reading_the_list_on_a_workers_folder_adds_nothing(self):
        self.assertEqual(cs.save_current(self.ws, self.w1)["current"], KB)
        self.assertEqual(set(cs._index(self.ws)), {KA})

    def test_the_core_still_saves_the_account_it_leaves_by_itself(self):
        self.live(self.core, A2, "a2")
        self.assertIs(cs.switch(self.ws, self.core, KA)[0], True)
        self.assertEqual(set(cs._index(self.ws)), {KA, KA2})


class Held(Folders):
    def setUp(self):
        super().setUp()
        for acct, tag in ((A, "a"), (B, "b"), (A2, "a2")):
            self.save(acct, tag)
        self.live(self.core, A, "a")
        self.live(self.w1, B, "b")

    def test_an_account_in_use_in_another_folder_is_refused_whichever_side_asks(self):
        self.assertIn("the core", self.refused(lambda: cs.switch(self.ws, self.w1, KA)))
        self.assertIn("worker 11111111", self.refused(lambda: cs.switch(self.ws, self.core, KB)))
        self.assertIn("worker 11111111", self.refused(lambda: cs.switch(self.ws, self.w2, KB)))

    def test_a_refreshed_token_is_still_that_accounts(self):
        self.live(self.w1, B, "b-refreshed-by-claude-code")
        self.assertIn("worker 11111111", self.refused(lambda: cs.switch(self.ws, self.core, KB)))

    def test_the_same_email_in_another_organisation_is_allowed(self):
        self.assertEqual(A["emailAddress"], A2["emailAddress"])
        self.assertIs(cs.switch(self.ws, self.w1, KA2)[0], True)

    def test_a_name_left_behind_by_a_sign_out_holds_nothing(self):
        self.put_item(cs.keychain_service(str(self.w1)), json.dumps({"mcpOAuth": {}}))
        self.assertIs(cs.switch(self.ws, self.core, KB)[0], True)

    def test_the_account_already_in_use_there_is_no_refusal(self):
        self.live(self.w2, B, "b")
        self.assertIsNone(cs.switch(self.ws, self.w1, KB)[0])

    def test_an_account_a_worker_uses_is_not_forgotten_until_it_left(self):
        self.assertIn("worker 11111111", self.refused(lambda: cs.forget(self.ws, self.core, KB)))
        self.assertIn("the core", self.refused(lambda: cs.forget(self.ws, self.w1, KA)))
        self.assertIs(cs.switch(self.ws, self.w1, KA2)[0], True)
        self.assertIs(cs.forget(self.ws, self.core, KB)[0], True)

    def test_with_no_folder_known_nothing_is_forgotten(self):
        self.assertEqual(self.refused(lambda: cs.forget(self.ws, None, KA2)), cs.UNKNOWN_FOLDER)

    def test_a_plain_file_sign_in_is_the_one_the_settings_name(self):
        self.live(self.w1, A2, "a2")
        (self.w1 / ".claude.json").write_text(json.dumps({"oauthAccount": B}))
        (self.w1 / cs.CREDENTIALS_FILE).write_text("{}")
        self.assertIn("worker 11111111", self.refused(lambda: cs.forget(self.ws, self.core, KB)))
        self.assertIn("worker 11111111", self.refused(lambda: cs.switch(self.ws, self.core, KB)))

    def test_the_account_a_folders_token_is_cannot_be_forgotten_from_it(self):
        for folder, key, other in ((self.w1, KB, A2), (self.core, KA, A2)):
            (folder / ".claude.json").write_text(json.dumps({"oauthAccount": other}))
            self.assertIn("in use", self.refused(lambda: cs.forget(self.ws, folder, key)))

    def test_a_linked_folder_and_one_named_core_are_seen_for_what_they_are(self):
        real, linked = self.app / "elsewhere", self.core.with_name("claude-core-workers") / "linked"
        real.mkdir()
        linked.symlink_to(real)
        (self.core.with_name("claude-core-workers") / "core").mkdir()
        self.live(linked, A2, "a2")
        self.assertEqual(cs.users(self.ws, self.core), {KA: ["core"], KB: [W1], KA2: ["linked"]})

    def test_a_new_sign_in_is_not_put_in_use_while_a_worker_uses_that_account(self):
        staging = self.app / "staging"
        staging.mkdir()
        self.live(staging, B, "b-new")
        start, core = cs.live_mark(self.core), self.token(self.core)
        got = cs.adopt(self.ws, staging, self.core)
        ok, words = cs.put_in_use(self.ws, self.core, got["key"], got["fp"], start)
        self.assertIs(ok, False)
        self.assertIn("worker 11111111", words)
        self.assertEqual(self.token(self.core), core)

    def test_workers_folders_that_cannot_be_read_are_never_read_as_none(self):
        with mock.patch.object(cs, "_folders", side_effect=PermissionError("no")):
            self.assertIn("Nothing changed", self.refused(lambda: cs.switch(self.ws, self.core, KB)))
            self.refused(lambda: cs.forget(self.ws, self.core, KB))
            rc, out = self.cli(self.core, "list", "--used-by")
        self.assertEqual((rc, {s["used_by"] for s in out["saved"]}), (0, {None}))


class FreshReader(Folders):
    """What a read of the change by somebody new to it found (each case failed before)."""

    def test_an_account_another_folder_signed_in_to_during_the_check_is_not_taken(self):
        self.save(A, "a")
        self.save(B, "b")
        self.live(self.w1, B, "b")
        real = cs._healthy

        def slow(want, now):
            self.live(self.w2, A, "a-new")
            return real(want, now)

        with mock.patch.object(cs, "_healthy", side_effect=slow):
            ok, words = cs.switch(self.ws, self.w1, KA)
        self.assertEqual((ok, "worker 22222222" in words), (False, True), words)
        self.assertEqual(cs.users(self.ws, self.core), {KB: [W1], KA: [W2]})

    def test_a_worker_whose_settings_file_is_a_link_never_changes_the_file_it_points_at(self):
        self.save(A, "a")
        self.save(B, "b")
        self.live(self.core, B, "b")
        (self.w1 / ".claude.json").unlink()
        (self.w1 / ".claude.json").symlink_to(self.core / ".claude.json")
        for call in (lambda: cs.switch(self.ws, self.w1, KA), lambda: cs.sign_out(self.ws, self.w1)):
            self.assertIn("is a link to another one", self.refused(call))
        self.put_item(cs.keychain_service(str(self.w1)), json.dumps({"claudeAiOauth": signin("a")}))
        core = (self.core / ".claude.json").read_bytes()
        cs.save_current(self.ws, self.w1)
        self.assertEqual((self.core / ".claude.json").read_bytes(), core)

    def test_a_cores_own_linked_settings_file_is_still_written_through(self):
        self.save(A, "a")
        self.save(B, "b")
        self.live(self.core, B, "b")
        kept = self.app / "dotfiles.json"
        (self.core / ".claude.json").rename(kept)
        (self.core / ".claude.json").symlink_to(kept)
        self.assertIs(cs.switch(self.ws, self.core, KA)[0], True)
        self.assertEqual(json.loads(kept.read_text())["oauthAccount"], A)

    def test_a_worker_with_no_settings_file_is_signed_out_and_one_that_cannot_be_read_stays_signed_in(self):
        self.save(A, "a")
        self.live(self.w1, A, "a")
        (self.w1 / ".claude.json").write_text('{"oauthAcc')
        ok, words = cs.sign_out(self.ws, self.w1)
        self.assertIs(ok, False)
        self.assertIn("left it signed in", words)
        self.assertEqual(self.token(self.w1), signin("a")["accessToken"])
        (self.w1 / ".claude.json").unlink()
        self.assertEqual(cs.sign_out(self.ws, self.w1), (True, "Signed this worker out."))
        self.assertIsNone(self.token(self.w1))
        self.assertFalse((self.w1 / ".claude.json").exists())

    def test_a_later_sign_in_saved_for_the_cores_account_is_not_written_over_and_reaches_the_core(self):
        self.save(A, "old")
        self.live(self.core, A, "old")
        self.save(A, "new")
        cs.save_current(self.ws, self.core)
        self.assertEqual(json.loads(cs._read(cs.SAVED_SERVICE, KA))["accessToken"], signin("new")["accessToken"])
        self.assertIs(cs.switch(self.ws, self.core, KA)[0], True)
        self.assertEqual(self.token(self.core), signin("new")["accessToken"])

    def test_a_working_sign_in_is_saved_over_a_later_one_that_was_refused(self):
        works, refused = signin("old"), dict(signin("new"), expiresAt=1000)   # run out, so a switch must renew it
        for name, folder in (("the core", self.core), ("a worker", self.w1)):
            with self.subTest(name):
                self.save(B, "b")
                for oauth in (works, refused):
                    cs._keep(self.ws, cs._index(self.ws), KA, cs._identity(A), oauth)
                self.live(folder, A, "old")
                with mock.patch.object(cs, "_token_post", return_value=(400, b'{"error":"invalid_grant"}')) as post:
                    ok, words = cs.switch(self.ws, folder, KA)       # the later copy is tried, and refused
                self.assertEqual((ok, "has expired" in words, post.call_count), (False, True, 1), words)
                self.assertIs(cs._index(self.ws)[KA].get("dead"), True)
                self.assertEqual(self.token(folder), works["accessToken"], "the one in use stays")
                ok, words = cs.switch(self.ws, folder, KB)
                self.assertIs(ok, True, words)
                self.assertNotIn("wasn't saved", words)
                self.assertEqual(json.loads(cs._read(cs.SAVED_SERVICE, KA))["accessToken"], works["accessToken"])
                self.assertIsNone(cs._index(self.ws)[KA].get("dead"))
                self.assertIs(cs.switch(self.ws, folder, KA)[0], True, "and the way back works")
                self.assertEqual(self.token(folder), works["accessToken"])
                cs._delete(cs.keychain_service(str(folder)), cs._account_attr(cs.keychain_service(str(folder))))
                (folder / ".claude.json").write_text("{}")

    def test_a_refused_sign_in_stays_marked_until_another_is_saved(self):
        same = signin("a")
        for oauth, dead in ((same, True), (signin("a-new"), None)):
            cs._keep(self.ws, cs._index(self.ws), KA, cs._identity(A), same)
            cs._mark_dead(self.ws, KA)
            cs._keep(self.ws, cs._index(self.ws), KA, cs._identity(A), oauth)
            self.assertEqual(cs._index(self.ws)[KA].get("dead"), dead)

    def test_a_refused_sign_in_stays_marked_when_only_its_other_fields_changed_and_not_when_it_was_renewed(self):
        same = signin("a")
        cs._keep(self.ws, cs._index(self.ws), KA, cs._identity(A), same)
        cs._mark_dead(self.ws, KA)
        later = dict(same, expiresAt=same["expiresAt"] + 1, accessToken="tok-SECRET-later")
        cs._keep(self.ws, cs._index(self.ws), KA, cs._identity(A), later)
        self.assertIs(cs._index(self.ws)[KA].get("dead"), True)
        cs._keep(self.ws, cs._index(self.ws), KA, cs._identity(A), later, renewed=True)
        self.assertIsNone(cs._index(self.ws)[KA].get("dead"))

    def test_a_worker_folder_that_is_a_link_to_another_never_changes_that_folder(self):
        self.save(A, "a")
        self.save(B, "b")
        self.live(self.core, B, "b")
        self.live(self.w2, B, "b")
        for target in (self.core, self.w2):
            with self.subTest(target.name):
                shutil.rmtree(self.w1) if not self.w1.is_symlink() else self.w1.unlink()
                self.w1.symlink_to(target)
                for call in (lambda: cs.switch(self.ws, self.w1, KA), lambda: cs.sign_out(self.ws, self.w1)):
                    self.assertIn("is a link to another one", self.refused(call))
                there = (target / ".claude.json").read_bytes()
                with self.assertRaises(ValueError):
                    cs._put_identity(self.w1, A)
                self.assertEqual((target / ".claude.json").read_bytes(), there)

    def test_a_worker_folder_kept_somewhere_else_by_a_link_is_still_its_own(self):
        self.save(A, "a")
        moved = self.app / "bigger-disk"
        self.w1.rename(moved)
        self.w1.symlink_to(moved)
        self.assertIs(cs.switch(self.ws, self.w1, KA)[0], True)
        self.assertEqual(json.loads((moved / ".claude.json").read_text())["oauthAccount"], A)

    @unittest.skipIf(os.geteuid() == 0, "root reads and writes past the modes")
    def test_a_worker_whose_folder_cannot_be_searched_or_written_stays_signed_in(self):
        self.save(A, "a")
        self.live(self.w1, A, "a")
        for mode, said in ((0o000, "can't be read"), (0o500, "can't be changed")):
            with self.subTest(oct(mode)):
                os.chmod(self.w1, mode)
                try:
                    ok, words = cs.sign_out(self.ws, self.w1)
                finally:
                    os.chmod(self.w1, 0o700)
                self.assertEqual((ok, said in words), (False, True), words)
                self.assertEqual(self.token(self.w1), signin("a")["accessToken"])
                self.assertEqual(json.loads((self.w1 / ".claude.json").read_text())["oauthAccount"], A)
        self.assertIs(cs.sign_out(self.ws, self.w1)[0], True)

    def test_a_sign_out_whose_delete_fails_puts_the_name_back(self):
        self.save(A, "a")
        self.live(self.w1, dict(A, extra={"kept": [1]}), "a")
        before = json.loads((self.w1 / ".claude.json").read_text())
        with mock.patch.object(cs, "_delete", side_effect=cs.KeychainError("security exited 1")):
            self.assertIs(cs.sign_out(self.ws, self.w1)[0], False)
        self.assertEqual(self.token(self.w1), signin("a")["accessToken"])
        self.assertEqual(json.loads((self.w1 / ".claude.json").read_text()), before)

    def test_sign_in_again_leaves_an_account_another_folder_took_while_it_saved_the_one_there(self):
        self.save(A, "new")
        self.live(self.core, B, "b")
        start, real = cs.live_mark(self.core), cs._settle

        def slow(*args, **kw):
            self.live(self.w1, A, "a-other")
            return real(*args, **kw)

        with mock.patch.object(cs, "_settle", side_effect=slow):
            ok, words = cs.put_in_use(self.ws, self.core, KA, cs._fp(signin("new")), start)
        self.assertEqual((ok, "worker 11111111 is using that account" in words), (False, True), words)
        self.assertEqual(self.token(self.core), signin("b")["accessToken"])

    def test_a_login_made_in_an_empty_folder_just_before_the_write_is_not_replaced(self):
        """Also one that can't be renewed, which can't be told from what was written by its refresh token."""
        self.save(A, "new")
        fp, real = cs._fp(signin("new")), cs._write
        short = {k: v for k, v in signin("b").items() if k != "refreshToken"}
        for there in (signin("b"), short):
            for folder, call in ((self.core, lambda: cs.put_in_use(self.ws, self.core, KA, fp, cs.live_mark(self.core))),
                                 (self.w1, lambda: cs.switch(self.ws, self.w1, KA))):
                with self.subTest(folder=folder.name, renewable=there is not short):
                    service = cs.keychain_service(str(folder))
                    self.drop_item(service)
                    (folder / ".claude.json").write_text("{}")

                    def login_first(where, account, *args, **kw):
                        if where == service:
                            self.put_item(service, json.dumps({"claudeAiOauth": there}), account)
                        return real(where, account, *args, **kw)

                    with mock.patch.object(cs, "_write", side_effect=login_first):
                        ok, words = call()
                    self.assertEqual((ok, "left that one in place" in words), (False, True), words)
                    self.assertEqual(self.token(folder), there["accessToken"])

    def test_a_new_sign_in_is_put_in_use_on_a_signed_out_core_but_not_on_one_that_names_an_account(self):
        self.save(A, "new")
        fp = cs._fp(signin("new"))
        (self.core / ".claude.json").write_text(json.dumps({"oauthAccount": B}))
        words = self.refused(lambda: cs.put_in_use(self.ws, self.core, KA, fp, cs.live_mark(self.core)))
        self.assertIn("so sign out in the app first", words)
        (self.core / ".claude.json").write_text("{}")

        def a_login_wins(where, *args, **kw):
            self.live(self.core, B, "b-meanwhile")
            raise cs.KeychainError("it did not read back")

        with mock.patch.object(cs, "_write", side_effect=a_login_wins):
            ok, words = cs.put_in_use(self.ws, self.core, KA, fp, cs.live_mark(self.core))
        self.assertEqual((ok, "left that one in place" in words), (False, True), words)
        self.assertEqual(self.token(self.core), signin("b-meanwhile")["accessToken"])
        cs._delete(cs.keychain_service(str(self.core)), cs._account_attr(cs.keychain_service(str(self.core))))
        (self.core / ".claude.json").write_text("{}")
        ok, words = cs.put_in_use(self.ws, self.core, KA, fp, cs.live_mark(self.core))
        self.assertIs(ok, True, words)
        self.assertEqual(self.token(self.core), signin("new")["accessToken"])


class NoWayBack(Folders):
    def test_only_workers_on_that_account_count_and_several_are_counted(self):
        self.save(A, "a")
        self.live(self.core, A, "a")
        on = lambda: cs.workers_on(self.ws, self.core, KA)  # noqa: E731
        self.assertEqual((on(), cs.no_way_back("A", on())), (([], True), ""), "the core itself is no worker")
        self.live(self.w1, A, "a")
        self.live(self.w2, B, "b")
        self.assertEqual(on(), ([W1], True))
        self.live(self.w2, A, "a")
        self.assertEqual(on(), ([W1, W2], True))
        self.assertEqual(cs.no_way_back("A", on()),
                         "2 workers are on A too. If I leave it, I can't go back while any of them is on it.")
        self.assertEqual(cs.no_way_back("A", on(), left=True),
                         "2 workers are still on A, so I can't go back to it until they all leave it.")

    def test_folders_that_cannot_be_read_are_not_no_workers(self):
        self.live(self.core, A, "a")
        with mock.patch.object(cs, "_folders", side_effect=PermissionError("no")):
            found = cs.workers_on(self.ws, self.core, KA)
        self.assertEqual(found, ([], False))
        self.assertEqual(cs.no_way_back("A", found), cs.LEAVES_UNREAD.format(label="A"))
        self.assertEqual(cs.no_way_back("A", found, left=True), cs.STAYS_UNREAD.format(label="A"))

    def test_one_worker_that_cannot_be_read_is_said_beside_the_ones_that_can(self):
        self.save(A, "a")
        self.live(self.core, A, "a")
        self.live(self.w1, A, "a")
        real, w2 = cs._read, cs.keychain_service(str(self.w2))

        def locked(service, *args):
            if service == w2:
                raise cs.KeychainError("security exited 36")
            return real(service, *args)

        with mock.patch.object(cs, "_read", side_effect=locked):
            found = cs.workers_on(self.ws, self.core, KA)
        self.assertEqual(found, ([W1], False))
        self.assertEqual(cs.no_way_back("A", found),
                         "Worker 11111111 is on A too. If I leave it, I can't go back while that worker is on it. "
                         "I couldn't check every worker's account, so I can't confirm that I can go back to A after I leave it.")

    def test_a_workers_sign_in_that_names_no_account_is_not_known_and_a_signed_out_worker_is(self):
        self.live(self.core, A, "a")
        self.assertEqual(cs.workers_on(self.ws, self.core, KA), ([], True))
        self.live(self.w1, B, "b")
        (self.w1 / ".claude.json").write_text("{}")
        self.assertEqual(cs.workers_on(self.ws, self.core, KA), ([], False))


class Unkept(Folders):
    """The worker's account is saved, but this sign-in of it is a later one that nothing proves (the profile gives no
    answer) or that could not be written: letting go of it is the owner's choice, never told only afterwards."""
    def setUp(self):
        super().setUp()
        self.save(A, "a")
        self.save(B, "b")
        self.live(self.w1, B, "b-later")
        self.calls = {"switch": lambda **kw: cs.switch(self.ws, self.w1, KA, **kw),
                      "sign-out": lambda **kw: cs.sign_out(self.ws, self.w1, **kw)}

    def test_without_an_answer_both_stop_and_the_sign_in_stays(self):
        for name, call in self.calls.items():
            with self.subTest(name):
                words = self.refused(call)
                self.assertTrue(cs.said_unsaved(words) and cs.left_unchanged(False, words), words)
                self.assertIn("bob@work.io", words)
                self.assertEqual(self.token(self.w1), signin("b-later")["accessToken"])
        rc, out = self.cli(self.w1, "sign-out")
        self.assertEqual((rc, out["ok"], out["unsaved"]), (1, False, True))

    def test_leave_lets_go_of_it_and_says_so(self):
        for name, call in self.calls.items():
            with self.subTest(name):
                self.live(self.w1, B, "b-later")
                ok, words = call(unsaved="leave")
                self.assertIs(ok, True, words)
                self.assertIn("wasn't saved", words)
                self.assertEqual(json.loads(self.read_saved(KB))["accessToken"], signin("b")["accessToken"])

    def test_save_replaces_the_saved_copy_only_once_the_profile_confirms_whose_it_is(self):
        for n, (name, call) in enumerate(self.calls.items()):
            tag = f"b-later{n}"
            self.live(self.w1, B, tag)
            for said in ({"side_effect": OSError("no answer")}, {"return_value": (401, b"")}):
                with self.subTest(name, said=said), mock.patch.object(cs, "_profile_get", **said):
                    words = self.refused(lambda: call(unsaved="save"))
                    self.assertIn("left it in use. Try again, or go on without saving it", words)
            self.answers[signin(tag)["accessToken"]] = B
            with self.subTest(name, said="B"):
                ok, words = call(unsaved="save")
                self.assertIs(ok, True, words)
                self.assertNotIn("wasn't saved", words)
                self.assertEqual(json.loads(self.read_saved(KB))["accessToken"], signin(tag)["accessToken"])

    def test_another_accounts_sign_in_under_this_name_never_becomes_its_saved_copy(self):
        self.live(self.w1, B, "a-refreshed")        # a session still on A wrote its own back after the switch to B
        for name, call in self.calls.items():
            with self.subTest(name):
                self.refused(lambda: call(unsaved="save"))
        self.assertIs(self.calls["sign-out"](unsaved="leave")[0], True)
        self.assertIs(cs.switch(self.ws, self.w2, KB)[0], True)
        self.assertEqual(self.token(self.w2), signin("b")["accessToken"], "a switch to B runs on B")

    def test_a_first_save_is_not_made_when_the_profile_names_another_account(self):
        index = cs._index(self.ws)
        index.pop(KB)
        cs._write_index(self.ws, index)
        self.answers[signin("b-later")["accessToken"]] = A2
        for name, call in self.calls.items():
            with self.subTest(name):
                self.assertIn("left it in use", self.refused(lambda: call(unsaved="save")))

    def test_save_never_files_it_under_a_name_the_profile_says_is_wrong(self):
        self.answers[signin("b-later")["accessToken"]] = A2
        for name, call in self.calls.items():
            with self.subTest(name):
                self.assertIn("left it in use", self.refused(lambda: call(unsaved="save")))

    def test_a_save_that_fails_stops_both_and_only_leave_goes_on(self):
        self.answers[signin("b-later")["accessToken"]] = B           # proven to be B's, so it would be saved
        real = cs._write

        def full(service, *args, **kw):
            if service == cs.SAVED_SERVICE:
                raise cs.KeychainError("security exited 51")
            return real(service, *args, **kw)

        for name, call in self.calls.items():
            with self.subTest(name), mock.patch.object(cs, "_write", side_effect=full):
                self.live(self.w1, B, "b-later")
                self.assertTrue(cs.said_unsaved(self.refused(call)))
                self.assertIn("left it in use", self.refused(lambda: call(unsaved="save")))
                self.assertIs(call(unsaved="leave")[0], True)


class NamesNoAccount(Folders):
    def test_the_words_say_it_was_not_saved_and_guess_no_account(self):
        self.save(A, "a")
        self.save(B, "b")
        self.live(self.core, B, "of-nobody-known")
        (self.core / ".claude.json").write_text("{}")
        ok, words = cs.switch(self.ws, self.core, KA, unsaved="ask")
        self.assertIs(ok, True, words)
        self.assertIn(cs.LEFT_UNSAVED.format(label="it"), words)
        self.assertNotIn("bob@work.io", words)


class SignOut(Folders):
    def setUp(self):
        super().setUp()
        self.save(A, "a")
        self.live(self.w1, B, "b")

    def test_a_removed_workers_only_copy_is_asked_about_and_each_answer_frees_the_account(self):
        words = self.refused(lambda: cs.sign_out(self.ws, self.w1))
        self.assertTrue(cs.said_unsaved(words), words)
        self.assertIn("only copy", words)
        for answer, kept in (("leave", {KA}), ("save", {KA, KB})):
            with self.subTest(answer=answer):
                self.live(self.w1, B, "b")
                rc, out = self.cli(self.w1, "sign-out", "--unsaved", answer)
                self.assertEqual((rc, out["ok"], out["unsaved"]), (0, True, False), out)
                self.assertEqual("wasn't saved" in out["say"], answer == "leave")
                self.assertEqual(set(cs._index(self.ws)), kept)
                self.assertIsNone(self.token(self.w1))
                self.assertEqual(json.loads((self.w1 / ".claude.json").read_text()), {"theme": "dark"})
        self.assertIs(cs.switch(self.ws, self.w2, KB)[0], True, "free for another worker")

    def test_a_saved_account_is_renewed_and_freed_without_a_question(self):
        self.save(B, "b")
        renewed = dict(signin("b"), accessToken="tok-SECRET-b-renewed")
        self.put_item(cs.keychain_service(str(self.w1)), json.dumps({"claudeAiOauth": renewed}))
        self.assertIs(cs.sign_out(self.ws, self.w1)[0], True)
        self.assertEqual(json.loads(self.read_saved(KB))["accessToken"], "tok-SECRET-b-renewed")
        self.assertIs(cs.forget(self.ws, self.core, KB)[0], True)

    def test_the_core_and_a_plain_file_sign_in_are_left_alone(self):
        self.live(self.core, A, "a")
        self.refused(lambda: cs.sign_out(self.ws, self.core))
        (self.w1 / cs.CREDENTIALS_FILE).write_text("{}")
        self.refused(lambda: cs.sign_out(self.ws, self.w1))

    def test_a_sign_in_that_changed_meanwhile_is_left_and_said(self):
        real = cs._settle

        def renewed(*args, **kw):
            got = real(*args, **kw)
            self.live(self.w1, B, "b-renewed")
            return got

        with mock.patch.object(cs, "_settle", side_effect=renewed):
            ok, words = cs.sign_out(self.ws, self.w1, unsaved="save")
        self.assertIs(ok, False)
        self.assertIn("still signed in", words)
        self.assertNotIn("Nothing changed", words)
        self.assertEqual(self.token(self.w1), signin("b-renewed")["accessToken"])

    def test_a_sign_out_whose_settings_write_failed_leaves_it_signed_in_and_a_retry_finishes_it(self):
        with mock.patch.object(cs, "_put_identity", side_effect=OSError("no")):
            ok, words = cs.sign_out(self.ws, self.w1, unsaved="save")
        self.assertIs(ok, False)
        self.assertIn("left it signed in", words)
        self.assertEqual(self.token(self.w1), signin("b")["accessToken"])
        self.assertIs(cs.sign_out(self.ws, self.w1)[0], True)
        self.assertEqual(json.loads((self.w1 / ".claude.json").read_text()), {"theme": "dark"})

    def test_a_sign_out_that_did_not_take_is_not_called_done(self):
        with mock.patch.object(cs, "_delete"):
            ok, words = cs.sign_out(self.ws, self.w1, unsaved="leave")
        self.assertIs(ok, False)
        self.assertIn("couldn't confirm", words)


class Listing(Folders):
    def test_the_list_names_the_email_and_who_uses_it_and_the_version_says_so(self):
        for acct, tag in ((A, "a"), (A2, "a2"), (B, "b")):
            self.save(acct, tag)
        self.live(self.core, A, "a")
        self.live(self.w1, B, "b")
        with mock.patch.object(cs, "_read", side_effect=AssertionError("a plain list reads no Keychain item")):
            rc, plain = self.cli(self.core, "list")
        self.assertEqual((rc, {s["key"]: s["email"] for s in plain["saved"]}),
                         (0, {KA: "alice@example.com", KA2: "alice@example.com", KB: "bob@work.io"}))
        self.assertNotIn("used_by", plain["saved"][0])
        rc, out = self.cli(self.core, "list", "--used-by")
        got = {s["key"]: (s["email"], s["used_by"], s["current"]) for s in out["saved"]}
        self.assertEqual(got, {KA: ("alice@example.com", ["core"], True), KA2: ("alice@example.com", [], False),
                               KB: ("bob@work.io", [W1], False)})
        self.assertGreaterEqual(self.cli(self.core, "version")[1]["api"], 2)

    def test_only_a_folder_beside_a_real_core_folder_is_a_workers(self):
        lone = self.app / "my-workers" / "claude"
        lone.mkdir(parents=True)
        self.assertEqual(cs.core_of(self.w1), self.core)
        self.assertIsNone(cs.core_of(lone))
        self.assertIsNone(cs.core_of(self.core))
        self.assertEqual(cs.core_of(cs.worker_folders(self.core) / W1), self.core)


if __name__ == "__main__":
    unittest.main()
