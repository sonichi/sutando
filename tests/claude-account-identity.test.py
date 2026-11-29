#!/usr/bin/env python3
"""A quota record names its account for a person: the email and the organisation, so two
organisations under one sign-in address read apart. The digest, the `acct_` label and what
`record_for_account` matches on are unchanged.

Run: python3 tests/claude-account-identity.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "quota-tracker" / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ROOT / "src"))

import claude_account as ca
import quota_availability as qa
import quota_record as qr

FX = json.loads((ROOT / "tests" / "fixtures" / "account-identity.parity.json").read_text())
CASES = {c["name"]: c for c in FX["cases"]}
ORG_A, ORG_B = CASES["org A"]["oauth_account"], CASES["org B, same email"]["oauth_account"]
EMAIL = "person@example.com"
T0 = 1795176000
RECORD_KEYS = {"available", "last_checked", "headers", "recent_rejections", "last_request", "utilization_5h",
               "utilization_7d", "resets_at_5h", "resets_at_7d", "limit_state", "source", "identity"}


def _status(five=42, seven=7):
    return {"model": {"id": "claude-opus-5-5", "display_name": "Opus"},
            "rate_limits": {"five_hour": {"used_percentage": five, "resets_at": T0 + 4 * 3600},
                            "seven_day": {"used_percentage": seven, "resets_at": T0 + 5 * 86400}}}


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Identity(unittest.TestCase):
    def test_every_fixture_case(self):
        for case in FX["cases"]:
            with self.subTest(case["name"]):
                self.assertEqual(ca.account_digest(case["oauth_account"]), case["digest"])
                self.assertEqual(ca.account_identity(case["oauth_account"]), case["identity"])

    def test_one_email_two_organisations_differ_in_digest_and_label(self):
        a, b = ca.account_identity(ORG_A), ca.account_identity(ORG_B)
        self.assertEqual(a["email"], b["email"])
        self.assertNotEqual(ca.account_digest(ORG_A), ca.account_digest(ORG_B))
        self.assertNotEqual(a["label"], b["label"])
        self.assertEqual(a["label"], EMAIL + " · Org A")

    def test_the_same_organisation_gives_the_same_label(self):
        again = dict(ORG_A, profileFetchedAt=123, displayName="Someone Else")
        self.assertEqual(ca.account_identity(again), ca.account_identity(ORG_A))

    def test_a_missing_organisation_name_falls_back_to_its_id_never_the_bare_email(self):
        label = CASES["no organisation name: a short form of its id"]["identity"]["label"]
        self.assertEqual(label, EMAIL + " · org cccccccc")
        self.assertNotEqual(ca.account_identity(dict(ORG_A, organizationName=""))["label"], EMAIL)

    def test_only_the_allowed_keys_are_kept(self):
        for case in FX["cases"]:
            named = ca.account_identity(case["oauth_account"]) or {}
            self.assertLessEqual(set(named), set(FX["allowed_keys"]), case["name"])
            self.assertNotIn("never-copied", json.dumps(named))
        self.assertEqual(set(ca.IDENTITY_KEYS), set(FX["allowed_keys"]))

    def test_a_stored_identity_is_reduced_to_text_fields_with_a_label(self):
        self.assertIsNone(ca.stored_identity({"account": "x"}))
        self.assertIsNone(ca.stored_identity({"identity": {"email": EMAIL}}))
        self.assertEqual(ca.stored_identity({"identity": {"label": "L", "token": "t", "email": 5}}), {"label": "L"})


class Display(unittest.TestCase):
    def test_a_named_record_shows_its_label_beside_the_acct_label(self):
        digest = ca.account_digest(ORG_A)
        rec = {"account": digest, "identity": ca.account_identity(ORG_A)}
        self.assertEqual(qa.account_display(rec), f"{EMAIL} · Org A (acct_{digest[:6]})")
        proxy = {"account": "acct_ab12cd", "identity": ca.account_identity(ORG_B)}
        self.assertEqual(qa.account_display(proxy), f"{EMAIL} · Org B (acct_ab12cd)")

    def test_a_legacy_record_reads_as_unnamed(self):
        self.assertEqual(qa.account_display({"account": "acct_ab12cd"}), "unnamed (acct_ab12cd)")
        self.assertEqual(qa.account_display({}), "unnamed")
        self.assertEqual(qa.account_display({"utilization_5h": 0.1}, "0123456789abcdef"), "unnamed (acct_012345)")

    def test_two_records_with_one_label_still_read_apart(self):
        same = {"label": EMAIL}
        a = qa.account_display({"identity": same}, "aaaaaaaaaaaaaaaa")
        b = qa.account_display({"identity": same}, "bbbbbbbbbbbbbbbb")
        self.assertNotEqual(a, b)

    def test_the_acct_label_and_the_account_match_are_unchanged(self):
        digest = ca.account_digest(ORG_A)
        self.assertEqual(qa.account_label(digest), f"acct_{digest[:6]}")
        rec = {"account": f"acct_{digest[:6]}", "identity": ca.account_identity(ORG_A), "headers": {}}
        self.assertIs(qa.record_for_account(rec, digest), rec)
        self.assertIsNone(qa.record_for_account(rec, ca.account_digest(ORG_B)))


class Writer(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.ws = root / "ws"
        (self.ws / "state").mkdir(parents=True)
        self.path = self.ws / "state" / "quota-state.json"
        self.core = self._login(root / "core", ORG_A)
        self.other = self._login(root / "other", ORG_B)
        patch = mock.patch.object(ca, "core_config_dir", return_value=self.core)
        patch.start()
        self.addCleanup(patch.stop)
        self.a, self.b = ca.account_digest(ORG_A), ca.account_digest(ORG_B)

    @staticmethod
    def _login(d, acct):
        d.mkdir(exist_ok=True)
        (d / ".claude.json").write_text(json.dumps({"oauthAccount": acct, "token": "never-copied"}))
        return str(d)

    def sl(self, cd, now=T0, **kw):
        return qr.record_statusline(self.ws, _status(**kw), now=now, config_dir=cd, core_dir=self.core)

    def rec(self):
        return json.loads(self.path.read_text())

    def test_the_live_account_is_named_and_the_other_organisation_keeps_its_own_name(self):
        self.assertTrue(self.sl(self.other, five=90))
        self.assertTrue(self.sl(self.core))
        rec = self.rec()
        self.assertEqual(rec["account"], self.a)
        self.assertEqual(rec["identity"], CASES["org A"]["identity"])
        self.assertEqual(rec["accounts"][self.a]["identity"]["label"], EMAIL + " · Org A")
        self.assertEqual(rec["accounts"][self.b]["identity"], CASES["org B, same email"]["identity"])
        self.assertTrue(self.sl(self.core, now=T0 + 60, five=43))
        self.assertEqual(self.rec()["accounts"][self.b]["identity"]["label"], EMAIL + " · Org B")
        self.assertEqual(self.rec()["accounts"][self.b]["utilization_5h"], 0.9)

    def test_the_written_record_holds_only_the_allowed_keys(self):
        self.sl(self.other)
        self.sl(self.core)
        rec = self.rec()
        self.assertLessEqual(set(rec), RECORD_KEYS | {"account", "accounts"})
        for entry in rec["accounts"].values():
            self.assertLessEqual(set(entry), RECORD_KEYS)
            self.assertLessEqual(set(entry["identity"]), set(FX["allowed_keys"]))
        self.assertNotIn("never-copied", self.path.read_text())
        self.assertNotIn("A Person", self.path.read_text())

    def test_a_legacy_row_is_named_when_its_account_next_writes_and_never_guessed(self):
        self.sl(self.other)
        self.sl(self.core)
        legacy = self.rec()
        legacy.pop("identity")
        for entry in legacy["accounts"].values():
            entry.pop("identity")
        self.path.write_text(json.dumps(legacy))
        self.assertEqual(qa.account_display(legacy), f"unnamed (acct_{self.a[:6]})")
        self.assertIsNotNone(qa.trusted_record(legacy))
        self.assertTrue(self.sl(self.core, now=T0 + 60))
        rec = self.rec()
        self.assertEqual(rec["identity"]["label"], EMAIL + " · Org A")
        self.assertNotIn("identity", rec["accounts"][self.b])

    def test_a_rate_limit_stop_keeps_the_name(self):
        self.sl(self.core)
        self.assertTrue(qr.record_rate_limit(self.ws, now=T0 + 5, config_dir=self.core, core_dir=self.core))
        rec = self.rec()
        self.assertEqual(rec["limit_state"], "rejected")
        self.assertEqual(rec["identity"]["label"], EMAIL + " · Org A")

    def test_a_login_with_no_oauth_account_is_never_named(self):
        bare = Path(self._tmp.name) / "bare"
        bare.mkdir()
        (bare / ".claude.json").write_text("{}")
        self.assertTrue(self.sl(str(bare)))
        (entry,) = self.rec()["accounts"].values()
        self.assertNotIn("identity", entry)

    def test_a_name_is_not_stamped_for_a_login_that_changed_after_the_key_was_read(self):
        self.assertIsNone(ca.identity_for(self.other, self.a))
        self.assertEqual(ca.identity_for(self.core, self.a), CASES["org A"]["identity"])

    def test_concurrent_writes_from_two_organisations_keep_both_names(self):
        errors = []

        def write(cd, start):
            try:
                for i in range(15):
                    with mock.patch.object(qr, "LOCK_WAIT_S", 5.0):
                        self.assertTrue(self.sl(cd, now=start + i))
            except Exception as e:  # noqa: BLE001
                errors.append(e)
        threads = [threading.Thread(target=write, args=(cd, T0)) for cd in (self.core, self.other)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        rec = self.rec()
        self.assertEqual(rec["identity"]["label"], EMAIL + " · Org A")
        self.assertEqual({k: v["identity"]["label"] for k, v in rec["accounts"].items()},
                         {self.a: EMAIL + " · Org A", self.b: EMAIL + " · Org B"})


class Surfaces(Writer):
    def test_the_status_line_names_the_login_and_organisation(self):
        mod = _load("statusline_record_identity", SCRIPTS / "statusline-record.py")
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": self.other}):
            self.assertEqual(mod._short_line(_status()), f"Opus · 5h 42% · 7d 7% · {EMAIL} · Org B")
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(Path(self._tmp.name) / "none")}):
            self.assertEqual(mod._short_line(_status()), "Opus · 5h 42% · 7d 7%")

    def _read_quota(self, argv):
        env = {"SUTANDO_WORKSPACE": str(self.ws), "SUTANDO_TEST_MODE": "1"}
        with mock.patch.dict(os.environ, env):
            mod = _load("read_quota_identity", SCRIPTS / "read-quota.py")
            mod._update_burn_rate = lambda *a, **k: None
            os.environ["ANTHROPIC_BASE_URL"] = f"{mod._PROXY_SCHEME}://127.0.0.1:{mod._PROXY_PORT}"
            out = io.StringIO()
            with mock.patch.object(sys, "argv", list(argv)), redirect_stdout(out):
                try:
                    mod.main()
                except SystemExit:
                    pass
        return out.getvalue()

    def test_read_quota_names_the_account(self):
        self.sl(self.other, five=90)
        self.sl(self.core)
        shown = f"{EMAIL} · Org A (acct_{self.a[:6]})"
        self.assertIn(f"Account: {shown}\n", self._read_quota(["read-quota.py"]))
        self.assertEqual(json.loads(self._read_quota(["read-quota.py", "--json"]))["account_name"], shown)

    def test_read_quota_accounts_lists_both_organisations(self):
        self.sl(self.other, five=90)
        self.sl(self.core)
        lines = self._read_quota(["read-quota.py", "--accounts"]).splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith(f"* {EMAIL} · Org A (acct_{self.a[:6]}): 5h 42%, 7d 7% used"), lines)
        self.assertTrue(lines[1].startswith(f"  {EMAIL} · Org B (acct_{self.b[:6]}): 5h 90%, 7d 7% used"), lines)

    def test_read_quota_shows_a_legacy_record_as_unnamed(self):
        self.path.write_text(json.dumps({"account": "acct_ab12cd", "headers": {
            "anthropic-ratelimit-unified-status": "allowed", "anthropic-ratelimit-unified-5h-utilization": "0.1",
            "anthropic-ratelimit-unified-7d-utilization": "0.2"}}))
        self.assertIn("Account: unnamed (acct_ab12cd)\n", self._read_quota(["read-quota.py"]))
        self.assertIn("* unnamed (acct_ab12cd): 5h ?, 7d ? used, checked never",
                      self._read_quota(["read-quota.py", "--accounts"]))

    def test_the_dashboard_tile_names_the_account_escaped(self):
        with mock.patch.dict(os.environ, {"SUTANDO_WORKSPACE": str(self.ws), "SUTANDO_TEST_MODE": "1"}):
            dash = _load("dashboard_identity", ROOT / "src" / "dashboard.py")
        named = {"account": "acct_ab12cd", "identity": {"label": EMAIL + " · <Org A>"}}
        self.assertEqual(dash._quota_account_label(named), EMAIL + " · &lt;Org A&gt; (acct_ab12cd)")
        self.assertEqual(dash._quota_account_label({"account": "acct_ab12cd"}), "unnamed (acct_ab12cd)")
        self.assertEqual(dash._quota_account_label({"available": True}), "")


if __name__ == "__main__":
    unittest.main()
