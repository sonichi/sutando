#!/usr/bin/env python3
"""The mention gate: a room task's result that names an agent without its mxid is refused.

Declared as this skill's `result_gate` (skills/MANIFEST.md); `src/result_publish.py` runs
`check(path, text)` before publishing. Only structured signals decide whether it applies (the task's
attested `channel_kind` is not `dm`, no skip marker); the roster is the task's `room_members` header
and the collaboration-intelligence stands. Any missing data publishes the body unchanged.
"""
from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path
from typing import Optional, Tuple

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]  # lint-workspace-resolution: allow-repo-root
ROSTER_SCRIPT = REPO / "skills" / "collaboration-intelligence" / "scripts" / "notify_reviewers.py"
for _p in (REPO / "src", HERE):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import agent_mentions as am  # noqa: E402


def _note(msg: str) -> None:
    print(f"agent-mentions: {msg}", file=sys.stderr)


def _headers(path: Path) -> "tuple[Optional[dict], bool]":
    """(the task's headers, whether its envelope verifies); only verified ones may exempt."""
    import local_task_protocol as protocol  # noqa: PLC0415
    import task_archive as archive  # noqa: PLC0415
    task_id = archive.task_id_from_filename(path.name)
    if task_id is None or not path.name.startswith("task-"):
        return None, False
    import task_envelope  # noqa: PLC0415
    ws = path.parent.parent
    found = archive.find_task_file(ws / "tasks", task_id) or protocol.find_archived_task(ws / "tasks", task_id)
    if found is None:
        return None, False
    text = found.read_text(encoding="utf-8")
    key_ws = ws
    if not task_envelope.key_path(ws).is_file():
        import workspace_default  # noqa: PLC0415
        key_ws = Path(workspace_default.resolve_workspace(migrate=False))
    verified = task_envelope.verify_text(text, key_ws).get("verdict") == "verified"
    return task_envelope.attested_task_headers(text, key_ws).headers, verified


def _enabled_for(headers: dict) -> bool:
    """True when the task's room is listed in the manifest config AGENT_MENTIONS_ROOMS (empty: off)."""
    import skill_config  # noqa: PLC0415
    rooms = skill_config.config_value("AGENT_MENTIONS_ROOMS", manifest=HERE.parent / "manifest.json").split()
    return any((headers.get(k) or "").strip() in rooms for k in ("channel_id", "source_room_id"))


def _skipped(text: str) -> bool:
    import result_markers  # noqa: PLC0415
    return any(a.kind == "skip" for a in result_markers.parse_markers(text).actions)


def _roster() -> dict:
    """{stand mxid: label} from the collaboration-intelligence loader; {} when it cannot be read.

    A `_`-prefixed key is meta, and one malformed entry is skipped (noted) without dropping the rest."""
    try:
        spec = importlib.util.spec_from_file_location("_notify_reviewers_roster", ROSTER_SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        rows = mod.load_roster()
        items = list(rows.items())
    except (SystemExit, Exception) as exc:  # noqa: BLE001 — a missing roster is not a reason to hold a result
        _note(f"roster unreadable ({type(exc).__name__}: {exc}); roster agents not checked")
        return {}
    out = {}
    for key, entry in items:
        if str(key).startswith("_"):
            continue
        try:
            stand = str(entry.get("stand") or "").strip()
            label = entry.get("stand_label")
            if stand and ":" in stand:
                out[stand if stand.startswith("@") else "@" + stand] = label if isinstance(label, str) else ""
        except Exception as exc:  # noqa: BLE001 — one bad entry must not disable the gate
            _note(f"roster entry {str(key)!r} skipped ({type(exc).__name__}: {exc})")
    return out


def _members(field: object) -> "tuple[set, bool]":
    """(mxids a `room_members` header lists, whether the list was cut by `(+N more)`)."""
    raw = str(field or "")
    cut = bool(re.search(r"\(\+\d+ more\)\s*$", raw))
    items = re.sub(r"\s*\(\+\d+ more\)\s*$", "", raw).split(",")
    return {m.strip() for m in items if m.strip().startswith("@") and ":" in m}, cut


def _agent_members(headers: dict, verified: bool) -> "tuple[set, str, set]":
    """(agent mxids to check, a note when the check is partial, the visible room_members).

    `room_agent_members` is the whole agent list: an empty one means the room has no agents, so
    nothing is checked. Absent or unparseable, it falls back to `room_members` (agent-shaped
    localparts, partial when cut); the global roster never adds candidates. Only a verified
    envelope's list is final: an unsigned file's header could be forged, so it is ignored."""
    raw = headers.get("room_agent_members")
    if raw is not None and verified and (not str(raw).strip() or _members(raw)[0]):
        return _members(raw)[0], "", set()
    members, cut = _members(headers.get("room_members"))
    more = re.search(r"\(\+\d+ more\)", str(headers.get("room_members") or ""))
    parts = []
    if raw is not None and not verified:
        parts.append("the task envelope is not verified, so room_agent_members is ignored")
    if members and cut:
        parts.append(f"room_members is truncated {more.group(0)} and no trusted room_agent_members; "
                     "agents beyond the visible list are not checked")
    elif not members:
        parts.append("no room_members or trusted room_agent_members; no agent is checked")
    note = "partial check: " + "; ".join(parts) if parts else ""
    return {m for m in members if am.is_agent_mxid(m)}, note, members


def check(path, text: str) -> Tuple[str, str]:
    """(refusal or "", the body to publish); the only change is dropping the `~` of an opt-out."""
    try:
        headers, verified = _headers(Path(path))
        kind = (headers or {}).get("channel_kind", "").strip().lower()
        if not kind or kind == "dm" or not _enabled_for(headers) or _skipped(text):
            return "", text
    except Exception as exc:  # noqa: BLE001
        _note(f"task unreadable ({type(exc).__name__}: {exc}); not checked")
        return "", text
    try:
        roster = _roster()
        known, partial, visible = _agent_members(headers, verified)
        known |= {m for m in roster if m in visible}
        if partial:
            _note(partial)
        me = (headers.get("receiving_instance") or "").strip().lower() if verified else ""
        table = {m: forms for m, forms in am.aliases(sorted(known), roster).items() if m.lower() != me}
        missing = am.unmentioned(text, table)
    except Exception as exc:  # noqa: BLE001
        _note(f"matching failed ({type(exc).__name__}: {exc}); not checked")
        return "", text
    lines = "; ".join(f'"{name}" is named without a mention: add {mxid}, or write ~{name} if it should not notify'
                      for name, mxid in missing)
    if lines:
        return f"{lines}. A name in plain text notifies no one", text
    try:
        return "", am.strip_optouts(text, table)
    except Exception as exc:  # noqa: BLE001
        _note(f"opt-out marker not removed ({type(exc).__name__}: {exc})")
        return "", text
