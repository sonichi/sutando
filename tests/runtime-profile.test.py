#!/usr/bin/env python3
"""The core's runtime profile (runtime_profile.v1): the builder reproduces the contract fixtures'
model, plan name and account identity for a Claude core and a Codex core; it carries no usage or limit state (that is
health.quota, quota_status.v1); its switch tokens are clicks the recovery executor admits; unknown
is null; a missing or broken input never raises; and contracts/runtime_profile.v1/ is pinned.

Run: python3 tests/runtime-profile.test.py
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ
from _helpers.launch_seat import seat_env

IN_CI = bool(os.environ.get("CI"))  # read before the environment is isolated
isolate_os_environ()

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

import codex_account
import core_limit_hold
import core_recovery_state
import core_session_model
import recovery_actions
import runtime_models
import runtime_profile as rp

CONTRACTS = REPO / "contracts" / "runtime_profile.v1"
# The consumers (ag2-space/ag2space-backend, ag2-space/cinny-webclient) pin their own copies.
CONTRACT_HASHES = {
    "README.md": "329aa15e6432ed886ae9c20381182fe57c9e909a1fc4dd82432498662c3cecbd",
    "heartbeat.claude.json": "d3b956b77bf0e0b92769d87b6ca82182072acacad133827fb4117f4055c1dce8",
    "heartbeat.codex.json": "f6d3adcda95fcd74ffa7acdd29910a83f3750833cf69afa8b8272fd46aaf806d",
    "heartbeat.limited.json": "22c78f0f95501624a8e4b3f7253fcbbdcbf901c0dc1c806c75789b998c5bdeb9",
    "response.claude.json": "97838535dbcf8ed3a9ff18cccfcda37c038e8b3dc67635661890c919f4af3060",
    "response.codex.json": "8142afabcc390e42dfd8b931f8550281d8ec830ada2f638e1d1893e38ef78866",
    "response.limited.json": "57cc952524e593d832a958825f37f09d8151843fbfef7d58b0df874083d15f60",
    "schema.json": "09c70a511085c8ea41ccb1dc79de53b6249c42f933e34881bd015d954dbecb02",
}
PICKER = (REPO / "tests" / "fixtures" / "pane-claude-model-picker.txt").read_text()
DIGEST = "3f9a2b" + "0" * 10  # core_limit_hold.account_fingerprint's shape: 16 hex


def block(name):
    return json.loads((CONTRACTS / name).read_text())["runtime_profile"]


def headers(**windows):
    """{"7d": (util, status, reset)} as the proxy's unified rate-limit headers."""
    out = {"anthropic-ratelimit-unified-status": "allowed"}
    for w, (util, status, reset) in windows.items():
        out[f"anthropic-ratelimit-unified-{w}-utilization"] = str(util)
        out[f"anthropic-ratelimit-unified-{w}-status"] = status
        out[f"anthropic-ratelimit-unified-{w}-reset"] = str(reset)
        if status == "rejected":
            out["anthropic-ratelimit-unified-status"] = "rejected"
    return out


#: What health.quota (quota_status.v1) carries; no key of the profile may restate it.
QUOTA_KEYS = {"usage_pct", "used_pct", "window", "resets_at", "resumes_at", "limited_until", "limit_state",
              "five_hour", "seven_day", "last_checked", "quota", "usage", "utilization"}


def keys_of(value):
    if isinstance(value, dict):
        return set(value) | {k for v in value.values() for k in keys_of(v)}
    if isinstance(value, list):
        return {k for v in value for k in keys_of(v)}
    return set()


def schema_validator(test):
    """The checked-in schema's validator; without jsonschema a local run skips and a CI run fails."""
    try:
        import jsonschema
    except ImportError:
        if IN_CI:
            test.fail("jsonschema is not installed in CI: the contract's schema checks would not run")
        test.skipTest("jsonschema is not installed; coerce() carries the same shape checks")
    return jsonschema.Draft202012Validator(json.loads((CONTRACTS / "schema.json").read_text()))


def claude(now, model="opus", **kw):
    args = dict(runtime="claude", model=rp.claude_model(model, [], "claude-opus-5-5"), offered=[],
                plan_name="Claude Max", account_digest=DIGEST, now=now)
    args.update(kw)
    return rp.derive(**args)


class Contract(unittest.TestCase):
    def test_contract_bytes_are_pinned(self):
        got = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(CONTRACTS.iterdir())}
        self.assertEqual(got, CONTRACT_HASHES)

    def test_every_heartbeat_fixture_is_a_block_the_validator_accepts(self):
        for case in ("claude", "codex", "limited"):
            body = json.loads((CONTRACTS / f"heartbeat.{case}.json").read_text())
            self.assertIn(rp.CAPABILITY, body["capabilities"])
            self.assertEqual(rp.coerce(body["runtime_profile"]), body["runtime_profile"], case)
            self.assertLessEqual(len(json.dumps(body["runtime_profile"])), rp.MAX_BYTES)

    def test_the_schema_accepts_what_the_builder_sends(self):
        validator = schema_validator(self)
        validator.validate(claude(1789999995))
        validator.validate(claude(1789999995, signed_in=WHO))

    def test_no_contract_file_carries_usage_or_limit_state(self):
        schema = json.loads((CONTRACTS / "schema.json").read_text())
        self.assertEqual(set(schema["$defs"]["plan"]["properties"]), {"account", "name"})
        self.assertEqual(schema["$defs"]["plan"]["required"], ["name"])
        for path in sorted(CONTRACTS.glob("*.json")):
            self.assertEqual(keys_of(json.loads(path.read_text())) & QUOTA_KEYS, set(), path.name)

    def test_the_validator_refuses_what_the_schema_refuses(self):
        good = block("heartbeat.claude.json")
        bad = [dict(good, extra=1), dict(good, v=2), dict(good, model=None),
               dict(good, plan=dict(good["plan"], account="someone@example.com")),
               dict(good, plan=dict(good["plan"], usage_pct=14)),
               dict(good, plan=dict(good["plan"], limited_until=None)),
               dict(good, plan={"account": "acct_3f9a2b"}),
               dict(good, switch_options=[{"token": "opus; rm", "display_name": "x"}]),
               dict(good, workers=[{"worker_id": "../w"}])]
        for b in bad:
            self.assertIsNone(rp.coerce(b), b)

    def test_identity_is_optional_and_refused_unless_exactly_the_schemas(self):
        good = block("heartbeat.claude.json")
        self.assertEqual(rp.coerce(good)["identity"], {"email": "owner@example.com", "organization": "Example Org"})
        bare = {k: v for k, v in good.items() if k != "identity"}
        self.assertEqual(rp.coerce(bare), bare, "absent when unknown")
        for who in ({"email": "owner@example.com"}, {"organization": "Example Org"}):
            self.assertIsNotNone(rp.coerce(dict(good, identity=who)), who)
        bad = [None, {}, [], "owner@example.com", {"email": "owner@example.com", "uuid": "u-1"},
               {"email": "not an email"}, {"email": "a@b"}, {"email": "x" * 250 + "@e.co"},
               {"email": "a\n@example.com"}, {"organization": ""}, {"organization": " Org"},
               {"organization": "x" * 121}, {"organization": "Org\x00"}, {"email": None},
               {"email": "a@" + "b" * 260 + ".co"}, {"email": "a\x1b[31m@b.co"}, {"email": "a\u202e@b.co"}]
        for who in bad:
            self.assertIsNone(rp.coerce(dict(good, identity=who)), who)
        validator = schema_validator(self)
        validator.validate(good)
        for who in ({}, {"email": "owner@example.com", "uuid": "u-1"}, {"email": "not an email"},
                    {"organization": "x" * 121}):
            self.assertFalse(validator.is_valid(dict(good, identity=who)), who)


class Shapes(unittest.TestCase):
    """Every malformed part is refused, and every input the builder cannot read is unknown."""

    def test_malformed_parts_are_refused(self):
        good = block("heartbeat.claude.json")
        opt = {"token": "o0123456789ab", "display_name": "Sonnet 5"}
        worker = {"worker_id": "w1"}
        bad = [dict(good, switch_options=[opt] * 7), dict(good, switch_options=["x"]),
               dict(good, plan=[]), dict(good, plan={"name": ""}),
               dict(good, workers={}), dict(good, workers=[worker] * 17),
               dict(good, workers=[dict(worker, model={"id": "x"})]),
               dict(good, workers=[dict(worker, plan={"name": "x", "window": "5h"})]),
               dict(good, workers=[dict(worker, extra=1)])]
        for b in bad:
            self.assertIsNone(rp.coerce(b), b)

    def test_unreadable_models_are_unknown(self):
        self.assertIsNone(rp._claude_model_from_id("gpt-5.5"))
        self.assertIsNone(rp._claude_model_from_id("claude-opus-20250101"), "a date alone is no version")
        self.assertIsNone(rp.claude_model("gpt-5.5", [], "claude-opus-5-5"))
        self.assertIsNone(rp.claude_model("default", [{"arg": "default", "model": "Something"}], None))
        self.assertEqual(rp.claude_model("default", [{"arg": "default", "model": "Opus 5.5"}], None)["id"],
                         "claude-opus-5-5")

    def test_at_most_six_switches_and_only_named_rows(self):
        rows = [{"key": f"o{i:012x}", "label": "Sonnet 5", "model": "Sonnet 5"} for i in range(8)] \
            + [{"key": "bad key", "label": "x", "model": "Sonnet 5"}]
        got = rp.switch_options("claude", rows)
        self.assertEqual(len(got), rp.MAX_OPTIONS)
        self.assertEqual(got[0]["display_name"], "Claude Sonnet 5")

    def test_an_unresolvable_runtime_is_unknown(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("sutando_config.resolve_core_runtime", side_effect=RuntimeError("no config")):
            self.assertIsNone(rp._runtime(Path(tmp)))
            self.assertIsNone(rp.read(Path(tmp)))

    def test_show_prints_the_block_and_changes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("workspace_default.resolve_workspace", return_value=Path(tmp)), \
                mock.patch.object(rp, "read", return_value=None) as read, \
                mock.patch("sys.stdout") as out:
            self.assertEqual(rp.main(["show"]), 0)
            self.assertEqual(list(Path(tmp).iterdir()), [])
        read.assert_called_once()
        out.write.assert_any_call("null")


class ClaudeCore(unittest.TestCase):
    def test_a_claude_core_reads_as_the_fixture(self):
        for case in ("claude", "limited"):
            want = block(f"heartbeat.{case}.json")
            got = claude(want["reported_at"])
            self.assertEqual((got["v"], got["reported_at"], got["model"], got["plan"], got["workers"]),
                             (1, want["reported_at"], want["model"], want["plan"], []), case)

    def test_the_plan_is_its_name_and_account_and_nothing_about_usage(self):
        got = claude(1789999995)
        self.assertEqual(got["plan"], {"account": "acct_3f9a2b", "name": "Claude Max"})
        self.assertEqual(keys_of(got) & QUOTA_KEYS, set(), "quota rides health.quota, never the profile")

    def test_no_plan_name_means_no_plan_and_a_non_digest_never_becomes_the_account(self):
        self.assertIsNone(claude(1789999995, plan_name=None)["plan"])
        plan = claude(1789999995, account_digest="someone@example.com")["plan"]
        self.assertNotIn("account", plan)

    def test_the_model_is_named_by_version_never_by_alias(self):
        self.assertEqual(rp.claude_model("claude-sonnet-5[1m]", [], None),
                         {"id": "claude-sonnet-5[1m]", "display_name": "Claude Sonnet 5", "runtime": "claude"})
        self.assertEqual(rp.claude_model("claude-haiku-4-5-20251001", [], None)["display_name"], "Claude Haiku 4.5")
        self.assertIsNone(rp.claude_model("opus", [], None), "an alias with no version source is unknown")
        self.assertIsNone(rp.claude_model("opus", [], "claude-sonnet-5"), "another family's request says nothing")
        self.assertIsNone(rp.claude_model(None, [], "claude-opus-5-5"))
        self.assertIsNone(rp.derive(runtime="claude", model=None, offered=[], plan_name="Claude Max",
                                    account_digest=DIGEST, now=1),
                          "an unknown core model sends no block: the schema requires one")


WHO = {"email": "owner@example.com", "organization": "Example Org"}


class Identity(unittest.TestCase):
    """The signed-in account's email and organisation: each member bounded and dropped on its own."""

    def test_a_claude_core_carries_the_fixtures_identity(self):
        want = block("heartbeat.claude.json")["identity"]
        acct = {"accountUuid": "u-1", "emailAddress": "owner@example.com", "organizationName": "Example Org",
                "organizationRole": "admin", "organizationUuid": "o-1", "planDisplayName": "Claude Max"}
        got = claude(1789999995, signed_in=rp_identity(acct))
        self.assertEqual(got["identity"], want)
        self.assertEqual(set(got["identity"]), {"email", "organization"}, "no type, role, label or uuid")

    def test_each_member_is_dropped_on_its_own_and_none_left_is_no_key(self):
        self.assertEqual(claude(1, signed_in={"email": "not an email", "organization": "Example Org"})["identity"],
                         {"organization": "Example Org"})
        self.assertEqual(claude(1, signed_in={"email": "owner@example.com", "organization": "x" * 121})["identity"],
                         {"email": "owner@example.com"})
        for account in (None, {}, {"email": "", "organization": ""}, {"label": "owner@example.com"}, "x"):
            self.assertNotIn("identity", claude(1, signed_in=account), account)

    def test_a_codex_block_carries_an_email_it_is_given(self):
        want = block("heartbeat.codex.json")
        rows = [{"key": "o0123456789ab", "label": "GPT-5.5", "model": "gpt-5.5", "arg": None, "current": True}]
        got = rp.derive(runtime="codex", model=rp.codex_model(rows), offered=[], plan_name=None, account_digest=None,
                        now=want["reported_at"],
                        signed_in={"email": "owner@example.com", "plan": "pro", "kind": "chatgpt"})
        self.assertEqual(got["identity"], want["identity"])


def rp_identity(acct):
    import claude_account
    return claude_account.account_identity(acct)


class Labels(unittest.TestCase):
    """Names a client shows come from validated ids or a plain plan name, never copied free text."""

    def test_a_plan_name_that_is_not_a_plain_name_is_dropped(self):
        for name in ("Claude Max", "Ultra", "Claude Max 20x", "Pro+"):
            self.assertEqual(claude(1789999995, plan_name=name)["plan"]["name"], name)
        for name in ("someone@example.com", "sk-ant-api03-AbCdEf0123456789", "/Users/someone/.claude",
                     "Max 0123456789abcdef", "Claude Max (team: acme)", "a b c d e"):
            self.assertIsNone(claude(1789999995, plan_name=name)["plan"], name)

    def test_a_switch_is_named_by_the_model_it_runs_not_the_pickers_text(self):
        rows = [{"key": "o0123456789ab", "label": "Opus 5.5 sk-ant-api03-secret", "model": "Opus 5.5",
                 "arg": "claude-opus-5-5"},
                {"key": "o0123456789ac", "label": "Sonnet 5 (1M context)", "model": "Sonnet 5",
                 "arg": "claude-sonnet-5[1m]"},
                {"key": "o0123456789ad", "label": "Mystery", "model": None, "arg": "x"}]
        self.assertEqual(rp.switch_options("claude", rows),
                         [{"token": "o0123456789ab", "display_name": "Claude Opus 5.5"},
                          {"token": "o0123456789ac", "display_name": "Claude Sonnet 5 (1M context)"}])

    def test_a_codex_model_is_named_from_its_id(self):
        row = {"key": "o1", "label": "gpt-5.5 sk-secret", "model": "gpt-5.5", "current": True}
        self.assertEqual(rp.codex_model([row]), {"id": "gpt-5.5", "display_name": "GPT-5.5", "runtime": "codex"})

    def test_the_account_label_is_the_recovery_records_own(self):
        self.assertEqual(claude(1789999995)["plan"]["account"], core_recovery_state.account_label(DIGEST))


class Switches(unittest.TestCase):
    """Each switch token is the runtime list's row key, a click the recovery executor admits."""

    def test_tokens_are_the_executors_own_allowlist(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            runtime_models.record(ws, "claude", runtime_models.parse_picker(PICKER, "claude"))
            rows = runtime_models.entries(ws, "claude")
            current = "opus"
            got = rp.derive(runtime="claude", model=rp.claude_model(current, rows, None),
                            offered=runtime_models.offer(ws, "claude", current, None), plan_name=None,
                            account_digest=None, now=1)
            with mock.patch.object(recovery_actions, "current_model", return_value=current):
                allowed = recovery_actions.switch_offer(ws, "claude")
        tokens = [o["token"] for o in got["switch_options"]]
        self.assertTrue(tokens)
        self.assertEqual(tokens, allowed[:rp.MAX_OPTIONS])
        for o in got["switch_options"]:
            self.assertIsNotNone(core_recovery_state.parse_action_id(f"switch_model:{o['token']}", "claude"), o)
            self.assertNotIn(o["token"], ("opus", "sonnet", "haiku", "default"))
        self.assertEqual(got["model"]["runtime"], "claude")

    def test_a_codex_core_offers_no_switch(self):
        row = {"key": "o0123456789ab", "label": "gpt-6-sol", "model": "gpt-6-sol", "arg": None, "current": False}
        self.assertEqual(rp.switch_options("codex", [row]), [])


class CodexCore(unittest.TestCase):
    def test_a_codex_core_reports_its_model_and_no_plan(self):
        want = block("heartbeat.codex.json")
        rows = [{"key": "o0123456789ab", "label": "GPT-5.5", "model": "gpt-5.5", "arg": None, "current": True}]
        got = rp.derive(runtime="codex", model=rp.codex_model(rows), offered=rows, plan_name="ChatGPT Pro",
                        account_digest=DIGEST, now=want["reported_at"])
        self.assertEqual(got, {"v": 1, "reported_at": want["reported_at"], "model": want["model"],
                               "switch_options": [], "plan": None, "workers": []})

    def test_no_current_row_is_no_model(self):
        self.assertIsNone(rp.codex_model([{"key": "o1", "label": "gpt-5.5", "model": "gpt-5.5", "current": False}]))


class Gather(unittest.TestCase):
    """The files on disk, end to end, and every broken input fails open."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name) / "ws"
        self.cfg = Path(tmp.name) / "cfg"
        (self.ws / "state").mkdir(parents=True)
        self.cfg.mkdir()
        p = mock.patch.dict(os.environ, seat_env(self.cfg, self.ws))
        p.start()
        self.addCleanup(p.stop)
        self.write("core-runtime.json", {"runtime": "claude", "session": "s", "started_at": 1})
        (self.cfg / "settings.json").write_text(json.dumps({"model": "opus"}))
        (self.cfg / ".claude.json").write_text(json.dumps({"oauthAccount": {
            "accountUuid": "u-1", "emailAddress": "someone@example.com", "planDisplayName": "Claude Max"}}))
        now = time.time()
        self.now = now
        self.digest = core_limit_hold.account_fingerprint(str(self.cfg))
        self.quota(now, 0.14)

    def write(self, name, data):
        (self.ws / "state" / name).write_text(data if isinstance(data, str) else json.dumps(data))

    def test_the_block_from_the_files(self):
        got = rp.read(self.ws)
        self.assertEqual(got["model"], {"id": "claude-opus-5-5", "display_name": "Claude Opus 5.5", "runtime": "claude"})
        self.assertEqual(set(got["plan"]), {"account", "name"})
        self.assertEqual(got["plan"]["name"], "Claude Max")
        self.assertRegex(got["plan"]["account"], r"^acct_[0-9a-f]{6}$")
        self.assertEqual(keys_of(got) & QUOTA_KEYS, set())
        self.assertEqual(got.pop("identity"), {"email": "someone@example.com"}, "the email rides only as identity")
        text = json.dumps(got)
        for private in ("someone@example.com", "u-1", str(self.cfg), str(self.ws)):
            self.assertNotIn(private, text)

    def test_a_team_seat_with_no_plan_display_name_reports_its_org_type(self):
        (self.cfg / ".claude.json").write_text(json.dumps({"oauthAccount": {
            "accountUuid": "u-1", "emailAddress": "someone@example.com", "organizationType": "claude_team"}}))
        self.assertEqual(rp.read(self.ws)["plan"]["name"], "Team")
        (self.cfg / ".claude.json").write_text(json.dumps({"oauthAccount": {
            "accountUuid": "u-1", "emailAddress": "someone@example.com", "organizationType": "claude_unknown"}}))
        self.assertIsNone(rp.read(self.ws)["plan"], "an org type with no known plan stays unreported")

    def test_the_identity_is_the_signed_in_accounts_and_absent_when_it_names_none(self):
        self.model_list()
        (self.cfg / ".claude.json").write_text(json.dumps({"oauthAccount": {
            "accountUuid": "u-1", "emailAddress": "someone@example.com", "organizationName": "Example Org",
            "organizationUuid": "o-1", "planDisplayName": "Claude Max"}}))
        self.assertEqual(rp.read(self.ws, self.now + 1)["identity"],
                         {"email": "someone@example.com", "organization": "Example Org"})
        (self.cfg / ".claude.json").write_text(json.dumps({"oauthAccount": {
            "accountUuid": "u-1", "planDisplayName": "Claude Max"}}))
        self.assertNotIn("identity", rp.read(self.ws, self.now + 1))

    def codex_core(self, auth):
        home = self.ws.parent / "codex-home"
        home.mkdir(exist_ok=True)
        if auth is not None:
            (home / "auth.json").write_text(json.dumps(auth))
        rows = [{"key": "gpt-5.5", "label": "gpt-5.5", "model": "gpt-5.5", "arg": None, "current": True}]
        self.write("core-runtime.json", {"runtime": "codex", "session": "s", "started_at": self.now - 60})
        runtime_models.record(self.ws, "codex", rows, now=self.now - 30)
        return home

    def test_a_codex_core_never_presents_its_cached_sign_in_as_the_account(self):
        """A sign-in file can outlive a session the provider has refused, so its email is not sent."""
        payload = json.dumps({"email": "someone@example.com"}).encode()
        jwt = "h." + __import__("base64").urlsafe_b64encode(payload).decode().rstrip("=") + ".s"
        for auth in ({"tokens": {"id_token": jwt, "access_token": "secret-token"}}, {"OPENAI_API_KEY": "sk-secret"}):
            home = self.codex_core(auth)
            self.assertFalse(codex_account.from_auth_file(home)["verified"], "the file is a cache")
            with mock.patch.object(codex_account, "home", return_value=home):
                got = rp.read(self.ws, self.now)
            self.assertEqual(got["model"]["id"], "gpt-5.5")
            self.assertNotIn("identity", got)
            for private in ("someone@example.com", "secret-token", "sk-secret"):
                self.assertNotIn(private, json.dumps(got))

    def quota(self, at, util, account=True):
        """The proxy's write; `account` True stamps the signed-in account's label, a str another's."""
        rec = {"last_checked": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at)),
               "last_request": {"model": "claude-opus-5-5"},
               "headers": headers(**{"7d": (util, "allowed", int(at) + 86400)})}
        if account:
            rec["account"] = self.label() if account is True else account
        self.write("quota-state.json", rec)

    def model_list(self):
        """The runtime's own list names the model, so it does not hang on the proxy's reading."""
        runtime_models.record(self.ws, "claude", runtime_models.parse_picker(PICKER, "claude"))

    def label(self):
        return core_recovery_state.account_label(core_limit_hold.account_fingerprint(str(self.cfg)))

    def sign_in(self, uuid):
        (self.cfg / ".claude.json").write_text(json.dumps({"oauthAccount": {
            "accountUuid": uuid, "emailAddress": "someone@example.com", "planDisplayName": "Claude Max"}}))

    def hold(self, **kw):
        self.write("core-limit-hold.json", dict({"status": "held", "until": self.now + 3600,
                                                 "account": self.digest, "model": "claude-opus-5-5"}, **kw))

    def test_no_quota_reading_or_hold_changes_the_plan(self):
        """A rejected window, a reading at 100% and a binding hold: the plan says none of it."""
        self.model_list()
        base = rp.read(self.ws, self.now + 1)
        rec = {"last_checked": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.now)), "account": self.label(),
               "last_request": {"model": "claude-opus-5-5"},
               "headers": dict(headers(**{"5h": (1.0, "rejected", int(self.now) + 3600)}),
                               **{"anthropic-ratelimit-unified-overage-status": "rejected"})}
        self.write("quota-state.json", rec)
        self.hold()
        got = rp.read(self.ws, self.now + 1)
        self.assertEqual(got["plan"], base["plan"])
        self.assertEqual(keys_of(got) & QUOTA_KEYS, set())

    def test_another_accounts_last_request_does_not_name_the_model(self):
        """No model list: only the proxy's last request turns the `opus` alias into a version."""
        self.assertEqual(rp.read(self.ws, self.now + 1)["model"]["id"], "claude-opus-5-5")
        a = self.label()
        self.sign_in("u-2")
        self.quota(self.now + 2, 0.5, account=a)
        self.assertIsNone(rp.read(self.ws, self.now + 3), "A's request names no model for B")
        self.quota(self.now + 4, 0.5)
        self.assertEqual(rp.read(self.ws, self.now + 5)["model"]["id"], "claude-opus-5-5", "B's own request does")

    def test_the_status_lines_record_names_the_model_only_for_its_own_login(self):
        """A direct core: the status line stamps its record with the login's full digest."""
        rec = {"source": "statusline", "account": self.digest, "last_request": {"model": "claude-opus-5-5"},
               "last_checked": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.now))}
        self.write("quota-state.json", rec)
        self.assertEqual(rp.read(self.ws, self.now + 1)["model"]["id"], "claude-opus-5-5")
        self.write("quota-state.json", dict(rec, account="f" * 16))
        self.assertIsNone(rp.read(self.ws, self.now + 1), "a previous login's record names no model")

    def test_an_unlabeled_reading_or_an_unknown_account_names_no_model(self):
        self.quota(self.now, 0.14, account=False)
        self.assertIsNone(rp.read(self.ws, self.now + 1), "an unlabeled request names no model")
        self.quota(self.now, 0.14)
        (self.cfg / ".claude.json").write_text(json.dumps({"oauthAccount": {"planDisplayName": "Claude Max"}}))
        self.assertIsNone(rp.read(self.ws, self.now + 1), "no account to match the reading to")
        self.model_list()
        plan = rp.read(self.ws, self.now + 1)["plan"]
        self.assertEqual(plan, {"name": "Claude Max"})

    def offered(self, **kw):
        return recovery_actions.switch_offer(self.ws, "claude", **kw)[:rp.MAX_OPTIONS]

    def test_the_switches_are_the_cards_own_while_held(self):
        runtime_models.record(self.ws, "claude", runtime_models.parse_picker(PICKER, "claude"))
        self.write("model-switch.json", {"model": "sonnet"})
        got = [o["token"] for o in rp.read(self.ws, self.now + 1)["switch_options"]]
        self.assertEqual(got, self.offered(), "the executor's allowlist, current read as the card reads it")
        self.hold()
        got = rp.read(self.ws, self.now + 1)["switch_options"]
        self.assertEqual([o["token"] for o in got], self.offered(avoid="claude-opus-5-5"))
        self.assertNotIn("Claude Opus 5.5", [o["display_name"] for o in got], "the held model is not offered")

    def test_the_cli_account_file_is_read_once_per_beat(self):
        real, reads = Path.read_text, []

        def counting(path, *a, **kw):
            if path.name == ".claude.json":
                reads.append(path)
            return real(path, *a, **kw)
        runtime_models.record(self.ws, "claude", runtime_models.parse_picker(PICKER, "claude"))
        with mock.patch.object(Path, "read_text", autospec=True, side_effect=counting):
            self.assertIsNotNone(rp.read(self.ws, self.now + 1))
        self.assertEqual(len(reads), 1)

    def test_a_codex_picker_read_before_this_launch_names_no_model(self):
        rows = [{"key": "gpt-5.5", "label": "gpt-5.5", "model": "gpt-5.5", "arg": None, "current": True}]
        self.write("core-runtime.json", {"runtime": "codex", "session": "s", "started_at": self.now - 60})
        runtime_models.record(self.ws, "codex", rows, now=self.now - 120)
        self.assertIsNone(rp.read(self.ws, self.now), "a picker from the previous launch")
        runtime_models.record(self.ws, "codex", rows, now=self.now - 30)
        self.assertEqual(rp.read(self.ws, self.now)["model"]["id"], "gpt-5.5")
        self.write("core-runtime.json", {"runtime": "codex", "session": "s"})
        self.assertIsNone(rp.read(self.ws, self.now), "no launch time: nothing binds the picker to it")

    def test_missing_or_malformed_inputs_never_raise(self):
        cases = [("quota-state.json", "{ not json"), ("quota-state.json", "[1, 2]"),
                 ("runtime-models.claude.json", "{ not json"), ("core-runtime.json", "[]"),
                 ("core-limit-hold.json", "{ not json"), ("core-limit-hold.json", json.dumps({"status": "held", "until": "x"}))]
        for name, text in cases:
            self.write(name, text)
            got = rp.read(self.ws)
            self.assertTrue(got is None or rp.coerce(got) == got, (name, text))
        (self.cfg / ".claude.json").write_text("{ not json")
        (self.cfg / "settings.json").write_text("{ not json")
        self.assertIsNone(rp.read(self.ws), "no model anywhere: no block, no exception")

    def test_a_failing_gather_or_an_oversized_block_reads_as_none(self):
        with mock.patch.object(rp, "gather", side_effect=RuntimeError("boom")):
            self.assertIsNone(rp.read(self.ws))
        big = dict(block("heartbeat.claude.json"), workers=[{"worker_id": f"w{i}", "model": {
            "id": "m" * 60, "display_name": "x" * 64, "runtime": "claude"}, "switch_options": [
            {"token": "t" * 60 + str(j), "display_name": "y" * 64} for j in range(6)]} for i in range(16)])
        self.assertIsNotNone(rp.coerce(big))
        with mock.patch.object(rp, "gather", return_value=big):
            self.assertIsNone(rp.read(self.ws))


CORE_ENV = {"SUTANDO_CORE_SESSION": "1"}
WORKER_ENV = {"SUTANDO_CORE_SESSION": "", "SUTANDO_WORKER_ID": "w1", "SUTANDO_INSTANCE_ID": "w1"}


def status_line(model_id, shown="Opus 5.5"):
    return {"model": {"id": model_id, "display_name": shown}}


class SelfRunCore(unittest.TestCase):
    """A core started from a checkout: no model list was ever read, the account names no plan, and
    pool workers share its sign-in and its settings. Its own session's report names the model."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name) / "ws"
        self.cfg = Path(tmp.name) / "cfg"
        (self.ws / "state").mkdir(parents=True)
        self.cfg.mkdir()
        p = mock.patch.dict(os.environ, seat_env(self.cfg, self.ws))
        p.start()
        self.addCleanup(p.stop)
        self.now = time.time()
        self.write("core-runtime.json", {"runtime": "claude", "session": "s", "started_at": self.now - 600})
        self.settings("sonnet")
        (self.cfg / ".claude.json").write_text(json.dumps({"oauthAccount": {
            "accountUuid": "u-1", "emailAddress": "someone@example.com"}}))
        self.digest = core_limit_hold.account_fingerprint(str(self.cfg))

    def write(self, name, data):
        (self.ws / "state" / name).write_text(json.dumps(data))

    def settings(self, model):
        (self.cfg / "settings.json").write_text(json.dumps({"model": model} if model else {}))

    def report(self, model_id, env=CORE_ENV, ago=30, shown="Opus 5.5"):
        return core_session_model.record_statusline(self.ws, status_line(model_id, shown), env=env,
                                                    now=self.now - ago)

    def shared_quota(self, model_id):
        """The status line record of the core's sign-in, last refreshed by another session on it."""
        self.write("quota-state.json", {"source": "statusline", "account": self.digest,
                                        "last_request": {"model": model_id},
                                        "last_checked": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.now))})

    def test_no_model_list_still_sends_the_model_with_no_switches(self):
        self.assertFalse((self.ws / "state" / "runtime-models.claude.json").exists())
        self.assertTrue(self.report("claude-opus-5-5"))
        got = rp.read(self.ws, self.now)
        self.assertEqual(got["model"], {"id": "claude-opus-5-5", "display_name": "Claude Opus 5.5", "runtime": "claude"})
        self.assertEqual((got["switch_options"], got["plan"], got["workers"]), ([], None, []))
        self.assertEqual(rp.coerce(got), got)
        self.assertEqual(got.pop("identity"), {"email": "someone@example.com"}, "the email rides only as identity")
        text = json.dumps(got)
        for private in ("someone@example.com", "u-1", str(self.cfg), str(self.ws)):
            self.assertNotIn(private, text)
        validator = schema_validator(self)
        validator.validate(got)

    def test_the_sessions_model_wins_over_settings_and_the_switch_record(self):
        """Settings were rewritten by another session's switch; the record is older still."""
        self.write("model-switch.json", {"model": "haiku", "accepted": True, "ts": "2026-01-01T00:00:00Z"})
        self.report("claude-opus-5-5")
        self.assertEqual(rp.read(self.ws, self.now)["model"]["id"], "claude-opus-5-5")
        self.assertEqual(recovery_actions.current_model(self.ws), "claude-opus-5-5")

    def test_a_switch_record_older_than_a_settings_change_does_not_name_the_model(self):
        self.write("model-switch.json", {"model": "opus", "accepted": True, "ts": "2026-01-01T00:00:00Z"})
        runtime_models.record(self.ws, "claude", runtime_models.parse_picker(PICKER, "claude"))
        self.assertEqual(core_session_model.in_use(self.ws), {"model": "sonnet", "source": "settings"})
        self.assertEqual(recovery_actions.current_model(self.ws), "sonnet")
        self.assertIn("Sonnet", rp.read(self.ws, self.now)["model"]["display_name"])

    def test_a_workers_request_on_the_shared_quota_record_is_not_the_cores_model(self):
        self.shared_quota("claude-haiku-4-5")
        self.report("claude-opus-5-5")
        self.assertEqual(rp.read(self.ws, self.now)["model"]["id"], "claude-opus-5-5")

    def test_the_shared_quota_record_alone_never_names_another_family(self):
        self.shared_quota("claude-haiku-4-5")
        self.assertIsNone(rp.read(self.ws, self.now), "settings say sonnet, the record a worker's haiku")

    def test_only_the_cores_own_session_reports(self):
        self.assertFalse(self.report("claude-haiku-4-5", env=WORKER_ENV))
        self.assertFalse(self.report("claude-haiku-4-5", env={}))
        for worker in ({"SUTANDO_INSTANCE_ID": "w1"}, {"SUTANDO_WORKER_ID": "w1"}):
            self.assertFalse(self.report("claude-haiku-4-5", env=dict(CORE_ENV, **worker)),
                             "a worker that inherited the core's mark is still a worker")
        self.assertIsNone(core_session_model.observed(self.ws))
        self.assertTrue(self.report("claude-opus-5-5"))
        self.assertFalse(self.report("claude-haiku-4-5", env=WORKER_ENV, ago=1))
        self.assertEqual(core_session_model.observed(self.ws), "claude-opus-5-5")

    def test_a_report_from_before_this_launch_is_not_this_sessions(self):
        self.report("claude-opus-5-5", ago=900)
        self.assertIsNone(core_session_model.observed(self.ws))
        self.assertEqual(core_session_model.in_use(self.ws)["source"], "settings")
        self.write("core-runtime.json", {"runtime": "codex", "session": "s", "started_at": 1})
        self.assertIsNone(core_session_model.observed(self.ws), "a Codex core has no Claude session")

    def test_a_quick_restart_on_the_same_model_keeps_the_first_report_of_the_new_launch(self):
        self.assertTrue(self.report("claude-opus-5-5", ago=40))
        self.write("core-runtime.json", {"runtime": "claude", "session": "s", "started_at": self.now - 20})
        self.assertIsNone(core_session_model.observed(self.ws), "the saved report is the previous launch's")
        self.assertTrue(self.report("claude-opus-5-5", ago=10), "30 s after the last write, and still kept")
        self.assertEqual(rp.read(self.ws, self.now)["model"]["id"], "claude-opus-5-5")
        self.assertFalse(self.report("claude-opus-5-5", ago=5), "within this launch the throttle holds")

    def test_a_report_is_kept_whole_or_not_at_all(self):
        self.assertFalse(self.report("gpt-5.5"))
        self.assertFalse(self.report("claude-opus; rm -rf"))
        self.assertFalse(core_session_model.record_statusline(self.ws, None, env=CORE_ENV))
        self.assertTrue(self.report("claude-opus-5-5", ago=100))
        self.assertFalse(self.report("claude-opus-5-5", ago=90), "unchanged within a minute: no rewrite")
        self.assertTrue(self.report("claude-opus-5-5", ago=20))
        self.assertTrue(self.report("claude-sonnet-5", ago=19, shown="Sonnet 5 (1M context)"), "a change is kept at once")
        self.assertEqual(rp.read(self.ws, self.now)["model"],
                         {"id": "claude-sonnet-5[1m]", "display_name": "Claude Sonnet 5", "runtime": "claude"})
        (self.ws / "state" / core_session_model.FILE).write_text("{ not json")
        self.assertEqual(core_session_model.in_use(self.ws)["source"], "settings")
        for bad in ({"v": 2, "id": "claude-opus-5-5", "at": self.now}, {"v": 1, "id": "opus", "at": self.now},
                    {"v": 1, "id": "claude-opus-5-5", "at": "now"}, [1]):
            self.write(core_session_model.FILE, bad)
            self.assertIsNone(core_session_model.observed(self.ws), bad)

    def test_nothing_readable_is_no_model_and_show_prints_what_readers_see(self):
        with mock.patch.object(core_limit_hold, "launch_model", side_effect=OSError("no config")):
            self.assertEqual(core_session_model.in_use(self.ws), {"model": None, "source": None})
        self.report("claude-opus-5-5")
        out = io.StringIO()
        with mock.patch("workspace_default.resolve_workspace", return_value=self.ws), contextlib.redirect_stdout(out):
            self.assertEqual(core_session_model.main(["show"]), 0)
        self.assertEqual(json.loads(out.getvalue()), {"model": "claude-opus-5-5", "source": "session"})



class PoolWorker(unittest.TestCase):
    """A pool worker's own lane: the model and folder its run was launched on, no switches, and that
    folder's plan and account while it is still the account its quota is read for; on the core's
    folder those are the core's and the block says so."""

    SEAT = "sutando-worker-w1"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.ws, self.cfg, self.own = root / "ws", root / "cfg", root / "cfg-workers" / "w1"
        for d in (self.ws / "state" / "workers" / "w1", self.cfg, self.own):
            d.mkdir(parents=True)
        p = mock.patch.dict(os.environ, seat_env(self.cfg, self.ws))
        p.start()
        self.addCleanup(p.stop)
        self.now = time.time()
        (self.ws / "state" / "core-runtime.json").write_text(json.dumps(
            {"runtime": "claude", "session": "s", "started_at": self.now - 600}))
        self.account(self.cfg, "core@example.com", "Claude Max", model="opus")
        self.account(self.own, "worker@example.com", "Claude Pro", model="sonnet")
        self.run_record("i1")
        self.has_own = False

    def account(self, folder, email, plan, model):
        (folder / ".claude.json").write_text(json.dumps({"oauthAccount": {
            "accountUuid": email, "emailAddress": email, "planDisplayName": plan}}))
        (folder / "settings.json").write_text(json.dumps({"model": model}))

    def run_record(self, run_id, runtime=None):
        base = self.ws / "state" / "workers" / "w1"
        (base / "current.json").write_text(json.dumps({"incarnation_id": run_id}))
        run = {"incarnation_id": run_id, "tmux": {"session_name": self.SEAT}, "ended_at": None}
        if runtime:
            run["runtime"] = runtime
        (base / "incarnations.json").write_text(json.dumps({"incarnations": [run]}))

    def launched(self, folder, model, run="i1"):
        core_limit_hold.record_launch_account(self.ws, core_limit_hold.account_fingerprint(str(folder)),
                                              seat=self.SEAT, config_dir=str(folder), run=run, model=model)

    def read(self):
        return rp.read_worker(self.ws, "w1", self.now, own_folder=lambda w: self.has_own)

    def test_a_worker_on_the_cores_folder_carries_the_cores_account_marked_shared(self):
        self.launched(self.cfg, "opus")
        core_session_model.record_statusline(self.ws, status_line("claude-opus-5-5"), env=CORE_ENV, now=self.now - 30)
        got = self.read()
        self.assertEqual(got["model"], {"id": "claude-opus-5-5", "display_name": "Claude Opus 5.5", "runtime": "claude"})
        self.assertIs(got["shared_with_core"], True)
        self.assertEqual(got["plan"]["name"], "Claude Max")
        self.assertEqual(got["plan"]["account"], rp.read(self.ws, self.now)["plan"]["account"])
        self.assertEqual(got["identity"], {"email": "core@example.com"})
        self.assertEqual((got["switch_options"], got["workers"]), ([], []))
        self.assertEqual(rp.coerce(got), got)
        self.assertEqual(keys_of(got) & QUOTA_KEYS, set())
        validator = schema_validator(self)
        validator.validate(got)

    def test_a_worker_on_its_own_folder_reports_its_own_launched_account_marked_not_shared(self):
        self.has_own = True
        self.launched(self.own, "claude-sonnet-5")
        got = self.read()
        self.assertEqual(got["model"]["id"], "claude-sonnet-5")
        self.assertIs(got["shared_with_core"], False, "a worker says it is not shared, never leaves it unknown")
        self.assertEqual(rp.coerce(got, worker=True), got)
        self.assertEqual((got["plan"]["name"], got["identity"]), ("Claude Pro", {"email": "worker@example.com"}))
        self.assertEqual(got["plan"]["account"],
                         core_recovery_state.account_label(core_limit_hold.account_fingerprint(str(self.own))))

    def test_a_re_sign_or_a_new_pick_after_launch_never_renames_the_running_session(self):
        self.has_own = True
        self.launched(self.own, "claude-sonnet-5")
        self.account(self.own, "other@example.com", "Claude Team", model="haiku")
        (self.ws / "state" / "workers" / "w1" / "model").write_text("claude-haiku-5\n")
        got = self.read()
        self.assertEqual(got["model"]["id"], "claude-sonnet-5", "the launched model, not the new pick or settings")
        self.assertIsNone(got["plan"], "the folder now names another account: no plan, never the new one")
        self.assertNotIn("identity", got)
        self.assertNotIn("other@example.com", json.dumps(got))

    def test_only_a_worker_on_the_cores_sign_in_borrows_the_cores_version_of_an_alias(self):
        """The core's account runs Sonnet 5 as "sonnet"; a worker's own account may resolve it otherwise."""
        runtime_models.record(self.ws, "claude", runtime_models.parse_picker(PICKER, "claude"))
        core_session_model.record_statusline(self.ws, status_line("claude-sonnet-5", "Sonnet 5"), env=CORE_ENV,
                                             now=self.now - 30)
        self.launched(self.cfg, "sonnet")
        self.assertEqual(self.read()["model"]["id"], "claude-sonnet-5", "shared: the core's version")
        self.has_own = True
        self.launched(self.own, "sonnet")
        got = self.read()
        self.assertEqual(got["model"], {"id": "sonnet", "display_name": "Claude Sonnet", "runtime": "claude"},
                         "own account: the alias by its family, never the core's version")
        self.assertIs(got["shared_with_core"], False)
        self.launched(self.own, "opus[1m]")
        self.assertEqual(self.read()["model"]["id"], "opus[1m]")
        self.launched(self.own, "claude-haiku-5")
        self.assertEqual(self.read()["model"]["id"], "claude-haiku-5", "a launched full id is its own")
        for bad in ("default", "gpt-5.5", "sonnet; rm"):
            self.launched(self.own, bad)
            self.assertIsNone(self.read(), bad)

    def test_a_shared_worker_on_an_alias_nothing_versions_reports_it_by_family(self):
        """The core runs another family and lists no models: the alias still names the worker's model."""
        core_session_model.record_statusline(self.ws, status_line("claude-opus-5-5"), env=CORE_ENV, now=self.now - 30)
        self.launched(self.cfg, "fable[1m]")
        got = self.read()
        self.assertEqual(got["model"], {"id": "fable[1m]", "display_name": "Claude Fable", "runtime": "claude"})
        self.assertIs(got["shared_with_core"], True)
        self.assertEqual(got["plan"]["name"], "Claude Max")
        self.assertEqual(rp.coerce(got), got)

    def test_a_worker_switched_in_place_reports_the_model_it_switched_to(self):
        core_session_model.record_statusline(self.ws, status_line("claude-opus-5-5"), env=CORE_ENV, now=self.now - 30)
        self.launched(self.cfg, "fable[1m]")
        switch = {"model": "opus[1m]", "accepted": True,
                  "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 60))}
        (self.ws / "state" / "workers" / "w1" / "model-switch.json").write_text(json.dumps(switch))
        got = self.read()
        self.assertEqual(got["model"]["id"], "claude-opus-5-5[1m]", "the switched-to model, versioned by the core's")
        self.assertIs(got["shared_with_core"], True)
        self.launched(self.cfg, "fable[1m]", run="i1")
        (self.ws / "state" / "workers" / "w1" / "model-switch.json").write_text(json.dumps(
            dict(switch, ts=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3600)))))
        self.assertEqual(self.read()["model"]["id"], "fable[1m]", "a switch older than the run's launch: the launch")

    def test_an_own_folder_worker_whose_quota_account_is_unknown_sends_no_plan_or_identity(self):
        self.has_own = True
        core_limit_hold.record_launch_account(self.ws, None, seat=self.SEAT, config_dir=str(self.own), run="i1",
                                              model="claude-sonnet-5")
        got = self.read()
        self.assertEqual(got["model"]["id"], "claude-sonnet-5")
        self.assertIsNone(got["plan"])
        self.assertNotIn("identity", got)

    def test_a_legacy_shared_worker_carries_the_cores_plan_and_account_and_no_model(self):
        core_session_model.record_statusline(self.ws, status_line("claude-opus-5-5"), env=CORE_ENV, now=self.now - 30)
        core = rp.read(self.ws, self.now)
        self.assertFalse((self.ws / "state" / f"core-launch-account.{self.SEAT}.json").exists())
        got = self.read()
        self.assertEqual(got, dict(core, model=None, switch_options=[], workers=[], shared_with_core=True))
        self.assertEqual((got["plan"]["name"], got["identity"]), ("Claude Max", {"email": "core@example.com"}))
        self.assertEqual(rp.coerce(got), got)
        (self.ws / "state" / "workers" / "w1" / "model").write_text("claude-sonnet-5\n")
        self.assertIsNone(self.read()["model"], "a pick it may or may not run never names a model either")
        core_limit_hold.record_launch_account(self.ws, None, seat=self.SEAT, config_dir=str(self.cfg), run="i1")
        self.assertEqual(self.read(), got, "a record of this run on the core's folder with no model: the same")
        self.launched(self.cfg, "claude-sonnet-5")
        self.assertEqual(self.read()["model"]["id"], "claude-sonnet-5", "a recorded model is named")
        validator = schema_validator(self)
        validator.validate(got)
        self.assertFalse(validator.is_valid({k: v for k, v in got.items() if k != "shared_with_core"}),
                         "a null model only with the shared marker")

    def test_a_null_model_is_refused_unless_the_block_is_a_shared_workers(self):
        good = dict(block("heartbeat.claude.json"), switch_options=[], workers=[])
        self.assertIsNone(rp.coerce(dict(good, model=None)))
        self.assertIsNotNone(rp.coerce(dict(good, model=None, shared_with_core=True)))

    def test_a_claude_worker_never_carries_a_codex_cores_block(self):
        (self.ws / "state" / "core-runtime.json").write_text(json.dumps(
            {"runtime": "codex", "session": "s", "started_at": 1}))
        (self.ws / "state" / "runtime-models.codex.json").write_text(json.dumps({
            "v": 1, "runtime": "codex", "at": 2, "entries": [
                {"key": "o0123456789ab", "label": "gpt-5.5", "model": "gpt-5.5", "arg": None, "current": True}]}))
        self.assertEqual(rp.read(self.ws, self.now)["model"]["runtime"], "codex", "the core's profile is valid")
        self.assertIsNone(self.read(), "a Claude worker with no recorded model: nothing, never the Codex core's")

    def test_an_own_account_worker_with_no_launch_record_sends_nothing(self):
        core_session_model.record_statusline(self.ws, status_line("claude-opus-5-5"), env=CORE_ENV, now=self.now - 30)
        self.has_own = True
        self.assertIsNone(self.read(), "no record of its own account: never the core's numbers")
        core_limit_hold.record_launch_account(self.ws, core_limit_hold.account_fingerprint(str(self.own)),
                                              seat=self.SEAT, config_dir=str(self.own), run="i1")
        self.assertIsNone(self.read(), "its own folder recorded with no model: nothing either")

    def test_no_run_a_codex_worker_or_an_unrecorded_model_sends_no_version(self):
        core_limit_hold.record_launch_account(self.ws, None, seat=self.SEAT, config_dir=str(self.cfg), run="i1")
        self.assertIsNone(self.read(), "no recorded model, and the core's own model unknown")
        self.launched(self.cfg, "opus")
        self.assertEqual(self.read()["model"]["id"], "opus", "a bare alias nothing versions: named by family")
        self.launched(self.cfg, "claude-opus-5-5", run="i0")
        self.assertIsNone(self.read(), "another run's record never speaks for this one")
        self.run_record("i2", runtime="codex")
        self.launched(self.cfg, "claude-opus-5-5", run="i2")
        self.assertIsNone(self.read())
        (self.ws / "state" / "workers" / "w1" / "current.json").unlink()
        self.assertIsNone(self.read())

    def test_a_run_that_changes_mid_read_sends_nothing_and_a_failure_never_raises(self):
        self.launched(self.cfg, "claude-opus-5-5")
        real = core_limit_hold.seat_launch_run

        def relaunched(*args):
            out = real(*args)
            self.run_record("i9")
            return out
        with mock.patch.object(core_limit_hold, "seat_launch_run", relaunched):
            self.assertIsNone(rp.read_worker(self.ws, "w1", self.now, own_folder=lambda w: False))
        boom = mock.Mock(side_effect=RuntimeError("x"))
        with mock.patch.object(core_limit_hold, "seat_launch_run", boom):
            self.assertIsNone(rp.read_worker(self.ws, "w1", self.now, own_folder=lambda w: False))

    def test_the_marker_is_a_boolean_on_a_worker_block_and_absent_on_the_cores(self):
        listed = block("heartbeat.claude.json")
        good = dict(listed, switch_options=[], workers=[])
        for flag in (True, False):
            self.assertIsNone(rp.coerce(dict(good, shared_with_core=flag, switch_options=listed["switch_options"])),
                              "a worker block lists no switches")
            self.assertIsNone(rp.coerce(dict(good, shared_with_core=flag, workers=listed["workers"])),
                              "a worker block lists no workers")
            self.assertIs(rp.coerce(dict(good, shared_with_core=flag), worker=True)["shared_with_core"], flag)
            self.assertIsNone(rp.coerce(dict(good, shared_with_core=flag), worker=False), "never on the core's block")
        self.assertIsNone(rp.coerce(good, worker=True), "a worker block without the flag")
        self.assertEqual(rp.coerce(good, worker=False), good)
        for bad in (1, 0, "true", "false", None):
            for lane in (None, True):
                self.assertIsNone(rp.coerce(dict(good, shared_with_core=bad), worker=lane), bad)
        self.assertIsNone(rp.coerce(dict(good, model=None, shared_with_core=False), worker=True),
                          "a null model only on a shared worker's block")

    def test_coerce_and_the_checked_in_schema_agree_on_every_marker_shape(self):
        validator = schema_validator(self)
        listed = block("heartbeat.claude.json")
        absent = object()
        shapes = 0
        for flag in (absent, True, False, "true", 1, 0, None):
            for model in (listed["model"], None):
                for options in ([], listed["switch_options"]):
                    for workers in ([], listed["workers"]):
                        b = dict(listed, model=model, switch_options=options, workers=workers)
                        if flag is not absent:
                            b["shared_with_core"] = flag
                        self.assertEqual(rp.coerce(b) is not None, validator.is_valid(b), b)
                        shapes += 1
        self.assertEqual(shapes, 56)

    def test_the_cores_own_block_never_carries_the_marker(self):
        core_session_model.record_statusline(self.ws, status_line("claude-opus-5-5"), env=CORE_ENV, now=self.now - 30)
        got = rp.read(self.ws, self.now)
        self.assertIsNotNone(got)
        self.assertNotIn("shared_with_core", got)

    def test_the_checked_in_schema_accepts_every_lanes_real_report_and_refuses_a_misplaced_marker(self):
        validator = schema_validator(self)
        core_session_model.record_statusline(self.ws, status_line("claude-opus-5-5"), env=CORE_ENV, now=self.now - 30)
        core = rp.read(self.ws, self.now)
        legacy_shared = self.read()
        self.launched(self.cfg, "claude-sonnet-5")
        shared = self.read()
        self.has_own = True
        self.launched(self.own, "claude-sonnet-5")
        own = self.read()
        reports = {"core": core, "shared, model null": legacy_shared, "shared": shared, "own account": own}
        self.assertEqual([r.get("shared_with_core") for r in reports.values()], [None, True, True, False])
        self.assertIsNone(legacy_shared["model"])
        for lane, got in reports.items():
            validator.validate(got)
        listed = block("heartbeat.claude.json")
        for flag in (True, False):
            self.assertFalse(validator.is_valid(dict(listed, shared_with_core=flag)), "a core block listing options")
        for bad in ("true", 1, None):
            self.assertFalse(validator.is_valid(dict(own, shared_with_core=bad)), bad)
        self.assertFalse(validator.is_valid(dict(legacy_shared, shared_with_core=False)), "null model needs true")

    def test_a_worker_block_with_the_marker_stays_within_max_bytes(self):
        self.has_own = True
        self.launched(self.own, "claude-sonnet-5")
        got = self.read()
        self.assertIs(got["shared_with_core"], False)
        self.assertLessEqual(len(json.dumps(got)), rp.MAX_BYTES)
        with mock.patch.object(rp, "MAX_BYTES", len(json.dumps(got)) - 1):
            self.assertIsNone(self.read(), "an oversized worker block is never sent")


if __name__ == "__main__":
    unittest.main()
