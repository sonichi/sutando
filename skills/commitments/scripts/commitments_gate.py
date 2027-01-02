#!/usr/bin/env python3
"""The intake gate: a result for an owner's message must record whether it made a commitment.

Declared as this skill's `result_gate` (skills/MANIFEST.md); `src/result_publish.py` runs
`check(path, text)` before publishing. It decides on structured signals only, never on the
message's words: the result is a `task-*` result, its task file is the owner's (`access_tier`
owner or absent) and an ordinary message (no cron or switch-card source, card click or event playbook header).
Headers come from `task_envelope.attested_task_headers`: the strict task-last parse, or the
gateway's trailing headers only when the file declares `task_layout: mid` above `task:` and its
envelope HMAC verifies. An unsigned, invalid or tampered file is read strictly, so its trailing tier
is unseen and the message counts as the owner's: such a reply still needs its marker.
Such a body must carry a line `commitment: <id>` for each row this task recorded (the row's
`from` is the task), and only those, or `commitment: none` when it recorded none. The agent judges intent; the gate only requires that
the judgement was written down. A marker line is exactly `commitment: none` or `commitment: <id>`
on a line of its own; such lines are removed from every task's published body, gated or not.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Optional, Tuple

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]  # lint-workspace-resolution: allow-repo-root
for _p in (REPO / "src", HERE):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

MARKER = re.compile(r"^[ \t]*commitment:[ \t]*(none|cm-[0-9a-f]{8})[ \t]*(?:\n|$)", re.M)
EXEMPT_HEADERS = ("hitl_click", "card_click", "event_type", "playbook")
EXEMPT_SOURCES = ("cron", "switch-card")


def _workspace(workspace: Optional[Path]) -> Path:
    if workspace is not None:
        return Path(workspace)
    from workspace_default import resolve_workspace  # noqa: PLC0415
    return resolve_workspace(migrate=False)


def _task_headers(path: Path, workspace: Path) -> Tuple[Optional[str], Optional[dict]]:
    import local_task_protocol as protocol  # noqa: PLC0415
    import task_archive as archive  # noqa: PLC0415
    from task_envelope import attested_task_headers  # noqa: PLC0415
    task_id = archive.task_id_from_filename(path.name)
    if task_id is None or not path.name.startswith("task-"):
        return None, None
    tasks_dir = path.parent.parent / "tasks"
    found = archive.find_task_file(tasks_dir, task_id) or protocol.find_archived_task(tasks_dir, task_id)
    if found is None:
        return task_id, None
    return task_id, attested_task_headers(found.read_text(encoding="utf-8"), workspace).headers


def _owner_message(h: dict) -> bool:
    if (h.get("access_tier") or "owner").strip().casefold() != "owner":
        return False
    if (h.get("source") or "").strip().casefold() in EXEMPT_SOURCES:
        return False
    if (h.get("mentions_you") or "").strip().casefold() == "false":
        return False
    return not any((h.get(k) or "").strip() for k in EXEMPT_HEADERS)


def check(path, text: str, workspace: Optional[Path] = None) -> Tuple[str, str]:
    """(refusal or "", the body to publish)."""
    refusal, body = _commitment(path, text, workspace)
    return (refusal, body) if refusal else _open_ask(Path(path), body, workspace)


def _open_ask(path: Path, body: str, workspace: Optional[Path]) -> Tuple[str, str]:
    """open_asks' one question; nothing changes while it is off, and a fault of it holds no result."""
    try:
        import open_asks  # noqa: PLC0415
        if not open_asks.on(open_asks.holder()):
            return "", body
        workspace = _workspace(workspace)
        task_id, headers = _task_headers(path, workspace)
        if headers is None or not _owner_message(headers):
            return "", open_asks.MARKER.sub("", body)
        return open_asks.gate(task_id, body, workspace)
    except Exception:  # noqa: BLE001
        return "", body


def _commitment(path, text: str, workspace: Optional[Path]) -> Tuple[str, str]:
    path = Path(path)
    if text.lstrip().startswith("[deduped:"):
        return "", MARKER.sub("", text)
    workspace = _workspace(workspace)
    task_id, headers = _task_headers(path, workspace)
    if headers is None or not _owner_message(headers):
        return "", MARKER.sub("", text)
    values = MARKER.findall(text)
    how = ("add a line `commitment: none` when the owner's message defers nothing, or record each "
           "deferred ask first (python3 skills/commitments/scripts/commitments.py add ... --from "
           f"{task_id}) and add `commitment: <id>` per row")
    if not values:
        return f"{task_id} answers the owner and records no commitment decision; {how}", text
    ids = [v for v in values if v != "none"]
    if ids and len(ids) != len(values):
        return f"{task_id}: `commitment: none` beside a commitment id; keep one or the other", text
    import commitments_store as store  # noqa: PLC0415
    mine = {r.get("id") for r in store.read(Path(workspace)) if r.get("from_task") == task_id}
    if not ids and mine:
        return (f"{task_id} recorded {', '.join(sorted(mine))}, so `commitment: none` is not true; "
                "add `commitment: <id>` for each"), text
    if set(ids) != mine:
        missing, extra = sorted(mine - set(ids)), sorted(set(ids) - mine)
        why = "; ".join(x for x in (f"not named: {', '.join(missing)}" if missing else "",
                                    f"not recorded from this task: {', '.join(extra)}" if extra else "") if x)
        return f"{task_id}: the commitment lines must name every row recorded from this task ({why}); {how}", text
    return "", MARKER.sub("", text)
