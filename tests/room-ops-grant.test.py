#!/usr/bin/env python3
"""`room_ops.py grant`: a change to room members' access goes through the member-access Actions.

The policy is read with `room.member_access.read` and the change is sent with
`room.member_access.set`, carrying the read's `event_id`. A change held for the room owner's
approval is reported as waiting and exits 0; a refusal carries the server's reason and any ids
to add; a server without the Actions is reported as such. The room's policy state is never
written directly, and the Action allow-list admits exactly those two names beside room.commons.*.

The connections record, the vault, the task files and the server are fixtures; no network.

Run: python3 tests/room-ops-grant.test.py
"""
from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ(SUTANDO_SUPPRESS_CCD_FALLBACK_BANNER="1")

import contextlib
import io
import json
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "skills" / "agent-room-ops")]

_FAKE_VI = types.ModuleType("vault_intercept")


def _no_vault(var):
    raise KeyError(var)


_FAKE_VI.get_vault_key = _no_vault
sys.modules["vault_intercept"] = _FAKE_VI

import action
import connections as C  # noqa: E402
import grant
import room_ops

SERVER = "alpha-fixture.net"
RELAY = f"https://chat.{SERVER}/relay"
MINT = f"https://chat.{SERVER}/api/v1/mcp/agent-access-tokens"
MCP = f"https://mcp.{SERVER}/mcp"
ROOM = f"!members:{SERVER}"
OWN_AGENT, OWNER = f"@helper:{SERVER}", f"@owner:{SERVER}"
MEMBER, OTHER_ID, GONE = f"@member:{SERVER}", f"@member-phone:{SERVER}", f"@gone:{SERVER}"
W = "7c700e11" + "0" * 24
OWN = C.worker_instance_for(SERVER, W)
SECRET, MINTED = "own-secret-0002", "minted-delegation-0003"
READ, SET = "room.member_access.read", "room.member_access.set"


def _error(code, message, suggested_action="", recoverable=False, **details):
    """The server's error envelope as a tool error; a refusal's details carry its reason."""
    body = {"code": code, "message": message, "recoverable": recoverable,
            "suggested_action": suggested_action, "correlation_id": "c0ffee"}
    if details:
        body["details"] = {"dispatch_state": "dispatched_failed", **details}
    return {"isError": True, "content": [{"type": "text", "text": json.dumps(body)}]}


class FakeServer:
    """The relay, the mint and the MCP endpoint, with the member-access Actions' answers."""

    def __init__(self, mode="held", event_id="$policy-1", absent=False):
        self.calls, self.mode, self.event_id, self.absent = [], mode, event_id, absent

    def __call__(self, method, url, *, bearer="", payload=None, headers=None, **_):
        self.calls.append({"method": method, "url": url, "payload": payload})
        if url == RELAY + "/v1/mcp/discovery":
            return 200, {}, {"mint_url": MINT, "mcp_url": MCP}
        if url == MINT:
            return 200, {}, {"access_token": MINTED}
        if url != MCP or bearer != MINTED:
            return 401, {}, {}
        return 200, {}, {"jsonrpc": "2.0", "id": 1, "result": self.tool(payload["params"])}

    def tool(self, params):
        args = params["arguments"]
        if self.absent:
            return _error("NOT_FOUND", "Action is not available in this context",
                          "search the selected room's Actions", recoverable=True)
        if self.mode == "no_room":
            return _error("NOT_FOUND", "room is not available", recoverable=True)
        if params["name"] == "room.action.read":
            return {"structuredContent": {
                "status": "completed", "action": READ, "correlation_id": "c0ffee", "next_action": "none",
                "result": {"event_id": self.event_id, "tiers": {GONE: "guest"}, "default_tier": "none",
                           "authoritative": True, "others": "no access", "editable": True,
                           "required_power_level": 50}}}
        if self.mode == "identity":
            return _error("FORBIDDEN", "this member has other ids in this room, and a change names "
                          "every one of them with the same tier",
                          f"send the same tier for these too: {OTHER_ID}",
                          reason="identity_not_whole", members=[OTHER_ID])
        if self.mode == "own":
            return _error("FORBIDDEN", "an agent does not set its own tier or its owner's",
                          f"leave these out: {OWNER}", reason="own_or_owner_entry", members=[OWNER])
        if self.mode == "room_only_limits":
            return _error("FORBIDDEN", "this room does not grant tiers, it only limits what each agent gives",
                          "ask a person to make this change, signed in to their own client",
                          reason="room_only_limits")
        if self.mode == "stale":
            return _error("CONFLICT", "member access in this room changed after it was read",
                          f"call {READ} again and rebuild the change", recoverable=True)
        if self.mode == "done":
            return {"structuredContent": {
                "status": "completed", "action": SET, "correlation_id": "c0ffee", "next_action": "none",
                "result": {"event_id": "$policy-2", "previous_event_id": self.event_id,
                           "changed": ["Member"], "tiers": {MEMBER: "team"}}}}
        return {"structuredContent": {
            "status": "approval_required", "action": SET, "correlation_id": "c0ffee", "result": None,
            "next_action": "inspect_approval",
            "operation": {"operation_id": args["operation_id"], "status": "pending"},
            "approval": {"approval_id": "ap-1", "status": "pending"},
            "authority": {"kind": "approval", "approval_id": "ap-1"}}}

    def sent(self, tool):
        return [c["payload"]["params"]["arguments"] for c in self.calls
                if c["url"] == MCP and c["payload"]["params"]["name"] == tool]


class FakeVault:
    def get(self, key):
        return {C.token_ref_for(OWN): f"{RELAY}|{SECRET}"}[key]


class Base(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="room-ops-grant-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.ws = self.root / "workspace"
        (self.ws / "state").mkdir(parents=True)
        (self.ws / "tasks").mkdir()
        (self.root / "config" / "channels").mkdir(parents=True)
        C.record_path(self.ws).write_text(json.dumps({"schema_version": C.SCHEMA_VERSION, "connections": [{
            "server": SERVER, "instance": OWN, "gateway_url": RELAY, "token_ref": C.token_ref_for(OWN),
            "primary": False, "added_by": "owner", "added_at": "2026-10-01T00:00:00Z", "verified": True,
            "server_source": "identity", "agent_mxid": OWN_AGENT, "worker": W}]}))
        patcher = mock.patch.dict("os.environ", {"CLAUDE_CONFIG_DIR": str(self.root / "config")})
        patcher.start()
        self.addCleanup(patcher.stop)
        # Any direct room write from this command would go through here.
        raw = mock.patch("_gateway.http_json", side_effect=AssertionError("a direct room write was attempted"))
        raw.start()
        self.addCleanup(raw.stop)
        self.server = FakeServer()

    def task(self):
        path = self.ws / "tasks" / "task-1.txt"
        path.write_text("\n".join(("id: task-1", "source: ag2space", f"channel_id: {ROOM}",
                                   f"user_id: {OWNER}", "task: let the member work with you", "")),
                        encoding="utf-8")
        return path

    def grant(self, tiers=None, **kw):
        if "task_file" not in kw:
            kw.setdefault("no_task", True)
        return grant.set_member_access(ROOM, tiers or {MEMBER: "team"}, workspace=self.ws,
                                       environ={C.SESSION_WORKER_ENV: W}, vault=FakeVault(),
                                       request=self.server, **kw)

    def assert_only_actions_were_called(self):
        self.assertEqual({c["url"] for c in self.calls()} - {RELAY + "/v1/mcp/discovery", MINT, MCP}, set())

    def calls(self):
        return self.server.calls


class ReadThenSet(Base):
    def test_the_set_carries_the_event_id_the_read_returned(self):
        res = self.grant({MEMBER: "team", GONE: None}, task_file=self.task(), operation_id="op-7")
        self.assertEqual(self.server.sent("room.action.read"),
                         [{"room_id": ROOM, "action": READ, "arguments": {}}])
        self.assertEqual(self.server.sent("room.action.execute"), [{
            "room_id": ROOM, "action": SET, "operation_id": "op-7", "asked_by": OWNER,
            "arguments": {"expected_event_id": "$policy-1", "tiers": {MEMBER: "team", GONE: None}}}])
        self.assertEqual(res["acting_as"], OWN_AGENT)
        self.assert_only_actions_were_called()

    def test_a_room_with_no_policy_yet_sends_a_null_event_id(self):
        self.server = FakeServer(event_id=None)
        self.grant()
        self.assertIsNone(self.server.sent("room.action.execute")[0]["arguments"]["expected_event_id"])

    def test_a_completed_change_is_done(self):
        self.server = FakeServer(mode="done")
        res = self.grant()
        self.assertEqual((res["ok"], res["state"]), (True, "done"))
        self.assertEqual(res["result"]["event_id"], "$policy-2")

    def test_a_change_that_names_nobody_it_is_for_sends_nothing(self):
        res = grant.set_member_access(ROOM, {MEMBER: "team"}, request=self.server)
        self.assertEqual((res["ok"], res["state"]), (False, "not_sent"))
        self.assertEqual(self.calls(), [])


class Held(Base):
    def test_a_held_change_is_waiting_for_the_owner_and_is_sent_once(self):
        res = self.grant()
        self.assertEqual((res["ok"], res["state"], res["applied"], res["waiting_for"]),
                         (True, "held", False, "owner_approval"))
        self.assertEqual(res["approval_id"], "ap-1")
        self.assertIn("waiting for the room owner's approval", res["reason"])
        self.assertEqual(len(self.server.sent("room.action.execute")), 1)
        self.assert_only_actions_were_called()


class Refusal(Base):
    def test_a_refusal_carries_the_reason_and_the_ids_to_add(self):
        self.server = FakeServer(mode="identity")
        res = self.grant()
        self.assertEqual((res["ok"], res["state"], res["code"]), (False, "refused", "identity_not_whole"))
        self.assertIn("other ids in this room", res["reason"])
        self.assertEqual(res["add_ids"], [OTHER_ID])
        self.assertIn(OTHER_ID, res["suggested_action"])
        self.assertEqual(len(self.server.sent("room.action.execute")), 1)
        self.assert_only_actions_were_called()

    def test_a_refusal_without_ids_carries_its_code(self):
        self.server = FakeServer(mode="room_only_limits")
        res = self.grant()
        self.assertEqual((res["ok"], res["code"]), (False, "room_only_limits"))
        self.assertNotIn("add_ids", res)

    def test_ids_a_refusal_says_to_leave_out_are_not_ids_to_add(self):
        self.server = FakeServer(mode="own")
        res = self.grant({OWNER: "team"})
        self.assertEqual((res["ok"], res["code"]), (False, "own_or_owner_entry"))
        self.assertEqual(res["details"]["members"], [OWNER])
        self.assertNotIn("add_ids", res)

    def test_a_policy_changed_since_the_read_is_a_refusal_not_a_retry(self):
        self.server = FakeServer(mode="stale")
        res = self.grant()
        self.assertEqual((res["ok"], res["state"], res["code"]), (False, "refused", "CONFLICT"))
        self.assertEqual(len(self.server.sent("room.action.read")), 1)
        self.assertEqual(len(self.server.sent("room.action.execute")), 1)


class Unavailable(Base):
    def test_a_server_without_the_action_fails_plainly_and_writes_nothing(self):
        self.server = FakeServer(absent=True)
        res = self.grant()
        self.assertEqual((res["ok"], res["state"]), (False, "unavailable"))
        self.assertIn("does not have the member-access Action yet", res["reason"])
        self.assertEqual(self.server.sent("room.action.execute"), [])
        self.assert_only_actions_were_called()

    def test_a_room_that_is_not_found_is_not_reported_as_a_missing_action(self):
        self.server = FakeServer(mode="no_room")
        res = self.grant()
        self.assertEqual((res["ok"], res["state"], res["code"]), (False, "refused", "NOT_FOUND"))
        self.assertIn("room is not available", res["reason"])

    def test_the_module_has_no_direct_state_write(self):
        source = (ROOT / "skills" / "agent-room-ops" / "grant.py").read_text(encoding="utf-8")
        for gone in ("space.ag2.policy", "http_json", '"op"', "get_state"):
            self.assertNotIn(gone, source)


class AllowList(Base):
    def test_exactly_the_two_member_access_actions_are_added(self):
        self.assertEqual(action.MEMBER_ACCESS_ACTIONS, {READ, SET})
        for name in (READ, SET, "room.commons.pages.create"):
            self.assertTrue(action.sendable(name), name)
        for name in ("room.member_access", "room.member_access.", "room.member_access.delete",
                     "room.member_access.set.all", "room.member_accessx.set", "xroom.member_access.set",
                     "room.member_access.set\n", "room.agent_policy.set", "room.state.write",
                     "room.message.send", "", None):
            self.assertFalse(action.sendable(name), name)

    def test_another_member_access_name_is_refused_before_any_request(self):
        res = action.run("execute", ROOM, "room.member_access.delete", {}, no_task=True, workspace=self.ws,
                         environ={C.SESSION_WORKER_ENV: W}, vault=FakeVault(), request=self.server)
        self.assertEqual((res["ok"], res["state"]), (False, "not_sent"))
        self.assertEqual(self.calls(), [])


class Arguments(unittest.TestCase):
    def test_tiers_and_removals_become_one_map(self):
        self.assertEqual(grant.build_tiers([f"{MEMBER}=team", f"{OWNER}= none"], [GONE]),
                         {MEMBER: "team", OWNER: "none", GONE: None})

    def test_bad_input_is_rejected(self):
        for pairs, revoke in (([f"{MEMBER}=owner"], None), ([MEMBER], None), (["=team"], None), (None, None),
                              ([f"{MEMBER}=team"], [MEMBER]), (None, [" "])):
            with self.assertRaises(ValueError):
                grant.build_tiers(pairs, revoke)


class Cli(unittest.TestCase):
    def cli(self, *argv, result=None):
        out = io.StringIO()
        with mock.patch.object(grant, "set_member_access", return_value=result or {}) as called, \
                contextlib.redirect_stdout(out):
            rc = room_ops._main(list(argv))
        return rc, json.loads(out.getvalue()), called

    def test_a_held_change_exits_zero_with_its_state(self):
        rc, printed, called = self.cli("grant", ROOM, "--tier", f"{MEMBER}=team", "--revoke", GONE, "--no-task",
                                       result={"ok": True, "state": "held", "applied": False})
        self.assertEqual((rc, printed["state"]), (0, "held"))
        called.assert_called_once_with(ROOM, {MEMBER: "team", GONE: None}, task_file=None, no_task=True,
                                       agent_mxid=mock.ANY, operation_id=None)

    def test_an_unfinished_change_exits_nonzero(self):
        rc, printed, _ = self.cli("grant", ROOM, "--tier", f"{MEMBER}=guest", "--no-task",
                                  result={"ok": False, "state": "unavailable", "reason": "x"})
        self.assertEqual((rc, printed["state"]), (1, "unavailable"))

    def test_a_bad_tier_sends_nothing(self):
        rc, printed, called = self.cli("grant", ROOM, "--tier", f"{MEMBER}=owner", "--no-task")
        self.assertEqual((rc, printed["state"]), (1, "not_sent"))
        called.assert_not_called()

    def test_capabilities_names_the_two_actions(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            room_ops._main(["capabilities"])
        self.assertEqual(json.loads(out.getvalue())["action"]["member_access_actions"], [READ, SET])


if __name__ == "__main__":
    unittest.main()
