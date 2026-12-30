"""Connections: the install's directory of homeserver gateways, one row per bridge instance.

`<workspace>/state/connections.json` is written here and nowhere else. A row names the
homeserver a gateway belongs to (`server`), the bridge instance that serves it
(`instance`; "" only for the legacy unsuffixed bridge imported from REMOTE_TASK_TOKEN),
the gateway URL exactly as the relay issued it, and the vault key the secret lives under
(`token_ref`). The secret itself never enters this file: `add_connection` stores it
through the secret vault and fails closed when the vault cannot take it.

Adding is two-step and source-agnostic (a pasted code, a browser flow, an env var all
arrive as a token): `preview_connection` asks the gateway embedded in the token who the
token is, and `add_connection` saves only when the caller's `expected_server` matches
what that preview says now. Adding is idempotent per server, never changes which row is
primary (the first row ever saved becomes primary; `set_primary` is the one way to move
it), and starts no bridge by itself: `launch` does, one bridge per plan entry, and `start` is
`launch` unless a bridge already holds the lease (the HTTP add starts the new row with it).

This list is the install's instance directory. It never widens the Sutando Cloud bearer
allowlist or any other authorization: a row only tells startup which bridge to launch.

Writers go through one lock file beside the record, publish by temp file + `os.replace`,
and refuse a record over `MAX_BYTES` or off-schema on read. `status_for` joins a row
read-only with the bridge's own `state/gateway-status[.<instance>].json` and the launch
record `launch` leaves, into one `state`: pending, connected, disconnected, failed or parked
(disabled by the owner), plus `running`: whether a bridge is proven to hold the row's lease.

Which process runs a bridge is read only from the bridge's own lease, through `workspace_lock`'s
reader (`bridge_pid`): a lease that proves no holder is a refusal, never pid 0, and only a pid
proven to be the lease's writer is ever signalled; a record written for another role, workspace or
schema proves nothing. `launch` keeps the record lock until its child is proven, by that same check,
to hold the lease or has exited; an exit is a success only when another holder is proven live.

`disconnect` stops a row's bridge and then marks it `disabled`, keeping the row, the vault secret
and the launch record: the plan skips a disabled row, so a restart leaves it down until
`reconnect` clears the flag. A bridge that will not stop leaves the row as it was
(`BridgeStillRunning`); the primary cannot be disconnected while it is primary, and a
disabled row cannot become primary. `update_token` replaces the secret under a row's existing
`token_ref` with a new code for the same server and agent (anything else is refused by code),
clears the flag and relaunches; it is refused while a higher-precedence source (the row's
environment variable) would shadow the vault. The legacy unsuffixed row is the environment's:
`disconnect` and `update_token` refuse it (`LegacyRowUnmanaged`); a fresh code for its server goes
through `add_connection`, which adopts it into a named row and retires the legacy one (`legacy_readopt`
in `CAPABILITIES`). Every such refusal is a
`Refusal` whose `CODE` each surface returns unchanged.

`promote` moves the primary in one operation while the old primary's bridge runs, the legacy one
included: it flips the primary, (re)launches the new row's bridge so it carries the proactive room
and waits for that bridge to report a gateway poll. The old owner's bridge keeps running as a
secondary, answering its own homeserver's rooms; only the primary owns unaddressed messages
(`owns_unaddressed`, `event_owner_lanes`). Parking is explicit: `park` stops one row's bridge and
marks it `parked`, `park_legacy` parks every lane but the primary's (the final cutover), and
`promote(park=True)` parks the old owner once the new bridge connects. A parked row stays in the
record, the plan skips it and the legacy bridge stands down on it (`legacy_parked`), until
`unpark` (or a `promote` back) clears the flag.

A row's `server_source` says where its server came from: `identity` (the resolver's
registered DotSpace for the gateway host, confirmed by the gateway's own agent listing),
`resolver` (the registered DotSpace alone) or `gateway` (the host itself, provisional). Two
tokens for one registered homeserver's endpoints collapse onto one row; a provisional row
matches only its own gateway host, and a later identity re-keys it in place, slug kept.
"""
from __future__ import annotations

import json
import logging
import os
import re
import signal
import subprocess
import sys
import contextlib
import datetime
import glob
import hashlib
import http.client
import ipaddress
import socket
import stat
import ssl
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, Mapping, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

import private_file  # noqa: E402
import workspace_lock  # noqa: E402
from file_lock import locked_file  # noqa: E402

STATE_NAME = "connections.json"
LOCK_NAME = "connections.lock"
LAUNCH_DIR = "connections-launch"
SCHEMA_VERSION = 1
MAX_BYTES = 256 * 1024
MAX_ROWS = 64

PRIMARY_TOKEN_REF = "REMOTE_TASK_TOKEN"
INSTANCE_TOKEN_PREFIX = "AG2_REMOTE_TOKEN_"
ADDED_BY = ("login", "owner", "ui", "env", "agent_link")
# A pool worker's id, as the worker pool's roster spells it (pool_roster.WORKER_ID_RE). A row that
# names one is that worker's own identity: never primary, never a core lane (`_core_rows`).
WORKER_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
STATES = ("pending", "connected", "disconnected", "failed", "parked")
SERVER_SOURCES = ("identity", "resolver", "gateway")
# The bridge's own GATEWAY_INSTANCE charset; a row that fails it could never launch.
INSTANCE_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
# The desktop's device env file is the legacy row's credential file, never a named lane's.
DEVICE_ENV_VAR = "AG2_DEVICE_ENV"
# The HTTP path segment that names the legacy row, whose instance is "" (an empty segment is dropped).
LEGACY_PATH_SEGMENT = "legacy"
# Fixed names on the HTTP resource: a row so named could never be addressed there.
RESERVED_INSTANCES = ("known-servers", "token", "park-legacy", "move", LEGACY_PATH_SEGMENT)
_ENV_VAR_RE = re.compile(r"^AG2_REMOTE_TOKEN_([A-Za-z0-9_]+)$")
_MXID_RE = re.compile(r"^@[^:]+:([A-Za-z0-9.-]+)(?::\d+)?$")
# Matched whole: a gateway's whoami is a new input, and its id reaches a process environment.
_STRICT_MXID_RE = re.compile(r"@[a-z0-9._=/+-]+:[A-Za-z0-9.-]+(?::[0-9]{1,5})?")
_REQUIRED = ("server", "instance", "gateway_url", "token_ref", "primary", "added_by", "added_at", "verified",
             "server_source")
# What the gateway's agent listing says about the one agent a verified preview names; never a secret.
IDENTITY_FIELDS = ("agent_mxid", "agent_display_name", "agent_avatar_url", "owner_mxid")
AVATAR_SCHEME = "mxc://"
PROBE_TIMEOUT_S = 15
STOP_TIMEOUT_S = 8
# How long `promote` waits for the new bridge to report a gateway poll; outlasts its first long poll.
CONNECT_TIMEOUT_S = 60
# Match the gateway health window when Windows cannot observe the writer.
GATEWAY_POLL_MAX_AGE_S = 180
VAULT_PROBE_WAIT_S = 2  # outlasts a chat interception's brief write, never a hung holder
# How long `launch` holds the record lock waiting for its child to take the bridge lease.
LEASE_TIMEOUT_S = 20
# Names that never belong to a public homeserver; a probe there would scan the operator's own network.
RESERVED_SUFFIXES = (".localhost", ".local", ".internal", ".test", ".example", ".invalid", ".onion", ".home.arpa")
# The host's own resolver unless a test injects one.
DEFAULT_GETADDRINFO: Optional[Callable] = None


class ConnectionsError(Exception):
    """Base of every refusal this module raises; the message names the cause, never a secret."""


class SchemaError(ConnectionsError):
    """The record on disk is not a connections file this module wrote."""


class ConnectionMismatch(ConnectionsError):
    def __init__(self, derived: str, claimed: str):
        super().__init__(f"token belongs to server {derived!r}, not {claimed!r}")
        self.derived, self.claimed = derived, claimed


class VaultUnavailable(ConnectionsError):
    """The secret vault refused or could not be reached; nothing was written, unless the message
    names vault_keychain_state_unknown (the Keychain may hold the write)."""


class UnknownConnection(ConnectionsError):
    pass


class PrimaryProtected(ConnectionsError):
    pass


class Refusal(ConnectionsError):
    """Refused by the row's or the code's state, nothing written: `CODE` is the error code every
    surface returns as is (HTTP 409 `{"error": CODE}`, runtime-api CONFLICT, CLI exit 1)."""

    CODE = "refused"


class PrimaryCannotDisconnect(PrimaryProtected, Refusal):
    """The primary row stays up while it is primary; make another row primary first."""

    CODE = "primary_cannot_disconnect"

    def __init__(self, instance: str):
        super().__init__(f"{self.CODE}: {instance or '<primary>'} is the primary connection; "
                         "make another connection primary first")


class DisabledCannotBePrimary(Refusal):
    """A disabled row never launches, so as primary no bridge would carry the proactive room."""

    CODE = "disabled_cannot_be_primary"

    def __init__(self, instance: str):
        super().__init__(f"{self.CODE}: {instance} is disconnected; reconnect it before making it primary")


class WorkerCannotBePrimary(Refusal):
    """A pool worker's own identity answers only what is addressed to it: it never owns the
    proactive room or unaddressed messages."""

    CODE = "worker_cannot_be_primary"

    def __init__(self, instance: str):
        super().__init__(f"{self.CODE}: {instance} is a pool worker's own identity, never the primary")


class ParkedCannotBePrimary(Refusal):
    """A parked row does not launch; `promote` brings it back as the primary, `unpark` as a secondary."""

    CODE = "parked_cannot_be_primary"

    def __init__(self, instance: str):
        super().__init__(f"{self.CODE}: {instance or 'the legacy row'} is parked; promote it, or unpark it first")


class PrimaryCannotPark(PrimaryProtected, Refusal):
    """The primary's bridge carries the proactive room; make another row primary first."""

    CODE = "primary_cannot_park"

    def __init__(self, instance: str):
        super().__init__(f"{self.CODE}: {instance or 'the legacy row'} is the primary connection; "
                         "make another connection primary first; nothing changed")


class NoPrimary(Refusal):
    """`park_legacy` keeps the primary's lane, so with none it cannot tell which lanes are legacy."""

    CODE = "no_primary"

    def __init__(self):
        super().__init__(f"{self.CODE}: no connection is primary; promote one first; nothing changed")


class LegacyBridgeNotRunning(Refusal):
    """The engine never launches the legacy bridge, so promoting its row needs it already up."""

    CODE = "legacy_bridge_not_running"

    def __init__(self):
        super().__init__(f"{self.CODE}: the legacy unsuffixed bridge is not running; unpark it, start it "
                         "(bash src/startup.sh), then promote it; nothing changed")


class NewPrimaryNotStarted(Refusal):
    """`promote` could not start the new row's bridge; the old primary was never touched."""

    CODE = "new_primary_not_started"

    def __init__(self, instance: str, reason: str):
        super().__init__(f"{self.CODE}: the bridge for {instance} did not start ({reason}); the primary did not move")
        self.reason = reason


class NewPrimaryNotConnected(Refusal):
    """The new row's bridge started but the gateway never accepted its token in time; rolled back."""

    CODE = "new_primary_not_connected"

    def __init__(self, instance: str, reason: str):
        super().__init__(f"{self.CODE}: the bridge for {instance} did not connect ({reason}); "
                         "the old primary kept running and the primary did not move")
        self.reason = reason


class PromoteConflict(Refusal):
    """The primary moved, or the row `promote` was to park changed, while it waited for the new bridge."""

    CODE = "promote_conflict"

    def __init__(self, instance: str):
        super().__init__(f"{self.CODE}: the primary moved while {instance} was connecting; the other change "
                         "stands, the bridge this call started is stopped and nothing was parked")


class LegacyRowUnmanaged(Refusal):
    """The unsuffixed bridge is launched by the environment, not by this directory."""

    CODE = "legacy_row_unmanaged"

    def __init__(self, verb: str):
        super().__init__(f"{self.CODE}: the legacy unsuffixed bridge is launched from REMOTE_TASK_TOKEN in the "
                         f"environment, so {verb} does not reach it; change that variable instead")


class BridgeStillRunning(Refusal):
    """The bridge kept its singleton lock past the stop deadline; the row is as it was."""

    CODE = "bridge_still_running"

    def __init__(self, instance: str, pid: int, detail: str = ""):
        super().__init__(f"{self.CODE}: the bridge for {instance or '<primary>'} (pid {pid}) is still running"
                         + (f" ({detail})" if detail else "") + "; nothing changed")
        self.pid = pid


class RelaunchPreflightFailed(Refusal):
    """The bridge `reconnect` would launch cannot be shown to start here; the running one is left up."""

    CODE = "relaunch_preflight_failed"

    def __init__(self, instance: str, detail: str):
        super().__init__(f"{self.CODE}: the bridge for {instance or '<primary>'} would not start from that "
                         f"checkout ({detail}); the running bridge was left up; nothing changed")


class BridgeLeaseIndeterminate(Refusal):
    """The bridge's lease does not show which process holds it; nothing is signalled or written."""

    CODE = "bridge_lease_indeterminate"

    def __init__(self, instance: str, detail: str):
        super().__init__(f"{self.CODE}: the bridge lease of {instance or '<primary>'} does not prove its holder "
                         f"({detail}); restart that bridge (bash src/restart.sh) and retry; nothing changed")


class LegacyPrimaryRunning(Refusal):
    """The legacy bridge runs and may carry the proactive room; it decides that only when it starts."""

    CODE = "legacy_primary_running"

    def __init__(self, instance: str, pid: int):
        super().__init__(
            f"{self.CODE}: the legacy unsuffixed bridge (pid {pid}) is running and may carry the proactive room, "
            "which it decides only when it starts; stop it (bash src/restart.sh --stop-only), "
            f"make {instance} primary, then start again (bash src/startup.sh) so the legacy bridge comes up "
            f"without the room and {instance} with it; nothing changed")
        self.pid = pid


class LegacyPrimaryInUse(Refusal):
    """A fresh code for the legacy row's server is not adopted underneath its running primary bridge."""

    CODE = "legacy_primary_in_use"

    def __init__(self, pid: int):
        super().__init__(
            f"{self.CODE}: the legacy unsuffixed bridge (pid {pid}) is running as the primary; make another "
            "connection primary first (promote), then paste the code again; nothing changed")
        self.pid = pid


class VaultUnreadable(Refusal):
    """The vault could not say whether it holds the row's current secret; nothing was touched."""

    CODE = "vault_unreadable"


class TokenRestoreFailed(Refusal):
    """A write after the vault took the new code failed, and so did putting the previous secret back:
    read back, the vault holds the NEW code while the row is unchanged."""

    CODE = "token_restore_failed"


class TokenStateUnknown(Refusal):
    """An update failed after the vault write began and reading the key back could not establish
    whether it holds the previous secret or the new code; the bridge is not relaunched on a guess."""

    CODE = "token_state_unknown"


class TokenSourceShadowed(Refusal):
    """A source the bridge reads before the vault holds this row's token; a vault write would be ignored."""

    CODE = "token_source_shadowed"

    def __init__(self, instance: str, variable: str):
        super().__init__(f"{self.CODE}: {variable} is set in the environment and outranks the vault; unset it "
                         f"(or let import-env own it) before updating the token of {instance}")
        self.variable = variable


class TokenMismatch(Refusal):
    """The new code is not this row's: `update_token` refuses it, naming the code in CODE."""

    CODE = "token_mismatch"

    def __init__(self, instance: str, detail: str):
        super().__init__(f"{self.CODE}: {detail}; connection {instance or '<primary>'} is unchanged")


class TokenServerMismatch(TokenMismatch):
    """The previewed server is not the row's; a code for another server is a new connection."""

    CODE = "token_server_mismatch"


class TokenAgentMismatch(TokenMismatch):
    """Both the row and the preview name an agent and they differ; add that agent as its own row."""

    CODE = "token_agent_mismatch"


class TokenUnverified(TokenMismatch):
    """The row names an agent but the preview could not confirm one (gateway unreachable, an error,
    or a listing not naming exactly one agent): the code is not shown to be this connection's."""

    CODE = "token_unverified"


class WorkerIdentityUnverified(Refusal):
    """A worker's identity is saved only for an agent its gateway names: the row's agent is what
    keeps it apart from the core's own row on the same server."""

    CODE = "worker_identity_unverified"


class WorkerOwnerMismatch(Refusal):
    """A worker's agent must be held by an owner a core row already serves (`owner_mxid`): a token
    for another person's agent would bring that person's messages in at owner tier."""

    CODE = "worker_owner_mismatch"


class WorkerIdentityShared(Refusal):
    """The code is for an agent another row already runs as: a worker's identity is its own."""

    CODE = "worker_identity_shared"


class WorkerIdentityExists(Refusal):
    """A worker holds at most one identity per server: a second agent there is refused, while an
    identity on another server stands beside it."""

    CODE = "worker_identity_exists"


class AmbiguousWorkerIdentity(Refusal):
    """A worker holds identities on more than one server and the caller named no server to choose by:
    refused rather than guessed, so no server is ever acted on with another server's token."""

    CODE = "worker_identity_ambiguous"


class InvalidToken(ConnectionsError):
    pass


class NoToken(ConnectionsError):
    """No secret under the row's token_ref, in the environment or the vault."""


class NoIdentity(ConnectionsError):
    """A named row with no recorded agent: its bridge would run as whichever agent it inherited."""


class StaleLaunchRecord(ConnectionsError):
    """A start could not record itself and an earlier launch record is still at the record's path."""


class LaunchFailed(ConnectionsError):
    pass


class VaultKeyInUse(Refusal):
    """The vault already holds a secret under this key and no row owns it."""

    CODE = "vault_key_in_use"


class TokenRejected(Refusal):
    """The gateway refused the token on the preview; nothing to store."""

    CODE = "token_rejected"

    def __init__(self):
        super().__init__(f"{self.CODE}: the gateway rejected this token; nothing stored")


# ── token → server ───────────────────────────────────────────────────────────

def gateway_url_of(token: str) -> str:
    """The gateway URL a `url|secret` token embeds, exactly as issued; '' for any other shape."""
    token = (token or "").strip()
    url, sep, secret = token.partition("|")
    if not sep or not secret.strip():
        return ""
    if not url.lower().startswith(("http://", "https://")):
        return ""
    return url


def secret_of(token: str) -> str:
    return (token or "").strip().partition("|")[2].strip()


def server_of_token(token: str) -> str:
    """The lowercased host of the token's embedded gateway URL: the server when nothing better is known."""
    url = gateway_url_of(token)
    if not url:
        return ""
    try:
        host = urllib.parse.urlsplit(url).hostname or ""
    except ValueError:
        return ""
    return host.lower()


def server_of_mxid(mxid: str) -> str:
    m = _MXID_RE.match((mxid or "").strip())
    return m.group(1).lower() if m else ""


def instance_for(server: str) -> str:
    """The default instance slug for a server: its name with dots as dashes; a name too long
    for the slug keeps a prefix plus a digest, so two long servers never share a slug."""
    slug = re.sub(r"[^a-z0-9_-]", "-", server.lower().replace(".", "-")).strip("-")
    if len(slug) <= 32:
        return slug
    return slug[:24].rstrip("-") + "-" + hashlib.sha256(server.lower().encode()).hexdigest()[:7]


def host_of_url(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(url or "").hostname or "").lower()
    except ValueError:
        return ""


def origin_of_url(url: str) -> str:
    """`scheme://host:port` of an http(s) URL, the port made explicit (443, 80) so a default and a stated
    one agree; '' for any other scheme or port 0. Two URLs name the same endpoint only when these are equal."""
    try:
        u = urllib.parse.urlsplit(url or "")
        scheme, host, port = u.scheme.lower(), (u.hostname or "").lower(), u.port
    except ValueError:
        return ""
    if scheme not in ("https", "http"):
        return ""
    port = {"https": 443, "http": 80}[scheme] if port is None else port
    return f"{scheme}://{host}:{port}" if host and port else ""


def worker_instance_for(server: str, worker: str) -> str:
    """The slug of `worker`'s own identity on `server`: the server's slug and the worker id's head,
    within the 32-character bound and distinct from the server's own slug."""
    head = re.sub(r"[^a-z0-9]", "", worker.lower())[:8] or "worker"
    return f"{instance_for(server)[:32 - len(head) - 1].rstrip('-')}-{head}"


def token_ref_for(instance: str) -> str:
    return PRIMARY_TOKEN_REF if not instance else INSTANCE_TOKEN_PREFIX + instance.upper().replace("-", "_")


def _inst_var(instance: str) -> str:
    return instance.upper().replace("-", "_")


def channel_dir_for(instance: str, environ: Optional[Mapping[str, str]] = None) -> str:
    """`<instance>-ag2space`, unless `REMOTE_TASK_CHANNEL_DIR_<INST>` names another directory."""
    environ = os.environ if environ is None else environ
    return environ.get("REMOTE_TASK_CHANNEL_DIR_" + _inst_var(instance), "") or f"{instance}-ag2space"


def lane_channel_dir(instance: str, environ: Optional[Mapping[str, str]] = None,
                     launch_file: Optional[Path] = None) -> str:
    """Where `instance`'s channel env lives: `REMOTE_TASK_CHANNEL_DIR_<INST>` from the environment,
    then from the launch-key file (`launch_file`, default the resolver's); else `channel_dir_for`."""
    environ = os.environ if environ is None else environ
    var = "REMOTE_TASK_CHANNEL_DIR_" + _inst_var(instance)
    if launch_file is not None:
        from channel_token import token_from_env_file
        from_file = (token_from_env_file(var, launch_file) or "").strip()
    else:
        from_file = _launch_file_value(var)
    return environ.get(var) or from_file or channel_dir_for(instance, environ)


# ── preview: who is this token, according to its gateway ─────────────────────

def _public_address(ip: str) -> bool:
    """Whether `ip` may be a homeserver's: not loopback, private, link-local, multicast, reserved
    or unspecified, in its own form or as the IPv4 an IPv6 address maps."""
    try:
        addr = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return False
    # is_global refuses shared address space (100.64/10, a tailnet range); the IPv4 embedded in
    # a 6to4 or Teredo address is checked on every interpreter (3.9 passes 2002::/16 as global).
    embedded = [addr, getattr(addr, "ipv4_mapped", None), getattr(addr, "sixtofour", None)]
    embedded.extend(getattr(addr, "teredo", None) or ())
    for a in embedded:
        if a is not None and (not a.is_global or a.is_loopback or a.is_private or a.is_link_local
                              or a.is_multicast or a.is_reserved or a.is_unspecified
                              or getattr(a, "is_site_local", False)):
            return False
    return True


def _local_address(ip: str) -> bool:
    """Whether `ip` may be a declared local homeserver's (`allow_local`): loopback, private
    (RFC 1918, IPv6 ULA fc00::/7) or shared (100.64/10, a tailnet range), in its own form or as
    the IPv4 an IPv6 address maps. Never link-local (169.254/16, where cloud metadata answers),
    unspecified, multicast, reserved or public: a declared local server is on this machine or
    the owner's own network."""
    try:
        addr = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return False
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        addr = mapped
    if addr.is_link_local or addr.is_unspecified or addr.is_multicast:
        return False
    if addr.is_loopback:
        return True
    if addr.version == 4:
        shared = addr in ipaddress.ip_network("100.64.0.0/10")
        rfc1918 = any(addr in ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
        return shared or rfc1918
    return addr in ipaddress.ip_network("fc00::/7")


def _loopback_host(host: str) -> bool:
    """Whether a gateway host names this machine itself: localhost (or a name under .localhost),
    or a loopback address literal. A name that merely resolves to loopback today is not."""
    h = (host or "").strip().lower().rstrip(".").strip("[]")
    if h == "localhost" or h.endswith(".localhost"):
        return True
    return _loopback_address(h)


def _loopback_address(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return False
    return bool(addr.is_loopback or (getattr(addr, "ipv4_mapped", None) or addr).is_loopback)


def _gateway_port(url: str) -> Optional[int]:
    """The gateway URL's port (443 when absent, 80 for http); None when the URL carries userinfo,
    a port outside 1..65535, or a port that is not a number, all of which refuse the token."""
    try:
        parts = urllib.parse.urlsplit(url)
        if parts.username is not None or parts.password is not None or "@" in parts.netloc:
            return None
        port = parts.port
    except ValueError:
        return None
    if port is None:
        return 80 if parts.scheme.lower() == "http" else 443
    return port if 1 <= port <= 65535 else None


def vetted_address(host: str, port: int, getaddrinfo=None, *, allow_private: bool = False) -> Optional[str]:
    """Resolve `host` once; the first address when every answer is public, '' when any is not,
    None when the name does not resolve. The caller pins the connection to the address it got.
    `allow_private` (a declared local server only) requires every answer to be loopback, private
    or shared instead (`_local_address`): never link-local, unspecified or public."""
    getaddrinfo = getaddrinfo or DEFAULT_GETADDRINFO or socket.getaddrinfo
    try:
        infos = getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, ValueError):
        return None
    addresses = [str(info[4][0]) for info in infos if info and info[4]]
    if not addresses:
        return None
    allowed = _local_address if allow_private else _public_address
    if not all(allowed(ip) for ip in addresses):
        return ""
    return addresses[0]


def _connect(address: str, port: int, host: str, timeout: float):
    """TLS to the vetted address with the name for SNI and the certificate check."""
    sock = socket.create_connection((address, port), timeout=timeout)
    try:
        return ssl.create_default_context().wrap_socket(sock, server_hostname=host)
    except Exception:
        sock.close()
        raise


def _fetch_agents(gateway_url: str, token: str, address: str, *, connect=None) -> dict:
    """The gateway's own `GET /v1/agents` under the token's bearer, over a connection pinned to
    the vetted `address` with the URL's host as SNI and Host. Anything but 200 raises HTTPError
    with that status: a redirect is never followed."""
    return _fetch_json(gateway_url, token, address, "/v1/agents", connect=connect)


def _fetch_whoami(gateway_url: str, token: str, address: str, *, connect=None) -> dict:
    """The gateway's `GET /v1/whoami`: the agent its registry resolves the bearer to, never a
    client claim. Pinned and refused exactly as `_fetch_agents`."""
    return _fetch_json(gateway_url, token, address, "/v1/whoami", connect=connect)


def _connect_plain(address: str, port: int, host: str, timeout: float):
    """Plain TCP to the address: only for a gateway the owner declared local (`allow_local`)."""
    return socket.create_connection((address, port), timeout=timeout)


def _fetch_json(gateway_url: str, token: str, address: str, path: str, *, connect=None) -> dict:
    parts = urllib.parse.urlsplit(gateway_url)
    host = parts.hostname or ""
    plain = parts.scheme.lower() == "http"
    port = parts.port or (80 if plain else 443)
    sock = (connect or (_connect_plain if plain else _connect))(address, port, host, PROBE_TIMEOUT_S)
    conn = http.client.HTTPConnection(host, port, timeout=PROBE_TIMEOUT_S)
    conn.sock = sock  # the transport is the pinned one; connect() is never reached
    try:
        conn.request("GET", parts.path.rstrip("/") + path, headers={
            "Host": (lambda h: f"{h}:{port}" if parts.port else h)(
                f"[{parts.hostname}]" if ":" in (parts.hostname or "") else parts.hostname),
            "Authorization": f"Bearer {secret_of(token)}",
            "Accept": "application/json", "User-Agent": "sutando-gateway-client/1.0"})
        resp = conn.getresponse()
        body = resp.read()
    finally:
        conn.close()
    if resp.status != 200:
        raise urllib.error.HTTPError(gateway_url, resp.status, resp.reason, resp.headers, None)
    return json.loads(body.decode("utf-8") or "{}")


# The resolver used when a caller passes none: `dotspace.dotspace_for` once that module imports.
DEFAULT_RESOLVER: Optional[Callable[[str], object]] = None


def _default_resolver():
    global DEFAULT_RESOLVER
    if DEFAULT_RESOLVER is None:
        try:
            import dotspace  # type: ignore
            DEFAULT_RESOLVER = dotspace.dotspace_for
        except Exception:  # noqa: BLE001 - the resolver is optional
            return None
    return DEFAULT_RESOLVER


def resolve_server(host: str, resolver=None) -> str:
    """The homeserver the resolver knows `host` to serve, '' when none is present or it only
    echoes the host. The resolver is `dotspace.dotspace_for`; injectable for tests."""
    resolver = _default_resolver() if resolver is None else resolver
    if resolver is None or not host:
        return ""
    try:
        found = resolver(host)
    except Exception:  # noqa: BLE001 - a resolver failure leaves the host provisional
        return ""
    server = str(getattr(found, "server", "") or "").lower()
    if not server or getattr(found, "source", "none") == "none":
        return ""
    return server


def local_server_for(host: str, config=None, port: Optional[int] = None) -> str:
    """The server of a `core.dotspace.instances` entry with `allow_local: true` whose
    gateway_host (its server when it names no gateway_host) is `host`; '' for every other host.
    An entry that names a port covers that port only; one without covers every port on the host.
    Only such an entry, written by the owner for a self-hosted homeserver on this machine or
    their own network (#3165), lets a gateway name a single-label host such as localhost or
    resolve to a loopback, private or shared address, and lets it be plain http when that
    address is loopback; nothing a token or a server says can turn it on."""
    try:
        import dotspace  # type: ignore
        entries = dotspace._config_entries(config)
        host_only = dotspace._host_only
    except Exception:  # noqa: BLE001 - without the resolver there is no declared local server
        return ""
    want = (host or "").strip().lower().rstrip(".").strip("[]")
    for e in entries:
        if e.get("allow_local") is not True:
            continue
        gateway = str(e.get("gateway_host") or e.get("server") or "").strip().lower().rstrip(".")
        if not want or host_only(gateway) != want:
            continue
        try:
            named = urllib.parse.urlsplit(f"//{gateway}").port if gateway.count(":") == 1 or "]:" in gateway else None
        except ValueError:  # a malformed port in the owner's entry matches nothing
            continue
        if named is not None and named != port:
            continue
        return host_only(str(e.get("server") or ""))
    return ""


def gateway_host_ok(host: str) -> bool:
    """Whether a gateway host may be probed at all: a multi-label server name under no reserved
    suffix, never an IP literal, by the resolver's own rules; the addresses are vetted after."""
    if not host or "." not in host or host.endswith(RESERVED_SUFFIXES):
        return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        pass
    last = host.rsplit(".", 1)[-1]
    if last.isdigit() or (last.startswith("0x") and len(last) > 2):
        return False
    try:
        import dotspace  # type: ignore
        return bool(dotspace.is_server_name(host)) and not dotspace._never_fetched(host)
    except Exception:  # noqa: BLE001 - without the resolver the local rules above decide
        return re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+", host) is not None


def preview_connection(token: str, *, fetch: Optional[Callable] = None, resolver=None,
                       getaddrinfo=None, whoami: Optional[Callable] = None) -> dict:
    """What saving this token would record, without saving: the gateway URL as issued, the
    server and where it came from (`server_source`), and whether the token authenticated
    (`authenticated` None when the gateway gave no verdict).

    The gateway's agent listing can CONFIRM an identity, never establish one: `verified` is
    true only when the listing names one agent whose server is the DotSpace the resolver
    registers for the gateway host. An unregistered host stays the server itself, whatever the
    listing claims. A listing of several agents (an owner-scoped one) is settled by the gateway's
    `whoami` for the bearer, taken only for an agent of that same server that a non-empty listing
    also names; a caller that injects
    `fetch` without `whoami` asks no whoami. The gateway URL must be https and its host a public server name: an http
    URL, an address, a reserved or single-label name, or a name resolving to any non-public
    address is refused as invalid_gateway before any probe; the probe is pinned to the vetted
    address."""
    url = gateway_url_of(token)
    if not url:
        raise InvalidToken("token carries no gateway URL (expected 'https://<gateway>|<secret>')")
    host = server_of_token(token)
    port = _gateway_port(url)
    local = local_server_for(host, port=port)
    if local:
        if not url.lower().startswith(("https://", "http://")) or port is None:
            raise InvalidToken("invalid_gateway")
    elif not url.lower().startswith("https://") or port is None or not gateway_host_ok(host):
        raise InvalidToken("invalid_gateway")
    registered = local or resolve_server(host, resolver)
    out = {"gateway_url": url, "gateway_host": host, "server": registered or host,
           "server_source": "resolver" if registered else "gateway",
           "verified": False, "authenticated": None, "error": None}
    out.update({k: None for k in IDENTITY_FIELDS})
    address = vetted_address(host, port, getaddrinfo, allow_private=bool(local))
    if address == "":
        raise InvalidToken("invalid_gateway")
    if url.lower().startswith("http://") and not (_loopback_host(host) and (not address or _loopback_address(address))):
        # Cleartext bearer only to this machine: the host must name loopback, since the bridge
        # re-resolves it every poll.
        raise InvalidToken("invalid_gateway")
    if address is None:
        out["error"] = "unreachable (resolution)"
        return out
    if whoami is None and fetch is None:
        whoami = _fetch_whoami
    fetch = _fetch_agents if fetch is None else fetch
    try:
        answer = fetch(url, token, address)
    except urllib.error.HTTPError as e:
        out["authenticated"] = False if e.code in (401, 403) else None
        out["error"] = {401: "auth_rejected", 403: "auth_rejected", 404: "not_a_gateway"}.get(
            e.code, f"http_{e.code}")
        return out
    except Exception as e:  # noqa: BLE001 - the probe is best-effort; the reason is named, the URL is not
        out["error"] = f"unreachable ({type(e).__name__})"
        return out
    out["authenticated"] = True
    agents = answer.get("agents") if isinstance(answer, dict) else None
    named = [a for a in agents if isinstance(a, dict) and isinstance(a.get("id"), str)] \
        if isinstance(agents, list) else []
    if registered and len(named) == 1 and server_of_mxid(named[0]["id"]) == registered:
        out.update(_identity_of(named[0]), server_source="identity", verified=True)
    elif registered and whoami is not None:
        mine = _whoami_agent(whoami, url, token, address)
        entry = next((a for a in named if a["id"] == mine), None if named else {"id": mine})
        if mine and server_of_mxid(mine) == registered and entry is not None:
            out.update(_identity_of(entry), server_source="identity", verified=True)
    return out


def _whoami_agent(whoami: Callable, url: str, token: str, address: str) -> str:
    """The agent mxid the gateway's whoami names for the bearer; '' when it names none or fails."""
    try:
        answer = whoami(url, token, address)
    except Exception:  # noqa: BLE001 - an older gateway without whoami leaves the listing's verdict
        return ""
    mxid = answer.get("agent_mxid") if isinstance(answer, dict) else None
    return mxid if isinstance(mxid, str) and _STRICT_MXID_RE.fullmatch(mxid) else ""


def _identity_of(agent: Mapping[str, object]) -> dict:
    """The row fields a listing entry carries for its agent: the mxid, and when the gateway
    sends them, `display_name`, an `mxc://` `avatar_url` and the `owner` mxid; else None."""
    owner = agent.get("owner")
    avatar = agent.get("avatar_url")
    name = agent.get("display_name")
    return {"agent_mxid": agent["id"],
            "agent_display_name": name.strip() if isinstance(name, str) and name.strip() else None,
            "agent_avatar_url": avatar if isinstance(avatar, str) and avatar.startswith(AVATAR_SCHEME) else None,
            "owner_mxid": owner if isinstance(owner, str) and server_of_mxid(owner) else None}


# ── vault ────────────────────────────────────────────────────────────────────

class _VaultIntercept:
    """The secret-vault skill's programmatic path (`vault_intercept`), bound lazily."""

    def __init__(self):
        try:
            import vault_intercept  # type: ignore
        except Exception as e:  # noqa: BLE001 - any import failure means no vault
            raise VaultUnavailable(f"secret vault not importable ({type(e).__name__})") from None
        self._m = vault_intercept

    def get(self, key: str) -> str:
        return self._m.get_vault_key(key)

    def lookup(self, key: str) -> Optional[str]:
        return self._m.lookup_vault_key(key)

    def set(self, key: str, value: str) -> None:
        self._m.set_vault_key(key, value)

    def delete(self, key: str) -> None:
        self._m.delete_vault_key(key)

    def writer_lock(self, wait_s=None):
        return self._m.writer_lock(wait_s)


def _vault(vault):
    return _VaultIntercept() if vault is None else vault


@contextlib.contextmanager
def _vault_writer(vault, wait_s=None):
    """The vault's own writer transaction when it has one (vault_intercept.writer_lock), else nothing.
    Taken only while connections.lock is held, never the reverse; one not taken is VaultUnavailable."""
    lock = getattr(vault, "writer_lock", None)
    with contextlib.ExitStack() as stack:
        try:
            if lock is not None:
                stack.enter_context(lock() if wait_s is None else lock(wait_s=wait_s))
        except Exception as e:  # noqa: BLE001 - a held or broken lock both mean nothing may be written
            raise VaultUnavailable(f"the secret vault's writer lock was not taken ({_vault_cause(e)}); "
                                   "nothing was written") from None
        yield


_VAULT_CODE_RE = re.compile(r"^(vault_[a-z0-9_]{1,60}):")


def _vault_cause(e: BaseException) -> str:
    """The error's type and, when it leads with a `vault_*` code, that code: never its free text,
    which may quote Keychain output."""
    m = _VAULT_CODE_RE.match(str(getattr(e, "CODE", "") or e) + ":")
    return f"{type(e).__name__}: {m.group(1)}" if m else type(e).__name__


def _vault_store(vault, key: str, value: str) -> None:
    try:
        vault.set(key, value)
    except Exception as e:  # noqa: BLE001 - the vault's own error types vary; the cause is named
        raise VaultUnavailable(f"could not store {key} in the secret vault ({_vault_cause(e)})") from None


def _vault_get(vault, key: str) -> str:
    try:
        return str(vault.get(key) or "")
    except Exception:  # noqa: BLE001 - a miss and a failure both read as absent
        return ""


def _vault_snapshot(vault, key: str) -> Optional[str]:
    """The secret under `key`, None when the vault says it holds none; VaultUnreadable when it
    cannot tell, so a caller never mistakes a failed read for an absent secret."""
    lookup = getattr(vault, "lookup", None)
    try:
        if lookup is not None:
            value = lookup(key)
        else:
            try:
                value = vault.get(key)
            except KeyError:
                return None
    except Exception as e:  # noqa: BLE001 - the vault's own error types vary; the cause is named
        raise VaultUnreadable(f"{VaultUnreadable.CODE}: could not read {key} from the secret vault "
                              f"({type(e).__name__}); nothing changed") from None
    return str(value) if value else None


def _vault_delete(vault, key: str) -> None:
    try:
        vault.delete(key)
    except Exception as e:  # noqa: BLE001
        raise VaultUnavailable(f"could not remove {key} from the secret vault ({_vault_cause(e)})") from None


# ── record I/O ───────────────────────────────────────────────────────────────

def _workspace(workspace: Optional[Path]) -> Path:
    if workspace is not None:
        return Path(workspace)
    from workspace_default import resolve_workspace
    return resolve_workspace()


def record_path(workspace: Optional[Path] = None) -> Path:
    return _workspace(workspace) / "state" / STATE_NAME


def _lock_path(workspace: Optional[Path]) -> Path:
    return _workspace(workspace) / "state" / LOCK_NAME


_LOCK_DEPTH = threading.local()


@contextmanager
def _records_lock(workspace: Optional[Path]) -> Iterator[None]:
    """The record lock, re-entered without blocking by the thread that already holds it, so a stop and
    the `launch` after it can share one hold. Other threads and processes still wait for it."""
    key = os.path.abspath(str(_lock_path(workspace)))
    depth = getattr(_LOCK_DEPTH, "held", None)
    if depth is None:
        depth = _LOCK_DEPTH.held = {}
    if depth.get(key):
        depth[key] += 1
        try:
            yield
        finally:
            depth[key] -= 1
        return
    with locked_file(_lock_path(workspace), create_mode=0o600):
        depth[key] = 1
        try:
            yield
        finally:
            depth.pop(key, None)


def launch_record_path(instance: str, workspace: Optional[Path] = None) -> Path:
    return _workspace(workspace) / "state" / LAUNCH_DIR / f"{instance or 'primary'}.json"


def _validate_row(row: object, index: int) -> dict:
    if not isinstance(row, dict):
        raise SchemaError(f"connections.json: row {index} is not an object")
    missing = [k for k in _REQUIRED if k not in row]
    if missing:
        raise SchemaError(f"connections.json: row {index} lacks {', '.join(missing)}")
    for key in ("server", "instance", "gateway_url", "token_ref", "added_by", "added_at"):
        if not isinstance(row[key], str):
            raise SchemaError(f"connections.json: row {index} field {key} is not a string")
    for key in ("primary", "verified"):
        if not isinstance(row[key], bool):
            raise SchemaError(f"connections.json: row {index} field {key} is not a boolean")
    if row["instance"] and not INSTANCE_RE.match(row["instance"]):
        raise SchemaError(f"connections.json: row {index} instance {row['instance']!r} is not a slug")
    if row["added_by"] not in ADDED_BY:
        raise SchemaError(f"connections.json: row {index} added_by {row['added_by']!r} unknown")
    for key in IDENTITY_FIELDS:
        if row.get(key) is not None and not isinstance(row[key], str):
            raise SchemaError(f"connections.json: row {index} {key} is not a string")
    if row.get("agent_avatar_url") and not row["agent_avatar_url"].startswith(AVATAR_SCHEME):
        raise SchemaError(f"connections.json: row {index} agent_avatar_url is not an {AVATAR_SCHEME} URI")
    if row["server_source"] not in SERVER_SOURCES:
        raise SchemaError(f"connections.json: row {index} server_source {row['server_source']!r} unknown")
    # Absent on rows written before the flag existed: those load as enabled.
    for key in ("disabled", "parked"):
        if key in row and not isinstance(row[key], bool):
            raise SchemaError(f"connections.json: row {index} field {key} is not a boolean")
    nb = row.get("not_before")
    if nb is not None and (isinstance(nb, bool) or not isinstance(nb, int) or nb < 0):
        raise SchemaError(f"connections.json: row {index} not_before is not an epoch second")
    keys = row.get("launch_keys", [])
    if not isinstance(keys, list) or not all(isinstance(k, str) and _ENV_VAR_RE.match(k) for k in keys):
        raise SchemaError(f"connections.json: row {index} launch_keys is not a list of AG2_REMOTE_TOKEN_<INST> names")
    if "worker" in row:
        if not isinstance(row["worker"], str) or not WORKER_RE.match(row["worker"]):
            raise SchemaError(f"connections.json: row {index} worker is not a pool worker id")
        if row["primary"] or not row["instance"]:
            raise SchemaError(f"connections.json: row {index} is a worker's identity, so it is a named, non-primary row")
    if WORKER_DIRS_KEY in row and (row[WORKER_DIRS_KEY] not in WORKER_DIRS_STATES or "worker" not in row):
        raise SchemaError(f"connections.json: row {index} {WORKER_DIRS_KEY} is one of "
                          f"{', '.join(map(repr, WORKER_DIRS_STATES))} on a worker's row only")
    if WORKER_RETIRING_KEY in row and (row[WORKER_RETIRING_KEY] is not True or "worker" not in row):
        raise SchemaError(f"connections.json: row {index} {WORKER_RETIRING_KEY} is true on a worker's row only")
    return row


REMOVED_KEY = "removed_env"
# Record-level park of a legacy bridge that has no row of its own (a named row covers its server).
LEGACY_PARKED_KEY = "legacy_parked"
# {instance: pid} of a bridge running when an import made its row primary: it has no proactive room.
RELAUNCH_KEY = "relaunch_pending"
LEASE_UNPROVEN = -1  # the pid recorded when the lease proved no holder
# What this engine's connections surfaces support, listed beside the rows so a client can gate on it.
CAPABILITIES = ("legacy_readopt", "promote_keeps_lanes")


def _validate(payload: object) -> dict:
    """{"rows": [...], "removed_env": [...]} from a record, or SchemaError naming the defect."""
    if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
        raise SchemaError(f"connections.json: expected schema_version {SCHEMA_VERSION}")
    rows = payload.get("connections")
    if not isinstance(rows, list):
        raise SchemaError("connections.json: 'connections' is not a list")
    if len(rows) > MAX_ROWS:
        raise SchemaError(f"connections.json: more than {MAX_ROWS} rows")
    rows = [_validate_row(r, i) for i, r in enumerate(rows)]
    for key in ("instance", "token_ref"):
        values = [r[key] for r in rows]
        if len(set(values)) != len(values):
            raise SchemaError(f"connections.json: duplicate {key}")
    # One core row per server; a worker's own identity may share its server, once per worker.
    servers = [(r["server"], r.get("worker")) for r in rows]
    if len(set(servers)) != len(servers):
        raise SchemaError("connections.json: duplicate server")
    if sum(1 for r in rows if r["primary"]) > 1:
        raise SchemaError("connections.json: more than one primary row")
    removed = payload.get(REMOVED_KEY, [])
    if not isinstance(removed, list) or not all(isinstance(x, str) for x in removed):
        raise SchemaError(f"connections.json: '{REMOVED_KEY}' is not a list of names")
    parked = payload.get(LEGACY_PARKED_KEY, False)
    if not isinstance(parked, bool):
        raise SchemaError(f"connections.json: '{LEGACY_PARKED_KEY}' is not a boolean")
    pending = payload.get(RELAUNCH_KEY, {})
    if not isinstance(pending, dict) or not all(isinstance(k, str) and type(v) is int for k, v in pending.items()):
        raise SchemaError(f"connections.json: '{RELAUNCH_KEY}' is not a map of instance to pid")
    storage = payload.get("worker_storage", {})
    if not isinstance(storage, dict):
        raise SchemaError("connections.json: worker_storage is not a map")
    for worker, home in storage.items():
        if (not isinstance(worker, str) or not WORKER_RE.fullmatch(worker) or not isinstance(home, dict)
                or not isinstance(home.get("agent_mxid"), str) or not home["agent_mxid"].strip()
                or type(home.get("own")) is not bool
                or set(home) - {"agent_mxid", "own", WORKER_SWITCH_KEY, WORKER_RETIRING_KEY}
                or (WORKER_SWITCH_KEY in home and (home["own"] or home[WORKER_SWITCH_KEY] not in
                                                   (WORKER_DIRS_MIGRATING, WORKER_DIRS_COMMITTING)))
                or (WORKER_RETIRING_KEY in home and home[WORKER_RETIRING_KEY] is not True)):
            raise SchemaError("connections.json: invalid worker_storage entry")
    return {"rows": rows, REMOVED_KEY: sorted(set(removed)), LEGACY_PARKED_KEY: parked,
            RELAUNCH_KEY: dict(pending), "worker_storage": _worker_storage(rows, storage)}


def _read_record(path: Path, missing_ok: bool = True) -> dict:
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        if not missing_ok:
            raise
        return {"rows": [], REMOVED_KEY: [], LEGACY_PARKED_KEY: False, RELAUNCH_KEY: {}}
    if size > MAX_BYTES:
        raise SchemaError(f"connections.json: {size} bytes exceeds the {MAX_BYTES}-byte bound")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as e:
        raise SchemaError(f"connections.json: not valid JSON ({e})") from None
    return _validate(payload)


def _read(path: Path) -> list:
    return _read_record(path)["rows"]


def _atomic_json(path: Path, payload: dict) -> None:
    body = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if len(body.encode("utf-8")) > MAX_BYTES:
        raise SchemaError(f"{path.name}: record would exceed the {MAX_BYTES}-byte bound")
    _atomic_text(path, body)


def _atomic_text(path: Path, body: str) -> None:
    """Publish `body` at `path` by a 0600 temp file + fsync + `os.replace`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    private_file.replace_text(path, body, 0o600, fsync=True, suffix=".tmp")


def _write(path: Path, record: dict) -> None:
    payload = {"schema_version": SCHEMA_VERSION, "connections": record["rows"],
               REMOVED_KEY: sorted(set(record[REMOVED_KEY]))}
    if record.get(LEGACY_PARKED_KEY):
        payload[LEGACY_PARKED_KEY] = True
    # Only the primary's entry means anything; the rest are dropped on the next write.
    pending = {k: v for k, v in (record.get(RELAUNCH_KEY) or {}).items()
               if any(r["primary"] and r["instance"] == k for r in record["rows"])}
    if pending:
        payload[RELAUNCH_KEY] = pending
    storage = _worker_storage(record["rows"], record.get("worker_storage", {}))
    if storage:
        payload["worker_storage"] = storage
    _validate(payload)
    _atomic_json(path, payload)


@contextmanager
def _transaction(workspace: Optional[Path]) -> Iterator[dict]:
    """Read-mutate-publish under the record's lock; the yielded record is what gets written."""
    path = record_path(workspace)
    with _records_lock(workspace):
        record = _read_record(path)
        yield record
        _write(path, record)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _row(*, server: str, instance: str, gateway_url: str, token_ref: str, primary: bool,
         added_by: str, verified: bool, server_source: str = "gateway",
         identity: Optional[Mapping[str, object]] = None) -> dict:
    row = {"server": server, "instance": instance, "gateway_url": gateway_url,
           "token_ref": token_ref, "primary": primary, "added_by": added_by, "added_at": _now(),
           "verified": verified, "server_source": server_source, "disabled": False}
    _learn_fields(row, identity or {})
    return row


def _learn_fields(row: dict, seen: Mapping[str, object]) -> None:
    """Copy the identity fields a preview carries onto the row; an absent or empty one is left as is."""
    for key in IDENTITY_FIELDS:
        value = seen.get(key)
        if isinstance(value, str) and value:
            row[key] = value


def _find(rows: list, instance: str) -> dict:
    match = [r for r in rows if r["instance"] == instance]
    if not match:
        raise UnknownConnection(f"no connection {instance or '<primary>'}")
    return match[0]


# ── API ──────────────────────────────────────────────────────────────────────

def list_connections(workspace: Optional[Path] = None, *, vault=None) -> list:
    """Every row, validated; [] when no record exists.

    An uninitialized record (no file yet) first takes what `import_from_env` finds, so a token the
    connect flow wrote after the engine started shows up on the next list. A record that exists
    but is empty is left alone: its rows were removed on purpose, and a lingering token must not
    bring them back. An import that fails is logged and the list still answers; a record that
    fails validation raises as before. Every list then adopts the launch keys a host wrote
    (`channel_launch_keys`), as `add_connection` does; a removed key stays removed."""
    path = record_path(workspace)
    rows = _read(path)
    if not rows and not path.exists():
        try:
            if import_from_env(workspace=workspace, vault=vault):
                rows = _read(path)
        except Exception as e:  # noqa: BLE001 - the list answers even when nothing could be imported
            logging.getLogger(__name__).warning("connections: import on an empty record failed (%s)", type(e).__name__)
    # A desktop that signs in on a secondary homeserver first writes only its launch key.
    return _read(path) if _adopt_launch_keys(rows, workspace, vault) else rows


def _adopt_launch_keys(rows: list, workspace: Optional[Path], vault) -> bool:
    """Import the launch keys no row owns yet; True when the import ran. Never raises."""
    try:
        known = {r["token_ref"] for r in rows} | {k for r in rows for k in r.get("launch_keys") or []}
        known |= set(removed_env_refs(workspace))
        taken = {r["instance"] for r in rows}
        # A key whose instance another row holds never becomes a row; skipping it keeps a list read-only.
        new = {v: t for v, t in channel_launch_keys().items()
               if v not in known and v[len(INSTANCE_TOKEN_PREFIX):].lower() not in taken}
        if not new:
            return False
        import_from_env(new, workspace=workspace, vault=vault)
        return True
    except Exception as e:  # noqa: BLE001 - the list answers even when nothing could be adopted
        logging.getLogger(__name__).warning("connections: adopting launch keys failed (%s)", type(e).__name__)
        return False


def removed_env_refs(workspace: Optional[Path] = None) -> list:
    """Env token names whose rows were removed; import_from_env leaves them alone."""
    return _read_record(record_path(workspace))[REMOVED_KEY]


def known_servers(workspace: Optional[Path] = None, *, instances=None) -> list:
    """Every DotSpace the resolver registers (`dotspace.registered_instances`: the configured
    list, else the built-in default), one entry per server in registry order, joined with the
    rows: `connected` is whether a row exists for it, `instance` that row's slug or None, and
    `primary` / `disabled` that row's flags. Nothing is fetched; a server no row names is
    the picker's offer, a server with a row is already in the directory."""
    if instances is None:
        try:
            import dotspace  # type: ignore
            instances = dotspace.registered_instances()
        except Exception:  # noqa: BLE001 - without the resolver there is no registry to offer
            instances = []
    by_server = {r["server"]: r for r in list_connections(workspace)}
    out, seen = [], set()
    for d in instances:
        server = str(getattr(d, "server", "") or "").lower()
        if not server or server in seen:
            continue
        seen.add(server)
        row = by_server.get(server)
        out.append({"server": server, "connected": row is not None,
                    "instance": row["instance"] if row else None,
                    "primary": bool(row and row["primary"]), "disabled": bool(row and row.get("disabled"))})
    return out


def channel_launch_keys(environ: Optional[Mapping[str, str]] = None) -> dict:
    """{var: token} for every `AG2_REMOTE_TOKEN_<INST>` the AG2 Space channel env file sets, then the
    environment's (which win): the launch keys a desktop host writes after the engine started."""
    environ = os.environ if environ is None else environ
    found = {}
    try:
        from channel_env_resolve import resolve_launch_key_env
        from channel_token import token_from_env_file
        from util_paths import claude_home_path
        path = resolve_launch_key_env(claude_home_path("channels"), "ag2space")
        names = re.findall(r"^\s*(AG2_REMOTE_TOKEN_[A-Za-z0-9_]+)=", path.read_text(), re.M) if path else []
        found = {v: token_from_env_file(v, path) for v in names}
    except Exception:  # noqa: BLE001 - no channel home or an unreadable file is simply no keys
        found = {}
    found.update({v: environ[v] for v in environ if _ENV_VAR_RE.match(v)})
    return {v: t.strip() for v, t in found.items() if t and t.strip()}


def add_connection(token: str, *, added_by: str, expected_server: str, instance: Optional[str] = None,
                   preview: Optional[dict] = None, fetch: Optional[Callable] = None,
                   resolver=None, getaddrinfo=None, workspace: Optional[Path] = None,
                   vault=None, environ: Optional[Mapping[str, str]] = None, kill=None,
                   skip_backlog: bool = False, worker: Optional[str] = None) -> "tuple[dict, bool]":
    """Save the token as a row once its gateway still answers to `expected_server`.

    With `worker`, the row is that pool worker's own identity (`add_worker_identity`): matched only
    among that worker's rows, never primary, its slug `worker_instance_for`, and saved only for a
    verified agent that no other row runs as (`WorkerIdentityUnverified`, `WorkerIdentityShared`).

    With `skip_backlog`, a row this call creates records `not_before` (now, epoch seconds): its
    bridge settles every task stamped earlier unqueued (`backlog_reason`). An existing row keeps its own.

    Launch keys not yet in the record (`channel_launch_keys`) are imported first, under the instance
    their launcher already runs them as, so a token for one of their servers adopts that row instead
    of starting a second bridge on another slug. Returns (row, created). The same connection (see `_same_connection`) returns its row,
    re-keyed to the identity's server when the row was provisional and this preview is
    verified, and touches the vault never. The row is primary only when the install has no
    primary yet (the first row ever saved); later rows never are. The secret goes to the vault
    under the row's token_ref before the row exists; a vault key no row owns is never overwritten.

    A verified code for the legacy row's server that is not the secret that row runs on re-adopts
    the server (`_readopts_legacy`): getting it rotated the environment's credential, so the code
    becomes a new named, app-managed row and the legacy row is retired the way `promote` leaves a
    legacy bridge a named row covers. Its row is dropped, its bridge stopped, the record marked
    `legacy_parked` and REMOTE_TASK_TOKEN remembered as removed, so no launcher starts it on the
    dead token. Refused for another agent than the one the legacy row learned (`TokenAgentMismatch`,
    as `update_token`) and while that bridge runs as the primary (`LegacyPrimaryInUse`).
    """
    if added_by not in ADDED_BY:
        raise ConnectionsError(f"added_by must be one of {', '.join(ADDED_BY)}")
    if instance is not None and not isinstance(instance, str):
        raise ConnectionsError("instance must be a string")
    seen = preview if preview is not None else preview_connection(token, fetch=fetch, resolver=resolver,
                                                                  getaddrinfo=getaddrinfo)
    server = str(seen.get("server") or "")
    if not server:
        raise InvalidToken("token carries no gateway URL (expected 'https://<gateway>|<secret>')")
    if not isinstance(expected_server, str) or expected_server.strip().lower() != server:
        raise ConnectionMismatch(server, expected_server if isinstance(expected_server, str) else "")
    if seen.get("authenticated") is False:
        raise TokenRejected()
    if worker is not None and (not isinstance(worker, str) or not WORKER_RE.match(worker)):
        raise ConnectionsError(f"worker {worker!r} is not a pool worker id")
    inst = instance if instance is not None else (worker_instance_for(server, worker) if worker
                                                  else instance_for(server))
    if not INSTANCE_RE.match(inst):
        raise ConnectionsError(f"instance {inst!r} is not a slug of [A-Za-z0-9_-]{{1,32}}")
    if inst in RESERVED_INSTANCES:
        raise ConnectionsError(f"instance {inst!r} is a reserved name ({', '.join(RESERVED_INSTANCES)}); pass another")
    ref = token_ref_for(inst)
    vault = _vault(vault)
    keys = channel_launch_keys(environ)
    if keys:
        import_from_env(keys, workspace=workspace, vault=vault, resolver=resolver)
    stored = False
    try:
        with _transaction(workspace) as rec:
            rows = rec["rows"]
            existing = _same_connection(rows, seen, worker)
            retired = None
            if existing is None and worker:
                _check_worker_identity(rows, seen, worker)
            elif worker and seen.get("verified") and existing.get("agent_mxid") \
                    and seen.get("agent_mxid") != existing.get("agent_mxid"):
                raise WorkerIdentityExists(f"worker {worker} already has an agent of its own on {existing['server']} "
                                           f"({existing['agent_mxid']}); rotate or retire it instead")
            if existing is not None and not worker and _readopts_legacy(existing, seen, token, vault, environ):
                mine, theirs = existing.get("agent_mxid"), seen.get("agent_mxid")
                if mine and theirs != mine:
                    raise TokenAgentMismatch("", f"the code is for agent {theirs}, not {mine}")
                pid = bridge_pid("", workspace)
                if pid and (existing["primary"] or not any(r["primary"] for r in rows)):
                    raise LegacyPrimaryInUse(pid)
                rows.remove(existing)
                retired, existing = existing, None
            if existing is not None:
                _rekey(existing, seen)
                return dict(existing), False
            if any(r["instance"] == inst or r["token_ref"] == ref for r in rows):
                raise ConnectionsError(f"instance {inst!r} is taken by another server; pass another instance")
            if _vault_get(vault, ref):
                raise VaultKeyInUse(f"vault key {ref} already holds a secret that no connection owns")
            stored = True  # a failed store may still have landed (vault_keychain_state_unknown)
            _vault_store(vault, ref, token.strip())
            if retired is not None:
                stop_bridge("", workspace=workspace, kill=kill)
                rec[LEGACY_PARKED_KEY] = True
                rec[REMOVED_KEY] = sorted(set(rec[REMOVED_KEY]) | {retired["token_ref"]})
            row = _row(server=server, instance=inst, gateway_url=str(seen["gateway_url"]), token_ref=ref,
                       primary=not worker and not any(r["primary"] for r in rows), added_by=added_by,
                       verified=bool(seen.get("verified")),
                       server_source=str(seen.get("server_source") or "gateway"),
                       identity=seen)
            if worker:
                row["worker"] = worker
            if skip_backlog:
                row["not_before"] = int(time.time())
            rows.append(row)
            rec[REMOVED_KEY] = [x for x in rec[REMOVED_KEY] if x != ref]
    except Exception:
        if stored:
            # A secret without a row would be unreachable; take it back out.
            try:
                vault.delete(ref)
            except Exception:  # noqa: BLE001
                pass
        raise
    return dict(row), True


def _check_worker_identity(rows: list, seen: Mapping[str, object], worker: str) -> None:
    """Refuse a worker identity whose agent the gateway did not name, that another row runs as, or
    that an owner no core row serves holds."""
    agent = str(seen.get("agent_mxid") or "") if seen.get("verified") else ""
    if not agent:
        raise WorkerIdentityUnverified("the gateway did not confirm which agent this code is for"
                                       + (f" ({seen['error']})" if seen.get("error") else ""))
    taken = next((r for r in rows if r.get("agent_mxid") == agent), None)
    if taken is not None:
        whose = f"worker {taken['worker']}" if taken.get("worker") else "the core"
        raise WorkerIdentityShared(f"agent {agent} is already {whose}'s ({taken['instance'] or '<legacy>'}); "
                                   f"worker {worker} needs an agent of its own")
    owner = str(seen.get("owner_mxid") or "")
    owners = sorted({str(r["owner_mxid"]) for r in _core_rows(rows) if r.get("owner_mxid")})
    if not owner or owner not in owners:
        logging.getLogger(__name__).error("connections: worker %s refused: agent %s is held by %s, not the core's "
                                          "owner (%s)", worker, agent, owner or "no named owner",
                                          ", ".join(owners) or "none recorded")
        raise WorkerOwnerMismatch(f"agent {agent} is held by {owner or 'no owner the gateway names'}, not the "
                                  f"core's owner ({', '.join(owners) or 'no core row names one'})")


def _readopts_legacy(row: Mapping[str, object], seen: Mapping[str, object], token: str, vault,
                     environ: Optional[Mapping[str, str]]) -> bool:
    """Whether a code matched to `row` re-adopts its server: the row is the legacy one, the preview
    is verified, and the code is not the secret the row's vault key or environment holds."""
    if row["instance"] or not seen.get("verified"):
        return False
    environ = os.environ if environ is None else environ
    held = (environ.get(PRIMARY_TOKEN_REF) or "").strip() or primary_token_from_channel_file(environ)
    return token.strip() not in (held, _vault_snapshot(vault, str(row["token_ref"])))


def _core_rows(rows: list) -> list:
    """The rows that are the install's own lanes: every row but a pool worker's own identity."""
    return [r for r in rows if not r.get("worker")]


def _same_connection(rows: list, seen: Mapping[str, object], worker: Optional[str] = None) -> Optional[dict]:
    """The row this preview belongs to, among the core rows, or among `worker`'s own rows. A row
    whose server the registry or an identity vouches for matches on server; a provisional
    (gateway-sourced) row matches only on its own gateway host, so it can never stand in for a
    real connection elsewhere."""
    server = str(seen.get("server") or "")
    host = str(seen.get("gateway_host") or "")
    rows = [r for r in rows if r.get("worker") == (worker or None)]
    for r in rows:
        if r["server_source"] != "gateway" and r["server"] == server:
            return r
    for r in rows:
        if host and host_of_url(r["gateway_url"]) == host:
            return r
    return None


def _rekey(row: dict, seen: Mapping[str, object]) -> bool:
    """A verified identity replaces a provisional server in place; the instance slug stays. A row
    already keyed by identity only refreshes its identity fields from a verified preview of the
    same server AND the same agent (or one it has not learned yet), never its key: another agent
    of that server is another connection, whatever becomes of its code."""
    if not seen.get("verified"):
        return False
    if row["server_source"] == "identity":
        if str(seen.get("server") or "") == row["server"] and row.get("agent_mxid") in (None, seen.get("agent_mxid")):
            _learn_fields(row, seen)
        return False
    row.update(server=str(seen["server"]), server_source="identity", verified=True)
    _learn_fields(row, seen)
    return True


def learn_identity(instance: str, preview: Mapping[str, object], *, workspace: Optional[Path] = None) -> dict:
    """Re-key `instance` from a verified preview of its own token (see `_rekey`); the row either way."""
    with _transaction(workspace) as rec:
        row = _find(rec["rows"], instance)
        _rekey(row, preview)
    return dict(row)


def primary_instance(workspace: Optional[Path] = None) -> Optional[str]:
    """The instance slug of the primary row ("" for the legacy unsuffixed bridge); None when no
    row is primary. The legacy launch reads it to drop the proactive room from its environment
    once a named row holds the primary, so only one bridge posts nudges."""
    for row in list_connections(workspace):
        if row.get("primary"):
            return str(row.get("instance") or "")
    return None


def read_rows(workspace: Optional[Path] = None) -> list:
    """Every row as stored, read only: unlike `list_connections` it never imports from the
    environment. [] when the record is missing or unreadable."""
    try:
        return _read(record_path(workspace))
    except (SchemaError, OSError):
        return []


def primary_server(workspace: Optional[Path] = None) -> str:
    """The primary row's homeserver, "" when there is none: the install's default server, which a
    caller passes to `dotspace` instead of naming one."""
    row = primary_row(workspace)
    return row["server"] if row else ""


def enabled_rows(workspace: Optional[Path] = None) -> list:
    """The rows a bridge serves (neither disabled nor parked), read only."""
    return [r for r in read_rows(workspace) if not r.get("disabled") and not r.get("parked")]


def no_primary(workspace: Optional[Path] = None) -> bool:
    """Whether the record has rows but none is primary: then no bridge owns unaddressed proactive
    messages or the owner's cards. Read only; an unreadable or missing record is False."""
    try:
        rows = _read(record_path(workspace))
    except (SchemaError, OSError):
        return False
    return bool(rows) and not any(r["primary"] for r in rows)


def legacy_keeps_proactive_room(workspace: Optional[Path] = None) -> bool:
    """Asked by the legacy bridge right after it takes its lease: whether it may keep the proactive
    room. Under the record lock, so a `set_primary` either committed first (False here) or runs
    after and sees this bridge's lease (refused); an unreadable record keeps it (env-only fail-open)."""
    try:
        with _records_lock(workspace):
            rows = _read(record_path(workspace))
    except (SchemaError, OSError):
        return True
    return not any(r["primary"] and r["instance"] for r in rows)


def legacy_parked(workspace: Optional[Path] = None) -> bool:
    """Whether the legacy row is parked, or the legacy bridge that has no row: asked by
    its launchers before they spawn it and by the bridge right after it takes its lease. Under the
    record lock, so a `promote` that is stopping it commits first; an unreadable record parks nothing
    (the env-only fail-open)."""
    try:
        with _records_lock(workspace):
            rec = _read_record(record_path(workspace))
    except (SchemaError, OSError):
        return False
    return rec[LEGACY_PARKED_KEY] or any(not r["instance"] and r.get("parked") for r in rec["rows"])


def owns_unaddressed(instance: str, workspace: Optional[Path] = None) -> bool:
    """Whether the bridge running as `instance` owns unaddressed proactive messages and the owner's
    cards: the lane `unaddressed_owner` names, under its slug or a launch-key alias."""
    owner, _from = unaddressed_owner(workspace)
    if owner is None:
        return not instance
    return instance in [str(owner["instance"])] + alias_instances(owner)


def _owner_dm_as(row: Mapping[str, object], inst: str, workspace: Optional[Path]) -> str:
    """The checked owner DM the row's bridge wrote while running as `inst` (state/owner-routing<suffix>.json:
    a private room, bound to the row's agent when the row names one); "" when none."""
    path = _workspace(workspace) / "state" / f"owner-routing{'.' + inst if inst else ''}.json"
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(rec, dict) or not rec.get("owner_dm") or rec.get("private") is not True:
        return ""
    agent = str(row.get("agent_mxid") or "")
    return str(rec["owner_dm"]) if not agent or rec.get("identity") == agent else ""


def owner_dm(row: Mapping[str, object], workspace: Optional[Path] = None) -> str:
    """The row's checked owner DM: under its own instance, else the one launch-key alias that has one; "" when none."""
    own = _owner_dm_as(row, str(row.get("instance") or ""), workspace)
    if own:
        return own
    found = {dm for dm in (_owner_dm_as(row, inst, workspace) for inst in alias_instances(row)) if dm}
    return found.pop() if len(found) == 1 else ""


def _has_owner_dm(row: Mapping[str, object], workspace: Optional[Path]) -> bool:
    """Whether the row's bridge has a checked owner DM on disk under its own instance. Every lane reads it alike."""
    return bool(_owner_dm_as(row, str(row.get("instance") or ""), workspace))


def _lane_owner_dms(row: Mapping[str, object], workspace: Optional[Path]) -> set:
    """Every checked owner DM of the row's bridge, under its instance or a launch-key alias it runs as."""
    names = [str(row.get("instance") or "")] + alias_instances(row)
    return {dm for dm in (_owner_dm_as(row, inst, workspace) for inst in names) if dm}


def is_owner_dm(room: str, workspace: Optional[Path] = None) -> bool:
    """Whether `room` is the owner's checked DM with any agent of this install; no record is no."""
    return bool(room) and any(room in _lane_owner_dms(row, workspace) for row in [{}, *read_rows(workspace)])


def unaddressed_owner(workspace: Optional[Path] = None) -> "tuple[Optional[dict], Optional[dict]]":
    """(the row whose bridge owns unaddressed messages, the designated row it was handed from or None).
    Designated: the primary row. A designated lane with no owner DM can only hold them (one checked DM
    under its instance or launch-key aliases; two that disagree count as none), so they go
    to the first enabled lane whose bridge is running (a fresh lane record) and has one (the
    unsuffixed lane first, then by name). Only a lane serving the same owner (`owner_mxid`, where
    both rows name one) may take them. With none, the designated lane keeps them.
    (None, None) when the record is unreadable or names no primary: the legacy bridge, as before."""
    try:
        rows = _read(record_path(workspace))
    except (SchemaError, OSError):
        return None, None
    designated = next((r for r in rows if r["primary"]), None)
    if designated is None:
        return None, None
    if len(_lane_owner_dms(designated, workspace)) == 1:
        return designated, None
    owner = designated.get("owner_mxid")
    # A worker's own identity never takes them: it answers only what is addressed to it.
    live = [r for r in _core_rows(rows) if r is not designated and not r.get("disabled") and not r.get("parked")
            and (not owner or not r.get("owner_mxid") or r.get("owner_mxid") == owner)]
    live.sort(key=lambda r: (bool(r["instance"]), str(r["instance"])))
    taker = next((r for r in live if _has_owner_dm(r, workspace) and _lane_running(r, workspace)), None)
    return (taker, designated) if taker is not None else (designated, None)


def _lane_running(row: Mapping[str, object], workspace: Optional[Path]) -> bool:
    """Whether the row's bridge is running now: its lane record (agent_identity.lane_state) is fresh.
    An owner-routing file outlives a crashed or revoked bridge; a handoff to it would strand."""
    try:
        state, _rec = _agent_identity().lane_state(_workspace(workspace) / "state", str(row.get("instance") or ""))
        return state == _agent_identity().LANE_FRESH
    except Exception:  # noqa: BLE001 - unknown is not running
        return False


def lane_server(instance: str, workspace: Optional[Path] = None) -> str:
    """The homeserver the row running as `instance` (by slug or launch-key alias) names; "" if none."""
    try:
        rows = _read(record_path(workspace))
    except (SchemaError, OSError):
        return ""
    row = next((r for r in rows if instance and instance in [r["instance"]] + alias_instances(r)), None)
    return str((row or {}).get("server") or "")


def lane_agent_group(instance: str, workspace: Optional[Path] = None) -> Optional[str]:
    """The agent the row running as `instance` speaks for: its pool worker id, or "" for the core,
    whose rows on several homeservers are one agent; "" with no record at all (no pool workers then).
    None when the record or the row is unreadable."""
    if not record_path(workspace).exists():
        return ""
    try:
        rows = _read(record_path(workspace))
    except (SchemaError, OSError):
        return None
    row = next((r for r in rows if instance in [r["instance"]] + alias_instances(r)), None)
    return None if row is None else str(row.get("worker") or "")


def _names_mxid(text: str, mxid: str) -> bool:
    """Whether `text` names `mxid` as a whole token; localparts alone repeat across homeservers."""
    return bool(re.search(r"(?<![\w./#=+\-@])" + re.escape(mxid) + r"(?![\w\-/+=@]|[.:][\w\-])", text or ""))


def _listed_members(field: object) -> set:
    """The mxids a task's `room_members` lists ("a, b (+3 more)", or a list); the cap drops the rest."""
    items = field if isinstance(field, list) else re.sub(r"\s*\(\+\d+ more\)\s*$", "", str(field or "")).split(",")
    return {str(m).strip() for m in items if str(m).strip()}


def event_owner_lanes(task: Mapping[str, object], workspace: Optional[Path] = None,
                      group: Optional[str] = None) -> list:
    """The lane names (instance, then its aliases) whose bridge answers a room message more than one
    running lane of one agent may receive: the one lane whose agent the body names, else (the body
    naming none) the one it replies to, else the primary. `group` (`lane_agent_group`) limits the
    lanes to that agent's: another agent's lanes answer their own copy. Only facts every lane reads
    alike decide it (body, `reply_to_sender`, `room_members`).
    [] (no preference: the first lane to see it answers) unless two lanes are enabled, the owner's
    bridge runs and its agent is a listed member of the room; an unreadable record is []."""
    try:
        rows = [r for r in _read(record_path(workspace)) if not r.get("disabled") and not r.get("parked")]
    except (SchemaError, OSError):
        return []
    if group is not None:
        rows = [r for r in rows if str(r.get("worker") or "") == group]
    if len(rows) < 2:
        return []
    import local_task_protocol
    body, replied = str(task.get("task") or ""), str(task.get("reply_to_sender") or "")
    # Only a reply's own words count (its quote of the parent names that sender); a non-reply's
    # leading "> " lines are its own text.
    if replied or local_task_protocol.split_reply_context(body)[0] is not None:
        body = local_task_protocol.reply_action_text(body)
    # A body mention is addressed on purpose; a reply only says whose message it answers.
    named = [r for r in rows if r.get("agent_mxid") and _names_mxid(body, str(r["agent_mxid"]))]
    if not named:
        named = [r for r in rows if r.get("agent_mxid") and replied == r["agent_mxid"]]
    owner = named[0] if len(named) == 1 else next((r for r in rows if r["primary"]), None)
    if owner is None or str(owner.get("agent_mxid") or "") not in _listed_members(task.get("room_members")):
        return []
    lanes = [str(owner["instance"])] + alias_instances(owner)
    return lanes if any(_bridge_pid_or_none(n, workspace) for n in lanes) else []


# ── room → connection ────────────────────────────────────────────────────────

class NoConnectionForRoom(ConnectionsError):
    """A room-scoped operation has no usable connection; never answered with another server's."""


class WorkerRoomAmbiguous(AmbiguousWorkerIdentity, NoConnectionForRoom):
    """A room operation with no room, from a worker with an agent on several servers: no server to act on.
    Every handler of NoConnectionForRoom refuses it as such."""


def server_of_room(room_id: str) -> str:
    """The domain after a room ID's first colon, lowercased; '' for an ID that names none."""
    _, sep, server = (room_id or "").strip().partition(":")
    return server.lower() if sep and server else ""


def _row_servers(row: Mapping[str, object]) -> set:
    return {s for s in (str(row["server"]).lower(), server_of_mxid(str(row.get("agent_mxid") or ""))) if s}


def primary_row(workspace: Optional[Path] = None) -> Optional[dict]:
    """The primary row as recorded, read only (no import, no vault); None when no row is
    primary or the record is missing or unreadable."""
    try:
        rows = _read(record_path(workspace))
    except (SchemaError, OSError):
        return None
    return next((dict(r) for r in rows if r["primary"]), None)


def connection_for_room(room_id: Optional[str], workspace: Optional[Path] = None,
                        environ: Optional[Mapping[str, str]] = None, task_file=None) -> Optional[dict]:
    """The row a room operation acts through: the row whose server equals the room ID's domain
    exactly; for an ID naming no domain, or no room, the primary. None keeps the caller's own
    single-connection resolution: fewer than two rows, no primary, or an unreadable record.
    NoConnectionForRoom when the domain has no row, or its row is disconnected.
    In a pool worker's session (`session_worker`) with an identity of its own, `acting_identity`
    decides; a reply to `task_file` posts as the agent `task_reply_agent` binds it to, or is refused.
    A worker's session with no serving identity of its own is refused (WorkerHasNoIdentity) unless
    `worker_acts_as_core` allows it; a core task it holds is still answered as that core agent."""
    worker = session_worker(environ)
    try:
        every = _read(record_path(workspace))
    except (SchemaError, OSError):
        every = None
    if worker and not _serving_own(every or [], worker):
        try:
            worker_acts_as_core(worker, workspace, environ)
        except WorkerHasNoIdentity as e:
            if task_file is None or every is None or e.reason in ("record_missing", "record_unreadable"):
                raise
            agent = task_reply_agent(task_file, room_id, worker, every, workspace)
            return dict(_core_row_for(every, server_of_room(room_id or ""), agent))
    if every is None:
        return None
    agent = ""
    if task_file is not None and _serving_own(every, worker):
        agent = task_reply_agent(task_file, room_id, worker, every, workspace)
    own = acting_identity(every, room_id, worker, workspace, agent)
    if own is not None:
        return dict(own)
    rows = _core_rows(every)
    if len(rows) < 2:
        return None
    server = server_of_room(room_id or "")
    if not server:
        primary = next((r for r in rows if r["primary"]), None)
        return dict(primary) if primary else None
    return dict(_server_row(rows, server))


def serves_bare_room(instance: str, room_id: str, workspace: Optional[Path] = None) -> bool:
    """Whether the core lane `instance` serves `room_id`, an id that names no server: the row whose checked owner DM
    it is, as no other agent is in that room; else the row `connection_for_room` acts through there, else the only
    row; with none, the unsuffixed bridge."""
    try:
        rows = _core_rows(_read(record_path(workspace)))
    except (SchemaError, OSError):
        rows = []
    row = next((r for r in rows if room_id in _lane_owner_dms(r, workspace)), None) \
        or connection_for_room(room_id, workspace, environ={})
    if row is None:
        if len(rows) != 1:
            return not instance
        row = rows[0]
    return instance in [str(row["instance"])] + alias_instances(row)


def _server_row(rows: list, server: str) -> dict:
    """The row serving `server` among `rows`; NoConnectionForRoom when none does or it is disconnected."""
    row = next((r for r in rows if server in _row_servers(r)), None)
    if row is None:
        have = ", ".join(sorted(str(r["server"]) for r in rows))
        raise NoConnectionForRoom(f"no connection for server {server} (connected: {have}); "
                                  f"connect {server} to act in this room")
    if row.get("disabled"):
        raise NoConnectionForRoom(f"connection {row['instance'] or '<legacy>'} for server {server} "
                                  "is disconnected; reconnect it to act in this room")
    return row


def room_agent_mxid(room_id: Optional[str], *, workspace: Optional[Path] = None,
                    environ: Optional[Mapping[str, str]] = None, task_file=None) -> Optional[str]:
    """The agent identity a room operation acts as, from the row `connection_for_room` routes it to:
    the row's recorded `agent_mxid`, else AGENT_MXID in the row's channel env file, kept only when it
    names that row's server. None keeps the caller's own resolution; '' when the row names none."""
    row = connection_for_room(room_id, workspace, environ, task_file)
    if row is None:
        return None
    environ = os.environ if environ is None else environ
    instance = str(row["instance"])
    channel_dir = lane_channel_dir(instance, environ) if instance else None
    servers = _row_servers(row)
    for mxid in (row.get("agent_mxid"), _channel_dir_value(channel_dir, "AGENT_MXID")):
        if isinstance(mxid, str) and _STRICT_MXID_RE.fullmatch(mxid.strip()) and server_of_mxid(mxid.strip()) in servers:
            return mxid.strip()
    return ""


def _launch_file_value(name: str) -> str:
    """`name` in the AG2 Space channel env file the launch keys are read from; '' when none."""
    try:
        from channel_env_resolve import resolve_launch_key_env
        from channel_token import token_from_env_file
        from util_paths import claude_home_path
        path = resolve_launch_key_env(claude_home_path("channels"), "ag2space")
        return (token_from_env_file(name, path) or "").strip() if path else ""
    except Exception as e:  # noqa: BLE001 - no channel home or an unreadable file is simply no value
        logging.getLogger(__name__).debug("connections: launch key file unreadable (%s)", type(e).__name__)
        return ""


def _channel_dir_value(channel_dir: Optional[str], name: str) -> str:
    """`name` in `channels/<channel_dir>`'s env file (None: the legacy row's channel); '' when none.
    Read whether or not the file holds a token: an identity file need not carry one."""
    try:
        from channel_credentials import CHANNEL
        from channel_env_resolve import candidates, channel_env_is_contained, device_env
        from channel_token import token_from_env_file
        from util_paths import claude_home_path
        home, source = claude_home_path("channels"), channel_dir or CHANNEL
        files = [device_env(source)] + [c for c in candidates(home / source)
                                        if channel_env_is_contained(c, home, source)]
        return next((v.strip() for v in (token_from_env_file(name, f) for f in files if f) if v and v.strip()), "")
    except Exception as e:  # noqa: BLE001 - no channel home or an unreadable file is simply no value
        logging.getLogger(__name__).debug("connections: channel env %s unreadable (%s)",
                                          channel_dir or "<primary>", type(e).__name__)
        return ""


def _channel_dir_tokens(channel_dir: Optional[str]) -> list:
    """Relay tokens in `channels/<channel_dir>`'s env file; None is the legacy row's channel."""
    try:
        from channel_credentials import CHANNEL
        from channel_env_resolve import resolve_channel_env
        from channel_token import RELAY_TOKEN_VARS, token_from_env_file
        from util_paths import claude_home_path
        path = resolve_channel_env(claude_home_path("channels"), channel_dir or CHANNEL)
        return [token_from_env_file(v, path) for v in RELAY_TOKEN_VARS] if path else []
    except Exception:  # noqa: BLE001 - no channel home or an unreadable file is simply no token
        return []


def row_token(row: Mapping[str, object], token: str) -> str:
    """`token` as the `url|secret` a row's credential is: a combined one as it is, a bare secret joined
    to the row's own gateway_url (`legacy_relay_token`); '' when that gateway is no gateway URL."""
    return legacy_relay_token(token, str(row.get("gateway_url") or ""))


def connection_credential(row: Mapping[str, object], environ: Optional[Mapping[str, str]] = None, *,
                          vault=None) -> "tuple[str, str]":
    """(gateway_url, token) for one row: the first token among its env var, its launch keys, its
    channel env file and its vault key whose embedded gateway (if any) is the row's own host. The
    token is always `url|secret`: a bare secret is joined to the row's gateway (`row_token`)."""
    environ = os.environ if environ is None else environ
    ref, instance = str(row["token_ref"]), str(row["instance"])
    refs = [ref] + [str(k) for k in row.get("launch_keys") or []]
    candidates = [environ.get(r, "") for r in refs]
    if instance:
        keys = channel_launch_keys(environ)
        candidates += [keys.get(r, "") for r in refs]
    candidates += _channel_dir_tokens(channel_dir_for(instance, environ) if instance else None)
    host = host_of_url(str(row["gateway_url"]))

    def own(tok) -> str:
        tok = row_token(row, tok)
        return tok if tok and host_of_url(gateway_url_of(tok)) == host else ""
    tok = next((own(t) for t in candidates if own(t)), "")
    if not tok:
        try:
            tok = own(_vault_get(_vault(vault), ref))
        except VaultUnavailable:
            tok = ""
    if tok:
        return str(row["gateway_url"]), tok
    raise NoConnectionForRoom(f"connection {instance or '<legacy>'} for server {row['server']} has no "
                              f"token for its gateway under {ref}")


def room_credential(room_id: Optional[str], *, workspace: Optional[Path] = None,
                    environ: Optional[Mapping[str, str]] = None, vault=None,
                    task_file=None) -> "Optional[tuple[str, str]]":
    """(gateway_url, token) a room operation must use, or None to keep the caller's own resolution
    (see `connection_for_room`). NoConnectionForRoom names what is missing."""
    row = connection_for_room(room_id, workspace, environ, task_file)
    return None if row is None else connection_credential(row, environ, vault=vault)


def set_primary(instance: str, *, workspace: Optional[Path] = None) -> dict:
    """Make `instance` the primary; proactive and owner-DM defaults follow it at the next launch.
    Refused before anything is written: a disabled or parked row (`DisabledCannotBePrimary`,
    `ParkedCannotBePrimary`: neither launches); any named promotion while the legacy bridge runs,
    whatever the record's primary (`LegacyPrimaryRunning`: it settles the room once, at start, so it
    may hold it); a lease that proves no holder (`BridgeLeaseIndeterminate`). The returned row carries
    `relaunch_needed`: true when the new primary's bridge is running, since it keeps its launch
    environment until `reconnect`."""
    with _transaction(workspace) as rec:
        row = _find(rec["rows"], instance)
        if row.get("worker"):
            raise WorkerCannotBePrimary(instance)
        if row.get("disabled"):
            raise DisabledCannotBePrimary(instance)
        if row.get("parked"):
            raise ParkedCannotBePrimary(instance)
        promoted = not row["primary"]
        if promoted and instance:
            legacy = bridge_pid("", workspace)
            if legacy:
                raise LegacyPrimaryRunning(instance, legacy)
        relaunch = bool(promoted and instance and bridge_pid(instance, workspace))
        for r in rec["rows"]:
            r["primary"] = r is row
    out = dict(row)
    out["relaunch_needed"] = relaunch
    return out


def _owner_row(rows: list, workspace: Optional[Path]) -> Optional[dict]:
    """The row whose bridge owns unaddressed messages now (`owns_unaddressed`): the primary, else
    the legacy row while its bridge runs."""
    primary = next((r for r in rows if r["primary"]), None)
    if primary is not None:
        return primary
    legacy = next((r for r in rows if not r["instance"]), None)
    return legacy if legacy is not None and bridge_pid("", workspace) else None


def promote(instance: str, *, repo: Path, logs_dir: Path, environ: Optional[Mapping[str, str]] = None,
            workspace: Optional[Path] = None, vault=None, spawn=None, kill=None,
            python: Optional[str] = None, connect_timeout_s: Optional[float] = None, park: bool = False) -> dict:
    """Make `instance` the primary while the old primary's bridge may still run, the legacy one included.

    In order: under the record lock, clear the row's `parked` flag and flip the primary to it, so
    `launch_env` gives its bridge the proactive room; stop the row's bridge if one runs (it was
    launched as a secondary, without the room) and `start` it, unless that bridge is already connected:
    then it keeps running through the flip and the row carries `relaunch_needed`; wait up to `CONNECT_TIMEOUT_S` for
    that bridge's own status to show the gateway accepted its token; then, under one hold of the
    record lock, confirm the flip. The old owner's bridge (`_owner_row` before the flip) keeps
    running as a secondary unless `park`: then it is stopped by the stop path `disconnect` uses and
    its row marked `parked`, and a legacy bridge with no row of its own (a named row covers its
    server) is stopped and parked as well (`legacy_parked`). Ownership moves at the
    flip (`owns_unaddressed` reads the record per pass): until the new bridge polls nobody owns
    unaddressed messages, and they wait. Refused before anything changes: a disabled row. A start
    that fails is `NewPrimaryNotStarted`, one that never connects `NewPrimaryNotConnected`; those,
    a refused stop (`BridgeStillRunning`, `BridgeLeaseIndeterminate`) and `PromoteConflict` (the
    primary moved, or the row to park was removed or parked, while it waited) re-raise after the
    rollback: the primary flag (never over a newer move) and a cleared `parked` flag are restored,
    a bridge this call started is stopped and one it stopped is started again, the lanes are synced to
    the restored record, and the old bridge was never touched (a rowless legacy bridge already stopped stays parked). The legacy row is `_promote_legacy`.
    Idempotent: on the current primary it only starts the bridge if it is down. The row carries
    `previous` (the parked instance, None when nothing was parked), `kept` (the old owner left
    running, None when there was none or it was parked), `stopped_pid`, `legacy_stopped_pid`,
    `launch`, `changed` and `relaunch_needed` (the new primary's bridge runs without the room: one
    that was up under another launch and could not be relaunched)."""
    if not instance:
        return _promote_legacy(workspace, kill, park, environ=environ, vault=vault)
    with _transaction(workspace) as rec:
        row = _find(rec["rows"], instance)
        if row.get("worker"):
            raise WorkerCannotBePrimary(instance)
        if row.get("disabled"):
            raise DisabledCannotBePrimary(instance)
        before = next((r["instance"] for r in rec["rows"] if r["primary"]), None)
        old = _owner_row(rec["rows"], workspace)
        old_inst = None if old is None or old is row else old["instance"]
        was_parked, was_primary = bool(row.pop("parked", False)), row["primary"]
        for r in rec["rows"]:
            r["primary"] = r is row
        snapshot = dict(row)
    undo = {"instance": instance, "before": before, "was_parked": was_parked, "workspace": workspace,
            "kill": kill, "started": 0, "relaunched": False}
    start_kw = dict(repo=repo, logs_dir=logs_dir, environ=environ, workspace=workspace, vault=vault,
                    spawn=spawn, python=python)
    try:
        with _records_lock(workspace):  # stop and start in one hold: the lane keeper starts lanes under it
            # A possibly connected bridge gets the normal wait without a preemptive stop.
            if not was_primary and _connected_bridge(snapshot, workspace) == 0:
                # A stop that signals and then is refused has still taken it down: rollback restarts it.
                undo["relaunched"] = any(bridge_pid(i, workspace) for i in [instance] + alias_instances(snapshot))
                _stop_row(snapshot, workspace, kill)
            launch = start(instance, **start_kw)
        if not launch.get("ok"):
            raise NewPrimaryNotStarted(instance, str(launch.get("reason") or "launch_failed"))
        undo["started"] = int(launch.get("pid") or 0) if launch.get("lease") == "held" else 0
        _await_connected(instance, int(launch.get("holder_pid") or launch.get("pid") or 0), workspace,
                         CONNECT_TIMEOUT_S if connect_timeout_s is None else connect_timeout_s)
    except ConnectionsError:
        # The record is rolled back under the lock: its lanes follow it even if the restart itself fails.
        try:
            with _records_lock(workspace):
                _undo_promote(_read_record(record_path(workspace)), **undo)
                _restart_secondary(undo, start_kw)
        finally:
            _refresh_mcp_lanes(workspace, environ, vault)
        raise
    path = record_path(workspace)
    failure = restart_failure = None
    with _records_lock(workspace):  # a rollback's stop and restart share one hold
        rec = _read_record(path)
        row = next((r for r in rec["rows"] if r["instance"] == instance), None)
        old = next((r for r in rec["rows"] if old_inst is not None and r["instance"] == old_inst), None)
        stopped = legacy_stopped = 0
        try:
            # Another writer may have moved the primary while the new bridge connected.
            if row is None or not row["primary"] or (park and old_inst is not None and (old is None or old.get("parked"))):
                raise PromoteConflict(instance)
            if row.get("disabled"):
                raise DisabledCannotBePrimary(instance)
            if park and not any(not r["instance"] for r in rec["rows"]):
                legacy_stopped = stop_bridge("", workspace=workspace, kill=kill)
                rec[LEGACY_PARKED_KEY] = rec[LEGACY_PARKED_KEY] or bool(legacy_stopped)
            stopped = _stop_row(old, workspace, kill) if park and old is not None else 0
        except ConnectionsError as e:
            _undo_promote(rec, **undo, restore_primary=not isinstance(e, PromoteConflict))
            failure = e
        else:
            if park and old is not None:
                old["parked"] = True
            row.pop("parked", None)
            for r in rec["rows"]:
                r["primary"] = r is row
            _write(path, rec)
        if failure is not None:
            try:
                _restart_secondary(undo, start_kw)
            except Exception as e:  # noqa: BLE001 - re-raised below, once the lanes follow the record
                restart_failure = e
    # The lanes follow the committed record, not the launch: `start` synced them while the old
    # owner was still unparked, and parking it above is a change no launch follows.
    _refresh_mcp_lanes(workspace, environ, vault)
    if restart_failure is not None:
        raise restart_failure from failure
    if failure is not None:
        raise failure
    out = dict(row)
    parked = old if park else None
    out.update(previous=None if parked is None else parked["instance"],
               kept=None if park or old is None else old["instance"], stopped_pid=stopped,
               legacy_stopped_pid=legacy_stopped, launch=launch,
               changed=parked is not None or bool(legacy_stopped) or was_parked or not was_primary,
               relaunch_needed=launch.get("lease") in ("already_running", "alias_running") and not was_primary)
    return out


def _connected_bridge(row: Mapping[str, object], workspace: Optional[Path]) -> Optional[int]:
    """Connected lease holder, 0 for no match, None when its last poll needs confirmation."""
    inst = str(row["instance"])
    try:
        pid = bridge_pid(inst, workspace)
    except BridgeLeaseIndeterminate:
        return 0
    sidecar = _sidecar(inst, workspace)
    if not pid or sidecar.get("pid") != pid or not sidecar.get("connected"):
        return 0
    connected = _reported_connection(sidecar, _writer_gone(sidecar))
    if connected is None:
        return None
    return pid if connected else 0


def _promote_legacy(workspace: Optional[Path], kill, park: bool = False, *,
                    environ: Optional[Mapping[str, str]] = None, vault=None) -> dict:
    """`promote('')`: the engine never launches the legacy bridge, so it must already run
    (`LegacyBridgeNotRunning`); under one hold of the record lock flip, and under `park` stop the old
    owner's bridge and park its row. That bridge settled the proactive room when it started, so with a named
    primary then it runs without the room and the row carries `relaunch_needed`: its launchers
    restart it (`bash src/restart.sh`). The lanes are synced to the committed record after."""
    path = record_path(workspace)
    with _records_lock(workspace):
        rec = _read_record(path)
        row = _find(rec["rows"], "")
        if row.get("disabled"):
            raise DisabledCannotBePrimary("")
        if not bridge_pid("", workspace):
            raise LegacyBridgeNotRunning()
        was_parked, was_primary = bool(row.get("parked")), row["primary"]
        old = _owner_row(rec["rows"], workspace)
        old = None if old is row else old
        stopped = _stop_row(old, workspace, kill) if park and old is not None else 0
        if park and old is not None:
            old["parked"] = True
        row.pop("parked", None)
        rec[LEGACY_PARKED_KEY] = False
        for r in rec["rows"]:
            r["primary"] = r is row
        _write(path, rec)
    # No launch follows the legacy flip, so nothing else would drop the parked owner's lane.
    _refresh_mcp_lanes(workspace, environ, vault)
    out = dict(row)
    parked = old if park else None
    out.update(previous=None if parked is None else parked["instance"],
               kept=None if park or old is None else old["instance"], stopped_pid=stopped, legacy_stopped_pid=0,
               launch=None, changed=parked is not None or was_parked or not was_primary,
               relaunch_needed=bool(old is not None and old["instance"]))
    return out


def _await_connected(instance: str, pid: int, workspace: Optional[Path], timeout_s: float) -> None:
    """Until the deadline: return once `pid`'s own status file says the gateway answered its poll;
    `NewPrimaryNotConnected` when that status shows the token rejected, the bridge exits, or time runs out."""
    deadline = time.monotonic() + timeout_s
    while True:
        sidecar = _sidecar(instance, workspace)
        if pid and sidecar.get("pid") == pid:
            if sidecar.get("connected") and (os.name != "nt" or
                                             _reported_connection(sidecar, _writer_gone(sidecar))):
                return
            if derive_state(sidecar, {})[1] == "auth_rejected":
                raise NewPrimaryNotConnected(instance, "auth_rejected")
        if not pid or _exited(pid):
            raise NewPrimaryNotConnected(instance, "exited")
        if time.monotonic() >= deadline:
            raise NewPrimaryNotConnected(instance, "timeout")
        time.sleep(0.2)


def _undo_promote(rec: dict, *, instance: str, before: Optional[str], was_parked: bool,
                  workspace: Optional[Path], kill, started: int, relaunched: bool,
                  restore_primary: bool = True) -> None:
    """Under the record lock: stop the bridge `promote` started, put the primary back on `before`
    (unless another writer moved it since) and restore the row's `parked` flag; a bridge that will
    not stop keeps the row unparked."""
    down = True
    if started:
        try:
            stop_bridge(instance, workspace=workspace, kill=kill)
        except ConnectionsError:
            down = False
    for r in rec["rows"]:
        if restore_primary:
            r["primary"] = r["instance"] == before
        if r["instance"] == instance and was_parked and down:
            r["parked"] = True
    _write(record_path(workspace), rec)


def _restart_secondary(undo: dict, start_kw: dict) -> None:
    """After a rollback, in the same hold of the record lock as its stop: start again, as a
    secondary, the bridge `promote` stopped to relaunch it."""
    if undo["relaunched"]:
        start(undo["instance"], **start_kw)


def unpark(instance: str, *, repo: Path, logs_dir: Path, environ: Optional[Mapping[str, str]] = None,
           workspace: Optional[Path] = None, vault=None, spawn=None, python: Optional[str] = None) -> dict:
    """Clear the row's `parked` flag and, for a named row, `start` its bridge as a secondary (`launch`
    in the row; None for the legacy row, whose launchers resume it, and for a disabled one).
    Un-parking a row that is not parked only starts it. `''` also clears the parked legacy bridge
    that has no row of its own (a bare `{"instance": ""}` comes back). The lanes are synced to the
    committed record after: the legacy row gets no launch, so no launch would bring its lane back."""
    with _transaction(workspace) as rec:
        if not instance:
            rec[LEGACY_PARKED_KEY] = False
        row = next((r for r in rec["rows"] if r["instance"] == instance), None)
        if row is None and instance:
            row = _find(rec["rows"], instance)
        row = {"instance": "", "primary": False} if row is None else row
        row.pop("parked", None)
    out = dict(row)
    out["launch"] = start_added(row, repo=repo, logs_dir=logs_dir, environ=environ, workspace=workspace,
                                vault=vault, spawn=spawn, python=python)
    _refresh_mcp_lanes(workspace, environ, vault)
    return out


def park(instance: str, *, workspace: Optional[Path] = None, kill=None) -> dict:
    """Stop a secondary's bridge (and any held under its alias names) and mark its row `parked`, under
    one hold of the record lock: the plan skips it and the legacy bridge stands down on it until
    `unpark`. Refused for the primary (`PrimaryCannotPark`); a bridge that will not stop leaves the
    row as it was. `''` with no legacy row parks the rowless legacy bridge (`legacy_parked`). The row
    carries `stopped_pid` (0 when none ran)."""
    path = record_path(workspace)
    with _records_lock(workspace):
        rec = _read_record(path)
        row = next((r for r in rec["rows"] if r["instance"] == instance), None)
        if row is None and instance:
            row = _find(rec["rows"], instance)
        if row is None:
            stopped = stop_bridge("", workspace=workspace, kill=kill)
            rec[LEGACY_PARKED_KEY] = True
            _write(path, rec)
            return {"instance": "", "primary": False, "parked": True, "stopped_pid": stopped}
        if row["primary"]:
            raise PrimaryCannotPark(instance)
        stopped = _stop_row(row, workspace, kill)
        row["parked"] = True
        _write(path, rec)
    drop_mcp_lane(instance, workspace)
    out = dict(row)
    out["stopped_pid"] = stopped
    return out


def park_legacy(*, workspace: Optional[Path] = None, kill=None) -> dict:
    """The cutover's one step: park every lane but the primary's, each as `park` does, and the
    rowless legacy bridge when it runs. Refused with no primary (`NoPrimary`). A stop that is refused
    re-raises after the rows already stopped are recorded parked; a rerun finishes the rest. Returns
    {primary, parked: [instance], stopped: {instance: pid}}."""
    path = record_path(workspace)
    parked, stopped = [], {}
    with _records_lock(workspace):
        rec = _read_record(path)
        primary = next((r for r in rec["rows"] if r["primary"]), None)
        if primary is None:
            raise NoPrimary()
        try:
            for row in rec["rows"]:
                if row is primary or row.get("parked"):
                    continue
                stopped[row["instance"]] = _stop_row(row, workspace, kill)
                row["parked"] = True
                parked.append(row["instance"])
            if primary["instance"] and not any(not r["instance"] for r in rec["rows"]):
                pid = stop_bridge("", workspace=workspace, kill=kill)
                if pid and not rec[LEGACY_PARKED_KEY]:
                    stopped[""] = pid
                    parked.append("")
                rec[LEGACY_PARKED_KEY] = rec[LEGACY_PARKED_KEY] or bool(pid)
        finally:
            _write(path, rec)
            for inst in parked:
                drop_mcp_lane(inst, workspace)
    return {"primary": primary["instance"], "parked": parked, "stopped": stopped}


def remove_connection(instance: str, *, force: bool = False, workspace: Optional[Path] = None,
                      vault=None, kill=None) -> dict:
    """Stop the bridge, then drop the row, its vault key, its launch record and (a named row) its
    status sidecar, all under the record lock; the primary only under `force`. Other rows and their
    bridges are untouched; no row inherits the primary flag.
    An env-imported row is remembered so import_from_env does not bring it back."""
    vault = _vault(vault)
    path = record_path(workspace)
    # Cleanup stays under the record lock: a same-name re-add must not have its new files deleted.
    with _records_lock(workspace):
        rec = _read_record(path)
        rows = rec["rows"]
        row = _find(rows, instance)
        if row["primary"] and not force:
            raise PrimaryProtected("refusing to remove the primary connection without force")
        stopped = _stop_row(row, workspace, kill) if instance else 0
        _vault_delete(vault, row["token_ref"])
        rows.remove(row)
        if row["added_by"] == "env":
            rec[REMOVED_KEY] = sorted(set(rec[REMOVED_KEY]) | {row["token_ref"]})
        _write(path, rec)
        stale = [launch_record_path(instance, workspace)]
        if instance:  # stop_bridge waited for the process to exit, so no later status write lands
            from workspace_default import status_path
            name = f"gateway-status.{instance}.json"
            stale += [status_path(name, _workspace(workspace)), _workspace(workspace) / name]
        for stale_path in stale:
            try:
                stale_path.unlink()
            except FileNotFoundError:
                pass
        drop_mcp_lane(instance, workspace)
    out = dict(row)
    out["stopped_pid"] = stopped
    return out


# ── a pool worker's own identity ─────────────────────────────────────────────

# One row naming the worker: a named, never-primary lane that queues every task to that worker and
# posts nothing proactive. Its token, however it arrived (`source`), lives in the vault.

WORKER_TOKEN_SOURCES = {"paste": "owner", "agent_link": "agent_link"}


def agent_ids(workspace: Optional[Path] = None) -> "Optional[dict]":
    """{"": the primary row's agent_mxid, worker id: its row's agent_mxid} for rows that name one,
    read only; {} with no record; None when the record exists but cannot be read. A worker with an
    agent on several servers is named by its one on the primary's server, else its first."""
    path = record_path(workspace)
    try:
        rows = _read(path)
    except (SchemaError, OSError):
        return {} if not path.exists() else None
    out = {}
    primary = next((r for r in rows if r.get("primary") and not r.get("worker")), None)
    if str((primary or {}).get("agent_mxid") or "").strip():
        out[""] = str(primary["agent_mxid"]).strip()
    home = str((primary or {}).get("server") or "").lower()
    for worker in dict.fromkeys(str(r["worker"]) for r in rows if r.get("worker")):
        mine = [r for r in rows if r.get("worker") == worker and _agent_of(r)]
        row = next((r for r in mine if home and home in _row_servers(r)), mine[0] if mine else None)
        if row is not None:
            out[worker] = _agent_of(row)
    return out


def worker_identities(worker: str, workspace: Optional[Path] = None) -> list:
    """Every identity row `worker` holds, one per server, read only; [] when it has none or the record
    is unreadable."""
    try:
        rows = _read(record_path(workspace))
    except (SchemaError, OSError):
        return []
    return [dict(r) for r in rows if worker and r.get("worker") == worker]


def _pick_identity(worker: str, rows: list, server: Optional[str]) -> Optional[dict]:
    """The row of `rows` on `server`; with no server, the only one. AmbiguousWorkerIdentity when the
    worker holds several and no server was named."""
    if server:
        server = server.strip().lower()
        return next((r for r in rows if server in _row_servers(r)), None)
    if len(rows) > 1:
        have = ", ".join(sorted(str(r["server"]) for r in rows))
        raise AmbiguousWorkerIdentity(f"worker {worker} has an agent on several servers ({have}); name the "
                                      "server to act on")
    return rows[0] if rows else None


def worker_identity(worker: str, workspace: Optional[Path] = None, *,
                    server: Optional[str] = None) -> Optional[dict]:
    """`worker`'s own identity row on `server`, read only; with no server, its only one. None when it has
    none there (or the record is unreadable); AmbiguousWorkerIdentity when it holds several and no
    server was named."""
    return _pick_identity(worker, worker_identities(worker, workspace), server)


def require_no_worker_identity(worker: str, server: str, workspace: Optional[Path] = None) -> None:
    """The one check that `worker` may gain an agent on `server`: WorkerIdentityExists when it already
    holds one there. An identity on another server is no bar."""
    if not server:
        raise ConnectionsError(f"no server to check worker {worker}'s identity on")
    row = worker_identity(worker, workspace, server=server)
    if row is not None:
        raise WorkerIdentityExists(f"worker {worker} already has an agent of its own on {server} "
                                   f"({row.get('agent_mxid') or row['instance']}); rotate or retire it instead")


# Folder state ("own", "migrating", "committing") and `retiring` live in the worker's one `worker_storage`
# entry, shared by all its identities; each identity row mirrors them as `dirs` and `retiring`.
WORKER_DIRS_KEY = "dirs"
WORKER_DIRS_OWN = "own"
WORKER_DIRS_MIGRATING = "migrating"
WORKER_DIRS_COMMITTING = "committing"
WORKER_DIRS_STATES = (WORKER_DIRS_OWN, WORKER_DIRS_MIGRATING, WORKER_DIRS_COMMITTING)
WORKER_LANE_DIRS_STATES = (WORKER_DIRS_OWN, WORKER_DIRS_COMMITTING)
WORKER_SWITCH_KEY = "switch"
WORKER_RETIRING_KEY = "retiring"
WORKER_AGENTS_DIR = "agents"


def worker_agents_dir(workspace: Optional[Path] = None) -> Path:
    """`<workspace>/agents`: the folder every agent's own root and declaration lives under."""
    return _workspace(workspace) / WORKER_AGENTS_DIR


def worker_root(agent_mxid: str, workspace: Optional[Path] = None) -> Path:
    """`<workspace>/agents/<segment of agent_mxid>`: the agent's own folder; ValueError on an empty id."""
    return worker_agents_dir(workspace) / _agent_identity().root_segment(agent_mxid)


def _worker_storage(rows: list, saved: Mapping) -> dict:
    """Keep each worker's first storage anchor, including when its original identity is removed. A worker
    with no entry yet takes its folder state and retiring marker from its rows' `dirs` and `retiring`."""
    storage = {worker: dict(home) for worker, home in saved.items()}
    workers = dict.fromkeys(r["worker"] for r in rows if r.get("worker"))
    for worker, home in storage.items():
        if worker not in workers:  # a fully retired worker keeps its anchor, not its retirement
            home.pop(WORKER_RETIRING_KEY, None)
    for worker in workers:
        mine = [r for r in rows if r.get("worker") == worker and str(r.get("agent_mxid") or "").strip()]
        if worker in storage or not mine:
            continue
        row = next((r for r in mine if r.get(WORKER_DIRS_KEY) == WORKER_DIRS_OWN),
                   next((r for r in mine if r.get(WORKER_DIRS_KEY) in WORKER_DIRS_STATES), mine[0]))
        home = {"agent_mxid": str(row["agent_mxid"]).strip(), "own": row.get(WORKER_DIRS_KEY) == WORKER_DIRS_OWN}
        if row.get(WORKER_DIRS_KEY) in (WORKER_DIRS_MIGRATING, WORKER_DIRS_COMMITTING):
            home[WORKER_SWITCH_KEY] = row[WORKER_DIRS_KEY]
        if any(r.get(WORKER_RETIRING_KEY) for r in mine):
            home[WORKER_RETIRING_KEY] = True
        storage[worker] = home
    return storage


def _home_state(home: Optional[Mapping]) -> str:
    if not home:
        return ""
    return WORKER_DIRS_OWN if home["own"] else str(home.get(WORKER_SWITCH_KEY) or "")


def _storage_state(record: Mapping, worker: str) -> str:
    """`worker`'s folder state from its storage entry: one of WORKER_DIRS_STATES, or "" (shared)."""
    if not worker or not any(r.get("worker") == worker for r in record["rows"]):
        return ""
    return _home_state(record.get("worker_storage", {}).get(worker))


def _storage_dirs(record: Mapping, worker: str, workspace: Optional[Path], *,
                  states: tuple = (WORKER_DIRS_OWN,), include_shared: bool = False) -> "Optional[tuple[Path, Path]]":
    if not worker or not any(r.get("worker") == worker for r in record["rows"]):
        return None
    home = record.get("worker_storage", {}).get(worker)
    if not home or not (_home_state(home) in states or include_shared):
        return None
    root = worker_root(home["agent_mxid"], workspace)
    return root / "tasks", root / "results"


def _record_or_none(workspace: Optional[Path], *, strict: bool = False) -> Optional[dict]:
    """The record, read only; None when it is unreadable, which `strict` raises instead (SchemaError or
    OSError)."""
    try:
        return _read_record(record_path(workspace))
    except (SchemaError, OSError):
        if strict:
            raise
        return None


def worker_dirs(worker: str, workspace: Optional[Path] = None, *,
                strict: bool = False) -> "Optional[tuple[Path, Path]]":
    """The worker's stable task/results folders once its state is "own", shared by all its identities;
    None for shared storage, a switch not yet committed, or an unreadable record unless `strict`, which
    raises."""
    record = _record_or_none(workspace, strict=strict)
    return _storage_dirs(record, worker, workspace) if record else None


def worker_storage_root(worker: str, workspace: Optional[Path] = None) -> Optional[Path]:
    """The stable worker storage root, including while the worker uses shared folders."""
    record = _record_or_none(workspace)
    dirs = _storage_dirs(record, worker, workspace, include_shared=True) if record else None
    return dirs[0].parent if dirs else None


def worker_dirs_state(worker: str, workspace: Optional[Path] = None) -> str:
    """`worker`'s folder state: "own" (`worker_dirs` names them), "migrating" or "committing" (a switch not
    yet committed: nothing new is routed to it, and only a "committing" worker's lanes run on its own
    folders) or "" (shared, or unreadable)."""
    record = _record_or_none(workspace)
    return _storage_state(record, worker) if record else ""


def worker_target_dirs(worker: str, workspace: Optional[Path] = None, *,
                       strict: bool = False) -> "Optional[tuple[Path, Path]]":
    """The folders `worker` is switching to or is on (any folder state); None otherwise, or when
    unreadable unless `strict`, which raises."""
    record = _record_or_none(workspace, strict=strict)
    return _storage_dirs(record, worker, workspace, states=WORKER_DIRS_STATES) if record else None


def worker_lane_dirs(worker: str, workspace: Optional[Path] = None) -> "Optional[tuple[Path, Path]]":
    """The folders `worker`'s lanes run on: its own once its switch is "committing" or "own"; else None."""
    record = _record_or_none(workspace)
    return _storage_dirs(record, worker, workspace, states=WORKER_LANE_DIRS_STATES) if record else None


def worker_retiring(worker: str, workspace: Optional[Path] = None) -> bool:
    """Whether `worker`'s retirement has begun (`begin_worker_retirement`); False for an unreadable record."""
    record = _record_or_none(workspace) if worker else None
    if not record or not any(r.get("worker") == worker for r in record["rows"]):
        return False
    return bool(record.get("worker_storage", {}).get(worker, {}).get(WORKER_RETIRING_KEY))


def _mirror_storage(record: dict, worker: str) -> None:
    """Copy `worker`'s storage state onto each of its identity rows (`dirs`, `retiring`)."""
    home = record["worker_storage"].get(worker) or {}
    state, retiring = _home_state(home), bool(home.get(WORKER_RETIRING_KEY))
    for identity in record["rows"]:
        if identity.get("worker") != worker:
            continue
        if state:
            identity[WORKER_DIRS_KEY] = state
        else:
            identity.pop(WORKER_DIRS_KEY, None)
        if retiring:
            identity[WORKER_RETIRING_KEY] = True
        else:
            identity.pop(WORKER_RETIRING_KEY, None)


@contextlib.contextmanager
def worker_switch_lock(worker: str, workspace: Optional[Path] = None) -> Iterator[None]:
    """One worker's folder-switch lock: a switch's moves and its "own" write, and retirement's marker,
    read and hand-off of its own inbox, each run whole under it, so neither lands inside the other."""
    if not WORKER_RE.match(str(worker or "")):
        raise ConnectionsError(f"{worker!r} is not a pool worker id")
    # Lock order: task (pool_router) -> deliveries folder (pool_delivery) -> this -> the record lock.
    with locked_file(_workspace(workspace) / "state" / "locks" / f"worker-switch-{worker}.lock", create_mode=0o600):
        yield


def begin_worker_retirement(worker: str, *, workspace: Optional[Path] = None, kill=None) -> Optional[list]:
    """Mark `worker` retiring (under its switch lock, so a switch's moves are all before it or none after
    it), then stop every one of its lanes and disable each row (`disconnect`); the rows, their secrets and
    its own folders stay until `retire_worker_identity`. Returns its rows; None when it has none;
    ConnectionsError when one fails."""
    with worker_switch_lock(worker, workspace):
        with _transaction(workspace) as record:
            if not any(r.get("worker") == worker for r in record["rows"]):
                return None
            storage = _worker_storage(record["rows"], record.get("worker_storage", {}))
            instances = [str(r["instance"]) for r in record["rows"] if r.get("worker") == worker]
            if worker in storage:
                storage[worker][WORKER_RETIRING_KEY] = True
                record["worker_storage"] = storage
                _mirror_storage(record, worker)
            else:  # rows naming no agent have no storage entry; the marker rides on them alone
                for r in record["rows"]:
                    if r.get("worker") == worker:
                        r[WORKER_RETIRING_KEY] = True
    for instance in instances:
        disconnect(instance, workspace=workspace, kill=kill)
    return worker_identities(worker, workspace)


def end_worker_retirement(worker: str, *, workspace: Optional[Path] = None) -> Optional[list]:
    """Undo `begin_worker_retirement` (an `enable`): the marker cleared and every one of its rows enabled
    again; the caller starts their lanes. Returns its rows; None when it has none."""
    with _transaction(workspace) as record:
        rows = [r for r in record["rows"] if r.get("worker") == worker]
        if not rows:
            return None
        storage = _worker_storage(record["rows"], record.get("worker_storage", {}))
        if worker in storage:
            storage[worker].pop(WORKER_RETIRING_KEY, None)
            record["worker_storage"] = storage
        for r in rows:
            r.pop(WORKER_RETIRING_KEY, None)
            r["disabled"] = False
        return [dict(r) for r in rows]


def ensure_worker_dirs(worker: str, workspace: Optional[Path] = None, *,
                       target: bool = False, lane: bool = False) -> "Optional[tuple[Path, Path]]":
    """`worker_dirs` (with `target`, `worker_target_dirs`; with `lane`, `worker_lane_dirs`), created: the agent
    root 0o700 (another local account reads none of its tasks), then tasks/ and results/ with their archive/
    beneath it. None for a worker without own folders."""
    dirs = (worker_target_dirs if target else worker_lane_dirs if lane else worker_dirs)(worker, workspace)
    if dirs is None:
        return None
    root = dirs[0].parent
    root.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(FileExistsError):
        os.mkdir(root, 0o700)
    os.chmod(root, 0o700)
    for d in dirs:
        (d / "archive").mkdir(parents=True, exist_ok=True)
    return dirs


def task_home(task_id: str, workspace: Optional[Path] = None) -> dict:
    """Where `task_id` lives: {"lane", "worker", "tasks", "results", "own"}. A task an own-dir worker's
    lane queued (`task_lane`) is in that worker's dirs, as is any other id whose task file (live or
    archived) is in an own-dir worker's tasks folder; else, or on an unreadable record, the shared ones."""
    ws = _workspace(workspace)
    home = {"lane": task_lane(task_id), "worker": "", "tasks": ws / "tasks", "results": ws / "results", "own": False}
    try:
        record = _read_record(record_path(ws))
        rows = record["rows"]
    except (SchemaError, OSError):
        return home
    row = None
    if home["lane"]:
        row = next((r for r in rows if home["lane"] in [r["instance"]] + alias_instances(r)), None)
    if row is None:
        row = next((r for r in rows if (dirs := _storage_dirs(record, r.get("worker", ""), ws))
                    and _holds_task(dirs[0], task_id)), None)
    home["worker"] = str((row or {}).get("worker") or "")
    dirs = _storage_dirs(record, home["worker"], ws)
    if dirs:
        home.update(tasks=dirs[0], results=dirs[1], own=True)
    return home


def _holds_task(tasks_dir: Path, task_id: str) -> bool:
    """Whether `tasks_dir` holds `task_id`'s task file: live under any claimed or assigned name, or archived."""
    import local_task_protocol
    import task_archive
    if not local_task_protocol.valid_archive_lookup_id(task_id):
        return False
    try:
        return (task_archive.find_task_file(tasks_dir, task_id) or
                local_task_protocol.find_archived_task(tasks_dir, task_id)) is not None
    except (OSError, ValueError):
        return False


def task_other_home(task_id: str, workspace: Optional[Path] = None) -> Optional[dict]:
    """{"tasks", "results"} a lane-queued task's worker uses under its other setting (own <-> shared),
    whose ARCHIVES may still hold the task's history after a switch; None for any other task."""
    ws = _workspace(workspace)
    home = task_home(task_id, ws)
    if not home["worker"]:
        return None
    if home["own"]:
        return {"tasks": ws / "tasks", "results": ws / "results"}
    try:
        record = _read_record(record_path(ws))
    except (SchemaError, OSError):
        return None
    dirs = _storage_dirs(record, home["worker"], ws, include_shared=True)
    return {"tasks": dirs[0], "results": dirs[1]} if dirs else None


def own_worker_homes(workspace: Optional[Path] = None) -> list:
    """[{"worker", "tasks", "results"}] for every worker with its own folders (`worker_dirs`), from one
    read of the record; [] when it is unreadable. Paths are lexical under the workspace, as worker_dirs'."""
    ws = _workspace(workspace)
    try:
        record = _read_record(record_path(ws))
    except (SchemaError, OSError):
        return []
    homes = []
    for worker in dict.fromkeys(r["worker"] for r in record["rows"] if r.get("worker")):
        dirs = _storage_dirs(record, worker, ws)
        if dirs:
            homes.append({"worker": worker, "tasks": dirs[0], "results": dirs[1]})
    return homes


def set_worker_dirs(worker: str, own, *, workspace: Optional[Path] = None) -> dict:
    """Set `worker`'s folder state under the record lock, in its storage entry and mirrored as `dirs` on every
    identity row: True "own", WORKER_DIRS_MIGRATING or WORKER_DIRS_COMMITTING that state, False clears it;
    returns a row. Refused (`ConnectionsError`) when the worker has no identity row naming an agent, or (for
    any state but False) its retirement has begun."""
    if own not in (True, False, WORKER_DIRS_MIGRATING, WORKER_DIRS_COMMITTING):
        raise ConnectionsError(f"dirs state must be True, False, {WORKER_DIRS_MIGRATING!r} or "
                               f"{WORKER_DIRS_COMMITTING!r}, not {own!r}")
    with _transaction(workspace) as record:
        row = next((r for r in record["rows"] if r.get("worker") == worker
                    and str(r.get("agent_mxid") or "").strip()), None)
        mxid = str((row or {}).get("agent_mxid") or "").strip()
        if not mxid:
            raise ConnectionsError(f"worker {worker} has no agent identity row")
        storage = _worker_storage(record["rows"], record.get("worker_storage", {}))
        anchor = storage[worker]["agent_mxid"]
        twins = [r["worker"] for r in record["rows"] if r.get("worker") and r["worker"] != worker
                 and (str(r.get("agent_mxid") or "").strip() == anchor
                      or storage.get(r["worker"], {}).get("agent_mxid") == anchor)]
        if own and twins:
            raise ConnectionsError(f"worker {twins[0]}'s row also names agent {anchor}: its own folder would be shared")
        if own and storage[worker].get(WORKER_RETIRING_KEY):
            raise ConnectionsError(f"worker {worker} is being retired: its folders are not switched")
        storage[worker]["own"] = own is True
        if own in (WORKER_DIRS_MIGRATING, WORKER_DIRS_COMMITTING):
            storage[worker][WORKER_SWITCH_KEY] = own
        else:
            storage[worker].pop(WORKER_SWITCH_KEY, None)
        record["worker_storage"] = storage
        _mirror_storage(record, worker)
        return dict(row)


# A worker's seat names its worker here (the pool launchers export it); the core's names none.
SESSION_WORKER_ENV = "SUTANDO_WORKER_ID"


def session_worker(environ: Optional[Mapping[str, str]] = None) -> str:
    """The pool worker this process is a session of (`SESSION_WORKER_ENV`); "" for the core's."""
    environ = os.environ if environ is None else environ
    worker = str(environ.get(SESSION_WORKER_ENV) or "")
    return worker if WORKER_RE.match(worker) else ""


def _serving_own(rows: list, worker: str) -> list:
    """`worker`'s own rows a lane serves (`_serving`: neither disabled nor parked), the MCP and note paths' test."""
    return [r for r in rows if worker and r.get("worker") == worker and _serving(r)]


def _agent_of(row: Mapping[str, object]) -> str:
    return str(row.get("agent_mxid") or "").strip()


def acting_identity(rows: list, room_id: Optional[str], worker: str,
                    workspace: Optional[Path] = None, task_agent: str = "") -> Optional[dict]:
    """The row `worker`'s session acts through in `room_id`; None when it has no serving identity
    row of its own (or is the core's session), leaving the install's rule. Identity comes from the
    task, never from which lane once handled the room:
    - answering a task (`task_agent`, as `task_reply_agent` bound it): exactly that agent's row, the
      worker's own or a core one, serving the room; any other row is refused, never substituted;
    - no task: its own row on the room's server (with no room or a domainless one, its only row:
      WorkerRoomAmbiguous when it holds one on several servers), except a core lane's own owner DM,
      which stays the core's.
    NoConnectionForRoom when nothing serves the room: never the core or the shared token in its place."""
    own = _serving_own(rows, worker)
    if not own:
        return None
    server = server_of_room(room_id or "")
    agent = (task_agent or "").strip()
    mine = next((r for r in own if server in _row_servers(r)), None) if server else (
        own[0] if len(own) == 1 else next((r for r in own if agent and agent == _agent_of(r)), None))
    if agent:
        if mine is not None and agent == _agent_of(mine):
            return mine
        if any(agent == _agent_of(r) for r in own):
            raise NoConnectionForRoom(f"the task is addressed to {agent}, which does not serve this room")
        return _core_row_for(rows, server, agent)
    core = [r for r in _core_rows(rows) if not server or server in _row_servers(r)]
    if room_id and any(room_id in _lane_owner_dms(r, workspace) for r in core):
        return _core_row_for(rows, server, "")
    if mine is not None:
        return mine
    if not server and len(own) > 1:
        raise WorkerRoomAmbiguous(f"worker {worker} has an agent on several servers and the room names none "
                                  "of them; an unprompted post is never sent as the core or with the shared token")
    raise NoConnectionForRoom(f"worker {worker} has no identity of its own for this room"
                              f"{' (server ' + server + ')' if server else ''}; an unprompted post is "
                              "never sent as the core or with the shared token")


def _core_row_for(rows: list, server: str, agent: str) -> dict:
    """The core row a worker's session acts through on `server` (any, with none named): `agent`'s
    only, when one is named; else the only or primary one. NoConnectionForRoom when none serves it."""
    core = _core_rows(rows)
    if agent:
        row = next((r for r in core if _agent_of(r) == agent and (not server or server in _row_servers(r))), None)
        if row is None:
            raise NoConnectionForRoom(f"no core connection is agent {agent} on this room's server")
    elif server:
        return _server_row(core, server)
    else:
        row = core[0] if len(core) == 1 else next((r for r in core if r["primary"]), None)
    if row is None:
        raise NoConnectionForRoom("no connection serves this room or is primary; a worker's session "
                                  "never posts with the shared token")
    if row.get("disabled"):
        raise NoConnectionForRoom(f"connection {row['instance'] or '<legacy>'} is disconnected; "
                                  "reconnect it to act in this room")
    return row


def _same_file(a, b) -> bool:
    try:
        return a is not None and b is not None and os.path.samefile(a, b)
    except OSError:
        return False


def task_reply_agent(task_file, room_id: Optional[str], worker: str, rows: list,
                     workspace: Optional[Path] = None) -> str:
    """The agent `worker`'s reply to `task_file` in `room_id` posts as. The file must be readable and
    the live file of the id it declares; its receiving agent and queuing lane must agree; the room
    must be the task's own. Addressed to the worker's own agent, that is all. Addressed to a core
    agent, its envelope must verify (`task_envelope`), the worker must hold the task (its own tasks
    folder, or the pool's delivery sentinel, whose lease `pool_holder.pool_delegation` judges) and it
    must be neither answered, archived nor quarantined.
    NoConnectionForRoom names any failed check."""
    import local_task_protocol
    import task_archive
    from task_envelope import attested_task_headers, verify_text
    ws = _workspace(workspace)
    path = Path(task_file) if task_file else None

    def refuse(why: str):
        raise NoConnectionForRoom(f"refusing to post for task file {task_file!r}: {why}")
    try:
        text = path.read_text(encoding="utf-8") if path is not None else None
    except (OSError, UnicodeError) as e:
        refuse(f"unreadable ({type(e).__name__})")
    if text is None:
        refuse("no task file named")
    tid = task_archive.task_id_for(path, accept=local_task_protocol.valid_archive_lookup_id)
    if not tid or not _same_file(task_archive.find_task_file(path.parent, tid), path):
        refuse("it is not the live file of the task it names")
    # archive_file parks a task it could not archive as `<id>.txt.archive-failed`: out of the queue, not a claim.
    if not path.name.endswith(".txt") or any(path.parent.glob(f"{glob.escape(tid)}.txt.archive-failed*")):
        refuse("it is quarantined (its archive failed), not a live task")
    headers = attested_task_headers(text, ws).headers
    said = str(headers.get("receiving_instance") or "").strip()
    lane = task_agent_mxid(tid, ws)
    if said and not _STRICT_MXID_RE.fullmatch(said):
        refuse("its receiving agent is malformed")
    if said and lane and said != lane:
        refuse(f"it is addressed to {said} but its lane runs as {lane}")
    agent = said or lane
    if not agent:
        refuse("it names no receiving agent")
    task_room = str(headers.get("channel_id") or headers.get("source_room_id") or "").strip()
    if not task_room or task_room != (room_id or ""):
        refuse("the post's room is not the task's room")
    if any(agent == _agent_of(r) for r in _serving_own(rows, worker)):
        return agent
    if not any(agent == _agent_of(r) for r in _core_rows(rows)):
        refuse(f"it is addressed to {agent}, neither this worker's agent nor the core's")
    verdict = verify_text(text, ws).get("verdict")
    if verdict != "verified":
        refuse(f"a core agent's reply needs a verified task envelope; it is {verdict}")
    home = task_home(tid, ws)
    held = home["own"] and home["worker"] == worker and _same_file(path.parent, home["tasks"])
    if not held and _same_file(path.parent, ws / "tasks"):
        try:
            from pool_holder import pool_delegation
            lease = pool_delegation(ws, tid, worker)
        except OSError:
            refuse("who holds it cannot be read")
        held = lease["held"]
        if held and lease["verdict"] != "live":
            logging.getLogger(__name__).warning("connections: pool delegation not current %s", json.dumps(
                {"event": "pool_delegation_not_current", "task_id": tid, "worker": worker,
                 "verdict": lease["verdict"], "detail": lease["detail"], "mode": lease["mode"],
                 "allowed": lease["allowed"]}, sort_keys=True))
        if held and not lease["allowed"]:
            refuse(f"its delegation to this worker is not current ({lease['verdict']}: {lease['detail']})")
    if not held:
        refuse("this worker does not hold it")
    from task_disposition import CLAIMED, PENDING, task_disposition
    state = task_disposition(ws, tid)
    if state not in (PENDING, CLAIMED):
        refuse(f"it is {state}")
    from undelivered_quarantine import find_quarantined
    if find_quarantined(home["results"], tid):
        refuse("its result is quarantined as undelivered")
    return agent


class NoWorkerCredential(ConnectionsError):
    """A pool worker's session has no credential of its own to act with; `reason` is one of
    WORKER_CREDENTIAL_REASONS. The core's credential is never the answer."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason, self.detail = reason, detail


WORKER_CREDENTIAL_REASONS = ("no_worker", "no_token", "ambiguous_server", "descriptor_missing",
                             "descriptor_unresolved", "no_identity", "disabled", "record_unreadable", "record_missing")
# Why a worker acts through the core's agent: only with `allow_core`, and only with no identity row at all.
WORKER_ACTS_AS_CORE_REASONS = ("no_identity",)
WORKER_NO_IDENTITY_DETAIL = {
    "no_identity": "it has no agent identity of its own on this server",
    "disabled": "its own agent identity here is disabled or parked",
    "record_unreadable": "the connections record cannot be read",
    "record_missing": "there is no connections record to read its identity from",
}
# The pool launchers set this in a worker's seat when the pool's compatibility opt-in is on; the core's names none.
WORKER_ACT_AS_CORE_ENV = "SUTANDO_WORKER_ACT_AS_CORE"


class WorkerHasNoIdentity(NoWorkerCredential, NoConnectionForRoom):
    """A pool worker's session with no serving identity of its own, refused where it would otherwise act
    as the core: every room client and its proactive notes. `reason` as WORKER_NO_IDENTITY_DETAIL names it."""


def worker_acts_as_core(worker: str, workspace: Optional[Path] = None,
                        environ: Optional[Mapping[str, str]] = None) -> bool:
    """For `worker`'s session once it has no serving identity of its own: True only when the pool's opt-in
    is on (WORKER_ACT_AS_CORE_ENV) and a readable record holds no identity row for it at all, the one case
    `worker_identity_decision` also lets act as the core. Otherwise WorkerHasNoIdentity with its reason."""
    environ = os.environ if environ is None else environ
    try:
        rows = _read_record(record_path(workspace), missing_ok=False)["rows"]
        reason = "disabled" if any(r.get("worker") == worker for r in rows) else "no_identity"
    except FileNotFoundError:
        reason = "record_missing"
    except (SchemaError, OSError):
        reason = "record_unreadable"
    opted_in = str(environ.get(WORKER_ACT_AS_CORE_ENV) or "").strip().lower() in ("1", "true", "yes", "on")
    if opted_in and reason in WORKER_ACTS_AS_CORE_REASONS:
        return True
    raise WorkerHasNoIdentity(reason, f"worker {worker}: {WORKER_NO_IDENTITY_DETAIL[reason]}; it acts as no "
                                      "one rather than as the core")


class WorkerSeatNotCore(NoWorkerCredential):
    """A pool worker's seat with an agent of its own asked to act as the core's agent (`own_identity`)."""


def require_core_seat(workspace: Optional[Path] = None, environ: Optional[Mapping[str, str]] = None) -> None:
    """For a caller about to act as the core's own agent with no task to answer: refused in a pool worker's
    seat unless `worker_acts_as_core` lets that worker act as the core (else WorkerHasNoIdentity); a worker
    with an agent of its own acts as that agent, never as the core's (WorkerSeatNotCore)."""
    worker = session_worker(environ)
    if not worker:
        return
    if any(_serving(r) for r in worker_identities(worker, workspace)):
        raise WorkerSeatNotCore("own_identity", f"worker {worker} acts as its own agent, so a command that acts "
                                "as the core's is refused in its seat; name the worker, or run it from the core")
    worker_acts_as_core(worker, workspace, environ)


# The pool's opt-in, read CLI > env > the host's .env > the worker-pool manifest, which ships it off.
POOL_ACT_AS_CORE_KEY = "WORKER_POOL_ACT_AS_CORE"


class AmbiguousSetting(ValueError):
    """More than one skill manifest declares a setting, so which one applies is not known."""


def _declared_config(key: str, manifest: Optional[Path]) -> dict:
    """The `config` block declaring `key`: `manifest`'s, else the one manifest under the skill roots that does;
    {} when none. Read bounded (`skill_roots.read_manifest`); an unreadable manifest declares nothing."""
    import skill_roots
    paths = [manifest] if manifest is not None else [m for _, m in skill_roots._manifests(skill_roots.skill_roots())]
    found = []
    for path in paths:
        try:
            cfg = skill_roots.read_manifest(path).get("config")
        except Exception:  # noqa: BLE001 — a FIFO, an oversized or a broken manifest declares nothing
            continue
        if isinstance(cfg, dict) and key in cfg:
            found.append((path, cfg))
    if len(found) > 1:
        names = ", ".join(p.parent.name for p, _ in found)
        raise AmbiguousSetting(f"{key} is declared by {len(found)} manifests: {names}")
    return found[0][1] if found else {}


def pool_act_as_core_configured(environ: Optional[Mapping[str, str]] = None, manifest: Optional[Path] = None) -> bool:
    """Whether a worker seat launched now carries the opt-in (`WORKER_ACT_AS_CORE_ENV`): the one parser both
    launchers and health-check use, read CLI > env > the host's .env > `manifest` (else the one manifest that
    declares the key; raises AmbiguousSetting for several). A running seat keeps its launch value until reseated."""
    import skill_config
    cfg = _declared_config(POOL_ACT_AS_CORE_KEY, manifest)
    # Exactly the values the launchers have always accepted, case included: widening an authority opt-in is its own change.
    value = skill_config.config_value(POOL_ACT_AS_CORE_KEY, environ=environ, manifest_cfg=cfg)
    return value in ("1", "true", "yes", "on")


def worker_identity_gap(worker: str, workspace: Optional[Path] = None, opted_in: bool = False) -> str:
    """Why `worker`'s room clients and proactive notes are refused (a WORKER_NO_IDENTITY_DETAIL reason);
    "" when it has a serving identity of its own, or `opted_in` lets it act as the core."""
    if any(_serving(r) for r in worker_identities(worker, workspace)):
        return ""
    try:
        worker_acts_as_core(worker, workspace, {WORKER_ACT_AS_CORE_ENV: "1" if opted_in else ""})
    except WorkerHasNoIdentity as e:
        return e.reason
    return ""


# The worker seat's s-space MCP proxy runs this argv to learn whose credential to mint with (see
# `mcp_worker_credential_argv`): a token comes from the vault to the proxy's memory, never a file.
MCP_WORKER_CREDENTIAL_ENV = "AG2_MCP_WORKER_CREDENTIAL"


def _serving(row: Mapping[str, object]) -> bool:
    return not row.get("disabled") and not row.get("parked")


def worker_enabled_identity(worker: str, workspace: Optional[Path] = None, *,
                            server: Optional[str] = None) -> Optional[dict]:
    """`worker`'s own identity row on `server` while a lane serves it (neither disabled nor parked), else
    None; with no server, its only serving one (AmbiguousWorkerIdentity when several serve). The one test
    of whether a worker acts as its own agent there; otherwise it acts as the core."""
    return _pick_identity(worker, [r for r in worker_identities(worker, workspace) if _serving(r)], server)


def worker_home_identity(worker: str, workspace: Optional[Path] = None) -> Optional[dict]:
    """The worker's serving identity on the primary connection; no other lane is a fallback."""
    from worker_lane import primary_identity
    return primary_identity(worker, workspace)


def session_proactive_name(name, environ: Optional[Mapping[str, str]] = None,
                           workspace: Optional[Path] = None) -> str:
    """The name this session publishes a proactive file under (`proactive_routing.stamp_worker`): stamped
    with its worker when the session is a pool worker's that acts as its own agent
    (`worker_home_identity`), so that worker's home lane claims it; unchanged for the core's session, for
    a worker `worker_acts_as_core` lets act through the core's agent (a core lane sends its notes), and for
    every name the stamp leaves alone (a task result). AmbiguousWorkerIdentity for a proactive note when the
    worker serves on several servers and none is the primary's; WorkerHasNoIdentity when it serves nowhere."""
    from proactive_routing import stamp_worker
    worker = session_worker(environ)
    if not worker or stamp_worker(name, worker) == Path(name).name:
        return Path(name).name
    if worker_home_identity(worker, workspace) is not None:
        return stamp_worker(name, worker)
    if any(_serving(r) for r in worker_identities(worker, workspace)):
        raise AmbiguousWorkerIdentity(f"worker {worker} has an agent on several servers and none on the primary "
                                      "connection's; its note names no server to be sent from")
    worker_acts_as_core(worker, workspace, environ)
    return Path(name).name


MCP_DESCRIPTOR_ENV = "AG2_MCP_DESCRIPTOR"


def mcp_seat_server(workspace: Optional[Path] = None, environ: Optional[Mapping[str, str]] = None) -> str:
    """The server the seat's agent MCP descriptor mints on: the one its proxy reads (`MCP_DESCRIPTOR_ENV`,
    which the proxy keeps for this resolver, wherever it lives), else the workspace's. Taken from the
    descriptor alone, never from which row is primary now (set_primary rewrites no descriptor): its own
    agent's server; for a descriptor naming no agent, the server whose row's gateway is exactly the
    descriptor's own relay or mint endpoint (host and port, a default port as stated), or the row its
    lane names outright. "" when there is no descriptor at all.
    NoWorkerCredential `descriptor_missing` when the variable names a descriptor that cannot be read (a
    seat told to use one is never resolved by another), and `descriptor_unresolved` when a descriptor is
    present but names no server by these, or names two."""
    environ = os.environ if environ is None else environ
    named = str(environ.get(MCP_DESCRIPTOR_ENV) or "")
    path = Path(named) if named else mcp_descriptor_path(workspace)
    if not named and not path.is_file():
        return ""
    try:
        desc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        if named:
            raise NoWorkerCredential("descriptor_missing", f"{MCP_DESCRIPTOR_ENV} names a descriptor that "
                                     "cannot be read") from None
        raise NoWorkerCredential("descriptor_unresolved", "the seat's MCP descriptor cannot be read") from None
    if not isinstance(desc, dict):
        raise NoWorkerCredential("descriptor_unresolved", "the seat's MCP descriptor is not an object")
    own = server_of_mxid(str(desc.get("agent_id") or ""))
    if own:
        return own.lower()
    try:
        rows = _read(record_path(workspace))
    except (OSError, SchemaError):
        rows = []
    # The exact endpoint, port included: a look-alike host or another port on the same host is not the row's.
    origins = {origin_of_url(str(desc.get(k) or "")) for k in ("relay", "mint_url")} - {""}
    by_host = {str(r["server"]).lower() for r in rows if origin_of_url(str(r.get("gateway_url") or "")) in origins}
    lane = str(desc.get("lane") or "")
    by_lane = {str(r["server"]).lower() for r in _core_rows(rows) if lane and lane != "primary"
               and r["instance"] == lane}
    found = by_host | by_lane
    if len(found) != 1:
        raise NoWorkerCredential("descriptor_unresolved", "the seat's MCP descriptor names no agent and "
                                 + ("its relay, mint host and lane name several servers" if found else
                                    "neither its relay nor its mint host nor its lane names a server"))
    return found.pop()


def proactive_author_agent(name, workspace: Optional[Path] = None) -> Optional[str]:
    """The agent a proactive file named `name` is posted as when a worker's session stamped it
    (`session_proactive_name`): that worker's own identity's `agent_mxid`; None for an unstamped name."""
    from proactive_routing import proactive_worker
    worker = proactive_worker(name)
    row = worker_identity(worker, workspace) if worker else None
    return str((row or {}).get("agent_mxid") or "").strip() or None


# Lower-case Cyrillic and Greek letters that render like Latin ones, folded before the core check.
_CONFUSABLES = str.maketrans("аеорсухікмтвнгјѕοεαρκτνιυ", "aeopcyxikmtbhrjsoeapktviu")
AUTHOR_PHRASE_MAX = 64


def _reads_as_core(phrase: str, host: str) -> bool:
    def fold(text):
        return unicodedata.normalize("NFKC", text).casefold().translate(_CONFUSABLES)
    folded = re.sub(r"[\W_]+$", "", fold(phrase))
    return bool(re.search(r"(^|[\W_])core$", folded)) or fold(f"the {host} core") in fold(phrase)


def proactive_author_phrase(name, host: str, workspace: Optional[Path] = None) -> str:
    """Who a proactive file named `name` speaks as, for its text: "the <host> core" for an unstamped
    name; for a worker's stamped one, "<name> (a worker on <host>)" with its own agent's display name,
    else its roster label, else just "a worker on <host>". The name is stripped of format characters
    and bounded; one that reads as the core (ends with "core", or holds the core's phrase) is dropped."""
    from proactive_routing import proactive_worker
    worker = proactive_worker(name)
    if not worker:
        return f"the {host} core"
    label = str((worker_identity(worker, workspace) or {}).get("agent_display_name") or "").strip()
    if not label:
        rows = _read_json(_workspace(workspace) / "state" / "roster.json").get("workers")
        row = rows.get(worker) if isinstance(rows, dict) else None
        row = row if isinstance(row, dict) else {}
        label = str(row.get("display_label") or row.get("label") or "").strip()
        label = "" if label == worker else label
    label = " ".join("".join(ch for ch in label if unicodedata.category(ch) != "Cf").split())
    if len(label) > AUTHOR_PHRASE_MAX:
        label = label[:AUTHOR_PHRASE_MAX - 1].rstrip() + "…"
    fallback = f"a worker on {host}"
    return fallback if not label or _reads_as_core(label, host) else f"{label} ({fallback})"


def worker_mcp_credential(worker: str, *, workspace: Optional[Path] = None,
                          environ: Optional[Mapping[str, str]] = None, vault=None,
                          server: Optional[str] = None, allow_core: bool = False) -> dict:
    """Whose credential a worker session's MCP proxy mints with. A worker that acts as its own agent
    (`worker_enabled_identity`) answers `acts_as: "worker"` with its row and token, resolved as every room
    client resolves one (`connection_credential`: the vault's, by its `token_ref`):
    `{worker, acts_as, lane, server, agent_id, relay, bearer}`, `bearer` the secret half. A worker with no
    identity, a disabled or parked one, or a missing or unreadable record is refused (`no_identity`, `disabled`,
    `record_missing`, `record_unreadable`). `allow_core`, the pool's explicit opt-in, covers one case only: a readable record
    holding no identity row for the worker at all answers `{worker, acts_as: "core", reason: "no_identity"}`;
    a missing or unreadable record, a disabled or parked row, or a row on another server only is still refused. The identity is the one on `server`, else on the server the seat's MCP
    descriptor mints on (`mcp_seat_server`: the proxy's own) when known, so a token is never minted on
    another server's.
    Refused with NoWorkerCredential for no worker, for an enabled identity with no token, and
    (`ambiguous_server`) for several identities and no server to pick by; the core's is never answered."""
    row = worker_identity_decision(worker, workspace=workspace, environ=environ, server=server,
                                   allow_core=allow_core)
    if row.get("acts_as") == "core":
        return row
    try:
        gateway_url, token = connection_credential(row, environ, vault=vault)
    except NoConnectionForRoom as e:
        raise NoWorkerCredential("no_token", str(e)) from None
    mxid = str(row.get("agent_mxid") or "").strip()
    return {"worker": worker, "acts_as": "worker", "lane": str(row["instance"]), "server": str(row["server"]),
            "agent_id": mxid if _STRICT_MXID_RE.fullmatch(mxid) else None,
            "relay": (gateway_url_of(token) or gateway_url).rstrip("/"),
            "bearer": secret_of(token) if gateway_url_of(token) else token.strip()}


def worker_identity_decision(worker: str, *, workspace: Optional[Path] = None,
                             environ: Optional[Mapping[str, str]] = None, server: Optional[str] = None,
                             allow_core: bool = False) -> dict:
    """The one decision of whose agent a worker seat acts as, reading no secret: the worker's serving identity
    row, or (only with `allow_core`, only for no row at all) `{worker, acts_as: "core", reason}`. Refused with
    NoWorkerCredential, by the reasons `worker_mcp_credential` documents."""
    if not worker or not WORKER_RE.match(worker):
        raise NoWorkerCredential("no_worker", "this session names no pool worker")
    def refuse(reason: str):
        raise NoWorkerCredential(reason, f"worker {worker}: {WORKER_NO_IDENTITY_DETAIL[reason]}; its seat gets no "
                                 "s-space MCP session")

    # An absent record is no proof that the worker has no identity, so it is refused like an unreadable one.
    try:
        rows = _read_record(record_path(workspace), missing_ok=False)["rows"]
    except FileNotFoundError:
        refuse("record_missing")
    except (SchemaError, OSError):
        refuse("record_unreadable")
    mine = [dict(r) for r in rows if r.get("worker") == worker]
    own = [r for r in mine if _serving(r)]
    server = (server or (mcp_seat_server(workspace, environ) if own else "")).strip().lower()
    if not server and len(own) > 1:
        raise NoWorkerCredential("ambiguous_server", f"worker {worker} has an agent on several servers and the "
                                 "seat's MCP descriptor names no server to pick one by")
    row = _pick_identity(worker, own, server)
    if row is None:
        if allow_core and not mine:
            return {"worker": worker, "acts_as": "core", "reason": "no_identity"}
        held = _pick_identity(worker, mine, server) if server else next(iter(mine), None)
        refuse("disabled" if held is not None else "no_identity")
    return row


def mcp_worker_credential_argv(worker: str, repo: Path, python: str = "",
                               workspace: Optional[Path] = None, server: str = "", allow_core: bool = False) -> list:
    """The argv a worker seat's MCP proxy runs for `worker_mcp_credential` (`MCP_WORKER_CREDENTIAL_ENV`
    carries it JSON-encoded): the seat's own interpreter when the launcher resolved one, else python3, and
    the workspace named outright, since the proxy runs it with a scrubbed environment; `server` pins the
    identity a seat whose proxy mints on one server uses; `allow_core` carries the pool's opt-in."""
    return [python or "python3", str(Path(repo) / "scripts" / "connections.py"), "--workspace",
            str(_workspace(workspace)), "worker-mcp-credential", "--worker", worker] + \
        (["--server", server] if server else []) + (["--allow-core"] if allow_core else [])


# ag2_sparrow.mcp_auth.SERVER_NAME and the desktop proxy's registration name; a test pins both.
WORKER_MCP_SERVER_NAME = "ag2-space"
DESKTOP_MCP_SERVER_NAME = "s-space"
# Why no file was written, as the launcher's warning says it: what the seat uses instead, if anything.
WORKER_MCP_CONFIG_REASONS = {
    "desktop_proxy": "the seat's desktop s-space proxy serves it, as before",
    "name_taken": "the seat already registers an ag2-space server, used as registered (its identity is whoever "
                  "registered it)",
    "config_unreadable": "the seat's Claude config cannot be read",
    "no_identity": "the worker has no serving identity of its own on the primary connection's server",
    "disabled": "the worker's own identity there is disabled or parked",
    "record_missing": "there is no connections record to read its identity from",
    "record_unreadable": "the connections record cannot be read",
    "ambiguous_server": "the worker has identities on several servers and no primary connection picks one",
    "no_primary": "there is no primary connection, so no server is the worker's home",
    "descriptor_missing": "the seat's MCP descriptor cannot be read",
    "descriptor_unresolved": "the seat's MCP descriptor names no single server",
    "no_endpoint": "the worker's server registers no MCP endpoint",
}


class WorkerMcpEndpointRefused(ConnectionsError):
    """The headers helper mints nothing: `reason` is one of WORKER_MCP_ENDPOINT_REASONS."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason, self.detail = reason, detail


WORKER_MCP_ENDPOINT_REASONS = ("endpoint_missing", "endpoint_not_https", "discovery_failed", "endpoint_mismatch")


def mcp_endpoint_key(url: str) -> Optional[tuple]:
    """(host, port, path) of an https MCP endpoint, for an exact comparison: the host lower-cased, the default
    port 443 made explicit, an empty path read as "/"; the path otherwise exact, a trailing slash included.
    None for anything else (another scheme, no host, a query, a fragment or credentials in it, a bad port)."""
    try:
        u = urllib.parse.urlsplit(str(url or ""))
        port = u.port or 443
    except ValueError:
        return None
    if u.scheme != "https" or not u.hostname or u.query or u.fragment or u.username or u.password:
        return None
    return u.hostname.lower(), port, u.path or "/"


def worker_mcp_config_path(worker: str, workspace: Optional[Path] = None) -> Path:
    """Where `worker_mcp_config` writes a worker seat's `--mcp-config` file."""
    return _workspace(workspace) / "state" / "worker-mcp" / f"{worker}.json"


def _seat_mcp_names(claude_config: Path) -> set:
    """Every MCP server name the seat's Claude config registers, user and local scope; ValueError when the
    file exists but cannot be read, since a server it holds could then not be ruled out."""
    try:
        data = json.loads(Path(claude_config).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return set()
    except (OSError, ValueError) as e:
        raise ValueError(str(e)) from None
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    projects = data.get("projects")
    tables = [data.get("mcpServers")] + ([p.get("mcpServers") for p in projects.values() if isinstance(p, dict)]
                                         if isinstance(projects, dict) else [])
    return {str(k) for t in tables if isinstance(t, dict) for k in t}


def worker_mcp_headers_command(worker: str, server: str, endpoint: str, repo: Path, python: str = "",
                               workspace: Optional[Path] = None) -> str:
    """The `headersHelper` line of a worker's `ag2-space` entry: `worker-mcp-headers`, run at each connect,
    carrying the entry's own `url` as `--endpoint`, so a session's helper is bound to the URL it loaded."""
    import shlex
    argv = [python or "python3", str(Path(repo) / "scripts" / "connections.py"), "--workspace",
            str(_workspace(workspace)), "worker-mcp-headers", "--worker", worker, "--server", server,
            "--endpoint", endpoint]
    return " ".join(shlex.quote(a) for a in argv)


def worker_mcp_config(worker: str, repo: Path, python: str = "", workspace: Optional[Path] = None,
                      claude_config: Optional[Path] = None, space_of=None) -> dict:
    """Write `worker`'s own `--mcp-config` file (0600): one `ag2-space` HTTP server whose headers helper mints
    from the worker's own identity at connect. No secret is in it. `{path, server, agent_id}` when written;
    `{path: "", reason}` (WORKER_MCP_CONFIG_REASONS) when not, and any earlier file is removed:
    the seat has the desktop proxy or already registers `ag2-space`, its config cannot be read, the worker
    has no serving identity on the primary's server (it then gets no server, never the core's), or that
    server registers no MCP endpoint."""
    if not worker or not WORKER_RE.match(worker):
        raise NoWorkerCredential("no_worker", "this session names no pool worker")
    out = worker_mcp_config_path(worker, workspace)

    def skip(reason: str) -> dict:
        with contextlib.suppress(FileNotFoundError):
            out.unlink()
        return {"path": "", "reason": reason}

    try:
        names = _seat_mcp_names(claude_config or claude_config_file())
    except ValueError:
        return skip("config_unreadable")
    if DESKTOP_MCP_SERVER_NAME in names:
        return skip("desktop_proxy")
    if WORKER_MCP_SERVER_NAME in names:
        return skip("name_taken")
    # Only the primary connection's server is a worker's home; the session's own environment never picks one.
    primary = primary_row(workspace)
    try:
        row = worker_identity_decision(worker, workspace=workspace, environ={},
                                       server=str(primary["server"]) if primary else None)
    except NoWorkerCredential as e:
        unread = e.reason in ("record_missing", "record_unreadable")
        return skip(e.reason if primary is not None or unread else "no_primary")
    if primary is None:
        return skip("no_primary")
    mxid = str(row.get("agent_mxid") or "").strip()
    server = server_of_mxid(mxid) or str(row["server"]).lower()
    mcp_url = str(getattr(_space(server, space_of), "mcp_url", "") or "")
    if mcp_endpoint_key(mcp_url) is None:
        return skip("no_endpoint")
    entry = {"type": "http", "url": mcp_url,
             "headersHelper": worker_mcp_headers_command(worker, server, mcp_url, repo, python, workspace)}
    _atomic_text(out, json.dumps({"mcpServers": {WORKER_MCP_SERVER_NAME: entry}}, indent=2) + "\n")
    return {"path": str(out), "server": server, "agent_id": mxid if _STRICT_MXID_RE.fullmatch(mxid) else None}


def _mcp_auth():
    """ag2_sparrow.mcp_auth from this checkout's package, for its discovery and mint."""
    pkg = str(Path(__file__).resolve().parent.parent / "packages" / "ag2-sparrow")  # lint-workspace-resolution: allow-repo-root — locates the CODE package
    if pkg not in sys.path:
        sys.path.append(pkg)
    from ag2_sparrow import mcp_auth
    return mcp_auth


def worker_mcp_headers(worker: str, server: str, endpoint: str = "", *, workspace: Optional[Path] = None,
                       environ: Optional[Mapping[str, str]] = None, vault=None, mcp_auth=None) -> dict:
    """`{"Authorization": "Bearer <short-lived MCP token>"}` minted as `worker`'s own agent on `server`: its
    vault token goes to its relay's discovery and mint, in memory only. NoWorkerCredential when the worker
    does not act as its own agent there; the core's credential is never used. The environment is no token
    source here unless `environ` is given: a variable named after the worker's token ref is never read.
    The token is minted only for `endpoint`, the URL the calling session's entry was written with and that its
    helper command carries (`mcp_endpoint_key`, exact), never a file read now: WorkerMcpEndpointRefused, with
    nothing minted, when it is missing, either endpoint is not https, discovery fails, or discovery names
    another endpoint (the worker must then be relaunched, which writes a new entry)."""
    def refuse(reason: str, detail: str):
        raise WorkerMcpEndpointRefused(reason, f"worker {worker}: {detail}; no token minted")

    if not endpoint:
        refuse("endpoint_missing", "the helper was given no --endpoint to bind to")
    if mcp_endpoint_key(endpoint) is None:
        refuse("endpoint_not_https", "its --endpoint is not plain https")
    cred = worker_mcp_credential(worker, workspace=workspace, environ={} if environ is None else environ,
                                 vault=vault, server=server)
    if cred.get("acts_as") != "worker":
        raise NoWorkerCredential("no_token", f"worker {worker} has no serving identity of its own on {server}"
                                 f" ({cred.get('reason')})")
    auth = mcp_auth or _mcp_auth()
    try:
        mint_url, discovered = auth.discover(cred["relay"], cred["bearer"])
    except Exception as e:  # noqa: BLE001 - only the mint module's own errors are redacted, so only they are quoted
        refuse("discovery_failed", str(e) if type(e).__name__ == "McpAuthError" else type(e).__name__)
    if mcp_endpoint_key(discovered) is None:
        refuse("endpoint_not_https", "discovery named an endpoint that is not plain https")
    if mcp_endpoint_key(discovered) != mcp_endpoint_key(endpoint):
        refuse("endpoint_mismatch", "discovery names another MCP endpoint than the one this session loaded; "
               "relaunch the worker")
    return {"Authorization": f"Bearer {auth.mint(mint_url, cred['bearer'])}"}


def worker_lane_named(name: str, workspace: Optional[Path] = None) -> bool:
    """Whether `name` is a pool worker's own lane, by its instance or its channel dir. Such a lane
    has no channel env file: its token lives in the vault alone (`connection_credential` reads it)."""
    try:
        rows = _read(record_path(workspace))
    except (SchemaError, OSError):
        return False
    return any(r.get("worker") and name in (r["instance"], lane_channel_dir(str(r["instance"]))) for r in rows)


def task_lane(task_id: str) -> str:
    """The named lane that queued `task_id` (`task-<instance>~<broker id>`); "" for any other id."""
    first = str(task_id or "").partition("~~")[0]  # a later run is `<local id>~~<n>`
    inst, sep, _ = first[len("task-"):].partition("~")
    return inst if first.startswith("task-") and sep and INSTANCE_RE.match(inst) else ""


def task_agent_mxid(task_id: str, workspace: Optional[Path] = None) -> str:
    """The agent a task is answered as: the one the lane that queued it runs as (`task_lane`, by
    slug or launch-key alias). "" for a task no named lane queued, or when the record names none."""
    instance = task_lane(task_id)
    if not instance:
        return ""
    try:
        rows = _read(record_path(workspace))
    except (SchemaError, OSError):
        return ""
    row = next((r for r in rows if instance in [r["instance"]] + alias_instances(r)), None)
    mxid = str((row or {}).get("agent_mxid") or "").strip()
    return mxid if _STRICT_MXID_RE.fullmatch(mxid) else ""


class LaneIdentityUnknown(ConnectionsError):
    """A lane cannot tell whether it runs as a pool worker's own agent: it must not start."""


def lane_worker_at_start(instance: str, environ: Optional[Mapping[str, str]] = None,
                         workspace: Optional[Path] = None) -> "tuple[str, Optional[str]]":
    """(the worker lane `instance` runs as, or "" for a core lane; a problem to log, or None). The
    launcher's `LANE_WORKER_ENV` and the row must agree; the env alone decides on an unreadable
    record, and with neither the lane is refused (`LaneIdentityUnknown`), never started as core."""
    environ = os.environ if environ is None else environ
    said = environ.get(LANE_WORKER_ENV)
    try:
        rows = _read(record_path(workspace))
    except (SchemaError, OSError) as e:
        if said:
            return said, f"its connection record is unreadable ({type(e).__name__}); running as the launch named"
        if said is None:
            raise LaneIdentityUnknown(f"connection record unreadable ({type(e).__name__}) and the launch names "
                                      "no worker: this lane may be a worker's own and must not run as the core's")
        return "", None
    row = next((r for r in rows if instance in [r["instance"]] + alias_instances(r)), None)
    if row is None:
        return said or "", ("its connection row is missing from the record; running as the launch named"
                            if said else None)
    recorded = str(row.get("worker") or "")
    if said is not None and said != recorded:
        raise LaneIdentityUnknown(f"the launch names worker {said or '<core>'} but the row names "
                                  f"{recorded or '<core>'}")
    problem = _worker_owner_problem(row, rows) if recorded else None
    if problem:
        raise LaneIdentityUnknown(problem)
    return recorded, None


def _worker_owner_problem(row: dict, rows: list) -> Optional[str]:
    """Why the worker row `row` must not be served as its worker's agent: one no core row's owner holds."""
    owners = {r.get("owner_mxid") for r in _core_rows(rows) if r.get("owner_mxid")}
    if not row.get("owner_mxid") or row.get("owner_mxid") not in owners:
        return f"worker {row.get('worker')}'s agent is held by {row.get('owner_mxid') or 'no owner'}, not the core's owner"
    return None


def worker_serving_agent(agent_mxid: str, workspace: Optional[Path] = None) -> "tuple[str, str, Optional[str]]":
    """(worker, its row's instance, None) when the record names `agent_mxid` exactly as one pool worker's own
    agent; ("", "", None) when no worker row names it; ("", "", why) when one does but must not be served
    (two rows, an owner no core row has, disabled or parked). Raises on an unreadable record."""
    rows = _read(record_path(workspace))
    named = [r for r in rows if r.get("worker") and r.get("agent_mxid") == agent_mxid]
    if not named:
        return "", "", None
    if len(named) > 1:
        return "", "", f"{len(named)} worker rows name agent {agent_mxid}"
    row = named[0]
    problem = _worker_owner_problem(row, rows)
    if not problem and (row.get("disabled") or row.get("parked")):
        problem = f"worker {row['worker']}'s row is {'disabled' if row.get('disabled') else 'parked'}"
    if not problem and not row.get("instance"):
        problem = f"worker {row['worker']}'s row names no lane instance"
    return ("", "", problem) if problem else (str(row["worker"]), str(row["instance"]), None)


def lane_worker(instance: str, workspace: Optional[Path] = None) -> str:
    """The pool worker whose own identity the lane `instance` runs as; "" for a core lane, or when unreadable."""
    if not instance:
        return ""
    try:
        rows = _read(record_path(workspace))
    except (SchemaError, OSError):
        return ""
    row = next((r for r in rows if instance in [r["instance"]] + alias_instances(r)), None)
    return str((row or {}).get("worker") or "")


def add_worker_identity(worker: str, token: str, *, expected_server: str, source: str = "paste",
                        **add_kw) -> "tuple[dict, bool]":
    """Save `token` as `worker`'s own identity (`add_connection` with `worker`); `source` says how the
    token arrived ("paste" or "agent_link"). Starts nothing: the caller starts the lane (`start_added`)."""
    if source not in WORKER_TOKEN_SOURCES:
        raise ConnectionsError(f"source must be one of {', '.join(WORKER_TOKEN_SOURCES)}")
    return add_connection(token, added_by=WORKER_TOKEN_SOURCES[source], expected_server=expected_server,
                          worker=worker, **add_kw)


def remove_worker_identity(worker: str, *, server: Optional[str] = None, workspace: Optional[Path] = None,
                           vault=None, kill=None) -> Optional[dict]:
    """Take `worker`'s identity on `server` (with none named, its only one) down for good: stop its lane,
    drop its row, its vault secret and its launch record (`remove_connection`). None when it has none
    there. The agent itself stays on its server until the owner deletes it, or a re-issued token voids it."""
    row = worker_identity(worker, workspace, server=server)
    if row is None:
        return None
    return remove_connection(str(row["instance"]), workspace=workspace, vault=vault, kill=kill)


class PartialWorkerRetire(ConnectionsError):
    """`retire_worker_identity` removed some of a worker's identities and failed on another: `removed`
    lists the rows taken down, `cause` the failure; the rest stand and a retry takes them."""

    def __init__(self, removed: list, cause: Exception):
        names = ", ".join(str(r["instance"]) for r in removed) or "none"
        super().__init__(f"removed {names} before failing: {type(cause).__name__}: {cause}")
        self.removed, self.cause = removed, cause


def retire_worker_identity(worker: str, *, workspace: Optional[Path] = None, vault=None, kill=None) -> list:
    """Take every identity `worker` holds down (`remove_connection` each, one per server): what a retired
    worker leaves. [] when it has none; PartialWorkerRetire, naming what went, when one fails after another."""
    removed: list = []
    for r in worker_identities(worker, workspace):
        try:
            removed.append(remove_connection(str(r["instance"]), workspace=workspace, vault=vault, kill=kill))
        except ConnectionsError as e:
            if not removed:
                raise
            raise PartialWorkerRetire(removed, e) from e
    return removed


def disconnect(instance: str, *, workspace: Optional[Path] = None, kill=None) -> dict:
    """Stop the bridge, then mark the row disabled; the row, its vault key and its launch record
    stay, so `reconnect` resumes it without a new token. The primary is refused while it is
    primary (`PrimaryCannotDisconnect`), the legacy unsuffixed row always (`LegacyRowUnmanaged`),
    and a bridge that keeps its lock past the stop deadline leaves the row enabled
    (`BridgeStillRunning`): `disabled` is only ever written over a stopped bridge. Disconnecting
    a disabled row is a no-op."""
    with _transaction(workspace) as rec:
        row = _find(rec["rows"], instance)
        if not instance:
            raise LegacyRowUnmanaged("disconnect")
        if row["primary"]:
            raise PrimaryCannotDisconnect(instance)
        stopped = _stop_row(row, workspace, kill)
        row["disabled"] = True
    drop_mcp_lane(instance, workspace)
    out = dict(row)
    out["stopped_pid"] = stopped
    return out


def _enable(instance: str, workspace: Optional[Path]) -> None:
    with _transaction(workspace) as rec:
        row = _find(rec["rows"], instance)
        row["disabled"] = False
        row.pop("parked", None)


def env_token_vars(environ: Mapping[str, str]) -> list:
    """(instance, var) for every `AG2_REMOTE_TOKEN_<INST>` with a non-empty value, instance lowercased."""
    out = []
    for var in sorted(environ):
        m = _ENV_VAR_RE.match(var)
        if m and environ[var].strip():
            out.append((m.group(1).lower(), var))
    return out


def legacy_relay_token(token: str, url: str) -> str:
    """The legacy row's `url|secret`: a combined `token` as it is, a bare secret joined to `url` (the
    gateway the bridge pairs it with); '' when either is missing or `url` is no gateway URL."""
    token = (token or "").strip()
    if gateway_url_of(token):
        return token
    url = (url or "").strip()
    if not token or not url:
        return ""
    import channel_token  # noqa: F401 - puts the shared credential contract on the path
    from gateway_credential_sources import contract, gateway_url_problem
    if gateway_url_problem(url):
        return ""
    creds = contract.normalize_credentials(token, explicit_url=url)
    joined = f"{creds.base_url}|{creds.token}"
    return joined if gateway_url_of(joined) else ""


def _env_gateway_url(environ: Mapping[str, str]) -> str:
    """REMOTE_TASK_URL (legacy AG2_REMOTE_URL) as the bridge reads it from its environment; '' when unset."""
    import channel_token  # noqa: F401 - puts the shared credential contract on the path
    from gateway_credential_sources import URL_KEYS, first_env
    return first_env(environ, URL_KEYS)[0]


def primary_token_from_channel_file(environ: Mapping[str, str]) -> str:
    """The relay token (`url|secret`) the AG2 Space channel env file holds under either relay
    spelling, read through the resolver `scripts/channel-env.sh` uses; a bare secret is joined to
    the gateway URL the bridge would pair it with (the environment's, else that file's). '' when
    the environment names a token itself, when no file resolves, or when the file holds none."""
    try:
        from channel_credentials import channel_credentials
        from channel_token import RELAY_TOKEN_VARS
        from gateway_credential_sources import URL_KEYS
        if any(environ.get(v) for v in RELAY_TOKEN_VARS):
            return ""
        # Token and URL in one read, so both come from the same file; only a token in the env gates it.
        found = channel_credentials(RELAY_TOKEN_VARS + URL_KEYS, {})
        token = next((found[var].strip() for var in RELAY_TOKEN_VARS if found.get(var)), "")
        file_url = next((found[var].strip() for var in URL_KEYS if found.get(var)), "")
        return legacy_relay_token(token, _env_gateway_url(environ) or file_url)
    except Exception:  # noqa: BLE001 - no channel home or an unreadable file is simply no token
        return ""


def import_from_env(environ: Optional[Mapping[str, str]] = None, *,
                    workspace: Optional[Path] = None, vault=None, resolver=None) -> list:
    """Create a row once for REMOTE_TASK_TOKEN and each AG2_REMOTE_TOKEN_<INST>; existing rows stay.

    The REMOTE_TASK_TOKEN row comes from the environment, else from the channel env file the
    connect flow writes (`primary_token_from_channel_file`): a desktop install signs in after
    the engine started, so the token reaches the file but never this process's environment.
    A bare REMOTE_TASK_TOKEN counts beside a REMOTE_TASK_URL, joined as `legacy_relay_token`.
    Env rows are unverified: the resolver's server when it knows the host, else the host. The
    REMOTE_TASK_TOKEN row (the legacy unsuffixed bridge) becomes primary when the install has none.
    A named env row becomes primary only when it is then the record's sole row, with no primary,
    no unsuffixed row or candidate and no legacy bridge configured in the environment (a host
    signed in only on a secondary homeserver); among
    several none is picked, so no secondary inherits the proactive room by chance. That row
    carries `relaunch_needed` when its bridge already runs, since it settled the proactive room
    at launch. A name whose row was removed is skipped until the variable is unset. The secret
    is copied into the vault under the row's token_ref unless the vault already holds one.
    Returns the rows created.
    """
    environ = os.environ if environ is None else environ
    candidates = []
    env_token = environ.get(PRIMARY_TOKEN_REF, "").strip()
    primary_token = (legacy_relay_token(env_token, _env_gateway_url(environ)) if env_token
                     else primary_token_from_channel_file(environ))
    if gateway_url_of(primary_token):
        candidates.append(("", PRIMARY_TOKEN_REF, primary_token))
    for inst, var in env_token_vars(environ):
        if gateway_url_of(environ[var]):
            candidates.append((inst, var, environ[var].strip()))
    if not candidates:
        return []
    vault = _vault(vault)
    created = []
    with _transaction(workspace) as rec:
        rows = rec["rows"]
        for inst, ref, token in candidates:
            if ref in rec[REMOVED_KEY]:
                continue
            host = server_of_token(token)
            resolved = resolve_server(host, resolver)
            seen = {"server": resolved or host, "gateway_host": host}
            if any(r["instance"] == inst or r["token_ref"] == ref for r in rows):
                continue
            same = _same_connection(rows, seen)
            if same is not None:
                if inst and ref not in same.get("launch_keys", []):
                    same["launch_keys"] = sorted(set(same.get("launch_keys", [])) | {ref})
                continue
            if not _vault_get(vault, ref):
                _vault_store(vault, ref, token)
            row = _row(server=seen["server"], instance=inst, gateway_url=gateway_url_of(token), token_ref=ref,
                       primary=(inst == "" and not any(r["primary"] for r in rows)), added_by="env",
                       verified=False, server_source="resolver" if resolved else "gateway")
            rows.append(row)
            created.append(row)
        sole = _sole_named_primary(rows, candidates, environ)
        relaunch = {}
        if sole is not None and any(r is sole for r in created):
            sole["primary"] = True
            pid = _bridge_pid_or_none(sole["instance"], workspace)
            relaunch[sole["instance"]] = pid != 0
            if pid != 0:
                rec.setdefault(RELAUNCH_KEY, {})[sole["instance"]] = LEASE_UNPROVEN if pid is None else pid
    out = [dict(r) for r in created]
    for r in out:
        if r["instance"] in relaunch:
            r["relaunch_needed"] = relaunch[r["instance"]]
    return out


# A token source configures the legacy bridge; a relay URL does so only beside AGENT_ID (the desktop's rule).
LEGACY_TOKEN_ENV = ("REMOTE_TASK_TOKEN", "AG2_REMOTE_TOKEN", "REMOTE_TASK_TOKEN_FILE")
LEGACY_URL_ENV = ("REMOTE_TASK_URL", "AG2_REMOTE_URL")


def legacy_bridge_configured(environ: Mapping[str, str]) -> bool:
    """Whether the environment configures the legacy unsuffixed bridge: a token source, or a relay
    URL with AGENT_ID. A URL left alone by an earlier sign-in configures nothing."""
    has = lambda v: bool((environ.get(v) or "").strip())  # noqa: E731
    return any(has(v) for v in LEGACY_TOKEN_ENV) or (has("AGENT_ID") and any(has(v) for v in LEGACY_URL_ENV))


def _sole_named_primary(rows: list, candidates: list, environ: Mapping[str, str]) -> Optional[dict]:
    """The one named row that may take the primary: no primary, no unsuffixed row or candidate,
    no legacy bridge configured in the environment, and it is the only row, enabled and not parked."""
    if len(rows) != 1 or any(r["primary"] or not r["instance"] for r in rows):
        return None
    if any(not inst for inst, _ref, _tok in candidates):
        return None
    if legacy_bridge_configured(environ):
        return None
    row = rows[0]
    return None if row.get("disabled") or row.get("parked") else row


def _bridge_pid_or_none(instance: str, workspace: Optional[Path]) -> Optional[int]:
    """`instance`'s bridge pid, 0 when none runs; None when its lease proves nothing."""
    try:
        return bridge_pid(instance, workspace)
    except BridgeLeaseIndeterminate:
        return None


def relaunch_needed(row: Mapping[str, object], record: Mapping[str, object],
                    workspace: Optional[Path] = None) -> bool:
    """Whether the primary `row`'s bridge is still the one that ran when an import made it primary,
    so it has no proactive room. A restart replaces the pid, which ends it; a lease that proved no
    holder then counts until a current lease proves one. Read only."""
    inst = str(row.get("instance") or "")
    pid = (record.get(RELAUNCH_KEY) or {}).get(inst)
    if not (pid and row.get("primary")):
        return False
    current = _bridge_pid_or_none(inst, workspace)
    return current == pid or (pid == LEASE_UNPROVEN and current is None)


def notes(workspace: Optional[Path] = None) -> "list[tuple[str, str]]":
    """(level, text) lines on the record that the rows alone do not say: no primary, a primary
    whose bridge needs a restart, a legacy row that is not primary. Read only; [] when unreadable."""
    try:
        rec = _read_record(record_path(workspace))
    except (SchemaError, OSError):
        return []
    rows = rec["rows"]
    out = []
    primary = next((r for r in rows if r["primary"]), None)
    if rows and primary is None:
        out.append(("warn", "no primary connection — choose one in Settings → Connections"))
    if primary is not None and relaunch_needed(primary, rec, workspace):
        out.append(("warn", f"{primary['instance']} became primary while its bridge ran: it has no proactive "
                            "room until that bridge restarts (reconnect it)"))
    legacy = next((r for r in rows if not r["instance"]), None)
    if legacy is not None and primary is not None and legacy is not primary:
        out.append(("info", f"the legacy (unsuffixed) connection to {legacy['server']} is not primary; "
                            f"proactive messages go to {primary['instance']}. Moving them back is `promote ''`"))
    return out


# ── status ───────────────────────────────────────────────────────────────────

def _read_json(path: Path) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def sidecar_name(instance: str) -> str:
    """The status file a bridge running as `instance` writes under `state/`."""
    return f"gateway-status{'.' + instance if instance else ''}.json"


def primary_sidecar_name(state_dir: Path) -> str:
    """The primary row's sidecar name, read from the record under `state_dir`; the unsuffixed
    name when no row is primary or the record is unreadable."""
    try:
        rows = _read(Path(state_dir) / STATE_NAME)
    except (SchemaError, OSError):
        rows = []
    return sidecar_name(next((r["instance"] for r in rows if r["primary"]), ""))


def _sidecar(instance: str, workspace: Optional[Path]) -> dict:
    from workspace_default import status_read_path
    return _read_json(status_read_path(sidecar_name(instance), _workspace(workspace)))


def derive_state(sidecar: Mapping[str, object], launch: Mapping[str, object],
                 disabled: bool = False, parked: bool = False,
                 writer_alive: bool = True) -> "tuple[str, Optional[str]]":
    """(state, reason) from the bridge's sidecar and the last launch record; a disabled row is
    `parked` with reason `disabled`, a parked row with reason `parked`, whatever a
    stale sidecar still says."""
    if disabled:
        return "parked", "disabled"
    if parked:
        return "parked", "parked"
    if launch and launch.get("ok") is False:
        return "failed", str(launch.get("reason") or "launch_failed")
    if not sidecar:
        return "pending", None
    if isinstance(sidecar.get("reenroll"), dict) and sidecar["reenroll"].get("pending"):
        return "failed", "auth_rejected"
    if sidecar.get("connected"):
        return "connected", None
    error = str(sidecar.get("error") or "")
    if re.search(r"\b(401|403)\b|auth", error, re.IGNORECASE):
        return "failed", "auth_rejected"
    # A live bridge that has never completed a poll is still starting, not disconnected.
    if writer_alive and sidecar.get("last_ok_ts") is None:
        return "pending", None
    return "disconnected", None


def _writer_gone(sidecar: Mapping[str, object]) -> Optional[bool]:
    """True for exit or PID reuse. None when Windows cannot observe the writer."""
    pid = sidecar.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None if os.name == "nt" else False
    alive = True
    if os.name == "nt":
        from outbox import pid_alive
        alive = pid_alive(pid)
        if alive is False:
            return True
    else:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            return False
    started = sidecar.get("proc_start")
    if not isinstance(started, str) or not started:
        return None if alive is None else False
    now = workspace_lock.proc_start(pid)
    if now is not None and not workspace_lock.same_start(started, now):
        return True
    return None if os.name == "nt" and (alive is None or now is None) else False


def _reported_connection(sidecar: Mapping[str, object], gone: Optional[bool]) -> Optional[bool]:
    """An unobservable writer needs a recent successful poll to confirm a positive flag."""
    if "connected" not in sidecar:
        return None
    if gone or not sidecar["connected"]:
        return False
    if gone is None:
        from gateway_serving import FUTURE_SKEW_S, safe_num
        polled = safe_num(sidecar.get("last_ok_ts"), nonneg=True)
        if sidecar["connected"] is not True or polled is None:
            return None
        if not -FUTURE_SKEW_S <= time.time() - polled <= GATEWAY_POLL_MAX_AGE_S:
            return None
    return True


def _failure_is_past(launch: Mapping[str, object], sidecar: Mapping[str, object], holders: list) -> bool:
    """Whether a failed launch record is contradicted by a bridge it does not account for: one that
    holds the lane under a pid the record does not give, or, with no holder, one whose last good poll
    is later than the record. A record that is not contradicted is used; that is not proof it is current."""
    if launch.get("ok") is not False:
        return False
    if any(holders):
        return launch.get("pid") not in [pid for pid in holders if pid]
    polled, written = sidecar.get("last_ok_ts"), launch.get("ts")
    return all(isinstance(t, (int, float)) and not isinstance(t, bool) for t in (polled, written)) and polled > written


def status_for(row: Mapping[str, object], workspace: Optional[Path] = None) -> dict:
    """The row plus `status` (connected, last_ok_ts from gateway-status), the derived `state`,
    `running` (a bridge proven to hold the lease; None when the lease proves nothing), `legacy` (the
    environment's unsuffixed row, `legacy` on the HTTP path) and every optional field spelled out
    (`disabled` and `parked` false, identity fields None when unknown)."""
    inst = str(row.get("instance") or "")
    sidecar = _sidecar(inst, workspace)
    gone = bool(sidecar) and _writer_gone(sidecar)
    if sidecar.get("connected") and gone:
        sidecar = {**sidecar, "connected": False}  # a bridge that died says nothing about now
    launch = _read_json(launch_record_path(inst, workspace))
    if _failure_is_past(launch, sidecar, [_proven_holder(n, workspace) for n in [inst] + alias_instances(row)]
                        if launch.get("ok") is False else []):
        launch = {}
    out = dict(row)
    out["disabled"] = bool(row.get("disabled"))
    out["parked"] = bool(row.get("parked"))
    out["legacy"] = not inst
    for key in IDENTITY_FIELDS:
        out.setdefault(key, None)
    state, reason = derive_state(sidecar, launch, out["disabled"], out["parked"],
                                 writer_alive=gone is not True)
    connected = _reported_connection(sidecar, gone)
    if state == "connected" and connected is None:
        state = "pending"
    out["status"] = {"connected": connected, "last_ok_ts": sidecar.get("last_ok_ts")}
    out["state"] = state
    out["reason"] = reason
    out["launched_at"] = launch.get("ts")
    try:
        record = _read_record(record_path(workspace))
    except (SchemaError, OSError):
        record = {}
    out["relaunch_needed"] = relaunch_needed(row, record, workspace)
    try:
        out["running"] = any(bridge_pid(name, workspace) for name in [inst] + alias_instances(row))
    except BridgeLeaseIndeterminate:
        out["running"] = None
    return out


# ── launching ────────────────────────────────────────────────────────────────

def alias_instances(row: Mapping[str, object]) -> list:
    """The instances a host's launcher runs this row's `launch_keys` as (each key's own suffix):
    other names one connection's bridge may already hold a lease under."""
    return [str(k)[len(INSTANCE_TOKEN_PREFIX):].lower() for k in row.get("launch_keys") or []]


def _row_named(instance: str, workspace: Optional[Path]) -> Optional[dict]:
    try:
        return next((r for r in _read(record_path(workspace)) if r["instance"] == instance), None)
    except (SchemaError, OSError):
        return None


def _stop_row(row: Mapping[str, object], workspace: Optional[Path], kill) -> int:
    """Stop the row's bridge and any held under one of its alias names; the first pid stopped."""
    stopped = 0
    for inst in [str(row["instance"])] + alias_instances(row):
        pid = stop_bridge(inst, workspace=workspace, kill=kill)
        stopped = stopped or pid
    return stopped


def launch_plan(environ: Optional[Mapping[str, str]] = None, *,
                workspace: Optional[Path] = None) -> list:
    """One entry per bridge the plan launches: every enabled row with an instance (the legacy
    unsuffixed bridge is the primary launch path's; a disabled or parked row stays down), then any
    AG2_REMOTE_TOKEN_<INST> still without a row (an import the vault refused) unless its row
    was removed. An unreadable record raises, so a caller never mistakes it for an empty plan."""
    environ = os.environ if environ is None else environ
    record = _read_record(record_path(workspace))
    rows = record["rows"]
    plan = []
    seen_inst = {r["instance"] for r in rows}
    seen_ref = {r["token_ref"] for r in rows} | set(record[REMOVED_KEY]) | {k for r in rows for k in r.get("launch_keys") or []}
    for r in rows:
        if not r["instance"] or r.get("disabled") or r.get("parked"):
            continue
        plan.append({"instance": r["instance"], "token_ref": r["token_ref"],
                     "channel_dir": channel_dir_for(r["instance"], environ), "primary": r["primary"],
                     "agent_mxid": r.get("agent_mxid") or "",
                     **({"worker": r["worker"]} if r.get("worker") else {}),
                     **({"not_before": r["not_before"]} if r.get("not_before") is not None else {})})
    for inst, var in env_token_vars(environ):
        if inst in seen_inst or var in seen_ref:
            continue
        plan.append({"instance": inst, "token_ref": var,
                     "channel_dir": channel_dir_for(inst, environ), "primary": False, "agent_mxid": ""})
    return plan


def plan_entry(instance: str, environ: Optional[Mapping[str, str]] = None, *,
               workspace: Optional[Path] = None, env_only: bool = False) -> dict:
    """The plan entry for `instance`; with `env_only`, built from AG2_REMOTE_TOKEN_<INST> alone
    (the fallback when the record cannot be read), never primary. A readable record still
    refuses a row it marks disabled or parked, in either mode."""
    environ = os.environ if environ is None else environ
    if env_only:
        try:
            rows = _read(record_path(workspace))
        except (SchemaError, OSError):
            rows = []
        var = next((v for inst, v in env_token_vars(environ) if inst == instance), "")
        for r in rows:
            if r["instance"] == instance or (var and r["token_ref"] == var):
                _refuse_down(r)
        if not var:
            raise UnknownConnection(f"no AG2_REMOTE_TOKEN variable names {instance!r}")
        return {"instance": instance, "token_ref": var, "channel_dir": channel_dir_for(instance, environ),
                "primary": False, "agent_mxid": ""}
    for entry in launch_plan(environ, workspace=workspace):
        if entry["instance"] == instance:
            return entry
    # The record as read, never list_connections: launch calls this under the record lock.
    for r in _read(record_path(workspace)):
        if r["instance"] == instance:
            _refuse_down(r)
    raise UnknownConnection(f"no connection {instance!r} to launch")


def _refuse_down(row: Mapping[str, object]) -> None:
    if row.get("disabled"):
        raise ConnectionsError(f"connection {row['instance']!r} is disconnected; reconnect it to launch")
    if row.get("parked"):
        raise ConnectionsError(f"connection {row['instance']!r} is parked; unpark or promote it to launch")


def _token_file(entry: Mapping[str, str], environ: Mapping[str, str]) -> str:
    override = environ.get("REMOTE_TASK_TOKEN_FILE_" + _inst_var(entry["instance"]), "")
    if override:
        return override if os.path.isfile(override) else ""
    try:
        from util_paths import claude_home_path
        path = claude_home_path("channels", entry["channel_dir"], ".env")
    except Exception:  # noqa: BLE001 - no channel home means no durable token file
        return ""
    return str(path) if path.is_file() else ""


def lane_token_file(entry: Mapping[str, str], environ: Optional[Mapping[str, str]] = None) -> str:
    """The file a plan entry's bridge re-reads its token from (REMOTE_TASK_TOKEN_FILE); "" when none."""
    return _token_file(entry, os.environ if environ is None else environ)


def launch_env(entry: Mapping[str, object], environ: Optional[Mapping[str, str]] = None, *,
               vault=None) -> dict:
    """The bridge's environment for one plan entry: the token from the env var of its token_ref,
    else the vault; no gateway URL beside the token; the proactive room only for the primary.
    A named entry runs as its row's own agent (`NoIdentity` when the row has none), never one the
    environment inherited, and without the legacy device env file. Nothing of the calling session
    (`SESSION_ENV`) is passed on, so a start from a worker's shell runs as the lane keeper's would."""
    environ = os.environ if environ is None else environ
    ref = str(entry["token_ref"])
    token = (environ.get(ref) or "").strip() or _vault_get(_vault(vault), ref)
    if not token:
        raise NoToken(f"no token under {ref}")
    env = {k: v for k, v in environ.items() if k not in SESSION_ENV}
    if entry["instance"]:
        mxid = str(entry.get("agent_mxid") or "").strip()
        if not server_of_mxid(mxid):
            raise NoIdentity(f"connection {entry['instance']!r} has no recorded agent and its gateway named "
                             "none; reconnect it once the gateway answers")
        env = _agent_identity().launch_environ(env, mxid)
        env.pop(DEVICE_ENV_VAR, None)
    env.update({
        "REMOTE_TASK_TOKEN": token,
        "REMOTE_TASK_URL": "",
        "REMOTE_TASK_TOKEN_FILE": _token_file(entry, environ),
        **lane_identity_env(entry, environ),
    })
    return env


def lane_identity_env(entry: Mapping[str, object], environ: Optional[Mapping[str, str]] = None) -> dict:
    """What a plan entry's bridge runs as, short of its token: the same for its lane and for a declared
    bridge serving that lane's worker (`worker_lane.bridge_overlay`)."""
    environ = os.environ if environ is None else environ
    return {
        "SUTANDO_SUPERVISED": "1",
        "GATEWAY_INSTANCE": str(entry["instance"]),
        "REMOTE_TASK_CHANNEL_DIR": str(entry["channel_dir"]),
        "REMOTE_PROACTIVE_ROOM": environ.get("REMOTE_PROACTIVE_ROOM", "") if entry.get("primary") else "",
        NOT_BEFORE_ENV: str(entry["not_before"]) if isinstance(entry.get("not_before"), int) else "",
        LANE_WORKER_ENV: str(entry.get("worker") or ""),
    }


# The bridge's intake reads its row's `not_before` here; empty when the row has none.
NOT_BEFORE_ENV = "SUTANDO_INTAKE_NOT_BEFORE"
# What a core's or pool worker's session carries about itself: a bridge started from inside one is
# the host's, so none of it is passed on (the lane keeper's launches never had it).
SESSION_ENV = frozenset((
    "SUTANDO_INSTANCE_ID", "SUTANDO_WORKER_ID", "SUTANDO_WORKER_RUNTIME", "SUTANDO_WORKER_SEAT",
    "SUTANDO_CORE_ID", "SUTANDO_CORE_POOL_SIZE", "SUTANDO_CORE_SESSION", "SUTANDO_CORE_RUNTIME",
    "SUTANDO_TMUX_SOCKET", "SUTANDO_TMUX_SESSION", "SUTANDO_TASKS_DIR", "SUTANDO_RESULTS_DIR",
    "SUTANDO_WORKSPACE_DIR", "SUTANDO_INBOX_KIND", "SUTANDO_INBOX_RESOLVER", "SUTANDO_INBOX_RESOLVER_TIMEOUT",
    "SUTANDO_CLAUDE_WORKING_DIR", "SUTANDO_CODEX_WORKING_DIR", "SUTANDO_WORKER_BOOTSTRAP",
    "SUTANDO_POOL_DELIVERY_SCRIPT", "SUTANDO_WORKER_PLUGIN_DIRS", "SUTANDO_WORKER_MODEL",
    "SUTANDO_WATCHER_CMD", "SUTANDO_WATCHER_BEAT",
    "SUTANDO_TASK_WATCH_MOD", "SUTANDO_TASK_WATCH_MOD_WORKER", "SUTANDO_TASK_EVENT_HANDLER",
    "SUTANDO_CLAUDE_SESSION_ID", "SUTANDO_CLAUDE_RESUME", "AG2_MCP_WORKER_CREDENTIAL",
))
# The worker a lane runs as (a row's `worker`), empty for a core lane: the lane's start check.
LANE_WORKER_ENV = "SUTANDO_LANE_WORKER"


def backlog_reason(task: Mapping[str, object], not_before: object) -> Optional[str]:
    """Why a task stamped before its connection's `not_before` is settled unqueued; None to deliver
    it (no bound, or a timestamp that is missing or unreadable)."""
    try:
        bound = int(str(not_before).strip())
    except ValueError:
        return None
    stamp = str(task.get("timestamp") or "").strip()
    try:
        at = datetime.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        return None
    if at.timestamp() >= bound:
        return None
    return f"backlog: stamped {stamp}, before this connection was added"


def _verified_agent(token: str, fetch=None, getaddrinfo=None) -> str:
    """The agent a verified preview of `token` names; '' when it names none or cannot be read."""
    if not token:
        return ""
    try:
        seen = preview_connection(token, fetch=fetch, getaddrinfo=getaddrinfo)
    except ConnectionsError:
        return ""
    mxid = seen.get("agent_mxid") if seen.get("verified") else None
    return mxid if isinstance(mxid, str) else ""


def _learn_row_identity(row: Mapping[str, object], token_of: Callable, workspace: Optional[Path], *,
                        fetch=None, getaddrinfo=None, whoami=None) -> Optional[bool]:
    """Learn onto one enabled row that names no agent the identity its token (`token_of(row)`)
    answers to; True when it learned one, False when it asked and did not, None when the row needs
    no asking. The record is written only for a verified preview."""
    if row.get("agent_mxid") or row.get("disabled") or row.get("parked"):
        return None
    try:
        token = token_of(row)
        if not token:
            return False
        seen = preview_connection(token, fetch=fetch, getaddrinfo=getaddrinfo, whoami=whoami)
        if not seen.get("verified"):
            return False
        return bool(learn_identity(str(row["instance"]), seen, workspace=workspace).get("agent_mxid"))
    except ConnectionsError:
        return False


def _learn_missing_identity(instance: str, environ: Mapping[str, str], workspace: Optional[Path], vault,
                            fetch=None, getaddrinfo=None) -> None:
    """Learn onto a launchable named row that has no agent the identity the token its bridge runs on
    answers to; launch_env refuses the row that is still without one."""
    row = _row_named(instance, workspace)
    if not instance or row is None:
        return

    def token_of(r):
        ref = str(r["token_ref"])
        return row_token(r, (environ.get(ref) or "").strip() or _vault_get(_vault(vault), ref))
    _learn_row_identity(row, token_of, workspace, fetch=fetch, getaddrinfo=getaddrinfo)


IDENTITY_LEARN_INTERVAL_S = 60.0
IDENTITY_LEARN_MAX_BACKOFF_S = 3600.0


def learn_missing_identities(workspace: Optional[Path] = None, *, environ: Optional[Mapping[str, str]] = None,
                             vault=None, fetch=None, getaddrinfo=None, whoami=None,
                             backoff: Optional[dict] = None, clock: Callable[[], float] = time.monotonic,
                             interval_s: float = IDENTITY_LEARN_INTERVAL_S) -> list:
    """Learn, onto every enabled row that names no agent (the legacy row included), the identity its
    own token answers to; the instances that learned one. With `backoff` (instance -> (due, delay)),
    a row that did not learn waits twice as long each pass, up to `IDENTITY_LEARN_MAX_BACKOFF_S`."""
    learned = []
    for row in read_rows(workspace):
        inst = str(row["instance"])
        if backoff is not None and inst in backoff and clock() < backoff[inst][0]:
            continue
        got = _learn_row_identity(row, lambda r: connection_credential(r, environ, vault=vault)[1], workspace,
                                  fetch=fetch, getaddrinfo=getaddrinfo, whoami=whoami)
        if got:
            learned.append(inst)
        if backoff is not None:
            if got is False:
                delay = min(backoff[inst][1] * 2, IDENTITY_LEARN_MAX_BACKOFF_S) if inst in backoff else interval_s
                backoff[inst] = (clock() + delay, delay)
            else:
                backoff.pop(inst, None)
    return learned


def run_identity_learner(stop_event, workspace: Optional[Path] = None, *,
                         interval_s: float = IDENTITY_LEARN_INTERVAL_S, vault=None) -> None:
    """Until `stop_event`: `learn_missing_identities` now, then every `interval_s`, each row that
    did not learn backing off; never raises."""
    backoff: dict = {}
    while not stop_event.is_set():
        try:
            learn_missing_identities(workspace, vault=vault, backoff=backoff, interval_s=interval_s)
        except Exception as e:  # noqa: BLE001 - a failed pass only waits for the next one
            logging.getLogger(__name__).warning("connections: identity pass failed (%s)", type(e).__name__)
        stop_event.wait(interval_s)


def _agent_identity():
    """The bridge's own identity module, imported on first launch so the record API stays stdlib-only."""
    pkg = str(Path(__file__).resolve().parent.parent / "packages" / "ag2-sparrow")  # lint-workspace-resolution: allow-repo-root — locates the CODE package
    if pkg not in sys.path:
        sys.path.append(pkg)
    from ag2_sparrow import agent_identity
    return agent_identity


def _record_launch(instance: str, workspace: Optional[Path], **fields) -> dict:
    """Write the launch record. A failed launch keeps the checkout the last good one ran from
    (`last_repo`), so `reconnect` can still bring that bridge back."""
    record = {"instance": instance, "ts": int(time.time()), **fields}
    if not fields.get("repo"):
        prev = _launch_record(instance, workspace)
        if prev.get("repo") or prev.get("last_repo"):
            record["last_repo"] = prev.get("repo") or prev.get("last_repo")
    _atomic_json(launch_record_path(instance, workspace), record)
    return record


def record_supervised_start(instance: str, *, pid: int, repo: Path, workspace: Optional[Path] = None) -> dict:
    """The launch record of a lane another supervisor starts in place (sparrowd's core), so its status
    reads the start and not an earlier failed one; its lease is proven later, by the lease itself. Under
    the records lock. When it cannot be written, the OSError is raised only once no file is left at the
    record's path; while one is (it could not be removed, or the lock could not be taken to look),
    StaleLaunchRecord is raised and the start must not go on. A file that stays keeps its bytes."""
    path = launch_record_path(instance, workspace)
    with contextlib.ExitStack() as held:
        try:
            held.enter_context(_records_lock(workspace))
        except OSError as e:
            raise StaleLaunchRecord(f"the records lock could not be taken ({type(e).__name__}), so whether an "
                                    f"earlier launch record is at {path} could not be checked") from None
        try:
            return _record_launch(instance, workspace, ok=True, pid=pid, lease="supervised",
                                  repo=str(Path(repo).resolve()))
        except OSError as unwritten:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError as kept:
                raise StaleLaunchRecord(f"the launch record {path} was not written ({type(unwritten).__name__}) and the "
                                        f"earlier one could not be removed ({type(kept).__name__}); it is left as it "
                                        "was and is not this start's") from None
            raise


def _may_name(launch: Mapping[str, object], pid: int) -> bool:
    """Whether the launch record gives `pid` as the process it started itself. A pid can be reused, so
    this only rules a record out; it never shows which checkout a bridge runs from."""
    return bool(pid) and launch.get("pid") == pid and launch.get("lease") != "alias_running"


def _launch_record(instance: str, workspace: Optional[Path]) -> dict:
    try:
        rec = json.loads(launch_record_path(instance, workspace).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return rec if isinstance(rec, dict) else {}


_LAUNCH_PROBE = (
    "import json, sys\n"
    "sys.path.insert(0, 'src')\n"
    "from workspace_default import resolve_workspace\n"
    "from util_paths import host_label\n"
    "print(json.dumps({'workspace': str(resolve_workspace(migrate=False).resolve()), 'host': host_label()}))\n")


def _launch_probe(repo: Path, env: Mapping[str, str], python: Optional[str]) -> dict:
    """What a bridge started from `repo` with `env` would resolve, asked of that checkout's own code:
    {workspace, host}. ValueError (with why) when it has no bridge or the probe does not answer."""
    if not (Path(repo) / "src" / "remote-gateway-bridge.py").is_file():
        raise ValueError(f"no src/remote-gateway-bridge.py under {repo}")
    try:
        out = subprocess.run([python or sys.executable, "-c", _LAUNCH_PROBE], cwd=str(repo), env=dict(env),
                             capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        raise ValueError(f"the checkout's Python did not run ({type(e).__name__})") from None
    try:
        answer = json.loads((out.stdout or "").strip().splitlines()[-1])
    except (IndexError, ValueError):
        raise ValueError(f"the checkout could not resolve its workspace (exit {out.returncode})") from None
    if not isinstance(answer, dict):
        raise ValueError("the checkout gave no workspace")
    return answer


def _this_host() -> str:
    from util_paths import host_label
    return host_label()


def _launch_preflight(instance: str, repo: Path, environ: Mapping[str, str], workspace: Optional[Path],
                      vault, python: Optional[str]) -> None:
    """Refuse (`RelaunchPreflightFailed`) a relaunch that cannot start here, before anything is
    stopped: the checkout must have the bridge, its token must be reachable, and that checkout's own
    code must resolve this workspace and this host label (else its lease lands where no one looks).
    A row with no identity yet, or disconnected, passes those steps: `reconnect` learns the identity
    and re-enables the row after the stop; its token must still be there."""
    try:
        row = _row_named(instance, workspace)
        if row is not None and row.get("disabled") and not row.get("parked"):
            ref = str(row["token_ref"])
            if not ((environ.get(ref) or "").strip() or _vault_get(_vault(vault), ref)):
                raise NoToken(f"no token under {ref}")
            env = {**environ, "GATEWAY_INSTANCE": instance}
        else:
            entry = plan_entry(instance, environ, workspace=workspace)
            try:
                env = launch_env(entry, environ, vault=vault)
            except NoIdentity:
                env = {**environ, "GATEWAY_INSTANCE": str(entry["instance"])}
        answer = _launch_probe(Path(repo), env, python)
    except NoToken as e:
        raise RelaunchPreflightFailed(instance, str(e)) from None
    except VaultUnavailable:
        raise  # the vault's own error (HTTP 503), not this checkout's
    except (ValueError, ConnectionsError) as e:
        raise RelaunchPreflightFailed(instance, str(e)) from None
    here = str(_workspace(workspace).resolve())
    if str(answer.get("workspace") or "") != here:
        raise RelaunchPreflightFailed(instance, f"it resolves the workspace {answer.get('workspace')!r}, not {here!r}"
                                      " — give it this install's sutando.config.local.json")
    host = _this_host()
    if str(answer.get("host") or "") != host:
        raise RelaunchPreflightFailed(instance, f"it resolves the host label {answer.get('host')!r}, not {host!r}")


# Children this process spawned, kept so their exit is observed and reaped, never guessed from a pid.
_CHILDREN: dict = {}


def _spawn(argv: list, env: dict, log_path: Path) -> "subprocess.Popen":
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab") as log:
        proc = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, start_new_session=True)
    return proc


def _reap_when_done(child) -> None:
    """Wait on a spawned bridge in the background, so its exit is reaped at once, not left a zombie."""
    wait = getattr(child, "wait", None)
    if wait is not None:
        threading.Thread(target=wait, name=f"bridge-reaper-{child.pid}", daemon=True).start()


def _exited(pid: int) -> bool:
    """Whether `pid` has ended: our own child by its exit status, any other by the kernel."""
    child = _CHILDREN.get(pid)
    if child is not None:
        if child.poll() is None and not _exited_while_waited(pid):
            return False
        _CHILDREN.pop(pid, None)
        return True
    waitid = getattr(os, "waitid", None)
    if waitid is not None:
        try:  # an exited, unreaped child of this process: seen without reaping it
            if waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None:
                return True
        except ChildProcessError:
            if _ps_zombie(pid):  # another process's child, exited and never reaped by its parent
                return True
        except OSError:
            pass
    elif os.name != "nt" and _zombie(pid):
        return True
    if os.name == "nt":
        from outbox import OwnerState, process_identity
        return process_identity(pid).state == OwnerState.DEAD
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


def _exited_while_waited(pid: int) -> bool:
    """Whether our own child has exited though poll() said None, asked of the kernel without reaping it."""
    # poll() returns None unchecked while the reaper's wait() holds the Popen's waitpid lock.
    waitid = getattr(os, "waitid", None)
    if waitid is None:
        return os.name != "nt" and (_ps_zombie(pid) or _no_longer_our_child(pid))
    try:
        return waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
    except ChildProcessError:  # the reaper has already collected it
        return True
    except OSError:
        return False


def _no_longer_our_child(pid: int) -> bool:
    """Whether our child's pid is gone from the kernel or now names another parent's process (reaped,
    then reused); False when either probe cannot answer."""
    if os.name == "nt":
        from outbox import pid_alive
        return pid_alive(pid) is False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    ps = "/bin/ps" if os.path.exists("/bin/ps") else "ps"
    try:
        out = subprocess.run([ps, "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    ppid = out.strip()
    return ppid.isdigit() and int(ppid) != os.getpid()


def _zombie(pid: int) -> bool:
    """Whether `pid` has exited but is unreaped, where waitid is missing: our child is reaped, any other read from ps."""
    try:
        if os.waitpid(pid, os.WNOHANG)[0] == pid:
            return True
    except ChildProcessError:
        pass
    except OSError:
        return False
    else:
        return False
    return _ps_zombie(pid)


def _ps_zombie(pid: int) -> bool:
    """Whether ps reads `pid` as a zombie; False when ps cannot answer."""
    ps = "/bin/ps" if os.path.exists("/bin/ps") else "ps"
    try:
        out = subprocess.run([ps, "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return out.strip().startswith("Z")


def _bridge_role(instance: str) -> str:
    """The bridge's own lease role (`_LOCK_ROLE` in remote_gateway_bridge)."""
    return "gateway-bridge" + (f".{instance}" if instance else "")


def _proven_holder(instance: str, workspace: Optional[Path]) -> int:
    """The pid proven, by the same check the stop path uses, to hold a live lease bound to
    `instance`'s role and this workspace; 0 when no such holder is proven."""
    try:
        holder = workspace_lock.read_lease(_bridge_role(instance), _workspace(workspace))
        pid = workspace_lock.lease_process(holder) if holder else 0
    except workspace_lock.LeaseIndeterminate:
        return 0
    return pid if pid and workspace_lock.lease_is_live(holder) else 0


def _retained_wait(instance: str, workspace: Optional[Path]) -> Optional[float]:
    """Seconds until a retained lease whose writer has exited goes stale; None for any other lease."""
    try:
        holder = workspace_lock.read_lease(_bridge_role(instance), _workspace(workspace))
        if not holder or not holder.get("retained") or workspace_lock.lease_process(holder):
            return None
    except workspace_lock.LeaseIndeterminate:
        return None
    return workspace_lock.lease_stale_in(holder)


def _await_lease(instance: str, pid: int, workspace: Optional[Path], timeout_s: float) -> "tuple[str, int]":
    """('held', pid) once `pid` is proven to hold a live lease for `instance`; ('exited', holder)
    when it ended first, holder the other process proven to hold it or 0; ('timeout', 0)."""
    deadline = time.monotonic() + timeout_s
    while True:
        if _exited(pid):
            holder = _proven_holder(instance, workspace)
            return "exited", holder if holder != pid else 0
        # An exited, unreaped child still proves its lease: held only if it is still running after.
        if _proven_holder(instance, workspace) == pid and not _exited(pid):
            return "held", pid
        if time.monotonic() >= deadline:
            return "timeout", 0
        time.sleep(0.05)


def _exit_code(child) -> Optional[int]:
    wait = getattr(child, "wait", None)
    if wait is not None:
        try:  # the child has exited; wait for the reaper's lock so its rc is read, not None
            return wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    poll = getattr(child, "poll", None)
    return poll() if poll is not None else None


def launch(instance: str, *, repo: Path, logs_dir: Path, environ: Optional[Mapping[str, str]] = None,
           workspace: Optional[Path] = None, vault=None, spawn=None, python: Optional[str] = None,
           env_only: bool = False, fetch=None, getaddrinfo=None) -> dict:
    """`_launch`, then a successful launch refreshes the MCP lanes (`sync_mcp_lanes`)."""
    rec = _launch(instance, repo=repo, logs_dir=logs_dir, environ=environ, workspace=workspace, vault=vault,
                  spawn=spawn, python=python, env_only=env_only, fetch=fetch, getaddrinfo=getaddrinfo)
    if rec.get("ok"):
        _refresh_mcp_lanes(workspace, environ, vault)
    return rec


def _launch(instance: str, *, repo: Path, logs_dir: Path, environ: Optional[Mapping[str, str]] = None,
            workspace: Optional[Path] = None, vault=None, spawn=None, python: Optional[str] = None,
            env_only: bool = False, fetch=None, getaddrinfo=None) -> dict:
    """Start the bridge for one plan entry and leave a launch record; the bridge's own
    singleton lock turns a duplicate into a clean stand-down. The record lock is held from the
    plan read until the child is proven to hold its lease or has exited (`lease` in the record),
    so a `disconnect` or `remove` always finds the bridge it must stop. A child that exits is a
    success only when another process is proven to hold the lease (`holder_pid`: it stood down to
    a live duplicate); one that stood down to a retained lease whose writer is gone is spawned
    again once that lease goes stale, if that fits in `LEASE_TIMEOUT_S` (else `retained_lease`);
    any other exit fails (`exited`, with the child's rc). A child still without a lease by the
    deadline is killed when it is ours and the launch fails (`lease_timeout`). A row with no
    recorded agent learns it from its own token first; one still without is refused (`no_identity`)."""
    environ = os.environ if environ is None else environ
    if not env_only:
        _learn_missing_identity(instance, environ, workspace, vault, fetch, getaddrinfo)
    # Holding the lock to the lease is safe: the bridge's startup never reads this record.
    with _records_lock(workspace):
        entry = plan_entry(instance, environ, workspace=workspace, env_only=env_only)
        if env_only and not entry["agent_mxid"]:
            entry["agent_mxid"] = _verified_agent((environ.get(entry["token_ref"]) or "").strip(), fetch, getaddrinfo)
        for alias in alias_instances(_row_named(instance, workspace) or {}):
            holder = _proven_holder(alias, workspace)
            if holder:  # the same connection, already up under the name its host launched it as
                return _record_launch(instance, workspace, ok=True, pid=holder, lease="alias_running", alias=alias, repo=str(Path(repo).resolve()))
        try:
            env = launch_env(entry, environ, vault=vault)
        except NoToken as e:
            _record_launch(instance, workspace, ok=False, reason="no_token")
            raise LaunchFailed(str(e)) from None
        except NoIdentity as e:
            _record_launch(instance, workspace, ok=False, reason="no_identity")
            raise LaunchFailed(str(e)) from None
        argv = [python or sys.executable, str(Path(repo) / "src" / "remote-gateway-bridge.py")]
        log_path = Path(logs_dir) / f"remote-gateway-bridge.{instance}.log"
        deadline = time.monotonic() + LEASE_TIMEOUT_S
        for attempt in (1, 2):
            try:
                child = (spawn or _spawn)(argv, env, log_path)
            except Exception as e:  # noqa: BLE001 - the reason is recorded for status_for, then re-raised by name
                _record_launch(instance, workspace, ok=False, reason="launch_failed")
                raise LaunchFailed(f"could not start the bridge for {instance} ({type(e).__name__})") from None
            pid = int(getattr(child, "pid", child))
            if hasattr(child, "poll"):
                _CHILDREN[pid] = child
                _reap_when_done(child)
            if env.get("SUTANDO_BRIDGE_LOCK", "1") == "0":
                return _record_launch(instance, workspace, ok=True, pid=pid, lease="disabled", repo=str(Path(repo).resolve()))
            lease, holder = _await_lease(instance, pid, workspace, max(0.0, deadline - time.monotonic()))
            if lease == "held":
                return _record_launch(instance, workspace, ok=True, pid=pid, lease=lease, repo=str(Path(repo).resolve()))
            if lease == "timeout":
                mine = _CHILDREN.pop(pid, None)
                if mine is not None:
                    mine.kill()
                    mine.wait()
                _record_launch(instance, workspace, ok=False, reason="lease_timeout", pid=pid)
                raise LaunchFailed(f"the bridge for {instance} (pid {pid}) took no lease within {LEASE_TIMEOUT_S}s"
                                   + ("; it was stopped" if mine is not None else ""))
            if holder:
                return _record_launch(instance, workspace, ok=True, pid=pid, lease=lease, holder_pid=holder, repo=str(Path(repo).resolve()))
            rc = _exit_code(child)
            wait = _retained_wait(instance, workspace) if rc in (None, 75) else None
            if wait is not None and attempt == 1 and time.monotonic() + wait + 0.1 < deadline:
                time.sleep(wait + 0.1)
                continue
            break
        reason = "retained_lease" if wait is not None else "exited"
        _record_launch(instance, workspace, ok=False, reason=reason, pid=pid, rc=rc)
        detail = (f"it stood down to a retained lease that goes stale in {wait:.0f}s; retry then" if wait is not None
                  else "no other process is proven to hold its lease")
        raise LaunchFailed(f"the bridge for {instance} (pid {pid}) exited (rc {rc}): {detail}")


def start(instance: str, *, repo: Path, logs_dir: Path, environ: Optional[Mapping[str, str]] = None,
          workspace: Optional[Path] = None, vault=None, spawn=None, python: Optional[str] = None) -> dict:
    """`launch`, unless a process is already proven to hold the lease (`lease: already_running`,
    nothing spawned). A start that fails returns its record (`ok` false, `reason`; any other
    refusal is recorded under its class, e.g. `vault_unavailable`), never raises."""
    try:
        # Advisory, outside the record lock: it only saves a spawn. The bridge's lease is what keeps
        # one holder; a racing start's child stands down to it and `launch` records that.
        row = _row_named(instance, workspace) or {}
        for name in [instance] + alias_instances(row):
            holder = _proven_holder(name, workspace)
            if holder:
                return {"instance": instance, "ok": True, "pid": holder, "lease": "already_running", "as": name}
        return launch(instance, repo=repo, logs_dir=logs_dir, environ=environ, workspace=workspace,
                      vault=vault, spawn=spawn, python=python)
    except LaunchFailed:
        return _read_json(launch_record_path(instance, workspace))
    except ConnectionsError as e:
        return _record_launch(instance, workspace, ok=False, reason=_error_reason(e))


def _error_reason(e: Exception) -> str:
    """`VaultUnavailable` → `vault_unavailable`."""
    return re.sub(r"(?<!^)(?=[A-Z])", "_", type(e).__name__).lower()


def start_added(row: Mapping[str, object], **launch_kw) -> Optional[dict]:
    """After an add: `start` the row's bridge, so a saved connection is never left waiting for the
    next restart. None for the legacy row (its launcher owns it), a disabled one (reconnect) and a
    parked one (unpark)."""
    if not row.get("instance") or row.get("disabled") or row.get("parked"):
        return None
    return start(str(row["instance"]), **launch_kw)


# How soon the lane keeper retries a lane that did not start: doubling from the first, capped.
LANE_RETRY_FIRST_S = 30.0
LANE_RETRY_MAX_S = 900.0
LANE_KEEPER_STATE = "gateway-lane-keeper.json"


def lane_keeper_state_path(workspace: Optional[Path] = None) -> Path:
    return _workspace(workspace) / "state" / LANE_KEEPER_STATE


def keeper_environ(environ: Optional[Mapping[str, str]] = None) -> dict:
    """`environ` with its AG2_REMOTE_TOKEN_<INST> values replaced by what the channel env file holds
    now: a long-lived supervisor's inherited copy would launch a lane on a rotated-away token."""
    environ = os.environ if environ is None else environ
    base = {k: v for k, v in environ.items() if not _ENV_VAR_RE.match(k)}
    return {**base, **channel_launch_keys(base)}


def lane_retry_wait(failures: int) -> float:
    """Seconds before try `failures + 1`: LANE_RETRY_FIRST_S doubling per failure, capped at
    LANE_RETRY_MAX_S; the exponent is bounded so no failure count can overflow it."""
    return min(LANE_RETRY_FIRST_S * 2 ** min(max(failures - 1, 0), 16), LANE_RETRY_MAX_S)


def _lane_retry(due: object, now: float) -> dict:
    try:
        failures = int((due or {}).get("failures") or 0) + 1  # type: ignore[union-attr]
    except (AttributeError, TypeError, ValueError):
        failures = 1
    return {"failures": failures, "next_try": now + lane_retry_wait(failures)}


def _keep_lane(inst: str, state: dict, now: float, say: Callable[[str], None], *, repo: Path, logs_dir: Path,
               environ: Mapping[str, str], workspace: Optional[Path], vault, spawn, python: Optional[str]) -> None:
    """`keep_lanes_up` for one lane, under the record lock."""
    with _records_lock(workspace):
        entry = next((e for e in launch_plan(environ, workspace=workspace) if e["instance"] == inst), None)
        if entry is None:
            state.pop(inst, None)  # disconnected, parked or removed since the plan was read
            return
        row = _row_named(inst, workspace) or {}
        if any(_proven_holder(n, workspace) for n in [inst] + alias_instances(row)):
            state.pop(inst, None)
            return
        due = state.get(inst) or {}
        declared = _declared_bridge_serves(entry, workspace)
        owner = "its declared bridge" if declared else "sparrowd's core" if _core_serves(entry, workspace) else ""
        if owner:
            since = due.get("declared_unheld_since") if isinstance(due, dict) else None
            since = since if isinstance(since, (int, float)) and not isinstance(since, bool) else now
            if now - since < DECLARED_BRIDGE_GRACE_S:
                state[inst] = {"declared_unheld_since": since}  # its supervisor's turn to take the lease
                return
        try:
            if float(due.get("next_try") or 0) > now:
                return
        except (AttributeError, TypeError, ValueError):
            pass  # an unreadable wait is no wait
        try:
            rec = launch(inst, repo=repo, logs_dir=logs_dir, environ=environ, workspace=workspace,
                         vault=vault, spawn=spawn, python=python)
        except ConnectionsError as e:
            reason = _launch_record(inst, workspace).get("reason") if isinstance(e, LaunchFailed) else None
            state[inst] = _lane_retry(due, now)
            if owner:  # the grace is one window: a failed fallback start backs off, never waits again
                state[inst]["declared_unheld_since"] = since
            say(f"lane {inst} is down and did not start ({reason or _error_reason(e)}); "
                f"next try in {state[inst]['next_try'] - now:.0f}s")
            return
        state.pop(inst, None)
        if rec.get("lease") == "held" and owner:
            say(f"lane {inst}: {owner} took no lease in {DECLARED_BRIDGE_GRACE_S:.0f}s; "
                f"started the lane instead (pid {rec.get('pid')})")
        elif rec.get("lease") == "held":
            say(f"lane {inst} was down; started it (pid {rec.get('pid')})")


# How long a lane another supervisor serves (a worker's declared bridge, sparrowd's core) stays down with
# no lease holder before the keeper starts the lane anyway: past sparrowd's longest restart backoff and its rescan.
DECLARED_BRIDGE_GRACE_S = 180.0


def _declared_bridge_serves(entry: Mapping[str, object], workspace: Optional[Path]) -> bool:
    """Whether a worker lane's agent runs as a valid declared Sparrow bridge instead (`worker_lane`);
    a check that cannot be made answers False, and the bridge lease still keeps one poller."""
    if not entry.get("worker"):
        return False
    try:
        import worker_lane
        return worker_lane.declared_bridge(str(entry["worker"]), _workspace(workspace),
                                           instance=str(entry["instance"]))
    except Exception:  # noqa: BLE001 - an unanswerable check never keeps a lane down
        return False


def _core_serves(entry: Mapping[str, object], workspace: Optional[Path]) -> bool:
    """Whether a live sparrowd supervises this primary lane as its core (`sparrow_core_bridge.claims`); a
    check that cannot be made answers False, and the bridge lease still keeps one poller."""
    if not entry.get("primary"):
        return False
    try:
        import sparrow_core_bridge
        return sparrow_core_bridge.claims(str(entry["instance"]), _workspace(workspace))
    except Exception:  # noqa: BLE001 - an unanswerable check never keeps a lane down
        return False


def keep_lanes_up(*, repo: Path, logs_dir: Path, environ: Optional[Mapping[str, str]] = None,
                  workspace: Optional[Path] = None, vault=None, spawn=None, python: Optional[str] = None,
                  now: Optional[float] = None, log: Optional[Callable[[str], None]] = None) -> list:
    """One pass of the primary gateway wrapper over the launch plan: `launch` each named lane that no
    process holds, under the record lock, which every stop-then-start here holds across both steps,
    so a lane is never started between another caller's stop and its own start. The token is read
    by `launch` at that moment. A lane that does not start waits LANE_RETRY_FIRST_S, then twice as
    long each time, up to LANE_RETRY_MAX_S (state in `lane_keeper_state_path`). Exactly one line is
    logged per start attempt, none for a lane that is up or still waiting. Returns those lines."""
    environ = keeper_environ(environ)
    log = log or (lambda line: print(line, flush=True))
    now = time.time() if now is None else now
    state_path = lane_keeper_state_path(workspace)
    state = _read_json(state_path)
    lines: list = []

    def say(line: str) -> None:
        lines.append(line)
        log(line)
    plan = [e["instance"] for e in launch_plan(environ, workspace=workspace)]
    for inst in plan:
        try:
            _keep_lane(inst, state, now, say, repo=repo, logs_dir=logs_dir, environ=environ,
                       workspace=workspace, vault=vault, spawn=spawn, python=python)
        except Exception as e:  # noqa: BLE001 - one lane's fault never costs the others their pass
            state[inst] = _lane_retry(state.get(inst), now)
            say(f"lane {inst}: keeper check failed ({type(e).__name__}); "
                f"next try in {state[inst]['next_try'] - now:.0f}s")
    for inst in [k for k in state if k not in plan]:
        state.pop(inst, None)
    _atomic_json(state_path, state)
    return lines


# The longest one keeper pass may run, and what the process exits with when it is given up.
LANE_PASS_MAX_S = 300.0
LANE_PASS_TIMEOUT_RC = 3


def keep_lanes_bounded(*, max_s: float = LANE_PASS_MAX_S, log: Optional[Callable[[str], None]] = None,
                       give_up: Callable[[int], None] = os._exit, **keep_kw) -> list:
    """`keep_lanes_up`, given up once it has run `max_s`: a pass waiting on a record lock whose holder
    hangs, or in a lane start that never returns, would otherwise keep its supervisor from ever
    starting the next pass. A timer thread logs one line and ends the process wherever the pass is
    blocked, which frees the record lock if this pass held it."""
    log = log or (lambda line: print(line, flush=True))

    def expired() -> None:
        log(f"lane keeper pass still running after {max_s:.0f}s (waiting on the connections lock, or in a "
            "lane start that does not return); gave it up, and no lane is tended until a pass completes")
        give_up(LANE_PASS_TIMEOUT_RC)
    timer = threading.Timer(max_s, expired)
    timer.daemon = True
    timer.start()
    try:
        return keep_lanes_up(log=log, **keep_kw)
    finally:
        timer.cancel()


def bridge_pid(instance: str, workspace: Optional[Path] = None) -> int:
    """The pid of the process proven to hold `instance`'s bridge lease (workspace_lock's own record
    and identity check), 0 when none runs; `BridgeLeaseIndeterminate` when the lease proves neither."""
    try:
        holder = workspace_lock.read_lease(_bridge_role(instance), _workspace(workspace))
        return workspace_lock.lease_process(holder) if holder else 0
    except workspace_lock.LeaseIndeterminate as e:
        raise BridgeLeaseIndeterminate(instance, str(e)) from None


def stop_bridge(instance: str, *, workspace: Optional[Path] = None, kill=None,
                timeout_s: Optional[float] = None) -> int:
    """SIGTERM the process proven to hold `instance`'s lease and wait until no process holds it and
    that process has exited; the pid, or 0 when none held it. A holder still running at the deadline, or a signal the process
    refuses, is `BridgeStillRunning`; a lease that proves no holder is `BridgeLeaseIndeterminate`
    and nothing is signalled. Either way the caller writes nothing over a bridge that may be up."""
    timeout_s = STOP_TIMEOUT_S if timeout_s is None else timeout_s
    pid = bridge_pid(instance, workspace)
    if not pid:
        return 0
    try:
        (kill or os.kill)(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass  # gone between the check and the signal
    except OSError as e:
        raise BridgeStillRunning(instance, pid, f"signal refused: {type(e).__name__}") from None
    deadline = time.monotonic() + timeout_s
    while True:
        _exited(pid)  # reaps our own child, so it stops reading as alive
        holder = bridge_pid(instance, workspace)
        if not holder and _exited(pid):
            return pid
        if not holder and time.monotonic() >= deadline:
            raise BridgeStillRunning(instance, pid, "process still running after it released its lease")
        if time.monotonic() >= deadline:
            raise BridgeStillRunning(instance, holder, "lease still held after the stop deadline")
        time.sleep(0.1)


def reconnect(instance: str, *, repo: Path, logs_dir: Path, environ: Optional[Mapping[str, str]] = None,
              workspace: Optional[Path] = None, vault=None, spawn=None, kill=None,
              python: Optional[str] = None, fetch=None, getaddrinfo=None) -> dict:
    """Relaunch exactly this one bridge: refuse first, touching nothing, when the new one cannot
    start here (`_launch_preflight`); then stop the running one, learn the identity its token
    answers to now (a provisional row is re-keyed), and `launch`. A launch that still fails brings
    the previous bridge back from the checkout its last good launch recorded, and says so. That checkout
    is not tried when the record does not give the stopped bridge as the process it started; a record
    that does is taken at its word, which a reused pid can make wrong."""
    environ = os.environ if environ is None else environ
    _launch_preflight(instance, repo, environ, workspace, vault, python)
    # One hold from the stop through the relaunch: the primary wrapper's lane keeper waits on it.
    with _records_lock(workspace):
        previous = _launch_record(instance, workspace)
        previous_repo = previous.get("repo") or previous.get("last_repo") or ""
        known = _row_named(instance, workspace)
        stopped = _stop_row(known, workspace, kill) if known else stop_bridge(instance, workspace=workspace, kill=kill)
        rows = {r["instance"]: r for r in list_connections(workspace, vault=vault)}
        if instance in rows:
            if rows[instance].get("disabled"):
                _enable(instance, workspace)
            ref = rows[instance]["token_ref"]
            token = (environ.get(ref) or "").strip() or _vault_get(_vault(vault), ref)
            if token:
                try:
                    learn_identity(instance, preview_connection(token, fetch=fetch, getaddrinfo=getaddrinfo),
                                   workspace=workspace)
                except ConnectionsError:
                    pass
        try:
            record = launch(instance, repo=repo, logs_dir=logs_dir, environ=environ, workspace=workspace,
                            vault=vault, spawn=spawn, python=python, fetch=fetch, getaddrinfo=getaddrinfo)
        except LaunchFailed as e:
            if not stopped or not previous_repo:
                raise LaunchFailed(f"{e}; no previous bridge to bring back") from None
            if not _may_name(previous, stopped):
                raise LaunchFailed(f"{e}; the launch record does not give the stopped bridge (pid {stopped}) as the "
                                   "process it started, so the checkout it names was not tried: the lane is down "
                                   "until it is relaunched") from None
            if Path(previous_repo).resolve() == Path(repo).resolve():
                raise LaunchFailed(f"{e}; the previous bridge ran from this same checkout, so it was not "
                                   "retried: the lane is down until it is relaunched") from None
            if not (Path(previous_repo) / "src" / "remote-gateway-bridge.py").is_file():
                raise LaunchFailed(f"{e}; the previous bridge's checkout {previous_repo} has no bridge any more: "
                                   "the lane is down until it is relaunched") from None
            try:
                back = launch(instance, repo=Path(previous_repo), logs_dir=logs_dir, environ=environ, workspace=workspace,
                              vault=vault, spawn=spawn, python=python, fetch=fetch, getaddrinfo=getaddrinfo)
            except LaunchFailed as e2:
                raise LaunchFailed(f"{e}; bringing the previous bridge back from {previous_repo} failed too: {e2}") from None
            raise LaunchFailed(f"{e}; the previous bridge was brought back from {previous_repo} "
                               f"(pid {back.get('pid')})") from None
    record["stopped_pid"] = stopped
    return record


def update_token(instance: str, token: str, *, repo: Path, logs_dir: Path,
                 environ: Optional[Mapping[str, str]] = None, workspace: Optional[Path] = None,
                 vault=None, spawn=None, kill=None, python: Optional[str] = None, fetch=None,
                 resolver=None, getaddrinfo=None) -> dict:
    """`_update_token_held` under one hold of the record lock from its stop through its relaunch, so
    the primary wrapper's lane keeper cannot start the lane in between, on either code."""
    with _records_lock(workspace):
        return _update_token_held(instance, token, repo=repo, logs_dir=logs_dir, environ=environ,
                                  workspace=workspace, vault=vault, spawn=spawn, kill=kill, python=python,
                                  fetch=fetch, resolver=resolver, getaddrinfo=getaddrinfo)


def _update_token_held(instance: str, token: str, *, repo: Path, logs_dir: Path,
                 environ: Optional[Mapping[str, str]] = None, workspace: Optional[Path] = None,
                 vault=None, spawn=None, kill=None, python: Optional[str] = None, fetch=None,
                 resolver=None, getaddrinfo=None) -> dict:
    """Replace the secret under `instance`'s token_ref with a new code for the same connection
    (the homeserver's Get new token or Revoke, an agent moved away and back), then relaunch the
    bridge the way `reconnect` does. The row keeps its instance, primary flag and added_at;
    `gateway_url` and the identity fields follow the preview (a row without an agent identity
    learns one, see `_rekey`) and `disabled` is cleared.

    Refused with nothing touched, in this order: the legacy unsuffixed row (`LegacyRowUnmanaged`:
    its token is the environment's); a row whose token_ref is set in `environ`
    (`TokenSourceShadowed`: the bridge reads that variable before the vault, so the new secret
    would never be used); a code the gateway rejected (`TokenRejected`); a code whose preview is
    not this connection's, or whose verified server is already another row's
    (`TokenServerMismatch`); a row naming an agent whose preview did not confirm that same agent:
    unconfirmed (`TokenUnverified`) or another agent (`TokenAgentMismatch`); a bridge that will
    not stop (`BridgeStillRunning`); a vault that cannot say whether it holds the current secret
    (`VaultUnreadable`). The row, its token_ref and the previous secret are read inside the record
    transaction, right before the stop and the vault write, so a concurrent update or a remove and
    re-add is never undone by a stale snapshot. Once the vault write has begun, a failure is
    reconciled under that same hold of the record lock by reading the key back (`_reconcile_vault`): the previous
    secret is put back only while the key holds exactly the new code, all inside the vault's own writer
    transaction (`_vault_writer`), so no other vault writer lands between the compare and the restore; read back as the previous secret, the stopped bridge is relaunched on it and the
    error says whether that worked; read back as the new code, `TokenRestoreFailed`; anything else,
    or a read that fails, `TokenStateUnknown`. Neither of those relaunches.
    Returns the row with `stopped_pid` and the launch record under `launch`; a launch that fails
    is that record (and the row's state), not an exception."""
    environ = os.environ if environ is None else environ
    current = _find(list_connections(workspace, vault=vault), instance)  # an unknown instance probes nothing
    if not instance:
        raise LegacyRowUnmanaged("update_token")
    if (environ.get(current["token_ref"]) or "").strip():
        raise TokenSourceShadowed(instance, current["token_ref"])
    seen = preview_connection(token, fetch=fetch, resolver=resolver, getaddrinfo=getaddrinfo)
    if seen.get("authenticated") is False:
        raise TokenRejected()
    vault = _vault(vault)
    new = token.strip()
    ref, previous, mutating, stopped, failure, found, restore = "", None, False, 0, None, "", ""
    path = record_path(workspace)
    # Snapshot, effects, publication and any reconcile share one hold of the record lock.
    with _records_lock(workspace):
        rec = _read_record(path)
        try:
            row = _find(rec["rows"], instance)
            ref = row["token_ref"]
            if (environ.get(ref) or "").strip():
                raise TokenSourceShadowed(instance, ref)
            candidate = _updated_row(rec, row, seen, instance)
            _vault_snapshot(vault, ref)  # an unreadable vault refuses before the stop
            with _vault_writer(vault, wait_s=VAULT_PROBE_WAIT_S):  # a busy one too; not held across the stop,
                pass                               # which may wait on a bridge's own vault write
            stopped = _stop_row(row, workspace, kill)
            # No other vault writer interleaves from the snapshot through the restore.
            with _vault_writer(vault):
                try:
                    previous = _vault_snapshot(vault, ref)
                    mutating = True
                    _vault_store(vault, ref, new)
                    row.clear()
                    row.update(candidate)
                    _write(path, rec)
                except Exception:
                    if mutating:
                        found, restore = _reconcile_vault(vault, ref, previous, new)
                    raise
        except Exception as e:  # noqa: BLE001 - settled below, after the locks are released
            failure = e
    if failure is not None:
        e = failure
        if mutating:
            cause = f"{type(e).__name__}: {e}"
            if found == "new":
                raise TokenRestoreFailed(
                    f"{TokenRestoreFailed.CODE}: the update of {instance} failed after the vault write began "
                    f"({cause}) and restoring the previous secret failed ({restore}); read back, {ref} holds the NEW code "
                    "while the row is unchanged" + ("; the bridge was left stopped" if stopped else "")) from None
            if found != "previous":
                raise TokenStateUnknown(
                    f"{TokenStateUnknown.CODE}: the update of {instance} failed after the vault write began ({cause}) "
                    f"and reading {ref} back {found}, so it is not known which secret it holds; the row is unchanged "
                    "and the bridge was not relaunched; run update-token again with the code you want") from None
        if isinstance(e, BridgeStillRunning):
            raise _with_note(e, f"the bridge was not confirmed stopped and may still be running on the old code; {ref} was not changed") from None
        if not stopped:
            raise e
        try:
            relaunched = launch(instance, repo=repo, logs_dir=logs_dir, environ=environ, workspace=workspace,
                                vault=vault, spawn=spawn, python=python, fetch=fetch,
                                getaddrinfo=getaddrinfo)
            note = f"the bridge was relaunched on the unchanged code (pid {relaunched['pid']})"
        except Exception as again:  # noqa: BLE001 - reported in the error below
            note = f"the bridge stays stopped: relaunching it failed ({type(again).__name__})"
        if isinstance(e, ConnectionsError):
            raise _with_note(e, note) from None
        raise ConnectionsError(f"could not update the token of {instance} ({type(e).__name__}); {note}") from e
    out = dict(row)
    out["stopped_pid"] = stopped
    try:
        out["launch"] = launch(instance, repo=repo, logs_dir=logs_dir, environ=environ, workspace=workspace,
                               vault=vault, spawn=spawn, python=python, fetch=fetch,
                               getaddrinfo=getaddrinfo)
    except LaunchFailed:
        out["launch"] = _read_json(launch_record_path(instance, workspace))
    return out


def _digest(value: Optional[str]) -> Optional[str]:
    return None if value is None else hashlib.sha256(value.encode()).hexdigest()


def _reconcile_vault(vault, ref: str, previous: Optional[str], new: str) -> "tuple[str, str]":
    """After a failed write under `ref`, a compare-and-swap on the stored value: the previous secret
    goes back only while a read shows exactly the new code this update wrote. ('previous', ...) once a
    read shows the previous secret, ('new', ...) when the restore failed, else why it could not tell
    (a read that failed, or another writer's value, which is left as it is); the second item names the
    restore's own error. Values are compared by digest and never logged."""
    def read_back() -> "tuple[bool, Optional[str]]":
        try:
            return True, _digest(_vault_snapshot(vault, ref))
        except VaultUnreadable:
            return False, None

    want, fresh = _digest(previous), _digest(new)
    ok, got = read_back()
    if not ok:
        return "failed", "none"
    if got == want:
        return "previous", "none"
    if got != fresh:
        return "showed another writer's value, left in place", "none"
    restore = "none"
    try:
        vault.set(ref, previous) if previous is not None else vault.delete(ref)
    except Exception as e:  # noqa: BLE001 - the read-back below decides what the vault holds
        restore = type(e).__name__
    ok, got = read_back()
    if not ok:
        return "failed after the restore", restore
    if got == want:
        return "previous", restore
    return ("new" if got == fresh else "showed another writer's value, left in place"), restore


def _with_note(error: ConnectionsError, note: str) -> ConnectionsError:
    """`error` with `note` appended to its message, same class and attributes."""
    error.args = (f"{error.args[0] if error.args else error}; {note}",) + tuple(error.args[1:])
    return error


def _updated_row(rec: dict, row: dict, seen: Mapping[str, object], instance: str) -> dict:
    """The row `update_token` would write for `seen`, checked as `add_connection` checks a new row
    (same connection, same agent, unique server) and against the record schema; a refusal here
    precedes every external effect."""
    if _same_connection([row], seen, row.get("worker")) is None:
        raise TokenServerMismatch(instance, f"the code is for server {seen['server']!r}, not {row['server']!r}")
    mine, theirs = row.get("agent_mxid"), seen.get("agent_mxid")
    if mine and not theirs:
        raise TokenUnverified(instance, f"the gateway did not confirm agent {mine} for this code"
                              + (f" ({seen['error']})" if seen.get("error") else ""))
    if mine and theirs != mine:
        raise TokenAgentMismatch(instance, f"the code is for agent {theirs}, not {mine}")
    candidate = dict(row)
    candidate["gateway_url"] = str(seen["gateway_url"])
    _rekey(candidate, seen)
    candidate["disabled"] = False
    taken = [r["instance"] for r in rec["rows"] if r is not row and r["server"] == candidate["server"]
             and r.get("worker") == row.get("worker")]
    if taken:
        raise TokenServerMismatch(instance, f"the code's server {candidate['server']!r} is connection {taken[0]!r}")
    trial = [candidate if r is row else r for r in rec["rows"]]
    _validate({"schema_version": SCHEMA_VERSION, "connections": trial, REMOVED_KEY: rec[REMOVED_KEY]})
    return candidate


# ── move: reuse the agent's secret on its server's successor ─────────────────

MOVE_REASONS = ("no_successor", "no_token", "auth_rejected", "unverified", "agent_mismatch", "successor_exists")
MCP_DESCRIPTOR_NAME = "ag2-mcp.json"
MOVE_ENV_FILE = "relay-client.env"


class MoveRefused(ConnectionsError):
    """`try_reuse_move` cannot reuse the secret; `reason` is one of MOVE_REASONS."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason, self.detail = reason, detail


def _dotspace():
    try:
        import dotspace  # type: ignore
        return dotspace
    except Exception:  # noqa: BLE001 - without the resolver no server has a successor
        return None


def _space(name: str, space_of=None):
    """The registered DotSpace of `name`, from config alone unless `space_of` is injected."""
    if space_of is not None:
        return space_of(name)
    ds = _dotspace()
    return ds.dotspace_for(name, fetch=ds.NO_FETCH) if ds is not None else None


def successor_server(server: str, space_of=None) -> str:
    """The DotSpace `server` moves to by the resolver's mapping; '' when it has none."""
    ds = _dotspace()
    found = _space(server, space_of) if ds is not None and server else None
    return ds.SUCCESSOR_SERVER if found is not None and found.server == ds.LEGACY_SERVER else ""


def _successor_space(server: str, space_of=None):
    target = successor_server(server, space_of)
    found = _space(target, space_of) if target else None
    if found is None or not found.gateway_host:
        raise MoveRefused("no_successor", f"{server or 'this server'} has no successor DotSpace")
    return found


def successor_code(row: Mapping[str, object], environ: Optional[Mapping[str, str]] = None, *, vault=None,
                   space_of=None) -> str:
    """The row's own secret behind its successor's gateway: the same path on the successor's
    registered gateway host. `MoveRefused` no_successor / no_token; the secret is never logged."""
    space = _successor_space(str(row.get("server") or ""), space_of)
    try:
        _, token = connection_credential(row, environ, vault=vault)
    except NoConnectionForRoom:
        raise MoveRefused("no_token", f"no token for connection {row['instance'] or '(legacy)'}") from None
    secret = secret_of(token) if gateway_url_of(token) else token.strip()
    path = urllib.parse.urlsplit(str(row["gateway_url"])).path.rstrip("/")
    return urllib.parse.urlunsplit(("https", space.gateway_host, path, "", "")) + "|" + secret


def _move_source(rows: list, instance: Optional[str], space_of=None) -> dict:
    """The row to move: `instance` when named, else the primary on a server with a successor, else
    the legacy row, else the first row on such a server."""
    if instance is not None:
        return _find(rows, instance)
    movable = [r for r in _core_rows(rows) if successor_server(r["server"], space_of)]
    for pick in ([r for r in movable if r["primary"]], [r for r in movable if not r["instance"]], movable):
        if pick:
            return pick[0]
    raise MoveRefused("no_successor", "no connection is on a server with a successor")


def _localpart(mxid: object) -> str:
    return str(mxid).partition(":")[0] if isinstance(mxid, str) and server_of_mxid(mxid) else ""


def _old_identity(row: Mapping[str, object], environ, vault, probe: dict) -> "tuple[str, str]":
    """(agent, owner) the old row answers to: what it learned, else a verified preview of its own
    token; ("", "") when neither names an agent."""
    if row.get("agent_mxid"):
        return str(row["agent_mxid"]), str(row.get("owner_mxid") or "")
    try:
        _, token = connection_credential(row, environ, vault=vault)
        seen = preview_connection(token, **probe)
    except ConnectionsError:
        return "", ""
    if not (seen.get("verified") and seen.get("agent_mxid")):
        return "", ""
    return str(seen["agent_mxid"]), str(seen.get("owner_mxid") or "")


class UnquotableValue(ConnectionsError):
    """A value the single-quoted env line cannot hold: a `'` or a line break."""


def _env_file_with(path: Path, key: str, value: str) -> str:
    """`path`'s lines with `key` set to `value`, single-quoted so a shell that sources the file
    never runs what follows the `|` (every other line kept). A value holding `'` or a line break
    is refused (`UnquotableValue`): the env readers only strip the outer quotes, so `'\\''` would
    reach them undecoded."""
    if "'" in value or "\n" in value or "\r" in value:
        logging.getLogger(__name__).warning(
            "connections: not writing %s to %s: its value holds a quote or line break the env readers "
            "cannot decode", key, path.name)
        raise UnquotableValue(key)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        lines = []
    keep = [ln for ln in lines if ln.strip().removeprefix("export ").partition("=")[0].strip() != key]
    return "\n".join(keep + [f"{key}='{value}'"]) + "\n"


def mcp_descriptor_path(workspace: Optional[Path], mcp_config: Optional[Path] = None) -> Path:
    """The agent MCP descriptor a terminal-run core reads: the `AG2_MCP_DESCRIPTOR` its Claude Code
    MCP config (`mcp_config`, default `claude_config_file()`) names inside the workspace, else
    `state/ag2-mcp.json`. A descriptor outside the workspace is the desktop host's and never chosen."""
    ws = _workspace(workspace).resolve()
    for named in _claude_config_descriptors(mcp_config):
        if named.resolve().is_relative_to(ws):
            return named
    return ws / "state" / MCP_DESCRIPTOR_NAME


def _named_entries(servers) -> "list[tuple[Path, Mapping]]":
    """(descriptor, env) for each MCP server entry whose `env` names an `AG2_MCP_DESCRIPTOR`, in entry
    order; an entry or `env` that is not a table names nothing."""
    out = []
    for entry in servers.values() if isinstance(servers, Mapping) else []:
        env = entry.get("env") if isinstance(entry, Mapping) else None
        named = env.get("AG2_MCP_DESCRIPTOR") if isinstance(env, Mapping) else None
        if isinstance(named, str) and named:
            out.append((Path(named), env))
    return out


def _named_descriptors(servers) -> "list[Path]":
    """The `AG2_MCP_DESCRIPTOR` each MCP server entry's `env` names, in entry order."""
    return [path for path, _ in _named_entries(servers)]


def _claude_config_descriptors(mcp_config: Optional[Path]) -> "list[Path]":
    """Descriptors the Claude Code MCP config (`mcp_config`, default `claude_config_file()`) names."""
    return _named_descriptors(_claude_config_servers(mcp_config))


def claude_config_file(environ: Optional[Mapping[str, str]] = None) -> Path:
    """The file Claude Code keeps its user-scope `mcpServers` in: `$CLAUDE_CONFIG_DIR/.claude.json`,
    else `.claude.json` in the home folder itself (not in `~/.claude`)."""
    environ = os.environ if environ is None else environ
    folder = (environ.get("CLAUDE_CONFIG_DIR") or "").strip()
    return (Path(folder).expanduser() if folder else Path.home()) / ".claude.json"


def _claude_config_servers(mcp_config: Optional[Path]):
    """The Claude Code MCP config's `mcpServers` table; {} when unreadable."""
    if mcp_config is None:
        mcp_config = claude_config_file()
    try:
        return json.loads(Path(mcp_config).read_text(encoding="utf-8")).get("mcpServers") or {}
    except (OSError, ValueError, AttributeError):
        return {}


def moved_mcp_servers(mcp_config: Optional[Path] = None, space_of=None) -> "list[dict]":
    """Claude Code MCP entries (`mcp_config`, default `claude_config_file()`) whose `url` is the
    MCP endpoint of a server that moved, in entry order: [{name, server, successor, mcp_url}], `mcp_url`
    the successor's endpoint ('' when it registers none). Such an entry is refused on every connect; a
    proxy entry is not listed, its descriptor being what `repoint_mcp_descriptor` moves."""
    out = []
    servers = _claude_config_servers(mcp_config)
    for name, entry in servers.items() if isinstance(servers, Mapping) else []:
        url = entry.get("url") if isinstance(entry, Mapping) else None
        host = host_of_url(url) if isinstance(url, str) else ""
        space = _space(host, space_of) if host else None
        server = str(getattr(space, "server", "") or "")
        if not server or host != host_of_url(str(getattr(space, "mcp_url", "") or "")):
            continue
        successor = successor_server(server, space_of)
        if successor:
            out.append({"name": str(name), "server": server, "successor": successor,
                        "mcp_url": str(getattr(_space(successor, space_of), "mcp_url", "") or "")})
    return out


def mcp_remove_command(name: str, mcp_config: Optional[Path] = None) -> str:
    """The shell command that removes the user-scope MCP entry `name` from the Claude Code config
    `mcp_config` (default `claude_config_file()`), pinned to that file whatever shell it is pasted
    into: `CLAUDE_CONFIG_DIR=<its folder>` in front, or `env -u CLAUDE_CONFIG_DIR` for the home
    folder's own `.claude.json`; the name is shell-quoted as one argument after `--`. '' for a file
    not named `.claude.json`, which no `claude mcp remove` targets."""
    import shlex
    config = Path(os.path.abspath((Path(mcp_config) if mcp_config is not None else claude_config_file()).expanduser()))
    if config.name != ".claude.json":
        return ""
    at_home = config == Path(os.path.abspath(Path.home() / ".claude.json"))
    pin = "env -u CLAUDE_CONFIG_DIR" if at_home else f"CLAUDE_CONFIG_DIR={shlex.quote(str(config.parent))}"
    return f"{pin} claude mcp remove --scope user -- {shlex.quote(name)}"


def _codex_config_path(environ: Mapping[str, str]) -> Optional[Path]:
    """`config.toml` of the Codex home: `CODEX_HOME`, else the codex `core_config_dirs` entry."""
    home = (environ.get("CODEX_HOME") or "").strip()
    if not home:
        try:
            from sutando_config import find_core_config_dir
            home = str((find_core_config_dir(type_="codex") or {}).get("value") or "").strip()
        except Exception:  # noqa: BLE001 - an unreadable config only means no Codex home to read
            home = ""
    return Path(home).expanduser() / "config.toml" if home else None


def _codex_config_descriptors(codex_config: Optional[Path]) -> "list[Path]":
    """Descriptors Codex's `config.toml` names under `[mcp_servers.<name>.env]`."""
    return _named_descriptors(_codex_config_servers(codex_config))


def _codex_config_servers(codex_config: Optional[Path]):
    """Codex's `config.toml` `mcp_servers` table; {} when there is none or it is unreadable."""
    if codex_config is None:
        return {}
    try:
        import tomllib
    except ModuleNotFoundError:  # pragma: no cover - Python < 3.11
        try:
            import tomli as tomllib
        except ModuleNotFoundError:
            import toml_fallback as tomllib
    try:
        return tomllib.loads(Path(codex_config).read_text(encoding="utf-8")).get("mcp_servers") or {}
    except (OSError, ValueError, AttributeError):
        return {}


def repoint_mcp_descriptor(path: Path, *, legacy: str, code: str, agent_mxid: str,
                           env_file: Path, dry_run: bool = False, space_of=None) -> str:
    """Re-point the descriptor at `path` from `legacy` to its successor: mint and MCP URLs from the
    successor's DotSpace, `relay` the code's gateway, `agent_id` the moved agent, `env_file` a 0600
    file holding `code` under the descriptor's `env_key` (`bearer_digest` kept, the secret being the
    same); the old descriptor is kept beside it as `.bak-<legacy slug>`. Returns absent, unreadable,
    unchanged, no_successor_endpoints, would_repoint, repointed or write_failed."""
    if not path.is_file():
        return "absent"
    try:
        raw = path.read_bytes()
        desc = json.loads(raw)
    except (OSError, ValueError):
        return "unreadable"
    if not isinstance(desc, dict):
        return "unreadable"
    on_legacy = [u for u in (desc.get("mint_url"), desc.get("mcp_url"), desc.get("relay")) if isinstance(u, str)
                 and getattr(_space(host_of_url(u), space_of), "server", "") == legacy]
    if not on_legacy:
        return "unchanged"
    space = _successor_space(legacy, space_of)
    mint_path = urllib.parse.urlsplit(str(desc.get("mint_url") or "")).path
    if not space.mcp_url or not mint_path:
        return "no_successor_endpoints"
    if dry_run:
        return "would_repoint"
    key = str(desc.get("env_key") or PRIMARY_TOKEN_REF)
    digest = hashlib.sha256(secret_of(code).encode()).hexdigest()
    try:
        _atomic_text(env_file, _env_file_with(env_file, key, code))
        backup = path.with_name(f"{path.name}.bak-{instance_for(legacy)}")
        if not backup.exists():
            _atomic_text(backup, raw.decode("utf-8"))
        desc.update(env_file=str(env_file), env_key=key, agent_id=agent_mxid, mcp_url=space.mcp_url,
                    mint_url=urllib.parse.urlunsplit(("https", space.gateway_host, mint_path, "", "")))
        if "relay" in desc:
            desc["relay"] = gateway_url_of(code)
        if desc.get("bearer_digest") not in (None, digest):
            desc.pop("bearer_digest")
        _atomic_json(path, desc)
    except (OSError, UnicodeDecodeError, ConnectionsError):
        return "write_failed"
    return "repointed"


# ── MCP lanes: one proxy descriptor per extra connection ─────────────────────

MCP_LANES_DIR_NAME = "ag2-mcp.d"
MCP_LANES_DIR_ENV = "AG2_MCP_LANES_DIR"
MCP_LANE_PREFIX = "conn-"
# A lane descriptor naming this env_file has no env copy: the proxy asks `lane_mcp_credential` for its
# bearer through the argv `MCP_LANE_CREDENTIAL_ENV` carries, which the desktop host sets.
MCP_VAULT_ENV_FILE = "(vault)"
MCP_LANE_CREDENTIAL_ENV = "AG2_MCP_LANE_CREDENTIAL"


def mcp_lanes_dir(workspace: Optional[Path] = None, environ: Optional[Mapping[str, str]] = None) -> Path:
    """Where the MCP proxy reads its extra lanes: `AG2_MCP_LANES_DIR`, else `state/ag2-mcp.d`."""
    environ = os.environ if environ is None else environ
    named = (environ.get(MCP_LANES_DIR_ENV) or "").strip()
    return Path(named) if named else _workspace(workspace) / "state" / MCP_LANES_DIR_NAME


def _main_mcp_descriptor(workspace: Optional[Path], environ: Mapping[str, str], mcp_config: Optional[Path],
                         descriptor: Optional[Path], codex_config: Optional[Path] = None) -> "Optional[tuple[dict, Path]]":
    """(descriptor, its path) of the primary lane, read only: `descriptor`, else `AG2_MCP_DESCRIPTOR`, else any
    descriptor the Claude Code MCP config names, else any the Codex `config.toml` names (the desktop's
    lives outside the workspace), else `state/ag2-mcp.json`. None when none is a readable version-1
    descriptor."""
    def candidates():  # lazily, in precedence order: a later source is read only if every earlier one fails
        if descriptor is not None:
            yield descriptor
        if (environ.get("AG2_MCP_DESCRIPTOR") or "").strip():
            yield Path(environ["AG2_MCP_DESCRIPTOR"].strip())
        yield from _claude_config_descriptors(mcp_config)
        yield from _codex_config_descriptors(_codex_config_path(environ) if codex_config is None else codex_config)
        yield _workspace(workspace) / "state" / MCP_DESCRIPTOR_NAME
    for path in candidates():
        try:
            desc = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(desc, dict) and desc.get("version") == 1 and isinstance(desc.get("mint_url"), str):
            return desc, Path(path)
    return None


def _resolver_argv(raw) -> Optional[list]:
    """`raw` as the proxy reads `MCP_LANE_CREDENTIAL_ENV`: a JSON array of non-empty strings, else None."""
    try:
        argv = json.loads(raw) if isinstance(raw, str) and raw else None
    except ValueError:
        return None
    return argv if isinstance(argv, list) and argv and all(isinstance(a, str) and a for a in argv) else None


def _proxy_reads_vault_lanes(main_path: Path, environ: Mapping[str, str], mcp_config: Optional[Path],
                             codex_config: Optional[Path]) -> bool:
    """Whether the proxy serving `main_path` resolves `(vault)` lanes: `MCP_LANE_CREDENTIAL_ENV` holds a
    resolver argv in this environment or in the env of an MCP config entry naming that descriptor."""
    if _resolver_argv(environ.get(MCP_LANE_CREDENTIAL_ENV)):
        return True
    codex_config = _codex_config_path(environ) if codex_config is None else codex_config
    entries = _named_entries(_claude_config_servers(mcp_config)) + _named_entries(_codex_config_servers(codex_config))
    target = main_path.resolve()
    return any(path.resolve() == target and _resolver_argv(env.get(MCP_LANE_CREDENTIAL_ENV)) for path, env in entries)


def mcp_lane_slug(instance: str) -> str:
    return instance or LEGACY_PATH_SEGMENT


def _lane_relay(url: str) -> str:
    return (url or "").strip().rstrip("/")


def _lane_relay_secret(row: Mapping[str, object], token: str) -> "tuple[str, str]":
    """(relay, secret) a lane descriptor and the lane resolver both state for `row`'s `token`."""
    relay = _lane_relay(gateway_url_of(token) or str(row["gateway_url"]))
    return relay, secret_of(token) if gateway_url_of(token) else token.strip()


def _main_serves(row: Mapping[str, object], main: Mapping[str, object]) -> bool:
    """Whether the main descriptor already serves `row` (by server or relay), so it gets no lane."""
    served = {s for s in (str(main.get("server") or "").lower(), server_of_mxid(str(main.get("agent_id") or ""))) if s}
    main_relay = _lane_relay(str(main.get("relay") or ""))
    return bool(_row_servers(row) & served) or bool(main_relay and _lane_relay(str(row["gateway_url"])) == main_relay)


def _mcp_lane(row: Mapping[str, object], token: str, main: Mapping[str, object], env_file: Path,
              space_of=None) -> "tuple[Optional[dict], str]":
    """(descriptor, '') for one row, or (None, reason). Endpoints are never invented: MCP from the
    row server's DotSpace, mint at the main descriptor's mint path on the row's own relay origin."""
    relay, secret = _lane_relay_secret(row, token)
    mxid = str(row.get("agent_mxid") or "").strip()
    server = server_of_mxid(mxid) or str(row["server"]).lower()
    space = _space(server, space_of)
    mcp_url = str(getattr(space, "mcp_url", "") or "")
    mint_path = urllib.parse.urlsplit(str(main.get("mint_url") or "")).path
    parts = urllib.parse.urlsplit(relay)
    secure = parts.scheme == "https" or (parts.scheme == "http" and _loopback_host(parts.hostname or ""))
    if not (mcp_url and mint_path and parts.netloc and secure and secret):
        return None, "no_endpoints"
    return {
        "version": 1, "lane": mcp_lane_slug(str(row["instance"])), "server": server,
        "env_file": str(env_file), "env_key": str(row["token_ref"]),
        "mint_url": urllib.parse.urlunsplit((parts.scheme, parts.netloc, mint_path, "", "")),
        "mcp_url": mcp_url, "ca_bundle": main.get("ca_bundle"),
        "agent_id": mxid if _STRICT_MXID_RE.fullmatch(mxid) else None,
        "relay": relay, "bearer_digest": hashlib.sha256(secret.encode()).hexdigest(),
    }, ""


def _write_if_changed(path: Path, body: str) -> bool:
    try:
        if path.read_text(encoding="utf-8") == body:
            return False
    except (OSError, UnicodeDecodeError):
        pass
    _atomic_text(path, body)
    return True


def _unlink_lane(lanes: Path, slug: str) -> bool:
    gone = False
    for suffix in (".json", ".env"):  # descriptor first: the proxy never sees one without its env
        try:
            (lanes / f"{MCP_LANE_PREFIX}{slug}{suffix}").unlink()
            gone = True
        except FileNotFoundError:
            pass
    return gone


def drop_mcp_lane(instance: str, workspace: Optional[Path] = None,
                  environ: Optional[Mapping[str, str]] = None) -> bool:
    """Remove one connection's lane descriptor and env file, offline; whether any existed. Under the
    lanes lock `sync_mcp_lanes` holds, so a sync that read the row before it changed cannot write
    the lane back after this. With no lock file yet no sync has reached its row read, so any sync
    reads the row as already changed and no lock is created here."""
    lanes, slug = mcp_lanes_dir(workspace, environ), mcp_lane_slug(instance)
    lock = _workspace(workspace) / "state" / f"{MCP_LANES_DIR_NAME}.lock"
    try:
        if not lock.exists():
            return _unlink_lane(lanes, slug)
        with locked_file(lock, create_mode=0o600):
            return _unlink_lane(lanes, slug)
    except OSError as e:
        logging.getLogger(__name__).warning("connections: dropping MCP lane %s failed (%s)",
                                            mcp_lane_slug(instance), type(e).__name__)
        return False


def sync_mcp_lanes(workspace: Optional[Path] = None, *, environ: Optional[Mapping[str, str]] = None, vault=None,
                   mcp_config: Optional[Path] = None, descriptor: Optional[Path] = None, space_of=None,
                   codex_config: Optional[Path] = None) -> dict:
    """Write `conn-<instance>.json` (and a 0600 `conn-<instance>.env` holding the row's bearer under its
    `token_ref`) in `mcp_lanes_dir` for each enabled core row the main descriptor does not already
    serve, and remove every other `conn-*` file there. When that proxy resolves vault lanes
    (`_proxy_reads_vault_lanes`) and the token is found with no environment, the descriptor names
    `MCP_VAULT_ENV_FILE` and no env file is kept. Without a readable main descriptor nothing is
    touched (`skipped: no_main_descriptor`). Returns slugs only, never a secret."""
    environ = os.environ if environ is None else environ
    lanes = mcp_lanes_dir(workspace, environ)
    out = {"ok": True, "lanes_dir": str(lanes), "written": [], "unchanged": [], "removed": [], "skipped": {}}
    found = _main_mcp_descriptor(workspace, environ, mcp_config, descriptor, codex_config)
    if found is None:
        out.update(ok=False, reason="no_main_descriptor")
        return out
    main, main_path = found
    vault_lanes = _proxy_reads_vault_lanes(main_path, environ, mcp_config, codex_config)
    want = set()
    lock = _workspace(workspace) / "state" / f"{MCP_LANES_DIR_NAME}.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with locked_file(lock, create_mode=0o600):
        for row in _core_rows(enabled_rows(workspace)):
            slug = mcp_lane_slug(str(row["instance"]))
            if _main_serves(row, main):
                continue
            try:
                _, token = connection_credential(row, environ, vault=vault)
            except ConnectionsError:
                out["skipped"][slug] = "no_token"
                continue
            env_file = lanes / f"{MCP_LANE_PREFIX}{slug}.env"
            from_vault = vault_lanes and _resolvable_offline(row, token, vault)
            desc, reason = _mcp_lane(row, token, main, MCP_VAULT_ENV_FILE if from_vault else env_file, space_of)
            if desc is None:
                out["skipped"][slug] = reason
                continue
            if from_vault:
                want.add(slug)
                body = json.dumps(desc, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
                changed = _write_if_changed(lanes / f"{MCP_LANE_PREFIX}{slug}.json", body)
                # The descriptor no longer names the copy, so it goes after the descriptor is rewritten.
                with contextlib.suppress(FileNotFoundError):
                    env_file.unlink()
                    changed = True
                out["written" if changed else "unchanged"].append(slug)
                continue
            value = token.strip() if gateway_url_of(token) else f"{desc['relay']}|{token.strip()}"
            try:
                env_body = _env_file_with(env_file, str(row["token_ref"]), value)
            except UnquotableValue:
                out["skipped"][slug] = "unquotable_token"
                continue
            want.add(slug)
            # The env first, then the descriptor: the proxy reads the descriptor to find the env.
            changed = _write_if_changed(env_file, env_body)
            body = json.dumps(desc, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
            changed = _write_if_changed(lanes / f"{MCP_LANE_PREFIX}{slug}.json", body) or changed
            out["written" if changed else "unchanged"].append(slug)
        try:
            entries = list(lanes.iterdir())
        except FileNotFoundError:
            entries = []
        present = sorted({p.stem[len(MCP_LANE_PREFIX):] for p in entries
                          if p.name.startswith(MCP_LANE_PREFIX) and p.suffix in (".json", ".env")})
        # A temp file left by a crash mid-write may hold a token; no write of ours is in flight here.
        for p in entries:
            if p.name.startswith(f".{MCP_LANE_PREFIX}") and p.name.endswith(".tmp"):
                with contextlib.suppress(FileNotFoundError):
                    p.unlink()
        for slug in present:
            if slug not in want and _unlink_lane(lanes, slug):
                out["removed"].append(slug)
    return out


def _vault_lane_token(row: Mapping[str, object], vault) -> str:
    """The row's token from the vault alone, as `url|secret` on the row's own gateway host; '' if none.
    The lane resolver reads nothing else, so no environment or channel file can make it disagree."""
    try:
        tok = row_token(row, _vault_get(_vault(vault), str(row["token_ref"])))
    except ConnectionsError:
        return ""
    return tok if tok and host_of_url(gateway_url_of(tok)) == host_of_url(str(row["gateway_url"])) else ""


def _resolvable_offline(row: Mapping[str, object], token: str, vault) -> bool:
    """Whether the lane resolver answers the token the sync resolved (`connection_credential`, which reads
    the environment and channel files ahead of the vault): only when the vault holds that same token."""
    return bool(token) and _vault_lane_token(row, vault) == token


class NoLaneCredential(ConnectionsError):
    """`lane_mcp_credential` refused; `reason` is one of LANE_CREDENTIAL_REASONS. Never carries a secret."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason, self.detail = reason, detail


LANE_CREDENTIAL_REASONS = ("not_owner", "unknown_lane", "disabled", "parked", "not_engine_descriptor",
                           "no_token", "descriptor_stale")


LANE_DESCRIPTOR_MAX_BYTES = 64 * 1024


def _engine_lane_descriptor(path: Path) -> Optional[dict]:
    """The lane descriptor at `path` when it is a regular file of this user that no other user may write,
    at most LANE_DESCRIPTOR_MAX_BYTES. One no-follow open: the checks and the read are of the same file."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o022 \
                or st.st_size > LANE_DESCRIPTOR_MAX_BYTES:
            return None
        chunks, size = [], 0
        while size <= LANE_DESCRIPTOR_MAX_BYTES:
            chunk = os.read(fd, LANE_DESCRIPTOR_MAX_BYTES + 1 - size)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        if size > LANE_DESCRIPTOR_MAX_BYTES:
            return None
        desc = json.loads(b"".join(chunks).decode("utf-8"))
    except (OSError, ValueError):
        return None
    finally:
        os.close(fd)
    return desc if isinstance(desc, dict) and desc.get("version") == 1 else None


def lane_mcp_credential(lane: str, *, workspace: Optional[Path] = None,
                        environ: Optional[Mapping[str, str]] = None, vault=None,
                        mcp_config: Optional[Path] = None, codex_config: Optional[Path] = None) -> dict:
    """`{lane, bearer, relay}` for the MCP proxy's `(vault)` lane `lane` (a `mcp_lane_slug`), `bearer` the
    secret half of the row's vault token (`_vault_lane_token`), `relay` its gateway. Refused with
    NoLaneCredential unless this user owns the workspace, `lane` is an enabled core row the main
    descriptor does not serve (the primary lane is `unknown_lane`), and its `conn-<lane>.json` is a
    `(vault)` descriptor this user wrote for that row, its relay and its secret."""
    environ = os.environ if environ is None else environ
    ws = _workspace(workspace)
    try:
        owner = ws.stat().st_uid
    except OSError:
        owner = None
    if owner != os.geteuid():
        raise NoLaneCredential("not_owner", "this user does not own the workspace")
    row = next((r for r in _core_rows(read_rows(ws)) if mcp_lane_slug(str(r["instance"])) == lane), None) \
        if isinstance(lane, str) and lane else None
    found = _main_mcp_descriptor(ws, environ, mcp_config, None, codex_config) if row is not None else None
    if row is None or found is None or _main_serves(row, found[0]):
        raise NoLaneCredential("unknown_lane", "no extra core connection has this lane")
    if row.get("disabled") or row.get("parked"):
        reason = "disabled" if row.get("disabled") else "parked"
        raise NoLaneCredential(reason, f"connection {lane} is {reason}")
    desc = _engine_lane_descriptor(mcp_lanes_dir(ws, environ) / f"{MCP_LANE_PREFIX}{lane}.json")
    if desc is None or desc.get("lane") != lane or desc.get("env_file") != MCP_VAULT_ENV_FILE \
            or desc.get("env_key") != str(row["token_ref"]):
        raise NoLaneCredential("not_engine_descriptor", f"lane {lane} has no vault descriptor of this engine")
    token = _vault_lane_token(row, vault)
    if not token:
        raise NoLaneCredential("no_token", f"connection {lane} has no token in the vault")
    relay, secret = _lane_relay_secret(row, token)
    if not secret or _lane_relay(str(desc.get("relay") or "")) != relay \
            or desc.get("bearer_digest") != hashlib.sha256(secret.encode()).hexdigest():
        raise NoLaneCredential("descriptor_stale", f"lane {lane}'s descriptor was written for another credential")
    return {"lane": lane, "bearer": secret, "relay": relay}


def _refresh_mcp_lanes(workspace: Optional[Path], environ: Optional[Mapping[str, str]], vault) -> None:
    """`sync_mcp_lanes` after a lifecycle change; it never fails the change it follows."""
    try:
        sync_mcp_lanes(workspace, environ=environ, vault=vault)
    except Exception as e:  # noqa: BLE001 - derived state: the next lifecycle change or CLI run repairs it
        logging.getLogger(__name__).warning("connections: MCP lane sync failed (%s)", type(e).__name__)


def mirror_room_bindings(bindings: Mapping[str, str], legacy: str, successor: str,
                         bind: Optional[Callable[[str, str], object]]) -> list:
    """Bind each `legacy` room's successor twin (same localpart) to the worker its legacy room is
    bound to, unless the twin already has a binding; one {room, twin, worker, error} per twin.
    `bind` None only plans."""
    out = []
    for room, worker in sorted(bindings.items()):
        local, sep, server = str(room).partition(":")
        if not sep or not local.startswith("!") or server != legacy:
            continue
        twin = f"{local}:{successor}"
        if twin in bindings:
            continue
        entry = {"room": room, "twin": twin, "worker": worker, "error": None}
        if bind is not None:
            try:
                bind(twin, worker)
            except Exception as e:  # noqa: BLE001 - one refused binding never undoes the move
                entry["error"] = type(e).__name__
        out.append(entry)
    return out


class _ScriptRoomBindings:
    """`load()` and `bind(room, worker)` through a roster module the caller located."""

    def __init__(self, module, workspace):
        self._m, self._ws = module, workspace

    def load(self) -> dict:
        return dict(self._m.load_bindings(self._ws))

    def bind(self, room: str, worker: str) -> None:
        self._m.bind_room(self._ws, room, worker)


def room_bindings_from_script(script: Path, workspace: Optional[Path]):
    """Room bindings through the roster module at `script` (its `roster_path`, `load_bindings` and
    `bind_room`); None when the script is absent or its roster is not written yet."""
    script = Path(script)
    if not script.is_file():
        return None
    import importlib.util
    spec = importlib.util.spec_from_file_location(f"_room_bindings_{script.stem}", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    ws = _workspace(workspace)
    return _ScriptRoomBindings(module, ws) if module.roster_path(ws).is_file() else None


def try_reuse_move(instance: Optional[str] = None, *, repo: Optional[Path] = None, logs_dir: Optional[Path] = None,
                   workspace: Optional[Path] = None, environ: Optional[Mapping[str, str]] = None, vault=None,
                   fetch=None, whoami=None, getaddrinfo=None, resolver=None, spawn=None, kill=None,
                   added_by: str = "owner", dry_run: bool = False, channels_home: Optional[Path] = None,
                   mcp_config: Optional[Path] = None, room_bindings=None) -> dict:
    """Move a connection to its server's successor with the agent's existing secret (a registry
    copied byte-for-byte keeps it valid until either side re-codes the agent).

    The successor code (`successor_code`) must preview verified for the old row's agent localpart on
    the successor server; then the row is added (`skip_backlog`), promoted, the MCP descriptor
    re-pointed (`mcp_descriptor_path`) and each legacy worker-room binding mirrored through `room_bindings` (an object with
    `load() -> {room: worker}` and `bind(room, worker)`, None when the worker pool is absent).
    An existing successor row for the same agent (a move whose promote failed) is resumed, not
    refused. `resolver` (as `preview_connection`'s) also maps servers; None reads the registry offline.
    Returns {ok, instance, agent_mxid, mcp, rooms, dry_run}, or {ok: False, reason, detail} with a
    MOVE_REASONS reason (nothing written) or a Refusal code (`added` says whether the row exists),
    and `server`, the successor a connect code should come from."""
    environ = os.environ if environ is None else environ
    probe = dict(fetch=fetch, whoami=whoami, getaddrinfo=getaddrinfo, resolver=resolver)
    ds = _dotspace()
    target = ds.SUCCESSOR_SERVER if ds is not None else ""
    try:
        rows = read_rows(workspace)
        old = _move_source(rows, instance, resolver)
        code = successor_code(old, environ, vault=vault, space_of=resolver)
        seen = preview_connection(code, **probe)
        target = successor_server(old["server"], resolver)
        if seen.get("authenticated") is False:
            raise MoveRefused("auth_rejected", f"{target} does not accept this agent's existing secret")
        if not seen.get("verified"):
            raise MoveRefused("unverified", str(seen.get("error") or f"{target} did not name the agent"))
        new_agent, (mine, owner) = str(seen["agent_mxid"]), _old_identity(old, environ, vault, probe)
        if not mine:
            raise MoveRefused("unverified", f"{old['server']} no longer names this connection's agent")
        theirs = str(seen.get("owner_mxid") or "")
        if seen.get("server") != target or server_of_mxid(new_agent) != target \
                or _localpart(mine) != _localpart(new_agent) or (owner and theirs and _localpart(owner) != _localpart(theirs)):
            raise MoveRefused("agent_mismatch", f"{target} names {new_agent}, not {mine}")
        taken = next((r for r in _core_rows(rows) if r["server"] == target), None)
        if taken is not None and taken.get("agent_mxid") != new_agent:
            raise MoveRefused("successor_exists", f"connection {taken['instance']} is already on {target}")
    except MoveRefused as e:
        return {"ok": False, "reason": e.reason, "detail": e.detail, "added": False, "server": target}
    inst = str(taken["instance"]) if taken is not None else instance_for(target)
    channels = Path(channels_home) if channels_home is not None else None
    if channels is None:
        from util_paths import claude_home_path
        channels = claude_home_path("channels")
    env_file = channels / channel_dir_for(inst, environ) / MOVE_ENV_FILE
    legacy = str(old["server"])
    out = {"ok": True, "instance": inst, "agent_mxid": new_agent, "dry_run": dry_run, "from": old["instance"]}
    out["resumed"] = taken is not None
    descriptor = mcp_descriptor_path(workspace, mcp_config)
    bindings = room_bindings.load() if room_bindings is not None else {}
    if dry_run:
        out.update(mcp=repoint_mcp_descriptor(descriptor, legacy=legacy, code=code, agent_mxid=new_agent,
                                              env_file=env_file, dry_run=True, space_of=resolver),
                   rooms=mirror_room_bindings(bindings, legacy, target, None))
        return out
    try:
        row = taken if taken is not None else add_connection(
            code, added_by=added_by, expected_server=target, preview=seen, workspace=workspace, vault=vault,
            environ=environ, kill=kill, skip_backlog=True)[0]
    except Refusal as e:
        return {"ok": False, "reason": e.CODE, "detail": str(e), "added": False, "server": target}
    try:
        promote(str(row["instance"]), repo=repo, logs_dir=logs_dir, environ=environ, workspace=workspace,
                vault=vault, spawn=spawn, kill=kill)
    except Refusal as e:
        return {"ok": False, "reason": e.CODE, "detail": str(e), "added": True, "server": target,
                "instance": row["instance"]}
    out["mcp"] = repoint_mcp_descriptor(descriptor, legacy=legacy, code=code, agent_mxid=new_agent,
                                        env_file=env_file, space_of=resolver)
    out["rooms"] = mirror_room_bindings(bindings, legacy, target,
                                        room_bindings.bind if room_bindings is not None else None)
    return out
