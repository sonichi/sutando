#!/usr/bin/env python3
"""A Codex core's "Add API key…" (skills/account-switch/scripts/codex_api_keys.py).

- The tap shows the same sealed box as a Claude core's, under its own card id; the sealed OpenAI key is saved in
  the (fake) Keychain and the index keeps only its last four characters and the owner's name. An Anthropic key,
  text that is not a key, and a value sealed for the Claude core's box are refused or dropped unread.
- "Use" on a key is a Codex switch: the ChatGPT sign-in in use is saved first, `codex login --with-api-key` gets
  the key on stdin under the core's CODEX_HOME, the core restarts, and the outcome is checked in auth.json. A
  restart that did not happen puts the previous sign-in back; a key saved here counts as a sign-in to switch back
  from. "Forget" removes a key not in use, and keeps one when the core's auth.json can't be read.
- The key is never on an argv, in an output, a card, the log, the audit or any file but the fake Keychain and
  Codex's own auth.json.

Fakes: `security` and `codex` on PATH, the Action call, the core's row, the restart.
Run: python3 tests/account-card-codex-api-key.test.py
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
import tempfile
import stat
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("account_card_suite", ROOT / "tests" / "account-card.test.py")
suite = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(suite)
acc, ac = suite.acc, suite.ac
keys, codex_keys = acc.api_keys, acc.codex_keys

from ag2_sparrow import card_input, card_seal  # noqa: E402

import codex_account  # noqa: E402

KEY = "sk-proj-SECRETbody" + "q7Zr" * 20 + "-WXYZ"
KEY2 = "sk-proj-OTHERbody" + "m3Kp" * 20 + "_abcd"
ANTHROPIC = "sk-ant-api03-ANTbody" + "z9Yx" * 20 + "-QRST"
SECRETS = ("SECRETbody", "OTHERbody", "ANTbody")

# A stand-in for `codex login --with-api-key`: the key from stdin into $CODEX_HOME/auth.json, as codex-cli 0.166
# writes it. `refuse` beside this script makes it exit 1; `elsewhere` makes it succeed and write nothing.
FAKE_CODEX = r'''#!/usr/bin/env python3
import json, os, sys
HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "codex-argv.log"), "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "home": os.environ.get("CODEX_HOME"),
                        "env_key": "OPENAI_API_KEY" in os.environ}) + "\n")
if sys.argv[1:] != ["login", "--with-api-key"]:
    sys.exit(2)
key = sys.stdin.readline().strip()
print("Reading API key from stdin...")
if os.path.exists(os.path.join(HERE, "refuse")):
    sys.exit(1)
if not os.path.exists(os.path.join(HERE, "elsewhere")):
    path = os.path.join(os.environ["CODEX_HOME"], "auth.json")
    fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"auth_mode": "apikey", "OPENAI_API_KEY": key}, f)
    os.replace(path + ".tmp", path)
print("API key saved.")
'''

try:
    import cryptography  # noqa: F401
    HAS_SEAL = True
except ImportError:
    HAS_SEAL = False


@unittest.skipUnless(HAS_SEAL, "no `cryptography`: no sealed box can be made, and begin() refuses with NO_SEAL")
class CodexKeyBase(suite.Base):
    """A Codex core signed in as A (ChatGPT), its sign-in saved in the desktop's store."""

    def setUp(self):
        super().setUp()
        self.bin = self.keychain.parent / "bin"
        fake = self.bin / "codex"
        fake.write_text(FAKE_CODEX)
        fake.chmod(0o700)
        self.codex_log = self.bin / "codex-argv.log"
        patch = mock.patch.object(codex_account, "launch_path", lambda repo=None: os.environ["PATH"])
        patch.start()
        self.addCleanup(patch.stop)
        env = mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-from-the-environment-not-this-one"})
        env.start()
        self.addCleanup(env.stop)
        self.signed_in(suite.A)

    def menu_event(self):
        return f"$card{max(i for i, c in enumerate(self.fake.cards()) if c['id'] == acc.CARD_ID) + 1}"

    def open_box(self, tap="$k"):
        self.post()
        return self.tap(acc.KEY_WORDS, event=self.menu_event(), source_message_id=tap)

    def box(self):
        i = max(i for i, c in enumerate(self.fake.cards()) if c["id"] == acc.CODEX_KEY_CARD_ID and c.get("input"))
        return self.fake.cards()[i], f"$card{i + 1}"

    def submit(self, value=KEY, *, binding=None, tap="$save"):
        card, eid = self.box()
        click = {"card_id": acc.CODEX_KEY_CARD_ID, "action": acc.SAVE_KEY_WORDS}
        v = card_seal.seal(card["input"]["seal"]["key"], value,
                           binding or card_seal.binding(acc.CODEX_KEY_CARD_ID, acc.SAVE_KEY_WORDS))
        click["input_ref"] = card_input.put(self.ws / "state", {keys.KEY_INPUT: v}, click)
        return self.tap(acc.SAVE_KEY_WORDS, event=eid, card_id=acc.CODEX_KEY_CARD_ID, card_click=json.dumps(click),
                        source_message_id=tap)

    def add_key(self, value=KEY, tap="1"):
        self.open_box(tap="$k" + tap)
        return self.submit(value, tap="$save" + tap)

    def key_items(self):
        try:
            items = json.loads(self.keychain.read_text())
        except (OSError, ValueError):
            return []
        return [i for i in items if i["s"] == codex_keys.SERVICE]

    def use(self, label, tap):
        self.post()
        rc, out = self.tap("Use " + label, event=self.menu_event(), source_message_id=tap)
        if out.get("status") == "started":
            argv = self.launch.calls[-1][0]
            self.attempt, self.key = argv[argv.index("--attempt") + 1], argv[argv.index("--key") + 1]
        return rc, out

    def switch(self):
        return self.run_(["switch", "--room", suite.DM, "--key", self.key, "--attempt", self.attempt])

    def tearDown(self):
        seen = "".join(self.outputs) + json.dumps([c[1] for c in self.fake.calls]) + json.dumps(dict(os.environ))
        seen += json.dumps([c[0] for c in self.launch.calls])
        for path in self.ws.rglob("*"):
            if path.is_file():
                seen += path.read_text(errors="replace")
        for log in (self.security_log, self.codex_log):
            seen += log.read_text() if log.exists() else ""
        self.assertFalse([s for s in SECRETS + (KEY.encode().hex()[:40],) if s in seen],
                         "a key reached an output, a card, the log, the audit, an argv or a workspace file")
        super().tearDown()


class AddKey(CodexKeyBase):
    def test_the_card_offers_a_key_and_the_sealed_key_is_saved_only_in_the_keychain(self):
        self.post()
        self.assertIn("Add API key…", [i["label"] for i in suite.account_menu(self.fake.cards()[-1])])
        rc, out = self.open_box()
        self.assertEqual((rc, out["status"]), (0, "started"))
        card, _ = self.box()
        self.assertIsNone(ac.problem(card))
        self.assertEqual((card["input"]["label"], card["input"]["seal"]["alg"]), ("OpenAI API key", card_seal.ALG))
        self.assertIn("using it restarts the core", card["text"])
        rc, out = self.submit(KEY + " Work")
        self.assertEqual((rc, out["status"]), (0, "done"), out)
        self.assertEqual(out["say"], "Saved API key · WXYZ · Work. It's not in use yet.")
        kid = codex_keys.key_id(KEY)
        self.assertEqual(self.key_items(), [{"s": codex_keys.SERVICE, "a": kid, "p": KEY}])
        index = self.ws / "state" / "codex-api-keys.json"
        self.assertEqual(stat.S_IMODE(index.stat().st_mode), 0o600)
        self.assertEqual({k: v for k, v in json.loads(index.read_text())["keys"][kid].items() if k != "at"},
                         {"last4": "WXYZ", "name": "Work"})
        self.assertFalse((self.ws / "state" / "claude-api-keys.json").exists(), "the Claude core's keys apart")
        self.assertEqual(self.live(), suite.A, "saving switches nothing")
        self.assertFalse(self.codex_log.exists(), "Codex is not asked to log in by a save")
        self.assertIn("Use API key · WXYZ · Work", [i["reply"] for i in suite.account_menu(self.fake.cards()[-1])])

    def test_an_anthropic_key_and_text_that_is_no_key_are_refused(self):
        for i, value in enumerate((ANTHROPIC, "hello there", "sk-short")):
            with self.subTest(value=value[:6]):
                self.open_box(tap=f"$k{i}")
                rc, out = self.submit(value, tap=f"$s{i}")
                self.assertEqual((rc, out["say"]), (1, codex_keys.BAD))
        self.assertEqual(self.key_items(), [])

    def test_a_value_sealed_for_the_claude_cores_box_is_dropped_unread(self):
        self.open_box()
        rc, out = self.submit(binding=card_seal.binding(acc.KEY_CARD_ID, acc.SAVE_KEY_WORDS))
        self.assertEqual((rc, out["say"]), (1, codex_keys.UNSEALED))
        self.assertEqual(self.key_items(), [])
        self.assertFalse(list((self.ws / "state" / "claude-api-key-add").iterdir()), "the box is closed")


class UseKey(CodexKeyBase):
    def setUp(self):
        super().setUp()
        self.add_key(KEY + " Work")
        self.kid = codex_keys.key_id(KEY)

    def test_use_logs_codex_in_with_the_key_on_stdin_then_restarts(self):
        rc, out = self.use("API key · WXYZ · Work", "$u1")
        self.assertEqual((rc, out["status"]), (0, "started"), out)
        self.assertIn("It restarts once this turn has finished", out["say"])
        self.assertEqual(self.key, keys.PREFIX + self.kid)
        rc, out = self.switch()
        self.assertEqual((rc, out["outcome"]), (0, "done"), out)
        self.assertEqual(out["restart"], "requested")
        self.assertIn("Saved login verified: the core's Codex sign-in file holds API key · WXYZ · Work.", out["say"])
        self.assertEqual(json.loads(self.live()), {"auth_mode": "apikey", "OPENAI_API_KEY": KEY})
        self.assertEqual(stat.S_IMODE((self.home / "auth.json").stat().st_mode), 0o600)
        self.assertEqual(json.loads(self.restarts[0])["OPENAI_API_KEY"], KEY, "logged in before the restart")
        calls = [json.loads(x) for x in self.codex_log.read_text().splitlines()]
        self.assertEqual(calls, [{"argv": ["login", "--with-api-key"], "home": str(self.home), "env_key": False}])
        self.assertTrue((self.store / f"{suite.key_of('acct-a')}.json").exists(), "the ChatGPT sign-in stays saved")
        self.post()
        card = self.fake.cards()[-1]
        self.assertIn("I'm using API key · WXYZ · Work.", card["text"])
        self.assertEqual(card["groups"][0]["rows"][0]["subtitle"], "API key · WXYZ · Work")
        audit = (self.ws / "state" / "recovery" / "audit.jsonl").read_text()
        self.assertIn(f"switch_account:apikey-{self.kid}", audit)

    def test_from_a_saved_key_back_to_the_chatgpt_account(self):
        self.use("API key · WXYZ · Work", "$u1")
        self.switch()
        rc, out = self.use("alice@example.com", "$u2")
        self.assertEqual((rc, out["status"]), (0, "started"), out)
        rc, out = self.switch()
        self.assertEqual((rc, out["outcome"]), (0, "done"), out)
        self.assertEqual(self.live(), suite.A)
        self.post()
        self.assertIn("Use API key · WXYZ · Work", [i["reply"] for i in suite.account_menu(self.fake.cards()[-1])])

    def test_a_restart_that_did_not_happen_puts_the_chatgpt_sign_in_back(self):
        self.restart_rc = 4
        self.use("API key · WXYZ · Work", "$u1")
        rc, out = self.switch()
        self.assertEqual((rc, out["outcome"]), (1, "error"))
        self.assertEqual(self.live(), suite.A)
        self.assertIn("I'm still signed in as alice@example.com", out["say"])

    def test_a_login_codex_refuses_or_keeps_elsewhere_changes_nothing(self):
        for marker, why in (("refuse", "Codex's login refused it (exit 1)"),
                            ("elsewhere", "Codex didn't keep the key in its sign-in file")):
            with self.subTest(marker):
                (self.bin / marker).write_text("")
                self.restarts.clear()
                self.use("API key · WXYZ · Work", f"$u-{marker}")
                rc, out = self.switch()
                self.assertEqual((rc, out["outcome"]), (1, "error"))
                self.assertIn(why, out["say"])
                self.assertEqual((self.live(), self.restarts), (suite.A, []))
                (self.bin / marker).unlink()

    def test_a_key_gone_from_the_keychain_is_not_used(self):
        self.keychain.write_text("[]")
        self.use("API key · WXYZ · Work", "$u1")
        rc, out = self.switch()
        self.assertEqual((rc, out["outcome"]), (1, "error"))
        self.assertIn("its key is no longer in this Mac's Keychain", out["say"])
        self.assertEqual((self.live(), self.restarts), (suite.A, []))
        self.assertFalse(self.codex_log.exists())

    def test_an_unreadable_sign_in_file_is_never_switched_from(self):
        self.post()
        event = self.menu_event()
        (self.home / "auth.json").write_text("{not json")
        rc, out = self.tap("Use API key · WXYZ · Work", event=event, source_message_id="$u1")
        self.assertEqual((rc, out["say"]), (2, acc.UNKNOWN_CODEX_CREDENTIAL))
        self.assertEqual(self.launch.calls, [])
        self.post()
        self.assertIn(acc.UNKNOWN_CODEX_CREDENTIAL, self.fake.cards()[-1]["text"])

    def test_an_api_key_codex_was_given_elsewhere_is_still_never_replaced(self):
        other = json.dumps({"auth_mode": "apikey", "OPENAI_API_KEY": KEY2})
        self.use("API key · WXYZ · Work", "$u1")
        self.signed_in(other)
        rc, out = self.switch()
        self.assertEqual((rc, out["outcome"]), (1, "error"))
        self.assertIn("an API key I don't keep", out["say"])
        self.assertEqual((self.live(), self.restarts), (other, []))


class ForgetKey(CodexKeyBase):
    def setUp(self):
        super().setUp()
        self.add_key(KEY + " Work")
        self.add_key(KEY2, tap="2")
        self.kid = codex_keys.key_id(KEY)

    def forget_items(self):
        rows = self.fake.cards()[-1]["groups"][0]["rows"]
        row = next(r for r in rows if r["title"] == acc.FORGET_ROW)
        return row["actions"][0]["items"]

    def test_forget_removes_a_key_not_in_use_and_only_keys_are_offered(self):
        self.post()
        items = self.forget_items()
        self.assertEqual([i["label"] for i in items], ["Forget API key · WXYZ · Work", "Forget API key · abcd"])
        self.assertIn("Using it again needs the key pasted again.", items[0]["confirm"])
        rc, out = self.tap("Forget API key · WXYZ · Work", event=self.menu_event(), source_message_id="$f1")
        self.assertEqual((rc, out["status"]), (0, "done"), out)
        self.assertEqual([i["a"] for i in self.key_items()], [codex_keys.key_id(KEY2)])
        self.assertEqual(self.live(), suite.A)

    def test_the_key_in_use_or_an_unreadable_sign_in_file_keeps_the_key(self):
        self.post()
        event = self.menu_event()
        for text, words in ((json.dumps({"auth_mode": "apikey", "OPENAI_API_KEY": KEY}), "is in use, so I kept it"),
                            ("{not json", codex_keys.UNKNOWN_USE)):
            with self.subTest(words=words[:12]):
                self.signed_in(text)
                rc, out = self.tap("Forget API key · WXYZ · Work", event=event, source_message_id=f"$f-{words[:4]}")
                self.assertEqual(rc, 1, out)
                self.assertIn(words, out["say"])
                self.assertEqual(len(self.key_items()), 2)



class Edges(CodexKeyBase):
    """The refusals between the paths above: each changes nothing and names why."""

    def setUp(self):
        super().setUp()
        self.add_key(KEY + " Work")
        self.kid = codex_keys.key_id(KEY)

    def test_a_forget_tap_not_offered_or_already_acted_on(self):
        self.post()
        event = self.menu_event()
        label = "Forget API key · WXYZ · Work"
        with contextlib.redirect_stdout(io.StringIO()):
            rc = acc.codex_forget(self.ws, {"reply_to_event": "$another-card"}, keys.PREFIX + self.kid, 0.0)
        self.assertEqual(rc, 2, "a key that card did not offer")
        self.assertEqual(self.tap(label, event=event, source_message_id="$f1")[1]["status"], "done")
        rc, out = self.tap(label, event=event, source_message_id="$f1")
        self.assertEqual((rc, out["say"]), (2, acc.GONE), "the key is gone after the first forget")

    def test_codex_forget_directly(self):
        self.post()
        event = self.menu_event()
        hdr = {"source_message_id": "$d1", "reply_to_event": event, "channel_id": suite.DM}
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)
        with mock.patch.object(acc, "take_tap", side_effect=OSError("ro")):
            self.assertEqual(acc.codex_forget(self.ws, hdr, keys.PREFIX + self.kid, 0.0, core=suite.CORE,
                                              execute=self.fake.execute), 1)
        with mock.patch.object(acc, "take_tap", return_value=False):
            self.assertEqual(acc.codex_forget(self.ws, hdr, keys.PREFIX + self.kid, 0.0, core=suite.CORE,
                                              execute=self.fake.execute), 0)
        with mock.patch.object(acc, "codex_home", side_effect=codex_account.NoHome("no")), \
                mock.patch.dict(os.environ, {"CODEX_HOME": ""}):
            self.assertEqual(acc.codex_forget(self.ws, dict(hdr, source_message_id="$d2"), keys.PREFIX + self.kid,
                                              0.0, core=suite.CORE, execute=self.fake.execute), 1)
        self.assertEqual(len(self.key_items()), 1, "an unknown home keeps the key")

    def test_a_switch_to_a_key_no_longer_saved_or_with_nowhere_to_save_the_sign_in(self):
        self.assertEqual(acc.do_switch(self.ws, keys.PREFIX + "0" * 16, restart=self.restart)[0], "error")
        with mock.patch.object(acc, "store_dir", return_value=None), \
                mock.patch.object(acc, "store_unsettled", return_value=False):
            state, words = acc.do_switch(self.ws, keys.PREFIX + self.kid, restart=self.restart)
        self.assertEqual(state, "error")
        self.assertIn("nowhere on this computer to save", words)
        self.assertEqual((self.live(), self.restarts), (suite.A, []))

    def test_a_sign_in_file_not_holding_the_key_after_the_restart_is_an_error(self):
        for written, words in ((suite.A, "But its saved login is not API key · WXYZ · Work"),
                               ("{not json", "I can't read its saved login back")):
            with self.subTest(words[:10]):
                self.signed_in(suite.A)
                self.restart_writes = written
                state, said = acc.do_switch(self.ws, keys.PREFIX + self.kid, restart=self.restart,
                                            ready=self.ready, live=self.live_account)
                self.assertEqual(state, "error")
                self.assertIn(words, said)

    def test_a_lookup_copies_no_sign_in_file_that_names_an_api_key(self):
        auth = self.home / "auth.json"
        for content, ok in ((None, True), (json.dumps({"OPENAI_API_KEY": None, "tokens": {}}), True),
                            (json.dumps({"OPENAI_API_KEY": KEY}), False), ('{"OPENAI_API_KEY": "sk-', False),
                            ("tok-a", False), ("dir", False)):
            with self.subTest(content=str(content)[:12]):
                if auth.is_dir():
                    auth.rmdir()
                auth.unlink(missing_ok=True)
                if content == "dir":
                    auth.mkdir()
                elif content is not None:
                    auth.write_text(content)
                self.assertEqual(codex_account.copyable(self.home), ok)
        auth.rmdir()
        auth.write_text(json.dumps({"OPENAI_API_KEY": KEY}))
        with mock.patch.object(codex_account, "_copy_into") as copy:
            self.assertIsNone(codex_account.from_app_server(self.home))
        copy.assert_not_called()
        self.signed_in(suite.A)

    def test_active_and_login_refuse_what_they_cannot_read_or_run(self):
        (self.home / "auth.json").unlink()
        self.assertEqual(codex_keys.active(self.home), "")
        (self.home / "auth.json").mkdir()
        self.assertIsNone(codex_keys.active(self.home))
        self.assertIsNone(codex_keys.active(None))
        (self.home / "auth.json").rmdir()
        (self.home / "auth.json").write_text("[]")
        self.assertIsNone(codex_keys.active(self.home))
        with mock.patch.object(codex_keys.signins, "_read", side_effect=codex_keys.signins.KeychainError("x")):
            with self.assertRaisesRegex(keys.Refused, "Keychain didn't give its key"):
                codex_keys.login(self.home, self.kid)
        with mock.patch.object(codex_account, "launch_path", lambda repo=None: str(self.home)):
            with self.assertRaisesRegex(keys.Refused, "Codex isn't installed"):
                codex_keys.login(self.home, self.kid)
        with self.assertRaisesRegex(keys.Refused, "could not run"):
            codex_keys.login(self.home, self.kid, run=mock.Mock(side_effect=OSError("x")))



class NoCopy(CodexKeyBase):
    """The real readers, not stand-ins: the card's account lookup and the switch's check. An app-server lookup
    copies `auth.json` into a scratch home, so a key there would be a second plaintext copy."""

    def real(self, argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = acc.main(["--workspace", str(self.ws)] + argv, core=suite.CORE, popen=self.launch,
                          run=self.claude_run, execute=lambda *a, **k: self.fake.execute(*a, **k),
                          codex_read=codex_account.read, restart=self.restart, sleep=lambda s: None,
                          ready=self.ready, live=acc.live_account)
        self.outputs.append(out.getvalue())
        return rc, json.loads(out.getvalue())

    def test_no_file_but_the_cores_auth_json_ever_holds_the_key(self):
        root = self.keychain.parent
        scratch = root / "scratch-tmp"
        scratch.mkdir()
        copies, real_rmtree = [], shutil.rmtree

        def rmtree(path, *a, **k):   # a scratch home is looked at before it is removed
            copies.extend(f for f in Path(path).rglob("*") if f.is_file() and "SECRETbody" in f.read_text(errors="replace"))
            return real_rmtree(path, *a, **k)
        for target, name, value in ((tempfile, "tempdir", str(scratch)), (shutil, "rmtree", rmtree)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.add_key(KEY + " Work")
        self.real(["post", "--room", suite.DM])
        event = self.menu_event()
        self.tap("Use API key · WXYZ · Work", event=event, source_message_id="$u1")
        argv = self.launch.calls[-1][0]
        rc, out = self.real(["switch", "--room", suite.DM, "--key", argv[argv.index("--key") + 1],
                             "--attempt", argv[argv.index("--attempt") + 1]])
        self.assertEqual((rc, out["outcome"]), (0, "done"), out)
        rc, out = self.real(["post", "--room", suite.DM])
        self.assertEqual(rc, 0, out)
        self.assertIn("I'm using API key · WXYZ · Work.", self.fake.cards()[-1]["text"])
        self.real(["status"])
        held = [f for f in root.rglob("*") if f.is_file() and "SECRETbody" in f.read_text(errors="replace")]
        self.assertEqual((copies, sorted(held)), ([], sorted([self.home / "auth.json", self.keychain])),
                         "the key is only in the core's auth.json and the (fake) Keychain")

    def test_a_sign_in_that_changes_during_a_lookup_never_puts_the_key_in_the_scratch_home(self):
        copied, real_rmtree, real_snapshot = [], shutil.rmtree, codex_account.snapshot

        def rmtree(path, *a, **k):
            target = Path(path) / "auth.json"
            copied.append(target.read_bytes() if target.exists() else None)
            return real_rmtree(path, *a, **k)

        def snapshot(home):   # the owner's switch lands between the check and the copy
            files = real_snapshot(home)
            (Path(home) / "auth.json").write_text(json.dumps({"auth_mode": "apikey", "OPENAI_API_KEY": KEY}))
            return files
        with mock.patch.object(shutil, "rmtree", rmtree), mock.patch.object(codex_account, "snapshot", snapshot):
            codex_account.from_app_server(self.home)
        self.assertEqual(copied, [suite.A.encode()], "the copy is the bytes that were checked")
        for raw in (b"tok-a", b"\xff", b"[1]", b'{"OPENAI_API_KEY": "sk-x"}'):
            with self.subTest(raw=raw):
                (self.home / "auth.json").write_bytes(raw)
                self.assertIsNone(codex_account.snapshot(self.home), "unclassifiable or a key: not copied")
        self.signed_in(suite.A)


class FailedRestore(CodexKeyBase):
    def test_a_login_that_wrote_then_failed_with_no_restore_is_unconfirmed_everywhere(self):
        self.add_key(KEY + " Work")
        self.use("API key · WXYZ · Work", "$u1")

        def login(home, kid):   # changed the sign-in file, then failed
            (home / "auth.json").write_text(json.dumps({"auth_mode": "apikey", "OPENAI_API_KEY": KEY}))
            raise keys.Refused("Codex's login refused it (exit 1)")
        with mock.patch.object(codex_keys, "login", login), \
                mock.patch.object(acc, "_restore", side_effect=OSError("ro")):
            rc, out = self.switch()
        self.assertEqual((rc, out["outcome"], out["verified"], out["restart"]), (1, "unconfirmed", None, "not-requested"))
        self.assertIn("I can't confirm your previous sign-in is back", out["say"])
        self.assertNotIn("still signed in", out["say"])
        self.assertEqual(self.restarts, [], "no restart on a sign-in file in an unknown state")
        card = self.fake.cards()[-1]
        self.assertEqual((card["id"], card["state"], card["header"]["status"]["label"], card["text"]),
                         (acc.NOTE_ID, "info", "Not confirmed", out["say"]))
        lines = [json.loads(x) for x in (self.ws / "state" / "recovery" / "audit.jsonl").read_text().splitlines()]
        ends = [x for x in lines if x["action_id"].startswith("switch_account_outcome:")]
        self.assertEqual([(x["action_id"], x["outcome"]) for x in ends],
                         [(f"switch_account_outcome:{self.key}", "unknown")])
        self.signed_in(suite.A)


if __name__ == "__main__":
    unittest.main()
