#!/usr/bin/env python3
"""A notice for the owner alone reaches the owner's DM of its own connection, or nobody.

The idle-surface notice is queued by the real producer (`owner_notice.notify`) and drained by
the real gateway drain (`_post_proactive`) against a fake gateway that answers the registry,
room members and room messages. Every workspace records the owner as last active in a shared,
unbound room: the place a destination inferred from activity would be.

  a) the room gate names no room unless the caller does; the notice goes to the DM, not the room
  b) no owner DM known      -> nothing queued or posted, the key is not surfaced
  c) the roster read right before the send must be complete and exactly the agent and its
     owner: another member, an extra member, a missing owner, a malformed row, a partial
     answer, a failed read and an unreadable owner each hold the send
  d) the roster changes between the outbox claim and the send -> nothing posted
  e) a valid owner DM       -> posted once; surfaced only after the receipt, then quiet
  f) two connections with different owners -> each notice only in its own owner's DM; a
     notice another connection picks up, and one whose connection is relinked to another
     owner between queue and send, is held on every pass
  g) receipts: an unknown outcome and a lost receipt are held on every pass and never queued
     again; a run that died before its file was written resumes the same name; only a
     receipt that says nothing was delivered lets the next run queue anew
  o) a note from a watched room (skills/room-observe) goes this way, and is over only on the receipt

Loads src/remote-gateway-bridge.py in-process with an isolated workspace and a fake `_req`.
Run: python3 tests/owner-notice-dm-only.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

# Before anything reads the environment: no outer credential selector survives.
isolate_os_environ(SUTANDO_TEST_MODE="1", AG2_DEVICE_ENV="", REMOTE_TASK_URL="http://127.0.0.1:9",
                   REMOTE_TASK_TOKEN="Zq9xWv7Yu3", REMOTE_PROACTIVE_ROOM="!shared:example.org",
                   AGENT_MXID="@agent-a:example.org")

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
_SRC = REPO / "src" / "remote-gateway-bridge.py"
_HASH = REPO / "skills" / "proactive-loop" / "scripts" / "idle-surface-hash.py"

import owner_channel  # noqa: E402
import outbox  # noqa: E402

import proactive_routing  # noqa: E402

try:
    import owner_notice  # noqa: E402
except ImportError:  # the parent commit has no owner-private path: each case says so
    owner_notice = None

SHARED = "!shared:example.org"
AGENT_A, OWNER_A, DM_A = "@agent-a:example.org", "@owner-a:example.org", "!dm-a:example.org"
AGENT_B, OWNER_B, DM_B = "@agent-b:example.org", "@owner-b:example.org", "!dm-b:example.org"
GUEST = "@guest:example.org"
DM_A2 = "!dm-a2:example.org"
FYI = "FYI, not a block: 2 items are held for you."
PREFIX = "proactive-owner-notice-"
FAILS: list[str] = []


def check(cond: bool, msg: str) -> None:
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class Gateway:
    """One fake gateway serving every connection: registry rows, room members, room messages."""

    def __init__(self):
        self.rows = {AGENT_A: {"owner": OWNER_A, "owner_dm_room": DM_A},
                     AGENT_B: {"owner": OWNER_B, "owner_dm_room": DM_B}}
        self.members = {DM_A: [AGENT_A, OWNER_A], DM_B: [AGENT_B, OWNER_B],
                        SHARED: [AGENT_A, OWNER_A, AGENT_B, OWNER_B, GUEST]}
        self.raw: dict = {}
        self.upgraded: dict = {}
        self.registry_down = False
        self.posts: list[dict] = []
        self.reads: list[str] = []

    def req(self, method, path, payload=None, timeout=None, **_kw):
        op = (payload or {}).get("op")
        if path == "/v1/agents":
            self.reads.append(path)
            if self.registry_down:
                raise OSError("registry unreachable")
            return {"agents": [{"id": a, **row} for a, row in self.rows.items()]}
        if path == "/v1/room" and op == "members":
            self.reads.append("members")
            raw = self.raw.get(payload["room_id"])
            if isinstance(raw, Exception):
                raise raw
            if raw is not None:
                return raw
            return {"members": [{"user_id": m} for m in self.members.get(payload["room_id"], [])]}
        if path == "/v1/room" and op == "message":
            if payload["room_id"] in self.upgraded:
                body = json.dumps({"error": "room upgraded", "reason": "room_upgraded",
                                   "replacement_room": self.upgraded[payload["room_id"]],
                                   "sender_joined_replacement": True}).encode()
                raise urllib.error.HTTPError("http://gw.example/v1/room", 400, "Bad Request", {}, io.BytesIO(body))
            self.posts.append(payload)
            return {"ok": True, "event_id": f"$evt{len(self.posts)}"}
        raise AssertionError((method, path, payload))

    def rooms(self) -> list:
        return [p["room_id"] for p in self.posts]


def connection(gw: Gateway, agent: str, ws: "Path | None" = None):
    """(workspace, bridge) of one connection; its owner was last active in the shared room."""
    if ws is None:
        ws = Path(tempfile.mkdtemp(prefix="owner-notice-ws-"))
        for d in ("results", "state", "logs"):
            (ws / d).mkdir()
        (ws / "state" / "last-owner-activity.json").write_text(json.dumps(
            {"ts": 1, "channel": "ag2space", "channel_id": SHARED, "summary": "in the shared room"}))
    cfg = Path(tempfile.mkdtemp(prefix="owner-notice-cfg-"))
    os.environ.update({"SUTANDO_WORKSPACE": str(ws), "CLAUDE_CONFIG_DIR": str(cfg)})
    os.environ.pop("GATEWAY_INSTANCE", None)
    name = f"rgb_owner_notice_{time.monotonic_ns()}"
    spec = importlib.util.spec_from_file_location(name, _SRC)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    mod._req = gw.req
    mod._log = lambda *_a, **_k: None
    mod._reenroll_identity = lambda: agent
    mod.PROACTIVE_CLAIM_GATE = None
    mod.refresh_routing(force=True)
    return ws, mod


def reread(mod) -> None:
    """What a later pass does once its windows have passed: the owner and the owner DM are read again."""
    mod._HITL_OWNER.update(mxid="", at=0.0, bad_at=None)
    if hasattr(mod, "_hold_backoff_reset"):
        mod._hold_backoff_reset()
    mod.refresh_routing(force=True)


def notify(ws: Path, key: str, message: str = FYI, episode: str = "") -> str:
    """The producer's answer for `key`; on a tree without the producer, the file it would write."""
    if owner_notice is not None:
        return owner_notice.notify(ws, key, message, episode)[0]
    name = f"{PREFIX}{key}.txt"
    if not (ws / "results" / name).exists() and not list((ws / "results" / "archive").rglob(f"{PREFIX}{key}-*")):
        (ws / "results" / name).write_text(f"[dm-only]\n{message}\n", encoding="utf-8")
    return "no owner-private notice path"


def queued(ws: Path) -> list:
    return sorted(p.name for p in (ws / "results").glob(f"{PREFIX}*.txt"))


def run(main, argv) -> "tuple[int, str]":
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = main(argv)
    return rc, out.getvalue().strip()


def surface(state: Path, commit: bool = False) -> str:
    """`post <hash>` or `quiet <hash>` from the loop's own dedup script."""
    spec = importlib.util.spec_from_file_location("idle_surface_hash", _HASH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    argv = ["--state", str(state), "--items", '[["41","owner"],["42","owner"]]', *(["--commit"] if commit else [])]
    try:
        return run(mod.main, [*argv, "--episode"])[1]
    except SystemExit:  # a tree whose script names no episode
        return run(mod.main, argv)[1] + " none"


def rows(*ids) -> dict:
    return {"members": [{"user_id": i} for i in ids]}


def main() -> int:
    print("a) the room gate names a room only when the caller does")
    gw = Gateway(); ws, mod = connection(gw, AGENT_A)
    rc, out = run(owner_channel.main, ["--workspace", str(ws)])
    check(rc == 3 and SHARED not in out,
          f"a) with no room named, the gate names none: the last-active shared room is not offered ({out})")
    rc, out = run(owner_channel.main, ["--workspace", str(ws), "--channel", SHARED])
    check(rc == 0 and out.startswith(f"allow {SHARED}"), "a) a room the caller names is still judged (positive control)")
    state = notify(ws, "a1")
    mod._post_proactive()
    check(gw.rooms() == [DM_A], f"a) the notice is posted to the owner DM and not the shared room: {gw.rooms()}")
    check(state == "pending" and notify(ws, "a1") == "sent", "a) queued is pending; sent only after the receipt")

    print("o) a note from a watched room (skills/room-observe) is over only when the DM has its event id")
    spec = importlib.util.spec_from_file_location("observe_state", REPO / "skills" / "room-observe" / "scripts" / "observe_state.py")
    observe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(observe)
    gw = Gateway(); ws, mod = connection(gw, AGENT_A)
    batch, _ = observe.report(ws, SHARED, {"event": "$m1", "summary": "asks for you", "sender": "Sam", "owner": OWNER_A}, 600, 1000.0)
    first = observe.deliver(ws, batch["claim"], "One waits", 1000.0)
    gw.registry_down = True
    mod._post_proactive()
    down = observe.deliver(ws, batch["claim"], "One waits", 5000.0)
    check(first.startswith("queued") and down.startswith("queued") and gw.posts == [],
          f"o) queued, and still open while the send cannot be made ({first} / {down})")
    gw.registry_down = False
    reread(mod)
    mod._post_proactive(); mod._post_proactive()
    done = observe.deliver(ws, batch["claim"], "One waits", 5001.0)
    after = observe.deliver(ws, batch["claim"], "One waits", 5002.0)
    mod._post_proactive()
    check((done, after) == ("delivered 1", "unknown") and gw.rooms() == [DM_A] and "asks for you" in gw.posts[0]["body"],
          f"o) posted once, to the owner DM, and only then reported: {gw.rooms()} ({done} / {after})")

    print("b) no owner DM")
    gw = Gateway(); gw.rows[AGENT_A]["owner_dm_room"] = ""
    ws, mod = connection(gw, AGENT_A)
    first = notify(ws, "b1")
    mod._post_proactive()
    again = notify(ws, "b1")
    check(gw.posts == [], f"b) nothing is posted: {gw.rooms()}")
    check((first, again) == ("held", "held") and queued(ws) == [],
          f"b) nothing is queued and the key is not surfaced: {first}, {again}, {queued(ws)}")
    if owner_notice is not None:
        rc, out = run(owner_notice.main, ["--key", "b1", "--message", FYI])
        check(rc == 3 and out.startswith("held: ") and "b1" not in out, f"b) the CLI exits non-zero, so nothing chained on it commits ({out})")
        gw.rows[AGENT_A]["owner_dm_room"] = DM_A
        reread(mod)
        run(owner_notice.main, ["--key", "b1", "--message", FYI])
        mod._post_proactive(); mod._post_proactive()
        rc, out = run(owner_notice.main, ["--key", "b1", "--workspace", str(ws)])
        check(gw.rooms() == [DM_A] and rc == 0 and out.startswith("sent b1"),
              f"b) once the DM is known it is delivered there once, and only then surfaced: {gw.rooms()} ({out})")

    print("c) the roster read right before the send is complete and exactly the agent and its owner")
    timeout = OSError("members read timed out")
    for label, raw in (
            ("another member in the owner's place", rows(AGENT_A, GUEST)),
            ("an extra member", rows(AGENT_A, OWNER_A, GUEST)),
            ("the owner missing", rows(AGENT_A)),
            ("an empty roster", rows()),
            ("a row that is not a member record", {"members": [{"user_id": AGENT_A}, {"user_id": OWNER_A}, "junk"]}),
            ("a row with no user id", {"members": [{"user_id": AGENT_A}, {"user_id": OWNER_A}, {"display_name": "x"}]}),
            ("a repeated row", rows(AGENT_A, OWNER_A, OWNER_A)),
            ("an answer that says more follows", {**rows(AGENT_A, OWNER_A), "next_batch": "t1"}),
            ("a total above the rows returned", {**rows(AGENT_A, OWNER_A), "total": 3}),
            ("an error answer", {"error": "not supported"}),
            ("a read that fails", timeout)):
        gw = Gateway(); ws, mod = connection(gw, AGENT_A)
        notify(ws, "c1")
        gw.raw[DM_A] = raw
        mod._post_proactive(); mod._post_proactive()
        held = gw.posts == [] and len(queued(ws)) == 1
        waiting = notify(ws, "c1") != "sent"
        gw.raw.pop(DM_A)
        reread(mod)
        mod._post_proactive()
        check(held and waiting, f"c) {label}: nothing posted, the notice waits, the key is not surfaced")
        check(gw.rooms() == [DM_A], f"c) {label}: delivered once when the roster is exact again: {gw.rooms()}")
    gw = Gateway(); ws, mod = connection(gw, AGENT_A)
    notify(ws, "c2")
    gw.registry_down = True
    mod._post_proactive(); mod._post_proactive()
    check(gw.posts == [] and len(queued(ws)) == 1, f"c) an owner that cannot be read holds it too: {gw.rooms()}")
    gw.registry_down = False
    reread(mod)
    mod._post_proactive()
    check(gw.rooms() == [DM_A] and notify(ws, "c2") == "sent", f"c) and it is delivered once the owner is read: {gw.rooms()}")

    print("d) the roster changes between the claim and the send")
    gw = Gateway(); ws, mod = connection(gw, AGENT_A)
    notify(ws, "d1")
    backend = mod._delivery_core("proactive").backend
    real_claim, claims = backend.claim, []

    def claim_then_join(item_id, worker):
        token = real_claim(item_id, worker)
        claims.append(token)
        gw.members[DM_A] = [AGENT_A, OWNER_A, GUEST]
        return token
    backend.claim = claim_then_join
    mod._post_proactive()
    backend.claim = real_claim
    check(len(claims) == 1 and claims[0] is not None, "d) the item was claimed with the roster still exact (positive control)")
    check(gw.posts == [] and len(queued(ws)) == 1, f"d) a member who joins after the claim gets nothing: {gw.rooms()}")
    mod._post_proactive()
    check(gw.posts == [] and notify(ws, "d1") != "sent", "d) and the following pass posts nothing either")
    gw.members[DM_A] = [AGENT_A, OWNER_A]
    reread(mod)
    mod._post_proactive()
    check(gw.rooms() == [DM_A], f"d) delivered once after they leave: {gw.rooms()}")

    print("e) a valid owner DM: sent once, surfaced after the receipt")
    gw = Gateway(); ws, mod = connection(gw, AGENT_A)
    idle = ws / "state" / "idle-streak.json"
    verdict, key, episode = (surface(idle).split() + [""])[:3]
    check(verdict == "post", "e) a changed held set asks for a post (positive control)")
    check(notify(ws, key, FYI, episode) == "pending" and surface(idle).startswith("post"),
          "e) queued is not surfaced: nothing is recorded before the send")
    mod._post_proactive()
    sent = notify(ws, key, FYI, episode)
    if sent == "sent":
        surface(idle, commit=True)
        owner_notice.acknowledge(ws, key, episode)
    mod._post_proactive()
    check(gw.rooms() == [DM_A] and gw.posts[0]["body"] == FYI, f"e) posted once, to the owner DM: {gw.rooms()}")
    check(sent == "sent" and surface(idle).startswith("quiet"), f"e) surfaced after the receipt, then quiet ({sent})")
    check(episode == "e1" and surface(idle).split()[2] == "e1" and surface(ws / "state" / "other.json").split()[2] == "e1",
          f"e) the dedup script names the surfacing: the next change is a new episode ({episode})")

    print("f) two connections with different owners, and a relink")
    gw = Gateway()
    ws_a, mod_a = connection(gw, AGENT_A)
    ws_b, mod_b = connection(gw, AGENT_B)
    notify(ws_a, "f1", f"[channel: {SHARED}]\nfor the first owner")
    notify(ws_b, "f1", "for the second owner")
    mod_a._post_proactive(); mod_b._post_proactive()
    check(gw.rooms() == [DM_A, DM_B] and gw.posts[0]["body"].endswith("for the first owner")
          and gw.posts[1]["body"] == "for the second owner",
          f"f) each notice is posted only in its own owner's DM, whatever room its text names: {gw.rooms()}")
    check(notify(ws_a, "f1") == "sent" and notify(ws_b, "f1") == "sent", "f) and each connection surfaces its own")
    notify(ws_a, "f2", "for the first owner only")
    for name in queued(ws_a):
        (ws_a / "results" / name).rename(ws_b / "results" / name)
    mod_b._post_proactive(); mod_b._post_proactive()
    check(len(gw.posts) == 2 and len(queued(ws_b)) == 1,
          f"f) a notice another connection picks up is held there on every pass: {gw.rooms()}")

    gw = Gateway(); ws, mod = connection(gw, AGENT_A)
    notify(ws, "f3")
    gw.rows[AGENT_A] = {"owner": OWNER_B, "owner_dm_room": DM_B}
    gw.members[DM_B] = [AGENT_A, OWNER_B]
    reread(mod)
    mod._post_proactive(); mod._post_proactive()
    check(mod._ROUTING["owner_dm"] == DM_B, "f) after a relink the connection reads the new owner's DM (positive control)")
    check(gw.posts == [] and len(queued(ws)) == 1 and notify(ws, "f3") != "sent",
          f"f) a notice queued before the relink is not sent to the new owner, on any pass: {gw.rooms()}")

    gw = Gateway(); ws, mod = connection(gw, AGENT_A)
    notify(ws, "f4")
    gw.raw[DM_A] = OSError("members read timed out")
    mod._post_proactive()
    stored = [json.loads(r["payload"]).get("owner_private")
              for r in outbox.list_items(ws / "results" / proactive_routing.PROACTIVE_OUTBOX_DIRNAME)]
    check(gw.posts == [] and stored == [{"agent": AGENT_A, "owner": OWNER_A}],
          f"f) the first send is held; its item stores the agent and owner it was queued for: {stored}")
    gw.raw.pop(DM_A)
    gw.rows[AGENT_A] = {"owner": OWNER_B, "owner_dm_room": DM_A}
    gw.members[DM_A] = [AGENT_A, OWNER_B]
    mod._post_proactive()
    check(gw.posts == [], f"f) the stored item is not sent once the same room holds a different owner: {gw.rooms()}")
    reread(mod)
    mod._post_proactive(); mod._post_proactive()
    check(gw.posts == [] and len(queued(ws)) == 1, f"f) nor on later passes, with the new owner read: {gw.rooms()}")

    gw = Gateway(); ws, mod = connection(gw, AGENT_A)
    plain = ws / "results" / "proactive-plain-1.txt"
    plain.write_text("[dm-only]\nfor the first owner\n", encoding="utf-8")
    gw.raw[DM_A] = OSError("members read timed out")
    mod._post_proactive()
    gw.raw.pop(DM_A)
    gw.rows[AGENT_B] = {"owner": OWNER_B, "owner_dm_room": DM_A}
    gw.members[DM_A] = [AGENT_B, OWNER_B]
    mod._reenroll_identity = lambda: AGENT_B
    reread(mod)
    mod._post_proactive(); mod._post_proactive()
    check(mod._ROUTING["owner_dm"] == DM_A and gw.posts == [] and plain.exists(),
          f"f) any owner-private message stored for one agent is held when another identity drains it: {gw.rooms()}")

    print("h) a stored binding outlives a configured owner and a room upgrade")
    gw = Gateway(); ws, mod = connection(gw, AGENT_A)
    notify(ws, "h1")
    os.environ["SPARROW_HA_OWNER"] = OWNER_A
    gw.rows[AGENT_A] = {"owner": OWNER_B, "owner_dm_room": DM_A}
    gw.members[DM_A] = [AGENT_A, OWNER_B]
    try:
        mod._post_proactive(); mod._post_proactive()
    finally:
        del os.environ["SPARROW_HA_OWNER"]
    check(gw.posts == [] and len(queued(ws)) == 1,
          f"h) a configured owner the registry no longer names authorizes nothing after a relink: {gw.rooms()}")

    def upgraded_then(owner_now: str):
        gw = Gateway(); ws, mod = connection(gw, AGENT_A)
        mod.OWNER_DM_UPGRADED_NOTIFY = lambda *_a: None
        plain = ws / "results" / "proactive-plain-2.txt"
        plain.write_text("[dm-only]\nfor the first owner\n", encoding="utf-8")
        gw.upgraded[DM_A] = DM_A2
        mod._post_proactive()
        root = ws / "results" / proactive_routing.PROACTIVE_OUTBOX_DIRNAME
        parked = [(r.get("reason"), json.loads(r["payload"]).get("owner_private")) for r in outbox.list_items(root)]
        gw.rows[AGENT_A] = {"owner": owner_now, "owner_dm_room": DM_A2}
        gw.members[DM_A2] = [AGENT_A, owner_now]
        reread(mod)
        mod._post_proactive(); mod._post_proactive()
        stored = [json.loads(r["payload"]) for r in outbox.list_items(root)]
        return gw, parked, stored, plain
    gw, parked, stored, plain = upgraded_then(OWNER_A)
    check(parked == [("room-upgraded", {"agent": AGENT_A, "owner": OWNER_A})],
          f"h) a send refused for an upgraded room is set aside with its binding: {parked}")
    check(gw.rooms() == [DM_A2] and stored[0]["owner_private"] == {"agent": AGENT_A, "owner": OWNER_A},
          f"h) it is sent to the room that replaced the DM, still bound as first queued: {gw.rooms()}")
    gw, parked, stored, plain = upgraded_then(OWNER_B)
    check(gw.posts == [] and plain.exists() and stored[0]["owner_private"] == {"agent": AGENT_A, "owner": OWNER_A},
          f"h) with another owner in the replacement room it keeps its first binding and is not sent: {gw.rooms()}")
    holds = json.loads((ws_of(plain) / "state" / "owner-private-holds.json").read_text())
    check("proactive-plain-2.txt" in holds and "owner" in holds["proactive-plain-2.txt"]["reason"],
          f"h) and the hold is recorded with its reason for the health surface: {holds}")

    print("j) a registry that names another owner DM, read for the send, holds it")
    gw = Gateway(); ws, mod = connection(gw, AGENT_A)
    plain = ws / "results" / "proactive-plain-4.txt"
    plain.write_text("[dm-only]\nfor the owner\n", encoding="utf-8")
    gw.rows[AGENT_A]["owner_dm_room"] = DM_A2
    gw.members[DM_A2] = [AGENT_A, OWNER_A]
    check(mod._ROUTING["owner_dm"] == DM_A and mod._ROUTING["next"] > time.time(),
          "j) premise: the connection still reads the older room, exactly the agent and its owner, as its owner DM")
    mod._post_proactive()
    check(gw.posts == [] and plain.exists(),
          f"j) the registry now names another owner DM: nothing goes to the older room: {gw.rooms()}")
    if hasattr(mod, "_hold_backoff_reset"):
        mod._hold_backoff_reset()
    mod._post_proactive(); mod._post_proactive()
    check(gw.posts == [], f"j) and it is not re-routed to the room the registry names: {gw.rooms()}")

    gw = Gateway(); ws, mod = connection(gw, AGENT_A)
    (ws / "results" / "proactive-plain-5.txt").write_text("[dm-only]\nfor the owner\n", encoding="utf-8")
    del gw.rows[AGENT_A]["owner_dm_room"]
    mod._post_proactive()
    check(gw.rooms() == [DM_A], f"j) a registry row with no owner DM field decides nothing: sent as before ({gw.rooms()})")

    gw = Gateway(); ws, mod = connection(gw, AGENT_A)
    (ws / "results" / "proactive-plain-6.txt").write_text("[dm-only]\nfor the owner\n", encoding="utf-8")
    real_registry, calls = mod._registry_row, []

    def fails_for_the_extra_read(identity, timeout=None):
        calls.append(timeout)
        if len(calls) == 2:  # the binding's read, then this one, then the guard's own
            raise OSError("registry unreachable")
        return real_registry(identity, timeout)
    mod._registry_row = fails_for_the_extra_read
    mod._post_proactive()
    mod._registry_row = real_registry
    check(gw.rooms() == [DM_A] and len(calls) >= 3,
          f"j) the extra read failing holds nothing: the guard's own read decides, and it is sent ({len(calls)} reads)")

    print("i) a held message is not asked about again without a pause")
    gw = Gateway(); ws, mod = connection(gw, AGENT_A)
    clock = [1000.0]
    mod._hold_clock = lambda: clock[0]
    plain = ws / "results" / "proactive-plain-3.txt"
    plain.write_text("[dm-only]\nfor the owner\n", encoding="utf-8")
    gw.raw[DM_A] = OSError("members read timed out")
    gw.reads.clear()
    for _ in range(200):  # the drain woken again and again, as a hand-back wakes it, over 20 s
        clock[0] += 0.1
        mod._post_proactive()
    in_20s = (gw.reads.count("/v1/agents"), gw.reads.count("members"))
    check(gw.posts == [] and plain.exists() and in_20s[0] <= 3 and in_20s[1] <= 2,
          f"i) one held message costs at most 3 registry and 2 members reads in 20 s of passes: {in_20s}")
    gw.reads.clear()
    for _ in range(36000):  # an hour of passes
        clock[0] += 0.1
        mod._post_proactive()
    in_hour = gw.reads.count("members")
    check(in_hour <= 16, f"i) and no more than one check every 5 minutes once it has waited: {in_hour} in an hour")
    gw.raw.pop(DM_A)
    gw.reads.clear()
    waited = 0.0
    while gw.posts == [] and waited <= getattr(mod, "HOLD_RECHECK_MAX_S", 0.0) + 1:
        clock[0] += 1.0
        waited += 1.0
        mod._post_proactive()
    check(gw.rooms() == [DM_A] and not plain.exists() and waited <= getattr(mod, "HOLD_RECHECK_MAX_S", 0.0),
          f"i) once it can be delivered it goes within one wait, with no outside help: after {waited:.0f} s")
    plain.write_text("[dm-only]\nfor the owner, again\n", encoding="utf-8")
    gw.raw[DM_A] = OSError("members read timed out")
    mod._post_proactive(); mod._post_proactive()
    mod._hold_backoff_reset()  # a restart: the wait is in memory only
    gw.reads.clear()
    for _ in range(50):
        clock[0] += 0.1
        mod._post_proactive()
    check(gw.reads.count("members") == 1 and gw.posts[1:] == [],
          f"i) after a restart it is checked once and then waits again: {gw.reads.count('members')}")
    gw.reads.clear()
    for _ in range(2):  # two whole outbound passes, no card waiting: results, proactive, cards, acks
        clock[0] += 0.1
        mod._outbound_cycle(set(), {})
    whole = (gw.reads.count("/v1/agents"), gw.reads.count("members"))
    check(whole == (0, 0) and gw.posts[1:] == [],
          f"i) whole outbound passes with no card waiting leave a held message's wait alone: {whole} reads")
    clock[0] += getattr(mod, "HOLD_RECHECK_MAX_S", 0.0) + 1
    gw.reads.clear()
    for _ in range(2):
        clock[0] += 0.1
        mod._outbound_cycle(set(), {})
    check(gw.reads.count("members") == 1, f"i) and once its wait is over, one check for two passes: {gw.reads.count('members')}")
    gw.raw.pop(DM_A)
    gw.rows[AGENT_A]["owner_dm_room"] = DM_A2
    gw.members[DM_A2] = [AGENT_A, OWNER_A]
    mod._ROUTING["next"] = 0.0
    mod._post_proactive()
    reasons = [r.get("reason") for r in outbox.list_items(ws / "results" / proactive_routing.PROACTIVE_OUTBOX_DIRNAME)
               if r.get("status") == "PARKED"]
    check(mod._ROUTING["owner_dm"] == DM_A2 and reasons == ["destination-changed"] and len(gw.posts) == 1,
          f"i) a changed owner DM reading makes a held message due at once: it is looked at and set aside, not re-routed ({reasons})")

    print("k) a card whose DM check got no answer is checked again soon, and the log says it was held")
    from hitl.cards import create_choice, manager_for

    def carded(fault=None):
        gw = Gateway(); ws, mod = connection(gw, AGENT_A)
        clock, lines = [1000.0], []
        mod._hold_clock = lambda: clock[0]
        mod._log = lambda line, *_a, **_k: lines.append(line)
        card = create_choice("May I tidy up?", [("no", "No", "reject_once"), ("yes", "Yes", "allow_once")], "tidy-1",
                             {"session": "s", "source": "t"}, runtime="claude", title="Tidy", kind="permission",
                             turn_on_action=False, workspace=ws)
        if fault:
            fault(gw)
        gw.reads.clear()

        def drive(seconds):
            """The seconds, from now, at which the members were read, over one pass a second."""
            at = []
            for i in range(seconds):
                n = gw.reads.count("members")
                try:
                    mod._project_hitl(lines.append)
                except OSError:
                    lines.append("raised")
                at += [i] * (gw.reads.count("members") - n)
                clock[0] += 1.0
            return at
        return gw, mod, lines, drive, lambda: manager_for(ws).store.projection(card.id)

    def unread(gw):
        gw.raw[DM_A] = OSError("members read timed out")
    gw, mod, lines, drive, shown = carded(unread)
    at = drive(130)
    check(at == [0, 2, 6, 14, 30, 62, 126] and gw.posts == [],
          f"k) unread members: read again after 2, 4, 8, 16, 32 and 64 s, and nothing is posted: {at}")
    held = [x for x in lines if "held, not posted" in x]
    check(len(held) == len(at) and all("the check took" in x and "OSError" in x for x in held),
          f"k) each check logs how long it took and why it got no answer: {held[:1]}")
    check(not [x for x in lines if "refused" in x or x == "raised"], "k) and none of it is called a refusal")
    gw.raw.pop(DM_A)
    drive(130)
    check(gw.rooms() == [DM_A] and shown().get("revision") == 1, f"k) once the members can be read it is posted once: {gw.rooms()}")

    gw, mod, lines, drive, shown = carded(unread)
    drive(1); gw.raw.pop(DM_A); drive(2)
    check(gw.rooms() == [DM_A], f"k) one failed check costs the card about two seconds: {gw.rooms()}")

    def guest(gw):
        gw.members[DM_A].append(GUEST)
    gw, mod, lines, drive, shown = carded(guest)
    at = drive(100)
    check(len(at) <= 2 and gw.posts == [] and not [x for x in lines if "the check took" in x],
          f"k) somebody else in the DM is an answer, not a failed check: no quick checks, nothing posted: {at}")

    gw, mod, lines, drive, shown = carded(lambda gw: gw.members.update({DM_A: [AGENT_A]}))
    at = drive(100)
    check(at == [0, 30, 90] and gw.posts == [], f"k) so is a list without the owner: 30 s, then slower, nothing posted: {at}")

    gw, mod, lines, drive, shown = carded(lambda gw: gw.upgraded.update({DM_A: ""}))
    real = mod._post_room_op
    mod._post_room_op = lambda payload: (_ for _ in ()).throw(OSError("connection reset"))
    drive(1)
    check([x for x in lines if "projection refused" in x] and "raised" in lines and mod._HITL_BACKOFF["delay"] == 1.0,
          "k) control: a send that did fail is still called refused and backs off")

    if owner_notice is None:
        print("g) skipped: this tree has no owner-private notice path")
        check(False, "g) an owner-private notice path exists (owner_notice)")
        return finish()
    print("g) the ledger keeps one identity per key and episode")
    gw = Gateway(); ws, mod = connection(gw, AGENT_A)
    root = ws / "results" / proactive_routing.PROACTIVE_OUTBOX_DIRNAME
    ledger = ws / "state" / "owner-notices.json"

    def entry(key, episode=""):
        return json.loads(ledger.read_text()).get(owner_notice.entry_id(key, episode))
    check(owner_notice.notify(ws, "g0", "  ")[0] == "held" and queued(ws) == [], "g) an empty notice is not queued")

    owner_notice.notify(ws, "g1", FYI)
    mod._post_proactive()
    for item in outbox._items_dir(root).glob("*.json"):
        item.unlink()
    states = [owner_notice.notify(ws, "g1", FYI)[0] for _ in range(3)]
    mod._post_proactive()
    check(states == ["held"] * 3 and queued(ws) == [] and gw.rooms() == [DM_A],
          f"g) a lost receipt is held on every pass: no second post, nothing queued again: {states} {gw.rooms()}")
    rc, out = run(owner_notice.main, ["--key", "g1", "--workspace", str(ws)])
    check(rc == 3 and entry("g1")["state"] == "queued" and "receipt" in entry("g1")["held"],
          f"g) and it stays on the ledger with its reason, reported each run ({out})")

    owner_notice.notify(ws, "g2", FYI)
    stem = entry("g2")["name"]
    (ws / "results" / f"{stem}.txt").unlink()
    outbox.park_item(root, f"{stem}~0000000000000000", "outcome-unknown")
    states = [owner_notice.notify(ws, "g2", FYI)[0] for _ in range(3)]
    check(states == ["held"] * 3 and queued(ws) == [] and entry("g2")["name"] == stem,
          f"g) an unknown outcome is held under its one name and never queued again: {states}")
    outbox.park_item(root, f"{stem}~0000000000000000", "permanent-refusal")
    held, again = owner_notice.notify(ws, "g2", FYI)[0], owner_notice.notify(ws, "g2", FYI)[0]
    check((held, again) == ("held", "pending") and len(queued(ws)) == 1 and entry("g2")["name"] != stem,
          f"g) a receipt that says nothing was delivered lets the next run queue it anew: {held}, {again}")
    mod._post_proactive()
    check(gw.rooms() == [DM_A, DM_A] and owner_notice.notify(ws, "g2", FYI)[0] == "sent", "g) and that one is delivered once")

    real_publish, calls = owner_notice.publish_text, []

    def dies(path, text):
        calls.append(path)
        raise OSError("killed before the file was written")
    owner_notice.publish_text = dies
    try:
        owner_notice.notify(ws, "g3", FYI)
        check(False, "g) the interrupted run must not report a state")
    except OSError:
        check(queued(ws) == [] and entry("g3")["published"] is False,
              "g) a run that dies before its file is written leaves the name on the ledger, unpublished")
    finally:
        owner_notice.publish_text = real_publish
    name = entry("g3")["name"]
    resumed = owner_notice.notify(ws, "g3", "a different text")[0]
    check(resumed == "pending" and queued(ws) == [f"{name}.txt"], f"g) the next run resumes the same name: {queued(ws)}")
    mod._post_proactive(); mod._post_proactive()
    check(gw.posts[-1]["body"] == FYI and len(gw.posts) == 3 and owner_notice.notify(ws, "g3", FYI)[0] == "sent",
          f"g) with the text it was first given, delivered once: {len(gw.posts)}")

    print("g) a crash between the publish and the claim")
    owner_notice.notify(ws, "g4", FYI)
    record = json.loads(ledger.read_text())
    record[owner_notice.entry_id("g4", "")]["published"] = False
    ledger.write_text(json.dumps(record))
    name = entry("g4")["name"]
    check(owner_notice.notify(ws, "g4", FYI)[0] == "pending" and entry("g4")["published"] is True
          and queued(ws) == [f"{name}.txt"], "g) the file found waiting keeps its name: nothing is written twice")
    record[owner_notice.entry_id("g4", "")]["published"] = False
    ledger.write_text(json.dumps(record))
    mod._post_proactive()
    check(owner_notice.notify(ws, "g4", FYI)[0] == "sent" and len(gw.posts) == 4,
          "g) claimed and delivered before the ledger said published: sent, under the same name, once")
    for item in outbox._items_dir(root).glob("*.json"):
        d = json.loads(item.read_text())
        if d.get("item_id", "").startswith(name):
            item.unlink()
    record = json.loads(ledger.read_text())
    record[owner_notice.entry_id("g4", "")].update(published=False, state="queued", text=FYI)
    ledger.write_text(json.dumps(record))
    check(owner_notice.notify(ws, "g4", FYI)[0] == "held" and queued(ws) == [],
          "g) unpublished on the ledger but with an archived copy and no receipt: held, never written again")

    print("g) delivered, then the caller dies before it records the key")
    owner_notice.notify(ws, "g5", FYI, "e1")
    mod._post_proactive()
    first = owner_notice.notify(ws, "g5", FYI, "e1")
    later = [owner_notice.notify(ws, "g5", FYI, "e1") for _ in range(2)]
    mod._post_proactive()
    check(first[0] == "sent" and [x[0] for x in later] == ["sent", "sent"] and queued(ws) == [] and len(gw.posts) == 5,
          f"g) every later run for that episode answers sent and queues nothing: {later[0][1]}")
    rc, out = run(owner_notice.main, ["--key", "g5", "--episode", "e1", "--ack", "--workspace", str(ws)])
    check(rc == 0 and out.startswith("acked g5") and entry("g5", "e1")["state"] == "acked"
          and owner_notice.notify(ws, "g5", FYI, "e1") == ("sent", "already sent and acknowledged") and queued(ws) == [],
          f"g) acknowledged, the same episode still answers sent and queues nothing ({out})")
    owner_notice.notify(ws, "g7", FYI, "e1")
    rc, out = run(owner_notice.main, ["--key", "g7", "--episode", "e1", "--forget", "--workspace", str(ws)])
    check(rc == 0 and queued(ws) == [] and "g7" not in (ws / "state" / owner_notice.LEDGER).read_text()
          and run(owner_notice.main, ["--key", "g7", "--episode", "e1", "--forget", "--workspace", str(ws)])[0] == 0,
          f"g) a notice taken back leaves neither its file nor its entry, and twice is once ({out})")
    rc, out = run(owner_notice.main, ["--key", "g5", "--episode", "e9", "--ack", "--workspace", str(ws)])
    check(rc == 3, f"g) an episode that was never delivered cannot be acknowledged ({out})")
    check(owner_notice.notify(ws, "g5", FYI, "e2")[0] == "pending" and len(queued(ws)) == 1,
          "g) a new episode key queues once")
    mod._post_proactive()
    check(len(gw.posts) == 6 and owner_notice.notify(ws, "g5", FYI, "e2")[0] == "sent", "g) and is delivered once")

    owner_notice.notify(ws, "g6", FYI)
    mod._post_proactive()
    for item in outbox._items_dir(root).glob("*.json"):
        d = json.loads(item.read_text())
        if d.get("item_id", "").startswith(entry("g6")["name"]):
            item.write_text(json.dumps({**d, "destination": DM_B}))
    check(owner_notice.notify(ws, "g6", FYI)[0] == "held" and "receipt" in entry("g6")["held"],
          "g) a receipt for a room it was not queued for is held")
    gw.registry_down = True
    check(mod._owner_dm_facts(DM_A, AGENT_A).owner == mod.NOT_READ and mod._payload_binding(b"\xff") is None,
          "g) an owner that cannot be read, and a payload that cannot be parsed, name nobody")
    gw.registry_down = False

    print("g) more unresolved notices than the bound, and acknowledged ones past it")
    gw = Gateway(); ws, mod = connection(gw, AGENT_A)
    ledger = ws / "state" / "owner-notices.json"
    root = ws / "results" / proactive_routing.PROACTIVE_OUTBOX_DIRNAME
    n = owner_notice.ACKED_KEPT + 8
    for i in range(n):
        owner_notice.notify(ws, f"p{i}", FYI)
    names = {k: e["name"] for k, e in json.loads(ledger.read_text()).items()}
    for i in range(0, n, 2):
        stem = names[owner_notice.entry_id(f"p{i}", "")]
        (ws / "results" / f"{stem}.txt").unlink()
        outbox.park_item(root, f"{stem}~0000000000000000", "outcome-unknown")
    states = [owner_notice.notify(ws, f"p{i}", FYI)[0] for i in range(n)]
    check(len(names) == n and {k: e["name"] for k, e in json.loads(ledger.read_text()).items()} == names
          and states == ["held", "pending"] * (n // 2) and len(queued(ws)) == n // 2,
          f"g) {n} pending and unknown notices all keep their entries and names: {len(json.loads(ledger.read_text()))}")
    gw2 = Gateway(); ws2, mod2 = connection(gw2, AGENT_A)
    for i in range(n):
        owner_notice.notify(ws2, f"q{i}", f"notice {i}")
        mod2._post_proactive()
        owner_notice.notify(ws2, f"q{i}", "")
        owner_notice.acknowledge(ws2, f"q{i}")
    owner_notice.notify(ws2, "still-open", FYI)
    kept = json.loads((ws2 / "state" / "owner-notices.json").read_text())
    check(len(gw2.posts) == n and sum(e["state"] == "acked" for e in kept.values()) == owner_notice.ACKED_KEPT
          and owner_notice.entry_id("still-open", "") in kept,
          f"g) only acknowledged entries age out, the newest {owner_notice.ACKED_KEPT} kept: {len(kept)}")
    acked = {k for k, e in kept.items() if e["state"] == "acked"}
    check(acked == {owner_notice.entry_id(f"q{i}", "") for i in range(8, n)},
          "g) and those are the last acknowledged, not the last by name")

    print("g) a ledger that cannot be read, and two runs at once")
    for label, text in (("corrupt", "{not json"), ("of the wrong shape", '["a"]'),
                        ("with a damaged entry", json.dumps({owner_notice.entry_id("x", ""): {"name": ""}}))):
        gw = Gateway(); ws, mod = connection(gw, AGENT_A)
        (ws / "state" / "owner-notices.json").write_text(text)
        rc, out = run(owner_notice.main, ["--key", "c1", "--message", FYI, "--workspace", str(ws)])
        ack = owner_notice.acknowledge(ws, "c1")
        back = run(owner_notice.main, ["--key", "c1", "--forget", "--workspace", str(ws)])
        check(rc == 3 and out.startswith("held: ") and "c1" not in out and queued(ws) == [] and not ack[0]
              and back[0] == 3 and back[1].startswith("held: ") and "c1" not in back[1]
              and (ws / "state" / "owner-notices.json").read_text() == text,
              f"g) a ledger {label} queues nothing, says so and is left as found")
    gw = Gateway(); ws, mod = connection(gw, AGENT_A)
    gate, answers = threading.Barrier(8), []

    def one_run():
        gate.wait()
        answers.append(owner_notice.notify(ws, "same", FYI)[0])
    runs = [threading.Thread(target=one_run) for _ in range(8)]
    for r in runs:
        r.start()
    for r in runs:
        r.join()
    mod._post_proactive()
    check(sorted(answers) == ["pending"] * 8 and gw.rooms() == [DM_A] and len(json.loads(
        (ws / "state" / "owner-notices.json").read_text())) == 1,
          f"g) eight runs at once for one key queue one notice under one name: {gw.rooms()}")

    name = proactive_routing.owner_notice_filename("a1", AGENT_A, OWNER_A, DM_A)
    check(proactive_routing.is_owner_notice(name) and not proactive_routing.is_owner_notice("proactive-1.txt")
          and proactive_routing.owner_notice_binding(name) == proactive_routing.owner_notice_bind(AGENT_A, OWNER_A, DM_A)
          and proactive_routing.owner_notice_binding("proactive-owner-notice-x.txt") == ""
          and proactive_routing.proactive_destination(name) == "ag2space",
          "g) the name grammar reads what it writes, and names its one bridge")
    check(mod._owner_dm_is_private(DM_A, AGENT_A) is None, "g) an owner that is the agent itself verifies nothing")
    try:
        proactive_routing.owner_notice_filename("../x", AGENT_A, OWNER_A, DM_A)
        check(False, "g) a token that is not a name part must raise")
    except ValueError:
        check(True, "g) a token that is not a name part raises")
    return finish()


def ws_of(result_file: Path) -> Path:
    return result_file.parent.parent


def finish() -> int:
    print(f"\n{'FAILED: ' + '; '.join(FAILS) if FAILS else 'all checks passed'}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
