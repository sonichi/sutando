#!/usr/bin/env python3
"""A notice for the owner alone reaches the owner's DM of its own connection, or nobody.

The idle-surface notice is queued by the real producer (`owner_notice.notify`) and drained by
the real gateway drain (`_post_proactive`) against a fake gateway that answers the registry,
room members and room messages. Every workspace records the owner as last active in a shared,
unbound room: the place a destination inferred from activity would be.

  a) the room gate names no room unless the caller does; the notice goes to the DM, not the room
  b) no owner DM known      -> nothing posted, the notice waits, the key is not surfaced
  c) the DM's other member is not this connection's owner, or the owner cannot be read,
     right before the send -> nothing posted; delivered once the DM is the owner's again
  d) a valid owner DM       -> posted once; surfaced only after the receipt, then quiet
  e) two connections with different owners -> each notice only in its own owner's DM
  f) a receipt that does not name the verified DM, a set-aside item and a vanished file
     are never counted as sent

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
import time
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
        self.registry_down = False
        self.posts: list[dict] = []

    def req(self, method, path, payload=None, timeout=None, **_kw):
        op = (payload or {}).get("op")
        if path == "/v1/agents":
            if self.registry_down:
                raise OSError("registry unreachable")
            return {"agents": [{"id": a, **row} for a, row in self.rows.items()]}
        if path == "/v1/room" and op == "members":
            return {"members": [{"user_id": m} for m in self.members.get(payload["room_id"], [])]}
        if path == "/v1/room" and op == "message":
            self.posts.append(payload)
            return {"ok": True, "event_id": f"$evt{len(self.posts)}"}
        raise AssertionError((method, path, payload))

    def rooms(self) -> list:
        return [p["room_id"] for p in self.posts]


def connection(gw: Gateway, agent: str):
    """(workspace, bridge) of one connection; its owner was last active in the shared room."""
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
    return ws, mod


def notify(ws: Path, key: str, message: str = FYI) -> str:
    """The producer's answer for `key`; on a tree without the producer, the file it would write."""
    if owner_notice is not None:
        return owner_notice.notify(ws, key, message)[0]
    name = f"{PREFIX}{key}.txt"
    if not (ws / "results" / name).exists() and not list((ws / "results" / "archive").glob(f"{PREFIX}{key}-*")):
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
    return run(mod.main, ["--state", str(state), "--items", '[["41","owner"],["42","owner"]]',
                          *(["--commit"] if commit else [])])[1]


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

    print("b) no owner DM")
    gw = Gateway(); gw.rows[AGENT_A]["owner_dm_room"] = ""
    ws, mod = connection(gw, AGENT_A)
    first = notify(ws, "b1")
    mod._post_proactive()
    again = notify(ws, "b1")
    check(gw.posts == [] and len(queued(ws)) == 1, f"b) nothing is posted and one notice waits: {gw.rooms()} {queued(ws)}")
    check((first, again) == ("pending", "pending"), f"b) the key is not surfaced, and not queued twice: {first}, {again}")
    if owner_notice is not None:
        rc, out = run(owner_notice.main, ["--key", "b1"])
        check(rc == 3 and out.startswith("pending b1"), f"b) the CLI exits non-zero, so nothing chained on it commits ({out})")
        gw.rows[AGENT_A]["owner_dm_room"] = DM_A
        mod._ROUTING["next"] = 0.0
        mod._post_proactive(); mod._post_proactive()
        rc, out = run(owner_notice.main, ["--key", "b1", "--workspace", str(ws)])
        check(gw.rooms() == [DM_A] and rc == 0 and out.startswith("sent b1"),
              f"b) once the DM is known it is delivered there once, and only then surfaced: {gw.rooms()} ({out})")

    print("c) the DM is not this connection's owner's, read right before the send")
    gw = Gateway(); ws, mod = connection(gw, AGENT_A)
    mod.refresh_routing(force=True)
    check(mod._ROUTING["owner_dm"] == DM_A, "c) the DM was adopted while its members were the agent and its owner")
    gw.members[DM_A] = [AGENT_A, GUEST]
    notify(ws, "c1")
    mod._post_proactive()
    check(gw.posts == [] and len(queued(ws)) == 1,
          f"c) a DM whose other member is not the owner gets nothing; the notice waits: {gw.rooms()}")
    check(notify(ws, "c1") == "pending", "c) and its key is not surfaced")
    mod._post_proactive()
    check(gw.posts == [] and mod._ROUTING["owner_dm"] == "", "c) the next pass drops the reading and still posts nothing")
    gw.members[DM_A] = [AGENT_A, OWNER_A]
    mod._ROUTING["next"] = 0.0
    mod.refresh_routing(force=True)
    gw.registry_down = True
    mod._post_proactive()
    check(gw.posts == [] and len(queued(ws)) == 1, f"c) an owner that cannot be read holds it too: {gw.rooms()}")
    gw.registry_down = False
    mod._post_proactive()
    check(gw.rooms() == [DM_A] and notify(ws, "c1") == "sent",
          f"c) with the DM the owner's again it is delivered once and surfaced: {gw.rooms()}")

    print("d) a valid owner DM: sent once, surfaced after the receipt")
    gw = Gateway(); ws, mod = connection(gw, AGENT_A)
    idle = ws / "state" / "idle-streak.json"
    verdict, key = surface(idle).split()
    check(verdict == "post", "d) a changed held set asks for a post (positive control)")
    check(notify(ws, key) == "pending" and surface(idle).startswith("post"),
          "d) queued is not surfaced: nothing is recorded before the send")
    mod._post_proactive()
    sent = notify(ws, key)
    if sent == "sent":
        surface(idle, commit=True)
    mod._post_proactive()
    check(gw.rooms() == [DM_A] and gw.posts[0]["body"] == FYI, f"d) posted once, to the owner DM: {gw.rooms()}")
    check(sent == "sent" and surface(idle).startswith("quiet"), f"d) surfaced after the receipt, then quiet ({sent})")

    print("e) two connections with different owners")
    gw = Gateway()
    ws_a, mod_a = connection(gw, AGENT_A)
    ws_b, mod_b = connection(gw, AGENT_B)
    notify(ws_a, "e1", f"[channel: {SHARED}]\nfor the first owner")
    notify(ws_b, "e1", "for the second owner")
    mod_a._post_proactive(); mod_b._post_proactive()
    check(gw.rooms() == [DM_A, DM_B] and gw.posts[0]["body"].endswith("for the first owner")
          and gw.posts[1]["body"] == "for the second owner",
          f"e) each notice is posted only in its own owner's DM, whatever room its text names: {gw.rooms()}")
    check(notify(ws_a, "e1") == "sent" and notify(ws_b, "e1") == "sent", "e) and each connection surfaces its own")
    gw.rows[AGENT_B]["owner_dm_room"] = DM_A
    mod_b._ROUTING["next"] = 0.0
    mod_b.refresh_routing(force=True)
    gw.members[DM_B] = [AGENT_B, OWNER_A]
    notify(ws_b, "e2", "for the second owner again")
    mod_b._post_proactive(); mod_b._post_proactive()
    check(len(gw.posts) == 2 and len(queued(ws_b)) == 1,
          f"e) a connection pointed at another owner's DM, or whose DM holds another owner, posts nothing: {gw.rooms()}")

    if owner_notice is None:
        print("f) skipped: this tree has no owner-private notice path")
        check(False, "f) an owner-private notice path exists (owner_notice)")
    else:
        print("f) what is never counted as sent")
        gw = Gateway(); ws, mod = connection(gw, AGENT_A)
        check(owner_notice.notify(ws, "f0", "  ")[0] == "held" and queued(ws) == [], "f) an empty notice is not queued")
        owner_notice.notify(ws, "f1", FYI)
        mod._post_proactive()
        record = json.loads((ws / "state" / "owner-routing.json").read_text())
        (ws / "state" / "owner-routing.json").write_text(json.dumps({**record, "owner_dm": DM_B}))
        rc, out = run(owner_notice.main, ["--key", "f1", "--workspace", str(ws)])
        check(rc == 3 and out.startswith("held f1"), f"f) a receipt for a room that is not the verified DM is held ({out})")
        (ws / "state" / "owner-routing.json").write_text(json.dumps({**record, "private": False}))
        check(owner_notice.notify(ws, "f1", FYI)[0] == "held", "f) so is one whose DM record is not marked checked")
        owner_notice.notify(ws, "f2", FYI)
        root = ws / "results" / proactive_routing.PROACTIVE_OUTBOX_DIRNAME
        stem = json.loads((ws / "state" / "owner-notices.json").read_text())["f2"]
        outbox.park_item(root, f"{stem}~0000000000000000", "permanent-refusal")
        check(owner_notice.notify(ws, "f2", FYI)[0] == "held", "f) an item the outbox set aside is held")
        check(owner_notice.notify(ws, "f2", FYI)[0] == "pending" and len(queued(ws)) == 2,
              "f) and the next run queues that notice again, under a new name")
        owner_notice.notify(ws, "f3", FYI)
        for p in queued(ws):
            (ws / "results" / p).unlink()
        check(owner_notice.notify(ws, "f3", FYI)[0] == "held", "f) a notice that left the queue with no receipt is held")
        (ws / "state" / "owner-notices.json").write_text("{not json")
        check(owner_notice._read_ledger(ws) == {}, "f) an unreadable ledger reads as empty")
        check(proactive_routing.is_owner_notice(owner_notice.owner_notice_filename("a1"))
              and not proactive_routing.is_owner_notice("proactive-1.txt"), "f) the name grammar reads what it writes")
        try:
            proactive_routing.owner_notice_filename("../x")
            check(False, "f) a token that is not a name part must raise")
        except ValueError:
            check(True, "f) a token that is not a name part raises")

    print(f"\n{'FAILED: ' + '; '.join(FAILS) if FAILS else 'all checks passed'}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
