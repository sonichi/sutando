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
MCP_URL = dotspace.dotspace_for(SERVER, fetch=dotspace.NO_FETCH).mcp_url
RELAY = f"https://chat.{SERVER}/relay"
CORE_AGENT = f"@core:{SERVER}"
W1, W2, BARE = "w-alpha", "w-beta", "w-bare"
AGENTS = {W1: f"@alpha:{SERVER}", W2: f"@beta:{SERVER}"}
CORE_SECRET = "core-secret-fixture"
SECRETS = {W1: "alpha-secret-fixture", W2: "beta-secret-fixture"}
LAUNCHER = ROOT / "skills" / "worker-pool" / "scripts" / "launch-worker-session.sh"
HELPER = ROOT / "skills" / "worker-pool" / "scripts" / "worker-mcp-credential.sh"


def row(instance, agent, **extra):
    r = {"server": SERVER, "instance": instance, "gateway_url": RELAY, "token_ref": C.token_ref_for(instance),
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
        self.assertTrue(entry["headersHelper"].endswith(f"worker-mcp-headers --worker {W1} --server {SERVER}"))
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

    def test_a_disabled_or_parked_identity_is_no_identity(self):
        for extra in ({"disabled": True}, {"parked": True}):
            with self.subTest(**extra):
                rows = [dict(r, **extra) if r.get("worker") == W1 else r for r in self.rows]
                self.record(rows)
                self.assertEqual(self.config(W1)["reason"], "no_identity")
                self.assertFalse(C.worker_mcp_config_path(W1, self.ws).exists())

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
    def setUp(self):
        super().setUp()
        for w in (W1, W2):
            self.config(w)

    def pin(self, worker, url):
        path = C.worker_mcp_config_path(worker, self.ws)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"mcpServers": {"ag2-space": {"type": "http", "url": url, "headersHelper": "x"}}}))

    def refused(self, reason, worker=W1, auth=None):
        auth = auth or FakeAuth()
        with self.assertRaises(C.WorkerMcpEndpointRefused) as cm:
            C.worker_mcp_headers(worker, SERVER, workspace=self.ws, environ={}, mcp_auth=auth)
        self.assertEqual(cm.exception.reason, reason)
        self.assertIn(reason, C.WORKER_MCP_ENDPOINT_REASONS)
        self.assertNotIn("mint", [s[0] for s in auth.seen], "nothing is minted")
        for secret in (CORE_SECRET, SECRETS[W1], SECRETS[W2]):
            self.assertNotIn(secret, str(cm.exception))
        self.assertTrue(all(s[2] == SECRETS[worker] for s in auth.seen), "only the worker's own token is used")
        return auth

    def test_the_endpoint_key_normalises_only_case_default_port_and_one_trailing_slash(self):
        k = C.mcp_endpoint_key
        self.assertEqual(k("https://MCP.Example.org/mcp"), ("mcp.example.org", 443, "/mcp"))
        self.assertEqual(k("https://mcp.example.org:443/mcp/"), k("https://mcp.example.org/mcp"))
        self.assertNotEqual(k("https://mcp.example.org:8443/mcp"), k("https://mcp.example.org/mcp"))
        self.assertNotEqual(k("https://mcp.example.org/mcp/v2"), k("https://mcp.example.org/mcp"))
        for bad in ("http://mcp.example.org/mcp", "https:///mcp", "https://mcp.example.org/mcp?x=1",
                    "https://mcp.example.org/mcp#f", "https://u:p@mcp.example.org/mcp", "https://h:99999/mcp",
                    "", None):
            self.assertIsNone(k(bad), bad)

    def test_a_matching_endpoint_mints(self):
        host = MCP_URL.split("/")[2]
        for discovered in (MCP_URL, MCP_URL + "/", MCP_URL.replace(host, host.upper()),
                           MCP_URL.replace(host, host + ":443")):
            with self.subTest(discovered=discovered):
                got = C.worker_mcp_headers(W1, SERVER, workspace=self.ws, environ={}, mcp_auth=FakeAuth(discovered))
                self.assertEqual(got, {"Authorization": "Bearer short-lived-" + SECRETS[W1]})

    def test_discovery_disagreeing_with_the_config_refuses(self):
        host = MCP_URL.split("/")[2]
        for discovered, reason in ((MCP_URL.replace(host, "mcp.elsewhere.example"), "endpoint_mismatch"),
                                   (MCP_URL.replace(host, host + ":8443"), "endpoint_mismatch"),
                                   (MCP_URL + "/other", "endpoint_mismatch"),
                                   (MCP_URL.replace("https://", "http://"), "endpoint_not_https"),
                                   ("", "endpoint_not_https")):
            with self.subTest(discovered=discovered):
                self.refused(reason, auth=FakeAuth(discovered))

    def test_a_discovery_error_refuses_without_quoting_an_unredacted_one(self):
        mcp_error = type("McpAuthError", (Exception,), {})
        auth = self.refused("discovery_failed", auth=FakeAuth(error=mcp_error("MCP discovery answered 302 (no detail)")))
        self.assertEqual([s[0] for s in auth.seen], ["discover"])
        with self.assertRaises(C.WorkerMcpEndpointRefused) as cm:
            C.worker_mcp_headers(W1, SERVER, workspace=self.ws, environ={},
                                 mcp_auth=FakeAuth(error=RuntimeError("raw " + SECRETS[W1])))
        self.assertEqual(cm.exception.reason, "discovery_failed")
        self.assertNotIn(SECRETS[W1], str(cm.exception))

    def test_a_config_edited_to_another_host_or_scheme_refuses(self):
        host = MCP_URL.split("/")[2]
        self.pin(W1, MCP_URL.replace(host, "mcp.elsewhere.example"))
        self.refused("endpoint_mismatch")
        self.pin(W1, MCP_URL.replace("https://", "http://"))
        auth = self.refused("endpoint_not_https")
        self.assertEqual(auth.seen, [], "a bad pin refuses before the vault or discovery")

    def test_a_missing_or_broken_config_refuses_before_any_credential_is_read(self):
        C.worker_mcp_config_path(W1, self.ws).unlink()
        with mock.patch.object(C, "worker_mcp_credential", side_effect=AssertionError("credential read")):
            self.assertEqual(self.refused("config_unreadable").seen, [])
            C.worker_mcp_config_path(W1, self.ws).write_text('{"mcpServers": {}}')
            self.assertEqual(self.refused("config_unreadable").seen, [])

    def test_a_refusal_never_falls_back_to_another_credential(self):
        host = MCP_URL.split("/")[2]
        auth = self.refused("endpoint_mismatch", auth=FakeAuth(MCP_URL.replace(host, "mcp.elsewhere.example")))
        self.assertEqual([(s[0], s[2]) for s in auth.seen], [("discover", SECRETS[W1])])

    def test_mints_with_the_workers_own_token_only(self):
        auth = FakeAuth()
        got = C.worker_mcp_headers(W1, SERVER, workspace=self.ws, environ={}, mcp_auth=auth)
        self.assertEqual(got, {"Authorization": "Bearer short-lived-" + SECRETS[W1]})
        self.assertTrue(auth.seen and all(s[2] == SECRETS[W1] for s in auth.seen))

    def test_a_worker_with_no_identity_is_refused_and_nothing_is_minted(self):
        self.pin(BARE, MCP_URL)
        auth = FakeAuth()
        with self.assertRaises(C.NoWorkerCredential) as cm:
            C.worker_mcp_headers(BARE, SERVER, workspace=self.ws, environ={}, mcp_auth=auth)
        self.assertNotIn(CORE_SECRET, str(cm.exception))
        self.assertEqual(auth.seen, [])

    def test_a_variable_named_after_the_workers_ref_is_never_its_token(self):
        ref = C.token_ref_for(C.worker_instance_for(SERVER, W1))
        auth = FakeAuth()
        with mock.patch.dict(os.environ, {ref: RELAY + "|" + CORE_SECRET}):
            got = C.worker_mcp_headers(W1, SERVER, workspace=self.ws, mcp_auth=auth)
            self.assertEqual(got, {"Authorization": "Bearer short-lived-" + SECRETS[W1]})
            del VAULT[ref]
            with self.assertRaises(C.NoWorkerCredential):
                C.worker_mcp_headers(W1, SERVER, workspace=self.ws, mcp_auth=FakeAuth())
        self.assertNotIn(CORE_SECRET, [s[2] for s in auth.seen])

    def test_a_missing_token_is_refused_never_replaced_by_the_cores(self):
        del VAULT[C.token_ref_for(C.worker_instance_for(SERVER, W1))]
        auth = FakeAuth()
        with self.assertRaises(C.NoWorkerCredential):
            C.worker_mcp_headers(W1, SERVER, workspace=self.ws, environ={}, mcp_auth=auth)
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
                         {"desktop_proxy", "name_taken", "config_unreadable", "no_identity", "no_endpoint"})

    def test_headers_prints_only_the_header(self):
        self.config(W1)
        with mock.patch.object(C, "_mcp_auth", return_value=FakeAuth()):
            rc, out, err = self.run_cli("worker-mcp-headers", "--worker", W1, "--server", SERVER)
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out), {"Authorization": "Bearer short-lived-" + SECRETS[W1]})

    def test_headers_refusals_name_a_reason_and_no_secret(self):
        rc, out, err = self.run_cli("worker-mcp-headers", "--worker", BARE, "--server", SERVER)
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("refused", err)
        mcp_error = type("McpAuthError", (Exception,), {})
        for exc, said in ((mcp_error("discovery answered 401"), "discovery answered 401"),
                          (RuntimeError(SECRETS[W1]), "RuntimeError")):
            with self.subTest(said=said), mock.patch.object(C, "worker_mcp_headers", side_effect=exc):
                rc, out, err = self.run_cli("worker-mcp-headers", "--worker", W1, "--server", SERVER)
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
