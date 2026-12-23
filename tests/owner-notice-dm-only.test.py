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
        self.raw: dict = {}
        self.registry_down = False
        self.posts: list[dict] = []

    def req(self, method, path, payload=None, timeout=None, **_kw):
        op = (payload or {}).get("op")
        if path == "/v1/agents":
            if self.registry_down:
                raise OSError("registry unreachable")
            return {"agents": [{"id": a, **row} for a, row in self.rows.items()]}
        if path == "/v1/room" and op == "members":
            raw = self.raw.get(payload["room_id"])
            if isinstance(raw, Exception):
                raise raw
            if raw is not None:
                return raw
            return {"members": [{"user_id": m} for m in self.members.get(payload["room_id"], [])]}
        if path == "/v1/room" and op == "message":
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
    mod.refresh_routing(force=True)


def notify(ws: Path, key: str, message: str = FYI) -> str:
    """The producer's answer for `key`; on a tree without the producer, the file it would write."""
    if owner_notice is not None:
        return owner_notice.notify(ws, key, message)[0]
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
    return run(mod.main, ["--state", str(state), "--items", '[["41","owner"],["42","owner"]]',
                          *(["--commit"] if commit else [])])[1]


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
        check(rc == 3 and out.startswith("held b1"), f"b) the CLI exits non-zero, so nothing chained on it commits ({out})")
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
    verdict, key = surface(idle).split()
    check(verdict == "post", "e) a changed held set asks for a post (positive control)")
    check(notify(ws, key) == "pending" and surface(idle).startswith("post"),
          "e) queued is not surfaced: nothing is recorded before the send")
    mod._post_proactive()
    sent = notify(ws, key)
    if sent == "sent":
        surface(idle, commit=True)
    mod._post_proactive()
    check(gw.rooms() == [DM_A] and gw.posts[0]["body"] == FYI, f"e) posted once, to the owner DM: {gw.rooms()}")
    check(sent == "sent" and surface(idle).startswith("quiet"), f"e) surfaced after the receipt, then quiet ({sent})")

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

    if owner_notice is None:
        print("g) skipped: this tree has no owner-private notice path")
        check(False, "g) an owner-private notice path exists (owner_notice)")
        return finish()
    print("g) receipts")
    gw = Gateway(); ws, mod = connection(gw, AGENT_A)
    root = ws / "results" / proactive_routing.PROACTIVE_OUTBOX_DIRNAME
    ledger = ws / "state" / "owner-notices.json"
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
    check(rc == 3 and "g1" in json.loads(ledger.read_text()), f"g) and it stays on the ledger, reported each run ({out})")

    owner_notice.notify(ws, "g2", FYI)
    stem = json.loads(ledger.read_text())["g2"]["name"]
    (ws / "results" / f"{stem}.txt").unlink()
    outbox.park_item(root, f"{stem}~0000000000000000", "outcome-unknown")
    states = [owner_notice.notify(ws, "g2", FYI)[0] for _ in range(3)]
    check(states == ["held"] * 3 and queued(ws) == [], f"g) an unknown outcome is held and never queued again: {states}")
    outbox.park_item(root, f"{stem}~0000000000000000", "permanent-refusal")
    held, again = owner_notice.notify(ws, "g2", FYI)[0], owner_notice.notify(ws, "g2", FYI)[0]
    check((held, again) == ("held", "pending") and len(queued(ws)) == 1
          and json.loads(ledger.read_text())["g2"]["name"] != stem,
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
        check(queued(ws) == [] and json.loads(ledger.read_text())["g3"]["published"] is False,
              "g) a run that dies before its file is written leaves the name on the ledger, unpublished")
    finally:
        owner_notice.publish_text = real_publish
    name = json.loads(ledger.read_text())["g3"]["name"]
    resumed = owner_notice.notify(ws, "g3", "a different text")[0]
    check(resumed == "pending" and queued(ws) == [f"{name}.txt"], f"g) the next run resumes the same name: {queued(ws)}")
    mod._post_proactive(); mod._post_proactive()
    check(gw.posts[-1]["body"] == FYI and len(gw.posts) == 3 and owner_notice.notify(ws, "g3", FYI)[0] == "sent",
          f"g) with the text it was first given, delivered once: {len(gw.posts)}")

    owner_notice.notify(ws, "g4", FYI)
    record = json.loads(ledger.read_text())
    record["g4"]["published"] = False
    ledger.write_text(json.dumps(record))
    check(owner_notice.notify(ws, "g4", FYI)[0] == "pending" and json.loads(ledger.read_text())["g4"]["published"] is True,
          "g) a file found waiting marks its entry published instead of writing it twice")
    mod._post_proactive()
    for item in outbox._items_dir(root).glob("*.json"):
        d = json.loads(item.read_text())
        if d.get("item_id", "").startswith(record["g4"]["name"]):
            item.write_text(json.dumps({**d, "destination": DM_B}))
    check(owner_notice.notify(ws, "g4", FYI)[0] == "held", "g) a receipt for a room it was not queued for is held")
    ledger.write_text("{not json")
    check(owner_notice._read_ledger(ws) == {}, "g) an unreadable ledger reads as empty")
    name = proactive_routing.owner_notice_filename("a1", AGENT_A, OWNER_A, DM_A)
    check(proactive_routing.is_owner_notice(name) and not proactive_routing.is_owner_notice("proactive-1.txt")
          and proactive_routing.owner_notice_binding(name) == proactive_routing.owner_notice_bind(AGENT_A, OWNER_A, DM_A)
          and proactive_routing.owner_notice_binding("proactive-owner-notice-x.txt") == ""
          and proactive_routing.proactive_destination(name) == "ag2space",
          "g) the name grammar reads what it writes, and names its one bridge")
    check(mod._owner_dm_is_private(DM_A, AGENT_A) is None, "g) an owner that is the agent itself verifies nothing")
    os.environ["SPARROW_HA_OWNER"] = OWNER_B
    explicit = mod._owner_read_now(1)
    del os.environ["SPARROW_HA_OWNER"]
    check(explicit == OWNER_B, "g) an explicitly configured owner is the owner read at the send")
    try:
        proactive_routing.owner_notice_filename("../x", AGENT_A, OWNER_A, DM_A)
        check(False, "g) a token that is not a name part must raise")
    except ValueError:
        check(True, "g) a token that is not a name part raises")
    return finish()


def finish() -> int:
    print(f"\n{'FAILED: ' + '; '.join(FAILS) if FAILS else 'all checks passed'}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
