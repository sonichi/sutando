#!/usr/bin/env python3
# DEPRECATION NOTICE: room ops is being replaced by the AG2 Space MCP; use its room Actions.
# Kept only as the fallback when the MCP is unreachable (see SKILL.md).
"""room-ops · media — send / fetch native media for an agent.

Native uploaded media both ways (the discord-bridge att.save inbound + [file:]
outbound parity). Gateway-only; the gateway does the Matrix media-repo upload/
download + membership enforcement. Outbound is constrained by a path allowlist
(ROOM_MEDIA_ALLOW) + a size ceiling (MAX_BYTES).
"""
from __future__ import annotations

import base64
import mimetypes
import os
import tempfile
from urllib.parse import parse_qs, unquote, urlsplit

from _gateway import (account_refusal, gate_allows, load_gate, gateway, http_request, degrade_reason_from, redirected,
                    quote, HTTPError, URLError)
from relations import RelationError, relation_fields
import action as _action

MAX_BYTES = 25 * 1024 * 1024
# The hosted MCP's request-body limit in production, less room for the JSON-RPC envelope;
# an upload whose Action arguments fit goes through room.media.upload, a larger one the media route.
ACTION_BODY_MAX = 16 * 1024 * 1024 - 64 * 1024
UPLOAD_ACTION = "room.media.upload"


def _result(ok, *, path=None, ref=None, room_id=None, reason=None, bytes_=None):
    return {"ok": bool(ok), "room_id": room_id, "ref": ref, "path": path,
            "bytes": bytes_, "reason": reason}


def _safe_name(name):
    return os.path.basename(name or "media.bin").replace("\x00", "") or "media.bin"


def outbox_dir():
    """The dedicated per-agent outbox the skill owns (ROOM_MEDIA_OUTBOX, else a
    fixed subdir of the temp dir). Only files placed HERE are sendable by default."""
    return os.environ.get("ROOM_MEDIA_OUTBOX") or os.path.join(tempfile.gettempdir(), "sutando-media-outbox")


def _allowed_prefixes():
    env = os.environ.get("ROOM_MEDIA_ALLOW")
    if env:
        return [os.path.realpath(p) for p in env.split(os.pathsep) if p]
    # Fail (mostly) closed: default to ONLY a dedicated per-agent outbox — NOT
    # the whole OS temp dir. Otherwise any file that happens to live under /tmp
    # would be silently uploadable. Callers who need to send from elsewhere set
    # ROOM_MEDIA_ALLOW explicitly.
    return [os.path.realpath(outbox_dir())]


def _path_allowed(path):
    real = os.path.realpath(path)
    return any(real == p or real.startswith(p + os.sep) for p in _allowed_prefixes())


def _inbox_dir(dest_dir=None):
    import urllib.parse  # only used for ref-name fallback
    d = dest_dir or os.environ.get("ROOM_MEDIA_INBOX") or os.path.join(tempfile.gettempdir(), "sutando-media-inbox")
    os.makedirs(d, exist_ok=True)
    return d, urllib.parse


def _media_context(ref, room_id):
    parsed = urlsplit(ref)
    if parsed.scheme not in ("mxc", "https", "http") or parsed.fragment or parsed.username or parsed.password:
        raise ValueError("expected an MXC ref or gateway media link")
    if parsed.scheme != "mxc":
        rooms = parse_qs(parsed.query).get("room_id", [])
        if len(rooms) > 1 or (rooms and room_id and rooms[0] != room_id):
            raise ValueError("media link room_id conflicts with --room")
        room_id = room_id or (rooms[0] if rooms else None)
    if not room_id:
        raise ValueError("media fetch requires --room (or room_id in a gateway media link)")
    return parsed, room_id


def _mxc_ref(parsed, base):
    if parsed.scheme == "mxc":
        if parsed.query:
            raise ValueError("MXC refs cannot contain a query")
        parts = [parsed.netloc, parsed.path.removeprefix("/")]
    else:
        gateway_url = urlsplit(base)
        def origin(url):
            return url.scheme, url.hostname, url.port or {"https": 443, "http": 80}.get(url.scheme)
        prefix = gateway_url.path.rstrip("/") + "/v1/media/"
        if origin(parsed) != origin(gateway_url) or not parsed.path.startswith(prefix):
            raise ValueError("media link is not under the selected gateway")
        parts = parsed.path[len(prefix):].split("/")
    parts = [unquote(part) for part in parts]
    if len(parts) != 2 or any(not p or p in (".", "..") or "/" in p or "\\" in p
                              or not p.isprintable() or any(c.isspace() for c in p) for p in parts):
        raise ValueError("expected media server and media id")
    return "mxc://" + "/".join(parts)


def fetch_media(ref, agent_mxid=None, room_id=None, *, gate=None, dest_dir=None):
    """Ask the gateway to fetch media `ref` and save it locally; return its path."""
    agent_mxid = agent_mxid or os.environ.get("AGENT_MXID")
    if not ref:
        return _result(False, reason="no media ref given", room_id=room_id)
    try:
        parsed, room_id = _media_context(ref, room_id)
    except ValueError as e:
        return _result(False, ref=ref, room_id=room_id, reason=str(e))
    gate = load_gate() if gate is None else gate
    if not gate_allows(agent_mxid, room_id, gate):
        return _result(False, ref=ref, room_id=room_id, reason=f"client gate denied for {agent_mxid}")
    base, headers = gateway(room_id)
    if not base:
        return _result(False, ref=ref, room_id=room_id, reason="no gateway configured")
    from _gateway import urlencode
    try:
        q = {"ref": _mxc_ref(parsed, base)}
    except ValueError as e:
        return _result(False, ref=ref, room_id=room_id, reason=str(e))
    if room_id:
        q["room_id"] = room_id
    url = f"{base}/v1/media/fetch?" + urlencode(q)
    try:
        # Bounded read: at most MAX_BYTES+1 so a hostile gateway returning a huge
        # body can't OOM the agent before the cap check below.
        _, body, hdrs = http_request("GET", url, headers, max_bytes=MAX_BYTES)
    except HTTPError as e:
        return _result(False, ref=ref, room_id=room_id, reason=degrade_reason_from(e))
    except (URLError, TimeoutError) as e:
        return _result(False, ref=ref, room_id=room_id, reason=f"network error: {e}")
    cl = hdrs.get("Content-Length")
    declared_over = cl is not None and cl.isdigit() and int(cl) > MAX_BYTES
    if declared_over or len(body) > MAX_BYTES:
        return _result(False, ref=ref, room_id=room_id, reason=f"media exceeds {MAX_BYTES} bytes")
    inbox, urlparse_mod = _inbox_dir(dest_dir)
    fname = _safe_name(hdrs.get("X-Media-Filename")
                       or os.path.basename(urlparse_mod.urlparse(ref).path) or "media.bin")
    out = os.path.join(inbox, fname)
    try:
        with open(out, "wb") as f:
            f.write(body)
    except OSError as e:
        return _result(False, ref=ref, room_id=room_id, reason=f"write failed: {e}")
    return _result(True, path=out, ref=ref, room_id=room_id, bytes_=len(body))


def _placed(res, answer, via):
    """The send result plus where the server says the post landed: `placement` is thread or
    top_level only when its answer carries `thread_root`, else unknown."""
    answer = answer if isinstance(answer, dict) else {}
    root = answer.get("thread_root")
    placement = ("thread" if root else "top_level") if "thread_root" in answer else "unknown"
    return {**res, "via": via, "thread_root": root, "placement": placement,
            "event_id": answer.get("event_id"), "mxc": answer.get("mxc")}


def _threaded(res, rel):
    """A post asked into a thread is ok only when the server places it in one; it was posted
    either way, so the refusal says not to resend."""
    if not (rel and res["ok"]) or res["placement"] == "thread":
        return res
    if res["placement"] == "top_level":
        res.update(ok=False, state="placement_mismatch",
                   reason="posted, but the server placed it outside the thread; do NOT send it again")
    else:
        res.update(ok=False, state="uncertain",
                   reason="posted, but the server did not confirm the thread, so the file may be in "
                          "the main timeline; do NOT send it again")
    return res


def send_media(room_id, path, agent_mxid=None, *, gate=None, caption=None, thread_root=None,
               operation_id=None):
    """Upload a local file and post it as the agent: through the room.media.upload Action when its
    arguments fit ACTION_BODY_MAX, else through the gateway's media route, which takes no thread
    and no operation id.

    `thread_root` posts it in that message's thread instead of the main timeline; the output's
    `thread_root` is the placement the server reports. `operation_id` makes a re-sent Action the same
    operation. room.media.upload is not a mutation, so the server takes no asked_by for it.
    """
    agent_mxid = agent_mxid or os.environ.get("AGENT_MXID")
    if not room_id:
        return _result(False, reason="no room_id given")
    # Before the gate: a bad id is the caller's typo, and an unthreaded post would be the wrong place.
    if thread_root is not None and not str(thread_root).strip():
        return _result(False, room_id=room_id, reason="--thread-root was given empty; nothing was sent")
    try:
        rel = relation_fields(thread_root=thread_root)
    except RelationError as e:
        return _result(False, room_id=room_id, reason=str(e))
    # Gate FIRST — cheapest deny; don't stat/read files for an unauthorized agent.
    gate = load_gate() if gate is None else gate
    if not gate_allows(agent_mxid, room_id, gate):
        return _result(False, room_id=room_id, reason=f"client gate denied for {agent_mxid}")
    if not path or not os.path.isfile(path):
        return _result(False, room_id=room_id, reason="file not found")
    if not _path_allowed(path):
        return _result(False, room_id=room_id, path=path, reason="path not in ROOM_MEDIA_ALLOW")
    try:
        size = os.path.getsize(path)
    except OSError as e:
        return _result(False, room_id=room_id, reason=f"stat failed: {e}")
    if size > MAX_BYTES:
        return _result(False, room_id=room_id, path=path, reason=f"file exceeds {MAX_BYTES} bytes")
    refused = account_refusal(room_id, caption, files=(path,))
    if refused:
        return _result(False, room_id=room_id, reason=refused)
    try:
        with open(path, "rb") as f:
            content = f.read()
    except OSError as e:
        return _result(False, room_id=room_id, reason=f"read failed: {e}")
    import json
    name = _safe_name(os.path.basename(path))
    b64 = base64.b64encode(content).decode("ascii")
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    arguments = {"data_b64": b64, "mime": mime, "filename": name, "post": True,
                 "caption": caption, **rel}
    if len(json.dumps(arguments)) <= ACTION_BODY_MAX:
        out = _action.run("execute", room_id, UPLOAD_ACTION, arguments, no_task=True,
                          agent_mxid=agent_mxid, operation_id=operation_id, gate=gate)
        res = _result(out.get("ok"), room_id=room_id, path=path, bytes_=size if out.get("ok") else None,
                      reason=None if out.get("ok") else out.get("reason"))
        res.update({k: out[k] for k in ("state", "code", "operation_id") if k in out})
        return _threaded(_placed(res, out.get("result"), "action"), rel)
    # The media route cannot be asked whether it honours a thread or an operation id before it posts.
    if rel:
        return _result(False, room_id=room_id, path=path,
                       reason="file too large for the room.media.upload Action, and posting a file "
                              "this large into a thread is not supported yet; nothing was sent")
    if operation_id:
        return _result(False, room_id=room_id, path=path,
                       reason="file too large for the room.media.upload Action, and the media route "
                              "cannot honour --operation-id; nothing was sent")
    base, headers = gateway(room_id)
    if not base:
        return _result(False, room_id=room_id, reason="no gateway configured")
    headers = {**headers, "Content-Type": "application/json"}
    payload = json.dumps({"filename": name, "content_b64": b64, "caption": caption}).encode()
    url = f"{base}/v1/rooms/{quote(room_id)}/media"
    try:
        _, body, _ = http_request("POST", url, headers, data=payload)
    except HTTPError as e:
        unclear = redirected(e, "look in the room (`read`) before you send it again")
        if unclear:
            return _result(True, room_id=room_id, path=path, reason=unclear)
        return _result(False, room_id=room_id, path=path, reason=degrade_reason_from(e, write=True))
    except (URLError, TimeoutError) as e:
        return _result(False, room_id=room_id, path=path, reason=f"network error: {e}")
    try:
        answer = json.loads(body or b"{}")
    except ValueError:
        answer = {}
    return _placed(_result(True, room_id=room_id, path=path, bytes_=size), answer, "media_route")
