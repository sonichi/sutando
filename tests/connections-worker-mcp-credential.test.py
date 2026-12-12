#!/usr/bin/env python3
"""A worker seat's s-space MCP proxy mints from the worker's own credential, never the core's.

`connections.worker_mcp_credential` answers with the worker's own identity row and the token the
vault holds for it, resolved by `connection_credential` like every room client's; it refuses, with
a reason and no secret, for a session that names no worker, a worker with no identity, a disabled
or parked row, an unreadable record or a missing token. Only the pool's explicit opt-in
(`allow_core`, `--allow-core`) answers `acts_as: core` for a worker with no serving identity, carrying the
core's own lane and token for the seat's server, resolved the same way (the vault's included), so the proxy
needs no lane env file for it. That core secret leaves only with the owner's word (WORKER_POOL_ACT_AS_CORE in the
host's .env, never the caller's flag or environment) and the seat's own descriptor (this user's, writable by no
one else, minting at the core row's gateway); otherwise, or with no core token, the answer is the bare
`acts_as: core`. `scripts/connections.py worker-mcp-credential` prints that one JSON line
to stdout for the proxy's memory, and `worker-mcp-credential-argv` the argv the launcher exports.

The record and the vault are fixtures; the CLI runs in a subprocess with a fake vault module.

Run: python3 tests/connections-worker-mcp-credential.test.py
"""
from _helpers.hermetic_env import hermetic_env, isolate_os_environ

isolate_os_environ(SUTANDO_SUPPRESS_CCD_FALLBACK_BANNER="1")

import json
import os
import shutil
import subprocess
import threading
import sys
import tempfile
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

ALPHA = "https://chat.alpha-fixture.net/relay"
CORE_AGENT, OWN_AGENT = "@core:alpha-fixture.net", "@helper:alpha-fixture.net"
W, OTHER_W = "7c700e11" + "0" * 24, "9d9d9d9d" + "0" * 24
OWN = C.worker_instance_for("alpha-fixture.net", W)
CORE_SECRET, OWN_SECRET = "core-secret", "own-secret"


def row(server, instance, gateway_url, agent, **extra):
    r = {"server": server, "instance": instance, "gateway_url": gateway_url,
         "token_ref": C.token_ref_for(instance), "primary": False, "added_by": "owner",
         "added_at": "2026-10-01T00:00:00Z", "verified": True, "server_source": "identity",
         "agent_mxid": agent}
    r.update(extra)
    return r


def rows(**own):
    return [row("alpha-fixture.net", "alpha", ALPHA, CORE_AGENT, primary=True),
            row("alpha-fixture.net", OWN, ALPHA, OWN_AGENT, worker=W, **own)]


class Base(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="worker-mcp-credential-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.ws = self.root / "workspace"
        (self.ws / "state").mkdir(parents=True)
        (self.root / "config" / "channels").mkdir(parents=True)
        VAULT.clear()
        VAULT[C.token_ref_for("alpha")] = ALPHA + "|" + CORE_SECRET
        VAULT[C.token_ref_for(OWN)] = ALPHA + "|" + OWN_SECRET
        self.record(rows())
        patcher = mock.patch.dict("os.environ", {"CLAUDE_CONFIG_DIR": str(self.root / "config")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def record(self, rws):
        C.record_path(self.ws).write_text(json.dumps({"schema_version": C.SCHEMA_VERSION, "connections": rws}))

    def credential(self, worker, environ=None):
        return C.worker_mcp_credential(worker, workspace=self.ws, environ=environ or {})

    def refused(self, worker, **kw):
        with self.assertRaises(C.NoWorkerCredential) as cm:
            self.credential(worker, **kw)
        self.assertNotIn(CORE_SECRET, str(cm.exception))
        self.assertNotIn(OWN_SECRET, str(cm.exception))
        return cm.exception.reason


class TheResolver(Base):
    def test_the_workers_own_row_and_vault_token(self):
        cred = self.credential(W)
        self.assertEqual(cred, {"worker": W, "acts_as": "worker", "lane": OWN, "server": "alpha-fixture.net",
                                "agent_id": OWN_AGENT, "relay": ALPHA, "bearer": OWN_SECRET})
        self.assertNotEqual(cred["bearer"], CORE_SECRET)
        self.assertEqual(C.worker_enabled_identity(W, self.ws)["instance"], OWN)

    def test_a_bare_secret_in_the_vault_keeps_the_rows_gateway_as_its_relay(self):
        VAULT[C.token_ref_for(OWN)] = OWN_SECRET
        cred = self.credential(W)
        self.assertEqual((cred["relay"], cred["bearer"]), (ALPHA, OWN_SECRET))

    def test_the_cores_session_is_refused(self):
        self.assertEqual(self.refused(""), "no_worker")
        self.assertEqual(self.refused("Not A Worker"), "no_worker")

    def test_a_worker_with_no_identity_of_its_own_is_refused(self):
        self.assertEqual(self.refused(OTHER_W), "no_identity")
        self.assertIsNone(C.worker_enabled_identity(OTHER_W, self.ws))

    def test_a_disabled_or_parked_identity_is_refused(self):
        for extra in ({"disabled": True}, {"parked": True}):
            with self.subTest(**extra):
                self.record(rows(**extra))
                self.assertEqual(self.refused(W), "disabled")
                self.assertIsNone(C.worker_enabled_identity(W, self.ws))

    def test_the_switch_table(self):
        """Switch off/on x the worker's identity state: the exact outcome and reason of each cell. The opt-in
        reaches the core's agent only for a worker with no identity row at all in a readable record."""
        own = {"worker": W, "acts_as": "worker", "lane": OWN, "server": "alpha-fixture.net", "agent_id": OWN_AGENT,
               "relay": ALPHA, "bearer": OWN_SECRET}
        # The caller's opt-in alone: the bare answer, never the core's secret (the owner's word is not given).
        core = {"worker": OTHER_W, "acts_as": "core", "reason": "no_identity"}
        cases = {
            # state: (fixture, worker, switch off, switch on); a string is the refusal's reason
            "live": (lambda: self.record(rows()), W, own, own),
            "no identity": (lambda: self.record(rows()), OTHER_W, "no_identity", core),
            "disabled": (lambda: self.record(rows(disabled=True)), W, "disabled", "disabled"),
            "parked": (lambda: self.record(rows(parked=True)), W, "disabled", "disabled"),
            "unreadable": (lambda: C.record_path(self.ws).write_text("{not json"), W, "record_unreadable",
                           "record_unreadable"),
            "unreadable, no identity": (lambda: C.record_path(self.ws).write_text("{not json"), OTHER_W,
                                        "record_unreadable", "record_unreadable"),
            "only on another server": (lambda: self.record(rows()), W, "no_identity", "no_identity"),
            "absent file": (self.no_record, OTHER_W, "record_missing", "record_missing"),
            "empty file": (lambda: self.bad_record(""), OTHER_W, "record_unreadable", "record_unreadable"),
            "valid JSON, wrong shape": (lambda: self.bad_record('{"connections": []}'), OTHER_W,
                                        "record_unreadable", "record_unreadable"),
            "a directory in its place": (self.dir_record, OTHER_W, "record_unreadable", "record_unreadable"),
        }
        if os.geteuid() != 0:  # root reads a mode-000 file
            cases["permission error"] = (self.locked_record, OTHER_W, "record_unreadable", "record_unreadable")
        for state, (fixture, worker, off, on) in cases.items():
            for allow_core, want in ((False, off), (True, on)):
                with self.subTest(state=state, switch=allow_core):
                    fixture()
                    kw = {"server": "beta-fixture.net"} if state == "only on another server" else {}
                    if isinstance(want, str):
                        with self.assertRaises(C.NoWorkerCredential) as cm:
                            C.worker_mcp_credential(worker, workspace=self.ws, environ={}, allow_core=allow_core, **kw)
                        self.assertEqual(cm.exception.reason, want)
                        self.assertNotIn(CORE_SECRET, str(cm.exception))
                        self.assertNotIn(OWN_SECRET, str(cm.exception))
                    else:
                        got = C.worker_mcp_credential(worker, workspace=self.ws, environ={}, allow_core=allow_core, **kw)
                        self.assertEqual(got, want)

    def test_a_missing_token_is_refused_and_never_answered_with_the_cores(self):
        del VAULT[C.token_ref_for(OWN)]
        self.assertEqual(self.refused(W), "no_token")
        VAULT[C.token_ref_for(OWN)] = "https://chat.beta-fixture.net/relay|" + OWN_SECRET
        self.assertEqual(self.refused(W), "no_token", "a token for another gateway is no token for this row")

    def no_record(self):
        path = C.record_path(self.ws)
        if path.is_dir():
            path.rmdir()
        else:
            path.unlink(missing_ok=True)

    def bad_record(self, text):
        self.no_record()
        C.record_path(self.ws).write_text(text)

    def dir_record(self):
        self.no_record()
        C.record_path(self.ws).mkdir()

    def locked_record(self):
        self.no_record()
        self.record(rows())
        C.record_path(self.ws).chmod(0)
        self.addCleanup(C.record_path(self.ws).chmod, 0o600)

    def test_an_unreadable_record_is_refused_by_name_before_anything_else(self):
        C.record_path(self.ws).write_text("{not json")
        self.assertEqual(self.refused(W), "record_unreadable")
        with mock.patch.object(C, "mcp_seat_server", side_effect=AssertionError("read after the record")):
            with self.assertRaises(C.NoWorkerCredential) as cm:
                C.worker_mcp_credential(W, workspace=self.ws, environ={}, allow_core=True)
        self.assertEqual(cm.exception.reason, "record_unreadable")

    def test_the_argv_names_the_cli_in_the_repo_with_the_seats_interpreter(self):
        argv = C.mcp_worker_credential_argv(W, Path("/repo"), "/py/bin/python3", self.ws)
        self.assertEqual(argv, ["/py/bin/python3", "/repo/scripts/connections.py", "--workspace", str(self.ws),
                                "worker-mcp-credential", "--worker", W])
        self.assertEqual(C.mcp_worker_credential_argv(W, Path("/repo"), workspace=self.ws)[0], "python3")
        self.assertEqual(C.mcp_worker_credential_argv(W, Path("/repo"), workspace=self.ws, allow_core=True)[-1],
                         "--allow-core")
        self.assertEqual(C.MCP_WORKER_CREDENTIAL_ENV, "AG2_MCP_WORKER_CREDENTIAL")



BARE_CORE = {"worker": OTHER_W, "acts_as": "core", "reason": "no_identity"}


class ActingAsTheCore(Base):
    """#7216: a seat acting as the core gets the core's credential from the resolver, vault included, instead of
    relying on the lane env file the proxy reads, which an update can rewrite without the key its descriptor names.
    The core's bearer leaves the resolver only with the owner's word (the host's .env, never the caller's flag
    or environment) and only for the seat's own descriptor, this user's, minting at that core row's gateway."""

    def setUp(self):
        super().setUp()
        self.owner_on = True
        patcher = mock.patch.object(C, "pool_act_as_core_owner_set", side_effect=lambda *a, **k: self.owner_on)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.desc = C.mcp_descriptor_path(self.ws)
        self.desc.write_text(json.dumps({"version": 1, "relay": ALPHA, "mint_url": ALPHA + "/mcp/token"}))
        self.desc.chmod(0o600)

    def core(self, **kw):
        return C.worker_mcp_credential(OTHER_W, workspace=self.ws, environ=kw.pop("environ", {}), allow_core=True, **kw)

    def no_secret(self, why, **kw):
        got = self.core(**kw)
        self.assertEqual(got, BARE_CORE, why)
        self.assertNotIn(CORE_SECRET, json.dumps(got), why)

    def test_the_cores_token_only_in_the_vault_still_reaches_the_seat(self):
        # Nothing in the environment or the channel env file: the vault alone holds the core's token.
        self.assertFalse(any((self.root / "config" / "channels").iterdir()))
        cred = self.core()
        self.assertEqual((cred["acts_as"], cred["reason"]), ("core", "no_identity"))
        self.assertEqual((cred["lane"], cred["server"], cred["agent_id"]), ("alpha", "alpha-fixture.net", CORE_AGENT))
        self.assertEqual((cred["relay"], cred["bearer"]), (ALPHA, CORE_SECRET))

    def test_a_bare_secret_keeps_the_core_rows_gateway_as_its_relay(self):
        VAULT[C.token_ref_for("alpha")] = CORE_SECRET
        self.assertEqual((self.core()["relay"], self.core()["bearer"]), (ALPHA, CORE_SECRET))

    def test_no_core_token_is_the_bare_answer_never_a_refusal(self):
        del VAULT[C.token_ref_for("alpha")]
        self.assertEqual(self.core(), BARE_CORE)
        VAULT[C.token_ref_for("alpha")] = "https://chat.beta-fixture.net/relay|" + CORE_SECRET
        self.no_secret("a token for another gateway is no token for the core's row")

    # --- the owner's word -------------------------------------------------------------------------------

    def test_core_fallback_disabled_returns_no_core_secret_whatever_the_caller_says(self):
        self.owner_on = False
        self.no_secret("the owner has not turned the fallback on")
        self.no_secret("the caller's environment is not the owner's word",
                       environ={C.POOL_ACT_AS_CORE_KEY: "1", C.WORKER_ACT_AS_CORE_ENV: "1"})

    def test_the_owners_word_is_the_host_env_file_alone(self):
        self.owner_on = None    # unused below: the real reader runs against a fixture checkout
        repo = self.root / "repo"
        repo.mkdir()
        mock.patch.stopall()
        try:
            read = lambda: C.pool_act_as_core_owner_set(repo)  # noqa: E731
            with mock.patch.dict("os.environ", {C.POOL_ACT_AS_CORE_KEY: "1", C.WORKER_ACT_AS_CORE_ENV: "1"}):
                self.assertFalse(read(), "no .env: off, whatever the caller's environment says")
                for value, on in (("1", True), ("on", True), ("0", False), ("", False), ("maybe", False)):
                    with self.subTest(value=value):
                        (repo / ".env").write_text(f"OTHER=1\n{C.POOL_ACT_AS_CORE_KEY}={value}\n")
                        self.assertEqual(read(), on)
        finally:
            mock.patch.dict("os.environ", {"CLAUDE_CONFIG_DIR": str(self.root / "config")}).start()

    # --- the trusted proxy handoff ----------------------------------------------------------------------

    def test_an_untrusted_caller_with_no_seat_descriptor_gets_no_core_secret(self):
        self.desc.unlink()
        self.no_secret("no descriptor of the seat's: nothing tells whose proxy is asking")
        self.no_secret("a descriptor that cannot be read", environ={C.MCP_DESCRIPTOR_ENV: str(self.root / "gone.json")})

    def test_a_descriptor_another_user_may_write_or_a_link_gets_no_core_secret(self):
        self.desc.chmod(0o666)
        self.no_secret("a descriptor anyone may write is no proof of the seat's proxy")
        self.desc.chmod(0o600)
        link = self.root / "link.json"
        link.symlink_to(self.desc)
        self.no_secret("a descriptor reached through a link", environ={C.MCP_DESCRIPTOR_ENV: str(link)})
        self.desc.write_text(json.dumps({"relay": ALPHA}))
        self.no_secret("not a descriptor the proxy would read (no version 1)")

    def test_a_descriptor_minting_at_another_gateway_gets_no_core_secret(self):
        beta = "https://chat.beta-fixture.net/relay"
        self.desc.write_text(json.dumps({"version": 1, "agent_id": CORE_AGENT, "relay": beta}))
        self.no_secret("the core's bearer goes only to a proxy minting at the core row's own gateway")
        self.desc.write_text(json.dumps({"version": 1, "agent_id": CORE_AGENT, "relay": "https://chat.alpha-fixture.net:8443/relay"}))
        self.no_secret("another port on the same host is another gateway")
        self.desc.write_text(json.dumps({"version": 1, "agent_id": CORE_AGENT, "mint_url": ALPHA + "/mcp/token"}))
        self.assertEqual(self.core()["bearer"], CORE_SECRET, "no relay recorded: its mint endpoint decides")

    def test_a_workspace_of_another_user_gets_no_core_secret(self):
        with mock.patch.object(C.os, "geteuid", return_value=os.geteuid() + 1):
            self.no_secret("another user's workspace")

    def test_the_secret_is_never_read_before_the_checks_pass(self):
        self.owner_on = False
        with mock.patch.object(C, "connection_credential", side_effect=AssertionError("token read")):
            self.no_secret("owner off: the vault is not read")
        self.owner_on = True
        self.desc.unlink()
        with mock.patch.object(C, "connection_credential", side_effect=AssertionError("token read")):
            self.no_secret("no descriptor: the vault is not read")

    # --- which core row ---------------------------------------------------------------------------------

    def test_the_core_row_on_the_seats_server_is_the_one_answered(self):
        beta = "https://chat.beta-fixture.net/relay"
        self.record(rows() + [row("beta-fixture.net", "beta", beta, "@core:beta-fixture.net")])
        VAULT[C.token_ref_for("beta")] = beta + "|beta-secret"
        self.assertEqual(self.core()["lane"], "alpha", "no server named: the descriptor's")
        self.desc.write_text(json.dumps({"version": 1, "agent_id": "@core:beta-fixture.net", "relay": beta}))
        got = self.core(server="beta-fixture.net")
        self.assertEqual((got["lane"], got["relay"], got["bearer"]), ("beta", beta, "beta-secret"))
        self.no_secret("no core row on the seat's server: never another server's token", server="gamma-fixture.net")

    def test_a_disabled_core_row_or_a_workers_row_is_never_answered(self):
        self.record([row("alpha-fixture.net", "alpha", ALPHA, CORE_AGENT, primary=True, disabled=True),
                     row("alpha-fixture.net", OWN, ALPHA, OWN_AGENT, worker=W)])
        self.assertEqual(self.core(), BARE_CORE)
        self.assertNotIn(OWN_SECRET, json.dumps(self.core()))

    def test_the_seats_descriptor_names_the_server(self):
        beta = "https://chat.beta-fixture.net/relay"
        self.record(rows() + [row("beta-fixture.net", "beta", beta, "@core:beta-fixture.net")])
        VAULT[C.token_ref_for("beta")] = beta + "|beta-secret"
        desc = self.root / "desc.json"
        desc.write_text(json.dumps({"version": 1, "agent_id": "@core:beta-fixture.net", "relay": beta}))
        self.assertEqual(self.core(environ={C.MCP_DESCRIPTOR_ENV: str(desc)})["lane"], "beta")


class TheCli(Base):
    """The subprocess the proxy runs: stdout carries the one JSON line, stderr the refusal, never a secret."""

    # The CLI's own argv parsing and printing, with the vault skill's module replaced before it loads.
    RUNNER = ("import json, os, runpy, sys, types\n"
              "m = types.ModuleType('vault_intercept')\n"
              "m.get_vault_key = lambda var: json.loads(os.environ['FAKE_VAULT'])[var]\n"
              "sys.modules['vault_intercept'] = m\n"
              "sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(sys.argv[1])), 'src'))\n"
              "import connections\n"
              "connections.pool_act_as_core_owner_set = lambda *a, **k: os.environ.get('FAKE_OWNER_ON') == '1'\n"
              "sys.argv = [sys.argv[1]] + sys.argv[2:]\n"
              "runpy.run_path(sys.argv[0], run_name='__main__')\n")

    def run_cli(self, *args, vault=None, environ=None):
        env = {**os.environ, "FAKE_VAULT": json.dumps(vault if vault is not None else VAULT),
               "CLAUDE_CONFIG_DIR": str(self.root / "config")}
        env.pop(C.SESSION_WORKER_ENV, None)
        env.update(environ or {})
        return subprocess.run([sys.executable, "-c", self.RUNNER, str(ROOT / "scripts" / "connections.py"), *args],
                              env=env, capture_output=True, text=True, timeout=60)

    def cli(self, *args, vault=None, environ=None):
        return self.run_cli("--workspace", str(self.ws), "worker-mcp-credential", *args, vault=vault, environ=environ)

    def test_the_cli_prints_the_credential_once_to_stdout(self):
        r = self.cli("--worker", W)
        self.assertEqual((r.returncode, r.stderr), (0, ""), r.stderr)
        lines = r.stdout.strip().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["bearer"], OWN_SECRET)
        self.assertEqual(json.loads(lines[0])["worker"], W)

    def test_the_seat_variable_names_the_worker_when_no_flag_does(self):
        r = self.cli(environ={C.SESSION_WORKER_ENV: W})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["lane"], OWN)

    def test_a_worker_with_no_identity_is_refused_with_nothing_on_stdout(self):
        r = self.cli("--worker", OTHER_W)
        self.assertEqual((r.returncode, r.stdout), (1, ""))
        self.assertIn("refused, no_identity", r.stderr)
        self.assertIn("gets no s-space MCP session", r.stderr)
        self.assertNotIn(CORE_SECRET, r.stderr)

    def test_the_verb_in_process_passes_the_opt_in_through(self):
        import contextlib
        import importlib.util
        import io
        spec = importlib.util.spec_from_file_location("connections_cli", ROOT / "scripts" / "connections.py")
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        for extra, rc in (([], 1), (["--allow-core"], 0)):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                got = cli.main(["--workspace", str(self.ws), "worker-mcp-credential", "--worker", OTHER_W, *extra])
            self.assertEqual(got, rc, err.getvalue())
            self.assertEqual(bool(out.getvalue()), rc == 0)

    def test_with_the_owners_word_a_worker_with_no_identity_gets_the_cores_credential_on_stdout_only(self):
        desc = C.mcp_descriptor_path(self.ws)
        desc.write_text(json.dumps({"version": 1, "relay": ALPHA}))
        desc.chmod(0o600)
        r = self.cli("--worker", OTHER_W, "--allow-core", environ={"FAKE_OWNER_ON": "1"})
        self.assertEqual((r.returncode, r.stderr), (0, ""), r.stderr)
        self.assertEqual(json.loads(r.stdout), {"worker": OTHER_W, "acts_as": "core", "reason": "no_identity",
                                                "lane": "alpha", "server": "alpha-fixture.net",
                                                "agent_id": CORE_AGENT, "relay": ALPHA, "bearer": CORE_SECRET})
        self.assertEqual(len(r.stdout.strip().splitlines()), 1)
        r = self.cli("--worker", OTHER_W, "--allow-core", vault={}, environ={"FAKE_OWNER_ON": "1"})
        self.assertEqual((r.returncode, r.stderr), (0, ""), r.stderr)
        self.assertEqual(json.loads(r.stdout), BARE_CORE,
                         "no core token: the bare answer, and the proxy reads the lane env as before")

    def test_the_callers_flag_and_environment_alone_print_no_core_secret(self):
        desc = C.mcp_descriptor_path(self.ws)
        desc.write_text(json.dumps({"version": 1, "relay": ALPHA}))
        desc.chmod(0o600)
        r = self.cli("--worker", OTHER_W, "--allow-core",
                     environ={C.POOL_ACT_AS_CORE_KEY: "1", C.WORKER_ACT_AS_CORE_ENV: "1"})
        self.assertEqual((r.returncode, r.stderr), (0, ""), r.stderr)
        self.assertEqual(json.loads(r.stdout), BARE_CORE)
        self.assertNotIn(CORE_SECRET, r.stdout + r.stderr)

    def test_an_untrusted_caller_with_the_owners_word_but_no_seat_descriptor_prints_no_core_secret(self):
        r = self.cli("--worker", OTHER_W, "--allow-core", environ={"FAKE_OWNER_ON": "1"})
        self.assertEqual((r.returncode, r.stderr), (0, ""), r.stderr)
        self.assertEqual(json.loads(r.stdout), BARE_CORE)
        self.assertNotIn(CORE_SECRET, r.stdout + r.stderr)

    def test_a_refusal_is_exit_1_with_the_reason_and_no_secret_anywhere(self):
        r = self.cli()
        self.assertEqual((r.returncode, r.stdout), (1, ""))
        self.assertIn("refused, no_worker", r.stderr)
        self.assertNotIn(OWN_SECRET, r.stderr)
        r = self.cli("--worker", W, vault={C.token_ref_for("alpha"): ALPHA + "|" + CORE_SECRET})
        self.assertEqual((r.returncode, r.stdout), (1, ""))
        self.assertIn("refused, no_token", r.stderr)
        self.assertNotIn(CORE_SECRET, r.stderr + r.stdout, "the core's token is never the answer")

    def test_the_argv_command_prints_json_and_reads_no_vault(self):
        r = self.run_cli("--workspace", str(self.ws), "worker-mcp-credential-argv", "--worker", W, "--repo", str(ROOT),
                         "--python", "/py", vault={})
        self.assertEqual((r.returncode, r.stderr), (0, ""), r.stderr)
        self.assertEqual(json.loads(r.stdout), ["/py", str(ROOT / "scripts" / "connections.py"), "--workspace", str(self.ws),
                                                "worker-mcp-credential", "--worker", W])
        # The argv it names runs with a scrubbed environment and still finds this workspace and vault.
        argv = json.loads(r.stdout)
        r = subprocess.run([sys.executable, "-c", self.RUNNER, *argv[1:]], capture_output=True, text=True, timeout=60,
                           env={"HOME": os.environ.get("HOME", "/"), "PATH": os.environ.get("PATH", ""), "FAKE_VAULT": json.dumps(VAULT)})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["bearer"], OWN_SECRET)


class TheLaunchers(Base):
    """Both worker launchers compose the resolver argv through one helper; the pool's switch alone adds the opt-in,
    and the composed argv still starts the seat (a refusal is the resolver's, at connect)."""

    HELPER = ROOT / "skills" / "worker-pool" / "scripts" / "worker-mcp-credential.sh"
    RUNNER, run_cli = TheCli.RUNNER, TheCli.run_cli

    def compose(self, **env):
        script = f'. "{self.HELPER}"; worker_mcp_credential "{ROOT}" "{sys.executable}" "{OTHER_W}" "{self.ws}"'
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                           env=hermetic_env(**env))
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_by_default_the_argv_carries_no_opt_in_and_the_worker_is_refused(self):
        argv = self.compose()
        self.assertNotIn("--allow-core", argv)
        self.assertEqual(argv[-2:], ["--worker", OTHER_W])
        r = self.run_cli(*argv[2:])
        self.assertEqual((r.returncode, r.stdout), (1, ""))
        self.assertIn("refused, no_identity", r.stderr)

    def test_the_pools_switch_is_the_only_way_to_the_cores_agent(self):
        for value, opted in (("0", False), ("", False), ("1", True), ("on", True)):
            with self.subTest(value=value):
                self.assertEqual("--allow-core" in self.compose(WORKER_POOL_ACT_AS_CORE=value), opted)
        r = self.run_cli(*self.compose(WORKER_POOL_ACT_AS_CORE="1")[2:])
        self.assertEqual(json.loads(r.stdout)["acts_as"], "core")

    def test_the_launchers_and_health_check_read_the_switch_by_one_parser(self):
        """Same input, same answer: the seat's room clients, its proxy, and health-check's rollout row."""
        script = f'. "{self.HELPER}"; printf "[%s]" "$(worker_act_as_core "{ROOT}" "{sys.executable}")"'
        for value in ("0", "", "off", "no", "false", "1", "on", " on ", "yes", "true", "TRUE", " On ", "Yes", "ON"):
            with self.subTest(value=value):
                probe = C.pool_act_as_core_configured({C.POOL_ACT_AS_CORE_KEY: value})
                r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                                   env=hermetic_env(WORKER_POOL_ACT_AS_CORE=value))
                self.assertEqual((r.returncode, r.stdout), (0, "[1]" if probe else "[]"), r.stderr)
                self.assertEqual("--allow-core" in self.compose(WORKER_POOL_ACT_AS_CORE=value), probe)
                seat = {C.SESSION_WORKER_ENV: OTHER_W, C.WORKER_ACT_AS_CORE_ENV: "1" if r.stdout == "[1]" else ""}
                self.assertEqual(probe, value.strip() in ("1", "true", "yes", "on"), "the shipped accepted set, case included")
                self.assertEqual(C.worker_identity_gap(OTHER_W, self.ws, probe) == "",
                                 C.worker_acts_as_core(OTHER_W, self.ws, seat) if probe else False)
        self.assertNotIn("case ", (self.HELPER).read_text().split("worker_act_as_core() {")[1].split("}")[0],
                         "the launchers parse the switch through connections, not a shell matcher of their own")

    def test_every_tier_reads_the_same_in_the_launchers_and_the_probe(self):
        """CLI > env > host .env > the worker-pool manifest, as the launchers always read it."""
        import skill_roots
        repo = self.root / "tier-repo"
        (repo / "skills" / "worker-pool").mkdir(parents=True)
        (repo / "src").symlink_to(ROOT / "src")
        manifest = repo / "skills" / "worker-pool" / "manifest.json"
        script = f'. "{self.HELPER}"; printf "[%s]" "$(worker_act_as_core "{repo}" "{sys.executable}")"'
        for in_manifest, env, on in (("1", None, True), ("on", None, True), ("1", "0", False), ("0", "1", True),
                                     ("1", "", True), ("TRUE", None, False), ("0", None, False), (None, None, False)):
            with self.subTest(manifest=in_manifest, env=env):
                manifest.write_text(json.dumps({"config": {} if in_manifest is None else {C.POOL_ACT_AS_CORE_KEY: in_manifest}}))
                environ = {} if env is None else {C.POOL_ACT_AS_CORE_KEY: env}
                r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                                   env=hermetic_env(**environ))
                self.assertEqual((r.returncode, r.stdout), (0, "[1]" if on else "[]"), r.stderr)
                self.assertEqual(C.pool_act_as_core_configured(environ, manifest), on)
                with mock.patch.object(skill_roots, "skill_roots", lambda workspace=None: [repo / "skills"]):
                    self.assertEqual(C.pool_act_as_core_configured(environ), on, "the probe finds the same manifest")
        self.assertEqual(C._declared_config(C.POOL_ACT_AS_CORE_KEY, None),
                         json.loads((ROOT / "skills" / "worker-pool" / "manifest.json").read_text())["config"])

    def test_two_declaring_manifests_are_ambiguous_and_never_one_of_them(self):
        import skill_roots
        for name, value in (("worker-pool", "0"), ("other", "1")):
            (self.root / "skills" / name).mkdir(parents=True)
            (self.root / "skills" / name / "manifest.json").write_text(
                json.dumps({"config": {C.POOL_ACT_AS_CORE_KEY: value}}))
        with mock.patch.object(skill_roots, "skill_roots", lambda workspace=None: [self.root / "skills"]):
            with self.assertRaises(C.AmbiguousSetting) as caught:
                C.pool_act_as_core_configured({})
        self.assertIn("other, worker-pool", str(caught.exception))
        self.assertTrue(C.pool_act_as_core_configured({}, self.root / "skills" / "other" / "manifest.json"),
                        "a named manifest is never ambiguous")

    def test_a_fifo_or_an_oversized_manifest_is_read_bounded_and_declares_nothing(self):
        import skill_roots
        fifo_dir, big_dir = self.root / "skills" / "a-fifo", self.root / "skills" / "b-big"
        fifo_dir.mkdir(parents=True)
        big_dir.mkdir()
        os.mkfifo(fifo_dir / "manifest.json")
        cfg = json.dumps({"config": {C.POOL_ACT_AS_CORE_KEY: "1"}})
        (big_dir / "manifest.json").write_text(cfg[:-1] + " " * skill_roots.MANIFEST_MAX_BYTES + "}")
        done: list = []
        worker = threading.Thread(target=lambda: done.append((
            C.pool_act_as_core_configured({}, fifo_dir / "manifest.json"),
            C.pool_act_as_core_configured({}, big_dir / "manifest.json"),
            C.pool_act_as_core_configured({}))), daemon=True)
        with mock.patch.object(skill_roots, "skill_roots", lambda workspace=None: [self.root / "skills"]):
            worker.start()
            worker.join(10)
        self.assertEqual(done, [(False, False, False)], "a read that waits or reads on would hang or count here")

    def test_the_switch_is_declared_off_in_the_manifest(self):
        cfg = json.loads((ROOT / "skills" / "worker-pool" / "manifest.json").read_text())["config"]
        self.assertEqual(cfg["WORKER_POOL_ACT_AS_CORE"], "0")

    def test_both_worker_launchers_compose_through_the_one_helper_and_the_cores_does_not(self):
        scripts = ROOT / "skills" / "worker-pool" / "scripts"
        for name in ("launch-worker-session.sh", "launch-codex-worker-session.sh"):
            text = (scripts / name).read_text()
            self.assertIn('. "$REPO/skills/worker-pool/scripts/worker-mcp-credential.sh"', text, name)
            self.assertIn("worker_mcp_credential ", text, name)
            self.assertNotIn("--allow-core", text, name)
        core = [p for p in (ROOT / "src" / "agent").rglob("*") if p.is_file() and p.suffix in (".sh", ".py", ".ts")]
        self.assertTrue(core)
        for p in core:
            self.assertNotIn(C.MCP_WORKER_CREDENTIAL_ENV, p.read_text(errors="ignore"), p)


if __name__ == "__main__":
    unittest.main(verbosity=1)
