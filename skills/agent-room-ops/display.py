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


def _says_ok(status, answer) -> bool:
    """Whether a request was answered with 200 and a JSON object that is no error."""
    return (status == 200 and isinstance(answer, dict) and not answer.get("error") and not answer.get("errcode")
            and answer.get("ok") is not False)


def _settings(status, cur, profile):
    """The settings a read shows, {} when the server says there are none, None when the read shows neither. A room's
    settings may hold fields this tool does not know; they are kept."""
    if status == 404 and isinstance(cur, dict) and cur.get("errcode") == "M_NOT_FOUND":
        return {}
    if not _says_ok(status, cur):
        return None
    if not cur:
        return {}
    if profile:
        found = cur.get("space.ag2.identity")
        return found if isinstance(found, dict) else None
    return cur


def _shown(answer):
    return {**answer, "error": server_words(answer)} if isinstance(answer, dict) and answer.get("error") else answer


def _wrote(status, answer, **more) -> int:
    """Print what came of a write and return its exit code."""
    ok = _says_ok(status, answer)
    out = {"ok": ok, "status": status, **more, "resp": _shown(answer)}
    if status == 200 and answer is None:
        out["reason"] = "the server's answer cannot be read" + MAY_HAVE_ARRIVED
    elif status == 200 and not ok:
        out["reason"] = "the server declined it"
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
        base = f"{hs}/_matrix/client/v3/profile/{uid}/space.ag2.identity"
    else:
        base = f"{hs}/_matrix/client/v3/rooms/{room}/state/space.ag2.display/"

    content = {}
    if not a.clear:
        st, cur = _req(f"{base}?user_id={uid}", token)
        content = _settings(st, cur, a.profile)
        if content is None:
            print(json.dumps({"ok": False, "status": st, "resp": _shown(cur), "reason":
                              "the current settings could not be read, so nothing was written; --clear starts from none"}))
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

    body = {"space.ag2.identity": content} if a.profile else content
    st, out = _req(f"{base}?user_id={uid}", token, "PUT", body)
    return _wrote(st, out, content=content)


if __name__ == "__main__":
    sys.exit(main())
