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
import dataclasses
import http.client
import json
import os
import re
import sys
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import same_host_open  # noqa: E402
from _gateway import error_answer, gate_allows, load_gate, server_words, write_outcome  # noqa: E402

HEX = re.compile(r"^#[0-9a-fA-F]{6}$")


def _req(url: str, token: str, method: str = "GET", body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        with same_host_open.urlopen(r, timeout=15) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as e:
        parsed, page = error_answer(e)
        return e.code, {"error": page, "page": True} if page else parsed or {}
    except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
        return 0, {"error": f"network error: {e}"}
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


def _room_settings(status, answer):
    """A room's display settings, {} when its state has none, None when the answer is not the room's state. The list
    proves itself: each event says its type, and a room's state always holds the event that made the room."""
    if status != 200 or _state_event(answer, "m.room.create") is None:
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


def _why_unread(status, answer, profile) -> str:
    """What to say of a read that showed no settings. It never points to --clear: settings may be there in every case,
    and where the server says there are none, nothing needs to be cleared."""
    if status == 200 and (isinstance(answer, dict) and answer.keys() == {IDENTITY} if profile else
                          _state_event(answer, "m.room.create") is not None):
        return ("the settings there could not be interpreted, so nothing was written; look at the room's display or "
                "try again")
    if (400 <= status < 500 and status not in (408, 429) and isinstance(answer, dict)
            and isinstance(answer.get("errcode"), str) and answer["errcode"]):
        return "the server refused to show the current settings, so nothing was written"
    return "the current settings did not arrive this time, so nothing was written; try again later"


def _shown(answer):
    return {**answer, "error": server_words(answer)} if isinstance(answer, dict) and answer.get("error") else answer


def _write(url, token, body, profile=False, **more) -> int:
    """Write `body` whole, print what came of it and return the exit code. Written once more when its end is unknown:
    the same value again changes nothing."""
    last = []

    def once(_left):
        last[:] = _req(url, token, "PUT", body)
        return _outcome(*last, profile)
    got = write_outcome.tries(once, pauses=(1.0,))
    out = {"ok": got.done, "state": got.state, "status": last[0], **more, "resp": _shown(last[1])}
    if got.state == write_outcome.UNKNOWN:
        out.update(reason=got.words("Look at the display, or write it again: that does no harm"),
                   again="look first: the display")
    print(json.dumps(out))
    return 0 if got.done else 1


def _outcome(status, answer, profile=False):
    """What came of a write. Done is only what the homeserver's own receipt says: the id of the new event, or for the
    profile, which has none, an empty object."""
    if status != 200:
        page = not isinstance(answer, dict) or answer.get("page") or status == 0
        got = write_outcome.of_status(status, None if page else answer)
        return got if not page else dataclasses.replace(got, why=(answer or {}).get("error") or got.why)
    receipt = answer.get("event_id") if isinstance(answer, dict) else None
    # Nothing beside the id: an answer that also carries an error, of whatever shape, contradicts itself.
    ok = (answer == {} if profile else isinstance(receipt, str) and bool(_EVENT_ID.fullmatch(receipt))
          and answer == {"event_id": receipt})
    return write_outcome.Outcome(write_outcome.DONE if ok else write_outcome.UNKNOWN,
                                 "" if ok else "the answer does not confirm the write")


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
        return _write(f"{hs}/_matrix/client/v3/rooms/{room}/state/m.room.avatar/?user_id={uid}", token,
                      {"url": a.room_avatar})

    if a.profile:
        base = read = f"{hs}/_matrix/client/v3/profile/{uid}/{IDENTITY}"
    else:
        read = f"{hs}/_matrix/client/v3/rooms/{room}/state"
        base = f"{read}/{DISPLAY}/"

    content = {}
    if not a.clear:
        st, cur = _req(f"{read}?user_id={uid}", token)
        content = (_own_settings if a.profile else _room_settings)(st, cur)
        if content is None:
            print(json.dumps({"ok": False, "status": st, "resp": _shown(cur) if isinstance(cur, dict) else None,
                              "reason": _why_unread(st, cur, a.profile)}))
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
    return _write(f"{base}?user_id={uid}", token, body, a.profile, content=content)


if __name__ == "__main__":
    sys.exit(main())
