#!/usr/bin/env python3
"""A quota record names its account for a person: the email and the organisation, so two
organisations under one sign-in address read apart. The digest, the `acct_` label and what
`record_for_account` matches on are unchanged.

Run: python3 tests/claude-account-identity.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()
from _helpers.quota_writer import as_core_session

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
               "utilization_7d", "resets_at_5h", "resets_at_7d", "limit_state", "source", "identity", "dated_by"}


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


class Workspace(unittest.TestCase):
    def setUp(self):
        off = mock.patch.dict(os.environ, {"QUOTA_USAGE_REPORT_ENABLED": "false"})  # no real `claude` spawned
        off.start()
        self.addCleanup(off.stop)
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
        as_core_session(self, qr)

    @staticmethod
    def _login(d, acct):
        d.mkdir(exist_ok=True)
        (d / ".claude.json").write_text(json.dumps({"oauthAccount": acct, "token": "never-copied"}))
        return str(d)

    def sl(self, cd, now=T0, **kw):
        return qr.record_statusline(self.ws, _status(**kw), now=now, config_dir=cd, core_dir=self.core)

    def rec(self):
        return json.loads(self.path.read_text())


class Writer(Workspace):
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


class Surfaces(Workspace):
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

    def test_read_quota_routes_the_record_of_the_core_still_on_its_launch_account(self):
        import core_limit_hold as clh
        clh.record_launch_account(self.ws, self.a)
        self.sl(self.core)
        self._login(Path(self.core), ORG_B)  # the folder switches; the core has not restarted
        out = json.loads(self._read_quota(["read-quota.py", "--json"]))
        self.assertTrue(out["routed"], out)
        self.assertTrue(out["available"], out)
        self.assertIsNone(out["unavailable_reason"])

    def test_read_quota_default_and_json_output_carry_no_name(self):
        self.sl(self.other, five=90)
        self.sl(self.core)
        for argv in (["read-quota.py"], ["read-quota.py", "--json"]):
            out = self._read_quota(argv)
            self.assertIn("42", out)
            for private in (EMAIL, "Org A", "Org B"):
                self.assertNotIn(private, out, argv)

    def test_read_quota_accounts_lists_both_organisations_and_marks_the_current_one(self):
        self.sl(self.other, five=90)
        self.sl(self.core)
        lines = self._read_quota(["read-quota.py", "--accounts"]).splitlines()
        self.assertEqual(len(lines), 2, lines)
        self.assertTrue(lines[0].startswith(f"* {EMAIL} \u00b7 Org A (acct_{self.a[:6]}): 5h 42%, 7d 7% used"), lines)
        self.assertTrue(lines[1].startswith(f"  {EMAIL} \u00b7 Org B (acct_{self.b[:6]}): 5h 90%, 7d 7% used"), lines)

    def test_a_former_login_is_listed_but_never_marked_current(self):
        self.sl(self.core)
        self._login(Path(self.core), ORG_B)  # the core signs in to the other organisation; no reading yet
        lines = self._read_quota(["read-quota.py", "--accounts"]).splitlines()
        self.assertEqual(lines[0][:2], "  ", lines)
        self.assertIn(f"{EMAIL} \u00b7 Org A (acct_{self.a[:6]})", lines[0])
        self.assertFalse(any(line.startswith("*") for line in lines), lines)
        self.assertEqual(lines[-1], "The login the core is on now has no reading yet; the rows above are earlier logins.")
        self.assertTrue(self.sl(self.core, now=T0 + 60, five=5))
        lines = self._read_quota(["read-quota.py", "--accounts"]).splitlines()
        self.assertEqual([line for line in lines if line.startswith("*")],
                         [line for line in lines if "Org B" in line])
        self.assertEqual(len(lines), 2, lines)

    def test_a_proxy_record_is_marked_only_for_the_current_login(self):
        rec = {"account": f"acct_{self.a[:6]}", "identity": CASES["org A"]["identity"], "utilization_5h": 0.1}
        self.assertEqual([live for _d, _e, live in qa.account_rows(rec, self.a)], [True])
        self.assertEqual([live for _d, _e, live in qa.account_rows(rec, self.b)], [False])
        self.assertEqual([live for _d, _e, live in qa.account_rows(rec, None)], [False])
        self.assertEqual([live for _d, _e, live in qa.account_rows(rec)], [False])

    def test_an_unreadable_current_login_marks_no_row(self):
        self.sl(self.core)
        with mock.patch.object(ca, "core_account", return_value=None):
            lines = self._read_quota(["read-quota.py", "--accounts"]).splitlines()
        self.assertFalse(any(line.startswith("*") for line in lines), lines)
        self.assertEqual(lines[-1], "The login the core is on now could not be read, so no row is marked.")

    def test_a_login_that_cannot_be_read_at_all_marks_no_row_and_never_fails(self):
        self.sl(self.core)
        with mock.patch.object(ca, "core_account", side_effect=OSError("unreadable")):
            lines = self._read_quota(["read-quota.py", "--accounts"]).splitlines()
        self.assertFalse(any(line.startswith("*") for line in lines), lines)
        self.assertEqual(lines[-1], "The login the core is on now could not be read, so no row is marked.")

    def test_a_record_that_is_not_an_object_lists_no_account(self):
        self.assertEqual(qa.account_rows(None), [])
        self.assertEqual(qa.account_rows([], self.a), [])
        self.path.write_text("[]")
        self.assertEqual(self._read_quota(["read-quota.py", "--accounts"]).splitlines()[0], "No account recorded.")

    def test_the_status_line_still_renders_when_the_login_cannot_be_read(self):
        mod = _load("statusline_record_identity_fail", SCRIPTS / "statusline-record.py")
        with mock.patch.object(ca, "oauth_account", side_effect=OSError("unreadable")):
            self.assertEqual(mod._short_line(_status()), "Opus \u00b7 5h 42% \u00b7 7d 7%")

    def test_read_quota_lists_a_legacy_record_as_unnamed(self):
        self.path.write_text(json.dumps({"account": "acct_ab12cd", "headers": {
            "anthropic-ratelimit-unified-status": "allowed", "anthropic-ratelimit-unified-5h-utilization": "0.1",
            "anthropic-ratelimit-unified-7d-utilization": "0.2"}}))
        self.assertIn("  unnamed (acct_ab12cd): 5h ?, 7d ? used, checked never",
                      self._read_quota(["read-quota.py", "--accounts"]))


class Dashboard(Workspace):
    PRIVATE = (EMAIL, "Org A", "Org B", "claude_team", "claude_max")

    def setUp(self):
        super().setUp()
        with mock.patch.dict(os.environ, {"SUTANDO_WORKSPACE": str(self.ws), "SUTANDO_TEST_MODE": "1"}):
            self.dash = _load("dashboard_identity", ROOT / "src" / "dashboard.py")
        self.dash.WORKSPACE_DIR = self.ws
        self.sl(self.other, five=90)
        self.sl(self.core)

    def _outputs(self):
        """(the rendered page, the JSON response's system block plus the chart) through the production reader."""
        stats = lambda: {"disk_free": "1GB", "battery": "1%", "charging": False,  # noqa: E731
                         "quota": self.dash.get_quota_status()}
        with mock.patch.object(self.dash, "get_system_stats", stats), \
                mock.patch.object(self.dash, "get_health", lambda: []), \
                mock.patch.object(self.dash.quota_projection, "record_sample", lambda *a, **k: None):
            page = self.dash.render_dashboard()
            body = json.dumps({"system": self.dash.get_system_stats()})
            _code, chart = self.dash.quota_chart_response()
        return page, body + chart.decode()

    def test_no_dashboard_output_names_an_account_whatever_the_bind(self):
        self.assertIn("Org B", self.path.read_text(), "the record on disk does name both")
        for bind in ("127.0.0.1", "0.0.0.0", "198.51.100.7", None):
            env = {} if bind is None else {"DASHBOARD_BIND": bind}
            with self.subTest(bind=bind), mock.patch.dict(os.environ, env):
                page, body = self._outputs()
                for private in self.PRIVATE:
                    self.assertNotIn(private, page)
                    self.assertNotIn(private, body)
                self.assertNotIn('"identity"', body)
                self.assertIn(f">acct_{self.a[:6]}<", page)
                self.assertNotIn("unnamed", page)
                self.assertIn(self.b, body, "the other login's row stays, without its name")

    def test_identities_are_stripped_at_the_top_level_and_under_accounts(self):
        rec = self.rec()
        out = self.dash._quota_without_identities(rec)
        self.assertNotIn("identity", out)
        self.assertEqual([k for k, e in out["accounts"].items() if "identity" in e], [])
        self.assertEqual(out["accounts"][self.b]["utilization_5h"], 0.9)
        self.assertIn("identity", rec["accounts"][self.b], "the caller's record is not changed")
        self.assertEqual(self.dash._quota_without_identities({"accounts": {"k": 1}}), {"accounts": {"k": 1}})
        self.assertIsNone(self.dash._quota_without_identities(None))

    def test_the_tile_shows_the_opaque_label_even_for_a_named_record(self):
        named = {"account": "acct_ab12cd", "identity": {"label": EMAIL + " \u00b7 Org A"}}
        self.assertEqual(self.dash._quota_account_label(named), "acct_ab12cd")
        self.assertEqual(self.dash._quota_account_label({"available": True}), "")


class _Launched(Workspace):
    STORED = True  # the folder holds a stored sign-in file, so a running session keeps its sign-in
    CORE_ENV = {"SUTANDO_CORE_SESSION": "1"}
    SEAT = "sutando-w1"
    WORKER_ENV = {"SUTANDO_WORKER_ID": "w1", "SUTANDO_TMUX_SESSION": SEAT, "SUTANDO_CORE_SESSION": ""}

    def setUp(self):
        super().setUp()
        import core_limit_hold as clh
        import statusline_config as cfg
        self.clh = clh
        patch = mock.patch.object(cfg, "workspace", return_value=self.ws)
        patch.start()
        self.addCleanup(patch.stop)
        self.mod = _load("statusline_record_launch", SCRIPTS / "statusline-record.py")
        self.old, self.new = f"{EMAIL} · Org A", f"{EMAIL} · Org B"
        if self.STORED:
            (Path(self.core) / clh.STORED_SIGNIN).touch()

    def line(self, folder, env):
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": folder, **env}):
            return self.mod._account_label()

    def switch(self, folder):
        self._login(Path(folder), ORG_B)

    def record(self, env, now=T0 + 60, five=55, wrote=True):
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": self.core, **env}):
            self.assertEqual(self.sl(self.core, now=now, five=five), wrote)
        return self.rec()


class LaunchAccount(_Launched):
    """With a stored sign-in file a running session keeps the account it launched with; its folder's
    new sign-in reaches it only on a restart, so the status line names the launch account and the restart."""

    def test_the_core_after_a_switch_names_its_launch_account_and_the_restart(self):
        self.sl(self.core)                                  # the quota record names A
        self.clh.record_launch_account(self.ws, self.a)
        self.assertEqual(self.line(self.core, self.CORE_ENV), self.old)
        self.switch(self.core)
        self.assertEqual(self.line(self.core, self.CORE_ENV), f"{self.old} · restart to use {self.new}")
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": self.core, **self.CORE_ENV}):
            self.assertEqual(self.mod._short_line(_status()),
                             f"Opus · 5h 42% · 7d 7% · {self.old} · restart to use {self.new}")

    def test_a_worker_after_a_switch_names_its_launch_account_and_the_restart(self):
        self.sl(self.core)
        self.clh.record_launch_account(self.ws, self.a, seat=self.SEAT, config_dir=self.core)
        self.switch(self.core)
        self.assertEqual(self.line(self.core, self.WORKER_ENV), f"{self.old} · restart to use {self.new}")

    def test_a_launch_account_the_record_does_not_name_is_the_previous_account(self):
        self.clh.record_launch_account(self.ws, self.a)
        self.switch(self.core)
        self.assertEqual(self.line(self.core, self.CORE_ENV), "previous account · restart to switch")
        self.assertNotIn(self.a, self.line(self.core, self.CORE_ENV))

    def test_unknown_launch_account_or_no_change_keeps_todays_label(self):
        self.sl(self.core)
        self.switch(self.core)
        self.assertEqual(self.line(self.core, self.CORE_ENV), self.new, "no launch on record")
        self.clh.record_launch_account(self.ws, None)
        self.assertEqual(self.line(self.core, self.CORE_ENV), self.new, "launch account unread")
        self.clh.record_launch_account(self.ws, self.b)
        self.assertEqual(self.line(self.core, self.CORE_ENV), self.new, "launched on the folder's account")
        self.clh.record_launch_account(self.ws, self.a)
        self.assertEqual(self.line(self.core, {}), self.new, "neither the core nor a worker")
        self.assertEqual(self.line(self.core, {"SUTANDO_WORKER_ID": "w1"}), self.new, "a worker with no seat")
        with mock.patch.object(self.clh, "session_account_change", side_effect=OSError):
            self.assertEqual(self.line(self.core, self.CORE_ENV), self.new)

    def test_a_launch_replacing_the_record_mid_check_never_pairs_two_runs(self):
        """A launch on B rewrites the record while the folder is read: the pair stays one snapshot's."""
        self.sl(self.core)
        self.clh.record_launch_account(self.ws, self.a)
        self.switch(self.core)
        real = self.clh.account_fingerprint

        def read_while_relaunched(folder):
            self.clh.record_launch_account(self.ws, self.b)
            return real(folder)
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": self.core}), \
                mock.patch.object(self.clh, "account_fingerprint", side_effect=read_while_relaunched):
            change = self.clh.session_account_change(self.ws, self.CORE_ENV)
        self.assertEqual(change, (self.a, self.b, self.clh.HELD))

    def test_a_core_launch_whose_account_is_unread_replaces_the_last_runs(self):
        self.clh.record_launch_account(self.ws, self.a)
        self.clh.record_launch_account(self.ws, None)
        self.assertIsNone(self.clh.running_account(self.ws))

    def test_a_session_launched_on_a_files_its_usage_under_a_after_its_folder_signs_in_to_b(self):
        self.sl(self.core)
        self.clh.record_launch_account(self.ws, self.a)
        self.switch(self.core)
        rec = self.record(self.CORE_ENV)
        self.assertNotIn(self.b, rec["accounts"], "B's trend never carries A's usage")
        self.assertEqual(rec["accounts"][self.a]["utilization_5h"], 0.55)
        self.assertEqual(rec["accounts"][self.a]["identity"]["label"], self.old)
        self.assertEqual((rec["account"], rec["utilization_5h"]), (self.a, 0.55))

    def test_a_worker_launched_on_a_files_under_a_and_leaves_a_core_on_b_alone(self):
        self.clh.record_launch_account(self.ws, self.b)
        self.clh.record_launch_account(self.ws, self.a, seat=self.SEAT, config_dir=self.core)
        self.switch(self.core)
        self.sl(self.core, five=10)                             # the core, on B, owns the top level
        rec = self.record(self.WORKER_ENV)
        self.assertEqual(rec["accounts"][self.a]["utilization_5h"], 0.55)
        self.assertEqual((rec["account"], rec["utilization_5h"]), (self.b, 0.1))

    def test_a_core_on_a_keeps_the_top_level_while_a_worker_moved_to_b_writes_between_its_writes(self):
        self.sl(self.core)
        self.clh.record_launch_account(self.ws, self.a)
        self.switch(self.core)
        self.clh.record_launch_account(self.ws, self.b, seat=self.SEAT, config_dir=self.core)
        for i, env in enumerate([self.CORE_ENV, self.WORKER_ENV] * 2):
            rec = self.record(env, T0 + 60 * (i + 1), 50 + i)
            self.assertEqual((rec["account"], rec["utilization_5h"]), (self.a, 0.5 if i < 2 else 0.52), i)
        self.assertEqual(rec["accounts"][self.b]["utilization_5h"], 0.53)

    def test_the_folder_decides_the_top_level_only_while_the_cores_account_is_unknown(self):
        self.switch(self.core)
        self.clh.record_launch_account(self.ws, self.b, seat=self.SEAT, config_dir=self.core)
        self.clh.record_launch_account(self.ws, None)
        self.assertEqual(self.record(self.WORKER_ENV)["account"], self.b, "unknown: the shared folder's")
        self.clh.record_launch_account(self.ws, self.a)
        rec = self.record(self.WORKER_ENV, T0 + 120, 60)
        self.assertEqual((rec["account"], rec["utilization_5h"]), (self.b, 0.55), "a core on A: B is not the core's")
        self.assertEqual(rec["accounts"][self.b]["utilization_5h"], 0.6)

    def test_an_untracked_or_unread_session_files_nothing_and_a_tracked_one_files_under_its_account(self):
        path = self.ws / "state" / "quota-state.json"
        self.switch(self.core)
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": self.core, **self.CORE_ENV}):
            self.assertFalse(self.sl(self.core), "no launch record: untracked, not unchanged")
            self.clh.record_launch_account(self.ws, None)
            self.assertFalse(self.sl(self.core, now=T0 + 120), "the launch account was unread")
            (self.ws / "state" / self.clh.LAUNCH_ACCOUNT_FILE).write_text("{not json")
            self.assertFalse(self.sl(self.core, now=T0 + 150), "a corrupt launch record")
        self.assertFalse(path.exists())
        self.clh.record_launch_account(self.ws, self.b)
        self.assertEqual(self.record(self.CORE_ENV, T0 + 180, 57)["accounts"][self.b]["utilization_5h"], 0.57)
        self.clh.record_launch_account(self.ws, self.a)
        unplaced = {"SUTANDO_CORE_SESSION": "0"}
        self.assertEqual(self.record(unplaced, T0 + 240, 58, wrote=False)["accounts"][self.b]["utilization_5h"], 0.57,
                         "neither the core nor a worker: its account is unknown, so nothing is filed")
        with mock.patch.object(self.clh, "session_account_change", side_effect=OSError):
            rec = self.record(self.CORE_ENV, T0 + 300, 59, wrote=False)
        self.assertEqual((rec["accounts"][self.b]["utilization_5h"], list(rec["accounts"])), (0.57, [self.b]),
                         "on A with its change unread: never filed under the folder's B")
        with mock.patch.object(self.clh, "own_launch_record", side_effect=OSError):
            rec = self.record(self.CORE_ENV, T0 + 360, 61, wrote=False)
        self.assertEqual(rec["accounts"][self.b]["utilization_5h"], 0.57, "launch record unread: untracked")

    def test_a_launch_replacing_the_record_mid_check_never_files_under_two_runs_pairing(self):
        self.clh.record_launch_account(self.ws, self.a)
        self.switch(self.core)
        real = self.clh.account_fingerprint

        def read_while_relaunched(folder):
            self.clh.record_launch_account(self.ws, self.b)
            return real(folder)
        with mock.patch.object(self.clh, "account_fingerprint", side_effect=read_while_relaunched), \
                mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": self.core, **self.CORE_ENV}):
            self.sl(self.core)
        path = self.ws / "state" / "quota-state.json"
        filed = list(json.loads(path.read_text())["accounts"]) if path.exists() else []
        self.assertIn(filed, ([], [self.a]), "never the relaunch's account for the earlier run's reading")

    def test_the_record_label_is_read_only_for_the_digest_asked(self):
        self.sl(self.core)
        self.assertEqual(qr.recorded_label(self.ws, self.a), self.old)
        self.assertIsNone(qr.recorded_label(self.ws, self.b))
        self.assertIsNone(qr.recorded_label(self.ws, None))



ORG_C = ORG_A | {"organizationUuid": "cccccccc-0000-0000-0000-000000000003", "organizationName": "Org C"}
# Each account's usage windows end at their own times: what tells one account's reading from another's.
RESETS = {"a": (T0 + 4 * 3600, T0 + 5 * 86400), "b": (T0 + 3 * 3600, T0 + 6 * 86400),
          "c": (T0 + 2 * 3600, T0 + 4 * 86400)}


def _reading(spent, of="a", five=42):
    r5, r7 = RESETS[of]
    return {"model": {"id": "claude-opus-5-5", "display_name": "Opus"}, "cost": {"total_api_duration_ms": spent},
            "rate_limits": {"five_hour": {"used_percentage": five, "resets_at": r5},
                            "seven_day": {"used_percentage": 7, "resets_at": r7}}}


class MovedInPlace(_Launched):
    """With no stored sign-in file a running session takes its folder's new sign-in with its next
    request. Only a reading that shows another account's usage windows proves it has: until then its
    readings and limits are filed under neither account."""

    STORED = False

    def setUp(self):
        super().setUp()
        patch = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": self.core})
        patch.start()
        self.addCleanup(patch.stop)
        self.c, self.third = ca.account_digest(ORG_C), f"{EMAIL} · Org C"

    def run_line(self, spent, of="a"):
        raw = json.dumps(_reading(spent, of)).encode()
        with mock.patch.dict(os.environ, self.CORE_ENV), redirect_stdout(io.StringIO()) as out, \
                mock.patch.object(sys, "stdin", mock.Mock(buffer=io.BytesIO(raw))), \
                mock.patch.object(self.clh.time, "time", return_value=T0 + 60):
            self.mod.main()
        return out.getvalue().strip()

    def seen(self, env, spent, of="a", now=T0 + 60):
        self.clh.observe_session_use(self.ws, _reading(spent, of), env, now=now)

    def launch(self, env):
        seat = self.SEAT if env is self.WORKER_ENV else None
        self.clh.record_launch_account(self.ws, self.a, seat=seat, config_dir=self.core if seat else None)
        return seat

    def change(self, env=None):
        return self.clh.session_account_change(self.ws, env or self.CORE_ENV)

    def files(self, env, of, now=T0 + 60, five=55):
        with mock.patch.dict(os.environ, env):
            return qr.record_statusline(self.ws, _reading(0, of, five), now=now, config_dir=self.core,
                                        core_dir=self.core)

    def moved_to_b(self, env=None):
        env = env or self.CORE_ENV
        self.sl(self.core)
        self.launch(env)
        self.switch(self.core)
        self.seen(env, 1)
        self.seen(env, 2, "b")

    def test_a_reading_of_the_new_accounts_windows_names_it_and_no_restart(self):
        for env in (self.CORE_ENV, self.WORKER_ENV):
            with self.subTest(env=env):
                self._login(Path(self.core), ORG_A)
                self.sl(self.core)
                seat = self.launch(env)
                self.seen(env, 500)                              # before the switch: on its launch account
                self.assertIsNone(self.change(env))
                self.switch(self.core)
                self.seen(env, 500)
                self.assertEqual(self.line(self.core, env), f"{self.old} · next request uses {self.new}")
                self.assertEqual(self.clh.account_in_use(self.ws, seat), self.a)
                self.seen(env, 500)
                self.assertEqual(self.change(env), (self.a, self.b, self.clh.PENDING))
                self.seen(env, 900, "b")
                self.assertEqual(self.line(self.core, env), self.new)
                self.assertIsNone(self.change(env))
                self.assertEqual(self.clh.account_in_use(self.ws, seat), self.b)
                self.seen(env, 100, "a")
                self.assertEqual(self.line(self.core, env), self.new, "moved stays moved")

    def test_a_first_reading_after_the_switch_that_is_already_the_new_accounts_proves_the_move(self):
        self.sl(self.core)
        self.launch(self.CORE_ENV)
        self.seen(self.CORE_ENV, 1)                              # idle on A through the switch
        self.switch(self.core)
        self.assertEqual(self.change(), (self.a, self.b, self.clh.PENDING))
        self.seen(self.CORE_ENV, 2, "b")                         # its first line since is B's answer
        self.assertIsNone(self.change())
        self.assertEqual(self.clh.account_in_use(self.ws), self.b)
        self.assertTrue(self.files(self.CORE_ENV, "b"))
        self.assertEqual((self.rec()["account"], self.rec()["utilization_5h"]), (self.b, 0.55))
        self._login(Path(self.core), ORG_C)                      # B -> C: left from B's own readings
        self.seen(self.CORE_ENV, 3, "c")
        self.assertEqual(self.clh.account_in_use(self.ws), self.c)

    def test_a_reset_a_few_seconds_off_is_the_same_window(self):
        self.sl(self.core)
        self.launch(self.CORE_ENV)
        self.seen(self.CORE_ENV, 1)
        self.switch(self.core)
        drift = _reading(2)
        drift["rate_limits"]["five_hour"]["resets_at"] += 1
        self.clh.observe_session_use(self.ws, drift, self.CORE_ENV, now=T0 + 60)
        self.assertEqual(self.change(), (self.a, self.b, self.clh.PENDING))

    def partial(self, spent, five=0, seven=None, now=T0 + 60):
        """A reading of A's five-hour window moved by `five` seconds, and its seven-day one by `seven` or absent."""
        status = _reading(spent)
        status["rate_limits"]["five_hour"]["resets_at"] += five
        if seven is None:
            del status["rate_limits"]["seven_day"]
        else:
            status["rate_limits"]["seven_day"]["resets_at"] += seven
        self.clh.observe_session_use(self.ws, status, self.CORE_ENV, now=now)
        return status

    def test_a_window_missing_from_a_reading_is_no_proof(self):
        self.sl(self.core)
        self.launch(self.CORE_ENV)
        self.seen(self.CORE_ENV, 1)
        self.switch(self.core)
        status = self.partial(2)                                 # the same 5h reset, no 7d field
        self.assertEqual(self.change(), (self.a, self.b, self.clh.PENDING))
        self.assertEqual(self.clh.account_in_use(self.ws), self.a)
        with mock.patch.dict(os.environ, self.CORE_ENV):
            self.assertFalse(qr.record_statusline(self.ws, status, now=T0 + 60, config_dir=self.core,
                                                  core_dir=self.core))
        self.clh.observe_session_use(self.ws, {"cost": {"total_api_duration_ms": 3}}, self.CORE_ENV, now=T0 + 60)
        self.assertEqual(self.change(), (self.a, self.b, self.clh.PENDING), "no window at all is no proof either")

    def test_a_window_in_both_readings_proves_the_move_only_when_its_reset_is_over_a_minute_off(self):
        slack = int(self.clh.RESET_SLACK_S)
        for seven, moved in ((slack + 1, True), (slack - 1, False), (-slack - 1, True), (-slack, False)):
            with self.subTest(seven=seven):
                self._login(Path(self.core), ORG_A)
                self.clh.record_launch_account(self.ws, self.a, now=T0 + seven)   # each case its own run
                self.seen(self.CORE_ENV, 1)
                self.switch(self.core)
                self.partial(2, seven=seven)
                self.assertEqual(self.clh.account_in_use(self.ws), self.b if moved else self.a)

    def test_a_late_partial_reading_of_the_account_left_is_not_filed(self):
        self.moved_to_b()
        partial = _reading(0)
        del partial["rate_limits"]["seven_day"]
        self.assertTrue(self.clh.reading_of_account_left(self.ws, partial, self.CORE_ENV, now=T0 + 60))
        self.assertFalse(self.clh.reading_of_account_left(self.ws, {}, self.CORE_ENV, now=T0 + 60))

    def test_a_switch_away_and_back_starts_over(self):
        self.sl(self.core)
        self.launch(self.CORE_ENV)
        self.switch(self.core)
        for spent in (1, 2, 3):
            self.seen(self.CORE_ENV, spent)
        self.assertEqual(self.change()[2], self.clh.LIKELY)
        self._login(Path(self.core), ORG_A)
        self.clh.observe_session_switch(self.ws, None, T0 + 61)  # seen by a monitor, not by this session
        self.switch(self.core)
        self.seen(self.CORE_ENV, 3)
        self.assertEqual(self.change(), (self.a, self.b, self.clh.PENDING), "the same account, a later switch")

    def test_a_request_in_flight_across_the_change_proves_nothing_and_files_nothing(self):
        self.sl(self.core)
        self.launch(self.CORE_ENV)
        self.switch(self.core)
        self.seen(self.CORE_ENV, 1)
        self.seen(self.CORE_ENV, 2)                              # the old account's request finishing
        self.assertEqual(self.change(), (self.a, self.b, self.clh.PENDING))
        self.assertEqual(self.line(self.core, self.CORE_ENV), f"{self.old} · next request uses {self.new}")
        self.assertFalse(self.files(self.CORE_ENV, "a"))
        self.assertEqual(self.clh.account_in_use(self.ws), self.a)
        self.seen(self.CORE_ENV, 3)                              # a second one, still showing A's windows
        self.assertEqual(self.change(), (self.a, self.b, self.clh.LIKELY))
        self.assertEqual(self.line(self.core, self.CORE_ENV), self.new, "the line no longer waits on a restart")
        self.assertFalse(self.files(self.CORE_ENV, "a"), "A's numbers are never filed under B")
        self.assertEqual((self.rec()["account"], list(self.rec()["accounts"])), (self.a, [self.a]))
        self.assertEqual(qa.core_current_account(self.ws), self.a)
        self.seen(self.CORE_ENV, 4, "b")
        self.assertIsNone(self.change())
        self.assertTrue(self.files(self.CORE_ENV, "b"))
        self.assertEqual((self.rec()["account"], self.rec()["utilization_5h"]), (self.b, 0.55))

    def test_a_late_answer_from_the_account_left_is_not_filed_under_the_new_one(self):
        self.moved_to_b()
        self.assertFalse(self.files(self.CORE_ENV, "a", five=99), "sent before the move, answered after")
        self.assertTrue(self.files(self.CORE_ENV, "b"))
        self.assertEqual(self.rec()["utilization_5h"], 0.55)
        late = T0 + 61 + self.clh.MOVE_SETTLE_S
        self.assertFalse(self.files(self.CORE_ENV, "a", now=late, five=56), "A's windows never replace B's open ones")
        self.assertFalse(self.clh.reading_of_account_left(self.ws, _reading(0), {}, now=T0 + 60), "not a known session")
        with mock.patch.object(self.clh, "reading_of_account_left", side_effect=OSError):
            self.assertTrue(self.files(self.CORE_ENV, "b", now=late + 1), "unread is filed as before")
        use = self.ws / "state" / self.clh.SIGNIN_USE_FILE
        use.write_text(json.dumps({**json.loads(use.read_text()), "moved_at": None}))
        self.assertFalse(self.clh.reading_of_account_left(self.ws, _reading(0), self.CORE_ENV, now=T0 + 60))

    def test_a_limit_hit_before_the_move_is_proved_is_filed_under_neither_account(self):
        self.sl(self.core)
        self.launch(self.CORE_ENV)
        self.switch(self.core)
        self.seen(self.CORE_ENV, 1)
        before = self.rec()
        with mock.patch.dict(os.environ, self.CORE_ENV):
            self.assertFalse(qr.record_rate_limit(self.ws, now=T0 + 70, config_dir=self.core, core_dir=self.core))
            self.assertEqual(self.rec(), before, "the launch account is not marked rejected")
            self.seen(self.CORE_ENV, 2, "b")
            later = T0 + 61 + self.clh.MOVE_SETTLE_S
            self.assertTrue(qr.record_rate_limit(self.ws, now=later, config_dir=self.core, core_dir=self.core))
        self.assertEqual(self.rec()["account"], self.b)
        self.assertNotIn("rejected_by", self.rec()["accounts"][self.a])

    def test_a_limit_just_after_the_move_is_filed_under_neither_account_and_later_under_the_one_in_use(self):
        self.moved_to_b()                                        # proved at T0 + 60
        self.assertTrue(self.files(self.CORE_ENV, "b"))
        before = self.rec()

        def limit(now):
            with mock.patch.dict(os.environ, self.CORE_ENV):
                return qr.record_rate_limit(self.ws, now=now, config_dir=self.core, core_dir=self.core)

        self.assertFalse(limit(T0 + 70), "it may answer a request sent on A")
        self.assertFalse(limit(T0 + 60 + self.clh.MOVE_SETTLE_S))
        self.assertEqual(self.rec(), before, "B's availability is unchanged, and A's")
        self.assertTrue(qa.from_statusline(self.rec(), workspace=self.ws))
        with mock.patch.object(self.clh, "just_moved", side_effect=OSError):
            self.assertFalse(qr._just_moved(self.ws, T0 + 70), "unread is filed as before")
        self.assertFalse(self.clh.just_moved(self.ws, {}, now=T0 + 70), "not a known session")
        with mock.patch.object(self.clh, "_launch_record", side_effect=OSError):
            self.assertFalse(self.clh.just_moved(self.ws, self.CORE_ENV, now=T0 + 70))
            self.assertFalse(self.clh.reading_of_account_left(self.ws, _reading(0), self.CORE_ENV, now=T0 + 70))
        self.assertTrue(limit(T0 + 61 + self.clh.MOVE_SETTLE_S))
        rec = self.rec()
        self.assertEqual((rec["account"], rec["rejected_by"]), (self.b, "stopfailure"))
        self.assertNotIn("rejected_by", rec["accounts"][self.a])

    def test_each_switch_needs_its_own_proof(self):
        self.moved_to_b()                                        # A -> B, proved
        self.assertTrue(self.files(self.CORE_ENV, "b"))
        self._login(Path(self.core), ORG_A)                      # B -> A
        self.seen(self.CORE_ENV, 2, "b")
        self.assertEqual(self.change(), (self.b, self.a, self.clh.PENDING))
        self.assertEqual(self.line(self.core, self.CORE_ENV), f"{self.new} · next request uses {self.old}")
        self.seen(self.CORE_ENV, 3, "a")
        self.assertIsNone(self.change())
        self.assertEqual(self.clh.account_in_use(self.ws), self.a)
        self.switch(self.core)                                   # A -> B again: the first proof is spent
        self.assertEqual(self.change(), (self.a, self.b, self.clh.PENDING))
        self.seen(self.CORE_ENV, 3, "a")
        self.assertEqual(self.change(), (self.a, self.b, self.clh.PENDING))
        self.assertEqual(self.clh.account_in_use(self.ws), self.a)
        self.seen(self.CORE_ENV, 4, "b")
        self.assertEqual(self.clh.account_in_use(self.ws), self.b)

    def test_a_second_change_names_the_account_last_moved_to(self):
        self.moved_to_b()
        self.assertTrue(self.files(self.CORE_ENV, "b"))
        self._login(Path(self.core), ORG_C)
        self.assertEqual(self.change(), (self.b, self.c, self.clh.PENDING))
        self.assertEqual(self.line(self.core, self.CORE_ENV), f"{self.new} · next request uses {self.third}")
        self.assertEqual(self.clh.account_in_use(self.ws), self.b)
        self.assertEqual(qa.core_current_account(self.ws), self.b)

    def test_a_request_total_that_starts_over_is_counted_from_there(self):
        self.sl(self.core)
        self.launch(self.CORE_ENV)
        self.switch(self.core)
        self.seen(self.CORE_ENV, 900)
        self.seen(self.CORE_ENV, 100)                            # a new conversation: not a finished request
        self.seen(self.CORE_ENV, 200)
        self.assertEqual(self.change()[2], self.clh.PENDING)
        self.seen(self.CORE_ENV, 300)
        self.assertEqual(self.change()[2], self.clh.LIKELY)

    def test_windows_that_have_ended_are_not_compared(self):
        self.sl(self.core)
        self.launch(self.CORE_ENV)
        self.switch(self.core)
        self.clh.observe_session_use(self.ws, {"cost": {"total_api_duration_ms": 1}}, self.CORE_ENV, now=T0 + 60)
        self.seen(self.CORE_ENV, 2, "b")                         # the first windows seen: whose is not known
        self.assertEqual(self.change()[2], self.clh.PENDING)
        after = RESETS["b"][1] + 1
        self.seen(self.CORE_ENV, 3, "c", now=after)              # every kept window has ended: start over
        self.assertEqual(self.change()[2], self.clh.LIKELY)
        self.assertEqual(self.clh.account_in_use(self.ws), self.a)

    def test_the_whole_line_after_a_move_reads_as_any_session_on_the_new_account(self):
        self.sl(self.core)
        self.launch(self.CORE_ENV)
        self.switch(self.core)
        first, second = self.run_line(10), self.run_line(20, "b")
        self.assertEqual(first, f"Opus · 5h 42% · 7d 7% · {self.old} · next request uses {self.new}")
        self.assertEqual(second, f"Opus · 5h 42% · 7d 7% · {self.new}")
        self.assertEqual(self.rec()["account"], self.b, "the reading that proved the move files under B")

    def test_a_reading_that_cannot_be_kept_still_prints_the_line(self):
        self.sl(self.core)
        self.launch(self.CORE_ENV)
        self.switch(self.core)
        with mock.patch.object(self.clh, "observe_session_use", side_effect=OSError):
            self.assertEqual(self.run_line(10), f"Opus · 5h 42% · 7d 7% · {self.old} · next request uses {self.new}")

    def test_unknown_claims_neither_the_new_account_nor_a_restart(self):
        self.sl(self.core)
        self.launch(self.CORE_ENV)
        self.switch(self.core)
        for status in (None, {}, {"cost": None}, {"cost": {"total_api_duration_ms": True}},
                       {"rate_limits": {"five_hour": None, "seven_day": {"resets_at": True}}}):
            self.clh.observe_session_use(self.ws, status, self.CORE_ENV, now=T0 + 60)
        line = self.line(self.core, self.CORE_ENV)
        self.assertEqual(line, f"{self.old} · next request uses {self.new}")
        self.assertNotIn("restart", line)
        self.seen({}, 900, "b")                                  # not the core nor a worker: never its proof
        self.assertEqual(self.line(self.core, self.CORE_ENV), line)
        with mock.patch.object(self.clh, "observe_session_switch", return_value=None):
            self.seen(self.CORE_ENV, 900, "b")                   # the folder's switch unread: nothing kept
        self.assertEqual(self.line(self.core, self.CORE_ENV), line)
        (self.ws / "state" / self.clh.SIGNIN_USE_FILE).write_text("[]")
        self.assertEqual(self.line(self.core, self.CORE_ENV), line, "an unreadable record proves nothing")
        self.path.unlink()
        self.assertEqual(self.line(self.core, self.CORE_ENV), f"previous account · next request uses {self.new}")
        with mock.patch.object(self.clh, "write_status", side_effect=OSError):
            self.seen(self.CORE_ENV, 5)                          # never raises

    def test_a_stored_sign_in_file_keeps_the_restart_hint_whatever_was_seen(self):
        self.moved_to_b()
        (Path(self.core) / self.clh.STORED_SIGNIN).touch()
        self.seen(self.CORE_ENV, 3, "b")
        self.assertEqual(self.line(self.core, self.CORE_ENV), f"{self.old} · restart to use {self.new}")
        self.assertEqual(self.clh.account_in_use(self.ws), self.a)

    def test_proof_belongs_to_one_launch(self):
        self.moved_to_b()
        self.clh.record_launch_account(self.ws, self.a, now=T0 + 999)   # a new run on A: not yet moved
        self.assertEqual(self.change(), (self.a, self.b, self.clh.PENDING))
        self.seen(self.CORE_ENV, 1)
        self.seen(self.CORE_ENV, 2, "b")
        self.assertIsNone(self.change())

    def test_usage_files_under_the_new_account_once_moved_and_under_neither_before(self):
        self.sl(self.core)
        self.launch(self.CORE_ENV)
        self.switch(self.core)
        self.seen(self.CORE_ENV, 1)
        self.assertFalse(self.files(self.CORE_ENV, "a"))
        rec = self.rec()
        self.assertEqual((rec["account"], rec["utilization_5h"], list(rec["accounts"])), (self.a, 0.42, [self.a]))
        self.assertEqual(qa.core_current_account(self.ws), self.a)
        self.seen(self.CORE_ENV, 2, "b")
        self.assertTrue(self.files(self.CORE_ENV, "b"))
        rec = self.rec()
        self.assertEqual((rec["account"], rec["utilization_5h"]), (self.b, 0.55), "the core's numbers are B's now")
        self.assertEqual(rec["accounts"][self.a]["utilization_5h"], 0.42, "A keeps its own last reading")
        self.assertEqual(rec["identity"]["label"], self.new)
        self.assertEqual(qa.core_current_account(self.ws), self.b)
        self.assertTrue(qa.from_statusline(rec, workspace=self.ws))

    def test_a_moved_worker_files_under_the_new_account_beside_a_core_not_yet_moved(self):
        self.sl(self.core)
        self.launch(self.CORE_ENV)
        self.launch(self.WORKER_ENV)
        self.switch(self.core)
        self.seen(self.WORKER_ENV, 1)
        self.seen(self.WORKER_ENV, 2, "b")
        self.assertTrue(self.files(self.WORKER_ENV, "b"))
        rec = self.rec()
        self.assertEqual((rec["account"], rec["utilization_5h"]), (self.a, 0.42), "the core is still on A")
        self.assertEqual(rec["accounts"][self.b]["utilization_5h"], 0.55)


class OwnerOnly(Workspace):
    def mode(self):
        return self.path.stat().st_mode & 0o777

    @unittest.skipIf(os.name == "nt", "file modes do not apply")
    def test_the_record_is_written_owner_only_and_a_wider_file_is_tightened(self):
        self.assertTrue(self.sl(self.core))
        self.assertEqual(self.mode(), 0o600)
        os.chmod(self.path, 0o644)
        self.assertTrue(self.sl(self.core, now=T0 + 60))
        self.assertEqual(self.mode(), 0o600)
        os.chmod(self.path, 0o644)
        self.assertTrue(qr.record_rate_limit(self.ws, now=T0 + 90, config_dir=self.core, core_dir=self.core))
        self.assertEqual(self.mode(), 0o600)

    @unittest.skipIf(os.name == "nt", "file modes do not apply")
    def test_a_record_with_no_identity_is_written_the_same_way(self):
        bare = Path(self._tmp.name) / "bare"
        bare.mkdir()
        (bare / ".claude.json").write_text("{}")
        self.path.write_text("{}")
        os.chmod(self.path, 0o644)
        self.assertTrue(self.sl(str(bare)))
        self.assertEqual(self.mode(), 0o600)
        self.assertNotIn("identity", self.path.read_text())


if __name__ == "__main__":
    unittest.main()
