#!/usr/bin/env python3
"""The name this agent introduces itself by: its live s.space display name, never a persona name.

Every self-introduction (the first-contact reply in the owner's DM, the room-onboard greeting, the
tutorial's Getting started page, and the voice and phone prompts through src/agent-display-name.ts)
takes its name from `resolve()`, in this order:

1. `whoami`     - ag2.whoami's `actor.display_name`, asked as the agent itself: a relay credential
                  this install holds (the connection row recorded for it first, then its other
                  connections and the gateway bridge's own) is exchanged for a short-lived MCP token.
                  Only an answer for this same agent counts.
                  It still answers where the homeserver refuses anonymous profile reads.
2. `profile`    - the agent's current Matrix profile displayname from its homeserver, read
                  anonymously. Both are the name s.space shows for it, so a rename there is picked
                  up on the next greeting.
3. `connection` - the `agent_display_name` the gateway listed for this same agent when the
                  connection was made (<workspace>/state/connections.json), for when (1-2) are offline.
4. `configured` - SUTANDO_DISPLAY_NAME, else AGENT_DISPLAY_NAME (environment, else the AG2 Space
                  channel env file).
5. `none`       - no name: the agent states none.

A name is never made from the mxid (`@sky-lark-vm-stand.agent` is not "Sky Lark Vm Stand"),
and a Stand persona name (stand-identity.json) or a codename is never used: the people greeted know
the agent by its s.space display name only. The agent's mxid is $AGENT_MXID, else
the channel env file's, else the launcher-named device file or channels/ag2space/.env, else the one
<workspace>/state/connections.json records for this session.

CLI (what an agent runs before introducing itself):
    python3 src/agent_display_name.py [--room ROOM] [--agent-mxid MXID] [--offline] [--json]
prints the name (with --json: {"name", "source", "agent_mxid"}). With no name it prints an empty
line and says on stderr not to state one. It never fails, and never prints a credential. Stdlib only.
With --room, a room whose connection names no identity, or that no connection serves, resolves with
no mxid (tier 4 only): another server's room never borrows the primary agent's name.
--offline skips tiers 1-2 (no network), for a caller that cannot wait on the homeserver.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Mapping, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

NAME_MAX = 64
CONFIGURED_VARS = ("SUTANDO_DISPLAY_NAME", "AGENT_DISPLAY_NAME")
PROFILE_TIMEOUT = 5
USER_AGENT = "sutando-agent-name/1"
MXID = re.compile(r"^@([^:\s]+):([A-Za-z0-9.\-]+(?::\d+)?)$")
WHOAMI_TOOL = "ag2.whoami"
MCP_PROTOCOL_VERSION = "2025-06-18"
MCP_REPLY_MAX = 1 << 20
MAX_TOKENS = 4  # each is a mint on its agent's rate limit
# The whole whoami tier; with the profile tier's 2 x 5 s it stays inside the voice wrapper's 20 s.
WHOAMI_BUDGET = 8.0
ATTEMPT_SETUP_S = 3  # the cap on each of discovery and the mint: ag2_sparrow.mcp_auth's HTTP_TIMEOUT_S
MIN_TRY_S = 1.0  # each try spends a mint on the agent's rate limit: none starts with less time left

Fetch = Callable[[str], bytes]
Whoami = Callable[[str, float], Mapping]  # (relay token `url|secret`, monotonic deadline) -> ag2.whoami's answer


def clean(name: object) -> str:
    """`name` single-spaced and cut to NAME_MAX; '' for anything that is not a non-blank string."""
    return " ".join(name.split())[:NAME_MAX] if isinstance(name, str) else ""


def https_get(url: str) -> bytes:
    # The homeserver's edge refuses urllib's default User-Agent with a 403.
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=PROFILE_TIMEOUT) as resp:
        return resp.read(65536)


def is_id_name(name: str, mxid: str) -> bool:
    """Whether `name` is only `mxid` or its localpart, as a server fills an unset display name."""
    m = MXID.match(mxid or "")
    if not m:
        return False
    local = m.group(1)
    forms = (mxid, mxid[1:], local, re.sub(r"\.agent$", "", local))
    # Tiers cap names at NAME_MAX, so a long id echo arrives cut: compare the cut forms too.
    return clean(name).lower() in {f.lower() for form in forms for f in (form, clean(form))}


def bridge_token(environ: Optional[Mapping[str, str]] = None) -> str:
    """The relay token (`url|secret`) the gateway bridge given `environ` would use, by the shared discovery's
    order and refusals (environment, REMOTE_TASK_TOKEN_FILE, channel env files); the vault is not read here."""
    import connections
    connections._mcp_auth()  # puts this checkout's ag2_sparrow package on the path
    from ag2_sparrow import gateway_credential_io as io, gateway_credential_sources as sources
    env = os.environ if environ is None else environ
    got = sources.discover(env, io.channel_env_files(env), read_token_file=io.read_file)
    return f"{got.url}|{got.token}" if got.url and got.token and not got.fatal else ""


def relay_tokens(mxid: str, environ: Optional[Mapping[str, str]] = None, workspace: Optional[Path] = None):
    """Yield, lazily and at most MAX_TOKENS, the relay tokens (`url|secret`) this install holds for its own
    connections: the row recorded for `mxid`, `bridge_token`, the record's other rows on `mxid`'s server, the
    channel's `AG2_REMOTE_TOKEN_<INST>` launch keys (never another worker's). A seat, or a process whose
    credentials were handed in, yields only `bridge_token`. whoami_name drops one that answers for another agent."""
    import connections
    from channel_token import credentials_injected  # it also puts the shared credential contract on the path
    from gateway_credential_sources import is_seat
    env = os.environ if environ is None else environ
    rows, workers, host = [], set(), not (credentials_injected(env) or is_seat(env))
    if host:
        server = connections.server_of_mxid(mxid)
        every = [r for r in connections.read_rows(workspace) if isinstance(r, dict)]
        workers = {k for r in every if r.get("worker") and r.get("agent_mxid") != mxid
                   for k in (r.get("token_ref"), *(r.get("launch_keys") or ()))}
        rows = [r for r in every if not r.get("disabled") and str(r.get("server") or "").lower() == server
                and r.get("token_ref") not in workers]

    def row_tokens(own: bool):
        for row in rows:
            if (row.get("agent_mxid") == mxid) == own:
                with contextlib.suppress(Exception):
                    yield connections.connection_credential(row, env)[1]

    def launch_keys():
        return (t for k, t in connections.channel_launch_keys(env).items() if k not in workers) if host else ()

    seen = set()
    for tier in (lambda: row_tokens(True), lambda: [bridge_token(env)], lambda: row_tokens(False), launch_keys):
        try:
            for token in tier():
                if token not in seen and connections.gateway_url_of(token):
                    seen.add(token)
                    yield token
                    if len(seen) >= MAX_TOKENS:
                        return
        except Exception:  # noqa: BLE001 - an unreadable source leaves the next one
            continue


def ask_whoami(token: str, deadline: float) -> Mapping:
    """ag2.whoami as the agent the relay `token` belongs to. Its relay exchanges the secret for a short-lived
    MCP token (ag2_sparrow.mcp_auth's discovery and mint), sent only to the MCP endpoint the relay names;
    neither is kept. Discovery and the mint each get ATTEMPT_SETUP_S and the call PROFILE_TIMEOUT, or what is
    left until `deadline` (time.monotonic) when that is less. Raises on any failure."""
    import connections
    auth = connections._mcp_auth()
    secret = connections.secret_of(token)

    def left(cap: float) -> float:
        got = min(cap, deadline - time.monotonic())
        if got <= 0:
            raise TimeoutError("the whoami tier is out of time")
        return got

    mint_url, mcp_url = auth.discover(connections.gateway_url_of(token), secret, timeout=left(ATTEMPT_SETUP_S))
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": WHOAMI_TOOL, "arguments": {}}}).encode()
    req = urllib.request.Request(mcp_url, data=body, method="POST", headers={
        "Authorization": f"Bearer {auth.mint(mint_url, secret, timeout=left(ATTEMPT_SETUP_S))}",
        "Content-Type": "application/json", "Accept": "application/json",
        "MCP-Protocol-Version": MCP_PROTOCOL_VERSION, "User-Agent": auth.USER_AGENT})
    try:
        # No redirect: urllib would carry the bearer to wherever it points.
        with urllib.request.build_opener(auth._NoRedirect).open(req, timeout=left(PROFILE_TIMEOUT)) as resp:
            result = json.loads(resp.read(MCP_REPLY_MAX)).get("result")
    except urllib.error.HTTPError as e:
        e.close()
        raise
    if not isinstance(result, dict) or result.get("isError"):
        return {}
    if isinstance(result.get("structuredContent"), dict):
        return result["structuredContent"]
    for item in reversed(result.get("content") or []):
        with contextlib.suppress(Exception):
            got = json.loads(item.get("text") or "")
            if isinstance(got, dict):
                return got
    return {}


def whoami_name(mxid: str, whoami: Optional[Whoami] = None, environ: Optional[Mapping[str, str]] = None,
                workspace: Optional[Path] = None) -> str:
    """`mxid`'s display name as ag2.whoami gives it to the agent itself; '' when no relay token of this
    agent's answers for `mxid` within WHOAMI_BUDGET (another agent's answer is never taken)."""
    if not MXID.match(mxid or ""):
        return ""
    deadline = time.monotonic() + WHOAMI_BUDGET
    got: list = []
    # Socket timeouts bound each read, not a slow transfer: the budget is a hard wall-clock bound.
    worker = threading.Thread(target=lambda: got.append(_whoami_tries(mxid, whoami, environ, workspace, deadline)),
                              daemon=True)
    worker.start()
    worker.join(WHOAMI_BUDGET)
    return got[0] if got else ""


def _whoami_tries(mxid: str, whoami: Optional[Whoami], environ: Optional[Mapping[str, str]],
                  workspace: Optional[Path], deadline: float) -> str:
    def room() -> bool:
        # Every request of a try is held to the deadline, so a try starts whenever MIN_TRY_S is left.
        return deadline - time.monotonic() > MIN_TRY_S

    try:
        tokens = relay_tokens(mxid, environ, workspace)
        while room():
            token = next(tokens, None)
            if token is None or not room():
                break
            try:
                actor = (whoami or ask_whoami)(token, deadline).get("actor")
            except Exception:  # noqa: BLE001 - a refused or unreachable credential leaves the next one
                continue
            if isinstance(actor, dict) and actor.get("id") == mxid:
                return clean(actor.get("display_name"))
    except Exception:  # noqa: BLE001 - no readable credential leaves the next tier
        pass
    return ""


def profile_name(mxid: str, fetch: Optional[Fetch] = None) -> str:
    """The mxid's Matrix profile displayname from its homeserver; '' on any failure."""
    m = MXID.match(mxid or "")
    if not m:
        return ""
    fetch = fetch or https_get
    server = m.group(2)
    base = f"https://{server}"
    with contextlib.suppress(Exception):
        known = json.loads(fetch(f"https://{server}/.well-known/matrix/client"))
        url = str(known["m.homeserver"]["base_url"])
        if url.startswith("https://"):
            base = url
    try:
        got = json.loads(fetch(f"{base.rstrip('/')}/_matrix/client/v3/profile/"
                               f"{urllib.parse.quote(mxid, safe='')}/displayname"))
    except Exception:  # noqa: BLE001
        return ""
    return clean(got.get("displayname")) if isinstance(got, dict) else ""


def connection_name(mxid: str, workspace: Optional[Path] = None) -> str:
    """The display name the gateway listed for `mxid` on its connection row; '' when none."""
    if not mxid:
        return ""
    try:
        import connections
        rows = connections.read_rows(workspace)
    except Exception:  # noqa: BLE001 - an unreadable record leaves the next tier
        return ""
    return next((clean(r.get("agent_display_name")) for r in rows
                 if isinstance(r, dict) and r.get("agent_mxid") == mxid and clean(r.get("agent_display_name"))), "")


def configured_name(environ: Optional[Mapping[str, str]] = None) -> str:
    """SUTANDO_DISPLAY_NAME, else AGENT_DISPLAY_NAME, from the environment or the channel env file."""
    from channel_credentials import channel_value
    for var in CONFIGURED_VARS:
        with contextlib.suppress(Exception):
            name = clean(channel_value(var, environ))
            if name:
                return name
    return ""


def agent_mxid(environ: Optional[Mapping[str, str]] = None) -> str:
    """This agent's mxid: $AGENT_MXID, else the AG2 Space channel env file the room tooling
    resolves, else the launcher-named device file or channels/ag2space/.env read directly (a file
    that holds the identity but no usable token), else the connection record; '' when none names one."""
    from channel_credentials import channel_value
    from channel_token import token_from_env_file
    from util_paths import claude_home_path
    env = os.environ if environ is None else environ
    found = channel_value("AGENT_MXID", env)
    if found:
        return found
    files = [Path(p) for p in ((env.get("AG2_DEVICE_ENV") or "").strip(),) if p]
    with contextlib.suppress(Exception):
        files.append(claude_home_path("channels") / "ag2space" / ".env")
    return next((v for v in (token_from_env_file("AGENT_MXID", f) for f in files if f.is_file()) if v), "") \
        or recorded_mxid(env)


def recorded_mxid(environ: Mapping[str, str]) -> str:
    """The mxid <workspace>/state/connections.json records for this session: the primary connection's, or in a
    pool worker's session that worker's own; '' for a worker with none, which is never named as the core."""
    import connections
    worker = connections.session_worker(environ)
    row = connections.worker_home_identity(worker) if worker else connections.primary_row()
    return str((row or {}).get("agent_mxid") or "").strip()


def resolve(mxid: Optional[str] = None, *, fetch: Optional[Fetch] = None, whoami: Optional[Whoami] = None,
            environ: Optional[Mapping[str, str]] = None,
            workspace: Optional[Path] = None, offline: bool = False) -> Tuple[str, str]:
    """(name, source) for this agent's self-introduction, in the order the module docstring gives;
    `offline` skips the two live tiers."""
    if mxid is None:
        try:
            mxid = agent_mxid(environ)
        except Exception:  # noqa: BLE001 - no identity leaves the configured tier
            mxid = ""
    mxid = (mxid or "").strip()
    for source, name in (("whoami", lambda: "" if offline else whoami_name(mxid, whoami, environ, workspace)),
                         ("profile", lambda: "" if offline else profile_name(mxid, fetch)),
                         ("connection", lambda: connection_name(mxid, workspace)),
                         ("configured", lambda: configured_name(environ))):
        try:
            got = name()
        except Exception:  # noqa: BLE001 - a failing tier leaves the next one
            got = ""
        if got and not is_id_name(got, mxid):
            return got, source
    return "", "none"


def _main(argv) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--room", default="", help="the room the introduction is posted in")
    ap.add_argument("--agent-mxid", default="", help="this agent's mxid, when already known")
    ap.add_argument("--offline", action="store_true", help="skip the live profile lookup")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    mxid = args.agent_mxid.strip() or None
    if mxid is None and args.room:
        try:
            from channel_credentials import room_agent_mxid
            mxid = room_agent_mxid(args.room)  # None: one connection; '': none named for this room
        except Exception:  # noqa: BLE001 - no connection serves the room: never borrow the primary's
            mxid = ""
    if mxid is None:
        with contextlib.suppress(Exception):
            mxid = agent_mxid()
    name, source = resolve(mxid or "", offline=args.offline)
    if args.json:
        print(json.dumps({"name": name, "source": source, "agent_mxid": mxid or ""}))
    else:
        print(name)
    if not name:
        print("agent_display_name: your display name could not be read. Do not state a name, "
              "and never make one from your user id.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
