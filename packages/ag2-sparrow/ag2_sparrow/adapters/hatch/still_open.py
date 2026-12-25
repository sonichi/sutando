"""One line in the room for an item that is still open, so nobody waits in silence: by `wait`, when a run hands the
work to the main session; by the keepawake run once nobody did anything for OVERDUE_S; and by it LATE_S after `wait`
when no answer came. The item stays open and is not held; no card is sent.

Each is a message about the task under a fixed name. The drain withdraws it at its send once the item is answered or
held, and the name's own traces (file, claim, outbox item) are the only record that it was said."""
from __future__ import annotations

import re
import time
from pathlib import Path

from ... import delivery_destination, outbox, proactive_routing, task_hold, task_io
from .task_fields import list_open_tasks, own_words, task_fields, valid_mxid

WAIT_LINE = "I've got this. It needs a step I can't do in this run; I'll answer here."
OVERDUE_LINE = "I got this, but it isn't done yet. Please ask my owner if it's urgent."
OWNER_OVERDUE_LINE = "I got this, but it isn't done yet. If it's urgent, please write to me again here."
LATE_LINE = "I haven't finished this yet. If you still need it, please write to me again here."
_A_LINE = re.compile(r"(?:@.{1,255}?\s)?(?:" + "|".join(
    map(re.escape, (WAIT_LINE, OVERDUE_LINE, OWNER_OVERDUE_LINE, LATE_LINE))) + ")")
OVERDUE_S, LATE_S = 20 * 60, 30 * 60
# Older than this, an overdue line would only surprise the room: an update must not speak up for a backlog.
TOO_OLD_S = 2 * 60 * 60
# `wait` promised an answer, so its late line may come after a night's sleep.
LATE_TOO_OLD_S = 24 * 60 * 60


def _notice(result_dir: Path, tid: str, ts: int) -> Path:
    return result_dir / proactive_routing.about_task_filename(tid, ts)


def _was_said(result_dir: Path, notice: Path) -> bool:
    """Whether the line was ever queued. The drain moves it from file to claim to outbox item, so looking in that
    order, twice, misses none on its way; an outbox that cannot be read may hold it, so it counts as said."""
    from . import cli
    return any(notice.exists() or cli._line_claimed(result_dir, notice) or cli._line_items(result_dir, notice) != []
               for _ in range(2))


def _traces(result_dir: Path) -> "dict[str, tuple[float, bool]] | None":
    """Each queued line about a task by its name: when it last moved, and False for one that was given up or
    withdrawn. In the drain's order, like `_was_said`; None when an outbox item cannot be read."""
    root, found = result_dir / proactive_routing.PROACTIVE_OUTBOX_DIRNAME, {}
    paths = [(p.stem, p, True) for p in result_dir.glob("proactive-about-*.txt")]
    paths += [(delivery_destination.claim_base(p.name), p, True) for p in result_dir.glob("proactive-about-*.sending.*")]
    for item in outbox.list_items(root):
        if item.get("unreadable"):
            return None
        item_id = str(item.get("item_id") or "")
        paths.append((item_id.rsplit("~", 1)[0], outbox._item_path(root, item_id), item.get("status") != "PARKED"))
    for name, path, stands in paths:
        try:
            found[name] = max(found.get(name, (0.0, False)), (path.stat().st_mtime, stands))
        except OSError:  # moved on meanwhile
            continue
    return found


def say(result_dir: Path, tid: str, fields: dict, line: str, ts: int) -> "bool | None":
    """Queue `line` in the item's room and thread, to its sender. None when it has no room, or is answered or held by
    now; False when it had its line. Under the send lock, so no answer lands between that check and the line."""
    from . import cli
    room, sender = fields.get("room_id") or "", fields.get("sender") or ""
    if not room:
        return None
    lead = [f"[channel: {room}]"] + ([f"[thread: {fields['thread_root']}]"] if fields.get("thread_root") else [])
    body = "\n".join(lead) + "\n" + (f"{sender} " if valid_mxid(sender) else "") + line + "\n"
    first = (task_hold.LATE_TS,) if ts == task_hold.LATE_TS else (task_hold.WAIT_TS, task_hold.OVERDUE_TS)
    with delivery_destination.send_lock(result_dir):
        if cli.task_settled(result_dir, tid) or task_hold.read(result_dir, tid) is not None:
            return None
        if any(_was_said(result_dir, _notice(result_dir, tid, t)) for t in first):
            return False
        return cli._publish_once(_notice(result_dir, tid, ts), body)


def is_message(item: dict) -> bool:
    return (item.get("event_type") or "room.mention") == "room.mention"


def _due(traces: dict, result_dir: Path, tid: str, arrived: float, now: float) -> "int | None":
    """Which line the item is owed now: by its age, or by when `wait` spoke for it or its overdue line was given up."""
    waited, overdue = (traces.get(_notice(result_dir, tid, ts).stem) for ts in (task_hold.WAIT_TS, task_hold.OVERDUE_TS))
    if waited is None and overdue is None:
        return task_hold.OVERDUE_TS if OVERDUE_S <= now - arrived <= TOO_OLD_S else None
    if waited is None and overdue[1]:
        return None
    return task_hold.LATE_TS if LATE_S <= now - (waited or overdue)[0] <= LATE_TOO_OLD_S else None


def sweep(cfg: dict, result_dir: Path, task_dir: Path, instance: str = "", now: "float | None" = None) -> int:
    """Say the line that is due for each message still open that is neither held nor answered. One line speaks for
    every open message its sender had written in that room by then."""
    now, me, said = time.time() if now is None else now, (cfg.get("AGENT_MXID") or "").lower(), 0
    items, traces = [], _traces(result_dir)
    if traces is None:
        return 0
    for item in list_open_tasks(task_dir, result_dir, instance):
        try:
            items.append((item, Path(item["task_file"]).stat().st_mtime))
        except OSError:
            continue
    for item, arrived in items:
        tid, sender = item["task_id"], (item.get("sender") or "").lower()
        # Another agent's own line of this kind gets none back, or two agents would answer each other for good.
        if (not is_message(item) or item.get("held") or sender == me
                or _A_LINE.fullmatch(own_words(Path(item["task_file"])))):
            continue
        ts = _due(traces, result_dir, tid, arrived, now)
        if ts is None or any(
                (line := traces.get(_notice(result_dir, other["task_id"], ts).stem)) and line[1] and line[0] >= arrived
                for other, _arrived in items
                if (other.get("sender") or "").lower() == sender and other.get("room_id") == item.get("room_id")):
            continue
        words = (LATE_LINE if ts == task_hold.LATE_TS
                 else OWNER_OVERDUE_LINE if task_io.turn_policy(item).kind == task_io.OWNER else OVERDUE_LINE)
        if say(result_dir, tid, task_fields(Path(item["task_file"]), result_dir, instance) or {}, words, ts):
            traces[_notice(result_dir, tid, ts).stem] = (now, True)
            said += 1
    return said
