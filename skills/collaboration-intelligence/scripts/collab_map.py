#!/usr/bin/env python3
"""The shared Collaboration map: one Room Commons database that every agent reads and updates.

The room and database come from this skill's manifest `config` (COLLAB_MAP_ROOM,
COLLAB_MAP_DATABASE) through src/skill_config.py; both empty means the map is off and the host
rosters answer as before. Reads and writes are room Actions (`room.commons.databases.query` /
`.mutate`) sent as this session's own agent through the room-ops capability, run as a child
process so no credential enters this process. Columns are matched by NAME, so a row any agent
edits in the table reads the same here.

When the room is reachable its rows are the roster, and the read is cached on this host, keyed by
room, database and acting agent. A fallback may never widen what the map allowed: an access
refusal fails closed, a transient outage may use only a fresh cache of the SAME map (never merged
with anything), and with neither an outbound send is refused; only a lookup may show the host
rosters, marked unverified. Every write goes through `record`: read the database version, change
only the named cells of one row, send `if_version` (no version, no write), and on a version
conflict read again and retry once. Only `observe` writes Kind, from a verified task's trusted
`room_agent_members`.

    collab_map.py show [--json]
    collab_map.py record KEY --set COLUMN=VALUE ... (--task-file TASK | --no-task) [--add NAME]
    collab_map.py observe --task-file TASK
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable, Optional

HERE = Path(__file__).resolve().parent
MANIFEST = HERE.parent / "manifest.json"
REPO = HERE.parents[2]  # lint-workspace-resolution: allow-repo-root
for _p in (REPO / "src", HERE):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

ROOM_KEY, DB_KEY = "COLLAB_MAP_ROOM", "COLLAB_MAP_DATABASE"
CAPABILITY_SKILLS = ("agent-room-ops",)
CLI_MODULE = "room_ops.py"
QUERY, MUTATE = "room.commons.databases.query", "room.commons.databases.mutate"
MAX_AGE_KEY = "COLLAB_MAP_CACHE_MAX_HOURS"
CACHE_DIR = Path("data") / "collaboration-intelligence" / "collab-map-cache"
DEFAULT_MAX_AGE_HOURS = 24.0
WORKER_ENV = "SUTANDO_WORKER_ID"
TIMEOUT_SEC = 60.0
# Only a known transient failure is an outage; every other failure is a refusal, so the cache stays shut.
TRANSIENT_STATES = ("failed", "unavailable", "unknown")
TRANSIENT_CODES = ("UPSTREAM_UNAVAILABLE", "SERVICE_UNAVAILABLE", "TIMEOUT", "RATE_LIMITED")
_TRANSIENT = re.compile(r"timeout|timed out|unreachable|temporarily|connection|http 5\d\d|"
                        r"\b(?:OSError|URLError|ConnectionError|TimeoutExpired)\b", re.I)
PAGE, MAX_PAGES = 200, 20

# The columns this skill reads and writes; SKILL.md documents what each holds.
COLUMNS = ("Name", "Key", "Kind", "Owner", "Matrix ID", "GitHub", "Discord", "Roles/expertise",
           "Reviews for", "Notify via", "Reachable in", "Code-owner approval", "Mentions", "Caveat",
           "Source", "Observed", "Capabilities")
KINDS = ("person", "agent", "service")
# Mentions: whether an @mention of `Notify via` has been seen to reach them. "bounced" refuses.
MENTIONS = {"works": True, "bounced": False}
REFUSE_PREFIX = "do not route:"
_MXID = re.compile(r"^@[^\s:]+:[^\s]+$")


class MapUnavailable(RuntimeError):
    """The room could not be read or written right now (an outage); `code` is the server's, if any."""

    def __init__(self, message: str, code: str = ""):
        super().__init__(message)
        self.code = code


class MapDenied(MapUnavailable):
    """The room refused this agent (access, membership, a bad request): never answered from a cache."""


class MapRefused(RuntimeError):
    """No source this caller may trust; the caller refuses instead of routing from a wider one."""


def _value(key: str, environ=None) -> str:
    import skill_config  # noqa: PLC0415
    return skill_config.config_value(key, MANIFEST, environ=environ)


def configured(environ=None) -> "Optional[tuple[str, str]]":
    """(room, database), or None when either is unset: the map is off."""
    room, db = _value(ROOM_KEY, environ), _value(DB_KEY, environ)
    return (room, db.removeprefix("db:")) if room and db else None


def _roots(workspace) -> tuple:
    return (Path(workspace) / "skills", REPO / "skills")


def _action(workspace, verb: str, room: str, action: str, arguments: dict, runner: Callable,
            extra: "tuple[str, ...]" = ()) -> dict:
    """One room Action's result dict. MapDenied for a refusal, MapUnavailable for an outage."""
    from room_action_cli import run  # noqa: PLC0415
    out = run(_roots(workspace), CAPABILITY_SKILLS, CLI_MODULE, verb, room, action, arguments,
              extra=extra, runner=runner, timeout=TIMEOUT_SEC)
    if out.get("ok") is True and isinstance(out.get("result"), dict):
        return out["result"]
    code = str(out.get("code") or "")
    why = f"{action}: {code or out.get('reason') or 'not completed'}"
    transient = code in TRANSIENT_CODES or (not code and _TRANSIENT.search(str(out.get("reason") or "")))
    if out.get("state") in TRANSIENT_STATES and transient:
        raise MapUnavailable(why, code)
    raise MapDenied(why, code)


def fetch(workspace, room: str, db: str, runner: Callable = subprocess.run) -> "tuple[list, Optional[int]]":
    """(rows keyed by column name plus `_row`, database version) over every page."""
    rows, cursor, version, names = [], None, None, None
    for _ in range(MAX_PAGES):
        args = {"database": db, "limit": PAGE, **({"cursor": cursor} if cursor else {})}
        res = _action(workspace, "read", room, QUERY, args, runner)
        if res.get("props_truncated"):
            raise MapUnavailable(f"{QUERY}: more columns than one page")
        if names is None:
            props = (res.get("database") or {}).get("props") or []
            names = {p.get("id"): p.get("name") for p in props if isinstance(p, dict)}
            version = res.get("version")
        for r in res.get("rows") or []:
            if not isinstance(r, dict):
                continue
            row = {"_row": r.get("id")}
            for pid, cell in (r.get("cells") or {}).items():
                name = names.get(pid)
                if name and isinstance(cell, dict):
                    raw = cell.get("value")
                    row[name] = raw if isinstance(raw, bool) else str(cell.get("display") or "").strip()
            rows.append(row)
        cursor = res.get("next_cursor")
        if not res.get("more") or not cursor:
            return rows, version
    raise MapUnavailable(f"{QUERY}: more than {PAGE * MAX_PAGES} rows")


def keys_of(row: dict) -> "list[str]":
    """The roster keys a row answers to: its Key list (first is primary), else its Name."""
    keys = list(dict.fromkeys(k.strip().lower() for k in str(row.get("Key") or "").split(",") if k.strip()))
    if keys:
        return keys
    name = re.sub(r"[^a-z0-9]+", "-", str(row.get("Name") or "").lower()).strip("-")
    return [name] if name else []


def _refused(row: dict, why: str) -> dict:
    return {"who": row.get("Name") or "", "kind": str(row.get("Kind") or "").lower(),
            "map_row": row.get("_row") or "", "refusal_basis": why}


def _entry(row: dict, agents: set) -> dict:
    kind = str(row.get("Kind") or "").lower()
    mxid, notify = row.get("Matrix ID") or "", row.get("Notify via") or ""
    entry = {"who": row.get("Name") or "", "kind": kind, "map_row": row.get("_row") or ""}
    if notify.lower().startswith(REFUSE_PREFIX):
        entry["refusal_basis"] = notify[len(REFUSE_PREFIX):].strip() or notify
    else:
        # Route only to an id the map itself records as an agent: a person, an unknown id or a
        # row with no Kind is not one, whatever this row says.
        target = notify or (mxid if kind == "agent" else "")
        if target in agents:
            entry["stand"] = target
        elif target:
            entry["refusal_basis"] = (f"Notify via {target} is not a map row with Kind agent; "
                                      "a mention of anyone else triggers no agent")
    room = row.get("Reachable in") or ""
    if room.isdigit():
        entry["home_channel"] = room
    elif room:
        entry["room"] = room
    if kind == "person" and mxid:
        entry["human"] = mxid
    if (row.get("Discord") or "").isdigit():
        entry["discord_id"] = row["Discord"]
    mention = str(row.get("Mentions") or "").lower()
    if mention in MENTIONS:
        entry["allowlisted"] = MENTIONS[mention]
    for col, field in (("GitHub", "gh"), ("Owner", "owner"), ("Roles/expertise", "role"),
                       ("Reviews for", "reviews"), ("Caveat", "identity_caveat"),
                       ("Source", "source"), ("Observed", "observed_at")):
        if row.get(col):
            entry[field] = row[col]
    return entry


def to_roster(rows) -> dict:
    """Map rows in the roster shape roster_union and both readers already understand.

    A key claimed by two rows refuses: picking either would route on a guess."""
    rows = [r for r in rows if keys_of(r)]
    agents = {r.get("Matrix ID") for r in rows
              if str(r.get("Kind") or "").lower() == "agent" and _MXID.match(str(r.get("Matrix ID") or ""))}
    claims: dict = {}
    for i, row in enumerate(rows):
        for key in dict.fromkeys(keys_of(row)):
            claims.setdefault(key, []).append(i)
    out: dict = {}
    for i, row in enumerate(rows):
        keys = keys_of(row)
        entry = _entry(row, agents)
        for n, key in enumerate(keys):
            if n and key in out:
                continue
            if len(claims[key]) > 1:
                ids = ", ".join(str(rows[j].get("_row") or j) for j in claims[key])
                out[key] = _refused(row, f"key {key!r} is claimed by {len(claims[key])} map rows ({ids}); "
                                         "fix the map before routing")
            else:
                out[key] = entry if n == 0 else {**entry, "same_actor_as": keys[0]}
    return out


def _actor(environ=None) -> str:
    env = os.environ if environ is None else environ
    return (env.get(WORKER_ENV) or "").strip() or "core"


def cache_path(workspace, room: str, db: str, actor: str) -> Path:
    digest = hashlib.sha256(f"{room}\n{db}\n{actor}".encode()).hexdigest()[:16]
    return Path(workspace) / CACHE_DIR / f"{digest}.json"


def max_age_hours(environ=None) -> float:
    try:
        hours = float(_value(MAX_AGE_KEY, environ) or DEFAULT_MAX_AGE_HOURS)
    except ValueError:
        hours = DEFAULT_MAX_AGE_HOURS
    return max(hours, 0.0)


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def write_cache(workspace, roster: dict, room: str, db: str, actor: str) -> Path:
    p = cache_path(workspace, room, db, actor)
    p.parent.mkdir(parents=True, exist_ok=True)
    meta = {"room": room, "database": db, "actor": actor, "fetched_at": _now().isoformat(timespec="seconds")}
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"_map": meta, **roster}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, p)
    return p


def valid_cache(workspace, room: str, db: str, actor: str, max_hours: float) -> "tuple[Optional[Path], str]":
    """(the cache of THIS map and actor, or None, why not): a mismatched, unreadable or old one is absent."""
    p = cache_path(workspace, room, db, actor)
    try:
        meta = json.loads(p.read_text(encoding="utf-8")).get("_map") or {}
        fetched = datetime.datetime.fromisoformat(meta["fetched_at"])
    except FileNotFoundError:
        return None, "no cached read of this map"
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None, "the cached read is unreadable"
    if (meta.get("room"), meta.get("database"), meta.get("actor")) != (room, db, actor):
        return None, "the cached read is of another map or agent"
    age = (_now() - fetched).total_seconds() / 3600
    if not 0 <= age <= max_hours:
        return None, f"the cached read is {age:.1f}h old (limit {max_hours:g}h)"
    return p, f"cached read from {meta['fetched_at']}"


def roster_sources(workspace, legacy: "list[tuple[str, Path]]", purpose: str = "send", environ=None,
                   runner: Callable = subprocess.run, allow_cached: bool = False) -> list:
    """The (label, path) list a reader hands roster_union, NEAREST FIRST. Never a merge of the map
    with anything: a fallback must not answer a key the map refused or dropped.

    Map off: `legacy` unchanged. Map read: its rows only. Refused by the room: MapRefused. Outage:
    "lookup" gets a fresh cache of this map and agent, else `legacy` marked UNVERIFIED; "send" gets
    MapRefused unless `allow_cached` (the caller's explicit opt-in), and then only that cache.
    A source is (label, path) or, when the cache could not be saved, (label, roster dict).
    """
    cfg = configured(environ)
    if cfg is None:
        return legacy
    room, db = cfg
    actor = _actor(environ)
    try:
        rows, _ = fetch(workspace, room, db, runner)
    except MapDenied as e:
        raise MapRefused(f"the collaboration map refused this agent ({e}); no cached or local roster "
                         "is used in its place") from None
    except (MapUnavailable, OSError) as e:
        cached, why = valid_cache(workspace, room, db, actor, max_age_hours(environ))
        if purpose != "lookup" and not allow_cached:
            raise MapRefused(f"the collaboration map cannot be read live ({e}); a send needs the live "
                             "map" + (f" (this host has a {why}: pass the explicit opt-in to send from it)"
                                      if cached is not None else f", and {why}")) from None
        if cached is not None:
            print(f"collaboration map unreachable ({e}); answering from this host's {why}", file=sys.stderr)
            return [("commons-cache", cached)]
        if purpose != "lookup":
            raise MapRefused(f"the collaboration map is unreachable ({e}) and {why}; refusing rather "
                             "than routing from the host rosters") from None
        print(f"collaboration map unreachable ({e}) and {why}; showing the host rosters, "
              "UNVERIFIED and for lookup only", file=sys.stderr)
        return legacy
    roster = to_roster(rows)
    try:
        return [("commons", write_cache(workspace, roster, room, db, actor))]
    except OSError as e:
        # The fresh read still answers, in memory; an older cache never stands in for it.
        print(f"collaboration map read, but its cache could not be saved ({e})", file=sys.stderr)
        return [("commons", roster)]


def cached_at(sources) -> str:
    """When the cache answering `sources` was read; "" when the answer is live or not the map."""
    for label, src in sources:
        if label == "commons-cache":
            try:
                return str(json.loads(Path(src).read_text(encoding="utf-8"))["_map"]["fetched_at"])
            except (OSError, ValueError, KeyError, TypeError):
                return "an unknown time"
    return ""


def record(workspace, key: str, values: dict, *, task_file=None, no_task: bool = False,
           add_name: Optional[str] = None, environ=None, runner: Callable = subprocess.run,
           _kind_from_observe: bool = False, _expect: Optional[dict] = None) -> dict:
    """Set the named cells of KEY's row (or add the row with `add_name`); the one map writer."""
    cfg = configured(environ)
    if cfg is None:
        raise MapUnavailable(f"the map is off ({ROOM_KEY} / {DB_KEY} unset)")
    unknown = [c for c in values if c not in COLUMNS or c in ("Name", "Key")]
    if unknown:
        raise ValueError(f"not a writable column: {', '.join(unknown)}")
    if "Kind" in values and not _kind_from_observe:
        raise ValueError("Kind is written only by `observe`, from a verified task's room_agent_members")
    if "Kind" in values and values["Kind"] not in KINDS:
        raise ValueError(f"Kind is one of {', '.join(KINDS)}")
    if "Mentions" in values and values["Mentions"] not in (*MENTIONS, ""):
        raise ValueError(f"Mentions is one of {', '.join(MENTIONS)} (or empty)")
    if isinstance(values.get("Code-owner approval"), str):
        values = {**values, "Code-owner approval": values["Code-owner approval"].lower() in ("true", "yes", "1")}
    if (task_file is None) != bool(no_task):
        raise ValueError("a write names who it is for: task_file, or no_task (never both)")
    room, db = cfg
    who = ("--task-file", str(task_file)) if task_file else ("--no-task",)
    for attempt in (0, 1):
        rows, version = fetch(workspace, room, db, runner)
        if not isinstance(version, int) or isinstance(version, bool):
            raise MapUnavailable(f"{QUERY} returned no database version; refusing an unguarded write")
        matches = [r for r in rows if key.strip().lower() in keys_of(r)]
        if len(matches) > 1:
            raise LookupError(f"{key!r} is claimed by {len(matches)} map rows; fix the map first")
        row = matches[0] if matches else None
        if _expect and (row is None or any(row.get(k) != v for k, v in _expect.items())):
            raise LookupError(f"{key!r} no longer names the row that was classified; nothing written")
        if row is None and not add_name:
            raise LookupError(f"no row for {key!r} in the map; pass add_name to add it")
        if row is None:
            args = {"database": db, "op": "add", "rows": [{"Name": add_name, "Key": key, **values}]}
        else:
            args = {"database": db, "op": "update", "row": row["_row"], "values": values}
        args["if_version"] = version
        try:
            res = _action(workspace, "execute", room, MUTATE, args, runner, who)
        except MapUnavailable as e:
            if attempt == 0 and "VERSION_CONFLICT" in (e.code, str(e)):
                continue
            raise
        try:
            write_cache(workspace, to_roster(fetch(workspace, room, db, runner)[0]), room, db, _actor(environ))
        except (MapUnavailable, OSError):
            pass  # the write landed; only the cache refresh failed
        return res
    raise MapUnavailable(f"{MUTATE}: the map kept changing under this write")


def _trusted_members(task_file) -> "tuple[Optional[set], set, str]":
    """(agent mxids, other members, note) from a VERIFIED task envelope; agents None when untrusted."""
    import task_envelope  # noqa: PLC0415
    text = Path(task_file).read_text(encoding="utf-8")
    ws = Path(task_file).resolve().parent.parent
    if task_envelope.verify_text(text, ws).get("verdict") != "verified":
        return None, set(), "the task envelope is not verified; Kind is left as it is"
    headers = task_envelope.attested_task_headers(text, ws).headers

    def split(raw):
        raw = str(raw or "")
        cut = bool(re.search(r"\(\+\d+ more\)\s*$", raw))
        items = re.sub(r"\s*\(\+\d+ more\)\s*$", "", raw).split(",")
        return {m.strip() for m in items if _MXID.match(m.strip())}, cut
    if headers.get("room_agent_members") is None:
        return None, set(), "the task carries no room_agent_members; Kind is left as it is"
    agents, _ = split(headers.get("room_agent_members"))
    members, cut = split(headers.get("room_members"))
    # Only a complete member list proves someone is NOT an agent.
    return agents, (set() if cut else members - agents), ""


def observe(workspace, task_file, environ=None, runner: Callable = subprocess.run) -> "list[str]":
    """Correct Kind on rows whose Matrix ID the backend classified in this task's room."""
    agents, people, note = _trusted_members(task_file)
    if agents is None:
        return [note]
    cfg = configured(environ)
    if cfg is None:
        return [f"the map is off ({ROOM_KEY} / {DB_KEY} unset)"]
    rows, _ = fetch(workspace, *cfg, runner)
    done = []
    for row in rows:
        mxid = row.get("Matrix ID") or ""
        want = "agent" if mxid in agents else "person" if mxid in people else ""
        if want and row.get("Kind") != want and keys_of(row):
            record(workspace, keys_of(row)[0], {"Kind": want}, task_file=task_file, environ=environ,
                   runner=runner, _kind_from_observe=True, _expect={"_row": row.get("_row"), "Matrix ID": mxid})
            done.append(f"{keys_of(row)[0]}: Kind {row.get('Kind') or '(empty)'} -> {want}")
    return done


def _workspace() -> Path:
    from workspace_default import resolve_workspace  # noqa: PLC0415
    return Path(resolve_workspace())


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Read or update the shared Collaboration map.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("show")
    s.add_argument("--json", action="store_true")
    r = sub.add_parser("record")
    r.add_argument("key")
    r.add_argument("--set", action="append", default=[], metavar="COLUMN=VALUE")
    r.add_argument("--add", metavar="NAME", help="add the row with this Name when KEY has none")
    g = r.add_mutually_exclusive_group(required=True)
    g.add_argument("--task-file")
    g.add_argument("--no-task", action="store_true")
    o = sub.add_parser("observe")
    o.add_argument("--task-file", required=True)
    a = ap.parse_args(argv)
    ws = _workspace()
    try:
        if a.cmd == "show":
            cfg = configured()
            if cfg is None:
                print(f"the map is off ({ROOM_KEY} / {DB_KEY} unset)")
                return 0
            rows, version = fetch(ws, *cfg)
            if a.json:
                print(json.dumps({"version": version, "rows": rows}, ensure_ascii=False, indent=2))
            else:
                for row in rows:
                    print(f"{', '.join(keys_of(row)):<28} {row.get('Kind', ''):<7} "
                          f"{row.get('Notify via') or row.get('Matrix ID') or '-'}")
            return 0
        if a.cmd == "record":
            values = dict(kv.split("=", 1) for kv in a.set if "=" in kv)
            res = record(ws, a.key, values, task_file=a.task_file, no_task=a.no_task, add_name=a.add)
            print(json.dumps({"ok": True, "rows": res.get("rows"), "link": res.get("link")}))
            return 0
        for line in observe(ws, a.task_file):
            print(line)
        return 0
    except (MapUnavailable, MapRefused, LookupError, ValueError) as e:
        print(f"collab_map: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
