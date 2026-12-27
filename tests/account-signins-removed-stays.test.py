#!/usr/bin/env python3
"""When a removed Claude account could come back from the desktop app's old copy, case by case.

Each row: how the account was removed, whom the desktop's kept identity names, what Anthropic's profile answers
at each start, and what becomes of the copy. OLD is a removal by a version that kept only the account's key.

- saved: brought over. removed: known to be the removed account, left out.
- waits: not brought over, tried again at the next start. held: not brought over, settled, the owner told once.

Then the line on the account card: shown until a card with it was really posted, once for each copy.

The Keychain is the account-card suite's fake `security`; the profile endpoint is a stand-in. No network.

Run: python3 tests/account-signins-removed-stays.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import importlib.util
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("one_store_suite", ROOT / "tests" / "account-signins-one-store.test.py")
one = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(one)
suite, cs, acc = one.suite, one.cs, one.suite.acc

import forgotten_signins as gone  # noqa: E402 - on the path through the suite's account_card import

GONE, OTHER_ORG, UNRELATED, oauth = one.ACCT_A, one.ACCT_A2, one.ACCT_B, one.oauth
RENAMED = dict(GONE, emailAddress="alice@married.example")
EARLIER = dict(GONE, emailAddress="alice@before.example")


def email_of(acct):
    return {"emailAddress": acct["emailAddress"]}


NEW, OLD = "removed", "removed by a version that kept the key alone"
NO, REFUSED = "no answer", "refused"

CASES = [  # removed by, the desktop's kept identity, the profile at each start, what becomes of the copy
    (NEW, GONE, [NO, GONE, NO], ["waits", "removed", "removed"]),
    (NEW, GONE, [NO, OTHER_ORG], ["waits", "saved"]),               # the other organisation's, kept as the removed one
    (NEW, GONE, [REFUSED, REFUSED], ["held", "held"]),
    (OLD, GONE, [NO, OTHER_ORG], ["waits", "saved"]),
    (OLD, GONE, [REFUSED], ["held"]),
    # The address changed since the desktop kept the copy: the ids say it is the one removed.
    (OLD, GONE, [NO, RENAMED, NO], ["waits", "removed", "waits"]),
    (OLD, GONE, [REFUSED, RENAMED], ["held", "removed"]),
    (OLD, GONE, [RENAMED], ["removed"]),
    (OLD, email_of(GONE), [NO, RENAMED], ["waits", "removed"]),
    (OLD, OTHER_ORG, [RENAMED], ["removed"]),
    (NEW, GONE, [NO, RENAMED], ["waits", "removed"]),
    (NEW, email_of(GONE), [NO, NO, GONE], ["waits", "waits", "removed"]),
    (NEW, email_of(GONE), [NO, OTHER_ORG], ["waits", "saved"]),
    (NEW, email_of(GONE), [REFUSED, REFUSED], ["held", "held"]),
    (NEW, OTHER_ORG, [NO, GONE], ["waits", "removed"]),
    (NEW, OTHER_ORG, [NO, OTHER_ORG], ["waits", "saved"]),
    (NEW, OTHER_ORG, [REFUSED, REFUSED], ["held", "held"]),
    (NEW, EARLIER, [NO, REFUSED], ["waits", "held"]),
    (NEW, None, [NO, REFUSED], ["waits", "held"]),
    (NEW, email_of(UNRELATED), [NO], ["saved"]),
    (NEW, UNRELATED, [REFUSED], ["saved"]),
    (NEW, EARLIER, [EARLIER, NO], ["removed", "waits"]),            # the same ids: an earlier start knew it
    (OLD, email_of(GONE), [REFUSED], ["held"]),
    (OLD, email_of(UNRELATED), [NO, REFUSED], ["waits", "held"]),   # the price of a removal with no parts kept
    (OLD, email_of(UNRELATED), [NO, UNRELATED], ["waits", "saved"]),
    (OLD, UNRELATED, [REFUSED], ["saved"]),
    (OLD, OTHER_ORG, [GONE, NO], ["removed", "waits"]),             # an earlier start found it to be the removed one
    (OLD, OTHER_ORG, [GONE, REFUSED], ["removed", "held"]),
    # Known limits: nothing here tells these from an account that was never removed.
    (NEW, email_of(EARLIER), [NO], ["saved"]),
    (OLD, OTHER_ORG, [NO], ["saved"]),
    (OLD, EARLIER, [EARLIER], ["saved"]),                           # the same ids, even with the profile's word
    (OLD, EARLIER, [REFUSED], ["saved"]),
    (OLD, dict(GONE, emailAddress="Alice@Example.com"), [NO], ["saved"]),
]


class Cases(one.ClaudeBase):
    D = "a" * 16

    def setUp(self):
        super().setUp()
        self.refused = False

    def profile(self, access):
        return (401, b"{}") if self.refused else super().profile(access)

    def remove(self, by, token="gone", names=GONE):
        key = cs.account_digest(names)
        cs._keep(self.ws, cs._index(self.ws), key, cs._identity(names), oauth(token))
        ok, words = cs.forget(self.ws, self.ws / "no-sign-in", key)
        self.assertTrue(ok, words)
        if by == OLD:
            gone.who_path(gone.path_of(self.ws, "claude")).unlink()

    def start(self, answer, tag="copy"):
        """What one start does with the desktop's one copy, the profile answering `answer`."""
        self.refused = answer == REFUSED
        self.answers = {oauth(tag)["accessToken"]: answer} if isinstance(answer, dict) else {}
        got = cs.import_desktop(self.ws, self.store)
        if got["left"]:
            return "waits" if got["left"][0]["retry"] else "held"
        return "removed" if got["forgotten"] else "saved" if got["imported"] or got["duplicates"] else "lost"

    def test_each_case(self):
        for i, (by, names, answers, becomes) in enumerate(CASES):
            with self.subTest(i, by=by, names=names, answers=answers):
                for path in [*self.ws.joinpath("state").glob("*"), *self.store.glob("*")]:
                    path.unlink()
                self.keychain.unlink(missing_ok=True)
                self.remove(by)
                self.desktop(self.D, "kept", oauth("copy"), meta=names)
                self.assertEqual([self.start(a) for a in answers], becomes)

    def test_a_sign_in_saved_here_before_is_the_removed_one_whatever_the_copy_names(self):
        self.remove(NEW, token="copy")
        for names in (email_of(EARLIER), OTHER_ORG, UNRELATED, None):
            (self.store / f"{self.D}.account.json").unlink(missing_ok=True)
            self.desktop(self.D, "kept", oauth("copy"), meta=names)
            self.assertEqual([self.start(NO), self.start(REFUSED)], ["removed", "removed"], names)
        record = gone.path_of(self.ws, "claude")
        self.assertEqual(gone.read_who(record), {cs.account_digest(GONE): gone.who_of(GONE) + [cs._fp(oauth("copy"))]})
        # Signed in to again and saved: the removal is off both records, fingerprints included.
        cs._keep(self.ws, cs._index(self.ws), cs.account_digest(GONE), cs._identity(GONE), oauth("fresh"))
        self.assertEqual((gone.read(record), gone.read_who(record)), ({}, {}))
        self.assertFalse(gone.was_removed({}, {}, cs._fp(oauth("copy"))))

    def test_a_copy_beside_an_expired_account_stays_open_and_beside_a_working_one_settles(self):
        key = cs.account_digest(UNRELATED)
        cs._keep(self.ws, cs._index(self.ws), key, cs._identity(UNRELATED), oauth("b"))
        self.desktop(self.D, "kept", oauth("copy"), meta=UNRELATED)
        self.assertEqual(self.start(REFUSED), "held")
        cs._mark_dead(self.ws, key)
        self.assertEqual([self.start(REFUSED), self.start(REFUSED)], ["waits", "waits"])
        self.assertEqual(self.start(UNRELATED), "saved")
        self.assertNotIn("dead", cs._index(self.ws)[key])

    def test_a_removal_that_names_an_email_alone_holds_the_copy_under_it_after_the_address_changed(self):
        self.remove(NEW, names=email_of(GONE))
        self.desktop(self.D, "kept", oauth("copy"), meta=email_of(GONE))
        self.assertEqual([self.start(NO), self.start(RENAMED)], ["waits", "held"])
        left = cs.import_desktop(self.ws, self.store)["left"][0]
        self.assertEqual((left["name"], left["kept"]), (RENAMED["emailAddress"], GONE["emailAddress"]))
        line = acc.not_brought([left])
        self.assertIn("I didn't bring over the sign-in of alice@married.example: the desktop app kept it under "
                      "alice@example.com, an address of an account you removed. Nothing was deleted.", line)
        self.assertNotIn("couldn't tell", line)
        self.assertIn("I didn't bring over 2 sign-ins: the desktop app kept them under addresses of accounts you removed.",
                      acc.not_brought([left, left]))
        both = acc.not_brought([left, {"key": "k", "fp": "f", "name": "b@x.example"}])
        self.assertIn("the sign-in of alice@married.example", both)
        self.assertIn("a sign-in the desktop app kept under b@x.example: I couldn't tell whose it is", both)
        # The kept identity names another account id than the profile does: not the one kept, so not the one removed.
        part = {"accountUuid": GONE["accountUuid"], "emailAddress": GONE["emailAddress"]}
        self.assertEqual(cs._under_kept_email(part, UNRELATED, {cs.account_digest(part): 1}), "")
        self.assertEqual(cs._under_kept_email(part, RENAMED, {cs.account_digest(part): 1}), gone.HELD)

    def test_known_limit_a_copy_kept_under_another_saved_account_comes_back_after_the_address_changed(self):
        """Nothing on record links the two addresses. Removed again, it is known by its ids."""
        for by, names in ((OLD, GONE), (NEW, email_of(GONE))):
            with self.subTest(by=by):
                for path in [*self.ws.joinpath("state").glob("*"), *self.store.glob("*")]:
                    path.unlink()
                self.keychain.unlink(missing_ok=True)
                self.remove(by, names=names)
                cs._keep(self.ws, cs._index(self.ws), cs.account_digest(UNRELATED), cs._identity(UNRELATED), oauth("b"))
                self.desktop(self.D, "kept", oauth("copy"), meta=UNRELATED)
                self.assertEqual([self.start(NO), self.start(RENAMED)], ["waits", "saved"])
                self.assertTrue(cs.forget(self.ws, self.ws / "no-sign-in", cs.account_digest(RENAMED))[0])
                self.assertEqual([self.start(NO), self.start(RENAMED)], ["removed", "removed"])

    def test_every_part_both_name_must_agree(self):
        """One shared part is not enough: another person on the removed account's email is another account."""
        removed = {"accountUuid": GONE["accountUuid"], "emailAddress": GONE["emailAddress"]}
        key = cs.account_digest(removed)
        other = dict(UNRELATED, emailAddress=GONE["emailAddress"])
        who = {key: gone.who_of(removed)}
        self.assertEqual(gone.could_be(who, {key: 1}, other), "")
        self.assertEqual(gone.could_be(who, {key: 1}, GONE), gone.HELD)
        self.assertEqual(gone.could_be(who, {key: 1}, other, sure=False), gone.HELD, "the desktop's word alone")


class CardLine(suite.SelfRunBase):
    """The owner's one line about a copy that was held for good."""

    def setUp(self):
        super().setUp()
        self.store = self.ws.parent / "app" / "accounts" / "claude"
        self.store.mkdir(parents=True, exist_ok=True)
        env = mock.patch.dict(os.environ, {"SUTANDO_APP_SUPPORT": str(self.store.parent.parent)})
        env.start()
        self.addCleanup(env.stop)
        self.profile = lambda access: (401, b"{}")
        record = gone.path_of(self.ws, "claude")
        record.parent.mkdir(exist_ok=True)
        gone.note_who(record, "e" * 16, GONE)
        gone.add(record, "e" * 16)
        self.copy("a" * 16, "alice@example.com")

    def copy(self, dkey, email):
        index = self.store / "index.json"
        listed = json.loads(index.read_text()) if index.exists() else {}
        index.write_text(json.dumps({**listed, dkey: email}))
        (self.store / f"{dkey}.account.json").write_text(json.dumps({"emailAddress": email}))
        blob = json.dumps({"claudeAiOauth": oauth(dkey)})
        self.keychain.write_text(json.dumps(self.items() + [{"s": cs.DESKTOP_PREFIX + dkey, "a": "x", "p": blob}]))

    def line(self):
        """Whether the card just posted says it, and how many copies it names."""
        text = self.fake.cards()[-1]["text"]
        return text if "I didn't bring over" in text else ""

    def done(self):
        return (self.ws / "state" / "claude-signins-imported.json").exists()

    def test_it_names_the_account_says_nothing_was_deleted_and_how_to_get_it_back(self):
        self.post()
        self.assertIn("I didn't bring over a sign-in the desktop app kept under alice@example.com: I couldn't tell whose "
                      "it is, and it may be an account you removed. Nothing was deleted. To use it here, tap \"Add "
                      "account\" and sign in to that account.", self.line())
        self.assertIn("Add account", [b["label"] for b in self.fake.cards()[-1]["buttons"]])

    def test_the_line_shown_without_the_card_says_it_too(self):
        self.post()
        self.assertIn("A sign-in from the desktop app wasn't brought over; the card says why.", self.body())
        self.post()
        self.assertNotIn("brought over", self.body())
        self.assertIn("2 sign-ins from the desktop app weren't", acc.held_words({"held": [{}, {}]}))

    def body(self):
        return self.fake.calls[-1][1]["body"]

    def answer(self, op=""):
        """A card that answers one message (`--reply-to`), or one with an operation id of its caller's (`op`)."""
        if not op:
            return self.run_(["post", "--room", suite.DM, "--reply-to", "$ask"])[1]
        with mock.patch.object(suite.acc, "WORKER", ""):
            return acc.fresh_card(self.ws, suite.DM, "Here it is.", op, core=suite.CORE, run=self.claude_run,
                                  execute=lambda *a, **k: self.fake.execute(*a, **k),
                                  codex_read=suite.codex_read_from(self))

    def test_a_hundred_copies_fit_in_the_card_and_are_counted(self):
        long = "x" * 230 + "@long.example"
        gone.who_path(gone.path_of(self.ws, "claude")).write_text("{broken")  # its line stands there as well
        held = [{"key": f"{i}", "fp": f"{i:016x}", "name": f"n{i}{long}"} for i in range(100)]
        with mock.patch.object(acc, "import_desktop_claude", return_value=held):
            out = self.run_(["post", "--room", suite.DM, "--lead", "L" * 1000])
        self.assertEqual(out[1]["status"], "posted")
        card = self.fake.cards()[-1]
        self.assertIn("I didn't bring over 100 sign-ins", card["text"])
        self.assertIn(" and 97 other addresses: I couldn't tell", card["text"])
        self.assertIn("forgotten-who.json", card["text"])
        self.assertIsNone(suite.ac.problem(card))
        self.assertLess(len(card["text"]), 3000)
        self.assertLess(len(card["note"]), 600)

    def test_the_same_message_answered_twice_is_one_card(self):
        self.fake.replay = True
        for op in ("", "account-card:local:one-tap:card"):
            with self.subTest(op):
                self.ws.joinpath(*cs.DESKTOP_TOLD).unlink(missing_ok=True)
                (self.ws / "state" / "claude-signins-imported.json").unlink(missing_ok=True)
                first = self.answer(op)
                self.assertTrue(self.line())
                self.assertEqual(self.answer(op)["event_id"], first["event_id"], "the line is told, the card the same")
                self.assertEqual(self.fake.calls[-1][2], self.fake.calls[-2][2])

    def test_a_second_try_that_has_the_line_is_not_taken_for_a_first_one_that_did_not(self):
        self.fake.replay = True
        for i, op in enumerate(("", "account-card:local:one-tap:card")):
            with self.subTest(op):
                self.ws.joinpath(*cs.DESKTOP_TOLD).unlink(missing_ok=True)
                (self.ws / "state" / "claude-signins-imported.json").unlink(missing_ok=True)
                self.profile = None                                      # no answer: the copy waits, no line yet
                first = self.answer(op)
                self.assertFalse(self.line())
                self.profile = lambda access: (401, b"{}")
                second = self.answer(op)
                self.assertTrue(self.line())
                self.assertNotEqual(second["event_id"], first["event_id"], "a card of its own, so the line is seen")

    def test_the_buttons_are_recorded_before_the_line_waits_for_the_store(self):
        order = []
        keys, told = acc.remember_keys, cs.mark_told
        with mock.patch.object(acc, "remember_keys", side_effect=lambda *a, **k: (order.append("keys"), keys(*a, **k))), \
                mock.patch.object(cs, "mark_told", side_effect=lambda *a: (order.append("told"), told(*a))):
            self.post()
        self.assertEqual(order, ["keys", "told"])

    def test_the_card_names_the_file_that_cannot_be_read_each_time(self):
        record = gone.path_of(self.ws, "claude")
        whole, who = record.read_text(), gone.who_path(record).read_text()
        gone.who_path(record).write_text("{broken")
        for _ in range(2):
            self.post()
            self.assertIn("(state/claude-signins-forgotten-who.json in my workspace)", self.fake.cards()[-1]["text"])
            self.assertFalse(self.done())
        record.write_text("{broken")
        self.post()
        text = self.fake.cards()[-1]["text"]
        self.assertIn("(state/claude-signins-forgotten.json in my workspace)", text)
        self.assertIn("Please don't delete it.", text)
        record.write_text(whole)
        gone.who_path(record).write_text(who)
        self.post()
        self.assertNotIn("I can't read my", self.fake.cards()[-1]["text"])
        self.assertTrue(self.line(), "repaired: the copy gets its line")

    def test_every_message_that_names_one_of_the_two_files_asks_to_keep_it(self):
        record = gone.path_of(self.ws, "claude")
        said = [gone.unread(record), gone.unread(gone.who_path(record)), gone.not_removed(record), gone.who_unread(record)]
        gone.who_path(record).write_text("{broken")
        said.append(gone.card_words(self.ws, "claude"))
        record.write_text("{broken")
        said.append(gone.card_words(self.ws, "claude"))
        for words in said:
            self.assertRegex(words, r"state/claude-signins-forgotten(-who)?\.json")
            self.assertRegex(words, r"(?i)please don't\s+delete (it|that file)")

    def test_a_card_that_was_not_posted_does_not_count_as_shown(self):
        send = self.fake.execute
        with mock.patch.object(self.fake, "execute", side_effect=OSError("cut off")):
            self.assertEqual(self.post()[0], 1)
        self.assertEqual((self.done(), (self.ws.joinpath(*cs.DESKTOP_TOLD)).exists()), (False, False))
        self.assertIs(self.fake.execute.__func__, send.__func__)
        self.post()
        self.assertTrue(self.line(), "it comes with the next card")
        self.post()
        self.assertFalse(self.line(), "and never again")
        self.assertTrue(self.done(), "the import settles")
        self.post()
        self.assertFalse(self.line())

    def test_a_record_that_cannot_be_kept_shows_it_again(self):
        with mock.patch.object(cs, "mark_told", side_effect=OSError("disk full")):
            self.assertEqual(self.post()[0], 0)
        self.post()
        self.assertTrue(self.line())

    def test_a_second_copy_gets_its_own_line(self):
        self.post()
        self.copy("b" * 16, "Alice@Example.com")
        self.post()
        self.assertIn("a sign-in the desktop app kept under Alice@Example.com", self.line())
        self.post()
        self.assertFalse(self.line())

    def test_two_at_once_are_one_line_and_an_unnamed_one_says_no_name(self):
        self.copy("b" * 16, "Alice@Example.com")
        self.post()
        self.assertIn("I didn't bring over 2 sign-ins the desktop app kept under alice@example.com, Alice@Example.com: I "
                      "couldn't tell whose they are", self.line())
        self.assertEqual(acc.not_brought([{"name": ""}])[:58], "I didn't bring over a sign-in the desktop app kept: I coul")
        self.assertEqual(acc.not_brought([]), "")


if __name__ == "__main__":
    unittest.main()
