#!/usr/bin/env python3
"""src/agent_display_name.py: every self-introduction names the agent by its s.space display name.

A test agent whose display name differs from its internal persona (Stand) name must introduce
itself by the display name on every greeting path; with no display name the documented fallback
order applies (connection record, configured name, then none); a name is never made from the mxid."""
from __future__ import annotations

import contextlib
import http.server
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ, isolated_child_env

isolate_os_environ()
REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
import agent_display_name as adn  # noqa: E402

MXID = "@blue-fox.agent:example.invalid"
DISPLAY = "Display Name X"
PERSONA = "Persona Codename"


def _load_getting_started():
    spec = importlib.util.spec_from_file_location(
        "getting_started_adn", REPO / "skills" / "tutorial" / "scripts" / "getting_started.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def profile(name):
    """A homeserver whose profile endpoint answers `name` (None: unreachable)."""
    def fetch(url):
        if url.endswith("/.well-known/matrix/client") or name is None:
            raise OSError("offline")
        return json.dumps({"displayname": name}).encode()
    return fetch


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="adn-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.workspace = self.tmp / "workspace"
        (self.workspace / "state").mkdir(parents=True)
        # The persona the bug leaked: present, and never the answer.
        (self.workspace / "stand-identity.json").write_text(json.dumps({"name": PERSONA}))
        self.env = {"HOME": str(self.tmp), "CLAUDE_CONFIG_DIR": str(self.tmp / "claude"),
                    "SUTANDO_WORKSPACE": str(self.workspace), "PATH": os.environ.get("PATH", "")}
        patch = mock.patch.dict(os.environ, self.env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)

    def rows(self, *rows):
        return mock.patch("connections.read_rows", return_value=list(rows))


class ResolveTest(Fixture):
    def test_the_live_display_name_wins_over_every_other_name(self):
        row = {"agent_mxid": MXID, "agent_display_name": "Older Name"}
        with self.rows(row), mock.patch.dict(os.environ, {"SUTANDO_DISPLAY_NAME": PERSONA}):
            self.assertEqual(adn.resolve(MXID, fetch=profile(DISPLAY)), (DISPLAY, "profile"))

    def test_offline_the_connection_record_names_this_agent_only(self):
        other = {"agent_mxid": "@other.agent:example.invalid", "agent_display_name": "Someone Else"}
        mine = {"agent_mxid": MXID, "agent_display_name": f"  {DISPLAY} "}
        with self.rows(other, mine):
            self.assertEqual(adn.resolve(MXID, fetch=profile(None)), (DISPLAY, "connection"))
        with self.rows(other):
            self.assertNotEqual(adn.resolve(MXID, fetch=profile(None))[0], "Someone Else")

    def test_then_a_configured_name_in_the_documented_order(self):
        with self.rows(), mock.patch.dict(os.environ, {"AGENT_DISPLAY_NAME": "Second",
                                                       "SUTANDO_DISPLAY_NAME": "First"}):
            self.assertEqual(adn.resolve(MXID, fetch=profile(None)), ("First", "configured"))
        with self.rows(), mock.patch.dict(os.environ, {"AGENT_DISPLAY_NAME": "Second"}):
            self.assertEqual(adn.resolve(MXID, fetch=profile(None)), ("Second", "configured"))

    def test_then_no_name_never_one_made_from_the_mxid_or_the_persona(self):
        with self.rows():
            self.assertEqual(adn.resolve(MXID, fetch=profile(None)), ("", "none"))
            self.assertEqual(adn.resolve(MXID, fetch=profile("   ")), ("", "none"))
            self.assertEqual(adn.resolve("", fetch=profile(None)), ("", "none"))
            self.assertEqual(adn.resolve("not-an-mxid", fetch=profile(DISPLAY)), ("", "none"))
        self.assertFalse(hasattr(adn, "localpart_name"))

    def test_a_name_that_is_only_the_id_or_its_localpart_is_no_name(self):
        local = MXID[1:].split(":")[0]
        with self.rows():
            for echoed in (MXID, MXID[1:], local, local.upper(), local.removesuffix(".agent")):
                self.assertEqual(adn.resolve(MXID, fetch=profile(echoed)), ("", "none"), echoed)
            self.assertEqual(adn.resolve(MXID, fetch=profile(DISPLAY)), (DISPLAY, "profile"))
        with self.rows(), mock.patch.dict(os.environ, {"SUTANDO_DISPLAY_NAME": "blue-fox"}):
            self.assertEqual(adn.resolve("", fetch=profile(None)), ("blue-fox", "configured"))
            self.assertEqual(adn.resolve("not-an-mxid", fetch=profile(None)), ("blue-fox", "configured"))
        long_mxid = "@" + "a-very-long-agent-handle-" * 4 + "x.agent:example.invalid"
        with self.rows():
            for echoed in (long_mxid, long_mxid[1:], long_mxid[1:].split(":")[0]):
                self.assertEqual(adn.resolve(long_mxid, fetch=profile(echoed)), ("", "none"), echoed)

    def test_the_cli_prints_no_name_and_says_not_to_state_one(self):
        out, err = io.StringIO(), io.StringIO()
        with self.rows(), mock.patch.object(adn, "profile_name", return_value=""), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(adn._main(["--agent-mxid", "@sky-lark-vm-stand.agent:example.invalid"]), 0)
        self.assertEqual(out.getvalue(), "\n")
        self.assertNotIn("Sky Lark", out.getvalue() + err.getvalue())
        self.assertIn("Do not state a name", err.getvalue())

    def test_an_unreadable_connection_record_falls_through(self):
        with mock.patch("connections.read_rows", side_effect=RuntimeError("boom")):
            self.assertEqual(adn.resolve(MXID, fetch=profile(None))[1], "none")


class EntryTest(Fixture):
    """resolve() with no mxid finds this agent's own, and the CLI routes --room / --agent-mxid."""

    def main(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(adn, "profile_name", return_value=""):
            self.assertEqual(adn._main(list(argv)), 0)
        return out.getvalue()

    def test_offline_never_asks_the_homeserver_and_keeps_the_order(self):
        def no_network(url):
            raise AssertionError(f"offline fetched {url}")
        with self.rows({"agent_mxid": MXID, "agent_display_name": DISPLAY}):
            self.assertEqual(adn.resolve(MXID, fetch=no_network, offline=True), (DISPLAY, "connection"))
        with self.rows(), mock.patch.object(adn, "profile_name", side_effect=AssertionError("fetched")):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                adn._main(["--agent-mxid", MXID, "--offline", "--json"])
            self.assertEqual(json.loads(out.getvalue())["source"], "none")

    def test_the_mxid_comes_from_the_connection_record_when_no_env_names_it(self):
        with mock.patch("connections.primary_row", return_value={"agent_mxid": MXID}), \
                mock.patch("connections.worker_home_identity", return_value=None) as own:
            self.assertEqual(adn.agent_mxid(), MXID)
            with mock.patch.dict(os.environ, {"AGENT_MXID": "@named.agent:example.invalid"}):
                self.assertEqual(adn.agent_mxid(), "@named.agent:example.invalid")
            with mock.patch.dict(os.environ, {"SUTANDO_WORKER_ID": "a" * 32}):
                self.assertEqual(adn.agent_mxid(), "")
                own.return_value = {"agent_mxid": "@worker.agent:example.invalid"}
                self.assertEqual(adn.agent_mxid(), "@worker.agent:example.invalid")

    def test_no_record_and_no_env_is_no_mxid(self):
        self.assertEqual(adn.agent_mxid(), "")

    def test_resolve_reads_the_agent_mxid_and_survives_none(self):
        with self.rows(), mock.patch.dict(os.environ, {"AGENT_MXID": MXID}):
            self.assertEqual(adn.resolve(fetch=profile(DISPLAY)), (DISPLAY, "profile"))
        with self.rows(), mock.patch.object(adn, "agent_mxid", side_effect=RuntimeError("no identity")):
            self.assertEqual(adn.resolve(fetch=profile(DISPLAY)), ("", "none"))

    def test_cli_uses_the_room_agent_then_the_given_mxid_then_its_own(self):
        with self.rows({"agent_mxid": MXID, "agent_display_name": DISPLAY}):
            with mock.patch("channel_credentials.room_agent_mxid", return_value=MXID):
                got = json.loads(self.main("--room", "!r:example.invalid", "--json"))
            self.assertEqual(got, {"name": DISPLAY, "source": "connection", "agent_mxid": MXID})
            self.assertEqual(self.main("--agent-mxid", MXID).strip(), DISPLAY)
            with mock.patch("channel_credentials.room_agent_mxid", return_value=None), \
                    mock.patch.object(adn, "agent_mxid", return_value=MXID):
                self.assertEqual(self.main("--room", "!r:example.invalid").strip(), DISPLAY)
            with mock.patch.object(adn, "agent_mxid", side_effect=RuntimeError("no identity")):
                self.assertEqual(json.loads(self.main("--json"))["name"], "")


class OtherServerRoomTest(Fixture):
    """A room no connection names an identity for never borrows the primary agent's name."""

    def greet(self, **room_agent):
        primary = {"agent_mxid": MXID, "agent_display_name": DISPLAY}
        out = io.StringIO()
        with self.rows(primary), mock.patch.object(adn, "profile_name", return_value=""), \
                mock.patch.object(adn, "agent_mxid", return_value=MXID), \
                mock.patch("channel_credentials.room_agent_mxid", **room_agent), \
                contextlib.redirect_stdout(out):
            self.assertEqual(adn._main(["--room", "!r:other.invalid", "--json"]), 0)
        return json.loads(out.getvalue())

    def test_a_room_whose_connection_names_no_identity(self):
        self.assertEqual(self.greet(return_value=""),
                         {"name": "", "source": "none", "agent_mxid": ""})

    def test_a_room_no_connection_serves(self):
        import connections
        got = self.greet(side_effect=connections.NoConnectionForRoom("no row for other.invalid"))
        self.assertEqual(got, {"name": "", "source": "none", "agent_mxid": ""})

    def test_a_failing_tier_never_fails_the_resolver(self):
        with self.rows(), mock.patch.object(adn, "configured_name", side_effect=ImportError("gone")):
            self.assertEqual(adn.resolve(MXID, fetch=profile(None)), ("", "none"))


class GreetingPathsTest(Fixture):
    """Each introduction path takes the name from the one resolver."""

    def test_local_tutorial_preview_name_is_the_display_name(self):
        gs = _load_getting_started()
        with self.rows():
            self.assertEqual(gs.resolve_name("auto", MXID, profile(DISPLAY)), DISPLAY)
            self.assertNotEqual(gs.resolve_name("auto", MXID, profile(None)), PERSONA)

    def test_cli_prints_the_name_an_agent_greets_with(self):
        env = isolated_child_env(**{**self.env, "AGENT_MXID": "@bad", "SUTANDO_DISPLAY_NAME": DISPLAY})
        out = subprocess.run([sys.executable, str(REPO / "src" / "agent_display_name.py"), "--json"],
                             capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        got = json.loads(out.stdout)
        self.assertEqual((got["name"], got["source"]), (DISPLAY, "configured"))
        plain = subprocess.run([sys.executable, str(REPO / "src" / "agent_display_name.py")],
                               capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(plain.stdout.strip(), DISPLAY)

    def test_every_greeting_instruction_names_the_resolver(self):
        for rel in ("CLAUDE.md", "AGENTS.md", "skills/room-onboard/SKILL.md"):
            text = (REPO / rel).read_text(encoding="utf-8")
            self.assertIn("agent_display_name.py", text, rel)
        onboard = (REPO / "skills/room-onboard/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("python3 src/agent_display_name.py --room <channel_id>", onboard)


RELAY_SECRET = "relay-secret-fake"
ACCESS = "mcp-access-fake"
BRIDGE_DISCOVERY_S = 0.5  # on the fake clock of AuthenticatedNameTest.stale_row


class _Server(http.server.ThreadingHTTPServer):
    """A homeserver that refuses anonymous profile reads, as production does, and its relay: MCP discovery and the
    access-token mint for the agent's relay secret, and ag2.whoami for the minted token only."""
    daemon_threads = True

    def __init__(self, actor_id=MXID):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.actor_id, self.seen, self.mcp_delay = actor_id, [], 0.0
        self.mcp_status, self.mcp_result = 200, None  # None: ag2.whoami's answer as a text content item
        self.base = f"http://127.0.0.1:{self.server_address[1]}"

    def handle_error(self, request, client_address):
        pass  # a client that gave up on a delayed answer


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _answer(self, status, body):
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _route(self, method):
        srv, auth = self.server, self.headers.get("Authorization", "")
        if method == "POST":
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
        srv.seen.append((method, self.path, auth))
        path = self.path.split("?")[0]
        if path.startswith("/_matrix/client/v3/profile/"):
            return self._answer(401, {"errcode": "M_MISSING_TOKEN"})
        if path == "/v1/mcp/discovery" and method == "GET" and auth == f"Bearer {RELAY_SECRET}":
            return self._answer(200, {"mint_url": srv.base + "/api/v1/mcp/agent-access-tokens",
                                      "mcp_url": srv.base + "/mcp"})
        if path == "/api/v1/mcp/agent-access-tokens" and method == "POST" and auth == f"Bearer {RELAY_SECRET}":
            return self._answer(200, {"access_token": ACCESS, "expires_in": 900})
        if path == "/mcp" and method == "POST" and auth == f"Bearer {ACCESS}":
            time.sleep(srv.mcp_delay)
            if srv.mcp_status != 200:
                return self._answer(srv.mcp_status, {"error": "refused"})
            answer = {"actor": {"id": srv.actor_id, "kind": "agent", "display_name": DISPLAY}}
            result = srv.mcp_result
            if result is None:
                result = {"content": [{"type": "text", "text": json.dumps(answer)}]}
            return self._answer(200, {"jsonrpc": "2.0", "id": 1, "result": result})
        return self._answer(401 if path != "/.well-known/matrix/client" else 404, {"errcode": "M_UNKNOWN_TOKEN"})

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")


class AuthenticatedNameTest(Fixture):
    """A homeserver that refuses anonymous profile reads (production's require_auth_for_profile_requests) still
    gives the agent its display name: it is read as the agent itself, with the relay credential the desktop
    keeps in the AG2 Space channel env file. Never another agent's name, and never a secret in the output."""

    def serve(self, actor_id=MXID, secret=RELAY_SECRET):
        srv = _Server(actor_id)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        channel = self.tmp / "claude" / "channels" / "ag2space"
        channel.mkdir(parents=True)
        (channel / ".env").write_text(f"AGENT_MXID={MXID}\nAG2_REMOTE_TOKEN='{srv.base}|{secret}'\n")
        return srv

    def anonymous(self, srv):
        """The profile tier's own GET, sent to the fake homeserver as it would go to the agent's server."""
        get = adn.https_get  # bound now: a test may patch adn.https_get with this fetch

        def fetch(url):
            return get(url.replace("https://example.invalid", srv.base))
        return fetch

    def test_a_server_refusing_anonymous_profile_reads_still_names_the_agent(self):
        srv = self.serve()
        with self.rows():
            name, source = adn.resolve(fetch=self.anonymous(srv))
        self.assertEqual(name, DISPLAY)
        self.assertEqual(source, "whoami")
        self.assertNotIn(RELAY_SECRET, [a.removeprefix("Bearer ") for m, p, a in srv.seen if p == "/mcp"])
        self.assertFalse([p for m, p, a in srv.seen if a == f"Bearer {ACCESS}" and p != "/mcp"])

    def test_the_cli_prints_it_and_no_secret(self):
        srv = self.serve()
        out, err = io.StringIO(), io.StringIO()
        with self.rows(), mock.patch.object(adn, "https_get", self.anonymous(srv)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(adn._main(["--json"]), 0)
        self.assertEqual(json.loads(out.getvalue())["name"], DISPLAY)
        for secret in (RELAY_SECRET, ACCESS):
            self.assertNotIn(secret, out.getvalue() + err.getvalue())

    def test_the_connection_row_recorded_for_this_agent_supplies_its_credential(self):
        srv = self.serve(secret="the-channel-file-holds-another-token")
        # A ref no other tier reads, so only the row can supply it.
        row = {"agent_mxid": MXID, "instance": "s_dspace", "server": "example.invalid", "gateway_url": srv.base,
               "token_ref": "ROW_ONLY_TOKEN_FIXTURE"}
        with self.rows(row), mock.patch.dict(os.environ, {"ROW_ONLY_TOKEN_FIXTURE": f"{srv.base}|{RELAY_SECRET}"}):
            self.assertEqual(adn.resolve(MXID, fetch=self.anonymous(srv)), (DISPLAY, "whoami"))

    def test_a_file_backed_relay_credential_is_read_as_the_bridge_reads_it(self):
        srv = self.serve(secret="the-channel-file-holds-another-token")
        token_file = self.tmp / "token"
        token_file.write_text(f"{srv.base}|{RELAY_SECRET}\n")
        with self.rows(), mock.patch.dict(os.environ, {"REMOTE_TASK_TOKEN_FILE": str(token_file)}):
            self.assertEqual(adn.resolve(MXID, fetch=self.anonymous(srv)), (DISPLAY, "whoami"))

    def test_a_lane_launch_key_in_the_channel_file_is_this_agents_credential(self):
        srv = self.serve(secret="the-primary-token-is-another-agents")
        env_file = self.tmp / "claude" / "channels" / "ag2space" / ".env"
        env_file.write_text(env_file.read_text() + f"AG2_REMOTE_TOKEN_S_DSPACE='{srv.base}|{RELAY_SECRET}'\n")
        with self.rows():
            self.assertEqual(adn.resolve(MXID, fetch=self.anonymous(srv)), (DISPLAY, "whoami"))

    def test_the_bridge_credential_is_tried_before_unrelated_launch_keys(self):
        srv = self.serve()
        env_file = self.tmp / "claude" / "channels" / "ag2space" / ".env"
        env_file.write_text(env_file.read_text() + "".join(
            f"AG2_REMOTE_TOKEN_LANE{i}='{srv.base}|another-agents-secret-{i}'\n" for i in range(adn.MAX_TOKENS)))
        with self.rows():
            self.assertEqual(adn.resolve(MXID, fetch=self.anonymous(srv)), (DISPLAY, "whoami"))

    def test_a_process_handed_its_credential_reads_no_host_credential(self):
        srv = self.serve(secret="the-host-file-holds-another-token")
        row = {"agent_mxid": MXID, "instance": "s_dspace", "server": "example.invalid", "gateway_url": srv.base,
               "token_ref": "ROW_ONLY_TOKEN_FIXTURE"}
        handed = {"GATEWAY_CREDENTIALS_INJECTED": "1", "REMOTE_TASK_TOKEN": f"{srv.base}|{RELAY_SECRET}",
                  "ROW_ONLY_TOKEN_FIXTURE": f"{srv.base}|host-row-secret"}
        with self.rows(row), mock.patch.dict(os.environ, handed), \
                mock.patch("connections.connection_credential", side_effect=AssertionError("host read")) as read:
            self.assertEqual(list(adn.relay_tokens(MXID)), [f"{srv.base}|{RELAY_SECRET}"])
            self.assertEqual(adn.resolve(MXID, fetch=self.anonymous(srv)), (DISPLAY, "whoami"))
        read.assert_not_called()

    def test_slow_credentials_stop_at_the_tier_budget(self):
        clock, asked = [1000.0], []

        def whoami(step, answer_for):
            def ask(token, deadline):
                asked.append(token)
                clock[0] += step
                return {"actor": {"id": answer_for.get(token, ""), "display_name": DISPLAY}}
            return ask
        tokens = ["https://a.invalid|one", "https://b.invalid|two"]
        mine = {tokens[1]: MXID}
        with mock.patch.object(adn, "relay_tokens", side_effect=lambda *a, **k: iter(tokens)), \
                mock.patch.object(adn.time, "monotonic", lambda: clock[0]):
            self.assertEqual(adn.whoami_name(MXID, whoami(adn.WHOAMI_BUDGET - adn.MIN_TRY_S, mine)), "")
            self.assertEqual(asked, tokens[:1])
            asked.clear()
            self.assertEqual(adn.whoami_name(MXID, whoami(0.5, mine)), DISPLAY)
            self.assertEqual(asked, tokens)

    def test_a_seat_reads_its_own_token_file_and_no_host_credential(self):
        srv = self.serve(secret="the-host-file-holds-another-token")
        seat_env, token_file = self.tmp / "seat.env", self.tmp / "seat-token"
        seat_env.write_text(f"AGENT_MXID={MXID}\n")
        row = {"agent_mxid": MXID, "instance": "s_dspace", "server": "example.invalid", "gateway_url": srv.base,
               "token_ref": "ROW_ONLY_TOKEN_FIXTURE"}
        seat = {"REMOTE_TASK_SEAT": "1", "AG2_DEVICE_ENV": str(seat_env), "REMOTE_TASK_TOKEN_FILE": str(token_file),
                "ROW_ONLY_TOKEN_FIXTURE": f"{srv.base}|host-row-secret",
                "AG2_REMOTE_TOKEN_S_DSPACE": f"{srv.base}|host-lane-secret"}
        with self.rows(row), mock.patch.dict(os.environ, seat), \
                mock.patch("connections.connection_credential", side_effect=AssertionError("host read")) as read:
            self.assertEqual(list(adn.relay_tokens(MXID)), [])  # its token file is not written yet
            token_file.write_text(f"{srv.base}|{RELAY_SECRET}\n")
            self.assertEqual(list(adn.relay_tokens(MXID)), [f"{srv.base}|{RELAY_SECRET}"])
            self.assertEqual(adn.resolve(MXID, fetch=self.anonymous(srv)), (DISPLAY, "whoami"))
        read.assert_not_called()

    def test_slow_credential_reads_count_against_the_budget(self):
        clock, reads, asked = [1000.0], [], []
        rows = [{"agent_mxid": MXID if i == 0 else "", "server": "example.invalid", "token_ref": f"REF{i}"}
                for i in range(4)]

        def read(row, env):
            reads.append((row["token_ref"], clock[0]))
            clock[0] += 0.1 if row["agent_mxid"] else 5
            return "", f"https://r{row['token_ref']}.invalid|s"

        def whoami(answer_for):
            def ask(token, deadline):
                asked.append(token)
                return {"actor": {"id": answer_for, "display_name": DISPLAY}}
            return ask
        with self.rows(*rows), mock.patch("connections.connection_credential", side_effect=read), \
                mock.patch.object(adn, "bridge_token", return_value=""), \
                mock.patch.object(adn.time, "monotonic", lambda: clock[0]):
            self.assertEqual(adn.whoami_name(MXID, whoami(MXID)), DISPLAY)
            self.assertEqual([ref for ref, _ in reads], ["REF0"])
            reads.clear()
            start = clock[0]
            self.assertEqual(adn.whoami_name(MXID, whoami("@someone-else.agent:example.invalid")), "")
            # No read starts with MIN_TRY_S or less left; one still running at the deadline is cut (next test).
            self.assertEqual([ref for ref, _ in reads], ["REF0", "REF1", "REF2"])
            self.assertTrue(all(start + adn.WHOAMI_BUDGET - at > adn.MIN_TRY_S for _, at in reads))

    def test_a_hanging_whoami_answer_is_cut_at_the_budget(self):
        srv = self.serve()
        srv.mcp_delay = 3.0
        with mock.patch.object(adn, "WHOAMI_BUDGET", 1.0), mock.patch.object(adn, "MIN_TRY_S", 0):
            with self.rows():
                start = time.monotonic()
                self.assertEqual(adn.whoami_name(MXID), "")
                self.assertLess(time.monotonic() - start, 2.0)
                self.assertIn("/mcp", [p for m, p, a in srv.seen])

                def stalls(token, deadline):
                    time.sleep(3.0)
                    return {"actor": {"id": MXID, "display_name": DISPLAY}}
                start = time.monotonic()
                self.assertEqual(adn.whoami_name(MXID, stalls), "")
                self.assertLess(time.monotonic() - start, 2.0)
            stalled = []

            def stalled_read(row, env):
                stalled.append(row["token_ref"])
                time.sleep(3.0)
                return "", f"{srv.base}|{RELAY_SECRET}"
            with self.rows({"agent_mxid": MXID, "server": "example.invalid", "token_ref": "REF"}), \
                    mock.patch("connections.connection_credential", side_effect=stalled_read):
                start = time.monotonic()
                self.assertEqual(adn.whoami_name(MXID), "")
                self.assertLess(time.monotonic() - start, 2.0)
            self.assertEqual(stalled, ["REF"])

    def test_another_workers_launch_key_aliases_are_never_tried(self):
        srv = self.serve(secret="the-primary-token-is-another-agents")
        aliases = [f"AG2_REMOTE_TOKEN_WORKER_ALIAS{i}" for i in range(adn.MAX_TOKENS)]
        worker = {"agent_mxid": "@a-worker.agent:example.invalid", "worker": "w1", "server": "example.invalid",
                  "token_ref": "AG2_REMOTE_TOKEN_WORKER", "launch_keys": aliases}
        env_file = self.tmp / "claude" / "channels" / "ag2space" / ".env"
        env_file.write_text(env_file.read_text() + "".join(f"{k}='{srv.base}|worker-secret'\n" for k in aliases)
                            + f"AG2_REMOTE_TOKEN_S_DSPACE='{srv.base}|{RELAY_SECRET}'\n")
        with self.rows(worker):
            self.assertNotIn(f"{srv.base}|worker-secret", list(adn.relay_tokens(MXID)))
            self.assertEqual(adn.resolve(MXID, fetch=self.anonymous(srv)), (DISPLAY, "whoami"))

    def stale_row(self, srv, discovery_s):
        """The agent's recorded row on a relay whose discovery answers after `discovery_s` on a fake clock (None:
        never, so it waits out the timeout it was given) and whose mint never answers. The bridge's credential is
        srv's, its discovery taking BRIDGE_DISCOVERY_S. Returns the calls seen as (step, stale relay?, timeout)."""
        import connections
        real, stale, clock, calls = connections._mcp_auth(), "https://stale-relay.invalid", [1000.0], []

        def step(kind, url, timeout, answer):
            calls.append((kind, url.startswith(stale), timeout))
            if not url.startswith(stale):
                got = answer()
                clock[0] += BRIDGE_DISCOVERY_S if kind == "discover" else 0
                return got
            waits = discovery_s if kind == "discover" else None
            clock[0] += timeout if waits is None else waits
            if waits is None:
                raise real.McpAuthError(f"{kind} timed out")
            return f"{stale}/api/v1/mcp/agent-access-tokens", f"{stale}/mcp"
        auth = types.SimpleNamespace(
            discover=lambda relay, secret, timeout=real.HTTP_TIMEOUT_S: step(
                "discover", relay, timeout, lambda: real.discover(relay, secret, timeout=timeout)),
            mint=lambda url, secret, timeout=real.HTTP_TIMEOUT_S: step(
                "mint", url, timeout, lambda: real.mint(url, secret, timeout=timeout)),
            _NoRedirect=real._NoRedirect, USER_AGENT=real.USER_AGENT)
        row = {"agent_mxid": MXID, "instance": "s_dspace", "server": "example.invalid", "gateway_url": stale,
               "token_ref": "ROW_ONLY_TOKEN_FIXTURE"}
        patches = contextlib.ExitStack()
        patches.enter_context(self.rows(row))
        patches.enter_context(mock.patch.dict(os.environ, {"ROW_ONLY_TOKEN_FIXTURE": f"{stale}|row-secret"}))
        patches.enter_context(mock.patch("connections._mcp_auth", return_value=auth))
        patches.enter_context(mock.patch.object(adn.time, "monotonic", lambda: clock[0]))
        return patches, calls

    def test_a_recorded_row_whose_discovery_times_out_leaves_the_bridge_credential_its_turn(self):
        srv = self.serve()
        patches, calls = self.stale_row(srv, None)
        with patches:
            self.assertEqual(adn.whoami_name(MXID), DISPLAY)
        cap = adn.ATTEMPT_SETUP_S
        self.assertEqual(calls, [("discover", True, cap), ("discover", False, cap), ("mint", False, cap)])

    def test_discovery_and_the_mint_get_only_the_time_left(self):
        srv = self.serve()
        # The stale relay answers discovery after 2.5 s, then its mint waits out 3 s: 2.5 s of 8 are left.
        patches, calls = self.stale_row(srv, 2.5)
        with patches:
            self.assertEqual(adn.whoami_name(MXID), DISPLAY)
        left = adn.WHOAMI_BUDGET - 2.5 - adn.ATTEMPT_SETUP_S
        self.assertEqual(calls, [("discover", True, adn.ATTEMPT_SETUP_S), ("mint", True, adn.ATTEMPT_SETUP_S),
                                 ("discover", False, left), ("mint", False, left - BRIDGE_DISCOVERY_S)])

    def test_with_no_time_left_nothing_is_sent(self):
        srv = self.serve()
        with self.assertRaises(TimeoutError):
            adn.ask_whoami(f"{srv.base}|{RELAY_SECRET}", time.monotonic())
        self.assertEqual(srv.seen, [])

    def test_every_shape_of_the_whoami_answer_is_read(self):
        srv = self.serve()
        actor = {"actor": {"id": MXID, "display_name": DISPLAY}}

        def ask():
            return adn.ask_whoami(f"{srv.base}|{RELAY_SECRET}", time.monotonic() + adn.WHOAMI_BUDGET)
        srv.mcp_result = {"structuredContent": actor, "content": [{"type": "text", "text": "a summary"}]}
        self.assertEqual(ask(), actor)
        for unusable in ({"isError": True, "content": [{"type": "text", "text": json.dumps(actor)}]},
                         ["not", "an", "object"], {"content": [{"type": "text", "text": "not json"}]}):
            srv.mcp_result = unusable
            self.assertEqual(ask(), {})
        srv.mcp_result, srv.mcp_status = None, 401
        with self.assertRaises(urllib.error.HTTPError):
            ask()
        with self.rows():
            self.assertEqual(adn.whoami_name(MXID), "")  # a refused call leaves the next tier

    def test_at_most_max_tokens_are_read_and_an_unreadable_source_leaves_the_next(self):
        srv = self.serve()
        env_file = self.tmp / "claude" / "channels" / "ag2space" / ".env"
        lanes = [f"{srv.base}|lane-secret-{i}" for i in range(adn.MAX_TOKENS + 2)]
        env_file.write_text(env_file.read_text() + "".join(
            f"AG2_REMOTE_TOKEN_LANE{i}='{t}'\n" for i, t in enumerate(lanes)))
        with self.rows():
            got = list(adn.relay_tokens(MXID))
            self.assertEqual(len(got), adn.MAX_TOKENS)
            self.assertEqual(got[0], f"{srv.base}|{RELAY_SECRET}")  # the bridge's own, ahead of the lanes
            with mock.patch.object(adn, "bridge_token", side_effect=RuntimeError("unreadable")):
                got = list(adn.relay_tokens(MXID))
            self.assertEqual(len(got), adn.MAX_TOKENS)
            self.assertTrue(set(got) <= set(lanes) | {f"{srv.base}|{RELAY_SECRET}"})

    def test_a_credential_answering_for_another_agent_names_no_one(self):
        srv = self.serve(actor_id="@someone-else.agent:example.invalid")
        with self.rows():
            self.assertEqual(adn.resolve(MXID, fetch=self.anonymous(srv)), ("", "none"))

    def test_a_refused_credential_falls_through_to_the_next_tier(self):
        srv = self.serve(secret="wrong-secret")
        with self.rows({"agent_mxid": MXID, "agent_display_name": "Recorded Name"}):
            self.assertEqual(adn.resolve(MXID, fetch=self.anonymous(srv)), ("Recorded Name", "connection"))

    def test_offline_asks_no_one(self):
        srv = self.serve()
        with self.rows():
            self.assertEqual(adn.resolve(MXID, fetch=self.anonymous(srv), offline=True), ("", "none"))
        self.assertEqual(srv.seen, [])


if __name__ == "__main__":
    unittest.main()
