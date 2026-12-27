#!/usr/bin/env python3
"""One store of saved sign-ins per runtime, the engine's, on every install (skills/account-switch).

- codex_signins: a Codex `auth.json` is kept in the Keychain in parts (larger than one `security -i` line),
  read back whole before the index names it; save, list, read, forget; a failed write keeps the old copy.
- codex_signins.import_desktop: the desktop's `<key>.json` files are added (a file under an earlier
  workspace-only key adds an alias), a file that names no account is left and reported, a copy this store
  already holds is not written again, and `retire` moves only files whose sign-in reads back here.
- claude_signins.import_desktop: each desktop Keychain copy goes under the account its token is (the profile
  answer, else the desktop's kept identity); one email in two organisations keeps two copies; a copy already
  saved (by fingerprint) or a working saved copy of that account is not replaced, a dead one is; a copy with
  no sign-in or no identity is left; `retire` leaves the desktop's index with only what was left.
- Both command lines print JSON with no secret in it.

Fakes: `security` on PATH (account-card.test.py's), the profile endpoint. No network, no real Keychain.

Run: python3 tests/account-signins-one-store.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import contextlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("account_card_suite", ROOT / "tests" / "account-card.test.py")
suite = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(suite)

import claude_signins as cs  # noqa: E402 - on the path through the suite's account_card import
import codex_signins as xs  # noqa: E402

BIG = json.loads(suite.A)
BIG["tokens"]["access_token"] = "tok-SECRET-" + "x" * 5000  # a real auth.json is several kB
BIG = json.dumps(BIG, indent=2) + "\n"
API_KEY_AUTH = json.dumps({"OPENAI_API_KEY": "sk-not-a-chatgpt-sign-in"})


class Keychain(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.ws, self.app = root / "ws", root / "app"
        self.ws.mkdir()
        self.app.mkdir()
        self.keychain, self.log = root / "keychain.json", root / "security.log"
        (root / "bin").mkdir()
        fake = root / "bin" / "security"
        fake.write_text(suite.FAKE_SECURITY % (str(self.keychain), str(self.log)))
        fake.chmod(0o700)
        env = mock.patch.dict(os.environ, {"PATH": f"{root / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}"})
        env.start()
        self.addCleanup(env.stop)

    def items(self):
        return json.loads(self.keychain.read_text()) if self.keychain.exists() else []

    def put_item(self, service, secret, account="me"):
        items = [i for i in self.items() if i["s"] != service] + [{"s": service, "a": account, "p": secret}]
        self.keychain.write_text(json.dumps(items))

    def drop_item(self, service, account=None):
        self.keychain.write_text(json.dumps([i for i in self.items()
                                             if i["s"] != service or account not in (None, i["a"])]))

    def freeze(self, service):
        """From here on the stand-in says that it wrote `service`'s item and keeps the old one."""
        (self.keychain.parent / "keychain.json.frozen").write_text(service)

    def no_secret_in_files(self, *secrets):
        for path in self.ws.rglob("*"):
            if path.is_file():
                text = path.read_text(errors="replace")
                for s in secrets:
                    self.assertNotIn(s, text, f"{path.name} holds a secret")
        argv = self.log.read_text() if self.log.exists() else ""
        for s in secrets:
            self.assertNotIn(s, argv, "a secret on an argv")


class CodexStore(Keychain):
    def test_a_large_sign_in_is_kept_in_parts_and_read_back_whole(self):
        self.assertTrue(xs.save_current(self.ws, BIG))
        key, label = xs.identity(BIG)
        entry = xs._index(self.ws)[key]
        self.assertGreater(entry["parts"], 1)
        self.assertEqual(xs.auth_of(self.ws, key), BIG)
        self.assertEqual(xs.saved(self.ws, key), [{"key": key, "label": label, "current": True}])
        self.assertFalse(xs.save_current(self.ws, BIG), "the same sign-in is not written again")
        self.no_secret_in_files("tok-SECRET-")

    def test_a_new_copy_replaces_the_old_parts_and_a_failed_write_keeps_the_old_copy(self):
        xs.save_current(self.ws, suite.A)
        key = xs.identity(suite.A)[0]
        first = xs._index(self.ws)[key]["gen"]
        newer = suite.auth("alice@example.com", "plus", "acct-a", "tok-SECRET-newer")
        self.assertTrue(xs.save_current(self.ws, newer))
        self.assertEqual(xs.auth_of(self.ws, key), newer)
        self.assertFalse([i for i in self.items() if i["a"].startswith(f"{key}.{first}.")], "old parts removed")
        self.freeze(xs.SAVED_SERVICE)
        with self.assertRaises(xs.NotSaved):
            xs.save_current(self.ws, suite.auth("alice@example.com", "plus", "acct-a", "tok-SECRET-third"))
        self.assertEqual(xs.auth_of(self.ws, key), newer, "the copy it was replacing is kept")

    def test_an_api_key_is_not_a_saved_account_and_forget_keeps_the_one_in_use(self):
        self.assertFalse(xs.save_current(self.ws, API_KEY_AUTH))
        xs.save_current(self.ws, suite.A)
        xs.save_current(self.ws, suite.B)
        a, b = xs.identity(suite.A)[0], xs.identity(suite.B)[0]
        self.assertEqual(xs.forget(self.ws, a, current_key=a)[0], False)
        self.assertEqual(xs.forget(self.ws, b, current_key=a)[0], True)
        self.assertIsNone(xs.auth_of(self.ws, b))
        self.assertFalse([i for i in self.items() if i["a"].startswith(b)])

    def test_use_saves_the_sign_in_there_first_and_refuses_what_it_cannot_put_back(self):
        home, other = self.ws / "codex-home", self.ws / "other-home"
        home.mkdir()
        other.mkdir()
        xs.save_current(self.ws, suite.B)
        (home / "auth.json").write_text(suite.A)
        b = xs.identity(suite.B)[0]
        self.assertEqual(xs.use_saved(self.ws, b, home, homes=[])[0], True)
        self.assertEqual((home / "auth.json").read_text(), suite.B)
        self.assertEqual(xs.auth_of(self.ws, xs.identity(suite.A)[0]), suite.A, "the account left is saved")
        (other / "auth.json").write_text(suite.A)
        ok, words = xs.use_saved(self.ws, xs.identity(suite.A)[0], home, homes=[other])
        self.assertFalse(ok)
        self.assertIn("Nothing changed.", words)
        (home / "auth.json").write_text(API_KEY_AUTH)
        self.assertEqual(xs.use_saved(self.ws, b, home, homes=[])[0], False)
        self.assertEqual((home / "auth.json").read_text(), API_KEY_AUTH, "an API key in use is left in place")

    def desktop_file(self, store, key, auth_text, label="x"):
        store.mkdir(parents=True, exist_ok=True)
        (store / f"{key}.json").write_text(json.dumps({"label": label, "auth": auth_text}))

    def test_import_adds_desktop_copies_aliases_earlier_keys_and_reports_what_it_left(self):
        own, ext = self.app / "accounts" / "codex", self.app / "accounts" / "codex-external" / "abc"
        self.desktop_file(own, xs.identity(suite.A)[0], suite.A, "alice@example.com")
        self.desktop_file(ext, xs.legacy_key(suite.B), suite.B, "bob@work.io")  # an earlier engine's key
        self.desktop_file(own, "0" * 16, API_KEY_AUTH)
        got = xs.import_desktop(self.ws, [own, ext])
        self.assertEqual(sorted(got["imported"]), ["alice@example.com", "bob@work.io"])
        self.assertEqual([x["file"] for x in got["left"]], ["0" * 16 + ".json"])
        self.assertEqual(xs.auth_of(self.ws, xs.identity(suite.B)[0]), suite.B)
        self.assertTrue(xs.known_alias(self.ws, xs.legacy_key(suite.B)))
        self.assertEqual(got["retired"], 0)
        self.assertTrue((own / f"{xs.identity(suite.A)[0]}.json").exists(), "nothing moved without retire")
        again = xs.import_desktop(self.ws, [own, ext], retire=True)
        self.assertEqual((again["imported"], again["duplicates"], again["retired"]), ([], 2, 2))
        self.assertTrue((own / "migrated" / f"{xs.identity(suite.A)[0]}.json").exists())
        self.assertTrue((own / ("0" * 16 + ".json")).exists(), "a file it could not take stays")

    def test_a_desktop_copy_never_replaces_the_one_this_store_keeps(self):
        xs.save_current(self.ws, suite.A)
        older = suite.auth("alice@example.com", "plus", "acct-a", "tok-SECRET-older")
        own = self.app / "accounts" / "codex"
        self.desktop_file(own, xs.identity(older)[0], older)
        got = xs.import_desktop(self.ws, [own])
        self.assertEqual((got["imported"], got["duplicates"]), ([], 1))
        self.assertEqual(xs.auth_of(self.ws, xs.identity(suite.A)[0]), suite.A)

    def test_the_cli_prints_json_without_a_secret(self):
        auth_file = self.ws / "auth.json"
        auth_file.write_text(suite.A)
        for argv in (["version"], ["--workspace", str(self.ws), "save-current", "--auth-file", str(auth_file)],
                     ["--workspace", str(self.ws), "list", "--auth-file", str(auth_file)]):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(xs.main(argv), 0)
            self.assertNotIn("tok-SECRET", out.getvalue())
            self.assertTrue(json.loads(out.getvalue())["ok"])
        self.assertTrue(json.loads(out.getvalue())["saved"][0]["current"])


    def test_the_cli_switches_forgets_and_imports(self):
        home = self.ws / "codex-home"
        home.mkdir()
        (home / "auth.json").write_text(suite.A)
        xs.save_current(self.ws, suite.B)
        b = xs.identity(suite.B)[0]
        own = self.app / "accounts" / "codex"
        self.desktop_file(own, xs.identity(suite.C)[0], suite.C)
        ws = ["--workspace", str(self.ws)]
        runs = ((ws + ["use", b, "--codex-home", str(home)], 0, True),
                (ws + ["forget", b, "--auth-file", str(home / "auth.json")], 1, False),
                (ws + ["forget", xs.identity(suite.A)[0]], 0, True),
                (ws + ["import-desktop", str(own), "--retire"], 0, True),
                (["list"], 2, False))
        for argv, rc, ok in runs:
            out = io.StringIO()
            with contextlib.redirect_stdout(out), mock.patch.object(xs, "local_codex_homes", return_value=[]):
                self.assertEqual(xs.main(argv), rc, argv)
            self.assertEqual(json.loads(out.getvalue())["ok"], ok, argv)
            self.assertNotIn("tok-SECRET", out.getvalue())
        self.assertEqual((home / "auth.json").read_text(), suite.B)
        self.assertEqual(xs.auth_of(self.ws, xs.identity(suite.C)[0]), suite.C)


class CodexEdges(Keychain):
    """What goes wrong in the Codex store: each answer keeps the copy it had and names no secret."""

    def test_reads_that_cannot_be_trusted_are_none(self):
        self.assertIsNone(xs.identity(json.dumps({"tokens": {"access_token": "tok-SECRET-x"}})), "no account named")
        (self.ws / "state").mkdir()
        (self.ws / "state" / "codex-signins.json").write_text(json.dumps({"accounts": []}))
        self.assertEqual(xs._index(self.ws), {})
        xs.save_current(self.ws, suite.A)
        key = xs.identity(suite.A)[0]
        entry = xs._index(self.ws)[key]
        self.put_item(xs.SAVED_SERVICE, "%%%not-base64", account=f"{key}.{entry['gen']}.0")
        self.assertIsNone(xs.auth_of(self.ws, key), "a damaged part is no sign-in")
        with mock.patch.object(xs.kc, "_read", side_effect=xs.kc.KeychainError("security exited 51")):
            self.assertIsNone(xs.auth_of(self.ws, key))
        self.assertIsNone(xs._auth_file(str(self.ws)), "a folder is not a sign-in file")

    def test_a_write_that_fails_keeps_what_was_there(self):
        xs.save_current(self.ws, suite.A)
        key = xs.identity(suite.A)[0]
        with mock.patch.object(xs, "PARTS_MAX", 0), self.assertRaises(xs.NotSaved):
            xs.save_current(self.ws, suite.auth("alice@example.com", "plus", "acct-a", "tok-SECRET-new"))
        with mock.patch.object(xs, "_write_index", side_effect=OSError("ro")):
            with self.assertRaises(xs.NotSaved):
                xs.save_current(self.ws, suite.auth("alice@example.com", "plus", "acct-a", "tok-SECRET-new"))
            with self.assertRaises(xs.NotSaved):
                xs.save_current(self.ws, suite.B)
            self.assertEqual(xs.forget(self.ws, key)[0], False)
        self.assertEqual(xs.auth_of(self.ws, key), suite.A)
        self.assertEqual(set(xs._index(self.ws)), {key}, "an account that could not be listed is not half-saved")
        with mock.patch.object(xs.kc, "_delete", side_effect=xs.kc.KeychainError("busy")):
            self.assertTrue(xs.forget(self.ws, key)[0], "a part left behind names no account")
        self.assertEqual(xs.forget(self.ws, key)[0], False, "already gone")

    def test_use_refuses_what_it_cannot_read_or_save_and_puts_the_old_one_back(self):
        home = self.ws / "home"
        home.mkdir()
        xs.save_current(self.ws, suite.B)
        b = xs.identity(suite.B)[0]
        self.assertFalse(xs.use_saved(self.ws, "0" * 16, home, homes=[])[0])
        self.assertEqual(xs.use_saved(self.ws, b, home, homes=[]), (True, "Switched to bob@work.io."), "no sign-in there yet")
        self.assertEqual(xs.use_saved(self.ws, b, home, homes=[])[1], "Already using bob@work.io.")
        (home / "auth.json").unlink()
        (home / "auth.json").mkdir()
        self.assertIn("could not be read", xs.use_saved(self.ws, b, home, homes=[])[1])
        (home / "auth.json").rmdir()
        (home / "auth.json").write_text(suite.A)
        with mock.patch.object(xs, "auth_of", side_effect=lambda ws, key: suite.B if key == b else None):
            self.assertIn("could not be saved", xs.use_saved(self.ws, b, home, homes=[])[1])
        import local_record
        with mock.patch.object(local_record, "write_text_whole", side_effect=OSError("ro")):
            self.assertIn("could not be put back", xs.use_saved(self.ws, b, home, homes=[])[1])
        real = local_record.write_text_whole
        calls = []

        def first_fails(path, text):
            calls.append(text)
            if len(calls) == 1:
                raise OSError("disk full")
            return real(path, text)
        with mock.patch.object(local_record, "write_text_whole", side_effect=first_fails):
            ok, words = xs.use_saved(self.ws, b, home, homes=[])
        self.assertEqual((ok, (home / "auth.json").read_text()), (False, suite.A), words)
        self.assertIn("Nothing changed.", words)
        (home / "auth.json").unlink()
        calls.clear()
        with mock.patch.object(local_record, "write_text_whole", side_effect=OSError("ro")):
            self.assertFalse(xs.use_saved(self.ws, b, home, homes=[])[0])
        self.assertFalse((home / "auth.json").exists(), "a home with no sign-in is left with none")

    def test_import_names_each_file_it_cannot_take_and_retires_only_what_reads_back(self):
        own = self.app / "accounts" / "codex"
        own.mkdir(parents=True)
        (own / ("f" * 16 + ".json")).write_text(json.dumps({"label": "x", "auth": suite.A}))  # not A's key
        xs.save_current(self.ws, suite.B)
        legacy = xs.legacy_key(suite.B)
        (own / f"{legacy}.json").write_text(json.dumps({"label": "bob@work.io", "auth": suite.B}))
        (own / f"{xs.identity(suite.C)[0]}.json").write_text(json.dumps({"label": "x", "auth": suite.C}))
        real_replace = os.replace

        def busy_move(src, dst, *a, **kw):
            if xs.MIGRATED_DIR in str(dst):
                raise OSError("busy")
            return real_replace(src, dst, *a, **kw)
        with mock.patch.object(xs, "_put", side_effect=xs.NotSaved("the Keychain refused it")), \
                mock.patch.object(xs.os, "replace", side_effect=busy_move):
            got = xs.import_desktop(self.ws, [own, self.app / "missing"], retire=True)
        self.assertEqual(sorted(x["why"] for x in got["left"]), ["its name is not that account's", "the Keychain refused it"])
        self.assertEqual((got["duplicates"], got["retired"]), (1, 1))
        self.assertTrue(xs.known_alias(self.ws, legacy), "an earlier key is kept as an alias")
        self.assertTrue((own / f"{legacy}.json").exists(), "a move that fails leaves the file")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(xs, "import_desktop", side_effect=xs.NotSaved("no")):
            self.assertEqual(xs.main(["--workspace", str(self.ws), "import-desktop", str(own)]), 1)
        with contextlib.redirect_stdout(out), mock.patch.object(xs, "import_desktop", side_effect=OSError("ro")):
            self.assertEqual(xs.main(["--workspace", str(self.ws), "import-desktop", str(own)]), 1)


ACCT_A, ACCT_B = suite.ACCT_A, suite.ACCT_B
# alice in a second organisation: same email, another organisation id.
ACCT_A2 = dict(ACCT_A, organizationUuid="55555555-eeee-4eee-8eee-555555555555", organizationName="Personal")


def oauth(tag):
    return {"accessToken": f"tok-SECRET-{tag}", "refreshToken": f"tok-SECRET-{tag}-r", "expiresAt": suite.FAR,
            "scopes": ["user:inference"]}


def profile_of(acct):
    return {"account": {"uuid": acct["accountUuid"], "email": acct["emailAddress"]},
            "organization": {"uuid": acct["organizationUuid"], "name": acct.get("organizationName", "")}}


class ClaudeBase(Keychain):
    def setUp(self):
        super().setUp()
        self.store = self.app / "accounts" / "claude"
        self.store.mkdir(parents=True)
        self.answers, self.asked = {}, []
        who = mock.patch.object(cs, "_profile_get", side_effect=self.profile)
        who.start()
        self.addCleanup(who.stop)

    def profile(self, access):
        self.asked.append(access)
        if access not in self.answers:
            raise OSError("unreachable")
        return 200, json.dumps(profile_of(self.answers[access])).encode()

    def desktop(self, dkey, label, token, meta=None, proven=None):
        index = self.store / "index.json"
        data = json.loads(index.read_text()) if index.exists() else {}
        index.write_text(json.dumps({**data, dkey: label}))
        self.put_item(cs.DESKTOP_PREFIX + dkey, json.dumps({"claudeAiOauth": token, "mcpOAuth": {}}))
        if meta is not None:
            (self.store / f"{dkey}.account.json").write_text(json.dumps(meta))
        if proven is not None:
            self.answers[token["accessToken"]] = proven

    def read_saved(self, key):
        return next(i["p"] for i in self.items() if i["s"] == cs.SAVED_SERVICE and i["a"] == key)


class ClaudeImport(ClaudeBase):
    def test_one_email_in_two_organisations_keeps_two_copies(self):
        self.desktop("a" * 16, "alice@example.com", oauth("a1"), meta=ACCT_A, proven=ACCT_A)
        # The desktop kept the identity of the other organisation beside this copy: the token's own wins.
        self.desktop("b" * 16, "alice@example.com", oauth("a2"), meta=ACCT_A, proven=ACCT_A2)
        got = cs.import_desktop(self.ws, self.store)
        self.assertEqual(sorted(got["imported"]), ["alice@example.com · Acme", "alice@example.com · Personal"])
        saved = cs._index(self.ws)
        self.assertEqual(set(saved), {cs.account_digest(ACCT_A), cs.account_digest(ACCT_A2)})
        self.assertEqual(json.loads(self.read_saved(cs.account_digest(ACCT_A2))), oauth("a2"))
        self.no_secret_in_files("tok-SECRET-")

    def test_without_a_profile_answer_the_kept_identity_files_it_and_none_leaves_it(self):
        self.desktop("a" * 16, "alice@example.com", oauth("a1"), meta=ACCT_A)
        self.desktop("c" * 16, "someone@example.com", oauth("c1"))
        self.desktop("d" * 16, "empty@example.com", {"accessToken": "", "refreshToken": ""})
        got = cs.import_desktop(self.ws, self.store, retire=True)
        self.assertEqual(got["imported"], ["alice@example.com · Acme"])
        self.assertEqual(sorted(x["key"] for x in got["left"]), ["c" * 16, "d" * 16])
        self.assertEqual(got["retired"], 1)
        self.assertEqual(set(json.loads((self.store / "index.json").read_text())), {"c" * 16, "d" * 16})
        self.assertEqual(set(json.loads((self.store / "index.migrated.json").read_text())), {"a" * 16})
        self.assertTrue([i for i in self.items() if i["s"] == cs.DESKTOP_PREFIX + "a" * 16], "never deleted")

    def test_a_saved_sign_in_or_a_working_copy_wins_and_a_dead_one_is_replaced(self):
        accounts = cs._index(self.ws)
        cs._keep(self.ws, accounts, cs.account_digest(ACCT_A), cs._identity(ACCT_A), oauth("kept-a"))
        cs._keep(self.ws, accounts, cs.account_digest(ACCT_B), cs._identity(ACCT_B), oauth("dead-b"))
        cs._mark_dead(self.ws, cs.account_digest(ACCT_B))
        self.desktop("a" * 16, "alice@example.com", oauth("kept-a"))                # the same token
        self.desktop("e" * 16, "alice@example.com", oauth("older-a"), proven=ACCT_A)  # another of A's
        self.desktop("b" * 16, "bob@work.io", oauth("live-b"), proven=ACCT_B)
        got = cs.import_desktop(self.ws, self.store)
        self.assertEqual((got["imported"], got["duplicates"]), (["bob@work.io"], 2))
        self.assertEqual(json.loads(self.read_saved(cs.account_digest(ACCT_A))), oauth("kept-a"))
        self.assertEqual(json.loads(self.read_saved(cs.account_digest(ACCT_B))), oauth("live-b"))
        self.assertNotIn("dead", cs._index(self.ws)[cs.account_digest(ACCT_B)])
        self.asked.clear()
        again = cs.import_desktop(self.ws, self.store, retire=True)
        self.assertEqual((again["imported"], again["retired"]), ([], 3))
        self.assertEqual(self.asked, [], "a copy already looked at is not asked about again")

    def test_the_card_moves_the_desktops_copies_in_once_and_retires_nothing(self):
        self.desktop("a" * 16, "alice@example.com", oauth("a1"), proven=ACCT_A)
        with mock.patch.dict(os.environ, {"SUTANDO_APP_SUPPORT": str(self.app)}):
            suite.acc.import_desktop_claude(self.ws)
            self.assertEqual(set(cs._index(self.ws)), {cs.account_digest(ACCT_A)})
            self.desktop("b" * 16, "bob@work.io", oauth("b1"), proven=ACCT_B)
            suite.acc.import_desktop_claude(self.ws)
        self.assertEqual(set(cs._index(self.ws)), {cs.account_digest(ACCT_A)}, "once per data folder")
        self.assertEqual(set(json.loads((self.store / "index.json").read_text())), {"a" * 16, "b" * 16})
        with mock.patch.dict(os.environ, {"SUTANDO_APP_SUPPORT": ""}), \
                mock.patch.object(suite.acc, "settled_app_data_dir", return_value=None):
            suite.acc.import_desktop_claude(self.ws)  # no desktop on this computer: nothing to move

    def test_save_current_says_whether_the_sign_in_in_use_was_left_unsaved_apart_from_any_other_note(self):
        cdir = self.ws / "claude"
        cdir.mkdir()
        (cdir / ".claude.json").write_text(json.dumps({"oauthAccount": ACCT_A}))
        key, service = cs.account_digest(cs._identity(ACCT_A)), cs.keychain_service(str(cdir))

        def saved():
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(cs.main(["--workspace", str(self.ws), "--config-dir", str(cdir), "save-current"]), 0)
            got = json.loads(out.getvalue())
            return got["unsaved"], got["note"]

        cs._keep(self.ws, cs._index(self.ws), key, cs._identity(ACCT_A), oauth("a1"))
        self.put_item(service, json.dumps({"claudeAiOauth": oauth("a1")}))
        self.assertEqual(saved(), (False, ""))
        with mock.patch.object(cs, "reconcile", return_value=["bob@example.com"]):
            unsaved, note = saved()
        self.assertFalse(unsaved)
        self.assertIn("An add of bob@example.com was cut off", note)
        # A sign-in no saved copy knows, and nobody can be asked whose it is: not saved.
        self.put_item(service, json.dumps({"claudeAiOauth": oauth("new")}))
        self.assertEqual(saved(), (True, cs.unsaved_note()))

    def test_the_cli_lists_and_imports_as_json(self):
        self.desktop("a" * 16, "alice@example.com", oauth("a1"), proven=ACCT_A)
        cdir = self.ws / "claude"
        cdir.mkdir()
        (cdir / ".claude.json").write_text(json.dumps({"oauthAccount": ACCT_A}))
        runs = (["version"], ["--workspace", str(self.ws), "import-desktop", str(self.store)],
                ["--workspace", str(self.ws), "--config-dir", str(cdir), "list"])
        for argv in runs:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(cs.main(argv), 0)
            self.assertNotIn("tok-SECRET", out.getvalue())
        listed = json.loads(out.getvalue())
        self.assertEqual(listed["current"], cs.account_digest(ACCT_A))
        self.assertEqual([s["label"] for s in listed["saved"]], ["alice@example.com · Acme"])
        ws, cfg = ["--workspace", str(self.ws)], ["--config-dir", str(cdir)]
        other = cs.account_digest(ACCT_B)
        for argv, rc in ((ws + ["switch", "not-a-key"], 2), (["list"], 2),
                         (ws + cfg + ["switch", other], 1), (ws + cfg + ["forget", other], 1),
                         (ws + cfg + ["save-current"], 0), (ws + cfg + ["adopt", str(cdir)], 1),
                         (ws + ["import-desktop", str(self.ws / "none")], 0)):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(cs.main(argv), rc, argv)
            self.assertNotIn("tok-SECRET", out.getvalue())
            json.loads(out.getvalue())


class ClaudeRemovedByParts(ClaudeBase):
    """A removed account stays removed when the desktop's copy names only part of it (an email alone), which
    has another key than the whole account; another organisation on that email is never held back by it."""

    PART = {"emailAddress": ACCT_A["emailAddress"]}
    KA, KA2, KPART = cs.account_digest(ACCT_A), cs.account_digest(ACCT_A2), cs.account_digest(PART)
    D = "a" * 16

    def removed(self, acct, tag):
        """`acct` saved here, then removed by the owner."""
        cs._keep(self.ws, cs._index(self.ws), cs.account_digest(acct), cs._identity(acct), oauth(tag))
        ok, words = cs.forget(self.ws, self.ws / "no-sign-in", cs.account_digest(acct))
        self.assertTrue(ok, words)

    def moved(self):
        got = cs.import_desktop(self.ws, self.store)
        return got["imported"] != [], got["forgotten"], [(x["key"], x["retry"]) for x in got["left"]]

    def answer(self, tag, acct):
        self.answers[oauth(tag)["accessToken"]] = acct

    def test_removed_whole_then_a_part_copy_waits_and_the_same_organisation_stays_removed(self):
        self.removed(ACCT_A, "gone")
        self.assertEqual(self.KPART == self.KA, False, "the part has another key than the whole account")
        self.desktop(self.D, "alice@example.com", oauth("a1"), meta=self.PART)
        for _ in range(2):  # no profile answer: not added, not settled, tried again
            self.assertEqual(self.moved(), (False, 0, [(self.D, True)]))
            self.assertEqual(cs._index(self.ws), {})
        self.answer("a1", ACCT_A)
        for _ in range(2):  # the profile says it is the removed one: it stays removed
            self.assertEqual(self.moved(), (False, 1, []))
            self.assertEqual(cs._index(self.ws), {})

    def test_removed_whole_then_a_part_copy_waits_and_another_organisation_is_added(self):
        self.removed(ACCT_A, "gone")
        self.desktop(self.D, "alice@example.com", oauth("a2"), meta=self.PART)
        self.assertEqual(self.moved(), (False, 0, [(self.D, True)]))
        self.answer("a2", ACCT_A2)
        self.assertEqual(self.moved(), (True, 0, []))
        self.assertEqual(set(cs._index(self.ws)), {self.KA2})
        self.assertEqual(set(cs.forgotten_signins.read(cs.forgotten_signins.path_of(self.ws, "claude"))), {self.KA})

    def test_removed_as_a_part_then_copies_on_that_email_wait_for_the_owner_and_are_never_counted_removed(self):
        self.removed(self.PART, "gone")
        record = cs.forgotten_signins.path_of(self.ws, "claude")
        B = "b" * 16
        # All three may be what was removed, an email alone: held, never counted, and settled once the profile
        # has answered, since asking again changes nothing.
        self.desktop(self.D, "alice@example.com", oauth("a1"), meta=self.PART)
        self.assertEqual(self.moved(), (False, 0, [(self.D, True)]))
        self.answer("a1", ACCT_A)
        self.desktop(B, "alice@example.com", oauth("a2"), meta=ACCT_A2)
        for _ in range(2):
            self.assertEqual(self.moved(), (False, 0, [(self.D, False), (B, True)]))
            self.assertEqual(cs._index(self.ws), {})
        # Another email is another account.
        self.desktop("c" * 16, "bob@work.io", oauth("b1"), meta=ACCT_B)
        self.assertEqual(self.moved(), (True, 0, [(self.D, False), (B, True)]))
        kb = cs.account_digest(ACCT_B)
        self.assertEqual(set(cs._index(self.ws)), {kb})
        # The owner signs in to one of them again: that one is saved, and only that one. What was removed
        # stays on record, so the other organisation is still held, at each later start as well.
        cs._keep(self.ws, cs._index(self.ws), self.KA, cs._identity(ACCT_A), oauth("fresh"))
        self.assertEqual(set(cs.forgotten_signins.read(record)), {self.KPART})
        for _ in range(2):
            got = cs.import_desktop(self.ws, self.store)
            self.assertEqual((got["imported"], got["forgotten"], [(x["key"], x["retry"]) for x in got["left"]]),
                             ([], 0, [(B, True)]))
            self.assertEqual(set(cs._index(self.ws)), {self.KA, kb})
            self.assertEqual(json.loads(self.read_saved(self.KA)), oauth("fresh"), "the fresh sign-in is kept")
        # Signing in to the other one saves it too; nothing is left to hold.
        cs._keep(self.ws, cs._index(self.ws), self.KA2, cs._identity(ACCT_A2), oauth("fresh-2"))
        self.answer("a2", ACCT_A2)
        self.assertEqual(self.moved(), (False, 0, []))
        self.assertEqual(set(cs._index(self.ws)), {self.KA, self.KA2, kb})
        self.assertEqual(set(cs.forgotten_signins.read(record)), {self.KPART})

    def test_a_removal_recorded_before_the_parts_were_kept_holds_what_it_cannot_tell(self):
        gone = cs.forgotten_signins
        record = gone.path_of(self.ws, "claude")
        # A whole account removed by an earlier version: its key alone, no parts on record.
        record.parent.mkdir(exist_ok=True)
        gone._write(record, {self.KA: 1})
        self.assertEqual(gone.read_who(record), {})
        self.desktop(self.D, "alice@example.com", oauth("a1"), meta=self.PART)
        for _ in range(2):  # a part copy, no profile answer: it could be that account
            self.assertEqual(self.moved(), (False, 0, [(self.D, True)]))
            self.assertEqual(cs._index(self.ws), {})
        self.answer("a1", ACCT_A)
        self.assertEqual(self.moved(), (False, 1, []), "the profile names the removed account: its own key")
        # The other organisation, whole, is told from it.
        self.desktop("b" * 16, "alice@example.com", oauth("a2"), meta=ACCT_A2)
        self.assertEqual(self.moved(), (True, 1, []))
        self.assertEqual(set(cs._index(self.ws)), {self.KA2})

    def test_a_part_removed_before_the_parts_were_kept_holds_a_whole_copy_on_that_email(self):
        gone = cs.forgotten_signins
        gone.path_of(self.ws, "claude").parent.mkdir(exist_ok=True)
        gone._write(gone.path_of(self.ws, "claude"), {self.KPART: 1})
        self.assertIn(self.KPART, cs._part_keys(ACCT_A))
        self.assertNotIn(self.KA, cs._part_keys(ACCT_A))
        self.desktop(self.D, "alice@example.com", oauth("a2"), meta=ACCT_A2)
        self.desktop("c" * 16, "bob@work.io", oauth("b1"), meta=ACCT_B)
        self.assertEqual(self.moved(), (True, 0, [(self.D, True)]))
        self.assertEqual(set(cs._index(self.ws)), {cs.account_digest(ACCT_B)})

    def test_the_ids_decide_not_the_email_when_both_sides_name_a_whole_account(self):
        self.removed(ACCT_A, "gone")
        spelled = dict(ACCT_A, emailAddress="Alice@Example.COM")
        renamed = dict(ACCT_A, emailAddress="alice@new.example")
        self.assertEqual(len({self.KA, cs.account_digest(spelled), cs.account_digest(renamed)}), 3,
                         "each spelling has a key of its own")
        B, C, E = "b" * 16, "c" * 16, "e" * 16
        # Verified by the profile: the same account id and organisation id are the removed account.
        self.desktop(self.D, "Alice@Example.COM", oauth("a1"), meta=spelled, proven=spelled)
        self.desktop(B, "alice@new.example", oauth("a2"), meta=renamed, proven=renamed)
        for _ in range(2):  # each start
            self.assertEqual(self.moved(), (False, 2, []))
            self.assertEqual(cs._index(self.ws), {})
        # The desktop's kept identity alone, no profile answer: held until the profile says so.
        self.desktop(C, "alice@new.example", oauth("a3"), meta=renamed)
        for _ in range(2):
            self.assertEqual(self.moved(), (False, 2, [(C, True)]))
        self.answer("a3", renamed)
        for _ in range(2):
            self.assertEqual(self.moved(), (False, 3, []))
            self.assertEqual(cs._index(self.ws), {})
        # The same email in another organisation is another account: added, never held as the removed one.
        self.desktop(E, "alice@example.com", oauth("a4"), meta=ACCT_A2, proven=ACCT_A2)
        self.assertEqual(self.moved(), (True, 3, []))
        self.assertEqual(self.moved(), (False, 3, []))
        self.assertEqual(set(cs._index(self.ws)), {self.KA2})
        gone = cs.forgotten_signins
        who = {self.KA: gone.who_of(ACCT_A)}
        self.assertEqual(gone.could_be(who, {self.KA: 1}, spelled), gone.SAME)
        self.assertEqual(gone.could_be(who, {self.KA: 1}, renamed), gone.SAME)
        self.assertEqual(gone.could_be(who, {self.KA: 1}, ACCT_A2), "")
        self.assertEqual(gone.could_be(who, {self.KA: 1}, self.PART), gone.HELD)

    def test_another_organisation_on_the_email_never_removed_is_untouched_throughout(self):
        cs._keep(self.ws, cs._index(self.ws), self.KA2, cs._identity(ACCT_A2), oauth("kept-a2"))
        self.removed(ACCT_A, "gone")
        kept = lambda: (set(cs._index(self.ws)), json.loads(self.read_saved(self.KA2)))  # noqa: E731
        self.assertEqual(kept(), ({self.KA2}, oauth("kept-a2")))
        self.desktop(self.D, "alice@example.com", oauth("a1"), meta=self.PART)
        self.assertEqual(self.moved(), (False, 0, [(self.D, True)]))
        self.assertEqual(kept(), ({self.KA2}, oauth("kept-a2")))
        self.answer("a1", ACCT_A)
        self.assertEqual(self.moved(), (False, 1, []))
        self.assertEqual(kept(), ({self.KA2}, oauth("kept-a2")))

    def test_a_whole_copy_of_another_organisation_waits_for_the_profile_then_is_added(self):
        self.removed(ACCT_A, "gone")
        self.desktop(self.D, "alice@example.com", oauth("a2"), meta=ACCT_A2)
        self.assertEqual(self.moved(), (False, 0, [(self.D, True)]), "the desktop's word alone may be the removed one's")
        self.answer("a2", ACCT_A2)
        self.assertEqual(self.moved(), (True, 0, []))
        self.assertEqual(set(cs._index(self.ws)), {self.KA2})

    def test_whose_each_removed_account_was_names_no_account_and_is_read_whole_or_not_at_all(self):
        gone = cs.forgotten_signins
        record = gone.path_of(self.ws, "claude")
        self.removed(ACCT_A, "gone")
        who = gone.who_path(record)
        self.assertEqual(who.name, "claude-signins-forgotten-who.json")
        self.assertEqual(who.stat().st_mode & 0o777, 0o600)
        for part in (ACCT_A["emailAddress"], ACCT_A["accountUuid"], ACCT_A["organizationUuid"], "Acme"):
            self.assertNotIn(part, who.read_text())
        self.assertEqual(gone.read_who(record), {self.KA: gone.who_of(ACCT_A) + [cs._fp(oauth("gone"))]})
        self.assertEqual(gone.who_of(self.PART)[:2], ["", ""])
        self.assertEqual(gone.who_of({"emailAddress": " Alice@Example.com "}), gone.who_of(self.PART))
        # Unreadable: a copy that is not the removed key is left to be tried again. A removal goes on without it:
        # the answer names this file as the one to repair, and the record as the one to leave.
        who.write_text('{"v": 1, "who": {"zz": []}}')
        self.assertIsNone(gone.read_who(record))
        self.desktop(self.D, "alice@example.com", oauth("a2"), meta=ACCT_A2)
        got = cs.import_desktop(self.ws, self.store)
        self.assertEqual((got["imported"], [(x["key"], x["retry"]) for x in got["left"]]), ([], [(self.D, True)]))
        self.assertIn("state/claude-signins-forgotten-who.json", got["left"][0]["why"])
        cs._keep(self.ws, cs._index(self.ws), cs.account_digest(ACCT_B), cs._identity(ACCT_B), oauth("b"))
        ok, words = cs.forget(self.ws, self.ws / "no-sign-in", cs.account_digest(ACCT_B))
        self.assertTrue(ok)
        self.assertNotIn(cs.account_digest(ACCT_B), cs._index(self.ws))
        self.assertIn("(state/claude-signins-forgotten-who.json in my workspace)", words)
        self.assertIn("state/claude-signins-forgotten.json is fine: please leave it", words)
        self.assertEqual(set(gone.read(record)), {self.KA, cs.account_digest(ACCT_B)})
        self.assertEqual(who.read_text(), '{"v": 1, "who": {"zz": []}}', "left as it is")
        # Saved again on purpose: off both records.
        who.unlink()
        self.removed(ACCT_A, "again")
        cs._keep(self.ws, cs._index(self.ws), self.KA, cs._identity(ACCT_A), oauth("back"))
        self.assertEqual((set(gone.read(record)), gone.read_who(record)), ({cs.account_digest(ACCT_B)}, {}))


class ClaudeUnconfirmedOwner(ClaudeBase):
    """One email in two organisations, and the desktop's kept identity names the other one. When the profile
    does not confirm the owner (no answer, or the token refused, as an expired one is) that identity is all
    there is: beside a saved account the copy is left for the next start, nothing is remembered, and no
    expired sign-in is replaced. A later start that confirms the owner files it under its own organisation."""

    ORG_A = {"accountUuid": "0a0a0a0a-aaaa-4aaa-8aaa-0a0a0a0a0a0a", "emailAddress": "a@x.co",
             "organizationUuid": "0b0b0b0b-bbbb-4bbb-8bbb-0b0b0b0b0b0b", "organizationName": "Org A"}
    ORG_B = dict(ORG_A, organizationUuid="0c0c0c0c-cccc-4ccc-8ccc-0c0c0c0c0c0c", organizationName="Org B")
    KA, KB = cs.account_digest(ORG_A), cs.account_digest(ORG_B)
    D = "a" * 16
    TOKEN = oauth("a")["accessToken"]

    def setUp(self):
        super().setUp()
        self.refused = set()
        cs._keep(self.ws, cs._index(self.ws), self.KB, cs._identity(self.ORG_B), oauth("b"))
        # Org A's sign-in, beside details that still say Org B.
        self.desktop(self.D, "a@x.co", oauth("a"), meta=self.ORG_B)

    def profile(self, access):
        if access in self.refused:
            self.asked.append(access)
            return 401, b'{"error": {"type": "authentication_error"}}'
        return super().profile(access)

    def seen(self):
        path = self.ws.joinpath(*cs.DESKTOP_SEEN)
        return json.loads(path.read_text()) if path.exists() else {}

    def left_for_the_next_start(self, expired, retire=False):
        """Two starts with the owner not confirmed: the copy is left and said so, and nothing changes. After
        no answer it is to be tried again; after a refusal it is not, so the import can settle, unless the
        account saved here has expired: the copy may be the sign-in that still works."""
        refused = self.TOKEN in self.refused
        for _ in range(2):
            self.asked.clear()
            got = cs.import_desktop(self.ws, self.store, retire=retire)
            self.assertEqual(self.asked, [self.TOKEN], "asked each time: nothing was remembered")
            self.assertEqual((got["imported"], got["duplicates"], got["forgotten"], got["retired"]), ([], 0, 0, 0))
            self.assertEqual(got["left"], [{"key": self.D, "why": cs.IMPORT_REFUSED if refused else cs.IMPORT_UNCONFIRMED,
                                            "retry": not refused or expired}])
            self.assertIn("left for the next start", cs.IMPORT_UNCONFIRMED)
            self.assertIn("left as it is", cs.IMPORT_REFUSED)
            self.assertIn("couldn't confirm the new sign-in", cs.UNCONFIRMED, "the add flow keeps its own")
            self.assertEqual(self.seen(), {})
            self.assertEqual(set(cs._index(self.ws)), {self.KB})
            self.assertEqual(json.loads(self.read_saved(self.KB)), oauth("b"), "Org B's sign-in is as it was")
            self.assertIs(cs._index(self.ws)[self.KB].get("dead") is True, expired)
            self.assertEqual(set(json.loads((self.store / "index.json").read_text())), {self.D}, "not retired")

    def confirmed_as_org_a(self, expired):
        """A later start, the owner confirmed: Org A's sign-in under Org A, Org B's as it was."""
        self.refused.clear()
        self.answers[self.TOKEN] = self.ORG_A
        self.asked.clear()
        got = cs.import_desktop(self.ws, self.store)
        self.assertEqual(self.asked, [self.TOKEN])
        self.assertEqual((len(got["imported"]), got["left"]), (1, []))
        self.assertEqual(set(cs._index(self.ws)), {self.KA, self.KB})
        self.assertEqual(json.loads(self.read_saved(self.KA)), oauth("a"))
        self.assertEqual(json.loads(self.read_saved(self.KB)), oauth("b"))
        self.assertIs(cs._index(self.ws)[self.KB].get("dead") is True, expired)

    def test_org_b_working_and_no_answer(self):
        self.left_for_the_next_start(expired=False, retire=True)
        self.confirmed_as_org_a(expired=False)

    def test_org_b_working_and_the_token_refused(self):
        self.refused.add(self.TOKEN)
        self.left_for_the_next_start(expired=False, retire=True)
        self.confirmed_as_org_a(expired=False)

    def test_org_b_expired_and_no_answer(self):
        cs._mark_dead(self.ws, self.KB)
        self.left_for_the_next_start(expired=True)
        self.confirmed_as_org_a(expired=True)

    def test_org_b_expired_and_the_token_refused(self):
        cs._mark_dead(self.ws, self.KB)
        self.refused.add(self.TOKEN)
        self.left_for_the_next_start(expired=True)
        self.confirmed_as_org_a(expired=True)

    def test_an_older_refused_copy_of_a_working_account_leaves_nothing_to_try_again(self):
        old = "c" * 16
        self.answers[self.TOKEN] = self.ORG_A  # the other copy is confirmed and added, out of the way
        self.desktop(old, "a@x.co", oauth("b-old"), meta=self.ORG_B)
        self.refused.add(oauth("b-old")["accessToken"])
        for start in range(3):
            self.asked.clear()
            got = cs.import_desktop(self.ws, self.store, retire=True)
            self.assertEqual(got["left"], [{"key": old, "why": cs.IMPORT_REFUSED, "retry": False}], start)
            self.assertEqual([x for x in got["left"] if x["retry"]], [], "nothing to try again: the import settles")
            self.assertEqual(got["forgotten"], 0)
            self.assertEqual(self.asked.count(oauth("b-old")["accessToken"]), 1, "asked once each start")
            self.assertEqual(json.loads(self.read_saved(self.KB)), oauth("b"), "the working sign-in is as it was")
            self.assertNotIn("dead", cs._index(self.ws)[self.KB])
            self.assertNotIn(old, self.seen(), "not remembered")
            self.assertIn(old, json.loads((self.store / "index.json").read_text()), "not retired")
        self.assertEqual(set(cs._index(self.ws)), {self.KA, self.KB})
        # Other answers that are not a refusal are no answer: tried again.
        for status in (429, 500, 503):
            with mock.patch.object(cs, "_profile_get", return_value=(status, b"{}")):
                self.assertEqual(cs._profile_asked(oauth("x")), (None, False), status)
        for status in (401, 403):
            with mock.patch.object(cs, "_profile_get", return_value=(status, b"{}")):
                self.assertEqual(cs._profile_asked(oauth("x")), (None, True), status)

    def test_a_confirmed_sign_in_still_replaces_an_expired_one_and_is_remembered(self):
        cs._mark_dead(self.ws, self.KB)
        self.desktop("b" * 16, "a@x.co", oauth("b-new"), meta=self.ORG_B, proven=self.ORG_B)
        self.answers[self.TOKEN] = self.ORG_A
        got = cs.import_desktop(self.ws, self.store)
        self.assertEqual(len(got["imported"]), 2)
        self.assertEqual(json.loads(self.read_saved(self.KB)), oauth("b-new"))
        self.assertNotIn("dead", cs._index(self.ws)[self.KB])

    def test_a_removed_account_named_only_by_the_kept_identity_is_not_remembered_as_removed(self):
        ok, words = cs.forget(self.ws, self.ws / "no-sign-in", self.KB)
        self.assertTrue(ok, words)
        got = cs.import_desktop(self.ws, self.store)
        self.assertEqual((got["imported"], got["forgotten"], got["left"][0]["retry"]), ([], 0, True))
        self.assertEqual(self.seen(), {})
        self.answers[self.TOKEN] = self.ORG_A
        got = cs.import_desktop(self.ws, self.store)
        self.assertEqual((len(got["imported"]), got["forgotten"]), (1, 0))
        self.assertEqual(set(cs._index(self.ws)), {self.KA})


class ClaudeRetire(ClaudeBase):
    """A desktop entry is retired only once the copy here that covers it reads back usable now."""

    def drop_saved_item(self, key):
        self.drop_item(cs.SAVED_SERVICE, key)

    def test_an_index_entry_with_no_readable_item_keeps_the_desktop_entry(self):
        accounts = cs._index(self.ws)
        cs._keep(self.ws, accounts, cs.account_digest(ACCT_A), cs._identity(ACCT_A), oauth("kept-a"))
        with mock.patch.object(cs, "_read", side_effect=cs.KeychainError("security exited 51")):
            self.assertFalse(cs._covered(self.ws, cs.account_digest(ACCT_A), ""), "an unreadable item proves nothing")
        self.drop_saved_item(cs.account_digest(ACCT_A))  # listed here, but its item is gone
        self.desktop("a" * 16, "alice@example.com", oauth("older-a"), proven=ACCT_A)
        got = cs.import_desktop(self.ws, self.store, retire=True)
        self.assertEqual(got["retired"], 0)
        self.assertEqual([(x["key"], x["retry"]) for x in got["left"]], [("a" * 16, True)])
        self.assertEqual(set(json.loads((self.store / "index.json").read_text())), {"a" * 16})

    def test_a_destination_forgotten_since_the_first_import_is_not_taken_as_proof(self):
        self.desktop("a" * 16, "alice@example.com", oauth("a1"), proven=ACCT_A)
        self.desktop("e" * 16, "alice@example.com", oauth("older-a"), proven=ACCT_A)
        cs.import_desktop(self.ws, self.store)  # a1 saved; older-a found to be A's and remembered
        key = cs.account_digest(ACCT_A)
        self.drop_saved_item(key)
        got = cs.import_desktop(self.ws, self.store, retire=True)
        self.assertEqual(got["retired"], 0, "a remembered account is a shortcut, not a read-back")
        self.assertEqual(sorted(x["key"] for x in got["left"]), ["a" * 16, "e" * 16])
        self.assertEqual(len(json.loads((self.store / "index.json").read_text())), 2)
        accounts = cs._index(self.ws)
        accounts.pop(key)
        cs._write_index(self.ws, accounts)  # forgotten here altogether: the desktop's copies are taken again
        again = cs.import_desktop(self.ws, self.store, retire=True)
        self.assertEqual((again["imported"], again["retired"], again["left"]), (["alice@example.com · Acme"], 2, []))


class ClaudeLockedKeychain(ClaudeBase):
    """A locked Keychain is not refused: `security` waits until our limit. From call `n` on, none is answered."""

    def folder(self):
        cdir = self.ws / "claude"
        cdir.mkdir()
        (cdir / ".claude.json").write_text(json.dumps({"oauthAccount": ACCT_A}))
        self.service = cs.keychain_service(str(cdir))
        self.put_item(self.service, json.dumps({"claudeAiOauth": oauth("a1")}))
        for acct, token in ((ACCT_A, "a1"), (ACCT_B, "b1")):
            cs._keep(self.ws, cs._index(self.ws), cs.account_digest(acct), cs._identity(acct), oauth(token))
        return cdir

    def locks_at(self, n, act):
        real, calls, hung = cs.subprocess.run, [], []

        def run(argv, **kw):
            calls.append(argv)
            if n and len(calls) >= n:
                hung.append(argv)
                raise cs.subprocess.TimeoutExpired(argv, kw.get("timeout"))
            return real(argv, **kw)
        with mock.patch.object(cs.subprocess, "run", run), \
                mock.patch.object(cs, "_healthy", side_effect=lambda want, now: want):
            return act(), len(calls), len(hung)

    def every_step(self, act, check):
        """`act` with the Keychain locked from each of its calls on, each time from a fresh start."""
        _got, calls, _hung = self.locks_at(0, lambda c=self.folder(): act(c))
        self.assertGreater(calls, 1)
        for n in range(1, calls + 1):
            with self.subTest(locks_at=n):
                self.doCleanups()
                self.setUp()
                cdir = self.folder()
                got, _calls, hung = self.locks_at(n, lambda: act(cdir))
                check(n, cdir, got, hung)
                self.assertEqual(json.loads(self.read_saved(cs.account_digest(ACCT_A))), oauth("a1"))
                self.assertEqual(json.loads(self.read_saved(cs.account_digest(ACCT_B))), oauth("b1"))

    def test_a_switch_names_the_lock_at_every_step_and_loses_no_sign_in(self):
        def check(n, cdir, got, hung):
            ok, words = got
            self.assertIs(ok, False)
            self.assertTrue(words.endswith(cs.MAY_BE_LOCKED), words)
            self.assertFalse(cs.said_moved(words), words)
            self.assertLessEqual(hung, 2, "each unanswered call is a wait of its own")
            item = json.loads(next(i["p"] for i in self.items() if i["s"] == self.service))["claudeAiOauth"]
            if cs.left_unchanged(ok, words):
                self.assertEqual((item, hung), (oauth("a1"), 1))
            self.assertIn(cs.save_current(self.ws, cdir)["current"],
                          [cs.account_digest(ACCT_A if item == oauth("a1") else ACCT_B)], "the next card has it right")
        self.every_step(lambda c: cs.switch(self.ws, c, cs.account_digest(ACCT_B)), check)

    def test_a_card_names_the_lock_and_keeps_the_account(self):
        def check(_n, _cdir, got, hung):
            self.assertEqual((got["note"], got["current"], hung), (cs.MAY_BE_LOCKED, cs.account_digest(ACCT_A), 1))
        self.every_step(lambda c: cs.save_current(self.ws, c), check)

    def test_a_refusal_that_is_no_wait_does_not_speak_of_a_lock(self):
        cdir = self.folder()
        with mock.patch.object(cs, "_read", side_effect=cs.KeychainError("security exited 1")):
            ok, words = cs.switch(self.ws, cdir, cs.account_digest(ACCT_B))
            note = cs.save_current(self.ws, cdir)["note"]
        self.assertEqual((ok, note), (False, ""))
        self.assertNotIn("locked", words)


class CardRetries(Keychain):
    def test_a_folder_is_marked_done_only_when_nothing_left_can_be_taken_later(self):
        acc = suite.acc
        store = self.app / "accounts" / "codex"
        store.mkdir(parents=True)
        mark = self.ws / "state" / "codex-signins-imported.json"
        answers = iter([{"left": [{"file": "x.json", "why": "the Keychain refused it", "retry": True}]},
                        {"left": [{"file": "y.json", "why": "it names no ChatGPT account", "retry": False}]}])
        calls = []

        def importer(todo):
            calls.append(todo)
            return next(answers)
        acc._import_once(self.ws, mark.name, [store], importer)
        self.assertFalse(mark.exists(), "a copy left over a passing error is tried on the next card")
        acc._import_once(self.ws, mark.name, [store], importer)
        self.assertTrue(mark.exists())
        acc._import_once(self.ws, mark.name, [store], importer)
        self.assertEqual(len(calls), 2, "a folder with nothing retryable left is not read again")


class ClaudeEdges(ClaudeBase):
    def test_a_partial_or_refused_profile_proves_nothing(self):
        self.assertIsNone(cs._profile_account(oauth("x")), "no answer")
        with mock.patch.object(cs, "_profile_get", return_value=(401, b"")):
            self.assertIsNone(cs._profile_account(oauth("x")))
        partial = {"account": {"uuid": "u", "email": ""}, "organization": {"uuid": "o"}}
        with mock.patch.object(cs, "_profile_get", return_value=(200, json.dumps(partial).encode())):
            self.assertIsNone(cs._profile_account(oauth("x")))
        named = {"account": {"uuid": "u", "email": "e@example.com"}, "organization": {"uuid": "o"}}
        with mock.patch.object(cs, "_profile_get", return_value=(200, json.dumps(named))):
            self.assertNotIn("organizationName", cs._profile_account(oauth("x")))

    def test_what_cannot_be_read_or_kept_is_left_and_nothing_is_retired(self):
        self.desktop("a" * 16, "alice@example.com", oauth("a1"), proven=ACCT_A)
        (self.ws / "state").mkdir(exist_ok=True)
        (self.ws / "state" / "claude-signins-desktop-seen.json").write_text("[]")
        with mock.patch.object(cs, "_read", side_effect=cs.KeychainError("security exited 51")):
            got = cs.import_desktop(self.ws, self.store, retire=True)
        self.assertEqual((got["left"][0]["key"], got["retired"]), ("a" * 16, 0))
        with mock.patch.object(cs, "_keep", side_effect=OSError("ro")):
            got = cs.import_desktop(self.ws, self.store)
        self.assertIn("could not be saved here", got["left"][0]["why"])
        import local_record
        real = local_record.write_whole
        with mock.patch.object(local_record, "write_whole",
                               side_effect=lambda path, rec: (_ for _ in ()).throw(OSError("ro"))
                               if path.name == cs.DESKTOP_SEEN[1] else real(path, rec)):
            self.assertEqual(cs.import_desktop(self.ws, self.store)["imported"], ["alice@example.com · Acme"])

    def test_the_cli_says_what_it_cannot_do(self):
        out = io.StringIO()
        ws = ["--workspace", str(self.ws)]
        with contextlib.redirect_stdout(out):
            with mock.patch.object(cs, "import_desktop", side_effect=OSError("ro")):
                self.assertEqual(cs.main(ws + ["import-desktop", str(self.store)]), 1)
            with mock.patch("claude_account.core_config_dir", return_value=None):
                self.assertEqual(cs.main(ws + ["switch", "a" * 16]), 2)
            with mock.patch.object(cs, "adopt", return_value={"key": "k", "label": "l", "replaced": False, "fp": "f"}):
                self.assertEqual(cs.main(ws + ["--config-dir", str(self.ws), "adopt", str(self.ws / "x")]), 0)
        self.assertTrue(json.loads(out.getvalue().splitlines()[-1])["ok"])


class CardImports(Keychain):
    """The account card's once-per-folder import of the desktop's earlier copies."""

    def test_no_desktop_or_a_moving_one_takes_nothing_and_a_failed_import_is_tried_again(self):
        from ag2_sparrow.desktop_accounts import DataDirUnsettled
        acc = suite.acc
        with mock.patch.dict(os.environ, {"SUTANDO_APP_SUPPORT": ""}):
            with mock.patch.object(acc, "settled_app_data_dir", side_effect=DataDirUnsettled("moving")):
                self.assertIsNone(acc._desktop_data())
            with mock.patch.object(acc, "settled_app_data_dir", return_value=None):
                self.assertIsNone(acc._desktop_data())
        own = self.app / "accounts" / "codex"
        own.mkdir(parents=True)
        with mock.patch.dict(os.environ, {"SUTANDO_APP_SUPPORT": str(self.app)}):
            with mock.patch.object(acc.codex_signins, "import_desktop", side_effect=OSError("ro")):
                acc.import_desktop_codex(self.ws)
            self.assertFalse((self.ws / "state" / "codex-signins-imported.json").exists(), "tried again next card")
            acc.import_desktop_codex(self.ws)
            self.assertTrue((self.ws / "state" / "codex-signins-imported.json").exists())
        with mock.patch.object(acc.codex_signins, "save_current", side_effect=xs.NotSaved("no")):
            self.assertFalse(acc.save_current(self.ws, suite.A))


if __name__ == "__main__":
    unittest.main()
