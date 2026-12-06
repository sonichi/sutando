#!/usr/bin/env python3
"""A pool worker seat with no desktop s-space proxy reaches the Action catalog as its own agent, opt-in.

`connections.worker_mcp_config` writes a 0600 `--mcp-config` file holding one `ag2-space` HTTP entry whose
headers helper (`worker-mcp-headers`) mints from the worker's own identity at connect; the file names the
worker and its server, never a secret and never the core. No identity, a seat with the desktop proxy or an
`ag2-space` already registered: no file. `worker_mcp_headers` mints only with the worker's own vault token.
The launcher's helper (`worker_mcp_config` in worker-mcp-credential.sh) does nothing unless the worker is
listed in the worker-pool manifest's WORKER_POOL_OWN_MCP_WORKERS, so the launch args stay as they were.

The record, the vault, discovery and mint are fixtures: no network, no real `claude`.

Run: python3 tests/worker-mcp-config.test.py
"""
from _helpers.hermetic_env import hermetic_env, isolate_os_environ

isolate_os_environ(SUTANDO_SUPPRESS_CCD_FALLBACK_BANNER="1")

import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import contextlib
import importlib.util
import io
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

VAULT = {}
_FAKE_VI = types.ModuleType("vault_intercept")
_FAKE_VI.get_vault_key = lambda var: VAULT[var]
sys.modules["vault_intercept"] = _FAKE_VI

import connections as C  # noqa: E402
import dotspace  # noqa: E402

SERVER = dotspace.SUCCESSOR_SERVER
OTHER_SERVER = dotspace.LEGACY_SERVER
MCP_URL = dotspace.dotspace_for(SERVER, fetch=dotspace.NO_FETCH).mcp_url
RELAY = f"https://chat.{SERVER}/relay"
CORE_AGENT = f"@core:{SERVER}"
W1, W2, BARE = "w-alpha", "w-beta", "w-bare"
AGENTS = {W1: f"@alpha:{SERVER}", W2: f"@beta:{SERVER}"}
CORE_SECRET = "core-secret-fixture"
SECRETS = {W1: "alpha-secret-fixture", W2: "beta-secret-fixture"}
LAUNCHER = ROOT / "skills" / "worker-pool" / "scripts" / "launch-worker-session.sh"
HELPER = ROOT / "skills" / "worker-pool" / "scripts" / "worker-mcp-credential.sh"


def row(instance, agent, server=SERVER, **extra):
    r = {"server": server, "instance": instance, "gateway_url": RELAY, "token_ref": C.token_ref_for(instance),
         "primary": False, "added_by": "owner", "added_at": "2026-10-01T00:00:00Z", "verified": True,
         "server_source": "identity", "agent_mxid": agent}
    r.update(extra)
    return r


class FakeAuth:
    def __init__(self, mcp_url=MCP_URL, error=None):
        self.seen, self.mcp_url, self.error = [], mcp_url, error

    def discover(self, relay, bearer):
        self.seen.append(("discover", relay, bearer))
        if self.error:
            raise self.error
        return relay.rstrip("/") + "/api/v1/mcp/agent-access-tokens", self.mcp_url

    def mint(self, mint_url, bearer):
        self.seen.append(("mint", mint_url, bearer))
        return "short-lived-" + bearer


class Base(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="worker-mcp-config-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.ws = self.root / "workspace"
        (self.ws / "state").mkdir(parents=True)
        self.ccd = self.root / "claude"
        self.ccd.mkdir()
        rows = [row("core", CORE_AGENT, primary=True)]
        VAULT.clear()
        VAULT[C.token_ref_for("core")] = RELAY + "|" + CORE_SECRET
        for w in (W1, W2):
            inst = C.worker_instance_for(SERVER, w)
            rows.append(row(inst, AGENTS[w], worker=w))
            VAULT[C.token_ref_for(inst)] = RELAY + "|" + SECRETS[w]
        self.rows = rows
        self.record(rows)

    def record(self, rows):
        C.record_path(self.ws).write_text(json.dumps({"schema_version": C.SCHEMA_VERSION, "connections": rows}))

    def seat(self, servers):
        (self.ccd / ".claude.json").write_text(json.dumps({"mcpServers": servers}))

    def config(self, worker):
        return C.worker_mcp_config(worker, Path("/repo"), "/py/bin/python3", self.ws,
                                   claude_config=self.ccd / ".claude.json")


class TheConfigFile(Base):
    def test_written_0600_with_the_workers_own_reference_and_never_the_cores(self):
        out = self.config(W1)
        path = Path(out["path"])
        self.assertEqual(path, C.worker_mcp_config_path(W1, self.ws))
        self.assertEqual((out["server"], out["agent_id"]), (SERVER, AGENTS[W1]))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        cfg = json.loads(path.read_text())
        self.assertEqual(list(cfg["mcpServers"]), ["ag2-space"])
        entry = cfg["mcpServers"]["ag2-space"]
        self.assertEqual((entry["type"], entry["url"]), ("http", MCP_URL))
        self.assertTrue(entry["headersHelper"].endswith(
            f"worker-mcp-headers --worker {W1} --server {SERVER} --endpoint {MCP_URL}"))
        self.assertIn(f"--workspace {self.ws}", entry["headersHelper"])
        text = path.read_text()
        for absent in (CORE_SECRET, SECRETS[W1], SECRETS[W2], CORE_AGENT, C.token_ref_for("core"),
                       "AG2_DEVICE_ENV", "REMOTE_TASK_TOKEN", "ag2-sparrow-mcp"):
            self.assertNotIn(absent, text)

    def test_two_workers_get_two_files_and_two_identities(self):
        a, b = self.config(W1), self.config(W2)
        self.assertNotEqual(a["path"], b["path"])
        self.assertEqual((a["agent_id"], b["agent_id"]), (AGENTS[W1], AGENTS[W2]))
        ha = json.loads(Path(a["path"]).read_text())["mcpServers"]["ag2-space"]["headersHelper"]
        hb = json.loads(Path(b["path"]).read_text())["mcpServers"]["ag2-space"]["headersHelper"]
        self.assertIn(f"--worker {W1} ", ha)
        self.assertIn(f"--worker {W2} ", hb)

    def test_no_identity_writes_nothing_and_removes_an_old_file(self):
        stale = C.worker_mcp_config_path(BARE, self.ws)
        stale.parent.mkdir(parents=True, exist_ok=True)
        stale.write_text("{}")
        self.assertEqual(self.config(BARE), {"path": "", "reason": "no_identity"})
        self.assertFalse(stale.exists())

    def test_a_disabled_or_parked_identity_is_refused_by_the_resolvers_reason(self):
        for extra in ({"disabled": True}, {"parked": True}):
            with self.subTest(**extra):
                rows = [dict(r, **extra) if r.get("worker") == W1 else r for r in self.rows]
                self.record(rows)
                self.assertEqual(self.config(W1)["reason"], "disabled")
                self.assertFalse(C.worker_mcp_config_path(W1, self.ws).exists())

    def test_the_file_follows_the_one_identity_decision_and_never_the_core(self):
        """The own connection is written only where the shared resolver answers with the worker's own row, and
        is refused by that resolver's reason otherwise; the act-as-core opt-in never writes one."""
        cases = {"live": (lambda: self.record(self.rows), W1, ""),
                 "no identity": (lambda: self.record(self.rows), BARE, "no_identity"),
                 "disabled": (lambda: self.record([dict(r, disabled=True) if r.get("worker") == W1 else r
                                                   for r in self.rows]), W1, "disabled"),
                 "absent record": (lambda: C.record_path(self.ws).unlink(missing_ok=True), W1, "record_missing"),
                 "unreadable record": (lambda: C.record_path(self.ws).write_text("{"), W1, "record_unreadable")}
        for state, (fixture, worker, reason) in cases.items():
            for env in ({}, {"WORKER_POOL_ACT_AS_CORE": "1"}):
                with self.subTest(state=state, **env), mock.patch.dict(os.environ, env):
                    fixture()
                    out = self.config(worker)
                    self.assertEqual(out.get("reason", ""), reason)
                    if not reason:
                        self.assertEqual(out["agent_id"], AGENTS[W1])
                        continue
                    self.assertFalse(C.worker_mcp_config_path(worker, self.ws).exists())
                    with self.assertRaises(C.NoWorkerCredential) as cm:
                        C.worker_mcp_credential(worker, workspace=self.ws, environ={}, server=SERVER)
                    self.assertEqual(cm.exception.reason, reason, "the same reason the seat's resolver gives")

    def two_servers(self, primary):
        """W1 holds an identity on SERVER and on OTHER_SERVER; the core's primary connection is on `primary`."""
        other = C.worker_instance_for(OTHER_SERVER, W1)
        rows = [row("core", CORE_AGENT, primary=primary == SERVER),
                row("core-old", f"@core:{OTHER_SERVER}", server=OTHER_SERVER, primary=primary == OTHER_SERVER)]
        rows += [r for r in self.rows if r.get("worker")]
        rows.append(row(other, f"@alpha:{OTHER_SERVER}", server=OTHER_SERVER, worker=W1))
        self.record(rows)

    def test_the_file_names_the_primary_connections_server_of_several(self):
        for primary in (SERVER, OTHER_SERVER):
            with self.subTest(primary=primary):
                self.two_servers(primary)
                out = self.config(W1)
                self.assertEqual(out["server"], primary)
                entry = json.loads(Path(out["path"]).read_text())["mcpServers"]["ag2-space"]
                self.assertEqual(entry["url"], dotspace.dotspace_for(primary, fetch=dotspace.NO_FETCH).mcp_url)
                self.assertIn(f"--server {primary} ", entry["headersHelper"])

    def test_the_sessions_own_descriptor_never_picks_the_server(self):
        self.two_servers(OTHER_SERVER)
        desc = self.root / "desc.json"
        desc.write_text(json.dumps({"agent_id": f"@alpha:{SERVER}"}))
        with mock.patch.dict(os.environ, {C.MCP_DESCRIPTOR_ENV: str(desc)}):
            self.assertEqual(self.config(W1)["server"], OTHER_SERVER)

    def test_no_primary_connection_writes_nothing_and_says_so(self):
        self.record([dict(r, primary=False) for r in self.rows])
        self.assertEqual(self.config(W1), {"path": "", "reason": "no_primary"})
        self.assertFalse(C.worker_mcp_config_path(W1, self.ws).exists())

    def test_with_no_primary_the_decisions_refusal_is_named_no_primary(self):
        for case, worker in (("two identities", W1), ("none", BARE)):
            with self.subTest(case=case):
                self.two_servers(primary=None)
                with self.assertRaises(C.NoWorkerCredential):
                    C.worker_identity_decision(worker, workspace=self.ws, environ={}, server=None)
                self.assertEqual(self.config(worker), {"path": "", "reason": "no_primary"})
                self.assertFalse(C.worker_mcp_config_path(worker, self.ws).exists())

    def test_a_descriptor_refusal_keeps_its_own_name(self):
        for reason in ("descriptor_missing", "descriptor_unresolved"):
            with self.subTest(reason=reason), mock.patch.object(
                    C, "worker_identity_decision", side_effect=C.NoWorkerCredential(reason, "x")):
                self.assertEqual(self.config(W1), {"path": "", "reason": reason})
                self.assertIn(reason, C.WORKER_MCP_CONFIG_REASONS)

    def test_a_seat_with_the_desktop_proxy_is_left_alone(self):
        self.seat({"s-space": {"command": "/app/node", "args": ["proxy.mjs"]}})
        before = (self.ccd / ".claude.json").read_bytes()
        self.assertEqual(self.config(W1), {"path": "", "reason": "desktop_proxy"})
        self.assertFalse(C.worker_mcp_config_path(W1, self.ws).exists())
        self.assertEqual((self.ccd / ".claude.json").read_bytes(), before)

    def test_an_ag2_space_already_registered_is_not_shadowed(self):
        self.seat({"ag2-space": {"type": "http", "url": MCP_URL, "headersHelper": "x"}})
        self.assertEqual(self.config(W1)["reason"], "name_taken")
        (self.ccd / ".claude.json").write_text(json.dumps(
            {"projects": {"/somewhere": {"mcpServers": {"ag2-space": {}}}}}))
        self.assertEqual(self.config(W1)["reason"], "name_taken")

    def test_an_unreadable_seat_config_writes_nothing(self):
        (self.ccd / ".claude.json").write_text("{not json")
        self.assertEqual(self.config(W1)["reason"], "config_unreadable")

    def test_a_seat_config_that_is_not_an_object_writes_nothing(self):
        (self.ccd / ".claude.json").write_text("[]")
        self.assertEqual(self.config(W1)["reason"], "config_unreadable")

    def test_a_session_that_names_no_worker_is_refused(self):
        for worker in ("", "Not A Worker"):
            with self.assertRaises(C.NoWorkerCredential):
                self.config(worker)

    def test_the_mint_is_the_packages_own(self):
        self.assertTrue(callable(C._mcp_auth().mint))
        self.assertEqual(C._mcp_auth().SERVER_NAME, "ag2-space")

    def test_a_server_with_no_mcp_endpoint_writes_nothing(self):
        out = C.worker_mcp_config(W1, Path("/repo"), "", self.ws, claude_config=self.ccd / ".claude.json",
                                  space_of=lambda _name: None)
        self.assertEqual(out, {"path": "", "reason": "no_endpoint"})

    def test_the_names_match_the_ones_they_mirror(self):
        sys.path.insert(0, str(ROOT / "packages" / "ag2-sparrow"))
        from ag2_sparrow import mcp_auth
        sys.path.insert(0, str(ROOT / "skills" / "worker-pool" / "scripts"))
        import codex_worker_mcp
        self.assertEqual(C.WORKER_MCP_SERVER_NAME, mcp_auth.SERVER_NAME)
        self.assertEqual(C.DESKTOP_MCP_SERVER_NAME, codex_worker_mcp.SERVER_KEY)


class TheHeadersHelper(Base):
    """The helper mints only for the endpoint its own command line carries: the URL the session loaded."""

    def setUp(self):
        super().setUp()
        for w in (W1, W2):
            self.config(w)

    def loaded(self, worker=W1):
        """The --endpoint the written entry's helper command carries, as a session launched now loads it."""
        entry = json.loads(C.worker_mcp_config_path(worker, self.ws).read_text())["mcpServers"]["ag2-space"]
        argv = shlex.split(entry["headersHelper"])
        endpoint = argv[argv.index("--endpoint") + 1]
        self.assertEqual(endpoint, entry["url"], "the helper is bound to the entry's own url")
        return endpoint

    def headers(self, worker=W1, endpoint=MCP_URL, auth=None):
        return C.worker_mcp_headers(worker, SERVER, endpoint, workspace=self.ws, environ={},
                                    mcp_auth=auth or FakeAuth())

    def refused(self, reason, worker=W1, endpoint=MCP_URL, auth=None):
        auth = auth or FakeAuth()
        with self.assertRaises(C.WorkerMcpEndpointRefused) as cm:
            self.headers(worker, endpoint, auth)
        self.assertEqual(cm.exception.reason, reason)
        self.assertIn(reason, C.WORKER_MCP_ENDPOINT_REASONS)
        self.assertNotIn("mint", [s[0] for s in auth.seen], "nothing is minted")
        for secret in (CORE_SECRET, SECRETS[W1], SECRETS[W2]):
            self.assertNotIn(secret, str(cm.exception))
        self.assertTrue(all(s[2] == SECRETS[worker] for s in auth.seen), "only the worker's own token is used")
        return auth

    def test_the_endpoint_key_keeps_every_route_distinction(self):
        k = C.mcp_endpoint_key
        self.assertEqual(k("https://MCP.Example.org/mcp"), ("mcp.example.org", 443, "/mcp"))
        self.assertEqual(k("https://mcp.example.org:443/mcp"), k("https://mcp.example.org/mcp"))
        self.assertEqual(k("https://mcp.example.org"), k("https://mcp.example.org/"))
        for other in ("https://mcp.example.org/mcp/", "https://mcp.example.org:8443/mcp",
                      "https://mcp.example.org/mcp/v2", "https://mcp.example.org/MCP"):
            self.assertNotEqual(k(other), k("https://mcp.example.org/mcp"), other)
        self.assertEqual(k("HTTPS://mcp.example.org/mcp"), k("https://mcp.example.org/mcp"), "scheme case")
        self.assertNotEqual(k("https://mcp.example.org./mcp"), k("https://mcp.example.org/mcp"),
                            "a trailing dot is another name, so it never matches")
        self.assertEqual(k("https://mcp.example.org@evil.example/mcp"), None, "userinfo is refused, never a host")
        for bad in ("http://mcp.example.org/mcp", "https:///mcp", "https://mcp.example.org/mcp?x=1",
                    "https://mcp.example.org/mcp#f", "https://u:p@mcp.example.org/mcp", "https://h:99999/mcp",
                    "", None):
            self.assertIsNone(k(bad), bad)

    def test_the_written_helper_carries_the_entrys_own_url(self):
        self.assertEqual(self.loaded(), MCP_URL)

    def test_a_matching_endpoint_mints(self):
        host = MCP_URL.split("/")[2]
        for discovered in (MCP_URL, MCP_URL.replace(host, host.upper()), MCP_URL.replace(host, host + ":443")):
            with self.subTest(discovered=discovered):
                got = self.headers(endpoint=self.loaded(), auth=FakeAuth(discovered))
                self.assertEqual(got, {"Authorization": "Bearer short-lived-" + SECRETS[W1]})

    def test_discovery_disagreeing_with_the_loaded_endpoint_refuses(self):
        host = MCP_URL.split("/")[2]
        for discovered, reason in ((MCP_URL.replace(host, "mcp.elsewhere.example"), "endpoint_mismatch"),
                                   (MCP_URL.replace(host, host + ":8443"), "endpoint_mismatch"),
                                   (MCP_URL + "/other", "endpoint_mismatch"),
                                   (MCP_URL + "/", "endpoint_mismatch"),
                                   (MCP_URL.replace("https://", "http://"), "endpoint_not_https"),
                                   ("", "endpoint_not_https")):
            with self.subTest(discovered=discovered):
                self.refused(reason, auth=FakeAuth(discovered))

    def test_no_endpoint_or_a_non_https_one_refuses_before_any_credential_is_read(self):
        with mock.patch.object(C, "worker_mcp_credential", side_effect=AssertionError("credential read")):
            self.assertEqual(self.refused("endpoint_missing", endpoint="").seen, [])
            plain = MCP_URL.replace("https:", "http:")
            self.assertEqual(self.refused("endpoint_not_https", endpoint=plain).seen, [])

    def test_a_config_rewritten_after_launch_never_moves_a_running_sessions_binding(self):
        old = self.loaded()
        host = MCP_URL.split("/")[2]
        moved = MCP_URL.replace(host, "mcp.elsewhere.example")
        C.worker_mcp_config(W1, Path("/repo"), "/py/bin/python3", self.ws,
                            claude_config=self.ccd / ".claude.json",
                            space_of=lambda _n: types.SimpleNamespace(mcp_url=moved))
        self.assertEqual(self.loaded(), moved, "a later launch wrote a new entry")
        got = self.headers(endpoint=old, auth=FakeAuth(MCP_URL))
        self.assertEqual(got, {"Authorization": "Bearer short-lived-" + SECRETS[W1]},
                         "the old session still binds to the endpoint it loaded")
        self.refused("endpoint_mismatch", endpoint=old, auth=FakeAuth(moved))

    def test_a_discovery_error_refuses_without_quoting_an_unredacted_one(self):
        mcp_error = type("McpAuthError", (Exception,), {})
        auth = self.refused("discovery_failed",
                            auth=FakeAuth(error=mcp_error("MCP discovery answered 302 (no detail)")))
        self.assertEqual([s[0] for s in auth.seen], ["discover"])
        with self.assertRaises(C.WorkerMcpEndpointRefused) as cm:
            self.headers(auth=FakeAuth(error=RuntimeError("raw " + SECRETS[W1])))
        self.assertEqual(cm.exception.reason, "discovery_failed")
        self.assertNotIn(SECRETS[W1], str(cm.exception))

    def test_a_refusal_never_falls_back_to_another_credential(self):
        host = MCP_URL.split("/")[2]
        auth = self.refused("endpoint_mismatch", auth=FakeAuth(MCP_URL.replace(host, "mcp.elsewhere.example")))
        self.assertEqual([(s[0], s[2]) for s in auth.seen], [("discover", SECRETS[W1])])

    def test_mints_with_the_workers_own_token_only(self):
        auth = FakeAuth()
        got = self.headers(auth=auth)
        self.assertEqual(got, {"Authorization": "Bearer short-lived-" + SECRETS[W1]})
        self.assertTrue(auth.seen and all(s[2] == SECRETS[W1] for s in auth.seen))

    def test_a_worker_with_no_identity_is_refused_and_nothing_is_minted(self):
        auth = FakeAuth()
        with self.assertRaises(C.NoWorkerCredential) as cm:
            self.headers(BARE, auth=auth)
        self.assertNotIn(CORE_SECRET, str(cm.exception))
        self.assertEqual(auth.seen, [])

    def test_a_variable_named_after_the_workers_ref_is_never_its_token(self):
        ref = C.token_ref_for(C.worker_instance_for(SERVER, W1))
        auth = FakeAuth()
        with mock.patch.dict(os.environ, {ref: RELAY + "|" + CORE_SECRET}):
            got = C.worker_mcp_headers(W1, SERVER, MCP_URL, workspace=self.ws, mcp_auth=auth)
            self.assertEqual(got, {"Authorization": "Bearer short-lived-" + SECRETS[W1]})
            del VAULT[ref]
            with self.assertRaises(C.NoWorkerCredential):
                C.worker_mcp_headers(W1, SERVER, MCP_URL, workspace=self.ws, mcp_auth=FakeAuth())
        self.assertNotIn(CORE_SECRET, [s[2] for s in auth.seen])

    def test_a_missing_token_is_refused_never_replaced_by_the_cores(self):
        del VAULT[C.token_ref_for(C.worker_instance_for(SERVER, W1))]
        auth = FakeAuth()
        with self.assertRaises(C.NoWorkerCredential):
            self.headers(auth=auth)
        self.assertEqual(auth.seen, [])


def _cli_module():
    spec = importlib.util.spec_from_file_location("connections_cli", ROOT / "scripts" / "connections.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TheCli(Base):
    """The verbs parse, call one unit and print: the path or the header on stdout, a reason on stderr."""

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = _cli_module().main(["--workspace", str(self.ws), *argv])
        return rc, out.getvalue(), err.getvalue()

    def test_config_prints_the_path_or_the_reason(self):
        args = ("worker-mcp-config", "--repo", "/repo", "--claude-config", str(self.ccd / ".claude.json"))
        rc, out, err = self.run_cli(*args, "--worker", W1)
        self.assertEqual((rc, out.strip(), err), (0, str(C.worker_mcp_config_path(W1, self.ws)), ""))
        rc, out, err = self.run_cli(*args, "--worker", BARE)
        self.assertEqual((rc, out), (0, ""))
        self.assertIn("no_identity: " + C.WORKER_MCP_CONFIG_REASONS["no_identity"], err)
        self.seat({"ag2-space": {"type": "http", "url": MCP_URL}})
        rc, out, err = self.run_cli(*args, "--worker", W1)
        self.assertIn("used as registered", err)
        self.assertEqual(set(C.WORKER_MCP_CONFIG_REASONS),
                         {"desktop_proxy", "name_taken", "config_unreadable", "no_identity", "no_endpoint",
                          "disabled", "record_missing", "record_unreadable", "ambiguous_server", "no_primary",
                          "descriptor_missing", "descriptor_unresolved"})

    def test_headers_prints_only_the_header(self):
        with mock.patch.object(C, "_mcp_auth", return_value=FakeAuth()):
            rc, out, err = self.run_cli("worker-mcp-headers", "--worker", W1, "--server", SERVER,
                                        "--endpoint", MCP_URL)
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out), {"Authorization": "Bearer short-lived-" + SECRETS[W1]})

    def test_headers_refusals_name_a_reason_and_no_secret(self):
        rc, out, err = self.run_cli("worker-mcp-headers", "--worker", W1, "--server", SERVER)
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("refused, endpoint_missing", err)
        rc, out, err = self.run_cli("worker-mcp-headers", "--worker", BARE, "--server", SERVER,
                                    "--endpoint", MCP_URL)
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("refused", err)
        mcp_error = type("McpAuthError", (Exception,), {})
        for exc, said in ((mcp_error("discovery answered 401"), "discovery answered 401"),
                          (RuntimeError(SECRETS[W1]), "RuntimeError")):
            with self.subTest(said=said), mock.patch.object(C, "worker_mcp_headers", side_effect=exc):
                rc, out, err = self.run_cli("worker-mcp-headers", "--worker", W1, "--server", SERVER, "--endpoint",
                                            MCP_URL)
            self.assertEqual((rc, out), (1, ""))
            self.assertIn(said, err)
            self.assertNotIn(SECRETS[W1], err)


class TheLauncherHelper(Base):
    """`worker_mcp_config` as the launcher runs it, in a child with a hermetic environment."""

    def run_helper(self, worker, **env):
        log = self.root / "py.log"
        shim = self.root / "py"
        shim.write_text(f'#!/bin/sh\necho "$*" >> "{log}"\nexec "{sys.executable}" "$@"\n')
        shim.chmod(0o755)
        script = f'. "{HELPER}"; worker_mcp_config "{ROOT}" "{shim}" "{worker}" "{self.ws}" "{self.ccd}"'
        proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                              env=hermetic_env(SUTANDO_WORKSPACE_DIR=str(self.ws), **env))
        calls = log.read_text() if log.exists() else ""
        return proc, calls

    def test_switch_off_writes_nothing_and_never_runs_the_writer(self):
        proc, calls = self.run_helper(W1)
        self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "", ""))
        self.assertNotIn("worker-mcp-config", calls)
        self.assertFalse((self.ws / "state" / "worker-mcp").exists())

    def test_a_listed_worker_gets_its_file(self):
        proc, calls = self.run_helper(W1, WORKER_POOL_OWN_MCP_WORKERS=f"{W2}, {W1}")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), str(C.worker_mcp_config_path(W1, self.ws)))
        self.assertIn("worker-mcp-config", calls)

    def test_an_unlisted_worker_gets_nothing_while_another_is_on(self):
        proc, _ = self.run_helper(W2, WORKER_POOL_OWN_MCP_WORKERS=W1)
        self.assertEqual((proc.returncode, proc.stdout), (0, ""))

    def test_a_listed_worker_with_no_identity_still_launches_with_nothing(self):
        proc, _ = self.run_helper(BARE, WORKER_POOL_OWN_MCP_WORKERS=BARE)
        self.assertEqual((proc.returncode, proc.stdout), (0, ""))
        self.assertIn("no_identity", proc.stderr)
        self.assertNotIn("never given the core", proc.stderr)
        self.assertFalse(C.worker_mcp_config_path(BARE, self.ws).exists())

    def test_the_launchers_own_lines_leave_session_args_unchanged_when_off(self):
        text = LAUNCHER.read_text()
        start = text.index('_own_mcp="$(worker_mcp_config ')
        block = text[start:text.index("\n", text.index('SESSION_ARGS+=(--mcp-config "$_own_mcp")', start))]
        script = (f'. "{HELPER}"; REPO="{ROOT}"; WORKER_PY="{sys.executable}"; SUTANDO_INSTANCE_ID={W1}\n'
                  f'SUTANDO_WORKSPACE_DIR="{self.ws}"; CLAUDE_CONFIG_DIR="{self.ccd}"\n'
                  'SESSION_ARGS=(--session-id fixture-session --model fixture-model)\n'
                  f'{block}\nprintf "%s\\n" "${{SESSION_ARGS[@]}}"')
        for env, want in (({}, ["--session-id", "fixture-session", "--model", "fixture-model"]),
                          ({"WORKER_POOL_OWN_MCP_WORKERS": W1},
                           ["--session-id", "fixture-session", "--model", "fixture-model", "--mcp-config",
                            str(C.worker_mcp_config_path(W1, self.ws))])):
            with self.subTest(**env):
                proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                                      env=hermetic_env(**env))
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(proc.stdout.splitlines(), want)

    def test_the_launcher_asks_after_the_seats_folder_is_final_and_before_the_session_starts(self):
        text = LAUNCHER.read_text()
        folder = text.index('export CLAUDE_CONFIG_DIR="$_own_ccd"')
        ours = text.index('_own_mcp="$(worker_mcp_config ')
        start = text.index("if ! launch_claude_session; then")
        self.assertLess(folder, ours)
        self.assertLess(ours, start)


if __name__ == "__main__":
    unittest.main()
