#!/usr/bin/env python3
"""A self-run Claude core's "Add API key…" (skills/account-switch/scripts/claude_api_keys.py).

- The tap shows a box sealed to a key pair made for it; the sealed key is saved in the (fake) Keychain and the
  index keeps only its last four characters and the owner's name. A value that is missing, unsealed or sealed
  for another box is dropped unread; text that is not a key is refused.
- "Use" on a key sets the core folder's `apiKeyHelper` to a `security` read of that key's item (its id only),
  the rest of settings.json kept, the folder's sign-in untouched; "Use" on a subscription account takes it out
  again (switching the folder's sign-in first when it is another account). A helper someone else set is never
  changed. "Forget" deletes a key that is not in use.
- The key is never on an argv, in an output, a card, the log or any file but the fake Keychain.
- The quota readers show nothing (no 0%) while the core runs on an API key.

Fakes: `security` and `claude` on PATH, the Action call, the core's row. Run: python3 tests/account-card-api-key.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import contextlib
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("account_card_suite", ROOT / "tests" / "account-card.test.py")
suite = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(suite)
acc, ac = suite.acc, suite.ac
keys, signins = acc.api_keys, acc.signins

from ag2_sparrow import card_input, card_seal  # noqa: E402

import claude_account  # noqa: E402
import quota_availability as qa  # noqa: E402

import quota_status as qs  # noqa: E402

KEY = "sk-ant-api03-SECRETbody" + "q7Zr" * 20 + "-WXYZ"
KEY2 = "sk-ant-api03-OTHERbody" + "m3Kp" * 20 + "_abcd"
BODY, BODY2 = KEY[:-4], KEY2[:-4]
SETTINGS = {"model": "claude-opus-5-5", "statusLine": {"type": "command", "command": "x"}}


try:
    import cryptography  # noqa: F401
    HAS_SEAL = True
except ImportError:
    HAS_SEAL = False


@unittest.skipUnless(HAS_SEAL, "no `cryptography`: no sealed box can be made, and begin() refuses with NO_SEAL")
class KeyBase(suite.SelfRunBase):
    """A self-run Claude core on B (A saved too), its settings.json holding settings of its own."""

    def setUp(self):
        super().setUp()
        (self.cdir / "settings.json").write_text(json.dumps(SETTINGS))
        self.both_saved()

    def menu_event(self):
        return f"$card{max(i for i, c in enumerate(self.fake.cards()) if c['id'] == acc.CARD_ID) + 1}"

    def open_box(self, tap="$k"):
        return self.tap(acc.KEY_WORDS, event=self.menu_event(), source_message_id=tap)

    def box(self):
        i = max(i for i, c in enumerate(self.fake.cards()) if c["id"] == acc.KEY_CARD_ID and c.get("input"))
        return self.fake.cards()[i], f"$card{i + 1}"

    def submit(self, value=KEY, *, sealed=True, kept=True, binding=None, tap="$save"):
        card, eid = self.box()
        click = {"card_id": acc.KEY_CARD_ID, "action": acc.SAVE_KEY_WORDS}
        if kept:
            v = card_seal.seal(card["input"]["seal"]["key"], value,
                               binding or card_seal.binding(acc.KEY_CARD_ID, acc.SAVE_KEY_WORDS)) if sealed else value
            click["input_ref"] = card_input.put(self.ws / "state", {keys.KEY_INPUT: v}, click)
        return self.tap(acc.SAVE_KEY_WORDS, event=eid, card_id=acc.KEY_CARD_ID, card_click=json.dumps(click),
                        source_message_id=tap)

    def add_key(self, value=KEY, tap="1"):
        self.open_box(tap="$k" + tap)
        return self.submit(value, tap="$save" + tap)

    def settings(self):
        return json.loads((self.cdir / "settings.json").read_text())

    def key_items(self):
        return [i for i in self.items() if i["s"] == keys.SERVICE]

    def use(self, label, tap):
        self.post()
        return self.tap("Use " + label, event=self.menu_event(), source_message_id=tap)

    def tearDown(self):
        seen = "".join(self.outputs) + json.dumps([c[1] for c in self.fake.calls]) + json.dumps(dict(os.environ))
        for path in [*self.ws.rglob("*"), *self.cdir.rglob("*")]:
            if path.is_file():
                seen += path.read_text(errors="replace")
        seen += self.security_log.read_text() if self.security_log.exists() else ""
        self.assertFalse([s for s in (BODY, BODY2, KEY.encode().hex()[:40], "SECRETbody", "OTHERbody") if s in seen],
                         "a key reached an output, a card, the log, an argv or a file")
        super().tearDown()


class AddKey(KeyBase):
    def test_the_box_is_sealed_and_the_key_is_saved_only_in_the_keychain(self):
        rc, out = self.open_box()
        self.assertEqual((rc, out["status"]), (0, "started"))
        card, _ = self.box()
        self.assertIsNone(ac.problem(card))
        self.assertEqual(card["input"]["seal"]["alg"], card_seal.ALG)
        self.assertEqual([b["label"] for b in card["buttons"]], ["Save key", "Cancel"])
        rc, out = self.submit(KEY + " Work")
        self.assertEqual((rc, out["status"]), (0, "done"), out)
        self.assertEqual(out["say"], "Saved API key · WXYZ · Work. It's not in use yet.")
        kid = keys.key_id(KEY)
        self.assertEqual(self.key_items(), [{"s": keys.SERVICE, "a": kid, "p": KEY}])
        index = self.ws / "state" / "claude-api-keys.json"
        self.assertEqual(stat.S_IMODE(index.stat().st_mode), 0o600)
        self.assertEqual({k: v for k, v in json.loads(index.read_text())["keys"][kid].items() if k != "at"},
                         {"last4": "WXYZ", "name": "Work"})
        self.assertEqual(self.settings(), SETTINGS, "saving switches nothing")
        self.assertIn("API key · WXYZ · Work", [i["label"] for i in suite.account_menu(self.fake.cards()[-1])])
        writes = [json.loads(x) for x in self.security_log.read_text().splitlines()]
        self.assertFalse([w for w in writes if w[0] == "add-generic-password"], "written only through security -i")
        self.assertFalse(list((self.ws / "state" / "claude-api-key-add").iterdir()), "the box's key is gone")

    def test_the_label_shows_only_the_last_four_characters(self):
        self.add_key()
        self.post()
        shown = json.dumps(self.fake.cards()[-1], ensure_ascii=False)
        self.assertIn("API key · WXYZ", shown)
        for part in ("sk-ant", "q7Zr", "-WXY"):
            self.assertNotIn(part, shown)

    def test_an_unsealed_missing_or_foreign_value_is_dropped_unread(self):
        for name, kw, words in (("plain text", {"sealed": False}, keys.UNSEALED),
                                ("no value", {"kept": False}, keys.NO_VALUE),
                                ("another card's binding", {"binding": card_seal.binding("x", "y")}, keys.UNSEALED)):
            with self.subTest(name):
                self.open_box(tap=f"$k-{name}")
                rc, out = self.submit(**kw, tap=f"$s-{name}")
                self.assertEqual((rc, out["say"]), (1, words))
                self.assertEqual(self.key_items(), [])
                self.assertFalse(list((self.ws / "state" / "claude-api-key-add").iterdir()))

    def test_text_that_is_not_a_key_is_refused_and_a_closed_box_takes_nothing(self):
        self.open_box()
        rc, out = self.submit("hello there")
        self.assertEqual((rc, out["say"]), (1, keys.BAD))
        nonce = self.box()[0]["buttons"][0]["command"].rsplit(".", 1)[1]
        self.assertEqual(keys.give(self.ws, nonce, {"action": acc.SAVE_KEY_WORDS}, acc.KEY_CARD_ID)["words"],
                         keys.STALE)
        self.assertEqual(self.key_items(), [])

    def test_cancel_closes_the_box(self):
        self.open_box()
        _, eid = self.box()
        nonce = self.box()[0]["buttons"][1]["command"].rsplit(".", 1)[1]
        rc, out = self.tap("Cancel", event=eid, card_id=acc.KEY_CARD_ID, source_message_id="$c")
        self.assertEqual((rc, out["say"]), (0, keys.CANCELLED))
        self.assertFalse((self.ws / "state" / "claude-api-key-add" / nonce).exists())

    def test_without_a_sealed_box_nothing_is_offered_for_a_key(self):
        with mock.patch.object(card_seal, "new_key", side_effect=ImportError("cryptography")):
            rc, out = self.open_box()
        self.assertEqual((rc, out["say"]), (1, keys.NO_SEAL))
        self.assertIsNone(self.fake.cards()[-1].get("input"))


class UseKey(KeyBase):
    def setUp(self):
        super().setUp()
        self.add_key(KEY + " Work")
        self.before = (self.item(self.service), (self.cdir / ".claude.json").read_text())

    def test_use_points_the_folder_at_the_key_with_no_restart(self):
        rc, out = self.use("API key · WXYZ · Work", "$u1")
        self.assertEqual((rc, out["status"]), (0, "done"), out)
        self.assertTrue(out["say"].startswith("Switched to API key · WXYZ · Work. Sessions use it from their next "
                                              "request"), out["say"])
        helper = self.settings()["apiKeyHelper"]
        self.assertEqual(helper, keys.HELPER % keys.key_id(KEY))
        self.assertEqual({k: v for k, v in self.settings().items() if k != "apiKeyHelper"}, SETTINGS)
        self.assertEqual((self.item(self.service), (self.cdir / ".claude.json").read_text()), self.before,
                         "the folder's sign-in is left as it was")
        self.assertEqual((self.launch.calls, self.restarts), ([], []))
        self.post()
        card = self.fake.cards()[-1]
        self.assertIn("I'm using API key · WXYZ · Work.", card["text"])
        menu = [(i["label"], i.get("disabled", False)) for i in suite.account_menu(card)]
        self.assertIn(("API key · WXYZ · Work (current)", True), menu)
        self.assertIn(("bob@work.io", False), menu, "the folder's own account is offered to switch back")

    def test_the_helper_prints_the_key_from_the_keychain_through_a_shell(self):
        self.use("API key · WXYZ · Work", "$u1")
        helper = self.settings()["apiKeyHelper"]
        self.assertNotIn(KEY, helper)
        fake = str(self.keychain.parent / "bin" / "security")
        r = subprocess.run(helper.replace("/usr/bin/security", fake, 1), shell=True, capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, KEY))

    def test_use_on_the_folders_own_account_takes_the_key_out(self):
        self.use("API key · WXYZ · Work", "$u1")
        rc, out = self.use("bob@work.io", "$u2")
        self.assertEqual((rc, out["say"]), (0, f"Switched to bob@work.io. {signins.ADOPT}"))
        self.assertEqual(self.settings(), SETTINGS)
        self.assertEqual((self.item(self.service), (self.cdir / ".claude.json").read_text()), self.before)

    def test_use_on_another_account_switches_the_folder_then_takes_the_key_out(self):
        self.use("API key · WXYZ · Work", "$u1")
        rc, out = self.use("alice@example.com · Acme", "$u2")
        self.assertEqual((rc, out["status"]), (0, "done"), out)
        self.assertEqual((self.live_oauth(), self.identity()), (suite.OAUTH_A, suite.ACCT_A))
        self.assertEqual(self.settings(), SETTINGS)

    def test_a_failed_subscription_switch_leaves_the_key_in_use(self):
        self.use("API key · WXYZ · Work", "$u1")
        with mock.patch.object(signins, "switch", return_value=(False, "Couldn't switch. Nothing changed.")):
            rc, out = self.use("alice@example.com · Acme", "$u2")
        self.assertEqual((rc, out["say"]), (1, "Couldn't switch. Nothing changed."))
        self.assertEqual(keys.in_use(self.cdir), keys.key_id(KEY))

    def test_a_helper_someone_else_set_is_never_changed(self):
        (self.cdir / "settings.json").write_text(json.dumps(dict(SETTINGS, apiKeyHelper="~/bin/my-key.sh")))
        for label in ("API key · WXYZ · Work", "alice@example.com · Acme"):
            with self.subTest(label):
                rc, out = self.use(label, "$f-" + label)
                self.assertEqual((rc, out["say"]), (1, keys.FOREIGN))
        self.assertEqual(self.settings()["apiKeyHelper"], "~/bin/my-key.sh")
        self.assertEqual(self.identity(), suite.ACCT_B)

    def test_an_unreadable_settings_file_is_left_alone(self):
        (self.cdir / "settings.json").write_text("{ nope")
        rc, out = self.use("API key · WXYZ · Work", "$u1")
        self.assertEqual((rc, out["say"]), (1, keys.UNREADABLE))
        self.assertEqual((self.cdir / "settings.json").read_text(), "{ nope")

    def test_a_key_gone_from_the_keychain_is_not_put_in_use(self):
        self.keychain.write_text(json.dumps([i for i in self.items() if i["s"] != keys.SERVICE]))
        rc, out = self.use("API key · WXYZ · Work", "$u1")
        self.assertEqual(rc, 1)
        self.assertIn("no longer in this Mac's Keychain", out["say"])
        self.assertNotIn("apiKeyHelper", self.settings())

    def test_switching_between_two_keys_changes_only_the_named_id(self):
        self.add_key(KEY2, tap="2")
        self.use("API key · WXYZ · Work", "$u1")
        rc, out = self.use("API key · abcd", "$u2")
        self.assertEqual(rc, 0, out)
        self.assertEqual(keys.in_use(self.cdir), keys.key_id(KEY2))

    def test_forget_deletes_a_key_not_in_use_and_keeps_the_one_in_use(self):
        self.add_key(KEY2, tap="2")
        self.use("API key · WXYZ · Work", "$u1")
        self.post()
        forget = self.fake.cards()[-1]["groups"][0]["rows"][2]["actions"][0]["items"]
        self.assertNotIn("Forget API key · WXYZ · Work", [i["label"] for i in forget])
        rc, out = self.tap("Forget API key · abcd", event=self.menu_event(), source_message_id="$f")
        self.assertEqual(rc, 0, out)
        self.assertEqual([i["a"] for i in self.key_items()], [keys.key_id(KEY)])
        self.assertEqual(keys.forget(self.ws, self.cdir, keys.key_id(KEY))[0], False)


class KeyEdges(KeyBase):
    """The answers off the main path: each changes nothing it cannot say it changed."""

    def test_a_failed_box_post_closes_the_box(self):
        with mock.patch.object(acc, "_post", return_value={"status": "failed", "why": "no lane"}):
            rc, out = self.open_box()
        self.assertEqual((rc, out["say"]), (1, acc.KEY_NOT_SHOWN))
        self.assertFalse(list((self.ws / "state" / "claude-api-key-add").iterdir()))

    def test_cancel_twice_and_save_after_the_box_closed_take_nothing(self):
        self.open_box()
        card, eid = self.box()
        nonce = card["buttons"][1]["command"].rsplit(".", 1)[1]
        keys.end(self.ws, nonce)
        rc, out = self.tap("Cancel", event=eid, card_id=acc.KEY_CARD_ID, source_message_id="$c")
        self.assertEqual((rc, out["say"]), (0, acc.KEY_ENDED))
        self.open_box(tap="$k2")
        card, _ = self.box()
        keys.end(self.ws, card["buttons"][1]["command"].rsplit(".", 1)[1])
        rc, out = self.submit()
        self.assertEqual((rc, out["say"]), (1, keys.STALE))
        self.assertEqual(self.key_items(), [])

    def test_a_keychain_that_refuses_the_key_saves_nothing(self):
        self.open_box()
        with mock.patch.object(signins, "_write", side_effect=signins.KeychainError("it did not read back")):
            rc, out = self.submit()
        self.assertEqual((rc, out["say"]), (1, keys.NOT_KEPT))
        self.open_box(tap="$k2")
        with mock.patch.object(keys, "_write_index", side_effect=OSError("disk")):
            rc, out = self.submit(tap="$s2")
        self.assertEqual((rc, out["say"]), (1, keys.NOT_KEPT))
        self.assertEqual(self.key_items(), [], "an item with no list entry is taken back out")

    def test_a_name_that_looks_like_a_key_is_refused(self):
        self.assertIsNone(keys.parse(KEY + " sk-other"))
        self.assertEqual(keys.parse(KEY + "  My   key"), (KEY, "My key"))

    def test_status_lists_the_keys_with_no_key_text(self):
        self.add_key(KEY + " Work")
        self.use("API key · WXYZ · Work", "$u1")
        rc, out = self.run_(["status"])
        self.assertEqual(rc, 0)
        self.assertIn({"key": keys.PREFIX + keys.key_id(KEY), "label": "API key · WXYZ · Work", "current": True},
                      out["saved"])
        self.assertFalse([s for s in out["saved"] if s["current"] and not s["key"].startswith(keys.PREFIX)])

    def test_broken_lists_and_settings_change_nothing(self):
        (self.ws / "state" / "claude-api-keys.json").write_text("[]")
        self.assertEqual(keys.saved(self.ws), [])
        self.add_key(KEY)
        (self.cdir / "settings.json").write_text("[]")
        self.assertEqual(keys.use(self.ws, self.cdir, keys.key_id(KEY)), (False, keys.UNREADABLE))
        self.assertEqual(keys.use(self.ws, self.cdir, "0" * 16)[1], "That key is no longer saved here. " + keys.NOTHING)
        self.assertEqual(keys.forget(self.ws, self.cdir, "0" * 16), (False, "That key is no longer saved here."))
        self.assertIsNone(claude_account.api_key_helper(None))

    def test_old_or_stray_boxes_are_swept(self):
        base = self.ws / "state" / "claude-api-key-add"
        for name in ("0123456789abcdef", "not-a-box"):
            (base / name).mkdir(parents=True)
        self.assertEqual(keys.sweep(self.ws, now=10 ** 12), 2)
        self.assertEqual(list(base.iterdir()), [])


class KeyUseEdges(KeyBase):
    def setUp(self):
        super().setUp()
        self.add_key(KEY + " Work")
        self.kid = keys.key_id(KEY)

    def test_use_on_the_key_in_use_changes_nothing(self):
        self.use("API key · WXYZ · Work", "$u1")
        self.assertEqual(keys.use(self.ws, self.cdir, self.kid)[0], None)
        # A card posted in the same second as the switch's own fresh card gets an operation id of its own.
        with mock.patch.object(keys, "active", return_value=""), mock.patch.object(
                keys, "use", return_value=(None, "Already using API key · WXYZ · Work — nothing to change.")), \
                mock.patch.object(acc.ac, "send_key", lambda room, answering, now: answering or "later"):
            rc, out = self.use("API key · WXYZ · Work", "$u2")
        self.assertEqual((rc, out), (0, {"status": "say", "say": "You're already on API key · WXYZ · Work."}))

    def test_a_settings_write_that_fails_says_what_the_file_names(self):
        from result_publish import publish_text

        def other_writer(path, text, mode=0o600):
            Path(path).write_text(json.dumps(SETTINGS))

        def wrote_then_failed(path, text, mode=0o600):
            publish_text(path, text, mode=mode)
            raise OSError("fsync")
        with mock.patch("result_publish.publish_text", other_writer):
            ok, words = keys.use(self.ws, self.cdir, self.kid)
        self.assertEqual(ok, False)
        self.assertIn("the core's settings could not be written (OSError). " + keys.NOTHING, words)
        with mock.patch("result_publish.publish_text", wrote_then_failed):
            ok, words = keys.use(self.ws, self.cdir, self.kid)
        self.assertEqual(keys.in_use(self.cdir), self.kid, "the file names the key on readback")
        self.assertIs(ok, True, "the status agrees with the readback")
        self.assertTrue(words.startswith("Switched to API key · WXYZ · Work."))

    def test_a_failed_write_with_an_unreadable_readback_is_told_as_unknown(self):
        from result_publish import publish_text

        def wrote_then_broke(path, text, mode=0o600):
            publish_text(path, text, mode=mode)
            Path(path).write_text("{ torn")
            raise OSError("fsync")
        with mock.patch("result_publish.publish_text", wrote_then_broke):
            ok, words = keys.use(self.ws, self.cdir, self.kid)
        self.assertIs(ok, False)
        self.assertTrue(words.startswith(keys.UNCONFIRMED), words)
        self.assertNotIn(keys.NOTHING, words, "an unknown result is never told as nothing changed")
        with mock.patch.object(acc, "core_setup_token", return_value=True):
            self.post()
            card, unknown_event = self.fake.cards()[-1], self.menu_event()
            rc, out = self.run_(["status"])
        self.assertIn(acc.UNKNOWN_CREDENTIAL, card["text"])
        self.assertNotIn("setup token", card["text"])
        self.assertEqual(card["groups"][0]["rows"][0]["subtitle"], "Unknown")
        menu = suite.account_menu(card)
        self.assertFalse([i for i in menu if i["label"].endswith(acc.CURRENT_TAG)], "no account is named as in use")
        self.assertEqual((out["credential"], out["key"], out["words"]), ("unknown", "", acc.UNKNOWN_CREDENTIAL))
        self.assertFalse([e for e in out["saved"] if e["current"]])
        (self.cdir / "settings.json").write_text(json.dumps(SETTINGS))
        with mock.patch("result_publish.publish_text", wrote_then_broke):
            rc, out = self.tap("Use API key · WXYZ · Work", event=unknown_event, source_message_id="$u-unknown")
        self.assertEqual(rc, 1)
        self.assertTrue(out["say"].startswith(keys.UNCONFIRMED), out)
        card = self.fake.cards()[-1]
        self.assertEqual(card["state"], "info")
        self.assertIn("Not confirmed", json.dumps(card, ensure_ascii=False))

    def test_a_helper_whose_key_is_not_listed_is_still_named_as_an_api_key(self):
        self.use("API key · WXYZ · Work", "$u1")
        (self.ws / "state" / "claude-api-keys.json").unlink()
        self.post()
        card = self.fake.cards()[-1]
        rc, out = self.run_(["status"])
        self.assertIn(f"I'm using {acc.KEY_SHOWN}.", card["text"])
        self.assertEqual(card["groups"][0]["rows"][0]["subtitle"], acc.KEY_SHOWN)
        self.assertEqual((out["credential"], out["key"], out["shown"], out["words"]),
                         ("api_key", keys.PREFIX + self.kid, acc.KEY_SHOWN, f"I'm using {acc.KEY_SHOWN}."))

    def test_a_keychain_that_cannot_answer_switches_nothing(self):
        with mock.patch.object(signins, "_security", return_value=mock.Mock(returncode=51, stdout="")):
            ok, words = keys.use(self.ws, self.cdir, self.kid)
        self.assertEqual((ok, words), (False, "Couldn't switch: KeychainError. " + keys.NOTHING))
        self.assertNotIn("apiKeyHelper", self.settings())

    def test_a_helper_that_cannot_be_taken_out_is_said(self):
        self.use("API key · WXYZ · Work", "$u1")
        with mock.patch.object(keys, "leave", side_effect=OSError("read-only")):
            rc, out = self.use("bob@work.io", "$u2")
        self.assertEqual(rc, 1)
        self.assertIn("so sessions still use the API key", out["say"])
        self.assertEqual(keys.in_use(self.cdir), self.kid)

    def test_forget_with_the_active_key_unknown_deletes_nothing(self):
        self.use("API key · WXYZ · Work", "$u1")
        helper = keys.HELPER % self.kid
        for name, text in (("unparsable", '{"apiKeyHelper": "%s",}' % helper), ("not an object", "[]")):
            with self.subTest(name):
                (self.cdir / "settings.json").write_text(text)
                self.security_log.write_text("")
                self.assertEqual(keys.forget(self.ws, self.cdir, self.kid), (False, keys.UNKNOWN_USE))
                calls = [json.loads(x)[0] for x in self.security_log.read_text().splitlines()]
                self.assertNotIn("delete-generic-password", calls)
                self.assertEqual([i["a"] for i in self.key_items()], [self.kid])
        (self.cdir / "settings.json").chmod(0o000)
        try:
            self.assertEqual(keys.forget(self.ws, self.cdir, self.kid), (False, keys.UNKNOWN_USE))
        finally:
            (self.cdir / "settings.json").chmod(0o600)
        self.assertEqual(keys.forget(self.ws, None, self.kid), (False, keys.UNKNOWN_USE))
        self.assertEqual([i["a"] for i in self.key_items()], [self.kid])

    def test_an_api_key_on_an_account_with_a_setup_token_is_named_as_the_key(self):
        with mock.patch.object(acc, "core_setup_token", return_value=True):
            self.post()
            self.assertIn("on its setup token rather than its sign-in", self.fake.cards()[-1]["text"])
            self.use("API key · WXYZ · Work", "$u1")
            self.post()
            text = self.fake.cards()[-1]["text"]
            rc, out = self.run_(["status"])
        self.assertIn("I'm using API key · WXYZ · Work.", text)
        self.assertNotIn("setup token", text)
        self.assertEqual((out["credential"], out["key"], out["words"]),
                         ("api_key", keys.PREFIX + self.kid, "I'm using API key · WXYZ · Work."))
        self.assertEqual(acc.in_use_words({"runtime": "claude", "signed_in": True, "shown": "API key · WXYZ",
                                           "credential": "api_key"}), "I'm using API key · WXYZ.")

    def test_forget_that_cannot_finish_says_so(self):
        with mock.patch.object(keys, "_write_index", side_effect=OSError("disk")):
            ok, words = keys.forget(self.ws, self.cdir, self.kid)
        self.assertEqual(ok, False)
        self.assertIn("Tap Forget again to tidy it.", words)
        self.add_key(KEY + " Work", tap="2")
        with mock.patch.object(signins, "_delete", side_effect=signins.KeychainError("security exited 1")):
            self.assertEqual(keys.forget(self.ws, self.cdir, self.kid),
                             (False, "Couldn't forget that key (KeychainError). It is still saved."))


class QuotaOnApiKey(unittest.TestCase):
    """While the core's folder names an API key helper, no 5-hour or 7-day window speaks for it."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws, self.cdir = Path(tmp.name) / "ws", Path(tmp.name) / "core"
        (self.ws / "state").mkdir(parents=True)
        self.cdir.mkdir()
        self.rec = {"source": qa.STATUSLINE_SOURCE, "account": "acct-core", "limit_state": "allowed",
                    "utilization_5h": 0.0, "utilization_7d": 0.0, "last_checked": "2026-11-20T12:00:00.000Z",
                    "headers": {"anthropic-ratelimit-unified-status": "allowed"}}
        (self.ws / "state" / "quota-state.json").write_text(json.dumps(self.rec))
        for target, value in (("core_config_dir", str(self.cdir)), ("core_account", "acct-core")):
            p = mock.patch.object(claude_account, target, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(qs, "_core_account", return_value="acct-core")
        p.start()
        self.addCleanup(p.stop)

    def on_key(self):
        (self.cdir / "settings.json").write_text(json.dumps({"apiKeyHelper": keys.HELPER % ("0" * 16)}))

    def test_the_subscription_reads_as_before_without_a_helper(self):
        self.assertIsNotNone(qa.trusted_record(self.rec))
        self.assertEqual(qa.core_current_account(), "acct-core")
        self.assertEqual(qs.read(self.ws, now=1795176000.0)["five_hour"]["used_pct"], 0.0)

    def test_on_an_api_key_every_reader_has_nothing(self):
        self.on_key()
        self.assertTrue(qa.core_on_api_key())
        self.assertIsNone(qa.core_current_account(self.ws))
        self.assertIsNone(qa.trusted_record(self.rec))
        self.assertIsNone(qa.trusted_record(dict(self.rec, source="proxy")))
        self.assertIsNone(qa.record_for_account(dict(self.rec, source="proxy", account=None), None))
        self.assertIsNone(qs.read(self.ws, now=1795176000.0), "no block, so the sidebar shows nothing, not 0%")

    def test_settings_that_cannot_be_read_leave_the_sign_in_deciding(self):
        with mock.patch.object(claude_account, "core_uses_api_key", side_effect=OSError("unreadable")):
            self.assertFalse(qa.core_on_api_key())

    def test_read_quota_says_there_is_no_limit_and_prints_no_number(self):
        self.on_key()
        spec = importlib.util.spec_from_file_location(
            "read_quota_t", ROOT / "skills" / "quota-tracker" / "scripts" / "read-quota.py")
        rq = importlib.util.module_from_spec(spec)
        import workspace_default
        with mock.patch.object(workspace_default, "resolve_workspace", return_value=self.ws):
            spec.loader.exec_module(rq)
        for argv, want in ((["--json"], {"status": "api_key", "available": True, "api_key": True}), ([], None)):
            out = io.StringIO()
            with mock.patch.object(sys, "argv", ["read-quota.py", *argv]), contextlib.redirect_stdout(out):
                rq.main()
            if want is not None:
                self.assertEqual(json.loads(out.getvalue()), want)
            else:
                self.assertIn("no 5-hour or 7-day limit", out.getvalue())
            self.assertNotIn("%", out.getvalue())


if __name__ == "__main__":
    unittest.main()
