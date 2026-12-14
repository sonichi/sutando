#!/usr/bin/env python3
"""The shared Collaboration map: one Room Commons database that every agent reads and updates.

The room and database come from this skill's manifest `config` (COLLAB_MAP_ROOM,
COLLAB_MAP_DATABASE) through src/skill_config.py; both empty means the map is off and the host
rosters answer as before. Reads and writes are room Actions (`room.commons.databases.query` /
`.mutate`) sent as this session's own agent through the room-ops capability, run as a child
process so no credential enters this process. Columns are matched by NAME, so a row any agent
edits in the table reads the same here.

When the room is reachable its rows are the roster, and the read is cached on this host. When it
is not, the cache answers first and the host rosters (`roster_union.host_rosters`) after it, so a
lookup degrades instead of failing. Every write goes through `record`: read the database version,
change only the named cells of one row, send `if_version`, and on a version conflict read again
and retry once. `observe` sets Kind from a verified task's trusted `room_agent_members`, never
from what someone typed.

    collab_map.py show [--json]
    collab_map.py record KEY --set COLUMN=VALUE ... (--task-file TASK | --no-task) [--add NAME]
    collab_map.py observe --task-file TASK
"""
from __future__ import annotations

import argparse
import datetime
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
CACHE_LEAF = Path("data") / "collaboration-intelligence" / "collab-map-cache.json"
TIMEOUT_SEC = 60.0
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
    """The room could not be read or written; nothing is known about the map from this call."""


def _value(key: str, environ=None) -> str:
    import skill_config  # noqa: PLC0415
    return skill_config.config_value(key, MANIFEST, environ=environ)


def configured(environ=None) -> "Optional[tuple[str, str]]":
    """(room, database), or None when either is unset: the map is off."""
    room, db = _value(ROOM_KEY, environ), _value(DB_KEY, environ)
    return (room, db.removeprefix("db:")) if room and db else None


def room_ops_cli(workspace) -> Optional[Path]:
    """The installed room-ops command: the workspace's skills first, then this checkout's."""
    for base in (Path(workspace) / "skills", REPO / "skills"):
        for name in CAPABILITY_SKILLS:
            p = base / name / CLI_MODULE
            if p.is_file():
                return p
    return None


def _action(workspace, verb: str, room: str, action: str, arguments: dict, runner: Callable,
            extra: "tuple[str, ...]" = ()) -> dict:
    """One room Action's result dict; MapUnavailable for anything but a completed call."""
    cli = room_ops_cli(workspace)
    if cli is None:
        raise MapUnavailable(f"no room Action capability installed ({' or '.join(CAPABILITY_SKILLS)})")
    argv = [sys.executable, str(cli), "action", verb, room, action, "--args", json.dumps(arguments), *extra]
    try:
        done = runner(argv, capture_output=True, text=True, timeout=TIMEOUT_SEC)
        out = json.loads(done.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        raise MapUnavailable(f"{action}: {type(e).__name__}") from None
    if not isinstance(out, dict) or out.get("ok") is not True or not isinstance(out.get("result"), dict):
        why = out.get("code") or out.get("reason") if isinstance(out, dict) else "not a JSON object"
        raise MapUnavailable(f"{action}: {why or 'not completed'}")
    return out["result"]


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
    keys = [k.strip() for k in str(row.get("Key") or "").split(",") if k.strip()]
    if keys:
        return keys
    name = re.sub(r"[^a-z0-9]+", "-", str(row.get("Name") or "").lower()).strip("-")
    return [name] if name else []


def to_roster(rows) -> dict:
    """Map rows in the roster shape roster_union and both readers already understand."""
    out: dict = {}
    for row in rows:
        keys = keys_of(row)
        if not keys:
            continue
        kind = str(row.get("Kind") or "").lower()
        mxid, notify = row.get("Matrix ID") or "", row.get("Notify via") or ""
        entry = {"who": row.get("Name") or "", "kind": kind, "map_row": row.get("_row") or ""}
        if notify.lower().startswith(REFUSE_PREFIX):
            entry["refusal_basis"] = notify[len(REFUSE_PREFIX):].strip() or notify
        else:
            stand = notify if _MXID.match(notify) else (mxid if kind == "agent" and _MXID.match(mxid) else "")
            if stand:
                entry["stand"] = stand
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
        if row.get("Code-owner approval") is True:
            entry["code_owner_approval"] = True
        out[keys[0]] = entry
        for alias in keys[1:]:
            out.setdefault(alias, {**entry, "same_actor_as": keys[0]})
    return out


def cache_path(workspace) -> Path:
    return Path(workspace) / CACHE_LEAF


def write_cache(workspace, roster: dict, room: str, db: str) -> Path:
    p = cache_path(workspace)
    p.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"_map": {"room": room, "database": db, "fetched_at": stamp}, **roster},
                              indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, p)
    return p


def roster_sources(workspace, legacy: "list[tuple[str, Path]]", environ=None,
                   runner: Callable = subprocess.run) -> "list[tuple[str, Path]]":
    """The (label, path) list a reader hands roster_union, NEAREST FIRST.

    Map off: `legacy` unchanged. Map read: its rows only. Room unreachable: the last cached read,
    then `legacy` behind it, with the reason on stderr so a fallback never reads as the map.
    """
    cfg = configured(environ)
    if cfg is None:
        return legacy
    room, db = cfg
    try:
        rows, _ = fetch(workspace, room, db, runner)
        return [("commons", write_cache(workspace, to_roster(rows), room, db))]
    except (MapUnavailable, OSError) as e:
        cached = cache_path(workspace)
        print(f"collaboration map unreachable ({e}); using "
              + ("this host's last read of it, then " if cached.is_file() else "")
              + "the host rosters", file=sys.stderr)
        return ([("commons-cache", cached)] if cached.is_file() else []) + legacy


def _find(rows, key: str) -> Optional[dict]:
    k = key.strip().lower()
    return next((r for r in rows if k in (x.lower() for x in keys_of(r))), None)


def record(workspace, key: str, values: dict, *, task_file=None, no_task: bool = False,
           add_name: Optional[str] = None, environ=None, runner: Callable = subprocess.run) -> dict:
    """Set the named cells of KEY's row (or add the row with `add_name`); the one map writer."""
    cfg = configured(environ)
    if cfg is None:
        raise MapUnavailable(f"the map is off ({ROOM_KEY} / {DB_KEY} unset)")
    unknown = [c for c in values if c not in COLUMNS or c in ("Name", "Key")]
    if unknown:
        raise ValueError(f"not a writable column: {', '.join(unknown)}")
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
        row = _find(rows, key)
        if row is None and not add_name:
            raise LookupError(f"no row for {key!r} in the map; pass add_name to add it")
        if row is None:
            args = {"database": db, "op": "add", "rows": [{"Name": add_name, "Key": key, **values}]}
        else:
            args = {"database": db, "op": "update", "row": row["_row"], "values": values}
        if version is not None:
            args["if_version"] = version
        try:
            res = _action(workspace, "execute", room, MUTATE, args, runner, who)
        except MapUnavailable as e:
            if attempt == 0 and "VERSION_CONFLICT" in str(e):
                continue
            raise
        try:
            write_cache(workspace, to_roster(fetch(workspace, room, db, runner)[0]), room, db)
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
            record(workspace, keys_of(row)[0], {"Kind": want}, task_file=task_file,
                   environ=environ, runner=runner)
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
    except (MapUnavailable, LookupError, ValueError) as e:
        print(f"collab_map: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
