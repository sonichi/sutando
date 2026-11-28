"""codex-local's AG2 Space room tools: only the owner's DM thread, kept owner-only, gets `mcp_servers.ag2-space`,
the desktop's stdio proxy under the name shim acting as the agent (mcp_stdio, shared with the Antigravity
connector). A thread a collaborator's turn can run on (a room's shared thread, a legacy or unknown one) never does.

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
import shlex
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
from ag2_sparrow import mcp_auth, mcp_name_shim as shim, mcp_stdio, task_io  # noqa: E402
from ag2_sparrow.adapters.codex import codex_connector as cc  # noqa: E402

from test_codex_connector import FakeRpc, gateway_mid_task, result, run_connector, write_task, write_text  # noqa: E402

SECRET = "relay-secret-do-not-leak"
AGENT = "@cx:s.space"
PROXY = shlex.join(["/app/node", "/app/ag2-mcp-proxy.mjs"])
REAL_ENTRY = mcp_stdio.stdio_entry
REAL_RUN_TURN = cc.Connector.run_turn


def config_of(text):
    return json.loads(text.split(" config=", 1)[1])


def history_of(text):
    """(the thread a turn ran on, the items the stub recorded on it) from a `[[history]]` echo."""
    m = re.search(r" thread=(\S+) history=(\[.*?\])(?: config=|\s*$)", text)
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

    def serve(self, once, *extra, proxy=PROXY, token=True):
        flags = (["--token-env-file", self.token_file, "--agent-id", AGENT] if token else []) + \
            (["--mcp-proxy-command", proxy] if proxy else []) + list(extra)
        entry = lambda *a, **kw: REAL_ENTRY(*a, run=self.exchange, **kw)  # noqa: E731
        spy = lambda conn, prompt, *a, **kw: self.run_turn(conn, prompt, *a, **kw)  # noqa: E731
        with mock.patch.object(mcp_stdio, "stdio_entry", entry), mock.patch.object(cc.Connector, "run_turn", spy), \
                mock.patch("ag2_sparrow.connect_bridge.credential_env", lambda tf, aid: ({"AG2_DEVICE_ENV": tf}, "")), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(run_connector(self.work, once, flags), 0)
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
    def test_an_owner_thread_gets_the_agents_own_ag2_space_server_with_the_granted_tools(self):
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
        self.assertIn(mcp_stdio.ROOM_TOOLS_HINT, self.prompts[0], "the turn is told what the tools are for")
        self.assertEqual(self.grants[0]["launch"], mcp_stdio.launch_of(cfg), "and runs under a grant for it")
        saved = (self.work / "state" / "threads" / cc.channel_key(DM["channel"])).read_text().splitlines()
        self.assertEqual(saved[2], cc.OWNER_ONLY, "a new DM thread is kept owner-only")

    def test_an_owner_turn_on_a_shared_thread_runs_without_the_tools_the_grant_or_the_hint(self):
        now = time.time()
        write_task(self.work, "task-chat-r", "[[config]] owner in a room", channel="!r:s.space", mtime=now - 20)
        self.save_thread("dmshared-0001", DM["channel"], cc.SHARED)    # a DM thread a collaborator may join
        write_task(self.work, "task-chat-d", "[[history]] [[config]] owner in that DM", mtime=now - 10, **DM)
        self.serve(2)
        for t in ("task-chat-r", "task-chat-d"):
            cfg = config_of(result(self.work, t))
            self.assertNotIn("ag2-space", json.dumps(cfg), t)
        self.assertEqual(history_of(result(self.work, "task-chat-d"))[0], "dmshared-0001", "resumed, no tools")
        self.assertEqual(self.grants, [None, None])
        for prompt in self.prompts:
            self.assertNotIn(mcp_stdio.ROOM_TOOLS_HINT, prompt)
        self.assertEqual(self.runs, [], "no token exchange for a thread that gets no tools")
        saved = (self.work / "state" / "threads" / cc.channel_key("!r:s.space")).read_text().splitlines()
        self.assertEqual(saved[2], cc.SHARED, "an owner's room thread stays shared")

    def test_a_dm_thread_file_with_no_verifiable_class_gets_no_tools(self):
        for third in (None, "owner_only", ""):      # missing, garbled, empty class line
            with self.subTest(class_line=third):
                self.save_thread("legacy-0001", DM["channel"], third)
                tid = "task-chat-l%d" % len(self.prompts)
                write_task(self.work, tid, "[[config]] owner", **DM)
                self.serve(1)
                self.assertNotIn("ag2-space", json.dumps(config_of(result(self.work, tid))))
                self.assertIsNone(self.grants[-1])
                self.assertNotIn(mcp_stdio.ROOM_TOOLS_HINT, self.prompts[-1])
        self.assertEqual(self.runs, [])

    def test_a_collaborators_next_turn_cannot_see_the_owners_tool_result(self):
        now = time.time()
        write_task(self.work, "task-chat-o", "[[toolcall]] [[history]] [[config]] owner", mtime=now - 20, **DM)
        tid = "task-1792100000009"      # the gateway's collaborator turn, in the same channel
        write_text(self.work, tid, gateway_mid_task(tid, "[[history]] [[config]] collab", tier="team",
                                                    collaborator=True), mtime=now - 10)
        self.serve(2)
        owner_text, collab_text = result(self.work, "task-chat-o"), result(self.work, tid)
        owner_thread, owner_items = history_of(owner_text)
        self.assertIn("ag2-space", config_of(owner_text)["mcp_servers"])
        self.assertEqual([i["type"] for i in owner_items], ["mcpToolCall"])
        collab_thread, collab_items = history_of(collab_text)
        self.assertNotEqual(collab_thread, owner_thread, "the collaborator runs on its own thread")
        self.assertEqual(collab_items, [], "with no tool call or result in its history")
        self.assertNotIn("TOOL-RESULT", collab_text)
        self.assertNotIn("ag2-space", json.dumps(config_of(collab_text)))
        self.assertIsNone(self.grants[1])

    def test_no_collaborator_team_or_guest_thread_gets_the_tools(self):
        tid = "task-1792100000009"
        now = time.time()
        write_text(self.work, tid, gateway_mid_task(tid, "[[config]] collab", tier="team", collaborator=True),
                   mtime=now - 30)
        write_task(self.work, "task-chat-t", "[[config]] plain team", tier="team", channel="!t:s.space", mtime=now - 20)
        write_task(self.work, "task-chat-g", "[[config]] guest", tier="guest", channel="!g:s.space", mtime=now - 10)
        self.serve(3)
        self.assertIsNone(config_of(result(self.work, tid)), "the collaborator's thread: no config override at all")
        for t in ("task-chat-t", "task-chat-g"):
            cfg = config_of(result(self.work, t))
            self.assertEqual(cfg["mcp_servers"], {"owner-mcp": {"enabled": False}}, t)
            self.assertNotIn("ag2-space", json.dumps(cfg), t)
        self.assertEqual(self.runs, [], "no exchange for a thread a collaborator or guest runs on")

    def test_a_restricted_turn_after_an_owner_turn_in_the_same_room_runs_on_its_own_thread_without_it(self):
        now = time.time()
        write_task(self.work, "task-chat-o", "[[config]] owner", mtime=now - 20, **DM)
        write_task(self.work, "task-chat-g", "[[config]] guest", tier="guest", channel=DM["channel"], mtime=now - 10)
        self.serve(2)
        self.assertIn("ag2-space", config_of(result(self.work, "task-chat-o"))["mcp_servers"])
        self.assertNotIn("ag2-space", config_of(result(self.work, "task-chat-g"))["mcp_servers"])
        self.assertIn("ephemeral=True", result(self.work, "task-chat-g"))
        self.assertNotIn(mcp_stdio.ROOM_TOOLS_HINT, self.prompts[1], "no tools hint either")

    def test_a_resumed_thread_is_resumed_with_the_server(self):
        write_task(self.work, "task-chat-1", "[[config]] one", **DM)
        self.serve(1)
        thread = (self.work / "state" / "threads" / cc.channel_key(DM["channel"])).read_text().split()[0]
        write_task(self.work, "task-chat-2", "[[config]] two", **DM)
        self.serve(1)
        cfg = config_of(result(self.work, "task-chat-2"))
        self.assertEqual(cfg, self.expected_server(cfg))
        saved = self.work / "state" / "threads" / cc.channel_key(DM["channel"])
        self.assertEqual(saved.read_text().split()[0], thread)
        self.assertEqual(len(self.runs), 2, "one exchange per thread opened on a server, none per turn on a live one")

    def save_thread(self, thread, channel=DM["channel"], cls=cc.OWNER_ONLY):
        threads = self.work / "state" / "threads"
        threads.mkdir(parents=True, exist_ok=True)
        (threads / cc.channel_key(channel)).write_text(
            "%s\n%s\n" % (thread, channel) + ("%s\n" % cls if cls is not None else ""))

    def test_a_resume_refused_with_the_tools_keeps_the_same_conversation_without_them(self):
        self.save_thread("nomcp-0001")      # the stub refuses this resume only when the config adds mcp_servers
        write_task(self.work, "task-chat-1", "[[config]] owner", **DM)
        err = self.serve(1)
        self.assertTrue(result(self.work, "task-chat-1").rstrip().endswith(" config=null"), "runs without the tools")
        saved = (self.work / "state" / "threads" / cc.channel_key(DM["channel"])).read_text().split()[0]
        self.assertEqual(saved, "nomcp-0001", "the same conversation is kept, never replaced")
        self.assertIn("resuming the same thread without them", err)
        self.assertNotIn("starting a new thread", err)
        self.assertEqual(self.grants, [None], "a thread without the tools gets no grant")

    def test_a_resume_that_times_out_with_the_tools_keeps_the_same_conversation_without_them(self):
        self.save_thread("mcphang-0001")    # the stub never answers this resume while the config adds mcp_servers
        write_task(self.work, "task-chat-1", "[[config]] owner", **DM)
        err = self.serve(1, "--turn-timeout", "1")
        self.assertTrue(result(self.work, "task-chat-1").rstrip().endswith(" config=null"), "runs without the tools")
        saved = (self.work / "state" / "threads" / cc.channel_key(DM["channel"])).read_text().split()[0]
        self.assertEqual(saved, "mcphang-0001", "the same conversation is kept after the timeout")
        self.assertIn("refused or timed out", err)
        self.assertNotIn("starting a new thread", err)

    def test_a_resume_refused_with_and_without_the_tools_falls_back_to_a_new_thread(self):
        self.save_thread("stale-0001")
        write_task(self.work, "task-chat-1", "[[config]] owner", **DM)
        err = self.serve(1)
        cfg = config_of(result(self.work, "task-chat-1"))
        self.assertEqual(cfg, self.expected_server(cfg), "the new thread gets the tools")
        saved = (self.work / "state" / "threads" / cc.channel_key(DM["channel"])).read_text().split()[0]
        self.assertNotEqual(saved, "stale-0001")
        self.assertIn("resuming the same thread without them", err)
        self.assertIn("thread/resume failed, starting a new thread", err)

    def test_each_turn_runs_under_its_own_grant_naming_its_threads_launch_retired_when_it_ends(self):
        tid = "task-1792100000009"
        now = time.time()
        write_task(self.work, "task-chat-o", "[[config]] owner", mtime=now - 30, **DM)
        write_text(self.work, tid, gateway_mid_task(tid, "[[config]] collab", tier="team", collaborator=True),
                   mtime=now - 20)
        write_task(self.work, "task-chat-g", "[[config]] guest", tier="guest", channel="!g:s.space", mtime=now - 10)
        self.serve(3, "--allow-non-owner")
        owner, collab, guest = self.grants
        launch = mcp_stdio.launch_of(config_of(result(self.work, "task-chat-o")))
        self.assertEqual((owner["launch"], owner["tier"], set(owner["tools"])), (launch, "owner", mcp_auth.OWNER_TOOLS))
        self.assertIsNone(collab, "a collaborator's turn gets no grant until its rooms and actions are enforced")
        self.assertGreater(owner["expires"], now)
        self.assertIsNone(guest, "a restricted turn runs with no grant")
        grant = Path(self.state()) / mcp_stdio.GRANT_NAME
        self.assertFalse(grant.exists(), "no grant outlives its turn")

    def test_a_grant_left_by_a_run_that_died_is_retired_at_start(self):
        Path(self.state()).mkdir(parents=True)
        mcp_stdio.write_grant(self.state(), "old-launch", "owner", mcp_auth.OWNER_TOOLS, 3600)
        write_task(self.work, "task-chat-g", "[[config]] guest", tier="guest")
        self.serve(1, "--allow-non-owner")
        self.assertEqual(self.grants, [None])
        self.assertFalse((Path(self.state()) / mcp_stdio.GRANT_NAME).exists())

    def test_without_the_proxy_command_or_the_token_file_an_owner_thread_gets_nothing(self):
        write_task(self.work, "task-chat-1", "[[config]] no proxy", **DM)
        self.serve(1, proxy=None)
        self.assertTrue(result(self.work, "task-chat-1").rstrip().endswith(" config=null"))
        write_task(self.work, "task-chat-2", "[[config]] no token", channel="!b:s.space", kind="dm")
        err = self.serve(1, token=False)
        self.assertTrue(result(self.work, "task-chat-2").rstrip().endswith(" config=null"))
        self.assertIn("no --token-env-file", err)
        self.assertEqual(self.runs, [])

    def test_tools_only_when_no_collaborator_turn_can_write_the_grant(self):
        """A writable collaborator sandbox (workspace-write: its full write scope is not provable) turns them off."""
        for i, sandbox in enumerate(("danger-full-access", "workspace-write")):
            self.runs, self.grants, self.prompts = [], [], []
            write_task(self.work, "task-chat-%d" % i, "[[config]] owner", channel="!dm%d:s.space" % i, kind="dm")
            err = self.serve(1, "--sandbox", sandbox)
            self.assertTrue(result(self.work, "task-chat-%d" % i).rstrip().endswith(" config=null"), sandbox)
            self.assertEqual(err.count("ag2-space MCP tools off for this run"), 1, sandbox)
            self.assertIn("--sandbox %s" % sandbox, err)
            self.assertEqual((self.runs, self.grants), ([], [None]), "no exchange, no grant")
            self.assertNotIn(mcp_stdio.ROOM_TOOLS_HINT, self.prompts[0])
        write_task(self.work, "task-chat-ro", "[[config]] owner", **DM)
        err = self.serve(1, "--sandbox", "read-only")
        self.assertIn("ag2-space", json.dumps(config_of(result(self.work, "task-chat-ro"))))
        self.assertNotIn("tools off for this run", err)

    def test_the_predicate_trusts_only_a_read_only_or_refused_collaborator_turn(self):
        args = lambda sandbox: mock.Mock(sandbox=sandbox)  # noqa: E731
        self.assertEqual(cc.grant_protected(args("read-only")), (True, ""))
        for sandbox in ("workspace-write", "danger-full-access", None, "something-new"):
            ok, why = cc.grant_protected(args(sandbox))
            self.assertFalse(ok, sandbox)
            self.assertIn(str(sandbox), why)
        self.assertEqual(cc.grant_protected(args("danger-full-access"), None), (True, ""), "collaborators refused")
        read_only = task_io.COLLABORATOR_CAPABILITIES._replace(writes=False)
        self.assertEqual(cc.grant_protected(args("danger-full-access"), read_only), (True, ""))
        self.assertEqual(cc.COLLABORATOR_TURN, task_io.COLLABORATOR_CAPABILITIES, "this connector serves them")

    def test_a_failed_exchange_runs_the_turn_without_the_tools(self):
        self.desc = dict(self.desc, env_file="/other/agent.env")    # not the agent's own token file
        write_task(self.work, "task-chat-1", "[[config]] owner", **DM)
        err = self.serve(1)
        self.assertTrue(result(self.work, "task-chat-1").rstrip().endswith(" config=null"))
        self.assertIn("ag2-space MCP tools not offered: the token exchange printed no proxy descriptor", err)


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
                                             "--agent-id", AGENT, "--mcp-proxy-command", PROXY, *flags])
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

    def test_a_run_whose_collaborators_can_write_the_grant_offers_and_grants_nothing(self):
        c, calls = self.connector({"config/read": {"config": {"mcp_servers": {}}}}, "--sandbox", "workspace-write")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(c.room_tools(task_io.OWNER_CAPABILITIES, "/w"), {})
        self.assertEqual((calls, self.runs), ([], []), "no config read, no exchange")
        c.thread_id = "th-1"
        c.bind_launch(self.tools)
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

    tools = {"mcp_servers": {"ag2-space": {"env": {shim.LAUNCH_ENV: "l1"}}}}

    def test_a_collaborator_turn_that_would_land_on_a_thread_with_the_tools_gets_its_own(self):
        room = "!room:ag2.space"
        threads = Path(self.work) / "state" / "threads"
        threads.mkdir(parents=True, exist_ok=True)
        (threads / cc.channel_key(room)).write_text("th-tools\n%s\n%s\n" % (room, cc.SHARED))
        c, calls = self.connector({"thread/start": {"thread": {"id": "th-collab"}},
                                   "thread/resume": {"thread": {"id": "th-tools"}}})
        c.live[cc.channel_key(room)] = c.thread_id = "th-tools"
        c.bind_launch(self.tools)       # however it came about, that thread runs with the tools
        with contextlib.redirect_stderr(io.StringIO()):
            c.open_for({"channel_id": room, "access_tier": "team"}, task_io.COLLABORATOR_CAPABILITIES)
        self.assertEqual(c.thread_id, "th-collab")
        [(method, params)] = calls
        self.assertEqual(method, "thread/start")
        self.assertNotIn("ag2-space", json.dumps(params))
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

    def test_grant_env_set_but_empty_allows_nothing_and_unset_keeps_the_per_launch_grant(self):
        self.assertFalse(shim.grant_of({shim.GRANT_ENV: ""}).allows("room.list"))
        self.assertIsNone(shim.grant_of({}))
        self.assertTrue(shim.Names({"room.list"}).turn_ok("room.list"), "agy: its shim is per turn already")
        self.assertEqual(mcp_stdio.launch_of({"mcp_servers": {"ag2-space": {"env": {shim.LAUNCH_ENV: 7}}}}), "")
        self.assertEqual(mcp_stdio.launch_of(None), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
