#!/usr/bin/env python3
# DEPRECATION NOTICE: room ops is being replaced by the AG2 Space MCP; use its room Actions.
# Kept only as the fallback when the MCP is unreachable (see SKILL.md).
"""Set the agent-owned display config clients render worker UI from.

Default target is the 'space.ag2.display' room state event (room-scoped);
--profile targets the agent's own 'space.ag2.identity' custom profile field
(agent-global, follows the agent into every room). --room-avatar sets the
standard m.room.avatar state (power level permitting). User localStorage
overrides still win client-side.

Transport note: this is the package's one direct client-API path — the gateway
exposes no room-state/profile write op yet, and an appservice token + ?user_id=
masquerade is the only way to write these events. Bounds: acts only as
AGENT_MXID, and every room-scoped write is gated by the same `gate_allows`
allowlist say/mention/media consult; profile writes touch only the agent's own
profile field.

Env: MATRIX_HS_URL (e.g. http://localhost:8080), MATRIX_AS_TOKEN (appservice
token), AGENT_MXID (user to act as). Usage:
  display.py <room_id> [--profile] [--stripe on|off] [--base-color '#rrggbb']
             [--corner tl|tr|bl|br] [--shape corner|star]
             [--worker-color <id>=<#rrggbb> ...] [--worker-name <id>=<Name> ...]
             [--description TEXT]
             [--room-avatar <mxc-uri>] [--clear]
Merges onto the existing document unless --clear is given (--clear discards the
ENTIRE existing document, not just this run's keys). With --profile the
room_id is ignored for the write but still required positionally.
"""
import argparse
import http.client
import json
import os
import re
import sys
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _gateway import MAY_HAVE_ARRIVED, error_answer, gate_allows, load_gate, server_words  # noqa: E402

HEX = re.compile(r"^#[0-9a-fA-F]{6}$")


def _req(url: str, token: str, method: str = "GET", body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=15) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as e:
        parsed, page = error_answer(e)
        return e.code, {"error": page + (MAY_HAVE_ARRIVED if method != "GET" else "")} if page else parsed or {}
    except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
        return 0, {"error": f"network error: {e}" + (MAY_HAVE_ARRIVED if method != "GET" else "")}
    try:
        return status, json.loads(raw.decode())
    except ValueError:  # no JSON, a body of zero bytes included: it says nothing
        return status, None


DISPLAY, IDENTITY = "space.ag2.display", "space.ag2.identity"
_EVENT_ID = re.compile(r"\$\S{1,254}")


def _state_event(answer, kind):
    """The content of the room's `kind` state event with the empty key in the room's list of state events; None when
    the list holds none, or more than one, that is whole."""
    if not isinstance(answer, list):
        return None
    found = [e for e in answer if isinstance(e, dict) and e.get("type") == kind and e.get("state_key") == ""]
    return found[0]["content"] if len(found) == 1 and isinstance(found[0].get("content"), dict) else None


def _is_state_of(room, answer) -> bool:
    """Whether the answer is that room's list of state events: it holds the event that made the room, which names it.
    From room version 12 on, a room's id is the id of that event, so one that names no room is known by its own id."""
    if _state_event(answer, "m.room.create") is None:
        return False
    made = next(e for e in answer if isinstance(e, dict) and e.get("type") == "m.room.create" and e.get("state_key") == "")
    named = made.get("room_id", "!" + str(made.get("event_id") or "")[1:])
    return named == room and all(e.get("room_id", room) == room for e in answer if isinstance(e, dict))


def _room_settings(status, answer, room):
    """A room's display settings, {} when its state has none, None when the answer is not that room's state.
    Known limit: a state list that arrives without its display event reads as "none there"."""
    if status != 200 or not _is_state_of(room, answer):
        return None
    if not any(isinstance(e, dict) and e.get("type") == DISPLAY and e.get("state_key") == "" for e in answer):
        return {}
    return _state_event(answer, DISPLAY)


def _own_settings(status, answer):
    """The agent's own settings, {} when the server says there are none, else None. The answer proves itself by
    holding the field that was asked for."""
    if not isinstance(answer, dict):
        return None
    if status == 404 and answer.get("errcode") == "M_NOT_FOUND":
        return {}
    found = answer.get(IDENTITY)
    whole = status == 200 and isinstance(found, dict) and not answer.get("error") and not answer.get("errcode")
    return found if whole and answer.get("ok") is not False else None


def _why_unread(status, answer, room) -> str:
    """What to say of a read that showed no settings of `room`, or of the agent itself when None. It never points to --clear: settings may be there in every case,
    and where the server says there are none, nothing needs to be cleared."""
    if status == 200 and (isinstance(answer, dict) and answer.keys() == {IDENTITY} if room is None else
                          _is_state_of(room, answer)):
        return ("the settings there could not be interpreted, so nothing was written; look at the room's display or "
                "try again")
    if (400 <= status < 500 and status not in (408, 429) and isinstance(answer, dict)
            and isinstance(answer.get("errcode"), str) and answer["errcode"]):
        return "the server refused to show the current settings, so nothing was written"
    return "the current settings did not arrive this time, so nothing was written; try again later"


def _shown(answer):
    return {**answer, "error": server_words(answer)} if isinstance(answer, dict) and answer.get("error") else answer


def _wrote(status, answer, profile=False, **more) -> int:
    """Print what came of a write and return its exit code. Done is only what the homeserver's own receipt says: the
    id of the new event, or for the profile, which has none, an empty object."""
    receipt = answer.get("event_id") if isinstance(answer, dict) else None
    # Nothing beside the id: an answer that also carries an error, of whatever shape, contradicts itself.
    ok = status == 200 and (answer == {} if profile else isinstance(receipt, str) and bool(_EVENT_ID.fullmatch(receipt))
                            and answer == {"event_id": receipt})
    out = {"ok": ok, "status": status, **more, "resp": _shown(answer)}
    if 200 <= status < 300 and not ok:
        out["reason"] = "the answer does not confirm the write" + MAY_HAVE_ARRIVED
    print(json.dumps(out))
    return 0 if ok else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("room_id")
    ap.add_argument("--stripe", choices=["on", "off"])
    ap.add_argument("--base-color")
    ap.add_argument("--corner", choices=["tl", "tr", "bl", "br"])
    ap.add_argument("--shape", choices=["corner", "star"])
    ap.add_argument("--worker-color", action="append", default=[])
    ap.add_argument("--worker-name", action="append", default=[])
    ap.add_argument("--profile", action="store_true")
    ap.add_argument("--decorators", choices=["on", "off", "auto"])
    ap.add_argument("--message-style", choices=["stripe", "highlight", "none"])
    ap.add_argument("--highlight-weight", choices=["subtle", "medium", "strong"])
    ap.add_argument("--description")
    ap.add_argument("--canonical-dm")
    ap.add_argument("--room-avatar")
    ap.add_argument("--clear", action="store_true")
    a = ap.parse_args(argv)

    if a.profile and a.room_avatar:
        print("display.py: --profile and --room-avatar are incompatible "
              "(one writes the agent profile, the other room state)", file=sys.stderr)
        return 2

    hs = os.environ.get("MATRIX_HS_URL", "").rstrip("/")
    token = os.environ.get("MATRIX_AS_TOKEN", "")
    mxid = os.environ.get("AGENT_MXID", "")
    if not (hs and token and mxid):
        print("display.py: MATRIX_HS_URL, MATRIX_AS_TOKEN and AGENT_MXID must be set",
              file=sys.stderr)
        return 2

    if (a.room_avatar or not a.profile) and not gate_allows(mxid, a.room_id, load_gate()):
        print(f"display.py: client gate denied for {mxid} in {a.room_id}",
              file=sys.stderr)
        return 2

    room = urllib.parse.quote(a.room_id, safe="")
    uid = urllib.parse.quote(mxid, safe="")

    if a.room_avatar:
        if not a.room_avatar.startswith("mxc://"):
            print("display.py: --room-avatar takes an mxc:// URI", file=sys.stderr)
            return 2
        st, out = _req(
            f"{hs}/_matrix/client/v3/rooms/{room}/state/m.room.avatar/?user_id={uid}",
            token, "PUT", {"url": a.room_avatar})
        return _wrote(st, out)

    if a.profile:
        base = read = f"{hs}/_matrix/client/v3/profile/{uid}/{IDENTITY}"
    else:
        read = f"{hs}/_matrix/client/v3/rooms/{room}/state"
        base = f"{read}/{DISPLAY}/"

    content = {}
    if not a.clear:
        st, cur = _req(f"{read}?user_id={uid}", token)
        content = _own_settings(st, cur) if a.profile else _room_settings(st, cur, a.room_id)
        if content is None:
            print(json.dumps({"ok": False, "status": st, "resp": _shown(cur) if isinstance(cur, dict) else None,
                              "reason": _why_unread(st, cur, None if a.profile else a.room_id)}))
            return 1
    if a.stripe:
        content["stripe"] = a.stripe == "on"
    if a.base_color:
        if not HEX.match(a.base_color):
            print("display.py: --base-color must be #rrggbb", file=sys.stderr)
            return 2
        content["baseColor"] = a.base_color
    if a.corner:
        content["corner"] = a.corner
    if a.shape:
        content["shape"] = a.shape
    for wc in a.worker_color:
        wid, _, col = wc.partition("=")
        if not (wid and HEX.match(col)):
            print(f"display.py: bad --worker-color {wc!r}", file=sys.stderr)
            return 2
        content.setdefault("colors", {})[wid] = col
    for wn in a.worker_name:
        wid, _, name = wn.partition("=")
        if not (wid and name.strip()):
            print(f"display.py: bad --worker-name {wn!r} (want id=Name)", file=sys.stderr)
            return 2
        content.setdefault("names", {})[wid] = name.strip()
    if a.description is not None:
        content["description"] = a.description
    if a.canonical_dm:
        content["canonicalDm"] = a.canonical_dm
    if a.decorators:
        content["decorators"] = a.decorators
    if a.message_style:
        content["messageStyle"] = a.message_style
    if a.highlight_weight:
        content["highlightWeight"] = a.highlight_weight

    body = {IDENTITY: content} if a.profile else content
    st, out = _req(f"{base}?user_id={uid}", token, "PUT", body)
    return _wrote(st, out, a.profile, content=content)


if __name__ == "__main__":
    sys.exit(main())
