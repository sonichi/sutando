#!/usr/bin/env python3
"""connectors.py mcp-add / mcp-status and the precheck hook for any remote MCP server.

- mcp-add registers a pending platform connection (the creating agent recorded), arms the same wait `card`
  arms, and prints a Connect card that names the connection by id only: no URL, host or credential.
- A server already connected arms nothing; one that exists already is reused, never created twice.
- Just in time: a gateway answer (station_find connect_required with mcp_connect, reauth_required) posts
  the card for the named connection; not_granted posts none and says what to tell the owner.
- The waiter resumes the original request once the connection is active, with no app read at all.
- The precheck hook names mcp-add for an MCP address in the message and after a gateway answer.

Run: python3 tests/connect-apps-mcp.test.py
"""
import importlib.util
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("connect_apps_cli_suite_mcp", ROOT / "tests" / "connect-apps-cli.test.py")
S = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(S)
connectors, ROOM, OWNER = S.connectors, S.ROOM, S.OWNER
cloud_auth = connectors.cloud_auth
_hspec = importlib.util.spec_from_file_location("connect_precheck_mcp", ROOT / "skills" / "connect-apps" / "hooks"
                                                / "connect-precheck.py")
hook = importlib.util.module_from_spec(_hspec)
_hspec.loader.exec_module(hook)

AGENT = "@owner-agent:ag2.space"
CID = "0b8f6c1e-2d3a-4b5c-8d9e-0f1a2b3c4d5e"
URL = "https://mcp.luma.com/mcp"
REAL_OWNER_DM_AGENT = connectors.owner_dm_agent


def row(status="pending", cid=CID, auth="oauth", slug="luma", host="mcp.luma.com"):
    return {"id": cid, "slug": slug, "host": host, "display_name": "Luma", "server_url": f"https://{host}/mcp",
            "auth_kind": auth, "status": status, "tools": [], "created_by_agent": AGENT}


class McpCloud(S.FakeCloud):
    """FakeCloud plus /api/mcp-connections; `statuses` pops one status per list read (the last one stays)."""

    def __init__(self, ws, rows=None, create=None, statuses=None, **kw):
        super().__init__(ws, **kw)
        self.rows = list(rows or [])
        self.create = create
        self.statuses = list(statuses or [])

    def post(self, path, body=None):
        if path != "/api/mcp-connections":
            return super().post(path, body)
        self.posts.append((path, body))
        if isinstance(self.create, Exception):
            raise self.create
        self.rows.append(self.create or row())
        return {"connection": self.rows[-1]}

    def get(self, path):
        if path == "/api/mcp-connections":
            self.paths.append(path)
            if self.statuses:
                status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
                for r in self.rows:
                    r["status"] = status
            return {"connections": self.rows}
        if path.startswith("/api/mcp-connections/"):
            self.paths.append(path)
            hit = next((r for r in self.rows if r["id"] == path.rsplit("/", 1)[1]), None)
            if hit is None:
                raise cloud_auth.CloudError(404, "not_found")
            return {"connection": hit}
        return super().get(path)


def add_argv(*target, task="task-abc", room=ROOM, request="list my Luma events", **extra):
    argv = ["mcp-add", *target, "--room", room, "--reply-to", "$evt1", "--task", task, "--owner-from-task",
            "--request", request]
    for k, v in extra.items():
        argv += [f"--{k.replace('_', '-')}", v]
    return argv


class Base(S.Base):
    def setUp(self):
        super().setUp()
        p = mock.patch.object(connectors, "owner_dm_agent",
                              lambda ws, owner, room: AGENT if (owner, room) == (OWNER, ROOM) else None)
        p.start()
        self.addCleanup(p.stop)

    def run_(self, argv, cloud):
        return S.run(self.ws, argv, cloud, spawn=self.spawn)

    def error_file(self, payload):
        p = self.ws / "gateway-answer.json"
        p.write_text(payload if isinstance(payload, str) else json.dumps(payload))
        return str(p)


class TestMcpAdd(Base):
    def test_a_new_server_gets_a_pending_connection_a_wait_and_a_card_with_only_its_id(self):
        cloud = McpCloud(self.ws)
        code, out = self.run_(add_argv(URL), cloud)
        self.assertEqual(code, 0, out)
        self.assertEqual(cloud.posts, [("/api/mcp-connections", {"url": URL, "created_by_agent": AGENT})])
        self.assertEqual(self.spawned, [out["wait_id"]])
        msg = out["message"]
        card = msg["extra_content"]["space.ag2.connector"]
        self.assertEqual(card, {"version": 1, "for": OWNER, "mcp": [{"connection_id": CID}]})
        self.assertNotIn("http", json.dumps(card))
        self.assertIsNone(connectors.connector_problem(msg["extra_content"], OWNER))
        self.assertIn("mcp.luma.com isn't connected yet", msg["body"])
        self.assertEqual((msg["reply_to"], msg["operation_id"]), ("$evt1", "task-abc:mcp-card"))
        marker = connectors.read_marker(self.ws, out["wait_id"])
        self.assertEqual((marker["toolkits"], marker["mcp"][0]["connection_id"], marker["request"]),
                         ([], CID, "list my Luma events"))
        self.assertNotIn("/api/connectors", cloud.paths, "an MCP wait never reads the app connections")

    def test_an_existing_connection_is_reused_and_a_connected_one_arms_nothing(self):
        exists = cloud_auth.CloudError(409, "already_exists", "", {"error": "already_exists", "id": CID})
        cloud = McpCloud(self.ws, rows=[row("reauth_required")], create=exists)
        code, out = self.run_(add_argv(URL), cloud)
        self.assertEqual(code, 0, out)
        self.assertEqual(len(cloud.rows), 1)
        self.assertIn("needs signing in again", out["message"]["body"])
        code, out = self.run_(add_argv(URL, task="task-abc"), McpCloud(self.ws, rows=[row("active")]))
        self.assertEqual((code, out["all_connected"], out["message"]), (0, True, None))

    def test_the_same_request_twice_reuses_its_wait(self):
        cloud = McpCloud(self.ws)
        _, first = self.run_(add_argv(URL), cloud)
        _, again = self.run_(add_argv("--connection", "luma"), cloud)
        self.assertEqual((again["wait_id"], again["reused"]), (first["wait_id"], True))
        self.assertEqual(len(connectors.list_markers(self.ws)), 1)

    def test_refusals_are_plain_and_arm_nothing(self):
        for code_, want in (("blocked_host", "mcp_refused"), ("not_mcp_server", "mcp_refused"),
                            ("upstream_unavailable", "mcp_unreachable")):
            cloud = McpCloud(self.ws, create=cloud_auth.CloudError(400, code_))
            code, out = self.run_(add_argv(URL), cloud)
            self.assertEqual((code, out["error"]), (2, want))
        code, out = self.run_(add_argv("http://mcp.luma.com"), McpCloud(self.ws))
        self.assertEqual((code, out["error"]), (2, "mcp_refused"))
        self.assertEqual((self.spawned, connectors.list_markers(self.ws)), ([], []))

    def test_only_the_owner_s_own_task_and_dm(self):
        code, out = self.run_(add_argv(URL, room="!team:ag2.space"), McpCloud(self.ws))
        self.assertEqual((code, out["error"]), (2, "not_owner_dm"))
        self.origin(task="task-team", access_tier="team")
        code, out = self.run_(add_argv(URL, task="task-team"), McpCloud(self.ws))
        self.assertEqual((code, out["error"]), (2, "not_owner_task"))


class TestJustInTime(Base):
    def test_station_find_connect_required_creates_the_connection_and_posts_the_card(self):
        answer = {"next_step": "connect_required",
                  "mcp_connect": {"host": "mcp.luma.com", "server_url": URL, "connection_id": None, "status": None}}
        cloud = McpCloud(self.ws)
        code, out = self.run_(add_argv(error_file=self.error_file({"content": [{"type": "text",
                                                                                "text": json.dumps(answer)}]})), cloud)
        self.assertEqual(code, 0, out)
        self.assertEqual(cloud.posts[0][1]["url"], URL)
        self.assertEqual(out["message"]["extra_content"]["space.ag2.connector"]["mcp"], [{"connection_id": CID}])

    def test_reauth_required_reuses_the_named_connection(self):
        answer = {"isError": True, "content": [{"type": "text", "text": "reauth_required: the sign-in expired"}],
                  "_meta": {"code": "reauth_required", "connection_id": CID, "slug": "luma", "host": "mcp.luma.com"}}
        cloud = McpCloud(self.ws, rows=[row("reauth_required")])
        code, out = self.run_(add_argv(error_file=self.error_file(answer)), cloud)
        self.assertEqual(code, 0, out)
        self.assertEqual(cloud.posts, [], "nothing new is created")
        self.assertEqual(out["mcp"][0]["connection_id"], CID)

    def test_not_granted_posts_no_card(self):
        answer = {"code": "not_granted", "connection_id": CID, "slug": "luma", "host": "mcp.luma.com"}
        code, out = self.run_(add_argv(error_file=self.error_file(answer)), McpCloud(self.ws, rows=[row("active")]))
        self.assertEqual((code, out["reason"], out["message"]), (1, "not_granted", None))
        self.assertIn("Settings → Integrations", out["say"])
        self.assertEqual(connectors.list_markers(self.ws), [])

    def test_the_hint_parser(self):
        h = connectors.mcp_hint("unknown tool: mcp-luma__list_events")
        self.assertIsNone(h, "a plain not-found is not a hint")
        h = connectors.mcp_hint(f"reauth_required: call to mcp-luma__list_events ({CID})")
        self.assertEqual((h["code"], h["slug"], h["connection_id"]), ("reauth_required", "luma", CID))
        h = connectors.mcp_hint(json.dumps({"code": "reauth_required", "connection_id": "not-a-uuid",
                                            "server_url": "http://x", "host": "mcp.luma.com"}))
        self.assertEqual((h["connection_id"], h["server_url"], h["host"]), (None, None, "mcp.luma.com"))
        self.assertIsNone(connectors.mcp_hint('{"next_step": "connect_required", "apps": []}'),
                          "composio's connect_required stays the app card's")

    def test_the_gateway_s_own_shapes(self):
        call = {"isError": True, "content": [{"type": "text", "text": f"not_granted: ask the owner. connection_id={CID}"}],
                "_meta": {"space.ag2/connect": {"code": "not_granted", "connection_id": CID, "slug": "luma",
                                                "host": "mcp.luma.com", "status": "active"}}}
        h = connectors.mcp_hint(json.dumps(call))
        self.assertEqual((h["code"], h["connection_id"], h["host"]), ("not_granted", CID, "mcp.luma.com"))
        text_only = connectors.mcp_hint(f"reauth_required: the sign-in for mcp.luma.com has expired. connection_id={CID}")
        self.assertEqual((text_only["code"], text_only["connection_id"]), ("reauth_required", CID))
        found = {"next_step": "not_granted", "mcp_connect": {"host": "mcp.luma.com", "server_url": URL,
                                                             "connection_id": CID, "status": "active"}}
        self.assertEqual(connectors.mcp_hint(json.dumps(found))["code"], "not_granted")
        pending = {"next_step": "connect_required", "mcp_connect": {"host": "mcp.luma.com", "server_url": URL,
                                                                    "connection_id": CID, "status": "reauth_required"}}
        h = connectors.mcp_hint(json.dumps(pending))
        self.assertEqual((h["code"], h["connection_id"], h["server_url"]), ("connect_required", CID, URL))

    def test_the_resume_path_answers_the_original_request_after_sign_in(self):
        cloud = McpCloud(self.ws)
        _, out = self.run_(add_argv(URL), cloud)
        waiter = McpCloud(self.ws, rows=[row()], statuses=["pending", "pending", "active"])
        outcome = connectors.run_waiter(self.ws, out["wait_id"], waiter, sleep=lambda s: None)
        self.assertEqual(outcome, "connected")
        self.assertNotIn("/api/connectors", waiter.paths)
        resume = (self.ws / "tasks" / f"task-connect-{out['wait_id']}.txt").read_text()
        self.assertIn("list my Luma events", resume)
        self.assertIn("mcp.luma.com is now connected", resume)
        self.assertIn('station_find {"tool": "mcp-luma"}', resume)
        self.assertNotIn("composio_exec", resume)
        self.assertIsNone(connectors.read_marker(self.ws, out["wait_id"]), "claimed exactly once")

    def test_owner_says_done_claims_the_mcp_wait(self):
        _, out = self.run_(add_argv(URL), McpCloud(self.ws))
        code, claimed = S.run(self.ws, ["claim", ROOM], McpCloud(self.ws, rows=[row("active")]))
        self.assertEqual((code, [c["wait_id"] for c in claimed["claimed"]]), (0, [out["wait_id"]]))

    def test_an_app_card_in_the_same_task_never_swallows_the_mcp_wait(self):
        _, mcp_out = self.run_(add_argv(URL), McpCloud(self.ws))
        code, out = S.run(self.ws, S.card_argv("googlecalendar"), McpCloud(self.ws), spawn=self.spawn)
        self.assertEqual(code, 0, out)
        ids = {m["wait_id"] for m in connectors.list_markers(self.ws)}
        self.assertIn(mcp_out["wait_id"], ids)
        self.assertEqual(len(ids), 2)


class TestCardShape(unittest.TestCase):
    def test_connector_problem(self):
        ok = {"space.ag2.connector": {"version": 1, "for": OWNER, "mcp": [{"connection_id": CID}]}}
        self.assertIsNone(connectors.connector_problem(ok, OWNER))
        both = {"space.ag2.connector": {"version": 1, "for": OWNER, "toolkits": [{"slug": "gmail"}],
                                        "mcp": [{"connection_id": CID}]}}
        self.assertIsNone(connectors.connector_problem(both, OWNER))
        bad = [({"mcp": [{"connection_id": CID, "url": URL}]}, "bad_mcp"),
               ({"mcp": [{"connection_id": "x"}]}, "bad_mcp"),
               ({"mcp": [{"connection_id": CID}] * 4}, "bad_mcp"),
               ({"mcp": []}, "bad_toolkits"),
               ({"mcp": [{"connection_id": CID}], "mode": "switch"}, "bad_mode")]
        for extra, want in bad:
            content = {"space.ag2.connector": {"version": 1, "for": OWNER, **extra}}
            self.assertEqual(connectors.connector_problem(content, OWNER), want, extra)


class TestStatus(Base):
    def test_mcp_status(self):
        cloud = McpCloud(self.ws, rows=[row("active"), row("pending", cid="1" + CID[1:], slug="x", host="mcp.x.io")])
        code, out = self.run_(["mcp-status"], cloud)
        self.assertEqual((code, [c["slug"] for c in out["connections"]]), (0, ["luma", "x"]))
        self.assertNotIn("server_url", json.dumps(out))
        self.assertEqual(self.run_(["mcp-status", "mcp.luma.com"], cloud)[0], 0)
        self.assertEqual(self.run_(["mcp-status", "x"], cloud)[0], 1)


class TestPrecheck(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name)
        (self.ws / "tasks").mkdir()
        (self.ws / "state").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def task(self, text, kind="dm"):
        p = self.ws / "tasks" / "task-1.txt"
        p.write_text("\n".join(["id: task-1", "source: ag2space", f"channel_id: {ROOM}", f"task: {text}",
                                f"channel_kind: {kind}", "source_message_id: $evt1", f"user_id: {OWNER}",
                                "access_tier: owner"]) + "\n")
        return p

    def test_an_mcp_address_in_the_message_names_mcp_add(self):
        p = self.task("connect https://mcp.luma.com please")
        line = hook.handle({"session_id": "s1", "hook_event_name": "PreToolUse", "tool_name": "Read",
                            "tool_input": {"file_path": str(p)}}, now=1.0, table=[])
        self.assertIn("mcp_server=https://mcp.luma.com", line)
        self.assertIn("mcp-add 'https://mcp.luma.com'", line)
        self.assertEqual(hook.mcp_urls("see https://example.com/docs"), [])
        self.assertEqual(hook.mcp_urls("add the mcp server https://tools.example.com/v1."), ["https://tools.example.com/v1"])
        self.task("connect https://mcp.luma.com", kind="room")
        line = hook.handle({"session_id": "s2", "hook_event_name": "PreToolUse", "tool_name": "Read",
                            "tool_input": {"file_path": str(p)}}, now=1.0, table=[])
        self.assertIn("only to the owner's DM", line)

    def test_a_gateway_answer_after_a_station_call_names_the_card_once(self):
        p = self.task("what's on my Luma calendar")
        hook.handle({"session_id": "s1", "hook_event_name": "PreToolUse", "tool_name": "Read",
                     "tool_input": {"file_path": str(p)}}, now=1.0, table=[])
        resp = {"isError": True, "content": [{"type": "text", "text": "reauth_required: expired"}],
                "_meta": {"code": "reauth_required", "connection_id": CID, "slug": "luma", "host": "mcp.luma.com"}}
        payload = {"session_id": "s1", "hook_event_name": "PostToolUse",
                   "tool_name": "mcp__sutando-station__station_call", "tool_input": {"tool": "mcp-luma__list"},
                   "tool_response": resp}
        with mock.patch.object(hook, "workspace_for", lambda _p: self.ws):
            line = hook.handle(payload, now=2.0, table=[])
            self.assertIn(f"mcp-add --connection '{CID}'", line)
            self.assertIn("--task task-1", line)
            self.assertIsNone(hook.handle(payload, now=3.0, table=[]), "once per server per task")
            payload["tool_response"] = {"code": "not_granted", "connection_id": CID, "host": "mcp.luma.com"}
            line = hook.handle(payload, now=4.0, table=[])
            self.assertIn("not for this agent", line)
            self.assertNotIn("mcp-add", line)
            payload["tool_name"] = "Bash"
            self.assertIsNone(hook.handle(payload, now=5.0, table=[]))


class TestEdges(Base):
    def test_cloud_mcp_connection_reads_one_row(self):
        answers = {"/api/mcp-connections/" + CID: {"connection": row()}}

        def request(base, token, method, path, body=None):
            if path in answers:
                return answers[path]
            raise cloud_auth.CloudError(404 if "missing" not in path else 500, "not_found")
        cloud = connectors.Cloud(self.ws, read_auth=lambda _ws: ("https://sutando.ag2.space", "sutk_t"), request=request)
        self.assertEqual(cloud.mcp_connection(CID)["id"], CID)
        self.assertIsNone(cloud.mcp_connection("not-an-id"))
        self.assertIsNone(cloud.mcp_connection("1" + CID[1:]))
        answers["/api/mcp-connections/" + "2" + CID[1:]] = {"connection": "x"}
        self.assertIsNone(cloud.mcp_connection("2" + CID[1:]))
        request_500 = lambda *a, **k: (_ for _ in ()).throw(cloud_auth.CloudError(500, "boom"))
        with self.assertRaises(cloud_auth.CloudError):
            connectors.Cloud(self.ws, read_auth=lambda _ws: ("https://sutando.ag2.space", "sutk_t"),
                             request=request_500).mcp_connection(CID)

    def test_hint_skips_broken_json_and_find_takes_a_url(self):
        h = connectors.mcp_hint('{broken {"code": "reauth_required", "connection_id": "%s", "slug": "luma"}' % CID)
        self.assertEqual(h["connection_id"], CID)
        rows = [row(), row("disconnected", cid="1" + CID[1:], host="mcp.gone.io")]
        self.assertEqual(connectors.find_mcp(rows, "https://MCP.luma.com/mcp")["id"], CID)
        self.assertIsNone(connectors.find_mcp(rows, "mcp.gone.io"))

    def test_owner_dm_agent_reads_this_machine_s_rows(self):
        import connections
        rows = [{"instance": "w", "owner_mxid": OWNER, "worker": "w1", "agent_mxid": "@w:ag2.space"},
                {"instance": "x", "owner_mxid": OWNER, "agent_mxid": "bad"},
                {"instance": "a", "owner_mxid": OWNER, "agent_mxid": AGENT}]
        with mock.patch.object(connections, "read_rows", lambda ws=None: rows), \
                mock.patch.object(connections, "owner_dm", lambda r, ws=None: ROOM):
            self.assertEqual(REAL_OWNER_DM_AGENT(self.ws, OWNER, ROOM), AGENT)
            self.assertIsNone(REAL_OWNER_DM_AGENT(self.ws, "@x:ag2.space", ROOM))

    def test_create_refusals_and_odd_answers(self):
        cases = [
            (cloud_auth.CloudError(409, "already_exists", "", {"id": CID}), None),
            (cloud_auth.CloudError(422, "pkce_unsupported", "", {"message": "No PKCE."}), "mcp_refused"),
            (cloud_auth.CloudError(404, "not_found"), "unsupported"),
            (cloud_auth.CloudError(500, "boom"), "cloud_error"),
        ]
        for exc, want in cases:
            cloud = McpCloud(self.ws, create=exc)
            if want is None:
                cloud.rows = [row()]
                cloud.get = (lambda c: (lambda p: {"connections": []} if p == "/api/mcp-connections"
                                        else McpCloud.get(c, p)))(cloud)
            code, out = self.run_(add_argv(URL, task="task-abc"), cloud)
            if want is None:
                self.assertEqual(code, 0, out)
            else:
                self.assertEqual((code, out["error"]), (2, want), exc)
        cloud = McpCloud(self.ws, create={"id": "nope"})
        code, out = self.run_(add_argv("https://mcp.other.io"), cloud)
        self.assertEqual((code, out["error"]), (2, "cloud_error"))

    def test_argument_gates(self):
        argv = [a for a in add_argv(URL) if a != "--owner-from-task"] + ["--owner", "@someone:ag2.space"]
        self.assertEqual(self.run_(argv, McpCloud(self.ws))[1]["error"], "not_owner_task")
        argv = [a for a in add_argv(URL) if a != "--owner-from-task"] + ["--owner", OWNER]
        self.assertEqual(self.run_(argv, McpCloud(self.ws))[0], 0)
        argv = ["mcp-add", "--room", ROOM, "--reply-to", "$e", "--task", "task-abc", "--owner-from-task",
                "--request-file", "-", "--error-file", "-"]
        self.assertEqual(self.run_(argv, McpCloud(self.ws))[1]["error"], "invalid_arguments")
        code, out = self.run_(add_argv(error_file=self.error_file("rate limited")), McpCloud(self.ws))
        self.assertEqual((code, out["reason"]), (1, "not_an_mcp_answer"))
        code, out = self.run_(add_argv("--connection", "nothing"), McpCloud(self.ws))
        self.assertEqual((code, out["error"]), (2, "no_such_connection"))
        self.assertEqual(self.run_(add_argv(URL), McpCloud(self.ws, token=None))[1]["error"], "not_signed_in")
        code, out = self.run_(add_argv("https://" + "a" * 2100), McpCloud(self.ws))
        self.assertEqual((code, out["error"]), (2, "mcp_refused"))

    def test_a_removed_connection_and_another_account(self):
        cloud = McpCloud(self.ws, rows=[row("disconnected")])
        cloud.get = (lambda c: (lambda p: {"connection": row("disconnected")} if p.endswith(CID)
                                else McpCloud.get(c, p)))(cloud)
        with mock.patch.object(connectors, "find_mcp", lambda rows, key: row("disconnected")):
            code, out = self.run_(add_argv("--connection", CID), cloud)
        self.assertEqual((code, out["error"]), (2, "no_such_connection"))
        changed = {"wait_id": None, "reason": "account_changed"}
        with mock.patch.object(connectors, "station_account_changed", lambda *a: changed):
            code, out = self.run_(add_argv(URL), McpCloud(self.ws))
        self.assertEqual((code, out["reason"], out["message"]), (1, "account_changed", None))

    def test_a_card_the_client_would_refuse_becomes_text(self):
        with mock.patch.object(connectors, "connector_problem", lambda *a: "bad_mcp"):
            code, out = self.run_(add_argv(URL), McpCloud(self.ws))
        self.assertEqual((code, out["card_problem"]), (0, "bad_mcp"))
        self.assertNotIn("extra_content", out["message"])

    def test_another_task_asking_the_same_is_folded_in_and_a_failed_write_releases_it(self):
        self.origin(task="task-two")
        _, first = self.run_(add_argv(URL), McpCloud(self.ws, rows=[row()]))
        _, second = self.run_(add_argv("--connection", CID, task="task-two", request="and tomorrow"),
                              McpCloud(self.ws, rows=[row()]))
        self.assertEqual(second["superseded"], [first["wait_id"]])
        self.assertIn("list my Luma events", connectors.read_marker(self.ws, second["wait_id"])["request"])
        self.origin(task="task-three")
        with mock.patch.object(connectors, "write_marker", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                self.run_(add_argv("--connection", CID, task="task-three"), McpCloud(self.ws, rows=[row()]))
        self.assertIsNotNone(connectors.read_marker(self.ws, second["wait_id"]), "released back")


class TestPrecheckEdges(TestPrecheck):
    def test_non_owner_and_shared_room_lines(self):
        fields = {"source": "slack", "access_tier": "owner", "source_message_id": "$e"}
        self.assertIn("no card", hook.mcp_line(["https://mcp.luma.com"], fields, "task-1"))
        hint = {"code": "reauth_required", "connection_id": None, "slug": None, "host": "mcp.luma.com",
                "server_url": None}
        self.assertIn("No card from here", hook.jit_line(hint, fields, "task-1"))
        owner = {"source": "ag2space", "access_tier": "owner", "source_message_id": "$e", "channel_kind": "dm"}
        self.assertIn("mcp-add 'https://mcp.luma.com'", hook.jit_line(hint, owner, "task-1"))

    def test_tool_results_that_name_no_task_or_no_server(self):
        base = {"session_id": "s9", "hook_event_name": "PostToolUse",
                "tool_name": "mcp__sutando-station__station_call", "tool_input": {}}
        with mock.patch.object(hook, "workspace_for", lambda _p: self.ws):
            self.assertIsNone(hook.handle({**base, "tool_response": "fine"}, now=1.0, table=[]))
            self.assertIsNone(hook.handle({**base, "tool_response": "reauth_required somewhere"}, now=1.0, table=[]))
            resp = {"code": "reauth_required", "connection_id": CID, "host": "mcp.luma.com"}
            self.assertIsNone(hook.handle({**base, "tool_response": resp}, now=1.0, table=[]), "no task yet")
            (self.ws / "state" / hook.SESSIONS_NAME).write_text(json.dumps(
                {"version": 1, "sessions": {"s9": {"ts": 1, "tasks": {"task-gone": ["PreToolUse"]}}}}))
            self.assertIsNone(hook.handle({**base, "tool_response": resp}, now=1.0, table=[]), "task file gone")


if __name__ == "__main__":
    unittest.main()
