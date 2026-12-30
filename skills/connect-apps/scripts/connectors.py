#!/usr/bin/env python3
"""Connect the owner's third-party apps (Station connectors) from chat, and
resume their request once the apps are connected.

  find <query...>                   the catalog app whose slug or name is exactly <query>
  status [slug...] [--room R]       the owner's connections, pending and recently resumed waits
  await <slug...> --room R --reply-to E --task T --owner O (--request TEXT | --request-file PATH|-)
        [--private --line TEXT ...] [--switch]
                                    record a wait (merged into the room's pending waits for the
                                    same apps and AG2 Cloud account) and start its detached waiter;
                                    --private shows the card and the lines only to the owner, under
                                    message E, instead of in the room; --switch waits for the apps
                                    to be signed in with another account (a connection that was not
                                    active when the wait was made)
  card <slug...> --room R --reply-to E --task T (--owner O | --owner-from-task)
        (--request TEXT | --request-file PATH|-) [--private] [--line TEXT ...] [--switch]
                                    the one-shot form of status + await for an app that is not
                                    connected: catalog check, one connections read, one account
                                    read, then the wait; prints "mode" (dm | private) and, for dm,
                                    the exact room.message.send payload ("message") to post
  reauth <slug> --room R --reply-to E --task T (--owner O | --owner-from-task)
        (--request TEXT | --request-file PATH|-) (--error TEXT | --error-file PATH|-) [--account A] [--stopped TEXT]
                                    an app call failed because the app's sign-in lapsed (not connect_required):
                                    arms the same wait as `card` and prints "message", a Signed out agent panel
                                    card whose Reconnect signs the owner in on the card; refused (not_owner_dm)
                                    unless --room is the owner's checked DM with this agent
  card-check <wait-id> --event-id E --content-file PATH|-
                                    after posting a DM card, check the read-back event carries a
                                    card the client draws; exit 1 prints "fallback", the plain text
                                    to post when it does not or cannot be confirmed
  note <wait-id> TEXT               add a line to the wait's private card
  claim <room> [--force]            claim the room's pending waits whose apps are connected, each
                                    with whether its AG2 Cloud account checks out
  verify-account <wait-id>          is the claimed wait's AG2 Cloud account the one signed in and
                                    the one the running core's station acts as?
  rearm                             restart the waiter of every unclaimed wait that has none
  mcp-add (<url> | --connection C | --error-file PATH|-) --room R --reply-to E --task T
        (--owner O | --owner-from-task) (--request TEXT | --request-file PATH|-)
                                    any remote MCP server: registers a pending platform connection (or
                                    reuses one by id, slug or host, or the one a gateway answer names),
                                    arms the same wait as `card` and prints "message", a Connect card
                                    that names the connection only by id; owner's checked DM only
  mcp-status [id|slug|host]         the owner's MCP connections (id, slug, host, status, auth kind)

Output is one JSON object on stdout. Exit codes: 0 ok; 1 a negative answer (no
exact match, not every app connected, nothing claimed, the account not the
wait's or unknown); 2 a setup problem to relay, not retry (not signed in,
connectors disabled, unknown app, too many apps, bad arguments, not the owner's
own AG2 Space task, cloud unreachable).

A wait is `<workspace>/state/connect-waits/<wait-id>.json`. Claiming it is a
rename to `<wait-id>.claimed`, so exactly one of the waiter, the deadline,
`claim` and a superseding `await` wins, and only the winner acts. The claimed
record keeps who claimed it and when, so `claim` and `status` can report that a
room's request is already answered or being answered. The waiter writes one
resume task, `tasks/task-connect-<wait-id>.txt`, which the core processes like
any other. Only a live owner-tier AG2 Space task can record a wait, and one task
has at most one wait per room. A wait whose AG2 Cloud account is unknown never
answers with data (outcome `unverified`), and waits of different accounts are
never merged; a `connected` resume runs `verify-account` and `claim` reports each
wait's account verdict, because the account signed in, or the one the running
core's station was started for, may no longer be the wait's.

A private card is the owner-only face of a wait asked from a room with other
people: one record in `<workspace>/state/connect-cards.json`, which the desktop
client reads over the engine's loopback media route and draws inside the "Only
visible to you" card under message `reply_to`. It never becomes a Matrix event,
so no other member of the room receives it. The record carries the apps, the
lines the agent says about connecting and the wait's status; never the request.

A switch wait (`await --switch`) is the owner moving an app to another account.
Every sign-in makes a new connection row in the cloud, so the wait records, at
arm time and before any card exists, the ids of the app's active connections
(`marker["switch"]`), and it is ready only once every app has an active
connection that is not one of those. An owner who says "done" before switching
is told it is not switched yet, never answered with the old account. A switch
wait is never merged with a plain one: each kind's resume says something else.

`<workspace>/state/connect-cache.json` keeps the last connections read and the
last catalog lookups for CACHE_TTL_S. Only the read commands (`find`, `status`,
`card`) and the connect-apps precheck hook read it: a card drawn from a
30-second-old view is right often enough, and it saves a round trip per turn.
`claim`, `verify-account`, the waiter and the `--switch` baseline never do:
each of those decides whether an owner's request runs against an account, so
each reads the cloud itself.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import functools
import json
import math
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

SCRIPT_PATH = Path(__file__).resolve()
REPO_ROOT = SCRIPT_PATH.parents[3]
sys.path.insert(0, str(REPO_ROOT / "src"))
import cloud_auth  # noqa: E402
import local_task_protocol as ltp  # noqa: E402

from station_stamp import read_station_stamp  # noqa: E402
from task_body_guard import confine_user_content, header_safe_value  # noqa: E402
from watched_tasks import file_only_read  # noqa: E402

EXIT_OK, EXIT_NO, EXIT_SETUP = 0, 1, 2
WAIT_S = 30 * 60
POLL_S = 3.0
# A wait whose deadline passed this long ago is dropped silently: an answer or
# a timeout note hours later (a Mac that slept through it) reads as a glitch.
STALE_GRACE_S = 6 * 3600
PRUNE_S = 7 * 86400
# A wait claimed this recently is reported by `claim` and `status`, so an owner's "done"
# right after the waiter fired is not answered a second time.
RECENT_S = WAIT_S
MAX_TOOLKITS = 5
MAX_REQUEST_CHARS = 500
MAX_REQUEST_READ = 64 * 1024
# Pauses between the tries of reading the account a new wait is made under.
ACCOUNT_RETRY_S = (0.5, 1.0)
SLUG_RE = re.compile(r"^[a-z0-9_]{1,64}\Z")
# Platform MCP connections: ids are UUIDs, slugs are the gateway's `mcp-<slug>` names.
MCP_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
MCP_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}\Z")
MAX_MCP = 3
MAX_URL_CHARS = 2048
WAIT_ID_RE = re.compile(r"^[0-9]{13}-[0-9a-f]{8}\Z")
# Room ids from room version 12 carry no ":server" part.
ROOM_RE = re.compile(r"^!\S{1,255}\Z")
MXID_RE = re.compile(r"^@[^\s:]+:[^\s]+\Z")
TOKEN_RE = re.compile(r"^\S{1,255}\Z")
RESUME_SOURCE = "connector-resume"
ORIGIN_SOURCE = "ag2space"
# claimed_by values whose request is answered (or the owner told why not).
WAITER_OUTCOMES = ("connected", "timeout", "user_changed", "unverified")
RESUMED_BY = WAITER_OUTCOMES + ("claim",)
CLAIM_KEYS = ("claimed_by", "claimed_at")
# Private cards: the line cap keeps a runaway loop from growing the card; the text cap matches the client's.
CARDS_VERSION = 1
MAX_CARD_LINES = 20
MAX_LINE_CHARS = 300
MAX_AWAIT_LINES = 3
CARD_PRUNE_S = 86400
# claimed_by -> the card's status. `invalid` leaves the card as it was: there is no wait to describe.
CARD_STATUS = {"connected": "connected", "timeout": "timeout", "user_changed": "user_changed",
               "unverified": "unverified", "claim": "claimed", "superseded": "superseded", "expired": "expired"}
# The read cache: connections and catalog lookups this old are served from disk (see the module doc).
CACHE_NAME = "connect-cache.json"
CACHE_TTL_S = 30.0
CACHE_MAX_QUERIES = 50
# Commands that may read the cache; every other command reads the cloud itself.
CACHED_COMMANDS = frozenset(("find", "status", "card"))
INTEGRATIONS_HINT = "open Settings → Integrations"


class Setup(Exception):
    """A problem the owner or the agent has to fix; exit 2."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code


# --------------------------------------------------------------------------- read cache


def cache_path(ws: Path) -> Path:
    return ws / "state" / CACHE_NAME


def _finite(x: Any) -> float | None:
    """A timestamp out of a mutable state file, or None: never arithmetic on a raw value."""
    return x if isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) else None


def cache_fresh(entry: Any, now: float, ttl: float = CACHE_TTL_S) -> bool:
    """Within ttl, and not more than ttl in the future: a skewed clock must not freeze a stale view."""
    ts = _finite(entry.get("value_ts")) if isinstance(entry, dict) else None
    if ts is None:
        return False
    age = now - ts
    return -ttl <= age < ttl


def _write_json_atomic(path: Path, data: dict) -> None:
    """A unique staging name per writer: two processes may cache at once, and a shared `.tmp`
    would let one publish the other's half-written bytes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f"{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


class ConnectCache:
    """The on-disk read cache. Reads of a torn or foreign file are misses; a failed write is lost,
    never an error: the cloud answer already in hand is what the caller uses."""

    def __init__(self, ws: Path, now: Callable[[], float] = time.time, ttl: float = CACHE_TTL_S) -> None:
        self.path = cache_path(ws)
        self.now = now
        self.ttl = ttl

    def _load(self) -> dict:
        data = _read_json(self.path)
        return data if isinstance(data, dict) and data.get("version") == 1 else {"version": 1}

    def _store(self, data: dict) -> None:
        try:
            _write_json_atomic(self.path, data)
        except OSError as exc:
            print(f"connect-apps: read cache not written: {exc}", file=sys.stderr)

    def connections(self) -> list | None:
        entry = self._load().get("connectors")
        if not cache_fresh(entry, self.now(), self.ttl) or not isinstance(entry.get("connections"), list):
            return None
        return entry["connections"]

    def put_connections(self, rows: list) -> None:
        data = self._load()
        # `active` is the derived view the precheck hook reads, so it never re-derives the status rule.
        data["connectors"] = {"value_ts": self.now(), "connections": rows, "active": sorted(active_by_toolkit(rows))}
        self._store(data)

    def catalog(self, query: str) -> list | None:
        entry = (self._load().get("catalog") or {}).get(query)
        if not cache_fresh(entry, self.now(), self.ttl) or not isinstance(entry.get("items"), list):
            return None
        return entry["items"]

    def put_catalog(self, query: str, items: list) -> None:
        data = self._load()
        catalog = data.get("catalog") if isinstance(data.get("catalog"), dict) else {}
        catalog[query] = {"value_ts": self.now(), "items": items}
        if len(catalog) > CACHE_MAX_QUERIES:
            by_age = sorted(catalog, key=lambda q: _finite(catalog[q].get("value_ts")) or 0 if isinstance(catalog[q], dict) else 0)
            for q in by_age[: len(catalog) - CACHE_MAX_QUERIES]:
                catalog.pop(q, None)
        data["catalog"] = catalog
        self._store(data)


# --------------------------------------------------------------------------- cloud


class Cloud:
    """The owner's cloud session. Auth is re-read while missing, so a waiter
    started before a sign-in picks the session up once it exists.

    `cache` is attached by main() for CACHED_COMMANDS only, and a read goes through it only
    when the caller says `cached=True`: both must hold, so a decision path cannot be served a
    stale view by accident."""

    def __init__(
        self,
        workspace: Path,
        read_auth: Callable[[Path], tuple] = cloud_auth.read_cloud_auth,
        request: Callable[..., Any] = cloud_auth.cloud_request,
    ) -> None:
        self.workspace = workspace
        self._read_auth = read_auth
        self._request = request
        self.base: str | None = None
        self.token: str | None = None
        self.cache: ConnectCache | None = None
        self.refused: Any = None

    def signed_in(self) -> bool:
        if not self.token:
            auth = self._read_auth(self.workspace)
            self.base, self.token = auth
            self.refused = auth if getattr(auth, "refused", None) else None
        return bool(self.token)

    def not_signed_in(self) -> Exception:
        """What to raise when signed_in() is False: wrong_account for another account than the
        desktop stamped, a retriable CloudError when /api/me was unreachable, else not_signed_in."""
        r = self.refused
        if r is None:
            return Setup("not_signed_in", "Not signed in to AG2 Cloud: sign in from the desktop app.")
        if r.refused == "account_changed":
            return Setup("wrong_account", cloud_auth.refusal_message(r))
        return cloud_auth.CloudError(0, "account_unverified", cloud_auth.refusal_message(r))

    def get(self, path: str) -> dict:
        if not self.signed_in():
            raise self.not_signed_in()
        try:
            data = self._request(self.base or cloud_auth.DEFAULT_CLOUD_ORIGIN, self.token, "GET", path)
        except cloud_auth.CloudError as exc:
            if exc.status == 401:
                self.token = None
            raise
        except (OSError, ValueError) as exc:
            # cloud_request leaves errors raised while reading a response (a reset, a read timeout) unwrapped.
            raise cloud_auth.CloudError(0, "network", str(exc)) from None
        return data if isinstance(data, dict) else {}

    def post(self, path: str, body: dict | None = None) -> dict:
        """One authenticated POST; the same error mapping as `get`."""
        if not self.signed_in():
            raise self.not_signed_in()
        try:
            data = self._request(self.base or cloud_auth.DEFAULT_CLOUD_ORIGIN, self.token, "POST", path, body or {})
        except cloud_auth.CloudError as exc:
            if exc.status == 401:
                self.token = None
            raise
        except (OSError, ValueError) as exc:
            raise cloud_auth.CloudError(0, "network", str(exc)) from None
        return data if isinstance(data, dict) else {}

    def user_id(self) -> str | None:
        """The signed-in account's id, with auth re-read so a sign-in as someone else is seen."""
        self.token = None
        return str(self.get("/api/me").get("id") or "") or None

    def connection_rows(self, *, cached: bool = False) -> list:
        """The owner's connection rows. cached=True serves a fresh cache entry and fills the cache
        after a cloud read; the default never touches the cache file."""
        if cached and self.cache is not None:
            rows = self.cache.connections()
            if rows is not None:
                return rows
        rows = self.get("/api/connectors").get("connections") or []
        if cached and self.cache is not None:
            self.cache.put_connections(rows)
        return rows

    def mcp_connections(self) -> list[dict]:
        """The owner's platform MCP connections; never a credential (the cloud sends none)."""
        rows = self.get("/api/mcp-connections").get("connections") or []
        return [r for r in rows if isinstance(r, dict)]

    def mcp_connection(self, connection_id: str) -> dict | None:
        if not MCP_ID_RE.match(connection_id):
            return None
        try:
            row = self.get(f"/api/mcp-connections/{connection_id}").get("connection")
        except cloud_auth.CloudError as exc:
            if exc.status == 404:
                return None
            raise
        return row if isinstance(row, dict) else None

    def active_mcp(self) -> set[str]:
        return {str(r.get("id")) for r in self.mcp_connections() if str(r.get("status") or "") == "active"}

    def active_connections(self) -> dict[str, set[str]]:
        """Lowercased toolkit -> the ids of its active connections, from one uncached read (the
        waiter, `claim` and the `--switch` baseline decide on it). A toolkit whose active rows
        carry no id still appears, with no ids."""
        return active_by_toolkit(self.connection_rows())

    def active_toolkits(self) -> set[str]:
        return set(self.active_connections())

    def connector_search(self, query: str, *, cached: bool = False) -> list[dict]:
        if cached and self.cache is not None:
            items = self.cache.catalog(query)
            if items is not None:
                return items
        # q is a substring filter over slug, name and description, so a slug needs a wide page.
        data = self.get(f"/api/station/catalog?kind=connector&limit=100&q={urllib.parse.quote(query)}")
        if not (data.get("enabledKinds") or {}).get("connector", True):
            raise Setup("connectors_disabled", "Connected apps are not enabled on this AG2 Cloud.")
        items = [i for i in data.get("items") or [] if isinstance(i, dict)]
        if cached and self.cache is not None:
            self.cache.put_catalog(query, items)
        return items


def active_by_toolkit(rows: Any) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict) or str(r.get("status") or "").lower() != "active":
            continue
        ids = out.setdefault(str(r.get("toolkit") or "").lower(), set())
        if isinstance(r.get("id"), str) and r["id"]:
            ids.add(r["id"])
    return out


def mcp_key(connection_id: str) -> str:
    """An MCP connection's key in the connected view, beside the toolkit slugs."""
    return f"mcp:{connection_id}"


def wait_ready(marker: dict, conns: dict[str, set[str]]) -> bool:
    """Is every app of the wait there? A plain wait needs each app (and MCP connection) active; a
    switch wait needs each app to have an active connection that was not active when the wait was made."""
    slugs = [str(x.get("slug")) for x in marker.get("toolkits") or [] if isinstance(x, dict)]
    slugs += [mcp_key(str(x.get("connection_id"))) for x in marker.get("mcp") or [] if isinstance(x, dict)]
    if not slugs:
        return False
    baseline = marker.get("switch")
    if not baseline:
        return all(s in conns for s in slugs)
    return all(conns.get(s, set()) - set(baseline.get(s) or []) for s in slugs)


def active_for(cloud: "Cloud", markers: list[dict]) -> dict[str, set[str]]:
    """One /api/connectors read for these waits (the ids only when a switch wait needs them), plus one
    /api/mcp-connections read when a wait is for an MCP server."""
    out: dict[str, set[str]] = {}
    if any(m.get("toolkits") for m in markers):
        out = cloud.active_connections() if any(m.get("switch") for m in markers) \
            else {s: set() for s in cloud.active_toolkits()}
    if any(m.get("mcp") for m in markers):
        out.update({mcp_key(i): set() for i in cloud.active_mcp()})
    return out


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def app_row(item: dict) -> dict:
    return {
        "toolkit": item.get("slug"),
        "name": item.get("name") or item.get("slug"),
        "icon_url": item.get("iconUrl"),
        "connected": bool(item.get("acquired")),
        "auth_mode": item.get("authMode"),
        "coming_soon": bool(item.get("comingSoon")),
    }


def exact_app(items: list[dict], query: str) -> dict | None:
    """The item whose slug is the query (spaces and case ignored), else whose name is."""
    want = _norm(query)
    for key in ("slug", "name"):
        for item in items:
            if want and _norm(str(item.get(key) or "")) == want:
                return item
    return None


def join_names(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


# --------------------------------------------------------------------------- wait files


def waits_dir(ws: Path) -> Path:
    return ws / "state" / "connect-waits"


def marker_path(ws: Path, wait_id: str) -> Path:
    return waits_dir(ws) / f"{wait_id}.json"


def claimed_path(ws: Path, wait_id: str) -> Path:
    return waits_dir(ws) / f"{wait_id}.claimed"


def lock_path(ws: Path, wait_id: str) -> Path:
    return waits_dir(ws) / f"{wait_id}.lock"


def now_iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    os.replace(tmp, path)


def read_marker(ws: Path, wait_id: str) -> dict | None:
    """The unclaimed marker, or None once it is claimed. Raises ValueError when unreadable."""
    try:
        data = json.loads(marker_path(ws, wait_id).read_text())
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(str(exc)) from None
    if not _valid_marker(data, wait_id):
        raise ValueError(f"malformed wait marker {wait_id}")
    return data


def _valid_marker(data: Any, wait_id: str) -> bool:
    if not isinstance(data, dict) or data.get("wait_id") != wait_id:
        return False
    toolkits = data.get("toolkits")
    switch = data.get("switch")
    mcp = data.get("mcp")
    mcp_ok = mcp is None or (isinstance(mcp, list) and 1 <= len(mcp) <= MAX_MCP and not switch and all(
        isinstance(m, dict) and MCP_ID_RE.match(str(m.get("connection_id") or "")) and isinstance(m.get("host"), str)
        for m in mcp))
    return (
        all(isinstance(data.get(k), str) and data[k] for k in ("room", "reply_to", "task", "owner"))
        and (switch is None or (isinstance(switch, dict) and all(
            isinstance(v, list) and all(isinstance(i, str) for i in v) for v in switch.values())))
        and isinstance(data.get("deadline"), (int, float))
        and isinstance(toolkits, list)
        and mcp_ok
        and (bool(toolkits) or bool(mcp))
        and all(isinstance(t, dict) and SLUG_RE.match(str(t.get("slug") or "")) for t in toolkits)
    )


def list_markers(ws: Path) -> list[dict]:
    out = []
    d = waits_dir(ws)
    if not d.is_dir():
        return out
    for p in sorted(d.glob("*.json")):
        if not WAIT_ID_RE.match(p.stem):
            continue
        try:
            marker = read_marker(ws, p.stem)
        except ValueError:
            continue
        if marker is not None:
            out.append(marker)
    return out


def write_marker(ws: Path, marker: dict) -> Path:
    waits_dir(ws).mkdir(parents=True, exist_ok=True)
    final = marker_path(ws, marker["wait_id"])
    _write_json(final, marker)
    return final


def claim(ws: Path, wait_id: str, by: str = "claim", at: float | None = None) -> dict | None:
    """Atomically take the wait. The claimed record, stamped with who took it and when,
    or None when someone else won."""
    try:
        os.rename(marker_path(ws, wait_id), claimed_path(ws, wait_id))
    except FileNotFoundError:
        return None
    data = _read_json(claimed_path(ws, wait_id))
    if not _valid_marker(data, wait_id):
        return {"wait_id": wait_id, "invalid": True}
    record = {**data, "claimed_by": by, "claimed_at": time.time() if at is None else at}
    try:
        _write_json(claimed_path(ws, wait_id), record)
    except OSError:
        pass  # the rename already decided the claim; only its report is lost
    if data.get("private") and by in CARD_STATUS:
        set_card(ws, wait_id, status=CARD_STATUS[by], at=record["claimed_at"])
    return record


def release(ws: Path, record: dict) -> bool:
    """Undo a claim whose resume task could not be written, so the next poll or `rearm` retries."""
    wait_id = record["wait_id"]
    try:
        _write_json(claimed_path(ws, wait_id), {k: v for k, v in record.items() if k not in CLAIM_KEYS})
    except OSError:
        pass
    try:
        os.rename(claimed_path(ws, wait_id), marker_path(ws, wait_id))
    except OSError:
        return False
    if record.get("private"):
        set_card(ws, wait_id, status="waiting")
    return True


def summary(marker: dict) -> dict:
    keys = ("wait_id", "toolkits", "room", "reply_to", "request", "task", "owner", "deadline_at")
    return {**{k: marker.get(k) for k in keys}, "private": bool(marker.get("private")),
            "switch": bool(marker.get("switch")), "mcp": marker.get("mcp") or []}


def wait_names(marker: dict) -> list[str]:
    """What the wait is for, as the owner reads it: each app's name, then each MCP server's host."""
    names = [str(t.get("name") or t.get("slug")) for t in marker.get("toolkits") or [] if isinstance(t, dict)]
    return names + [str(m.get("host")) for m in marker.get("mcp") or [] if isinstance(m, dict)]


# --------------------------------------------------------------------------- private cards


def cards_path(ws: Path) -> Path:
    return ws / "state" / "connect-cards.json"


@contextlib.contextmanager
def cards_locked(ws: Path):
    """Every reader-modifier-writer of the cards file holds this, so the waiter, `claim`, `await`
    and `note` never lose each other's change. Blocking: each hold is one small rewrite."""
    path = cards_path(ws)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name("connect-cards.lock"), "a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield path


def _valid_card(card: Any) -> bool:
    return (
        isinstance(card, dict)
        and isinstance(card.get("id"), str) and bool(WAIT_ID_RE.match(card["id"]))
        and isinstance(card.get("room"), str) and bool(ROOM_RE.match(card["room"]))
        and isinstance(card.get("event"), str) and bool(TOKEN_RE.match(card["event"]))
        and isinstance(card.get("for"), str) and bool(MXID_RE.match(card["for"]))
        and isinstance(card.get("toolkits"), list)
        and isinstance(card.get("lines"), list)
    )


def read_cards(ws: Path) -> list[dict]:
    """The valid cards on disk; a missing, torn or foreign file reads as none, and is rebuilt on write."""
    data = _read_json(cards_path(ws))
    cards = data.get("cards") if isinstance(data, dict) else None
    return [c for c in cards if _valid_card(c)] if isinstance(cards, list) else []


def _write_cards(path: Path, cards: list[dict]) -> None:
    _write_json(path, {"version": CARDS_VERSION, "cards": cards})


def _card_line(text: str, at: float) -> dict:
    return {"ts": round(at, 3), "text": " ".join(str(text).split())[:MAX_LINE_CHARS]}


def put_card(ws: Path, marker: dict, lines: list[str], at: float, into_of: list[str] | None = None,
             mode: str | None = None) -> None:
    """Write (or replace) the wait's card; the cards of the waits it absorbed point at it.
    mode "switch" makes the client draw Switch account instead of Connect."""
    card = {
        "id": marker["wait_id"],
        "room": marker["room"],
        "event": marker["reply_to"],
        "for": marker["owner"],
        "toolkits": [{"slug": t["slug"], "name": t.get("name") or t["slug"]} for t in marker["toolkits"]],
        "lines": [_card_line(x, at) for x in lines if str(x).strip()][:MAX_CARD_LINES],
        "status": "waiting",
        "created": round(at, 3),
        "updated": round(at, 3),
    }
    if mode == "switch":
        card["mode"] = "switch"
    with cards_locked(ws) as path:
        cards = [c for c in read_cards(ws) if c["id"] != card["id"]]
        for c in cards:
            if c["id"] in (into_of or []):
                c.update(status="superseded", into=card["id"], updated=round(at, 3))
        _write_cards(path, cards + [card])


def set_card(ws: Path, wait_id: str, status: str | None = None, line: str | None = None,
             at: float | None = None) -> dict | None:
    """Update the wait's card: its status, one more line, or both. None when it has no card."""
    at = time.time() if at is None else at
    try:
        with cards_locked(ws) as path:
            cards = read_cards(ws)
            card = next((c for c in cards if c["id"] == wait_id), None)
            if card is None:
                return None
            if status:
                card["status"] = status
                if status == "waiting":
                    card.pop("into", None)  # a released merge gives the card back its own wait
            if line and line.strip():
                card["lines"] = (card["lines"] + [_card_line(line, at)])[-MAX_CARD_LINES:]
            card["updated"] = round(at, 3)
            _write_cards(path, cards)
            return card
    except OSError as exc:
        # A card that could not be updated must never cost the claim or the resume.
        print(f"connect-apps: private card {wait_id} not updated: {exc}", file=sys.stderr)
        return None


def prune_cards(ws: Path, now: float) -> int:
    """Drop cards whose wait is no longer pending and that nothing touched for a day."""
    if not cards_path(ws).exists():
        return 0
    with cards_locked(ws) as path:
        cards = read_cards(ws)
        keep = [c for c in cards
                if marker_path(ws, c["id"]).exists() or now - float(c.get("updated") or 0) < CARD_PRUNE_S]
        if len(keep) != len(cards):
            _write_cards(path, keep)
        return len(cards) - len(keep)


def resumed_summary(ws: Path, record: dict) -> dict:
    by = record.get("claimed_by")
    task = f"task-connect-{record['wait_id']}" if by in WAITER_OUTCOMES else None
    return {
        **summary(record),
        "claimed_by": by,
        "claimed_at": now_iso(float(record.get("claimed_at") or 0)),
        "resume_task": task,
        "resume_pending": task is not None and (ws / "tasks" / f"{task}.txt").exists(),
    }


def recent_claims(ws: Path, room: str | None, now: float) -> list[dict]:
    """Waits (of `room`, or every room) claimed in the last RECENT_S whose request is
    answered or being answered."""
    out: list[dict] = []
    d = waits_dir(ws)
    if not d.is_dir():
        return out
    for p in sorted(d.glob("*.claimed")):
        data = _read_json(p) if WAIT_ID_RE.match(p.stem) else None
        if not _valid_marker(data, p.stem) or (room is not None and data.get("room") != room):
            continue
        at = data.get("claimed_at")
        if data.get("claimed_by") in RESUMED_BY and isinstance(at, (int, float)) and now - at < RECENT_S:
            out.append(resumed_summary(ws, data))
    return out


def _header_values(text: str, key: str) -> list[str]:
    prefix = f"{key}:"
    return [ln[len(prefix):].strip() for ln in text.splitlines() if ln.startswith(prefix)]


def origin_owner(ws: Path, task: str) -> str:
    """The owner mxid of `task` when it is a live owner-tier, non-collaborator AG2 Space task.
    Anything else raises not_owner_task: only the owner's own request may arm an owner resume."""

    def refuse(why: str) -> Setup:
        return Setup("not_owner_task", f"{task} {why}: connect waits are only for the owner's own AG2 Space requests.")

    try:
        text = (ws / "tasks" / f"{task}.txt").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise refuse("is not a live task in this workspace") from None
    above_body = ltp.parse_task_headers(text).headers
    if above_body.get("id") != task:
        raise refuse("does not carry its own id")
    # The gateway writes source above the body and one-lines every value; any other
    # header line anywhere in the file counts against the task, never for it.
    if above_body.get("source") != ORIGIN_SOURCE or set(_header_values(text, "source")) != {ORIGIN_SOURCE}:
        raise refuse("is not from AG2 Space")
    if _header_values(text, "collaborator"):
        raise refuse("is a collaborator task")
    if file_only_read(ws / "tasks" / f"{task}.txt") is not False:
        raise refuse("is a message this agent only reads")
    tiers = {ltp.canonical_access_tier(v) for v in _header_values(text, "access_tier")}
    if tiers != {"owner"}:
        raise refuse("is not owner tier")
    users = set(_header_values(text, "user_id"))
    if len(users) != 1 or not MXID_RE.match(next(iter(users))):
        raise refuse("has no single user_id")
    try:
        import task_envelope  # noqa: PLC0415

        verdict = task_envelope.verify_text(text, ws).get("verdict")
    except Exception:  # noqa: BLE001 — an unverifiable stamp is soak-mode telemetry, not a refusal
        verdict = None
    if verdict == "invalid":
        raise refuse("has an envelope stamp that does not verify")
    return next(iter(users))


def acquire_lock(ws: Path, wait_id: str):
    """An exclusive, non-blocking hold on the wait's lock file; None when a live waiter has it."""
    waits_dir(ws).mkdir(parents=True, exist_ok=True)
    fh = open(lock_path(ws, wait_id), "a+")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def waiter_alive(ws: Path, wait_id: str) -> bool:
    fh = acquire_lock(ws, wait_id)
    if fh is None:
        return True
    fh.close()
    return False


# --------------------------------------------------------------------------- resume task


def resume_text(marker: dict, outcome: str) -> str:
    if marker.get("private"):
        return private_resume_text(marker, outcome)
    names = wait_names(marker)
    apps = join_names(names)
    wait_id, room, reply_to = marker["wait_id"], marker["room"], marker["reply_to"]
    origin = f"(wait {wait_id}, from task {marker['task']})"
    request = header_safe_value(marker.get("request") or "")
    is_are = "is" if len(names) == 1 else "are"
    switch = bool(marker.get("switch"))
    slugs = " ".join(str(t.get("slug")) for t in marker.get("toolkits") or [])
    if outcome == "connected" and switch:
        text = (
            f"{apps} {is_are} now signed in with the new account {origin}. "
            f'Redo the owner\'s earlier request "{request}" in room {room} (reply_to {reply_to}). '
            f"First run the connect-apps helper: connectors.py verify-account {wait_id}. Only if it exits 0, "
            "do the request: when it was only to switch the account, read the new account's label with "
            f"connectors.py status {slugs} (connections, accountLabel) and say \"{apps} {is_are} now signed in "
            "as <label>\"; otherwise get the data with composio_exec. Post it with room.message.send "
            f"(operation_id {wait_id}:answer). Otherwise share no data: tell the owner you didn't check "
            f"their {apps} because a different or unconfirmed AG2 Cloud account is signed in now, and to "
            f"ask again once the right account is (room.message.send, operation_id {wait_id}:account). "
            "Either way write the result [no-send]. Follow the connect-apps skill, Resume."
        )
    elif outcome == "connected":
        text = (
            f"{apps} {is_are} now connected {origin}. "
            f'Answer the owner\'s earlier request "{request}" in room {room} (reply_to {reply_to}). '
            f"First run the connect-apps helper: connectors.py verify-account {wait_id}. Only if it exits 0, "
            f"{fetch_hint(marker)} and post the answer with room.message.send "
            f"(operation_id {wait_id}:answer). Otherwise share no data: tell the owner you didn't check "
            f"their {apps} because a different or unconfirmed AG2 Cloud account is signed in now, and to "
            f"ask again once the right account is (room.message.send, operation_id {wait_id}:account). "
            "Either way write the result [no-send]. Follow the connect-apps skill, Resume."
        )
    elif outcome == "unverified":
        text = (
            f"{apps} {is_are} now connected {origin}, but the AG2 Cloud account this wait was made under "
            f'could not be confirmed, so the owner\'s earlier request "{request}" was not answered. '
            f"In room {room} (reply_to {reply_to}), tell the owner {apps} {is_are} connected now but you "
            "couldn't confirm which AG2 Cloud account asked, so you didn't check it: ask again to get the "
            f"answer. Post it with room.message.send (operation_id {wait_id}:unverified), then write the "
            "result [no-send]. Share no data from any app. Follow the connect-apps skill, Resume."
        )
    elif outcome == "user_changed":
        text = (
            f"While waiting for {apps} {origin}, the AG2 Cloud account signed in on this Mac changed, "
            f'so the owner\'s earlier request "{request}" was not answered. In room {room} '
            f"(reply_to {reply_to}), tell the owner you didn't check their {apps} because a different "
            "AG2 Cloud account is signed in now, and to ask again once the right account is. "
            f"Post it with room.message.send (operation_id {wait_id}:account), then write the result "
            "[no-send]. Share no data from the new account. Follow the connect-apps skill, Resume."
        )
    elif switch:
        text = (
            f"Switching {apps} to another account didn't finish within {WAIT_S // 60} minutes {origin}. "
            f'The owner\'s earlier request was "{request}". In room {room} (reply_to {reply_to}), '
            "tell the owner it timed out: tap Switch account again and tell me once it's done. "
            f"Post it with room.message.send (operation_id {wait_id}:timeout), then write the result "
            "[no-send]. Follow the connect-apps skill, Resume."
        )
    else:
        text = (
            f"Connecting {apps} did not finish within {WAIT_S // 60} minutes {origin}. "
            f'The owner\'s earlier request was "{request}". In room {room} (reply_to {reply_to}), '
            "tell the owner it timed out: tap Connect on the card again and tell me once it's connected. "
            f"Post it with room.message.send (operation_id {wait_id}:timeout), then write the result "
            "[no-send]. Follow the connect-apps skill, Resume."
        )
    return confine_user_content(text)


def fetch_hint(marker: dict) -> str:
    """How a resumed request gets its data: composio_exec for apps, the gateway's mcp-<slug> tools for MCP servers."""
    parts = []
    if marker.get("toolkits"):
        parts.append("get the data with composio_exec")
    for m in marker.get("mcp") or []:
        slug = str(m.get("slug") or "")
        parts.append(f'use {m.get("host")} through station_find {{"tool": "mcp-{slug}"}} and station_call'
                     if MCP_SLUG_RE.match(slug) else f"use {m.get('host')} through station_find and station_call")
    return "; ".join(parts) or "get the data"


def private_resume_text(marker: dict, outcome: str) -> str:
    """The resume of a wait asked from a room with other people: everything about connecting goes to
    the owner's private card (`note`), never to the room; only the answer itself is posted there."""
    names = [str(t.get("name") or t.get("slug")) for t in marker.get("toolkits") or []]
    apps = join_names(names)
    wait_id, room, reply_to = marker["wait_id"], marker["room"], marker["reply_to"]
    origin = f"(wait {wait_id}, from task {marker['task']}, private card)"
    request = header_safe_value(marker.get("request") or "")
    is_are = "is" if len(names) == 1 else "are"
    note = f"connectors.py note {wait_id}"
    private = (
        "This wait was asked from a room with other people, so anything about connecting, sign-in or "
        f"accounts goes only to the owner's private card with `{note} \"<text>\"`, never to the room or the DM. "
    )
    switch = bool(marker.get("switch"))
    slugs = " ".join(str(t.get("slug")) for t in marker.get("toolkits") or [])
    if outcome == "connected" and switch:
        text = (
            f"{apps} {is_are} now signed in with the new account {origin}. {private}"
            f"First run the connect-apps helper: connectors.py verify-account {wait_id}. If it exits 0, "
            f"read the new account's label with connectors.py status {slugs} (connections, accountLabel). "
            f'When the owner\'s earlier request "{request}" was only to switch the account, add the note '
            f'"{apps} {is_are} now signed in as <label>." and post nothing in the room. Otherwise add the note '
            f'"{apps} {is_are} now signed in as <label>. On it." and redo the request: get it done with '
            f"composio_exec and reply in room {room} with room.message.send (reply_to {reply_to}, operation_id "
            f"{wait_id}:answer), except that private content (mail, calendar events, files, messages, "
            "contacts) goes to the owner's DM with only a one-line pointer in the room, as the connect-apps "
            "skill says. Any other exit: share no data and post nothing in the room; add the note that you "
            f"didn't use their {apps} because a different or unconfirmed AG2 Cloud account is signed in now, "
            "and to ask again once the right account is. "
            "Either way write the result [no-send]. Follow the connect-apps skill, Resume."
        )
    elif outcome == "connected":
        text = (
            f"{apps} {is_are} now connected {origin}. {private}"
            f"First run the connect-apps helper: connectors.py verify-account {wait_id}. If it exits 0, "
            f'add the note "{apps} {is_are} connected. On it." and do the owner\'s earlier request "{request}": '
            f"get it done with composio_exec and reply in room {room} with room.message.send (reply_to "
            f"{reply_to}, operation_id {wait_id}:answer), except that private content (mail, calendar events, "
            "files, messages, contacts) goes to the owner's DM with only a one-line pointer in the room, as "
            "the connect-apps skill says. Any other exit: share no data and post nothing in the room; add the "
            f"note that you didn't use their {apps} because a different or unconfirmed AG2 Cloud account is "
            "signed in now, and to ask again once the right account is. "
            "Either way write the result [no-send]. Follow the connect-apps skill, Resume."
        )
    elif outcome == "unverified":
        text = (
            f"{apps} {is_are} now connected {origin}, but the AG2 Cloud account this wait was made under "
            f'could not be confirmed, so the owner\'s earlier request "{request}" was not done. {private}'
            f"Add the note that {apps} {is_are} connected now but you couldn't confirm which AG2 Cloud account "
            "asked, so you didn't use it: ask again to get it done. Post nothing in the room, share no data, "
            "and write the result [no-send]. Follow the connect-apps skill, Resume."
        )
    elif outcome == "user_changed":
        text = (
            f"While waiting for {apps} {origin}, the AG2 Cloud account signed in on this Mac changed, "
            f'so the owner\'s earlier request "{request}" was not done. {private}'
            f"Add the note that you didn't use their {apps} because a different AG2 Cloud account is signed in "
            "now, and to ask again once the right account is. Post nothing in the room, share no data from the "
            "new account, and write the result [no-send]. Follow the connect-apps skill, Resume."
        )
    elif switch:
        text = (
            f"Switching {apps} to another account didn't finish within {WAIT_S // 60} minutes {origin}. "
            f'The owner\'s earlier request was "{request}". {private}'
            "Add the note that it timed out: tap Switch account again and ask me once it's done. Post nothing "
            "in the room and write the result [no-send]. Follow the connect-apps skill, Resume."
        )
    else:
        text = (
            f"Connecting {apps} did not finish within {WAIT_S // 60} minutes {origin}. "
            f'The owner\'s earlier request was "{request}". {private}'
            "Add the note that it timed out: tap Connect again and ask me once it's connected. Post nothing in "
            "the room and write the result [no-send]. Follow the connect-apps skill, Resume."
        )
    return confine_user_content(text)


def _stamp(text: str, ws: Path) -> str:
    try:
        import task_envelope  # noqa: PLC0415

        return task_envelope.stamp_text(text, ws)
    except Exception:  # noqa: BLE001 — a stamping error costs the stamp, never the task
        return text


def write_resume_task(ws: Path, marker: dict, outcome: str, now: float) -> Path:
    task_id = f"task-connect-{marker['wait_id']}"
    headers = [
        ("id", task_id),
        ("timestamp", now_iso(now)),
        ("source", RESUME_SOURCE),
        ("interaction_type", "message"),
        ("channel_id", header_safe_value(marker["room"])),
        ("user_id", header_safe_value(marker["owner"])),
        ("access_tier", "owner"),
        ("priority", "normal"),
    ]
    ltp.set_task_stamper(lambda text: _stamp(text, ws))
    try:
        return ltp.write_task_file(ws / "tasks", task_id, headers, resume_text(marker, outcome))
    finally:
        ltp.set_task_stamper(None)


# --------------------------------------------------------------------------- waiter


def account_outcome(cloud: Cloud, marker: dict) -> str | None:
    """connected when the signed-in account is the one the wait was made under, user_changed
    when it isn't, unverified when the wait never knew its account, None when it can't be checked now."""
    want = marker.get("cloud_user_id")
    if not want:
        return "unverified"
    try:
        current = cloud.user_id()
    except (cloud_auth.CloudError, Setup, OSError, ValueError):
        return None
    if not current:
        return None
    return "connected" if current == want else "user_changed"


def run_waiter(
    ws: Path,
    wait_id: str,
    cloud: Cloud,
    now: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """Poll until every app is active (for a switch wait: active with a new connection) or the
    deadline passes, then claim and
    write the resume task. Returns connected | timeout | user_changed | unverified | expired |
    invalid | claimed_elsewhere | write_failed | busy (another waiter holds the lock)."""
    lock = acquire_lock(ws, wait_id)
    if lock is None:
        return "busy"
    try:
        lock.seek(0)
        lock.truncate()
        lock.write(f"{os.getpid()}\n")
        lock.flush()
        while True:
            try:
                marker = read_marker(ws, wait_id)
            except ValueError:
                return "invalid" if claim(ws, wait_id, "invalid", now()) is not None else "claimed_elsewhere"
            if marker is None:
                return "claimed_elsewhere"
            t = now()
            deadline = float(marker.get("deadline") or 0)
            if t >= deadline + STALE_GRACE_S:
                return "expired" if claim(ws, wait_id, "expired", t) is not None else "claimed_elsewhere"
            try:
                connected = wait_ready(marker, active_for(cloud, [marker]))
            except (cloud_auth.CloudError, Setup, OSError, ValueError):
                connected = False
            outcome = account_outcome(cloud, marker) if connected else None
            if outcome is None and t >= deadline:
                outcome = "timeout"
            if outcome is not None:
                won = claim(ws, wait_id, outcome, now())
                if won is None:
                    return "claimed_elsewhere"
                if won.get("invalid"):
                    return "invalid"
                try:
                    write_resume_task(ws, won, outcome, now())
                    return outcome
                except (OSError, ValueError) as exc:
                    print(f"connect-apps: resume task for {wait_id} not written, retrying: {exc}", file=sys.stderr)
                    if not release(ws, won):
                        return "write_failed"
            sleep(POLL_S)
    finally:
        lock.close()


def spawn_waiter(ws: Path, wait_id: str) -> int:
    """Start a waiter in its own session, so it outlives the core that asked for it."""
    logs = ws / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    with open(logs / "connect-waits.log", "ab") as log:
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPT_PATH), "--workspace", str(ws), "waiter", wait_id],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            cwd=str(ws),
            start_new_session=True,
            close_fds=True,
        )
    return proc.pid


def _try_spawn(spawn: Callable[[Path, str], int], ws: Path, wait_id: str) -> int | None:
    """The waiter's pid, or None when it could not start; the wait stays on disk for `rearm`."""
    try:
        return spawn(ws, wait_id)
    except OSError as exc:
        print(f"connect-apps: could not start the waiter for {wait_id}: {exc}", file=sys.stderr)
        return None


# --------------------------------------------------------------------------- commands


def emit(payload: dict) -> None:
    print(json.dumps(payload, indent=2))


def cmd_find(ws: Path, cloud: Cloud, args: argparse.Namespace, **_: Any) -> int:
    query = " ".join(args.query).strip()
    items = cloud.connector_search(query, cached=True)
    match = exact_app(items, query)
    suggestions = [app_row(i) for i in items if i is not match][:5]
    emit({"match": app_row(match) if match else None, "suggestions": suggestions})
    return EXIT_OK if match else EXIT_NO


def cmd_status(
    ws: Path, cloud: Cloud, args: argparse.Namespace, now: Callable[[], float] = time.time, **_: Any
) -> int:
    rows = cloud.connection_rows(cached=True)
    connections = [
        {"id": r.get("id"), "toolkit": r.get("toolkit"), "name": r.get("name"), "status": r.get("status"),
         "accountLabel": r.get("accountLabel"),
         # The account the agent uses for the app unless a call names another
         # (agent-universe #279). None: the cloud predates the flag.
         "isDefault": r.get("isDefault")}
        for r in rows
        if isinstance(r, dict)
    ]
    active = set(active_by_toolkit(rows))
    wanted = [s.lower() for s in args.slugs]
    room = (args.room or "").strip() or None
    apps = [{"toolkit": s, "connected": s in active} for s in wanted]
    payload = {
        "connections": connections,
        "apps": apps,
        "all_connected": all(a["connected"] for a in apps),
        "pending_waits": [summary(m) for m in list_markers(ws) if room is None or m.get("room") == room],
        "resumed_waits": recent_claims(ws, room, now()),
        "private_cards": [{k: c.get(k) for k in ("id", "event", "status", "toolkits")}
                          for c in read_cards(ws) if room is None or c["room"] == room],
    }
    emit(payload)
    return EXIT_OK if payload["all_connected"] else EXIT_NO


def pick_account(rows: list, toolkit: str, account: str) -> tuple[dict | None, str, list]:
    """The active connection of `toolkit` the owner means by `account`: its id, its label
    (case-insensitive), or a substring of exactly one label. Returns (row, reason, candidates);
    reason is '' on a match, else no_match / ambiguous / none (nothing connected) / no_id (the
    account meant carries no id, so nothing can be posted for it)."""
    active = [r for r in rows if isinstance(r, dict) and str(r.get("toolkit") or "").lower() == toolkit
              and r.get("status") == "active"]
    cands = [{"id": r.get("id"), "accountLabel": r.get("accountLabel"), "isDefault": r.get("isDefault")}
             for r in active]
    if not active:
        return None, "none", cands
    sel = (account or "").strip()
    low = sel.lower()
    match = next((r for r in active if sel and r.get("id") == sel), None)
    if match is None:
        exact = [r for r in active if str(r.get("accountLabel") or "").lower() == low]
        partial = [r for r in active if low and low in str(r.get("accountLabel") or "").lower()]
        if len(exact) == 1:
            match = exact[0]
        elif len(partial) == 1:
            match = partial[0]
        else:
            return None, ("ambiguous" if len(exact) > 1 or len(partial) > 1 else "no_match"), cands
    if not (isinstance(match.get("id"), str) and match["id"].strip()):
        return None, "no_id", cands
    return match, "", cands


def cmd_set_default(ws: Path, cloud: Cloud, args: argparse.Namespace, **_: Any) -> int:
    """Make one of the app's connected accounts the one the agent uses unless told otherwise
    (agent-universe #279, POST /api/connectors/<id>/default). Exit 1 with the candidates when the
    account is unknown, the name fits several, or the row has no id, so the caller can ask the
    owner which one. The cache is refreshed after the write, so `status` shows the new default."""
    toolkit = _require(args.slug, SLUG_RE, "toolkit").lower()
    rows = cloud.connection_rows()
    row, reason, cands = pick_account(rows, toolkit, args.account)
    if row is None:
        emit({"toolkit": toolkit, "ok": False, "reason": reason, "candidates": cands})
        return EXIT_NO
    if row.get("isDefault") is None:
        raise Setup("unsupported", "This AG2 Cloud has no default accounts yet; the newest account is used.")
    cloud.post(f"/api/connectors/{row.get('id')}/default")
    # The read cache would serve the old default to `status` until its TTL; the write refreshes it.
    (cloud.cache or ConnectCache(ws)).put_connections(cloud.connection_rows())
    emit({"toolkit": toolkit, "ok": True, "account": {"id": row.get("id"), "accountLabel": row.get("accountLabel")},
          "candidates": cands})
    return EXIT_OK


def _require(value: str, pattern: re.Pattern, what: str) -> str:
    value = (value or "").strip()
    if not pattern.match(value):
        raise Setup("invalid_arguments", f"{what} is missing or malformed: {value[:80]!r}")
    return value


def read_request(args: argparse.Namespace) -> str:
    if args.request is not None:
        return args.request
    try:
        if args.request_file == "-":
            return sys.stdin.read(MAX_REQUEST_READ)
        with open(args.request_file, encoding="utf-8") as fh:
            return fh.read(MAX_REQUEST_READ)
    except (OSError, UnicodeDecodeError) as exc:
        raise Setup("invalid_arguments", f"--request-file could not be read: {exc}") from None


def merge_requests(requests: list[str]) -> str:
    seen, out = set(), []
    for r in requests:
        if r and _norm(r) not in seen:
            seen.add(_norm(r))
            out.append(r)
    return " / ".join(out)[:MAX_REQUEST_CHARS]


def account_for_wait(cloud: Cloud, sleep: Callable[[float], None]) -> str | None:
    """The signed-in account's id, tried a few times; None when it stays unknown."""
    found = None
    for pause in (0.0, *ACCOUNT_RETRY_S):
        if pause:
            sleep(pause)
        try:
            found = cloud.user_id()
        except (cloud_auth.CloudError, Setup, OSError, ValueError):
            found = None
        if found:
            break
    return found


def wait_args(args: argparse.Namespace, min_slugs: int = 1) -> dict:
    """The validated common arguments of `await` and `card`; owner is None for --owner-from-task."""
    slugs = list(dict.fromkeys(s.strip().lower() for s in args.slugs))
    if not min_slugs <= len(slugs) <= MAX_TOOLKITS or not all(SLUG_RE.match(s) for s in slugs):
        raise Setup("invalid_arguments", f"give 1-{MAX_TOOLKITS} app slugs (a-z, 0-9, _)")
    room = _require(args.room, ROOM_RE, "--room")
    owner = None if getattr(args, "owner_from_task", False) else _require(args.owner, MXID_RE, "--owner")
    reply_to = _require(args.reply_to, TOKEN_RE, "--reply-to")
    task = (args.task or "").strip()
    if not ltp.valid_archive_lookup_id(task):
        raise Setup("invalid_arguments", f"--task is missing or malformed: {task[:80]!r}")
    request = header_safe_value(read_request(args)).strip()[:MAX_REQUEST_CHARS]
    if not request:
        raise Setup("invalid_arguments", "--request is empty")
    lines = [" ".join(x.split()) for x in (args.line or []) if x.strip()]
    if len(lines) > MAX_AWAIT_LINES:
        raise Setup("invalid_arguments", f"give at most {MAX_AWAIT_LINES} --line")
    return {"slugs": slugs, "room": room, "owner": owner, "reply_to": reply_to, "task": task,
            "request": request, "private": bool(args.private), "switch": bool(args.switch), "lines": lines}


def resolve_toolkits(cloud: Cloud, slugs: list[str], *, cached: bool = False) -> list[dict]:
    """[{slug, name}] for each slug from the catalog; unknown_app / coming_soon otherwise."""
    toolkits = []
    for slug in slugs:
        items = cloud.connector_search(slug, cached=True) if cached else cloud.connector_search(slug)
        item = next((i for i in items if i.get("slug") == slug), None)
        if item is None:
            raise Setup("unknown_app", f"No app with the slug {slug!r} in the catalog.")
        if item.get("comingSoon"):
            raise Setup("coming_soon", f"{item.get('name') or slug} is not available yet.")
        toolkits.append({"slug": slug, "name": item.get("name") or slug})
    return toolkits


def read_baseline(cloud: Cloud) -> dict[str, set[str]]:
    """Which connections are active before a switch card exists: only a sign-in after this counts
    as the switch. Always an uncached read: an empty or stale baseline would take the old account."""
    try:
        return cloud.active_connections()
    except (cloud_auth.CloudError, Setup, OSError, ValueError) as exc:
        raise Setup("cloud_error", f"Could not read the current connections to switch from: {exc}") from None


def station_account_changed(ws: Path, cloud: Cloud, cloud_user_id: str | None) -> dict | None:
    """The account_changed payload when the agent's credential is not the account the desktop stamped
    for the running core's station: a card then would ask the owner to connect what is already there."""
    # An unknown agent id or no stamp keeps today's card: nothing to compare, and the wait records it.
    stamp = read_station_stamp(ws)
    if account_mismatch(stamp, cloud_user_id, lambda: cloud_user_id) != "account_changed":
        return None
    return {"wait_id": None, "reason": "account_changed", "cloud_user_id": cloud_user_id,
            "stamp_cloud_user_id": (stamp or {}).get("cloud_user_id"), "base": cloud.base}


def cmd_await(
    ws: Path,
    cloud: Cloud,
    args: argparse.Namespace,
    spawn: Callable[[Path, str], int] = spawn_waiter,
    now: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
    **_: Any,
) -> int:
    a = wait_args(args)
    if a["lines"] and not a["private"]:
        raise Setup("invalid_arguments", "--line only goes on a --private card; in the owner's DM, send the lines as messages")
    if origin_owner(ws, a["task"]) != a["owner"]:
        raise Setup("not_owner_task", f"--owner is not the user of {a['task']}.")
    if not cloud.signed_in():
        raise cloud.not_signed_in()
    cloud_user_id = account_for_wait(cloud, sleep)
    changed = station_account_changed(ws, cloud, cloud_user_id)
    if changed:
        emit(changed)
        return EXIT_NO
    payload = arm_wait(ws, a, cloud_user_id, toolkits=lambda slugs: resolve_toolkits(cloud, slugs),
                       baseline=lambda: read_baseline(cloud), spawn=spawn, now=now)
    emit(payload)
    return EXIT_OK


def arm_wait(
    ws: Path,
    a: dict,
    cloud_user_id: str | None,
    *,
    toolkits: Callable[[list[str]], list[dict]],
    baseline: Callable[[], dict[str, set[str]]],
    spawn: Callable[[Path, str], int],
    now: Callable[[], float],
) -> dict:
    """Record the wait (or reuse / merge / stand down) and return the payload `await` prints.
    `toolkits` and `baseline` are read only when a new wait is written, after the reuse check;
    `card` passes what it already fetched, `await` passes the cloud reads."""
    slugs, room, task = a["slugs"], a["room"], a["task"]
    private, switch, lines = a["private"], a["switch"], a["lines"]

    # This task's own waits in the room come first: always reused or merged, so it has one wait per room.
    # An MCP server's wait is its own (arm_mcp_wait): folding it in here would drop its connection.
    same_room = sorted((m for m in list_markers(ws) if m.get("room") == room and not m.get("mcp")),
                       key=lambda m: m.get("task") != task)
    same_task = [m for m in same_room if m.get("task") == task]
    for marker in same_task:
        if set(slugs) <= {x.get("slug") for x in marker["toolkits"] if isinstance(x, dict)} \
                and bool(marker.get("private")) == private and bool(marker.get("switch")) == switch:
            pid = None if waiter_alive(ws, marker["wait_id"]) else _try_spawn(spawn, ws, marker["wait_id"])
            if private and not any(c["id"] == marker["wait_id"] for c in read_cards(ws)):
                put_card(ws, marker, lines, now(), mode="switch" if switch else None)
            return {**summary(marker), "reused": True, "waiter_pid": pid}
    combined = dict.fromkeys(slugs)
    for marker in same_task:
        combined.update(dict.fromkeys(str(x.get("slug")) for x in marker["toolkits"] if isinstance(x, dict)))
    if len(combined) > MAX_TOOLKITS:
        raise Setup("too_many_apps", f"{task} would wait for {len(combined)} apps; one card lists at most {MAX_TOOLKITS}.")

    toolkits = list(toolkits(slugs))
    # The baseline is read before the card record exists (`put_card` below): a sign-in that lands
    # right after the card is drawn must already count as the switch.
    switch_baseline = baseline() if switch else {}

    t = now()
    # Another task's wait in this room is folded in only when it shares an app and was made under
    # this same known account, so asking again gets one answer and no request crosses accounts.
    requests, taken, resumed = [], [], []
    own_handled = False
    for marker in same_room:
        if bool(marker.get("private")) != private or bool(marker.get("switch")) != switch:
            continue  # a private card is never folded into a room-visible wait, nor a switch into a connect
        mine = {k["slug"] for k in toolkits}
        theirs = [x for x in marker["toolkits"] if isinstance(x, dict)]
        extra = [x for x in theirs if x.get("slug") not in mine]
        own = marker.get("task") == task
        if not own and (not cloud_user_id or marker.get("cloud_user_id") != cloud_user_id
                        or len(extra) == len(theirs) or len(toolkits) + len(extra) > MAX_TOOLKITS):
            continue
        won = claim(ws, marker["wait_id"], "superseded", t)
        if won is None:
            record = _read_json(claimed_path(ws, marker["wait_id"]))
            by = record.get("claimed_by") if _valid_marker(record, marker["wait_id"]) else None
            if by in (RESUMED_BY if own else ("connected", "claim")):
                resumed.append(resumed_summary(ws, record))
                if own:
                    own_handled = True
                    break
            continue
        if won.get("invalid"):
            continue
        toolkits += [{"slug": x["slug"], "name": x.get("name") or x["slug"]} for x in extra]
        requests.append(str(won.get("request") or ""))
        taken.append(won)
    if own_handled:
        # This task's request already has its answer or note coming: a second wait would answer it twice.
        for won in taken:
            release(ws, won)
        taken = []
    superseded = [w["wait_id"] for w in taken]
    answered = {str(x.get("slug")) for r in resumed for x in r.get("toolkits") or [] if isinstance(x, dict)}
    if own_handled or (resumed and not superseded and set(slugs) <= answered):
        return {"wait_id": None, "reused": False, "superseded": [], "resumed": resumed, "waiter_pid": None}

    wait_id = f"{int(t * 1000):013d}-{secrets.token_hex(4)}"
    marker = {
        "version": 1,
        "wait_id": wait_id,
        "toolkits": toolkits,
        "room": room,
        "reply_to": a["reply_to"],
        "request": merge_requests(requests + [a["request"]]),
        "task": task,
        "owner": a["owner"],
        "cloud_user_id": cloud_user_id if all(w.get("cloud_user_id") == cloud_user_id for w in taken) else None,
        "superseded": superseded,
        "private": private,
        **({"switch": {k["slug"]: sorted(switch_baseline.get(k["slug"], set())) for k in toolkits}} if switch else {}),
        "created_at": now_iso(t),
        "deadline": int(t + WAIT_S),
        "deadline_at": now_iso(t + WAIT_S),
    }
    try:
        if private:
            # The card first: a waiter must never fire for a wait whose card the owner cannot see yet.
            put_card(ws, marker, lines, t, into_of=superseded, mode="switch" if switch else None)
        path = write_marker(ws, marker)
    except OSError:
        if private:
            set_card(ws, wait_id, status="expired")
        for won in taken:
            release(ws, won)
        raise
    pid = _try_spawn(spawn, ws, wait_id)
    return {**summary(marker), "marker": str(path), "reused": False, "superseded": superseded,
            "resumed": resumed, "waiter_pid": pid}


def card_intro(names: list[str], switch: bool) -> str:
    apps = join_names(names)
    if switch:
        return f"Tap Switch account to sign {apps} in with your other account."
    return f"{apps} isn't connected yet, so I can't do that. Connect it here and I'll carry on."


def card_outro(names: list[str], switch: bool) -> str:
    apps = join_names(names)
    if switch:
        return f"Switch your {apps} account: tap Switch account on the card, or {INTEGRATIONS_HINT}."
    return f"Connect {apps}: tap Connect on the card, or {INTEGRATIONS_HINT}."


def card_message(wait: dict, owner: str, task: str, intro: str, switch: bool) -> dict:
    """The one room.message.send payload for the owner's DM: the intro as the text above the card."""
    toolkits = [x for x in wait.get("toolkits") or [] if isinstance(x, dict)]
    names = [str(x.get("name") or x.get("slug")) for x in toolkits]
    connector = {"version": 1, "for": owner, "toolkits": [{"slug": str(x["slug"])} for x in toolkits]}
    if switch:
        connector["mode"] = "switch"
    return {
        "body": f"{intro}\n\n{card_outro(names, switch)}",
        "extra_content": {"space.ag2.connector": connector},
        "reply_to": wait["reply_to"],
        "operation_id": f"{task}:{'switch' if switch else 'connect'}-card",
    }


CONNECTOR_KEY = "space.ag2.connector"
# The client draws a Connect card only on these message types.
CARD_MSGTYPES = ("m.text", "m.notice")


def connector_problem(content: Any, owner: str | None = None) -> str | None:
    """Why the client would not draw a Connect card for this event content, or None when it would."""
    if not isinstance(content, dict) or CONNECTOR_KEY not in content:
        return "missing"
    c = content[CONNECTOR_KEY]
    if not isinstance(c, dict):
        return "malformed"
    version = c.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version != 1:
        return "bad_version"
    who = c.get("for")
    if not isinstance(who, str) or not MXID_RE.match(who):
        return "bad_for"
    if owner is not None and who != owner:
        return "wrong_owner"
    kits = c.get("toolkits", [] if "mcp" in c else None)
    if not isinstance(kits, list) or len(kits) > MAX_TOOLKITS or not all(
            isinstance(k, dict) and isinstance(k.get("slug"), str) and SLUG_RE.match(k["slug"]) for k in kits):
        return "bad_toolkits"
    mcp = c.get("mcp", [])
    if not isinstance(mcp, list) or len(mcp) > MAX_MCP or not all(
            isinstance(m, dict) and set(m) == {"connection_id"} and isinstance(m["connection_id"], str)
            and MCP_ID_RE.match(m["connection_id"]) for m in mcp):
        return "bad_mcp"
    if not kits and not mcp:
        return "bad_toolkits"
    if mcp and c.get("mode") is not None:
        return "bad_mode"
    return None


def fallback_message(wait: dict, task: str, switch: bool) -> dict:
    """Plain text that gets the owner connected when no card shows: it names no card to tap."""
    apps = join_names(wait_names(wait))
    if switch:
        body = (f"If you don't see a Switch account button for {apps} above, {INTEGRATIONS_HINT}, find {apps} "
                "there and sign in with your other account. I'll carry on once that's done.")
    else:
        body = (f"If you don't see a Connect button for {apps} above, {INTEGRATIONS_HINT}, find {apps} there "
                "and connect it. I'll carry on as soon as it's connected.")
    return {"body": body, "reply_to": wait["reply_to"], "operation_id": f"{task}:connect-text"}


def cmd_card(
    ws: Path,
    cloud: Cloud,
    args: argparse.Namespace,
    spawn: Callable[[Path, str], int] = spawn_waiter,
    now: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
    **_: Any,
) -> int:
    """status + await in one process: the catalog and connections reads may come from the cache;
    the account read and a --switch baseline never do."""
    a = wait_args(args)
    task_owner = origin_owner(ws, a["task"])
    if a["owner"] is None:
        a["owner"] = task_owner
    elif a["owner"] != task_owner:
        raise Setup("not_owner_task", f"--owner is not the user of {a['task']}.")
    toolkits = resolve_toolkits(cloud, a["slugs"], cached=True)
    names = [t["name"] for t in toolkits]
    switch = a["switch"]
    if switch:
        # One fresh read serves both the baseline and the connected view: a cached view could
        # miss the account the owner signed in with a moment ago, and take it as the switch.
        baseline = read_baseline(cloud)
        active = set(baseline)
    else:
        baseline = {}
        active = set(active_by_toolkit(cloud.connection_rows(cached=True)))
    apps = [{"toolkit": t["slug"], "name": t["name"], "connected": t["slug"] in active} for t in toolkits]
    mode = "private" if a["private"] else "dm"
    if not switch and all(x["connected"] for x in apps):
        emit({"wait_id": None, "all_connected": True, "apps": apps, "mode": mode, "message": None,
              "owner": a["owner"]})
        return EXIT_OK
    if not cloud.signed_in():
        raise cloud.not_signed_in()
    cloud_user_id = account_for_wait(cloud, sleep)
    changed = station_account_changed(ws, cloud, cloud_user_id)
    if changed:
        emit({**changed, "all_connected": False, "apps": apps, "mode": mode, "message": None})
        return EXIT_NO
    intro = a["lines"][0] if a["lines"] else card_intro(names, switch)
    if a["private"]:
        a["lines"] = a["lines"] or [intro, "Once that's done I'll carry on."]
    else:
        a["lines"] = []
    payload = arm_wait(ws, a, cloud_user_id, toolkits=lambda _slugs: toolkits,
                       baseline=lambda: baseline, spawn=spawn, now=now)
    message = fallback = problem = None
    if mode == "dm" and payload.get("wait_id"):
        # Printed only now, once the marker exists: a card without a wait would never be answered.
        message = card_message(payload, a["owner"], a["task"], intro, switch)
        fallback = fallback_message(payload, a["task"], switch)
        problem = connector_problem(message["extra_content"], a["owner"])
        if problem:
            # A card the client would reject shows as bare text, so send the text that works without it.
            message = {**fallback, "body": f"{intro}\n\n{fallback['body']}"}
    emit({**payload, "all_connected": False, "apps": apps, "mode": mode, "message": message,
          "fallback": fallback, "card_problem": problem})
    return EXIT_OK


# An app call refused because the app's sign-in lapsed (expired, revoked, re-auth needed), as
# opposed to connect_required, which means the app was never connected.
AUTH_LAPSED_RE = re.compile(
    r"\b(expired|revoked|invalid[_ ]grant|invalid[_ ]token|token[_ ]expired|re-?auth\w*|unauthori[sz]ed|"
    r"auth(?:entication)?[_ ]failed|signed[_ ]out|sign in again|401)\b", re.I)


def auth_problem(error: str) -> str | None:
    """`not_connected` (connect_required), `signed_out` (the sign-in lapsed) or None for any other error."""
    text = str(error or "")
    if "connect_required" in text:
        return "not_connected"
    return "signed_out" if AUTH_LAPSED_RE.search(text) else None


def reauth_message(wait: dict, owner: str, task: str, *, name: str, slug: str, account: str = "",
                   stopped: str = "") -> dict:
    """The room.message.send payload for a signed-out app: an agent panel in state error, whose Reconnect
    button signs the owner in to the app in place. The client sends nothing when that succeeds: the wait
    armed before this card is built is what resumes the request once the app shows connected."""
    import agent_card as ac

    did = stopped or f"I couldn't finish your request because {name} signed me out."
    body, card = ac.build(
        f"app-reauth:{slug}", "error", title=name, subtitle=account, status="Signed out",
        avatar_=ac.avatar(app=slug, shape="square"),
        text=f"{did} Reconnect it and I'll carry on.",
        buttons=[ac.button(f"Reconnect {name}", "connect", style="primary", toolkit=slug, for_=owner)],
        note=f"Or {INTEGRATIONS_HINT}.", note_tone="dim",
        body=f"{name} signed me out{f' ({account})' if account else ''}, so I stopped. Reconnect {name}: "
             f"tap Reconnect on the card, or {INTEGRATIONS_HINT}.")
    return {"body": body, "extra_content": {ac.CARD_KEY: card}, "reply_to": wait["reply_to"],
            "operation_id": f"{task}:reauth-card"}


def owner_dms(ws: Path, owner: str) -> set[str]:
    """The checked DMs `owner` has with this machine's own agents (never a worker's)."""
    import connections  # noqa: PLC0415

    return {dm for dm in (connections.owner_dm(r, ws) for r in connections.read_rows(ws)
                          if not r.get("worker") and r.get("owner_mxid") == owner) if dm}


def cmd_reauth(
    ws: Path,
    cloud: Cloud,
    args: argparse.Namespace,
    spawn: Callable[[Path, str], int] = spawn_waiter,
    now: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
    **_: Any,
) -> int:
    """An app call failed because its sign-in lapsed: arm the same wait `card` arms (the request resumes
    once the app is connected again) and print the Signed out card, for the owner's checked DM only."""
    args.private, args.switch, args.line = False, False, []
    a = wait_args(args)
    slug = a["slugs"][0]
    task_owner = origin_owner(ws, a["task"])
    if a["owner"] is None:
        a["owner"] = task_owner
    elif a["owner"] != task_owner:
        raise Setup("not_owner_task", f"--owner is not the user of {a['task']}.")
    if a["room"] not in owner_dms(ws, a["owner"]):
        raise Setup("not_owner_dm", "The Signed out card names the owner's account, so it goes only to their DM "
                                    "with this agent; from any other room use `card --private`.")
    error = args.error if args.error is not None else (sys.stdin.read(MAX_REQUEST_READ) if args.error_file == "-"
                                                       else Path(args.error_file).read_text(encoding="utf-8"))
    kind = auth_problem(error)
    if kind != "signed_out":
        emit({"wait_id": None, "reason": "use_card" if kind == "not_connected" else "not_an_auth_error",
              "message": None})
        return EXIT_NO
    toolkits = resolve_toolkits(cloud, [slug])
    if slug in active_by_toolkit(cloud.connection_rows()):
        # Still listed as active: a wait would resume at once into the same refusal.
        emit({"wait_id": None, "reason": "still_active", "message": None})
        return EXIT_NO
    if not cloud.signed_in():
        raise cloud.not_signed_in()
    cloud_user_id = account_for_wait(cloud, sleep)
    changed = station_account_changed(ws, cloud, cloud_user_id)
    if changed:
        emit({**changed, "message": None})
        return EXIT_NO
    payload = arm_wait(ws, a, cloud_user_id, toolkits=lambda _slugs: toolkits, baseline=lambda: {}, spawn=spawn,
                       now=now)
    message = None
    if payload.get("wait_id"):
        message = reauth_message(payload, a["owner"], a["task"], name=toolkits[0]["name"], slug=slug,
                                 account=" ".join((args.account or "").split())[:80],
                                 stopped=" ".join((args.stopped or "").split())[:300])
    emit({**payload, "message": message, "fallback": fallback_message(payload, a["task"], False)
          if payload.get("wait_id") else None})
    return EXIT_OK


def _readback_entry(data: Any, event_id: str) -> dict | None:
    """The posted event out of the read-back: the whole tool output, its `result`, or a list."""
    if isinstance(data, dict) and isinstance(data.get("result"), (dict, list)):
        data = data["result"]
    if isinstance(data, dict):
        data = data.get("messages") if isinstance(data.get("messages"), list) else [data]
    if not isinstance(data, list):
        return None
    return next((e for e in data if isinstance(e, dict) and e.get("event_id") == event_id), None)


def readback_verdict(entry: dict | None, owner: str) -> str:
    """ok | missing | bad_msgtype | malformed reasons | not_found | unverifiable (no content keys)."""
    if entry is None:
        return "not_found"
    content: dict = {}
    for key in ("content", "extra_content"):
        if isinstance(entry.get(key), dict):
            content.update(entry[key])
    content.update({k: v for k, v in entry.items() if k.startswith("space.ag2.")})
    if not any(k in entry for k in ("content", "extra_content")) and not content:
        return "unverifiable"
    msgtype = content.get("msgtype", entry.get("msgtype"))
    if msgtype is not None and msgtype not in CARD_MSGTYPES:
        return "bad_msgtype"
    return connector_problem(content, owner) or "ok"


def cmd_card_check(ws: Path, cloud: Cloud | None, args: argparse.Namespace, **_: Any) -> int:
    """After posting a DM card: did the event carry a card the client draws? Exit 1 prints the text to post."""
    wait_id = _require(args.wait_id, WAIT_ID_RE, "wait id")
    event_id = _require(args.event_id, TOKEN_RE, "--event-id")
    try:
        raw = sys.stdin.read() if args.content_file == "-" else Path(args.content_file).read_text()
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise Setup("invalid_arguments", f"--content-file is not readable JSON: {exc}") from None
    try:
        marker = read_marker(ws, wait_id)
    except ValueError as exc:
        raise Setup("invalid_arguments", str(exc)) from None
    if marker is None:
        # Claimed or gone: the request is answered (or told why not), so a fallback would only confuse.
        emit({"wait_id": wait_id, "verdict": "wait_closed", "fallback": None})
        return EXIT_OK
    if marker.get("private"):
        raise Setup("invalid_arguments", f"{wait_id} is a private card: there is no DM card to check.")
    verdict = readback_verdict(_readback_entry(data, event_id), marker["owner"])
    fallback = None if verdict == "ok" else fallback_message(marker, marker["task"], bool(marker.get("switch")))
    emit({"wait_id": wait_id, "event_id": event_id, "verdict": verdict, "fallback": fallback})
    return EXIT_OK if verdict == "ok" else EXIT_NO


def cmd_claim(
    ws: Path, cloud: Cloud, args: argparse.Namespace, now: Callable[[], float] = time.time, **_: Any
) -> int:
    room = (args.room or "").strip()
    pending = [m for m in list_markers(ws) if m.get("room") == room]
    claimed, waiting = [], []
    if pending:
        conns = None if args.force else active_for(cloud, pending)
        ready = [m for m in pending if conns is None or wait_ready(m, conns)]
        current = (lambda: None) if args.force else functools.lru_cache(maxsize=None)(cloud.user_id)
        # Every verdict before any claim, so a cloud error leaves every wait armed.
        stamp = read_station_stamp(ws)
        verdicts = {m["wait_id"]: account_mismatch(stamp, m.get("cloud_user_id"), current) for m in ready}
        for marker in pending:
            if marker["wait_id"] not in verdicts:
                waiting.append(marker)
                continue
            won = claim(ws, marker["wait_id"], "claim", now())
            if won is not None and not won.get("invalid"):
                reason = verdicts[marker["wait_id"]]
                claimed.append({**summary(won), "account_ok": reason is None, "account_reason": reason})
    taken = {c["wait_id"] for c in claimed}
    # A wait the waiter claimed meanwhile is no longer pending: it shows under resumed.
    emit({
        "claimed": claimed,
        "pending": [summary(m) for m in waiting if marker_path(ws, m["wait_id"]).exists()],
        "resumed": [r for r in recent_claims(ws, room, now()) if r["wait_id"] not in taken],
    })
    return EXIT_OK if claimed else EXIT_NO


def account_mismatch(stamp: dict | None, want: Any, current: Callable[[], str | None]) -> str | None:
    """None when the wait's account is known, signed in, and the one the running core's station was
    started for (`stamp`, from read_station_stamp, when the desktop wrote one); else account_unknown
    or account_changed."""
    if not want:
        return "account_unknown"
    stamped = (stamp or {}).get("cloud_user_id")
    if stamped and stamped != want:
        return "account_changed"
    found = current()
    if not found:
        return "account_unknown"
    return None if found == want else "account_changed"


def cmd_verify_account(ws: Path, cloud: Cloud, args: argparse.Namespace, **_: Any) -> int:
    """Exit 0 only when the claimed wait's account is known and account_mismatch finds nothing."""
    wait_id = _require(args.wait_id, WAIT_ID_RE, "wait id")
    record = _read_json(claimed_path(ws, wait_id))
    if _valid_marker(record, wait_id):
        reason = account_mismatch(read_station_stamp(ws), record.get("cloud_user_id"), cloud.user_id)
    else:
        reason = "no_such_wait"
    emit({"wait_id": wait_id, "ok": reason is None, "reason": reason})
    return EXIT_OK if reason is None else EXIT_NO


def cmd_note(ws: Path, cloud: Cloud | None, args: argparse.Namespace, now: Callable[[], float] = time.time,
             **_: Any) -> int:
    """One more line on the wait's private card (pending or claimed); exit 1 when it has no card."""
    wait_id = _require(args.wait_id, WAIT_ID_RE, "wait id")
    text = " ".join(" ".join(args.text).split())
    if not text:
        raise Setup("invalid_arguments", "the note is empty")
    if args.status and args.status not in CARD_STATUS.values() and args.status != "waiting":
        raise Setup("invalid_arguments", f"unknown card status {args.status!r}")
    card = set_card(ws, wait_id, status=args.status, line=text, at=now())
    emit({"wait_id": wait_id, "noted": card is not None,
          "card": {k: card.get(k) for k in ("id", "room", "event", "status")} if card else None})
    return EXIT_OK if card else EXIT_NO


def prune(ws: Path, now: float) -> int:
    removed = 0
    d = waits_dir(ws)
    if not d.is_dir():
        return removed
    for p in d.iterdir():
        if p.suffix not in (".claimed", ".lock") or (p.suffix == ".lock" and marker_path(ws, p.stem).exists()):
            continue
        try:
            if now - p.stat().st_mtime >= PRUNE_S:
                p.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def cmd_rearm(
    ws: Path,
    spawn: Callable[[Path, str], int] = spawn_waiter,
    now: Callable[[], float] = time.time,
) -> int:
    rearmed, running = [], []
    for marker in list_markers(ws):
        wait_id = marker["wait_id"]
        if waiter_alive(ws, wait_id):
            running.append(wait_id)
        else:
            rearmed.append({"wait_id": wait_id, "waiter_pid": _try_spawn(spawn, ws, wait_id)})
    emit({"rearmed": rearmed, "running": running, "pruned": prune(ws, now()) + prune_cards(ws, now())})
    return EXIT_OK


# --------------------------------------------------------------------------- any MCP server

# The gateway's just-in-time answers for an MCP server: never connected, sign-in lapsed, not this agent's.
MCP_CODES = ("connect_required", "reauth_required", "not_granted")
MCP_TOOL_RE = re.compile(r"\bmcp-([a-z0-9][a-z0-9-]{0,47})__")
MCP_ID_IN_TEXT = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
MCP_PLACE = "Settings → Integrations"


def _json_objects(text: str) -> list[Any]:
    """Every JSON value embedded in `text` (a tool result may be JSON, or JSON inside a text block)."""
    out, dec, i = [], json.JSONDecoder(), 0
    while True:
        i = text.find("{", i)
        if i < 0:
            return out
        try:
            value, end = dec.raw_decode(text, i)
        except ValueError:
            i += 1
            continue
        out.append(value)
        i = end


def _walk(value: Any):
    if isinstance(value, dict):
        yield value
        for v in value.values():
            yield from _walk(v)
    elif isinstance(value, list):
        for v in value:
            yield from _walk(v)
    elif isinstance(value, str) and "{" in value:
        for inner in _json_objects(value):
            yield from _walk(inner)


def mcp_hint(text: str) -> dict | None:
    """What a gateway answer says about an MCP server, as {code, connection_id, slug, host, server_url}
    (missing fields None), or None when it is not one of MCP_CODES about an MCP server."""
    text = str(text or "")
    for d in (d for v in _json_objects(text) for d in _walk(v)):
        mc = d.get("mcp_connect")
        if d.get("next_step") in MCP_CODES and isinstance(mc, dict):
            return _hint(str(d["next_step"]), mc)
        if d.get("code") in MCP_CODES and any(k in d for k in ("connection_id", "slug", "host", "server_url")):
            return _hint(str(d["code"]), d)
    code = next((c for c in ("reauth_required", "not_granted") if re.search(rf"\b{c}\b", text)), None)
    tool = MCP_TOOL_RE.search(text)
    ids = MCP_ID_IN_TEXT.findall(text)
    if code and (tool or ids):
        return _hint(code, {"slug": tool.group(1) if tool else None, "connection_id": ids[0] if ids else None})
    return None


def _hint(code: str, d: dict) -> dict:
    cid, slug = d.get("connection_id"), d.get("slug")
    host, url = d.get("host"), d.get("server_url")
    return {"code": code,
            "connection_id": cid if isinstance(cid, str) and MCP_ID_RE.match(cid) else None,
            "slug": slug if isinstance(slug, str) and MCP_SLUG_RE.match(slug) else None,
            "host": host if isinstance(host, str) and host.strip() and len(host) <= 255 else None,
            "server_url": url if isinstance(url, str) and url.startswith("https://") and len(url) <= MAX_URL_CHARS
            else None}


def mcp_row_view(r: dict) -> dict:
    return {k: r.get(k) for k in ("id", "slug", "host", "display_name", "status", "auth_kind", "account_label",
                                  "last_error")} | {"tools": len(r.get("tools") or [])}


def find_mcp(rows: list[dict], key: str) -> dict | None:
    """The live connection whose id, slug or host is `key` (a host may also come as an https URL)."""
    key = (key or "").strip().lower()
    if key.startswith("https://"):
        key = urllib.parse.urlsplit(key).netloc
    live = [r for r in rows if str(r.get("status") or "") != "disconnected"]
    for field in ("id", "slug", "host"):
        hit = next((r for r in live if str(r.get(field) or "").lower() == key), None)
        if hit:
            return hit
    return None


def owner_dm_agent(ws: Path, owner: str, room: str) -> str | None:
    """This machine's own agent whose checked DM with `owner` is `room` (never a worker's), or None."""
    import connections  # noqa: PLC0415

    for r in connections.read_rows(ws):
        if not r.get("worker") and r.get("owner_mxid") == owner and connections.owner_dm(r, ws) == room:
            agent = str(r.get("agent_mxid") or "")
            if MXID_RE.match(agent):
                return agent
    return None


_CREATE_REFUSALS = {
    "invalid_url": "That isn't an https address of an MCP server.",
    "blocked_host": "That address points to a private or local network, which can't be connected.",
    "not_mcp_server": "That address didn't answer as an MCP server.",
    "too_many_connections": "You already have the most MCP connections allowed; remove one in " + MCP_PLACE + ".",
    "too_many_pending": "Too many MCP connections are waiting for a sign-in; finish or remove one in " + MCP_PLACE + ".",
    "invalid_agent": "This agent's id was refused.",
}


def create_or_find_mcp(cloud: Cloud, url: str, agent: str) -> dict:
    """POST a pending connection for `url`; one that exists already (409) is read and returned instead."""
    try:
        row = cloud.post("/api/mcp-connections", {"url": url, "created_by_agent": agent}).get("connection")
    except cloud_auth.CloudError as exc:
        if exc.status == 409 and exc.code == "already_exists" and MCP_ID_RE.match(str(exc.body.get("id") or "")):
            row = cloud.mcp_connection(str(exc.body["id"]))
        elif exc.code == "pkce_unsupported":
            raise Setup("mcp_refused", str(exc.body.get("message") or "This server's sign-in can't be used.")) from None
        elif exc.code in _CREATE_REFUSALS:
            raise Setup("mcp_refused", _CREATE_REFUSALS[exc.code]) from None
        elif exc.code in ("upstream_unavailable", "network"):
            raise Setup("mcp_unreachable", "The MCP server could not be reached; try again shortly.") from None
        elif exc.status == 404:
            raise Setup("unsupported", "This AG2 Cloud can't connect MCP servers yet.") from None
        else:
            raise
    if not isinstance(row, dict) or not MCP_ID_RE.match(str(row.get("id") or "")):
        raise Setup("cloud_error", "The cloud did not return the MCP connection.")
    return row


def mcp_card_message(wait: dict, owner: str, task: str, intro: str) -> dict:
    """The room.message.send payload: the card names each connection by id only; the client shows its host."""
    hosts = join_names(wait_names(wait))
    connector = {"version": 1, "for": owner,
                 "mcp": [{"connection_id": str(m["connection_id"])} for m in wait.get("mcp") or []]}
    return {
        "body": f"{intro}\n\nConnect {hosts}: tap Connect on the card, or {INTEGRATIONS_HINT}.",
        "extra_content": {CONNECTOR_KEY: connector},
        "reply_to": wait["reply_to"],
        "operation_id": f"{task}:mcp-card",
    }


def arm_mcp_wait(ws: Path, a: dict, cloud_user_id: str | None, mcp: list[dict], *,
                 spawn: Callable[[Path, str], int], now: Callable[[], float]) -> dict:
    """Record an MCP wait. This task's wait for the same connections is reused; another task's in the room,
    made under the same known account, is folded in so asking twice gets one answer. Apps are never mixed in."""
    room, task = a["room"], a["task"]
    ids = {m["connection_id"] for m in mcp}
    same_room = [m for m in list_markers(ws) if m.get("room") == room and m.get("mcp") and not m.get("toolkits")]
    for marker in same_room:
        if marker.get("task") == task and {x["connection_id"] for x in marker["mcp"]} == ids:
            pid = None if waiter_alive(ws, marker["wait_id"]) else _try_spawn(spawn, ws, marker["wait_id"])
            return {**summary(marker), "reused": True, "waiter_pid": pid}
    t = now()
    requests, taken = [], []
    for marker in same_room:
        if {x["connection_id"] for x in marker["mcp"]} != ids or not cloud_user_id \
                or marker.get("cloud_user_id") != cloud_user_id:
            continue
        won = claim(ws, marker["wait_id"], "superseded", t)
        if won is not None and not won.get("invalid"):
            requests.append(str(won.get("request") or ""))
            taken.append(won)
    wait_id = f"{int(t * 1000):013d}-{secrets.token_hex(4)}"
    marker = {
        "version": 1, "wait_id": wait_id, "toolkits": [], "mcp": mcp, "room": room, "reply_to": a["reply_to"],
        "request": merge_requests(requests + [a["request"]]), "task": task, "owner": a["owner"],
        "cloud_user_id": cloud_user_id, "superseded": [w["wait_id"] for w in taken], "private": False,
        "created_at": now_iso(t), "deadline": int(t + WAIT_S), "deadline_at": now_iso(t + WAIT_S),
    }
    try:
        path = write_marker(ws, marker)
    except OSError:
        for won in taken:
            release(ws, won)
        raise
    return {**summary(marker), "marker": str(path), "reused": False, "superseded": marker["superseded"],
            "resumed": [], "waiter_pid": _try_spawn(spawn, ws, wait_id)}


def cmd_mcp_add(
    ws: Path,
    cloud: Cloud,
    args: argparse.Namespace,
    spawn: Callable[[Path, str], int] = spawn_waiter,
    now: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
    **_: Any,
) -> int:
    """Connect any remote MCP server from chat: a pending platform connection, a wait, and the Connect card
    for the owner's DM. The owner signs in (or enters an API key) on the card; the waiter resumes the request."""
    args.slugs, args.private, args.switch, args.line = [], False, False, []
    if args.error_file == "-" and args.request_file == "-":
        raise Setup("invalid_arguments", "--error-file and --request-file can't both read stdin")
    a = wait_args(args, min_slugs=0)
    task_owner = origin_owner(ws, a["task"])
    if a["owner"] is None:
        a["owner"] = task_owner
    elif a["owner"] != task_owner:
        raise Setup("not_owner_task", f"--owner is not the user of {a['task']}.")
    agent = owner_dm_agent(ws, a["owner"], a["room"])
    if agent is None:
        raise Setup("not_owner_dm", "An MCP Connect card goes only to the owner's DM with this agent: post it there, "
                                    "and in any other room say only that you sent it to them in your DM.")
    hint = None
    if args.error_file is not None:
        raw = sys.stdin.read(MAX_REQUEST_READ) if args.error_file == "-" else Path(args.error_file).read_text()
        hint = mcp_hint(raw)
        if hint is None:
            emit({"wait_id": None, "reason": "not_an_mcp_answer", "message": None})
            return EXIT_NO
    if hint and hint["code"] == "not_granted":
        emit({"wait_id": None, "reason": "not_granted", "message": None, "connection": hint,
              "say": f"{hint.get('host') or hint.get('slug') or 'That MCP server'} is connected, but not for me. "
                     f"Let me use it in {MCP_PLACE}, then ask me again."})
        return EXIT_NO
    if not cloud.signed_in():
        raise cloud.not_signed_in()
    key = args.connection or (hint and (hint["connection_id"] or hint["slug"] or hint["host"])) or ""
    url = args.url or (hint and (hint["server_url"] or (hint["host"] and f"https://{hint['host']}"))) or ""
    rows = cloud.mcp_connections()
    row = find_mcp(rows, key) if key else None
    if row is None and url:
        row = next((r for r in rows if str(r.get("status") or "") != "disconnected"
                    and str(r.get("server_url") or "").rstrip("/") == url.rstrip("/")), None)
    if row is None and url:
        if len(url) > MAX_URL_CHARS or not url.lower().startswith("https://"):
            raise Setup("mcp_refused", _CREATE_REFUSALS["invalid_url"])
        row = create_or_find_mcp(cloud, url, agent)
    if row is None:
        raise Setup("no_such_connection", f"No MCP connection matches {key[:80]!r}; give the server's https address.")
    conn = {"connection_id": str(row["id"]), "host": str(row.get("host") or ""), "slug": str(row.get("slug") or ""),
            "auth_kind": row.get("auth_kind")}
    view = mcp_row_view(row)
    if row.get("status") == "active":
        emit({"wait_id": None, "all_connected": True, "connection": view, "message": None, "owner": a["owner"]})
        return EXIT_OK
    if row.get("status") == "disconnected":
        raise Setup("no_such_connection", "That MCP connection was removed; give the server's https address.")
    cloud_user_id = account_for_wait(cloud, sleep)
    changed = station_account_changed(ws, cloud, cloud_user_id)
    if changed:
        emit({**changed, "all_connected": False, "connection": view, "message": None})
        return EXIT_NO
    payload = arm_mcp_wait(ws, a, cloud_user_id, [conn], spawn=spawn, now=now)
    host = conn["host"] or "That MCP server"
    intro = (f"{host} needs signing in again before I can carry on." if row.get("status") == "reauth_required"
             else f"{host} isn't connected yet, so I can't do that. Connect it here and I'll carry on.")
    message = mcp_card_message(payload, a["owner"], a["task"], intro)
    fallback = fallback_message(payload, a["task"], False)
    problem = connector_problem(message["extra_content"], a["owner"])
    if problem:
        message = {**fallback, "body": f"{intro}\n\n{fallback['body']}"}
    emit({**payload, "all_connected": False, "connection": view, "mode": "dm", "message": message,
          "fallback": fallback, "card_problem": problem})
    return EXIT_OK


def cmd_mcp_status(ws: Path, cloud: Cloud, args: argparse.Namespace, **_: Any) -> int:
    """The owner's MCP connections; with a key, exit 0 only when that one is active."""
    rows = cloud.mcp_connections()
    if not args.key:
        emit({"connections": [mcp_row_view(r) for r in rows]})
        return EXIT_OK
    row = find_mcp(rows, args.key)
    emit({"connection": mcp_row_view(row) if row else None})
    return EXIT_OK if row and row.get("status") == "active" else EXIT_NO


# --------------------------------------------------------------------------- main


def _workspace() -> Path:
    try:
        from sutando_config import resolve_workspace  # noqa: PLC0415

        return Path(resolve_workspace())
    except Exception:  # noqa: BLE001 — an unreadable config still has the in-repo default
        return REPO_ROOT / "workspace"


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--workspace", help="workspace dir (default: the configured workspace)")
    sub = p.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("find")
    f.add_argument("query", nargs="+")
    s = sub.add_parser("status")
    s.add_argument("slugs", nargs="*")
    s.add_argument("--room", help="only this room's waits")
    d = sub.add_parser("set-default", help="make one of an app's accounts the one the agent uses")
    d.add_argument("slug", help="the app, e.g. gmail")
    d.add_argument("account", help="the account: its label (me@work.com), part of it (work), or its id")
    a = sub.add_parser("await")
    a.add_argument("slugs", nargs="+")
    a.add_argument("--room", required=True)
    a.add_argument("--reply-to", required=True)
    a.add_argument("--task", required=True)
    a.add_argument("--owner", required=True)
    req = a.add_mutually_exclusive_group(required=True)
    req.add_argument("--request")
    req.add_argument("--request-file", help="read the request from this file; - reads stdin")
    a.add_argument("--private", action="store_true",
                   help="asked from a room with other people: show the card only to the owner, under --reply-to")
    a.add_argument("--line", action="append", help="a line the private card shows above the apps (repeatable)")
    a.add_argument("--switch", action="store_true",
                   help="the apps are connected and the owner signs in with another account: wait for a new connection")
    k = sub.add_parser("card")
    k.add_argument("slugs", nargs="+")
    k.add_argument("--room", required=True)
    k.add_argument("--reply-to", required=True)
    k.add_argument("--task", required=True)
    who = k.add_mutually_exclusive_group(required=True)
    who.add_argument("--owner")
    who.add_argument("--owner-from-task", action="store_true", help="the owner is the task file's user_id")
    kreq = k.add_mutually_exclusive_group(required=True)
    kreq.add_argument("--request")
    kreq.add_argument("--request-file", help="read the request from this file; - reads stdin")
    k.add_argument("--private", action="store_true",
                   help="asked from a room with other people: write the private card, print no message")
    k.add_argument("--line", action="append",
                   help="the intro (first line) and, for --private, the further card lines (repeatable)")
    k.add_argument("--switch", action="store_true", help="a Switch account card instead of a Connect card")
    ra = sub.add_parser("reauth", help="an app call failed because its sign-in lapsed: the Signed out card")
    ra.add_argument("slugs", nargs=1)
    ra.add_argument("--room", required=True)
    ra.add_argument("--reply-to", required=True)
    ra.add_argument("--task", required=True)
    rwho = ra.add_mutually_exclusive_group(required=True)
    rwho.add_argument("--owner")
    rwho.add_argument("--owner-from-task", action="store_true", help="the owner is the task file's user_id")
    rreq = ra.add_mutually_exclusive_group(required=True)
    rreq.add_argument("--request")
    rreq.add_argument("--request-file", help="read the request from this file; - reads stdin")
    rerr = ra.add_mutually_exclusive_group(required=True)
    rerr.add_argument("--error", help="the app call's error text")
    rerr.add_argument("--error-file", help="read the error text from this file; - reads stdin")
    ra.add_argument("--account", help="the account that was signed out, when the error or status names it")
    ra.add_argument("--stopped", help="one sentence on what the failure stopped")
    cc = sub.add_parser("card-check", help="after posting a DM card: verify the posted event carries it")
    cc.add_argument("wait_id")
    cc.add_argument("--event-id", required=True, help="the event id room.message.send returned")
    cc.add_argument("--content-file", required=True,
                    help="the room.context.read output (whole, its result, or one entry); - reads stdin")
    n = sub.add_parser("note")
    n.add_argument("wait_id")
    n.add_argument("text", nargs="+")
    n.add_argument("--status", help="also set the card's status (e.g. connected)")
    c = sub.add_parser("claim")
    c.add_argument("room")
    c.add_argument("--force", action="store_true", help="claim even when the apps are not connected")
    v = sub.add_parser("verify-account")
    v.add_argument("wait_id")
    sub.add_parser("rearm")
    m = sub.add_parser("mcp-add", help="any remote MCP server: a pending connection and its Connect card")
    m.add_argument("url", nargs="?", help="the server's https address, e.g. https://mcp.example.com")
    m.add_argument("--connection", help="an existing connection: its id, slug or host")
    m.add_argument("--error-file", help="a gateway answer (connect_required / reauth_required / not_granted); - reads stdin")
    m.add_argument("--room", required=True)
    m.add_argument("--reply-to", required=True)
    m.add_argument("--task", required=True)
    mwho = m.add_mutually_exclusive_group(required=True)
    mwho.add_argument("--owner")
    mwho.add_argument("--owner-from-task", action="store_true", help="the owner is the task file's user_id")
    mreq = m.add_mutually_exclusive_group(required=True)
    mreq.add_argument("--request")
    mreq.add_argument("--request-file", help="read the request from this file; - reads stdin")
    ms = sub.add_parser("mcp-status", help="the owner's MCP connections")
    ms.add_argument("key", nargs="?", help="one connection: its id, slug or host")
    w = sub.add_parser("waiter", help=argparse.SUPPRESS)
    w.add_argument("wait_id")
    return p


COMMANDS = {"find": cmd_find, "status": cmd_status, "await": cmd_await, "card": cmd_card, "reauth": cmd_reauth,
            "claim": cmd_claim,
            "verify-account": cmd_verify_account, "note": cmd_note, "set-default": cmd_set_default,
            "mcp-add": cmd_mcp_add, "mcp-status": cmd_mcp_status}


def main(
    argv: list[str] | None = None,
    cloud: Cloud | None = None,
    spawn: Callable[[Path, str], int] | None = None,
) -> int:
    args = parser().parse_args(argv)
    ws = Path(args.workspace) if args.workspace else _workspace()
    spawn = spawn or spawn_waiter
    try:
        if args.cmd == "rearm":
            return cmd_rearm(ws, spawn)
        if args.cmd == "note":
            return cmd_note(ws, None, args)
        if args.cmd == "card-check":
            return cmd_card_check(ws, None, args)
        cloud = cloud or Cloud(ws)
        # The cache exists only for the read commands; the waiter, claim and verify-account never see it.
        cloud.cache = ConnectCache(ws) if args.cmd in CACHED_COMMANDS else None
        if args.cmd == "waiter":
            if not WAIT_ID_RE.match(args.wait_id):
                raise Setup("invalid_arguments", f"not a wait id: {args.wait_id[:40]!r}")
            outcome = run_waiter(ws, args.wait_id, cloud)
            print(f"{now_iso(time.time())} waiter {args.wait_id}: {outcome}", flush=True)
            return EXIT_OK
        return COMMANDS[args.cmd](ws, cloud, args, spawn=spawn)
    except Setup as exc:
        emit({"error": exc.code, "detail": str(exc)})
        return EXIT_SETUP
    except cloud_auth.CloudError as exc:
        emit({"error": "cloud_error", "status": exc.status, "code": exc.code, "detail": exc.detail})
        return EXIT_SETUP


if __name__ == "__main__":
    sys.exit(main())
