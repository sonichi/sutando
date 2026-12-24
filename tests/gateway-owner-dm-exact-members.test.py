#!/usr/bin/env python3
"""The owner-DM check is exact: a room is the owner's DM only when one complete read lists the agent
and its owner, both and nobody else. A room that lists one of them, or an answer that is partial or
malformed, cannot be said to be private.

Its two callers in the gateway are run on each such answer: adopting the owner DM the registry names,
and picking the room for a withheld result's review. The guard for a send is run on the same answers.

Run: python3 tests/gateway-owner-dm-exact-members.test.py
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "owner_dm_private", Path(__file__).resolve().parent / "gateway-owner-dm-must-be-private.test.py")
base = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(base)
AGENT, OWNER, DM, CREATED, check = base.AGENT, base.OWNER, base.DM, base.CREATED, base.check


def rows(*ids):
    return {"members": [{"user_id": i} for i in ids]}


BOTH = rows(AGENT, OWNER)
SHARED = rows(AGENT, OWNER, "@else:example.org")
UNSAID = {
    "only the agent": rows(AGENT), "only the owner": rows(OWNER), "nobody": rows(),
    "a repeated member": rows(AGENT, OWNER, OWNER), "a row with no id": {"members": [{"user_id": AGENT}, {}]},
    "a row that is no record": {"members": [{"user_id": AGENT}, OWNER]},
    "a next page": {**BOTH, "next_batch": "t1"}, "a larger total": {**BOTH, "total": 3},
    "an error": {"error": "not supported"}, "no list": {"members": None}, "no object": [],
}


class Gateway(base.Gateway):
    answer = BOTH

    def req(self, method, path, payload=None, timeout=None, **kw):
        if (payload or {}).get("op") == "members" and payload["room_id"] == DM:
            return self.answer
        return super().req(method, path, payload, timeout, **kw)


def fresh(answer):
    gw = Gateway(DM)
    gw.answer = answer
    return gw, base.load(base.workspace(), gw)


def main() -> int:
    for name, answer, private in [("both", BOTH, True), ("someone else too", SHARED, False),
                                  *((n, a, None) for n, a in UNSAID.items())]:
        gw, mod = fresh(answer)
        check(mod._owner_dm_is_private(DM, OWNER) is private, f"check, {name}: {private}")
        check((mod._owner_dm_send_hold(DM, {"agent": AGENT, "owner": OWNER}) is None) is (private is True),
              f"send guard, {name}: {'free' if private else 'held'}")

        mod.refresh_routing(force=True)
        check(mod.proactive_room() == (DM if private else ""), f"adoption, {name}: {'adopted' if private else 'not adopted'}")

        gw, mod = fresh(answer)
        mod._gateway_owner()
        room = mod._owner_review_dm(OWNER)
        check(room == (DM if private else CREATED), f"review room, {name}: {'the DM' if private else 'a new private room'}")

    gw, mod = fresh(BOTH)
    mod.refresh_routing(force=True)
    gw.answer = UNSAID["only the agent"]
    mod.refresh_routing(force=True)
    check(mod.proactive_room() == DM, "adoption: a DM already checked stands while a later read cannot say")
    gw.answer = SHARED
    mod.refresh_routing(force=True)
    check(mod.proactive_room() == "", "adoption: and is dropped once a read shows someone else")

    gw, mod = fresh(BOTH)
    for bound, why in (({"agent": "@old:example.org", "owner": OWNER}, "another agent"),
                       ({"agent": AGENT, "owner": "@former:example.org"}, "a former owner")):
        check(mod._owner_dm_send_hold(DM, bound) is not None, f"send guard: bound to {why} is held")
    check(mod._owner_dm_send_hold("!other:example.org") is None, "send guard: a room that is not the DM is not its")

    def down(*_a, **_k):
        raise OSError("gateway unreachable")
    mod._req = down
    check(mod._owner_dm_send_hold(DM, {"agent": AGENT, "owner": OWNER}) is not None, "send guard: an unread owner is held")
    print(f"\n{'FAIL' if base.FAILS else 'PASS'}: {len(base.FAILS)} failure(s)")
    return 1 if base.FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())
