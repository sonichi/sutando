"""One line in the room for an item that is still open, at most once per item: by `wait`, when a run hands the work
to the main session, else by the keepawake run once nobody did anything for OVERDUE_S. The item stays open and is
not held; no card is sent.

The line is a message about the task under one fixed name. The drain withdraws it at its send once the item is
answered or held, and the name's own traces (file, claim, outbox item) are the only record that it was said."""
from __future__ import annotations

import time
from pathlib import Path

from ... import delivery_destination, proactive_routing, task_hold
from .task_fields import list_open_tasks, task_fields, valid_mxid

WAIT_LINE = "I've got this. It needs a step I can't do in this run; I'll answer here."
OVERDUE_LINE = "I got this, but it isn't done yet. Please ask my owner if it's urgent."
OVERDUE_S = 20 * 60
# Older than this, a line would only surprise the room: an update must not speak up for a backlog.
TOO_OLD_S = 2 * 60 * 60


def _was_said(result_dir: Path, notice: Path) -> bool:
    """Whether the line was ever queued. The drain moves it from file to claim to outbox item, so looking in that
    order, twice, misses none on its way; an outbox that cannot be read may hold it, so it counts as said."""
    from . import cli
    return any(notice.exists() or cli._line_claimed(result_dir, notice) or cli._line_items(result_dir, notice) != []
               for _ in range(2))


def say(result_dir: Path, tid: str, fields: dict, line: str) -> bool:
    """Queue `line` in the item's room and thread, to its sender; False when this item had its line, or is answered
    or held by now. Under the send lock, so no answer lands between that check and the line."""
    from . import cli
    room, sender = fields.get("room_id") or "", fields.get("sender") or ""
    if not room:
        return False
    lead = [f"[channel: {room}]"] + ([f"[thread: {fields['thread_root']}]"] if fields.get("thread_root") else [])
    body = "\n".join(lead) + "\n" + (f"{sender} " if valid_mxid(sender) else "") + line + "\n"
    notice = result_dir / proactive_routing.about_task_filename(tid, task_hold.STILL_OPEN_TS)
    with delivery_destination.send_lock(result_dir):
        if (cli.task_settled(result_dir, tid) or task_hold.read(result_dir, tid) is not None
                or _was_said(result_dir, notice)):
            return False
        return cli._publish_once(notice, body)


def _is_message(item: dict) -> bool:
    return (item.get("event_type") or "room.mention") == "room.mention"


def sweep(cfg: dict, result_dir: Path, task_dir: Path, instance: str = "", now: "float | None" = None) -> int:
    """Say OVERDUE_LINE for each message still open after OVERDUE_S that is neither held nor answered."""
    now, me, said = time.time() if now is None else now, (cfg.get("AGENT_MXID") or "").lower(), 0
    for item in list_open_tasks(task_dir, result_dir, instance):
        tid, path = item["task_id"], Path(item["task_file"])
        try:
            age = now - path.stat().st_mtime
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        # Another agent's own line of this kind gets none back, or two agents would answer each other for good.
        if (not OVERDUE_S <= age <= TOO_OLD_S or not _is_message(item) or (item.get("sender") or "").lower() == me
                or WAIT_LINE in text or OVERDUE_LINE in text):
            continue
        fields = task_fields(path, result_dir, instance) or {}
        said += say(result_dir, tid, fields, OVERDUE_LINE)
    return said
