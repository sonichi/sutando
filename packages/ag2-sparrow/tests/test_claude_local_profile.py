#!/usr/bin/env python3
"""A claude-local agent's own runtime profile (V52): the bridge with no injected reader sends the agent's
model, plan and signed-in account on its heartbeat, read from the job's own Claude config dir; an
injected reader always wins; a bridge serving any other adapter's root sends none. Blocks are checked
against contracts/runtime_profile.v1/schema.json. Synthetic config dirs only: no real ~/.claude is read.

Run: python3 packages/ag2-sparrow/tests/test_claude_local_profile.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
import unittest
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()

REPO = Path(__file__).resolve().parents[3]
PKG = Path(__file__).resolve().parents[1]

_SANDBOX = tempfile.TemporaryDirectory()
SANDBOX = Path(_SANDBOX.name).resolve()
os.environ["HOME"] = str(SANDBOX / "import-home")
os.environ["AGENT_CONNECT_STATE_DIR"] = str(SANDBOX / "bridge" / "state")
os.environ["AGENT_CONNECT_TASK_DIR"] = str(SANDBOX / "bridge" / "tasks")
os.environ["AGENT_CONNECT_RESULT_DIR"] = str(SANDBOX / "bridge" / "results")
os.environ["REMOTE_TASK_URL"] = "https://gw.example/relay"
os.environ["REMOTE_TASK_TOKEN"] = "dummy-secret"
os.environ["REMOTE_TASK_PROVIDER"] = "remote-gateway"
sys.path.insert(0, str(PKG))

from ag2_sparrow import claude_local_profile as clp, connect_common as cm  # noqa: E402
from ag2_sparrow import remote_gateway_bridge as rgb  # noqa: E402

from ag2_sparrow.adapters.claude_code import cli, hold, runtime_profile as adapter_profile  # noqa: E402
from ag2_sparrow.adapters.claude_code.shape import LOCAL  # noqa: E402

CONTRACT = REPO / "contracts" / "runtime_profile.v1"
SCHEMA = json.loads((CONTRACT / "schema.json").read_text())
SID = "0b1c2d3e-4f50-4617-8899-aabbccddeeff"
AGENT = "@claude-agent:s.space"
SEGMENT = "claude-agent_s.space"            # connect_common.agent_key(AGENT)
FAKE_SECRET = "sk-ant-oat01-FAKE-not-a-real-token"


# ---- a JSON Schema subset validator: every keyword contracts/runtime_profile.v1 uses --------------

def _ref(root, ref):
    node = root
    for part in ref.lstrip("#/").split("/"):
        node = node[part]
    return node


def schema_errors(value, schema, root=None, where="$"):
    """Errors of `value` against `schema` (draft 2020-12 keywords the contract uses), [] when valid."""
    root = schema if root is None else root
    if "$ref" in schema:
        return schema_errors(value, _ref(root, schema["$ref"]), root, where)
    errs = []
    types = {"object": dict, "array": list, "string": str, "boolean": bool, "null": type(None)}
    kind = schema.get("type")
    if kind == "integer":
        if type(value) is not int:
            return [f"{where}: not an integer"]
    elif kind and not isinstance(value, types[kind]) or (kind in ("object", "string") and isinstance(value, bool)):
        return [f"{where}: not {kind}"]
    if "const" in schema and value != schema["const"]:
        errs.append(f"{where}: not {schema['const']!r}")
    if "enum" in schema and value not in schema["enum"]:
        errs.append(f"{where}: not one of {schema['enum']}")
    if isinstance(value, str):
        if len(value) > schema.get("maxLength", 1 << 30) or len(value) < schema.get("minLength", 0):
            errs.append(f"{where}: length")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            errs.append(f"{where}: pattern")
    if type(value) is int and value < schema.get("minimum", value):
        errs.append(f"{where}: below minimum")
    if isinstance(value, list):
        if len(value) > schema.get("maxItems", 1 << 30):
            errs.append(f"{where}: too many items")
        for i, item in enumerate(value):
            errs += schema_errors(item, schema.get("items", {}), root, f"{where}[{i}]")
    if isinstance(value, dict):
        props = schema.get("properties", {})
        errs += [f"{where}: missing {k}" for k in schema.get("required", []) if k not in value]
        if len(value) < schema.get("minProperties", 0):
            errs.append(f"{where}: too few properties")
        if schema.get("additionalProperties") is False:
            errs += [f"{where}: extra {k}" for k in value if k not in props]
        for k, sub in props.items():
            if k in value:
                errs += schema_errors(value[k], sub, root, f"{where}.{k}")
    if "oneOf" in schema:
        ok = [s for s in schema["oneOf"] if not schema_errors(value, s, root, where)]
        if len(ok) != 1:
            errs.append(f"{where}: matches {len(ok)} of oneOf")
    if "not" in schema and not schema_errors(value, schema["not"], root, where):
        errs.append(f"{where}: matches not")
    if "if" in schema and not schema_errors(value, schema["if"], root, where):
        errs += schema_errors(value, schema.get("then", {}), root, where)
    return errs


class SchemaValidator(unittest.TestCase):
    def test_the_contract_fixtures_pass_and_broken_blocks_fail(self):
        for case in ("heartbeat.claude.json", "heartbeat.codex.json", "heartbeat.limited.json"):
            block = json.loads((CONTRACT / case).read_text())["runtime_profile"]
            self.assertEqual(schema_errors(block, SCHEMA), [], case)
        good = json.loads((CONTRACT / "heartbeat.claude.json").read_text())["runtime_profile"]
        for bad in (dict(good, v=2), dict(good, extra=1), {k: v for k, v in good.items() if k != "plan"},
                    dict(good, model=None), dict(good, plan={"name": "Max", "account": "nope"}),
                    dict(good, identity={}), dict(good, reported_at=True)):
            self.assertNotEqual(schema_errors(bad, SCHEMA), [], bad)


# ---- fixtures -------------------------------------------------------------------------------------

def assistant(model):
    return {"type": "assistant", "message": {"role": "assistant", "model": model, "content": [{"type": "text",
                                                                                               "text": "hi"}]}}


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        env = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        self.root = self.tmp / "agents" / SEGMENT
        (self.root / "tasks").mkdir(parents=True)
        (self.root / "state").mkdir()
        self.claude_dir = self.tmp / "claude-config"
        self.claude_dir.mkdir()
        self.cfg = self.write_conf()

    def write_conf(self, key=SEGMENT, root=None, name=clp.CONF, **extra):
        values = {"CLAUDE": "/bin/true", "PLUGIN_DIR": str(self.tmp), "INBOX_DIR": str((root or self.root) / "tasks"),
                  "RESULTS_DIR": str((root or self.root) / "results"), "SESSION_ID": SID, "HITL_STORE": str(self.tmp),
                  "ROOT": str(root or self.root), "CLAUDE_CONFIG_DIR": str(self.claude_dir), "AGENT_ID": AGENT}
        values.update(extra)
        conf_dir = cm.config_root() / cm.AGENTS_DIR / key if key else cm.config_root()
        conf_dir.mkdir(parents=True, exist_ok=True)
        (conf_dir / name).write_text("".join(f"{k}={v}\n" for k, v in values.items()))
        return values

    def account(self, **fields):
        acct = {"accountUuid": "u-1111", "organizationUuid": "o-2222", "emailAddress": "agent@example.com",
                "organizationName": "Example Org", "planDisplayName": "Claude Max"}
        acct.update(fields)
        acct = {k: v for k, v in acct.items() if v is not None}
        # A token beside the account, as a real file might carry one: it must never reach the block.
        (self.claude_dir / ".claude.json").write_text(json.dumps({"oauthAccount": acct, "primaryApiKey": FAKE_SECRET}))
        return acct

    def reply(self, *models, at=None):
        folder = self.claude_dir / "projects" / "-work"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{SID}.jsonl"
        lines = [{"type": "user", "message": {"role": "user", "content": "hello"}}]
        lines += [assistant(m) for m in models]
        path.write_text("".join(json.dumps(x) + "\n" for x in lines))
        if at is not None:
            os.utime(path, (at, at))
        return path

    def pick(self, model, at=None, settings=False):
        path = (self.claude_dir / "settings.json") if settings else (self.root / "state" / "model-switch.json")
        path.write_text(json.dumps({"model": model}))
        if at is not None:
            os.utime(path, (at, at))

    def assert_schema_valid(self, block):
        self.assertIsNotNone(block)
        self.assertEqual(schema_errors(block, SCHEMA), [], block)
        self.assertTrue(clp.valid(block))
        self.assertNotIn(FAKE_SECRET, json.dumps(block))


# ---- the reader -----------------------------------------------------------------------------------

class Build(Base):
    def test_a_signed_in_session_builds_a_schema_valid_block(self):
        acct = self.account()
        self.reply("claude-sonnet-5", "claude-opus-5-5")
        block = clp.build(self.cfg, now=1790000000.5)
        self.assert_schema_valid(block)
        self.assertEqual(block["model"], {"id": "claude-opus-5-5", "display_name": "Claude Opus 5.5", "runtime": "claude"})
        self.assertEqual(block["reported_at"], 1790000000)
        self.assertEqual(block["plan"]["name"], "Claude Max")
        self.assertRegex(block["plan"]["account"], r"^acct_[0-9a-f]{6}$")
        self.assertEqual(block["identity"], {"email": "agent@example.com", "organization": "Example Org"})
        self.assertEqual((block["switch_options"], block["workers"]), ([], []))
        self.assertNotIn("shared_with_core", block)
        self.assertEqual(adapter_profile.read(self.cfg, now=1790000000.5), block)
        # The same label the core gives the same sign-in (src/claude_account + quota_availability).
        if (REPO / "src" / "claude_account.py").is_file():
            sys.path.insert(0, str(REPO / "src"))
            import claude_account
            import quota_availability
            self.assertEqual(block["plan"]["account"], quota_availability.account_label(claude_account.account_digest(acct)))

    def test_unknown_is_none(self):
        self.account()
        self.assertIsNone(clp.build(self.cfg), "no reply and no pick: no model, so no block")
        self.pick("default")
        self.assertIsNone(clp.build(self.cfg), "'default' names no model")
        self.reply("<synthetic>")
        self.assertIsNone(clp.build(self.cfg), "a synthetic entry names no model")
        self.assertIsNone(clp.build(dict(self.cfg, SESSION_ID="not-a-session")))

    def test_the_account_parts_are_each_optional(self):
        self.reply("claude-opus-5-5")
        block = clp.build(self.cfg)
        self.assert_schema_valid(block)
        self.assertIsNone(block["plan"], "no .claude.json: no plan")
        self.assertNotIn("identity", block)
        self.account(planDisplayName=None, organizationType="claude_team", organizationName=None)
        block = clp.build(self.cfg)
        self.assert_schema_valid(block)
        self.assertEqual(block["plan"]["name"], "Team")
        self.assertEqual(block["identity"], {"email": "agent@example.com"})
        self.account(planDisplayName="acct 0123456789abcdef", emailAddress="not an email", organizationName=None)
        block = clp.build(self.cfg)
        self.assert_schema_valid(block)
        self.assertIsNone(block["plan"], "an id-like plan name is never shown")
        self.assertNotIn("identity", block)
        (self.claude_dir / ".claude.json").write_text(json.dumps({"oauthAccount": {}}))
        self.assertIsNone(clp.identity(clp.oauth_account(self.cfg)))
        self.assertIsNone(clp.plan(None))

    def test_the_default_config_dir_is_the_clis_own(self):
        cfg = dict(self.cfg, CLAUDE_CONFIG_DIR="")
        self.assertEqual(clp.claude_home(cfg), self.home / ".claude")
        self.assertEqual(clp.claude_json(cfg), self.home / ".claude.json")
        self.assertEqual(str(clp.claude_home(cfg)), hold.claude_home(""))
        self.assertEqual(clp.MODEL_RECORD, hold.MODEL_RECORD)
        self.assertEqual(clp.CONF, cm.config_path(LOCAL).name)
        (self.home / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "me@example.com"}}))
        (self.home / ".claude").mkdir()
        (self.home / ".claude" / "settings.json").write_text(json.dumps({"model": "claude-haiku-5"}))
        block = clp.build(cfg)
        self.assert_schema_valid(block)
        self.assertEqual(block["model"]["display_name"], "Claude Haiku 5")
        self.assertEqual(block["identity"], {"email": "me@example.com"})


_PARITY_BASE = {"accountUuid": "u-1111", "organizationUuid": "o-2222", "emailAddress": "agent@example.com",
        "organizationName": "Example Org", "planDisplayName": "Claude Max"}
_PARITY_CASES = [
    {}, {"organizationName": None}, {"emailAddress": None}, {"planDisplayName": None},
    {"emailAddress": "agent\u200b@example.com"}, {"emailAddress": "agent@example.com\u2060"},
    {"emailAddress": "\u00adagent@example.com"}, {"emailAddress": "agent@exa\x85mple.com"},
    {"emailAddress": "  agent@example.com\n"}, {"emailAddress": "a\tb@example.com"},
    {"organizationName": "Example\u200b Org"}, {"organizationName": "Org\u202e"},
    {"organizationName": "Example\r\n  Org "}, {"organizationName": "\x00\x1f "},
    {"emailAddress": "a" * 64 + "@" + "b" * 200 + ".com"}, {"emailAddress": "a" * 65 + "@example.com"},
    {"organizationName": "O" * 119 + " x"}, {"organizationName": "O" * 300},
    {"organizationName": "Org\u00e9 \u5b9e\u9a8c"}, {"emailAddress": 7, "organizationName": ["x"]},
    {"planDisplayName": None, "organizationType": "claude_team"},
    {"planDisplayName": None, "organizationType": "claude_enterprise"},
    {"planDisplayName": None, "organizationType": "claude_max"},
    {"planDisplayName": "Claude Max\u200b"}, {"planDisplayName": "acct 0123456789abcdef"},
    {"planDisplayName": "P" * 33}, {"planDisplayName": 5},
]
PARITY_ACCOUNTS = [{k: v for k, v in dict(_PARITY_BASE, **c).items() if v is not None} for c in _PARITY_CASES] + [
    {"emailAddress": "solo@example.com"}, {"organizationUuid": "o-3333", "organizationType": "claude_team"},
    {"accountUuid": "u-only", "planDisplayName": "Claude Pro"}, {}, {"planDisplayName": "Claude Max"}]


class SharedRules(unittest.TestCase):
    """The plan and identity rules live once, in src/claude_signin_rules.py; the core and this reader call it."""

    def test_the_reader_builds_plan_and_identity_with_the_shared_module(self):
        rules = clp.rules
        self.assertEqual(rules.__name__, "ag2_sparrow.claude_signin_rules")
        with mock.patch.object(rules, "plan", return_value="P") as p, \
                mock.patch.object(rules, "signed_in", return_value="I") as i:
            self.assertEqual((clp.plan(PARITY_ACCOUNTS[0]), clp.identity(PARITY_ACCOUNTS[0])), ("P", "I"))
        p.assert_called_once_with("Claude Max", rules.account_digest(PARITY_ACCOUNTS[0]))
        i.assert_called_once_with(PARITY_ACCOUNTS[0])

    def test_the_core_calls_the_same_module_and_ships_it_verbatim(self):
        if not (REPO / "src" / "claude_signin_rules.py").is_file():
            self.skipTest("no core src/ in this tree")
        self.assertEqual((REPO / "src" / "claude_signin_rules.py").read_bytes(),
                         (PKG / "ag2_sparrow" / "claude_signin_rules.py").read_bytes())
        sys.path.insert(0, str(REPO / "src"))
        import claude_account
        import claude_signin_rules
        import quota_availability
        import runtime_profile
        self.assertIs(claude_account._identity_text, claude_signin_rules.identity_text)
        self.assertIs(claude_account.account_digest, claude_signin_rules.account_digest)
        self.assertIs(runtime_profile.identity, claude_signin_rules.identity)
        self.assertIs(runtime_profile.plan_name, claude_signin_rules.plan_name)
        with mock.patch.object(runtime_profile, "plan", return_value={"name": "P"}) as p:
            runtime_profile.derive(runtime="claude", model={"id": "claude-opus-5-5", "display_name": "Claude Opus 5.5",
                                                            "runtime": "claude"},
                                   offered=[], plan_name="Claude Max", account_digest="ab" * 8, now=1)
        p.assert_called_once_with("Claude Max", "ab" * 8)
        with mock.patch.object(claude_signin_rules, "account_label", return_value="acct_x") as label:
            self.assertEqual(quota_availability.account_label("ab" * 8), "acct_x")
        label.assert_called_once_with("ab" * 8)
        # The core's whole path (account_identity, then derive's identity) still agrees with the reader's.
        for acct in PARITY_ACCOUNTS:
            with self.subTest(acct=acct):
                core = claude_account.account_identity(acct)
                who = runtime_profile.identity(core.get("email"), core.get("organization")) if core else None
                self.assertEqual(clp.identity(acct), who)


class Model(Base):
    def test_a_later_pick_of_another_family_wins_an_earlier_one_does_not(self):
        now = time.time()
        self.reply("claude-opus-5-5", at=now - 100)
        self.pick("sonnet", at=now - 200)
        self.assertEqual(clp.session_model(self.cfg)["id"], "claude-opus-5-5")
        self.pick("sonnet", at=now - 10)
        self.assertEqual(clp.session_model(self.cfg), {"id": "sonnet", "display_name": "Claude Sonnet",
                                                       "runtime": "claude"})
        self.pick("default", at=now - 5)
        self.assertEqual(clp.session_model(self.cfg)["id"], "claude-opus-5-5", "an unnameable pick is no evidence")

    def test_a_pick_of_the_same_family_lends_its_context_tag(self):
        self.reply("claude-sonnet-5")
        self.pick("sonnet[1m]")
        model = clp.session_model(self.cfg)
        self.assertEqual(model, {"id": "claude-sonnet-5[1m]", "display_name": "Claude Sonnet 5", "runtime": "claude"})

    def test_a_later_full_id_of_the_same_family_wins_an_earlier_one_does_not(self):
        now = time.time()
        self.reply("claude-sonnet-4-5", at=now - 100)
        self.pick("claude-sonnet-4-6", at=now - 200)
        self.assertEqual(clp.session_model(self.cfg)["id"], "claude-sonnet-4-5", "the reply is newer")
        self.pick("claude-sonnet-4-6", at=now - 10)
        self.assertEqual(clp.session_model(self.cfg), {"id": "claude-sonnet-4-6", "display_name": "Claude Sonnet 4.6",
                                                       "runtime": "claude"})
        self.pick("claude-sonnet-4-6[1m]", at=now - 5)
        self.assertEqual(clp.session_model(self.cfg)["id"], "claude-sonnet-4-6[1m]")

    def test_a_later_bare_alias_of_the_same_family_keeps_the_replys_version(self):
        now = time.time()
        self.reply("claude-sonnet-4-5", at=now - 100)
        self.pick("sonnet", at=now - 10)
        self.assertEqual(clp.session_model(self.cfg)["id"], "claude-sonnet-4-5")
        self.pick("sonnet[1m]", at=now - 5)
        self.assertEqual(clp.session_model(self.cfg), {"id": "claude-sonnet-4-5[1m]",
                                                       "display_name": "Claude Sonnet 4.5", "runtime": "claude"})

    def test_a_pick_after_the_reply_wins_though_later_entries_touched_the_transcript(self):
        # The owner switches 4.5 -> 4.6 after the 4.5 reply; the next user message is appended before 4.6
        # answers, so the file is newer than the pick but the reply is not.
        now = time.time()
        path = self.reply("claude-sonnet-4-5", at=now - 100)
        stamped = [json.loads(x) for x in path.read_text().splitlines()]
        stamped[-1]["timestamp"] = datetime.fromtimestamp(now - 100, timezone.utc).isoformat().replace("+00:00", "Z")
        stamped.append({"type": "user", "message": {"role": "user", "content": "next"},
                        "timestamp": datetime.fromtimestamp(now - 10, timezone.utc).isoformat()})
        path.write_text("".join(json.dumps(x) + "\n" for x in stamped))
        os.utime(path, (now - 10, now - 10))
        self.pick("claude-sonnet-4-6", at=now - 50)
        self.assertEqual(clp.session_model(self.cfg)["id"], "claude-sonnet-4-6", "the reply, not the file, is older")
        self.pick("claude-sonnet-4-6", at=now - 150)
        self.assertEqual(clp.session_model(self.cfg)["id"], "claude-sonnet-4-5", "a pick before the reply loses")
        self.assertAlmostEqual(clp.last_reply(path)[1], now - 100, places=3)
        for bad in (None, 7, "yesterday"):
            self.assertIsNone(clp._stamp(bad), bad)

    def test_a_settings_model_never_outranks_a_reply(self):
        # No switch record; the session answers on another version than settings names, then settings is touched.
        now = time.time()
        self.reply("claude-opus-4-6", at=now - 100)
        self.pick("claude-opus-4-5", at=now - 10, settings=True)
        self.assertEqual(clp.session_model(self.cfg)["id"], "claude-opus-4-6")
        self.pick("sonnet", at=now - 5, settings=True)
        self.assertEqual(clp.session_model(self.cfg)["id"], "claude-opus-4-6", "another family neither")
        self.pick("claude-opus-4-5", at=now - 1)
        self.assertEqual(clp.session_model(self.cfg)["id"], "claude-opus-4-5", "the owner's switch still does")

    def test_settings_then_naming(self):
        self.pick("fable[1m]", settings=True)
        self.assertEqual(clp.session_model(self.cfg)["id"], "fable[1m]")
        self.pick("claude-opus-4-5", settings=True)
        self.assertEqual(clp.session_model(self.cfg)["display_name"], "Claude Opus 4.5")
        self.assertEqual(clp.named("claude-sonnet-4-5-20250929")["display_name"], "Claude Sonnet 4.5")
        for bad in ("default", "gpt-5", "claude-opus-20250929", "", None):
            self.assertIsNone(clp.named(bad), bad)

    def test_only_the_tail_is_read_and_junk_is_skipped(self):
        path = self.reply("claude-opus-5-5")
        with open(path, "a") as f:
            f.write('{"type": "assistant", "model": not json\n')
            f.write(json.dumps({"type": "summary", "message": {"model": "claude-haiku-5"}, "x": "assistant"}) + "\n")
        self.assertEqual(clp.reply_model(path), "claude-opus-5-5")
        with mock.patch.object(clp, "TRANSCRIPT_TAIL", 10):
            self.assertIsNone(clp.reply_model(path))
        self.assertIsNone(clp.reply_model(self.tmp / "missing.jsonl"))
        self.assertIsNone(clp.reply_model(None))


class Reader(Base):
    def test_finds_the_agents_own_job_the_single_job_and_a_work_root(self):
        self.account()
        self.reply("claude-opus-5-5")
        reader = clp.Reader(lambda: self.root / "tasks")
        self.assert_schema_valid(reader())
        self.assertEqual(clp.find_config(self.root / "tasks")[0], cm.config_root() / cm.AGENTS_DIR / SEGMENT / clp.CONF)
        # The single-agent job, and an explicit --work root under another key.
        other = self.tmp / "work"
        (other / "tasks").mkdir(parents=True)
        self.write_conf(key="", root=other)
        self.assertEqual(clp.find_config(other / "tasks")[0], cm.config_root() / clp.CONF)
        third = self.tmp / "elsewhere"
        (third / "tasks").mkdir(parents=True)
        self.write_conf(key="some-key", root=third)
        self.assertEqual(clp.find_config(third / "tasks")[1]["ROOT"], str(third))

    def test_another_adapters_root_and_no_job_send_none(self):
        self.account()
        self.reply("claude-opus-5-5")
        codex_root = self.tmp / "agents" / "codex-agent"
        (codex_root / "tasks").mkdir(parents=True)
        self.write_conf(key="codex-agent", root=codex_root, name="codex-local.conf")
        self.assertIsNone(clp.Reader(lambda: codex_root / "tasks")())
        self.assertEqual(clp.find_config(self.tmp / "nowhere" / "tasks"), (None, None))

    def test_a_missing_job_is_looked_for_again_only_after_the_rescan_interval(self):
        self.account()
        self.reply("claude-opus-5-5")
        clock = [1000.0]
        conf = cm.config_root() / cm.AGENTS_DIR / SEGMENT / clp.CONF
        conf.rename(conf.with_suffix(".off"))
        reader = clp.Reader(lambda: self.root / "tasks", clock=lambda: clock[0])
        self.assertIsNone(reader())
        conf.with_suffix(".off").rename(conf)
        clock[0] += clp.RESCAN_S - 1
        self.assertIsNone(reader(), "inside the rescan interval")
        clock[0] += 2
        self.assert_schema_valid(reader())
        # Found once, it is re-read each time, and a job moved to another root is dropped.
        self.write_conf(root=self.tmp / "moved")
        self.assertIsNone(reader())

    def test_never_raises(self):
        def boom():
            raise OSError("no task dir")
        self.assertIsNone(clp.Reader(boom)())
        with mock.patch.object(clp, "session_model", side_effect=RuntimeError("bad")):
            self.assertIsNone(clp.read(self.cfg))
        self.reply("claude-opus-5-5")
        with mock.patch.object(clp, "MAX_BYTES", 10):
            self.assertIsNone(clp.build(self.cfg), "an oversized block is not sent")



class CredentialProxy(Base):
    """Through the credential proxy (ANTHROPIC_BASE_URL), the proxy's login picks the account, not the session's
    own `.claude.json`: the block carries the model alone, since a plan or email from there could name an
    account the session does not use."""

    PROXY = "http://127.0.0.1:7070"   # where a proxy listens; only whether it is set is ever looked at

    def write_unit(self, key=SEGMENT, **env):
        """The claude-local job's launchd plist, with `env` among its variables."""
        import plistlib
        conf = (cm.config_root() / cm.AGENTS_DIR / key / clp.CONF) if key else cm.config_root() / clp.CONF
        unit = clp.job_unit(conf)
        unit.parent.mkdir(parents=True, exist_ok=True)
        unit.write_bytes(plistlib.dumps({"Label": unit.stem, "EnvironmentVariables": {"PATH": "/usr/bin", **env}}))
        return unit

    def setUp(self):
        super().setUp()
        macos = mock.patch.object(cm, "is_macos", return_value=True)
        macos.start()
        self.addCleanup(macos.stop)
        self.account()
        self.reply("claude-opus-5-5")

    def assert_model_only(self, block):
        self.assert_schema_valid(block)
        self.assertEqual(block["model"]["display_name"], "Claude Opus 5.5")
        self.assertIsNone(block["plan"], "the session's own plan is not the account it runs on")
        self.assertNotIn("identity", block)
        self.assertNotIn(self.PROXY, json.dumps(block))

    def test_the_job_unit_is_the_one_its_install_writes(self):
        self.assertEqual(clp.job_unit(cm.config_root() / cm.AGENTS_DIR / SEGMENT / clp.CONF),
                         cli.supervisor_path(cm.for_key(LOCAL, SEGMENT)))
        self.assertEqual(clp.job_unit(cm.config_root() / clp.CONF), cli.supervisor_path(LOCAL))
        self.assertIn("ANTHROPIC_BASE_URL", LOCAL.env_keep, "the job carries the variable into the session")
        self.assertEqual(clp.PROXY_VAR, "ANTHROPIC_BASE_URL")

    def test_a_job_unit_that_sets_the_proxy_reports_the_model_alone(self):
        reader = clp.Reader(lambda: self.root / "tasks")
        self.write_unit()
        self.assertEqual(reader()["plan"]["name"], "Claude Max", "a unit without the proxy: the session's own login")
        unit = self.write_unit(ANTHROPIC_BASE_URL=self.PROXY)
        self.assert_model_only(reader())
        self.assertIs(clp.unit_proxied(unit), True, "only a yes or no leaves the unit, never its variables")
        self.assertIs(clp.unit_proxied(unit.with_name("missing.plist")), False)
        self.write_unit(ANTHROPIC_BASE_URL="")
        self.assertEqual(reader()["identity"]["email"], "agent@example.com", "set but empty: no proxy")

    def test_a_unit_that_is_there_but_cannot_be_read_counts_as_the_proxy(self):
        import plistlib
        reader = clp.Reader(lambda: self.root / "tasks")
        unit = self.write_unit()
        self.assertIs(clp.unit_proxied(unit), False, "a unit that plainly does not set it")
        unit.write_bytes(b"<?xml version='1.0'?><plist><dict><key>Label</key>")
        self.assertIs(clp.unit_proxied(unit), True, "broken")
        self.assert_model_only(reader())
        unit.write_bytes(plistlib.dumps({"EnvironmentVariables": {"PATH": "/usr/bin", "PAD": "x" * clp.UNIT_MAX}}))
        self.assertIs(clp.unit_proxied(unit), True, "longer than UNIT_MAX")
        self.assert_model_only(reader())
        unit.write_bytes(plistlib.dumps({"EnvironmentVariables": {"PATH": "/usr/bin"}}, fmt=plistlib.FMT_BINARY))
        self.assertIs(clp.unit_proxied(unit), True, "a binary plist")
        self.assert_model_only(reader())
        unit.write_bytes(plistlib.dumps({"EnvironmentVariables": ["not", "a", "dict"]}))
        self.assertIs(clp.unit_proxied(unit), True, "variables that are not a dict")
        unit.write_bytes(b"\xff\xfe not utf-8")
        self.assertIs(clp.unit_proxied(unit), True, "not text")
        unit.unlink()
        self.assertIs(clp.unit_proxied(unit), False, "only a unit that does not exist is no proxy")
        self.assertEqual(reader()["plan"]["name"], "Claude Max")
        # A launchd unit is read as a plist whatever its first line: empty, or with no XML declaration, it cannot be.
        unit.write_bytes(b"")
        self.assertIs(clp.unit_proxied(unit), True, "an empty plist")
        unit.write_text('<plist version="1.0"><dict><key>EnvironmentVariables</key><dict>'
                        '<key>ANTHROPIC_BASE_URL</key><string>http://127.0.0.1:7070</string></dict></dict></plist>')
        self.assertIs(clp.unit_proxied(unit), True, "a plist with no declaration that sets it")
        unit.write_text('<plist version="1.0"><dict><key>EnvironmentVariables</key><dict>'
                        '<key>PATH</key><string>/usr/bin</string></dict></dict></plist>')
        self.assertIs(clp.unit_proxied(unit), False, "a plist with no declaration that plainly does not")
        unit.write_text('[Service]\nEnvironment="PATH=/usr/bin"\n')
        self.assertIs(clp.unit_proxied(unit), True, "a systemd text in a .plist is not read as one")
        # A systemd unit is read as a unit file.
        service = unit.with_suffix(".service")
        service.write_text('[Service]\nEnvironment="PATH=/usr/bin"\nEnvironment="ANTHROPIC_BASE_URL=http://127.0.0.1:7070"\n')
        self.assertIs(clp.unit_proxied(service), True)
        service.write_text('[Service]\nEnvironment="PATH=/usr/bin"\n')
        self.assertIs(clp.unit_proxied(service), False)
        # Longer than UNIT_MAX: what lies past it is not read, so it may set the variable there.
        service.write_text('[Service]\n' + '# padding\n' * (clp.UNIT_MAX // 10 + 1) + 'Environment="PATH=/usr/bin"\n')
        self.assertIs(clp.unit_proxied(service), True)
        # There, but this process may not open it.
        if os.geteuid() != 0:
            service.write_text('[Service]\n')
            service.chmod(0)
            self.addCleanup(service.chmod, 0o600)
            self.assertIs(clp.unit_proxied(service), True, "unreadable")

    def test_a_session_on_an_api_key_reports_the_model_alone(self):
        # An apiKeyHelper in its settings: the key's account pays, not the subscription in .claude.json.
        (self.claude_dir / "settings.json").write_text(json.dumps({"apiKeyHelper": "/usr/local/bin/give-key"}))
        self.assert_model_only(clp.build(self.cfg))
        (self.claude_dir / "settings.json").write_text(json.dumps({"apiKeyHelper": ""}))
        self.assertEqual(clp.build(self.cfg)["plan"]["name"], "Claude Max", "an empty helper is none")
        for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
            (self.claude_dir / "settings.json").write_text(json.dumps({"env": {name: FAKE_SECRET}}))
            block = clp.build(self.cfg)
            self.assert_model_only(block)
            self.assertNotIn(FAKE_SECRET, json.dumps(block))
            (self.claude_dir / "settings.json").write_text("{}")
            with mock.patch.dict(os.environ, {name: FAKE_SECRET}):
                self.assert_model_only(clp.build(self.cfg))
            unit = self.write_unit(**{name: FAKE_SECRET})
            self.assertIs(clp.unit_proxied(unit), True, name)
        self.assertEqual(clp.ACCOUNT_VARS, ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"))

    def test_settings_env_or_the_bridges_own_environment_also_mean_the_proxy(self):
        (self.claude_dir / "settings.json").write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": self.PROXY}}))
        self.assert_model_only(clp.build(self.cfg))
        (self.claude_dir / "settings.json").write_text(json.dumps({"env": {"OTHER": "1"}}))
        self.assertEqual(clp.build(self.cfg)["plan"]["name"], "Claude Max")
        with mock.patch.dict(os.environ, {"ANTHROPIC_BASE_URL": self.PROXY}):
            self.assert_model_only(clp.build(self.cfg))
        self.assert_model_only(clp.build(self.cfg, in_unit=True))

    def test_through_the_proxy_the_sessions_claude_json_is_not_read(self):
        with mock.patch.object(clp, "oauth_account", side_effect=AssertionError("read")) as acct:
            self.assert_model_only(clp.build(self.cfg, in_unit=True))
        acct.assert_not_called()

    def test_the_show_command_reads_the_jobs_unit(self):
        self.write_unit(ANTHROPIC_BASE_URL=self.PROXY)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = adapter_profile.main(["--agent", AGENT])
        self.assertEqual(rc, 0, err.getvalue())
        self.assert_model_only(json.loads(out.getvalue()))

class AdapterShow(Base):
    def main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = adapter_profile.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def test_show_prints_the_agents_block(self):
        self.account()
        self.reply("claude-opus-5-5")
        rc, out, _ = self.main("--agent", AGENT)
        self.assertEqual(rc, 0)
        self.assert_schema_valid(json.loads(out))

    def test_show_refuses_a_bad_selector_and_a_broken_config(self):
        rc, _, err = self.main("--agent", "not-an-id")
        self.assertEqual(rc, 2)
        self.assertIn("error:", err)
        with mock.patch.object(cli, "load_config", return_value=({}, "broken")):
            rc, _, err = self.main("--agent", AGENT)
        self.assertEqual((rc, err.strip()), (1, "error: broken"))


# ---- the bridge -----------------------------------------------------------------------------------

def core_row():
    return {"checked_at": 1.0, "agents": [{"id": "core", "role": "core", "alive": True, "motion": "idle",
                                           "condition": "healthy", "reason": None, "since": None}]}


class Bridge(Base):
    def setUp(self):
        super().setUp()
        state = self.tmp / "bridge-state"
        state.mkdir()
        for name, value in (("_STATE", state), ("_heartbeat_retry_at", 0.0), ("_last_heartbeat_at", 0.0),
                            ("_last_core_health", None), ("_core_recovery_refused_until", 0.0),
                            ("_runtime_profile_refused_until", 0.0), ("_runtime_profile_checked_at", 0.0),
                            ("_runtime_profile_sent", None), ("_quota_status_refused_until", 0.0),
                            ("_HEALTH_COMMAND", None), ("_CORE_RECOVERY_READER", None),
                            ("TASKS_DIR", self.root / "tasks")):
            p = mock.patch.object(rgb, name, value, create=True)
            p.start()
            self.addCleanup(p.stop)

    def beat(self, reader):
        bodies = []

        def capture(method, path, body, timeout=None):
            bodies.append(json.loads(json.dumps(body)))
            return {}
        with mock.patch.object(rgb, "_RUNTIME_PROFILE_READER", reader), \
                mock.patch.object(rgb, "_health_snapshot", return_value=core_row()), \
                mock.patch.object(rgb, "_req", capture), mock.patch.object(rgb, "_log"):
            self.assertTrue(rgb._post_heartbeat(set(), force=True))
        return bodies[-1]

    def test_a_plain_bridge_falls_back_to_the_claude_local_reader(self):
        self.assertIsInstance(rgb._runtime_profile_reader({}), clp.Reader)
        self.assertIsInstance(rgb._RUNTIME_PROFILE_READER, clp.Reader, "this import injected nothing")

    def test_an_injected_reader_always_wins_none_included(self):
        def injected():
            return {"v": 1}
        self.assertIs(rgb._runtime_profile_reader({"_SUTANDO_RUNTIME_PROFILE_READER": injected}), injected)
        self.assertIsNone(rgb._runtime_profile_reader({"_SUTANDO_RUNTIME_PROFILE_READER": None}))

    def test_a_claude_local_bridge_sends_its_agents_profile(self):
        self.account()
        self.reply("claude-opus-5-5")
        body = self.beat(rgb._runtime_profile_reader({}))
        self.assertIn(rgb.RUNTIME_PROFILE_CAPABILITY, body["capabilities"])
        self.assert_schema_valid(body["runtime_profile"])
        self.assertEqual(body["runtime_profile"]["plan"]["name"], "Claude Max")
        self.assertEqual(body["runtime_profile"]["identity"]["email"], "agent@example.com")
        # No usage source runs for a claude-local session: no quota block, as before.
        self.assertNotIn("quota", body.get("health") or {})
        self.assertNotIn(rgb.QUOTA_STATUS_CAPABILITY, body["capabilities"])

    def test_the_injected_core_reader_wins_on_a_claude_local_root(self):
        self.account()
        self.reply("claude-opus-5-5")
        core = json.loads((CONTRACT / "heartbeat.claude.json").read_text())["runtime_profile"]
        body = self.beat(rgb._runtime_profile_reader({"_SUTANDO_RUNTIME_PROFILE_READER": lambda: core}))
        self.assertEqual(body["runtime_profile"], core)

    def test_another_adapters_bridge_sends_none(self):
        codex_root = self.tmp / "agents" / "codex-agent"
        (codex_root / "tasks").mkdir(parents=True)
        self.write_conf(key="codex-agent", root=codex_root, name="codex-local.conf")
        with mock.patch.object(rgb, "TASKS_DIR", codex_root / "tasks"):
            body = self.beat(rgb._runtime_profile_reader({}))
        self.assertNotIn("runtime_profile", body)
        self.assertNotIn(rgb.RUNTIME_PROFILE_CAPABILITY, body["capabilities"])


if __name__ == "__main__":
    unittest.main()
