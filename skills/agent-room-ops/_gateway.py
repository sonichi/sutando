#!/usr/bin/env python3
# DEPRECATION NOTICE: room ops is being replaced by the AG2 Space MCP; use its room Actions.
# Kept only as the fallback when the MCP is unreachable (see SKILL.md).
"""Shared gateway plumbing for the room-ops capabilities (read / media / react / …).

Every room-ops module is a thin **gateway-only** client: it speaks the stable
`/v1` gateway protocol and holds NO platform/AppService token — the gateway/broker
(box-side) owns the platform creds and does the privileged Matrix ops +
authoritative membership enforcement. This module centralises the pieces every
capability shares so they aren't copy-pasted per module:

  - gateway coordinates (GATEWAY_URL / token from env/vault; RELAY_* honored as aliases)
  - the optional per-agent default-deny client gate (defense-in-depth; the gateway
    is the real membership boundary)
  - HTTP helpers (json / bytes) + a uniform degrade-reason mapping

No platform literals live here.
"""
from __future__ import annotations

import dataclasses
import io
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

if os.path.dirname(os.path.abspath(__file__)) not in sys.path:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import same_host_open  # noqa: E402
import write_outcome  # noqa: E402

HTTP_TIMEOUT = 15


# --------------------------------------------------------------------------- #
# Optional client gate (defense-in-depth; gateway enforces membership)
# --------------------------------------------------------------------------- #
def gate_path(env_key="ROOM_OPS_GATE", default_name="room-ops-gate.json"):
    # The default resolves relative to THIS skill dir (not cwd), so a gate file
    # placed beside the skill is found regardless of the caller's cwd — the
    # client default-deny stays reliable instead of silently None->allow when
    # the process runs from elsewhere. Callers should still set ROOM_OPS_GATE to
    # the workspace-resolved path for the real gate.
    return os.environ.get(env_key) or os.path.join(os.path.dirname(__file__), default_name)


def load_gate(path=None, env_key="ROOM_OPS_GATE"):
    """Missing file -> None (defer to the gateway). Present -> dict (default-deny)."""
    path = path or gate_path(env_key)
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return None
    except (json.JSONDecodeError, OSError):
        return {}


def gate_allows(agent_mxid, room_id, gate):
    """`gate is None` -> no client pre-filter (gateway enforces). Else default-deny."""
    if gate is None:
        return True
    entry = gate.get(agent_mxid)
    if not isinstance(entry, dict):
        return False
    if room_id and room_id in (entry.get("rooms") or []):
        return True
    return bool(entry.get("all_member_rooms"))


# --------------------------------------------------------------------------- #
# Gateway coordinates + HTTP
# --------------------------------------------------------------------------- #
def _core_src_on_path():
    """Put the core `src/` on sys.path so shared helpers import. False if absent."""
    cur = os.path.dirname(os.path.abspath(__file__))
    while True:
        cand = os.path.join(cur, "src")
        if os.path.isfile(os.path.join(cand, "channel_token.py")):
            if cand not in sys.path:
                sys.path.insert(0, cand)
            return True
        parent = os.path.dirname(cur)
        if parent == cur:
            return False
        cur = parent


def _channel_env_file():
    """Path to the ag2space channel `.env`, or None when it cannot be located.

    room-ops IS the ag2space transport, so its credential lives beside the other
    providers' — `channel_token.py` states the rule: each bridge reads its own
    `channels/<name>/.env`. Returned rather than inlined so tests can shadow this
    boundary the way they already shadow the vault.

    The dir is REMOTE_TASK_CHANNEL_DIR, the same expression the gateway bridge
    uses; hardcoding "ag2space" made every lane read PROD's credential. Which
    file in it is the shared resolver's pick (`channel_env_resolve`), so an
    install signed in only on a secondary homeserver reads that lane's token.
    """
    try:
        if not _core_src_on_path():
            return None
        from util_paths import claude_home_path
        from channel_env_resolve import resolve_channel_env
        channel_dir = os.environ.get("REMOTE_TASK_CHANNEL_DIR") or "ag2space"
        picked = resolve_channel_env(claude_home_path("channels"), channel_dir)
        if picked is not None:
            return str(picked)
        # No file holds a token: a `.env` with only the URL still answers the URL tier.
        p = claude_home_path("channels", channel_dir, ".env")
        return p if os.path.isfile(p) else None
    except Exception:
        return None


def _from_channel_env(names, env_file=None):
    """First non-empty value among `names` in the channel `.env`; '' if none.

    Sits between the process env and the vault, so an exported value still wins
    and a stored one still loses. Alias set matches the VAULT tier (which
    includes the legacy AG2_REMOTE_TOKEN), not the narrower env chain.
    """
    try:
        env_file = _channel_env_file() if env_file is None else env_file
        if env_file is None:
            return ""
        if not _core_src_on_path():
            return ""
        from channel_token import token_from_env_file
        from pathlib import Path
    except Exception:
        return ""
    for var in names:
        # token_from_env_file is already total on OSError; UnicodeDecodeError is
        # not an OSError, so decode failures would otherwise read as "no token".
        try:
            got = token_from_env_file(var, Path(env_file))
        except (OSError, UnicodeDecodeError):
            return ""
        if got:
            return got
    return ""


def _active_lane_value(names):
    """First of `names` the desktop's active lane sets (`channel_env_resolve.active_lane_values`):
    a host signed in only on a secondary homeserver has no primary token. '' for a lane bridge."""
    try:
        if os.environ.get("REMOTE_TASK_CHANNEL_DIR") or not _core_src_on_path():
            return ""
        from channel_env_resolve import active_lane_values
        from util_paths import claude_home_path
        found = active_lane_values(claude_home_path("channels"), "ag2space", names)
    except Exception:
        return ""
    return next((found[n] for n in names if n in found), "")


def _token_from_vault(vault_get=None):
    """Vault fallback for the gateway bearer — parity with the channel bridges
    (sonichi#2638) and the sparrow bridge.

    gateway() resolves the token from GATEWAY_TOKEN / RELAY_TOKEN /
    REMOTE_TASK_TOKEN in the process env; when the launcher didn't export any of
    them (the desktop-spawned core is the case that bites — its supervisor uses a
    fixed env whitelist), `vault set REMOTE_TASK_TOKEN <url|secret>` should still
    arm room ops. Nothing here read the vault, so it was a silent no-op — even
    though this module's own docstring already promised "token from env/vault".
    This closes that gap and makes the code match the doc.

    Reuses the shared core policy `channel_token.token_from_vault` (never copies
    it); total-failure-safe; the value is never logged. Tries the names gateway()
    honors, then the legacy `AG2_REMOTE_TOKEN` alias. Prefer the **combined**
    onboarding value (`https://<gateway>|<secret>`) so the URL travels with the
    token: a vault-set BARE secret with no REMOTE_TASK_URL env resolves a bearer
    but no base, which degrades to "no gateway configured" exactly as an env-only
    bare secret does today (caller-consistent — the vault tier adds no new URL
    obligation).
    """
    try:
        if not _core_src_on_path():
            return ""
        from channel_token import token_from_vault
    except Exception:
        return ""
    for var in ("GATEWAY_TOKEN", "RELAY_TOKEN", "REMOTE_TASK_TOKEN", "AG2_REMOTE_TOKEN"):
        tok = token_from_vault(var, vault_get=vault_get)
        if tok:
            return tok
    return ""


def _credential_contract():
    """Import the vendored shared credential contract (generated from
    shared/ag2_gateway_credentials.py — see #2668). Flat sibling import with
    a skill-dir sys.path assist for importlib-loaded contexts (tests load
    this module by file path). This is import plumbing, NOT a fallback
    resolver — there is exactly one parsing implementation."""
    try:
        import gateway_credentials as _gc
    except ImportError:
        d = os.path.dirname(os.path.abspath(__file__))
        if d not in sys.path:
            sys.path.insert(0, d)
        import gateway_credentials as _gc
    return _gc


class RoomConnectionError(RuntimeError):
    """The room's server has no usable connection on this install; never another server's token."""


# The task this process's posts answer (room_ops `--task-file`); None is no task, "" a missing one.
_TASK_FILE = None


def set_task_file(path):
    global _TASK_FILE
    _TASK_FILE = path


def task_only_read(path):
    """Why a post for this task is refused: its message was only read (`watched_tasks`); "" when it may go."""
    if not path or not _core_src_on_path():
        return ""
    try:
        import watched_tasks
    except ImportError:         # an older core: its tasks carry no such words
        return ""
    return watched_tasks.REFUSED if watched_tasks.file_only_read(path) is not False else ""


def _room_credential(room_id):
    """(gateway_url, token) the core's `connections.room_credential` names for `room_id`, or None
    to keep the single-connection chain below. Raises RoomConnectionError on its refusal."""
    try:
        if not _core_src_on_path():
            return None
        import connections
    except Exception:
        return None
    try:
        return connections.room_credential(room_id, task_file=_TASK_FILE)
    except connections.ConnectionsError as e:
        raise RoomConnectionError(str(e)) from None


def gateway(room_id=None):
    """Return (base_url, headers). base is '' when no gateway is configured.

    On an install with several connections the connection is chosen by the
    room's server (`connections.room_credential`); no room means the primary.

    PR2 of the credential-contract migration (#2668): parsing/precedence now
    delegates to the vendored shared contract; this facade keeps only the
    room-ops runtime pieces (the vault tier and header shape). Named
    behavior change vs the legacy resolver (enabling-only, ratified in
    #2668): combined onboarding tokens now also split on `%7C`/`%7c` and
    with a case-insensitive scheme — tokens that previously failed auth on
    room-ops (sent whole as the bearer) now work, matching sparrow.

    Env chain is DELIBERATELY unchanged: GATEWAY_TOKEN > RELAY_TOKEN >
    REMOTE_TASK_TOKEN (room-ops has never read AG2_REMOTE_TOKEN from env —
    the vault tier still tries it), URL: GATEWAY_URL > RELAY_URL >
    REMOTE_TASK_URL > url-from-token. Vault stays last so a stored value
    never shadows a fresher env token.
    """
    gc = _credential_contract()
    routed = _room_credential(room_id)
    if routed is not None:
        explicit_url, raw = routed
    else:
        raw, _name = gc.resolve_alias_precedence(
            os.environ, ("GATEWAY_TOKEN", "RELAY_TOKEN", "REMOTE_TASK_TOKEN"))
        token_names = ("GATEWAY_TOKEN", "RELAY_TOKEN", "REMOTE_TASK_TOKEN", "AG2_REMOTE_TOKEN")
        url_names = ("GATEWAY_URL", "RELAY_URL", "REMOTE_TASK_URL")
        lane_raw = ""
        if not raw:
            raw = _from_channel_env(token_names) or (lane_raw := _active_lane_value(token_names))
        if not raw:
            raw = _token_from_vault()
        if lane_raw:
            # The lane's bearer only ever goes to the lane's own relay: its URL key, else the token's.
            explicit_url = _active_lane_value(url_names)
        else:
            explicit_url, _ = gc.resolve_alias_precedence(os.environ, url_names)
            if not explicit_url:
                explicit_url = _from_channel_env(url_names)
    creds = gc.normalize_credentials(raw, explicit_url=explicit_url,
                                     source="resolved" if raw else "none")
    headers = {"User-Agent": "sutando-room-ops/1"}
    if creds.token:
        headers["Authorization"] = f"Bearer {creds.token}"
    return creds.base_url, headers


def account_refusal(room_id, *parts, files=()):
    """Why a post in `room_id` must not go out because it tells this install's account to someone other than
    the owner, or "". Only the owner's own DM is not checked; a copy without the core's `src/` checks nothing.
    Without a task file nobody knows who asked, so it counts as somebody else."""
    if not _core_src_on_path():
        return ""
    try:
        import connections
        from policy.egress import account_identity
        if connections.is_owner_dm(room_id):
            return ""
        asked = ""
        if _TASK_FILE:
            with open(_TASK_FILE, encoding="utf-8", errors="replace") as f:
                asked = account_identity.sender_asked(f.read())[1]
        text = "\n".join(s for part in parts for s in _strings(part))
        names = [n for part in parts for n in _file_names(part)]
        if not account_identity.discloses(text, asked, files, names=names):
            return ""
        return account_identity.REFUSAL + ("" if _TASK_FILE else "; for a post your owner asked for, name their task "
                                           "with --task-file")
    except Exception as e:  # noqa: BLE001 - a post never waits on an account reader
        print(f"account check not run ({type(e).__name__})", file=sys.stderr)
        return ""


def _file_names(value):
    """The file names an Action's arguments carry; one ends in an extension, which a sentence would not."""
    if isinstance(value, dict):
        yield from (v for k, v in value.items() if k in ("filename", "file_name", "name") and isinstance(v, str))
    for v in value.values() if isinstance(value, dict) else value if isinstance(value, (list, tuple)) else ():
        yield from _file_names(v)


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list, tuple)):
        for v in value.values() if isinstance(value, dict) else value:
            yield from _strings(v)


def http_request(method, url, headers=None, data=None, max_bytes=None):
    """Raw request → (status, body_bytes, response_headers). Raises on HTTP error.

    When `max_bytes` is set, the body read is BOUNDED to `max_bytes + 1` so a
    hostile/buggy peer can't OOM us before a higher-layer size cap applies —
    reading one extra byte lets the caller detect overflow without buffering the
    whole (possibly multi-GB) response.
    """
    try:
        req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    except ValueError as e:     # an address without a scheme, say: nothing was asked
        raise write_outcome.NotDone(write_outcome.Outcome(
            write_outcome.NOT_SENT, f"no request could be made to the gateway's address ({type(e).__name__})")) from None
    with same_host_open.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        if max_bytes is not None:
            # Content-Length up-front: if the peer DECLARES an oversize body,
            # don't allocate it at all. Otherwise read at most max_bytes+1 so an
            # undeclared huge body still can't OOM us.
            cl = resp.headers.get("Content-Length")
            if cl is not None and cl.isdigit() and int(cl) > max_bytes:
                body = b""
            else:
                body = resp.read(max_bytes + 1)
        else:
            body = resp.read()
        return resp.status, body, dict(resp.headers)


def http_json(method, url, headers=None, payload=None):
    """JSON request/response. Returns (status, parsed_json)."""
    data = json.dumps(payload).encode() if payload is not None else None
    h = dict(headers or {})
    if data is not None:
        h.setdefault("Content-Type", "application/json")
    status, body, _ = http_request(method, url, h, data)
    return status, json.loads(body.decode("utf-8") or "{}")


def degrade_reason(code):
    """Uniform reason for a non-2xx the caller should degrade on (never raise)."""
    if code == 404:
        return "verb unimplemented (404)"
    if code == 401:
        # 401 = the gateway could not authenticate the bearer at all (missing /
        # wrong / un-split combined token) — NOT a membership verdict. Keep this
        # distinct from 403 so a token problem isn't misread as "not a member".
        return "auth failed — check the gateway bearer token (401)"
    if code == 403:
        # A 403 has many causes (tier, grant, membership, a filter in between): only its own words name one.
        return "refused (403); the server gave no reason"
    return f"HTTP {code}"


# Not "auth-ish codes": codes where a wrong reason sends someone to the wrong
# subsystem (401 = the bearer, 403 = authorization), so the server's text is appended.
AUTH_STATUSES = frozenset({401, 403})


WORDS_MAX = 500
_ERROR_CODE = re.compile(r"[A-Za-z0-9_.-]{1,64}")


def cut_words(text, *facts):
    """A server's `text` as it is shown: whole up to WORDS_MAX, else its beginning and a mark that says so, with
    `facts` (an error code, a status) that must not get lost with the rest."""
    text = str(text)
    if len(text) <= WORDS_MAX:
        return text
    return f"{text[:WORDS_MAX]}… ({', '.join([f'cut, {len(text)} characters in all', *map(str, facts)])})"


def server_words(answer, *facts):
    """The error text of an answer's JSON as it is shown, "" when it holds none; the error code beside it is kept."""
    if not isinstance(answer, dict) or not answer.get("error"):
        return ""
    codes = [c for c in (answer.get("errcode"), answer.get("code")) if isinstance(c, str) and _ERROR_CODE.fullmatch(c)]
    return cut_words(answer["error"], *codes, *facts)


def degrade_reason_parsed(code, parsed, page=""):
    """degrade_reason() plus the server's own `{"error": ...}` text, read from a
    body the caller has ALREADY parsed. For the caller that must also inspect
    that body itself — resolve.py tells a broker 404 miss from a missing op by
    it — and so cannot let degrade_reason_from() consume it. Pure; the one
    reading of the server's text, which degrade_reason_from() delegates to.
    `page` is error_answer's word on a web page that came instead."""
    if page:
        return page
    reason = degrade_reason(code)
    server_msg = server_words(parsed, *([] if code in AUTH_STATUSES else [f"HTTP {code}"]))
    if not server_msg:
        return reason
    if code == 403:
        return f"refused (403) (server said: {server_msg})"
    if code in AUTH_STATUSES:
        return f"{reason} (server said: {server_msg})"
    return server_msg


_ERROR_BODY_MAX = 64 * 1024
_CLOUDFLARE = re.compile(r"cloudflare|cf-error|^\s*error code: 1\d{3}\b", re.IGNORECASE)
_RAY = re.compile(r"[0-9A-Fa-f]{8,32}(?:-[A-Za-z]{3})?")


def page_reason(code, headers, raw):
    """Who answered when a web page or a Cloudflare refusal came in place of the server's answer, else "". Nothing
    of a page is quoted but Cloudflare's Ray ID, by which whoever runs it finds the event. A short plain text, as a
    router without the route answers, is no page; a Cloudflare challenge is known by its header, with no body too."""
    headers = headers or {}
    raw = raw[:_ERROR_BODY_MAX].decode("utf-8", "replace").strip()
    challenged = bool(headers.get("cf-mitigated"))
    if not challenged:
        try:
            parsed = json.loads(raw) if raw else None
            if not (isinstance(parsed, dict) and parsed.get("cloudflare_error")):
                return ""
        except (ValueError, RecursionError):
            pass
    if challenged or _CLOUDFLARE.search(raw):
        ray = _RAY.fullmatch((headers.get("cf-ray") or "").strip())
        sender = "from Cloudflare" + (f", Ray ID {ray.group(0)}" if ray else "")
    elif raw.startswith("<") or "html" in (headers.get("Content-Type") or "").lower():
        sender = "with a web page"
    else:
        return ""
    return f"{'refused' if code < 500 else 'answered'} by something in between ({code} {sender})"


def error_answer(err):
    """(the JSON an HTTPError's body carries, or None; page_reason's words when a page came in its place, or "").
    CONSUMES the body."""
    try:
        raw = err.read(_ERROR_BODY_MAX)
    except Exception:  # noqa: BLE001 - a body that cannot be read says nothing
        raw = b""
    page = page_reason(err.code, err.headers, raw)
    if page:
        return None, page
    try:
        return json.loads(raw.decode("utf-8", "replace").strip()), ""
    except (ValueError, RecursionError):
        return None, ""


def degrade_reason_from(err):
    """degrade_reason() plus what the server actually said (`{"error": ...}`).

    CONSUMES the response body: `err.read()` is single-shot, so a caller that
    also wants the parsed body must read it first and use degrade_reason_parsed.
    Measured 2026-09-02: a 403 that read "not a joined member" was really
    "platform grant events.subscribe missing" — a different subsystem entirely."""
    parsed, page = error_answer(err)
    return degrade_reason_parsed(err.code, parsed, page)


def write(post, look, *, base="", key="", harmless=False, proof=lambda answer: answer.get("event_id")):
    """Send one write and say what became of it: (its write_outcome.Outcome, the fields that tell the caller).

    `post()` sends it and returns http_json's (status, answer). `look` says how to see whether it arrived. It is
    sent again only when its end is unknown: under `key`, the dedupe key it carries, where the server at `base`
    recognises one, or once when it is `harmless` (the same write again changes nothing)."""
    _core_src_on_path()     # where the list of servers that know keys is; without it none does
    known = bool(key) and write_outcome.knows_keys(base)

    def once(_left):
        try:
            return write_outcome.of_answer(*post(), proof)
        except HTTPError as e:
            return _refusal(e)
        except (URLError, OSError) as e:
            got = write_outcome.of_error(e)
            return dataclasses.replace(got, why=f"network error: {e}")
        except Exception as e:  # noqa: BLE001 - whatever broke, the request had started
            return write_outcome.of_error(e)
    # A second try has as long as the first one, or it isn't made.
    got = write_outcome.tries(once, pauses=write_outcome.PAUSES_S if known else (1.0,) if harmless else (),
                              total_s=2 * HTTP_TIMEOUT + 2, needs_s=HTTP_TIMEOUT)
    told = {"state": got.state, "reason": got.why or None}
    if got.state == write_outcome.UNKNOWN:
        again = f", or send it again with --key {key}" if known else ""
        told.update(reason=got.words(f"Look first: {look}{again}"),
                    again=f"same key: {key}" if known else f"look first: {look}")
    return got, told


def _refusal(err):
    """write_outcome's reading of an HTTPError, in degrade_reason_from's words."""
    try:
        raw = err.read(_ERROR_BODY_MAX) or b""
    except Exception:  # noqa: BLE001 - a body that cannot be read says nothing
        raw = b""
    err.read = io.BytesIO(raw).read
    got = write_outcome.of_error(err)
    err.read = io.BytesIO(raw).read
    if 300 <= err.code < 400:
        return got if write_outcome.NOT_CERTAIN in got.why else dataclasses.replace(
            got, why=f"the server answered with a redirect (HTTP {err.code})")
    return dataclasses.replace(got, why=degrade_reason_from(err))


def quote(s):
    return urllib.parse.quote(s, safe="")


def urlencode(d):
    return urllib.parse.urlencode(d)


# Re-export the urllib error types so modules catch from one place.
HTTPError = urllib.error.HTTPError
URLError = urllib.error.URLError
