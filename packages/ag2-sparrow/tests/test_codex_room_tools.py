"""codex-local's AG2 Space room tools: only the owner-only thread (state/owner-thread, the owner's DM turns
alone) gets `mcp_servers.ag2-space`, the desktop's stdio proxy under the name shim acting as the agent (mcp_stdio,
shared with the Antigravity connector), and only on an install that serves nobody but the owner. The shared
thread never does. No real token is read: the token file here holds a made-up secret and the exchange is a stand-in.

No network, no real `codex` and no real token exchange: the connector runs against `stub_app_server.py`, whose
`[[config]]` echo shows the config a thread was started or resumed with, and the exchange child is a stand-in
that prints a descriptor. Run:
    python3 packages/ag2-sparrow/tests/test_codex_room_tools.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import select
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

# Before the gateway-reaching imports below: no outer credential selector survives.
isolate_os_environ()

PKG_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PKG_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from ag2_sparrow import holder_lock, mcp_auth, mcp_name_shim as shim, mcp_stdio, task_io  # noqa: E402
from ag2_sparrow.adapters.codex import codex_connector as cc  # noqa: E402

from test_codex_connector import (  # noqa: E402
    FakeRpc, gateway_mid_task, metrics, result, run_connector, write_task, write_text,
)
from test_mcp_name_shim import FAKE_SERVER  # noqa: E402

SECRET = "relay-secret-do-not-leak"
AGENT = "@cx:s.space"
PROXY = shlex.join(["/app/node", "/app/ag2-mcp-proxy.mjs"])
REAL_ENTRY = mcp_stdio.stdio_entry
REAL_RUN_TURN = cc.Connector.run_turn


def config_of(text):
    return json.loads(text.split(" config=", 1)[1])


def history_of(text):
    """(the thread a turn ran on, the items the stub recorded on it) from a `[[history]]` echo."""
    m = re.search(r" thread=(\S+) history=\[.*?\] items=(\[.*?\])(?: config=|\s*$)", text)
    return m.group(1), json.loads(m.group(2))


DM = {"channel": "!room:ag2.space", "kind": "dm"}     # the owner's DM, as the broker's headers name it


class World:
    """A work root, the agent's own token file beside it, and a token exchange that prints a descriptor."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = Path(self.tmp.name) / "work"
        self.token_file = str(Path(self.tmp.name) / "agent.env")
        with open(self.token_file, "w") as f:
            f.write("REMOTE_TASK_TOKEN=https://relay.s.space|%s\nAGENT_MXID=%s\n" % (SECRET, AGENT))
        os.chmod(self.token_file, 0o600)
        self.desc = {"version": 1, "lane": "primary", "env_file": self.token_file, "env_key": "REMOTE_TASK_TOKEN",
                     "mint_url": "https://relay.s.space/api/v1/mcp/agent-access-tokens",
                     "mcp_url": "https://mcp.s.space/mcp", "relay": "https://relay.s.space"}
        self.runs, self.prompts, self.grants = [], [], []

    def run_turn(self, conn, prompt, *a, **kw):
        self.prompts.append(prompt)
        path = os.path.join(conn.args.state, mcp_stdio.GRANT_NAME)
        self.grants.append(json.loads(Path(path).read_text()) if os.path.exists(path) else None)
        return REAL_RUN_TURN(conn, prompt, *a, **kw)

    def exchange(self, argv, **kw):
        self.runs.append((argv, kw["env"]))
        return mock.Mock(returncode=0, stdout=json.dumps(self.desc), stderr="")

    def serve(self, once, *extra, proxy=PROXY, token=True, collaborators=False, non_owner=False):
        """`collaborators`, `non_owner`: serve them (the install defaults); either turns the tools off for all."""
        flags = (["--token-env-file", self.token_file, "--agent-id", AGENT] if token else []) + \
            (["--mcp-proxy-command", proxy] if proxy else []) + \
            ([] if collaborators else ["--no-allow-collaborator"]) + \
            ([] if non_owner else ["--no-allow-non-owner"]) + list(extra)
        entry = lambda *a, **kw: REAL_ENTRY(*a, run=self.exchange, **kw)  # noqa: E731
        spy = lambda conn, prompt, *a, **kw: self.run_turn(conn, prompt, *a, **kw)  # noqa: E731
        with mock.patch.object(mcp_stdio, "stdio_entry", entry), mock.patch.object(cc.Connector, "run_turn", spy), \
                mock.patch("ag2_sparrow.connect_bridge.credential_env", lambda tf, aid: ({"AG2_DEVICE_ENV": tf}, "")), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(run_connector(self.work, once, flags), 0, err.getvalue())
        return err.getvalue()

    def state(self):
        return os.path.abspath(str(self.work / "state"))

    def expected_server(self, cfg):
        """The ag2-space entry, with the launch id `cfg` carries (a fresh one per thread opened)."""
        state, launch = self.state(), mcp_stdio.launch_of(cfg)
        self.assertRegex(launch, r"^[0-9a-f]{32}$")
        return {"mcp_servers": {"ag2-space": {
            "command": os.path.join(state, mcp_stdio.SHIM_NAME), "args": ["/app/node", "/app/ag2-mcp-proxy.mjs"],
            "env": {"AG2_MCP_DESCRIPTOR": os.path.join(state, mcp_stdio.DESCRIPTOR_NAME),
                    "AG2_MCP_LOG": os.path.join(state, mcp_stdio.PROXY_LOG_NAME),
                    shim.GRANT_ENV: os.path.join(state, mcp_stdio.GRANT_NAME), shim.LAUNCH_ENV: launch},
            "startup_timeout_sec": cc.ROOM_TOOLS_STARTUP_S}}}

    def assert_no_secret(self, *texts):
        for text in texts:
            self.assertNotIn(SECRET, text)
            self.assertNotIn("REMOTE_TASK_TOKEN=", text)


class RoomToolsTest(World, unittest.TestCase):
    def save_owner(self, thread):
        """An owner-only conversation to continue: what makes the owner's DM turns run apart from everyone else's."""
        state = self.work / "state"
        state.mkdir(parents=True, exist_ok=True)
        (state / cc.OWNER_THREAD).write_text(thread + "\n")

    def owner_thread(self):
        return (self.work / "state" / cc.OWNER_THREAD).read_text().split()[0]

    def test_the_owner_only_thread_gets_the_agents_own_ag2_space_server_with_the_granted_tools(self):
        self.save_owner("own-0001")
        write_task(self.work, "task-chat-o", "[[config]] owner", **DM)
        err = self.serve(1)
        text = result(self.work, "task-chat-o")
        cfg = config_of(text)
        self.assertEqual(cfg, self.expected_server(cfg))
        launcher = Path(self.state()) / mcp_stdio.SHIM_NAME
        self.assertEqual(os.stat(launcher).st_mode & 0o777, 0o700)
        body = launcher.read_text()
        self.assertIn("mcp_name_shim", body)
        self.assertIn("AG2_MCP_SHIM_TOOLS=%s " % shlex.quote(",".join(sorted(mcp_auth.OWNER_TOOLS))), body)
        desc_path = Path(self.state()) / mcp_stdio.DESCRIPTOR_NAME
        self.assertEqual(os.stat(desc_path).st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(desc_path.read_text()), dict(self.desc, agent_id=AGENT))
        self.assert_no_secret(text, body, desc_path.read_text(), json.dumps(cfg), err)
        [(argv, env)] = self.runs
        self.assertIn("main(['descriptor', '--env-file', %r])" % self.token_file, argv[-1])
        self.assertEqual(set(env) - set(mcp_stdio.MINT_ENV_KEEP), {"AG2_DEVICE_ENV"},
                         "the exchange gets the token file's path, never the token")
        self.assertIn("ag2-space MCP tools offered on this thread", err)
        self.assertIn("resumed the owner-only thread own-0001 with the ag2-space MCP tools", err)
        self.assertIn(mcp_stdio.ROOM_TOOLS_HINT, self.prompts[0], "the turn is told what the tools are for")
        self.assertEqual(self.grants[0]["launch"], mcp_stdio.launch_of(cfg), "and runs under a grant for it")
        self.assertEqual(self.owner_thread(), "own-0001")
        self.assertFalse((self.work / "state" / cc.SHARED_THREAD).exists(), "it never becomes the shared thread")

    def test_the_conversation_resume_thread_names_is_carried_into_the_owner_only_thread_with_the_tools(self):
        write_task(self.work, "task-chat-o", "[[history]] [[config]] owner", **DM)
        self.serve(1, "--resume-thread", "conv-0001")
        text = result(self.work, "task-chat-o")
        cfg = config_of(text)
        self.assertEqual(cfg, self.expected_server(cfg))
        self.assertEqual(history_of(text)[0], "conv-0001")
        self.assertEqual(self.owner_thread(), "conv-0001")

    def test_an_owner_turn_on_the_shared_thread_runs_without_the_tools_the_grant_or_the_hint(self):
        now = time.time()
        write_task(self.work, "task-chat-r", "[[config]] owner in a room", channel="!r:s.space", mtime=now - 20)
        # No owner-only conversation to continue: the owner's DM runs on the shared thread, as everyone's does.
        write_task(self.work, "task-chat-d", "[[history]] [[config]] owner in the DM", mtime=now - 10, **DM)
        self.serve(2)
        for t in ("task-chat-r", "task-chat-d"):
            self.assertNotIn("ag2-space", json.dumps(config_of(result(self.work, t))), t)
        shared = (self.work / "state" / cc.SHARED_THREAD).read_text().split()[0]
        self.assertEqual(history_of(result(self.work, "task-chat-d"))[0], shared, "both ran on the shared thread")
        self.assertEqual(self.grants, [None, None])
        for prompt in self.prompts:
            self.assertNotIn(mcp_stdio.ROOM_TOOLS_HINT, prompt)
        self.assertEqual(self.runs, [], "no token exchange for a thread that gets no tools")
        self.assertFalse((self.work / "state" / cc.OWNER_THREAD).exists())

    def test_an_owner_room_turn_beside_an_owner_only_thread_stays_on_the_shared_thread_without_the_tools(self):
        self.save_owner("own-0001")
        write_task(self.work, "task-chat-r", "[[history]] [[config]] owner in a room", channel="!r:s.space")
        self.serve(1)
        text = result(self.work, "task-chat-r")
        self.assertNotIn("ag2-space", json.dumps(config_of(text)))
        self.assertNotEqual(history_of(text)[0], "own-0001")
        self.assertEqual(self.grants, [None])
        self.assertEqual(self.runs, [])

    def test_a_collaborators_next_turn_is_refused_and_sees_nothing_of_the_owners_tool_result(self):
        self.save_owner("own-0001")
        now = time.time()
        write_task(self.work, "task-chat-o", "[[toolcall]] [[history]] [[config]] owner", mtime=now - 20, **DM)
        tid = "task-1792100000009"      # the gateway's collaborator turn, in the same channel
        write_text(self.work, tid, gateway_mid_task(tid, "[[history]] [[config]] collab", tier="team",
                                                    collaborator=True), mtime=now - 10)
        self.serve(2)
        owner_text, collab_text = result(self.work, "task-chat-o"), result(self.work, tid)
        owner_thread, owner_items = history_of(owner_text)
        self.assertEqual(owner_thread, "own-0001")
        self.assertIn("ag2-space", config_of(owner_text)["mcp_servers"])
        self.assertEqual([i["type"] for i in owner_items], ["mcpToolCall"])
        self.assertEqual(collab_text, task_io.NON_OWNER_REFUSED, "no turn is run for it at all")
        self.assertEqual(len(self.prompts), 1, "only the owner's turn reached Codex")
        self.assertFalse((Path(self.state()) / mcp_stdio.GRANT_NAME).exists())

    def test_no_collaborator_team_or_guest_turn_is_run_beside_the_tools(self):
        self.save_owner("own-0001")
        tid = "task-1792100000009"
        now = time.time()
        write_text(self.work, tid, gateway_mid_task(tid, "[[config]] collab", tier="team", collaborator=True),
                   mtime=now - 30)
        write_task(self.work, "task-chat-t", "[[config]] plain team", tier="team", channel="!t:s.space", mtime=now - 20)
        write_task(self.work, "task-chat-g", "[[config]] guest", tier="guest", channel="!g:s.space", mtime=now - 10)
        self.serve(3)
        for t in (tid, "task-chat-t", "task-chat-g"):
            self.assertNotIn("config=", result(self.work, t), t)
        self.assertEqual((self.prompts, self.grants, self.runs), ([], [], []), "no turn, no grant, no exchange")

    def test_a_guest_after_an_owner_turn_in_the_same_room_is_refused(self):
        self.save_owner("own-0001")
        now = time.time()
        write_task(self.work, "task-chat-o", "[[config]] owner", mtime=now - 20, **DM)
        write_task(self.work, "task-chat-g", "[[config]] guest", tier="guest", channel=DM["channel"], mtime=now - 10)
        self.serve(2)
        self.assertIn("ag2-space", config_of(result(self.work, "task-chat-o"))["mcp_servers"])
        self.assertNotIn("config=", result(self.work, "task-chat-g"))
        self.assertEqual(len(self.prompts), 1)

    def test_the_owner_only_thread_is_resumed_with_the_server_on_each_run(self):
        self.save_owner("own-0001")
        write_task(self.work, "task-chat-1", "[[config]] one", **DM)
        self.serve(1)
        write_task(self.work, "task-chat-2", "[[config]] two", **DM)
        self.serve(1)
        cfg = config_of(result(self.work, "task-chat-2"))
        self.assertEqual(cfg, self.expected_server(cfg))
        self.assertEqual(self.owner_thread(), "own-0001")
        self.assertEqual(len(self.runs), 2, "one exchange per thread opened on a server, none per turn on a live one")

    @unittest.skipUnless(os.name == "posix", "requires stdio pipe readiness and a shell launcher")
    def test_owner_dm_retries_on_a_fresh_mcp_launch_after_app_server_exit(self):
        self.save_owner("own-0001")
        tid = "task-chat-recovery"
        write_task(self.work, tid, "List my rooms", **DM)
        root = Path(self.tmp.name)
        trace, calls = root / "attempts.jsonl", root / "proxy.jsonl"
        app_server = Path(__file__).with_name("fixtures") / "codex_mcp_recovery_app_server.py"
        codex = root / "codex fixture"
        codex.write_text("#!/bin/sh\nexec " + shlex.join(
            [sys.executable, str(app_server), str(trace), shim.LAUNCH_ENV]
        ) + "\n", encoding="utf-8")
        codex.chmod(0o700)
        proxy = root / "proxy fixture.py"
        proxy.write_text(FAKE_SERVER, encoding="utf-8")
        app_servers = []

        def clean_up_server(rpc):
            rpc.p.kill()
            rpc.p.wait(timeout=5)
            rpc.p.stdin.close()
            rpc.p.stdout.close()
            rpc.err.close()

        class TrackedRpc(cc.Rpc):
            def __init__(rpc, *args, **kwargs):
                super().__init__(*args, **kwargs)
                app_servers.append(rpc.p)
                self.addCleanup(clean_up_server, rpc)

        with mock.patch.object(cc, "Rpc", TrackedRpc), mock.patch.object(
            holder_lock, "_home", return_value=str(root),
        ), mock.patch.object(holder_lock, "start_time", return_value="2026-12-15T00:00:00Z"):
            err = self.serve(
                1, "--server", "stdio", "--codex", str(codex),
                proxy=shlex.join([sys.executable, str(proxy), json.dumps(["room.list"]), str(calls)]),
            )

        fixture_errors = (self.work / "state" / "app-server-stdio.stderr").read_text()
        body = result(self.work, tid)
        self.assertEqual(body.strip(), "MCP returned room.list", fixture_errors)
        first, retry = [json.loads(line) for line in trace.read_text().splitlines()]
        self.assertNotEqual(first[0], retry[0], "the replacement is a new app-server process")
        self.assertEqual([p.pid for p in app_servers], [first[0], retry[0]])
        for process in app_servers:
            self.assertIsNotNone(process.returncode, f"connector did not reap app-server {process.pid}")
        self.assertEqual((first[1], retry[1], self.owner_thread()), ("own-0001",) * 3)
        self.assertNotEqual(first[2], retry[2], "a resumed thread needs a fresh MCP launch")
        self.assertEqual([grant["launch"] for grant in self.grants], [first[2], retry[2]])
        self.assertEqual(len(self.prompts), 2)
        self.assertTrue(all("List my rooms" in prompt for prompt in self.prompts))
        self.assertEqual(
            [(call["method"], call["params"].get("name")) for call in map(json.loads, calls.read_text().splitlines())],
            [("tools/list", None), ("tools/list", None), ("tools/call", "room.list")],
        )
        self.assertEqual([(m["task"], m["status"]) for m in metrics(self.work)], [(tid, "completed")])
        self.assertEqual([p.name for p in (self.work / "results").iterdir()], [tid + ".txt"])
        self.assertFalse((self.work / "state" / mcp_stdio.GRANT_NAME).exists())
        self.assertFalse((self.work / "state" / cc.SHARED_THREAD).exists())
        self.assert_no_secret(body, err, fixture_errors, trace.read_text(), calls.read_text())

    def test_a_resume_refused_with_the_tools_keeps_the_same_conversation_without_them(self):
        self.save_owner("nomcp-0001")      # the stub refuses this resume only when the config adds mcp_servers
        write_task(self.work, "task-chat-1", "[[config]] owner", **DM)
        err = self.serve(1)
        self.assertTrue(result(self.work, "task-chat-1").rstrip().endswith(" config=null"), "runs without the tools")
        self.assertEqual(self.owner_thread(), "nomcp-0001", "the same conversation is kept, never replaced")
        self.assertIn("resuming the same thread without them", err)
        self.assertNotIn("starting a new owner-only thread", err)
        self.assertEqual(self.grants, [None], "a thread without the tools gets no grant")
        self.assertNotIn(mcp_stdio.ROOM_TOOLS_HINT, self.prompts[0])

    def test_a_resume_refused_with_and_without_the_tools_falls_back_to_a_new_owner_only_thread(self):
        self.save_owner("stale-0001")
        write_task(self.work, "task-chat-1", "[[config]] owner", **DM)
        err = self.serve(1)
        cfg = config_of(result(self.work, "task-chat-1"))
        self.assertEqual(cfg, self.expected_server(cfg), "the new thread gets the tools")
        self.assertNotEqual(self.owner_thread(), "stale-0001")
        self.assertIn("resuming the same thread without them", err)
        self.assertIn("starting a new owner-only thread", err)
        self.assertFalse((self.work / "state" / cc.SHARED_THREAD).exists(), "still apart from the shared thread")

    def test_each_owner_turn_runs_under_its_own_grant_naming_its_threads_launch_retired_when_it_ends(self):
        self.save_owner("own-0001")
        now = time.time()
        write_task(self.work, "task-chat-o", "[[config]] owner", mtime=now - 30, **DM)
        write_task(self.work, "task-chat-r", "[[config]] owner in a room", channel="!r:s.space", mtime=now - 20)
        self.serve(2)
        owner, room = self.grants
        launch = mcp_stdio.launch_of(config_of(result(self.work, "task-chat-o")))
        self.assertEqual((owner["launch"], owner["tier"], set(owner["tools"])), (launch, "owner", mcp_auth.OWNER_TOOLS))
        self.assertGreater(owner["expires"], now)
        self.assertIsNone(room, "the owner's turn on the shared thread runs with no grant")
        self.assertFalse((Path(self.state()) / mcp_stdio.GRANT_NAME).exists(), "no grant outlives its turn")

    def test_a_grant_left_by_a_run_that_died_is_retired_at_start(self):
        Path(self.state()).mkdir(parents=True)
        mcp_stdio.write_grant(self.state(), "old-launch", "owner", mcp_auth.OWNER_TOOLS, 3600)
        write_task(self.work, "task-chat-g", "[[config]] guest", tier="guest")
        self.serve(1, non_owner=True)
        self.assertEqual(self.grants, [None])
        self.assertFalse((Path(self.state()) / mcp_stdio.GRANT_NAME).exists())

    def test_without_the_proxy_command_or_the_token_file_the_owner_only_thread_gets_nothing(self):
        self.save_owner("own-0001")
        write_task(self.work, "task-chat-1", "[[config]] no proxy", **DM)
        self.serve(1, proxy=None)
        self.assertTrue(result(self.work, "task-chat-1").rstrip().endswith(" config=null"))
        write_task(self.work, "task-chat-2", "[[config]] no token", channel="!b:s.space", kind="dm")
        err = self.serve(1, token=False)
        self.assertTrue(result(self.work, "task-chat-2").rstrip().endswith(" config=null"))
        self.assertIn("no --token-env-file", err)
        self.assertEqual(self.runs, [])
        self.assertEqual(self.grants, [None, None])

    def test_an_install_that_serves_anyone_but_the_owner_gets_no_tools_whatever_the_sandbox(self):
        n = 0
        for served in ({"collaborators": True}, {"non_owner": True}, {"collaborators": True, "non_owner": True}):
            for sandbox in ("read-only", "workspace-write", "danger-full-access"):
                with self.subTest(served=served, sandbox=sandbox):
                    self.save_owner("own-0001")
                    n, tid = n + 1, "task-chat-w%d" % n
                    write_task(self.work, tid, "[[config]] owner", **DM)
                    err = self.serve(1, "--sandbox", sandbox, **served)
                    self.assertTrue(result(self.work, tid).rstrip().endswith(" config=null"), "no tools")
                    who = "a collaborator's turn" if served.get("collaborators") else "a non-owner's turn"
                    self.assertIn("ag2-space MCP tools not offered: %s could read" % who, err)
                    self.assertIsNone(self.grants[-1])
                    self.assertNotIn(mcp_stdio.ROOM_TOOLS_HINT, self.prompts[-1])
        self.assertEqual(self.runs, [], "no token exchange either: the agent's token file is never opened")
        self.assertFalse((Path(self.state()) / mcp_stdio.SHIM_NAME).exists(), "and no launcher is written")
        self.assertFalse((Path(self.state()) / mcp_stdio.DESCRIPTOR_NAME).exists())

    def test_with_only_the_owner_served_a_writable_owner_sandbox_keeps_the_tools(self):
        self.save_owner("own-0001")
        write_task(self.work, "task-chat-o", "[[config]] owner", **DM)
        self.serve(1, "--sandbox", "workspace-write")
        cfg = config_of(result(self.work, "task-chat-o"))
        self.assertEqual(cfg, self.expected_server(cfg))
        self.assertEqual(self.grants[0]["launch"], mcp_stdio.launch_of(cfg))

    def test_with_only_the_owner_served_but_no_owner_only_conversation_there_are_no_tools(self):
        write_task(self.work, "task-chat-o", "[[config]] owner", **DM)
        self.serve(1)
        self.assertTrue(result(self.work, "task-chat-o").rstrip().endswith(" config=null"))
        self.assertEqual((self.grants, self.runs), ([None], []), "the DM ran on the shared thread")

    def test_a_failed_exchange_runs_the_turn_without_the_tools(self):
        self.save_owner("own-0001")
        self.desc = dict(self.desc, env_file="/other/agent.env")    # not the agent's own token file
        write_task(self.work, "task-chat-1", "[[config]] owner", **DM)
        err = self.serve(1)
        self.assertTrue(result(self.work, "task-chat-1").rstrip().endswith(" config=null"))
        self.assertIn("ag2-space MCP tools not offered: the token exchange printed no proxy descriptor", err)
        self.assertEqual(self.owner_thread(), "own-0001")


class RoomToolsUnitTest(World, unittest.TestCase):
    """room_tools and start_thread against a scripted server."""

    def connector(self, answers, *flags):
        calls = []

        class Rpc(FakeRpc):
            def request(self, method, params=None, timeout=120):
                calls.append((method, params))
                got = answers.get(method)
                got = got(params) if callable(got) else got
                if isinstance(got, Exception):
                    raise got
                return got
        args = cc.build_parser().parse_args(["--work", str(self.work), "--token-env-file", self.token_file,
                                             "--agent-id", AGENT, "--mcp-proxy-command", PROXY,
                                             "--no-allow-collaborator", "--no-allow-non-owner", *flags])
        args.state = str(self.work / "state")
        os.makedirs(args.state, exist_ok=True)
        c = cc.Connector(FakeRpc, args, note="n",
                         proxy_entry=lambda *a, **kw: (self.entry(*a, **kw)))
        c.rpc = Rpc()
        return c, calls

    def entry(self, *a, **kw):
        self.runs.append((a, kw))
        return {"name": "ag2-space", "command": "/s/shim", "args": ["/app/node"],
                "env": [{"name": "AG2_MCP_DESCRIPTOR", "value": "/s/d.json"}]}, ""

    def test_an_existing_ag2_space_entry_or_an_unreadable_config_offers_nothing(self):
        owner = task_io.OWNER_CAPABILITIES
        for answer in ({"config": {"mcp_servers": {"ag2-space": {"url": "https://mcp.s.space/mcp"}}}},
                       RuntimeError("config/read: refused"), {"config": {"mcp_servers": None}}, None):
            c, _ = self.connector({"config/read": answer})
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(c.room_tools(owner, "/w"), {}, answer)
            self.assertIn("ag2-space MCP tools not offered", err.getvalue())
        self.assertEqual(self.runs, [], "no exchange when the server would merge into another entry")
        c, _ = self.connector({"config/read": RuntimeError("config/read: server pipe closed (x)")})
        with self.assertRaises(RuntimeError):
            c.room_tools(owner, "/w")
        c, _ = self.connector({"config/read": {"config": {"mcp_servers": {}}}})
        restricted = task_io.turn_policy({"access_tier": "guest"}, True).capabilities
        self.assertEqual(c.room_tools(restricted, "/w"), {})
        with contextlib.redirect_stderr(io.StringIO()):
            got = c.room_tools(owner, "/w")
        launch = mcp_stdio.launch_of(got)
        self.assertEqual(got, {"mcp_servers": {"ag2-space": {"command": "/s/shim", "args": ["/app/node"],
                                                             "env": dict(mcp_stdio.grant_env(c.args.state, launch),
                                                                         AG2_MCP_DESCRIPTOR="/s/d.json"),
                                                             "startup_timeout_sec": cc.ROOM_TOOLS_STARTUP_S}}})
        [(_a, kw)] = self.runs
        self.assertEqual(kw["tools"], mcp_auth.OWNER_TOOLS)

    def test_a_resume_whose_server_died_is_not_retried_and_a_turn_without_a_state_dir_writes_no_grant(self):
        tools = {"mcp_servers": {"ag2-space": {"env": {shim.LAUNCH_ENV: "l1"}}}}
        c, calls = self.connector({"thread/resume": RuntimeError("thread/resume: server pipe closed (x)")})
        with self.assertRaises(RuntimeError), contextlib.redirect_stderr(io.StringIO()):
            c.resume_thread(task_io.OWNER_CAPABILITIES, "th-1", tools)
        self.assertEqual([m for m, _ in calls], ["thread/resume"], "a dead server is not asked again")
        c.thread_id = "th-1"
        c.bind_launch(tools)
        self.assertTrue(c.grant_room_tools(task_io.OWNER_CAPABILITIES, "owner"))
        restricted = task_io.turn_policy({"access_tier": "guest"}, True).capabilities
        self.assertFalse(c.grant_room_tools(restricted, "guest"))
        self.assertFalse((Path(c.args.state) / mcp_stdio.GRANT_NAME).exists(), "a turn without integrations retires it")
        c.args.state = None
        self.assertFalse(c.grant_room_tools(task_io.OWNER_CAPABILITIES, "owner"))

    def test_a_thread_start_refused_with_the_tools_starts_without_them(self):
        def start(params):
            if "config" in params:
                return RuntimeError("thread/start: invalid mcp_servers.ag2-space")
            return {"thread": {"id": "th-plain"}}
        c, calls = self.connector({"thread/start": start})
        with contextlib.redirect_stderr(io.StringIO()) as err:
            c.start_thread(task_io.OWNER_CAPABILITIES, False, self.tools)
        self.assertEqual(c.thread_id, "th-plain")
        self.assertEqual(["config" in p for m, p in calls if m == "thread/start"], [True, False])
        self.assertIn("starting it without them", err.getvalue())
        c, _ = self.connector({"config/read": {"config": {"mcp_servers": {}}},
                               "thread/start": RuntimeError("thread/start: server pipe closed")})
        with self.assertRaises(RuntimeError), contextlib.redirect_stderr(io.StringIO()):
            c.start_thread(task_io.OWNER_CAPABILITIES, False, self.tools)

    def test_unless_both_are_known_to_be_kept_out_nothing_is_offered_or_even_asked(self):
        owner, missing = task_io.OWNER_CAPABILITIES, object()
        values = (False, True, None, "0", 0, "", missing)   # only exactly False keeps that kind of turn out
        for collab in values:
            for non_owner in values:
                c, calls = self.connector({"config/read": {"config": {"mcp_servers": {}}}})
                for name, value in (("allow_collaborator", collab), ("allow_non_owner", non_owner)):
                    if value is missing:
                        delattr(c.args, name)
                    else:
                        setattr(c.args, name, value)
                with contextlib.redirect_stderr(io.StringIO()) as err:
                    got = c.room_tools(owner, "/w")
                if collab is False and non_owner is False:
                    self.assertTrue(got)
                    self.runs.clear()
                    continue
                self.assertEqual(got, {}, (collab, non_owner))
                self.assertIn("could read the agent's credentials", err.getvalue())
                self.assertEqual((calls, self.runs), ([], []), "refused before anything is asked or exchanged")

    tools = {"mcp_servers": {"ag2-space": {"env": {shim.LAUNCH_ENV: "l1"}}}}
    READ = {"config": {"mcp_servers": {}}}

    def test_a_resume_that_times_out_with_the_tools_continues_the_same_conversation_without_them(self):
        def resume(params):
            return TimeoutError("thread/resume: no answer") if "config" in params else {"thread": {"id": "own-1"}}
        (Path(self.work) / "state").mkdir(parents=True, exist_ok=True)
        (Path(self.work) / "state" / cc.OWNER_THREAD).write_text("own-1\n")
        c, calls = self.connector({"config/read": self.READ, "thread/resume": resume})
        dm = {"channel_id": "!dm:s.space", "channel_kind": "dm", "access_tier": "owner"}
        with contextlib.redirect_stderr(io.StringIO()) as err:
            c.open_for(dm, cc.capabilities(dm))
        self.assertEqual(c.thread_id, "own-1", "the same conversation, not a new thread")
        self.assertEqual([(m, "config" in p) for m, p in calls if m.startswith("thread/")],
                         [("thread/resume", True), ("thread/resume", False)])
        self.assertIn("timed out", err.getvalue())
        self.assertEqual(c.launches, {}, "and it runs without the tools")
        self.assertFalse(c.grant_room_tools(task_io.OWNER_CAPABILITIES, "owner"), "so no turn on it is granted them")
        self.assertEqual((Path(self.work) / "state" / cc.OWNER_THREAD).read_text().split()[0], "own-1")

    def test_the_shared_thread_is_never_opened_with_the_tools_whoever_asks(self):
        room = "!room:ag2.space"
        c, calls = self.connector({"config/read": self.READ, "thread/start": {"thread": {"id": "th-shared"}}})
        with contextlib.redirect_stderr(io.StringIO()):
            c.open_for({"channel_id": room, "access_tier": "owner"}, task_io.OWNER_CAPABILITIES)
            self.assertFalse(c.grant_room_tools(task_io.OWNER_CAPABILITIES, "owner"), "even the owner's turn on it")
            c.open_for({"channel_id": room, "access_tier": "team"}, task_io.COLLABORATOR_CAPABILITIES)
        self.assertEqual(c.thread_id, "th-shared")
        [(method, params)] = calls
        self.assertEqual(method, "thread/start", "no config/read, no exchange: the tools are never built for it")
        self.assertNotIn("ag2-space", json.dumps(params))
        self.assertEqual((c.launches, self.runs), ({}, []))
        self.assertFalse(c.grant_room_tools(task_io.COLLABORATOR_CAPABILITIES, "collaborator"))


class ShimTurnGrantTest(World, unittest.TestCase):
    """The shim codex-local runs (grant_env set): a call is forwarded only under a live grant for its launch."""

    def test_a_call_with_no_live_grant_for_this_launch_is_refused_and_never_forwarded(self):
        from test_mcp_name_shim import Session
        state = self.tmp.name
        env = dict(mcp_stdio.grant_env(state, "launch-a"), **{shim.TOOLS_ENV: ",".join(sorted(mcp_auth.OWNER_TOOLS))})
        sess = Session(grant=env)
        self.addCleanup(lambda: sess.p.poll() is None and sess.close())
        listed = sess.ask({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        self.assertIn("room_action_execute", [t["name"] for t in listed], "listed for the thread's life")
        n = iter(range(2, 100))

        def call():
            return sess.ask({"jsonrpc": "2.0", "id": next(n), "method": "tools/call",
                             "params": {"name": "room_action_execute"}})
        tools = mcp_auth.OWNER_TOOLS
        refused = {"idle, no grant written": lambda: None,
                   "another thread's launch": lambda: mcp_stdio.write_grant(state, "launch-b", "owner", tools, 60),
                   "expired": lambda: mcp_stdio.write_grant(state, "launch-a", "owner", tools, -1),
                   "tool not in the grant": lambda: mcp_stdio.write_grant(state, "launch-a", "owner", {"room.list"}, 60),
                   "malformed": lambda: Path(state, mcp_stdio.GRANT_NAME).write_text("{not json"),
                   "retired after the turn": lambda: (mcp_stdio.write_grant(state, "launch-a", "owner", tools, 60),
                                                      mcp_stdio.retire_grant(state))}
        for why, setup in refused.items():
            setup()
            answer = call()
            self.assertEqual(answer.get("error", {}).get("code"), shim.NOT_GRANTED, why)
            self.assertIn("no live turn grant", answer["error"]["message"], why)
        mcp_stdio.write_grant(state, "launch-a", "owner", tools, 60)
        self.assertEqual(call()["result"]["content"][0]["text"], "room.action.execute", "live grant: forwarded")
        mcp_stdio.retire_grant(state)
        self.assertIn("error", call(), "refused again once the turn's grant is retired")
        self.assertEqual(sess.close(), 0)
        self.assertEqual([m for m, _ in sess.got].count("tools/call"), 1, "only the call under the live grant")

    def test_a_grant_that_is_not_an_object_allows_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "grant.json")
            for data in ("[]", '"x"', "7", "null"):
                Path(path).write_text(data)
                self.assertFalse(shim.Grant(path, "launch-a").allows("room.list"), data)

    def test_a_grant_requires_a_finite_non_boolean_expiry(self):
        path = Path(self.tmp.name, "grant.json")
        for expires in (float("inf"), float("-inf"), float("nan"), True, False, None,
                        "200", [], {}, 10 ** 400):
            with self.subTest(expires=str(expires)[:30]):
                path.write_text(json.dumps({"launch": "launch-a", "tools": ["room.list"], "expires": expires}))
                self.assertFalse(shim.Grant(path, "launch-a").allows("room.list", now=0))

    def test_a_finite_production_grant_keeps_its_launch_tool_and_expiry_rules(self):
        state = self.tmp.name
        path = Path(state, mcp_stdio.GRANT_NAME)
        for ttl in (60, 1.5, 10 ** 12):
            with self.subTest(ttl=ttl):
                mcp_stdio.write_grant(state, "launch-a", "owner", {"room.list"}, ttl, now=lambda: 100)
                self.assertTrue(shim.Grant(path, "launch-a").allows("room.list", now=100))
                self.assertFalse(shim.Grant(path, "launch-b").allows("room.list", now=100))
                self.assertFalse(shim.Grant(path, "launch-a").allows("room.inspect", now=100))
                self.assertFalse(shim.Grant(path, "launch-a").allows("room.list", now=100 + ttl))

    def test_grants_are_bounded_by_utf8_bytes_and_invalid_json_denies(self):
        path = Path(self.tmp.name, "grant.json")
        grant = json.dumps({"launch": "launch-a", "tools": ["room.list"], "expires": 200}).encode()
        for size in (65535, 65536, 65537):
            with self.subTest(bytes=size):
                path.write_bytes(grant + b" " * (size - len(grant)))
                self.assertEqual(shim.Grant(path, "launch-a").allows("room.list", now=100), size <= 65536)
        multibyte = json.dumps({"launch": "launch-a", "tools": ["room.list"], "expires": 200,
                               "padding": "\u00e9" * 33000}, ensure_ascii=False).encode()
        self.assertLess(len(multibyte.decode()), 65536)
        for raw in (multibyte, b"\xff", b"[" * 10000 + b"]" * 10000, b"{not json"):
            with self.subTest(prefix=raw[:20]):
                path.write_bytes(raw)
                self.assertFalse(shim.Grant(path, "launch-a").allows("room.list", now=100))

    def test_a_grant_read_stops_at_the_byte_budget_even_for_a_large_file(self):
        path = Path(self.tmp.name, "grant.json")
        path.write_bytes(b" " * 200000)
        fdopen, reads = os.fdopen, []
        test = self

        class ReadBudget:
            def __init__(self, fd, *args, **kwargs):
                self.file = fdopen(fd, *args, **kwargs)

            def __enter__(self):
                self.file.__enter__()
                return self

            def __exit__(self, *args):
                return self.file.__exit__(*args)

            def fileno(self):
                return self.file.fileno()

            def read(self, count=-1):
                test.assertGreater(count, 0, "never issue an unbounded read")
                test.assertLessEqual(count, 65537, "the budget plus one byte to detect overflow")
                reads.append(count)
                return self.file.read(count)

        with mock.patch.object(shim.os, "fdopen", ReadBudget):
            self.assertFalse(shim.Grant(path, "launch-a").allows("room.list", now=100))
        self.assertTrue(reads, "the production reader was exercised")

    def test_nonregular_paths_and_failed_file_inspection_deny(self):
        path = Path(self.tmp.name, "grant.json")
        path.mkdir()
        self.assertFalse(shim.Grant(path, "launch-a").allows("room.list", now=100))
        path.rmdir()
        mcp_stdio.write_grant(self.tmp.name, "launch-a", "owner", {"room.list"}, 60)
        actual = Path(self.tmp.name, mcp_stdio.GRANT_NAME)
        with mock.patch.object(shim.os, "fstat", side_effect=OSError("cannot inspect")):
            self.assertFalse(shim.Grant(actual, "launch-a").allows("room.list"))
        if hasattr(os, "O_NOFOLLOW"):
            path.symlink_to(actual)
            self.assertFalse(shim.Grant(path, "launch-a").allows("room.list"), "symlinks remain refused")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "requires a FIFO")
    def test_a_fifo_grant_without_a_writer_is_refused_promptly(self):
        path = Path(self.tmp.name, "grant.json")
        os.mkfifo(path)
        script = "from ag2_sparrow.mcp_name_shim import Grant; import sys; print(Grant(sys.argv[1], 'launch-a').allows('room.list'))"
        done = subprocess.run([sys.executable, "-c", script, str(path)], cwd=str(PKG_ROOT),
                              capture_output=True, text=True, timeout=2)
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "False"), done.stderr)
        writer = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        try:
            os.write(writer, json.dumps({"launch": "launch-a", "tools": ["room.list"],
                                        "expires": time.time() + 60}).encode())
            done = subprocess.run([sys.executable, "-c", script, str(path)], cwd=str(PKG_ROOT),
                                  capture_output=True, text=True, timeout=2)
            self.assertEqual((done.returncode, done.stdout.strip()), (0, "False"), "a valid body does not make a FIFO a grant")
            self.assertFalse(shim.Grant(path, "launch-a").allows("room.list"))
        finally:
            os.close(writer)

    @unittest.skipUnless(os.name == "posix", "requires pipe readiness selection")
    def test_bad_grants_never_reach_the_child_and_each_recovers_on_the_same_connection(self):
        from test_mcp_name_shim import Session
        state = self.tmp.name
        path = Path(state, mcp_stdio.GRANT_NAME)
        env = dict(mcp_stdio.grant_env(state, "launch-a"), **{shim.TOOLS_ENV: "room.list"})
        sess = Session(names=["room.list"], grant=env)

        def cleanup():
            if sess.p.poll() is None:
                sess.p.stdin.close()
                try:
                    sess.p.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    sess.p.kill()
                    sess.p.wait(timeout=2)
            sess.p.stdout.close()
            sess.dir.cleanup()

        self.addCleanup(cleanup)

        def ask(n):
            sess.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": n, "method": "tools/call",
                                          "params": {"name": "room.list"}}) + "\n")
            sess.p.stdin.flush()
            self.assertTrue(select.select([sess.p.stdout], [], [], 2)[0], "the shim must answer promptly")
            return json.loads(sess.p.stdout.readline())

        cases = {"infinite expiry": json.dumps({"launch": "launch-a", "tools": ["room.list"], "expires": float("inf")}).encode(),
                 "oversized": b" " * 65537, "non-UTF-8": b"\xff",
                 "deep JSON": b"[" * 10000 + b"]" * 10000, "directory": None, "FIFO": None}
        for n, (why, raw) in enumerate(cases.items()):
            with self.subTest(state=why):
                if path.exists():
                    path.unlink()
                if why == "directory":
                    path.mkdir()
                elif why == "FIFO":
                    os.mkfifo(path)
                else:
                    path.write_bytes(raw)
                self.assertEqual(ask(2 * n)["error"]["code"], shim.NOT_GRANTED)
                self.assertEqual(len(sess.received()), n, "refused calls never reach the child")
                if path.is_dir():
                    path.rmdir()
                else:
                    path.unlink()
                mcp_stdio.write_grant(state, "launch-a", "owner", {"room.list"}, 60)
                self.assertEqual(ask(2 * n + 1)["result"]["content"][0]["text"], "room.list")
        self.assertEqual(sess.close(), 0)
        self.assertEqual(sess.got, [("tools/call", "room.list")] * len(cases))

    def test_grant_env_set_but_empty_allows_nothing_and_unset_keeps_the_per_launch_grant(self):
        self.assertFalse(shim.grant_of({shim.GRANT_ENV: ""}).allows("room.list"))
        self.assertIsNone(shim.grant_of({}))
        self.assertTrue(shim.Names({"room.list"}).turn_ok("room.list"), "agy: its shim is per turn already")
        self.assertEqual(mcp_stdio.launch_of({"mcp_servers": {"ag2-space": {"env": {shim.LAUNCH_ENV: 7}}}}), "")
        self.assertEqual(mcp_stdio.launch_of(None), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
