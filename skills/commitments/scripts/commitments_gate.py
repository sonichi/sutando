#!/usr/bin/env python3
"""The intake gate: a result for an owner's message must record whether it made a commitment.

Declared as this skill's `result_gate` (skills/MANIFEST.md); `src/result_publish.py` runs
`check(path, text)` before publishing. It decides on structured signals only, never on the
message's words: the result is a `task-*` result, its task file is the owner's (`access_tier`
owner or absent) and an ordinary message (no cron source, card click or event playbook header).
Headers come from the strict task-last parse, or, when `task_layout: mid` sits above `task:`, from
the gateway's trusted task-mid scan: its body is one line and its `access_tier` is written below it,
last, so a tier typed into the message cannot win.
Such a body must carry a line `commitment: <id>` for each row this task recorded (the row's
`from` is the task), and only those, or `commitment: none` when it recorded none. The agent judges intent; the gate only requires that
the judgement was written down. The marker lines are removed from the published body.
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

MARKER = re.compile(r"^[ \t]*commitment:[ \t]*(\S+)[ \t]*(?:\n|$)", re.M)
EXEMPT_HEADERS = ("hitl_click", "card_click", "event_type", "playbook")
EXEMPT_SOURCES = ("cron",)


def _task_headers(path: Path) -> Tuple[Optional[str], Optional[dict]]:
    import local_task_protocol as protocol  # noqa: PLC0415
    import task_archive as archive  # noqa: PLC0415
    task_id = archive.task_id_from_filename(path.name)
    if task_id is None or not path.name.startswith("task-"):
        return None, None
    tasks_dir = path.parent.parent / "tasks"
    found = archive.find_task_file(tasks_dir, task_id) or protocol.find_archived_task(tasks_dir, task_id)
    if found is None:
        return task_id, None
    raw = found.read_text(encoding="utf-8")
    parsed = protocol.parse_task_headers(raw)
    # Only the gateway's prefix may opt into the trusted task-mid layout.
    if (parsed.headers.get("task_layout") or "").strip() == "mid":
        parsed = protocol.parse_task_headers_trusted(raw)
    return task_id, parsed.headers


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
    path = Path(path)
    if text.lstrip().startswith("[deduped:"):
        return "", text
    task_id, headers = _task_headers(path)
    if headers is None or not _owner_message(headers):
        return "", text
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
    if workspace is None:
        from workspace_default import resolve_workspace  # noqa: PLC0415
        workspace = resolve_workspace(migrate=False)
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
