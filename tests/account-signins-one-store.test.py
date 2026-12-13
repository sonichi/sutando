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
        (self.keychain.parent / "keychain.json.frozen").write_text("\n".join([xs.SAVED_SERVICE]))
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


ACCT_A, ACCT_B = suite.ACCT_A, suite.ACCT_B
# alice in a second organisation: same email, another organisation id.
ACCT_A2 = dict(ACCT_A, organizationUuid="55555555-eeee-4eee-8eee-555555555555", organizationName="Personal")


def oauth(tag):
    return {"accessToken": f"tok-SECRET-{tag}", "refreshToken": f"tok-SECRET-{tag}-r", "expiresAt": suite.FAR,
            "scopes": ["user:inference"]}


def profile_of(acct):
    return {"account": {"uuid": acct["accountUuid"], "email": acct["emailAddress"]},
            "organization": {"uuid": acct["organizationUuid"], "name": acct.get("organizationName", "")}}


class ClaudeImport(Keychain):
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

    def read_saved(self, key):
        return next(i["p"] for i in self.items() if i["s"] == cs.SAVED_SERVICE and i["a"] == key)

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


if __name__ == "__main__":
    unittest.main()
