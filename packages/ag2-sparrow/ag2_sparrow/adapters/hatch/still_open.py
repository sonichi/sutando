"""One line in the room for an item that is still open, so nobody waits in silence: by `wait`, when a run hands the
work to the main session; by the keepawake run once nobody did anything for OVERDUE_S; and by it LATE_S after `wait`
when no answer came. The item stays open and is not held; no card is sent.

Each is a message about the task under a fixed name. The drain withdraws it at its send once the item is answered or
held, and the name's own traces (file, claim, outbox item) are the only record that it was said."""
from __future__ import annotations

import html
import re
import time
import unicodedata
import urllib.parse
from pathlib import Path

from ... import delivery_destination, outbox, proactive_routing, task_hold, task_io
from .task_fields import MXID_RE, list_open_tasks, own_words, task_fields, valid_mxid

WAIT_LINE = "I've got this. It needs a step I can't do in this run; I'll answer here."
OVERDUE_LINE = "I got this, but it isn't done yet. Please ask my owner if it's urgent."
OWNER_OVERDUE_LINE = "I got this, but it isn't done yet. If it's urgent, please write to me again here."
LATE_LINE = "I haven't finished this yet. If you still need it, please write to me again here."
# Tags and marks that only shape text, as a server or a client adds them; none carries a word. "_" may be part of an
# address or a name too, so those are read before anything is taken out.
_TAG = r"</?(?:b|i|u|s|p|em|del|br|code|span|strong|mx-reply)\s*/?>"
_MARK = rf"[*~`]|{_TAG}"
_SHAPING = re.compile(rf"_|{_MARK}", re.I)
_LEAD_LINK = re.compile(r"\[(?P<text>[^\[\]]{1,255})\]\((?P<to>[^()\s]{1,2048})\)"
                        r"|<a\s+href=[\"'](?P<href>[^\"'<>\s]{1,2048})[\"']\s*>"
                        rf"(?P<label>(?:[^<>]|{_TAG}){{1,255}})</a>", re.I)
_BEFORE_MENTION = re.compile(rf"(?:[\s_]|{_MARK})*", re.I)
# What a mention may be followed by; none of it is a word.
_AFTER_MENTION = re.compile(rf"(?:[\s:,\u2013\u2014_-]|{_MARK})*", re.I)


def _member(target: str) -> str:
    """The person's or agent's address a link leads to, as the id itself or matrix.to's link to it; else ""."""
    target = urllib.parse.unquote(target)
    url = urllib.parse.urlsplit(target)
    if url.scheme in ("http", "https") and url.hostname == "matrix.to" and url.path in ("", "/") and not url.query:
        target = url.fragment.removeprefix("/").split("?", 1)[0]
    return target if valid_mxid(target) else ""


def _same_id(who: str) -> str:
    """The form in which two spellings are one member: only the server name's letter case says nothing."""
    local, _, server = who.partition(":")
    return f"{local}:{server.lower()}"


def _called(name: str) -> str:
    """A display name as a mention's label is compared: without a leading @, a trailing colon or comma, or marks."""
    return _plain(re.sub(_MARK, "", name, flags=re.I)).strip(" :,").removeprefix("@").strip()


def _address_at(text: str, at: int) -> "tuple[str, int]":
    """(the member's address that stands at `at`, where what follows it begins); ("", `at`) when none does."""
    found = MXID_RE.match(text, at)
    if not found or not valid_mxid(found[0]):
        return "", at
    end = _AFTER_MENTION.match(text, found.end()).end()
    return (found[0], end) if end > found.end() or end == len(text) else ("", at)


def _names_only(label: str, who: str, name: str) -> bool:
    """Whether a link's label is nothing but `who`'s address, its local part, or `name`, the display name known for it."""
    at = _BEFORE_MENTION.match(label).end()
    address, end = _address_at(label, at)
    if address:
        return end == len(label) and _same_id(address) == _same_id(who)
    local = re.sub(_MARK, "", label, flags=re.I).strip().rstrip(" :,").removeprefix("@")
    return local == who[1:].split(":", 1)[0] or bool(name) and _called(label) == _called(name)


def _one_mention(text: str, at: int, names: dict) -> "tuple[str, int, bool]":
    """(the member's address `text` names at `at`, where what follows begins, whether that is only a mention); ("",
    `at`, True) when it names none. A link is only a mention when its label says no more than whom it leads to; any
    other label may hold the sender's own words."""
    start = _BEFORE_MENTION.match(text, at).end()
    link = _LEAD_LINK.match(text, start)
    who = _member(link["to"] or link["href"]) if link else ""
    if who:
        label = link["text"] or link["label"]
        return who, _AFTER_MENTION.match(text, link.end()).end(), _names_only(label, who, names.get(_same_id(who)) or "")
    who, end = _address_at(text, start)
    return (who, end, True) if who else ("", at, True)


def _lead_mention(text: str, names: dict) -> "tuple[str, str, bool]":
    """(the one member `text` starts by naming, once or several times in a row; the text after that; whether each was
    only a mention). A second member, and any word in between, stays the sender's own."""
    named, at, only = "", 0, True
    while True:
        who, end, mention = _one_mention(text, at, names)
        if not who or named and _same_id(who) != named:
            return named, text[at:], only
        named, at, only = _same_id(who), end, only and mention


def _plain(text: str) -> str:
    """`text` with straight quotes, single spaces, no invisible characters and one letter case."""
    text = unicodedata.normalize("NFKC", text)
    text = "".join("'" if c in "\u2018\u2019\u02bc\u2032" else c for c in text if unicodedata.category(c) != "Cf")
    return " ".join(text.split()).casefold()


_LINES = {_plain(line) for line in (WAIT_LINE, OVERDUE_LINE, OWNER_OVERDUE_LINE, LATE_LINE)}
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


# What came of `say`: queued now; this item had its line; it has no room, or is answered or held by now; it is
# itself such a line, and its sender had the one line that is said back to exactly these words there.
QUEUED, TOLD, CLOSED, REPEATED = "queued", "told", "closed", "repeated"


def say(result_dir: Path, tid: str, fields: dict, line: str, ts: int) -> str:
    """Queue `line` in the item's room and thread, to its sender. Under the send lock, so no answer lands between the
    checks and the line."""
    from . import cli
    room, sender = fields.get("room_id") or "", fields.get("sender") or ""
    if not room:
        return CLOSED
    lead = [f"[channel: {room}]"] + ([f"[thread: {fields['thread_root']}]"] if fields.get("thread_root") else [])
    body = "\n".join(lead) + "\n" + (f"{sender} " if valid_mxid(sender) else "") + line + "\n"
    first = (task_hold.LATE_TS,) if ts == task_hold.LATE_TS else (task_hold.WAIT_TS, task_hold.OVERDUE_TS)
    with delivery_destination.send_lock(result_dir):
        if cli.task_settled(result_dir, tid) or task_hold.read(result_dir, tid) is not None:
            return CLOSED
        if any(_was_said(result_dir, _notice(result_dir, tid, t)) for t in first):
            return TOLD
        same, bare = _line_in(Path(fields.get("task_file") or ""), result_dir)
        if same and (bare and ts == task_hold.LATE_TS or not task_hold.first_for(
                result_dir, "\n".join((room, fields.get("thread_root") or "", sender.lower(), same)), tid)):
            return REPEATED
        return QUEUED if cli._publish_once(_notice(result_dir, tid, ts), body) else TOLD


def _line_in(task_file: Path, result_dir: Path) -> "tuple[str, bool]":
    """(what a message says when it is one of these lines and nothing else but a mention before it, True); ("", False)
    for any other, one that cannot be parsed included. A member link before the line whose label is not known to be a
    name is the sender's own words: then (the whole message, False), so that two agents whose names nobody here knows
    stop repeating it too."""
    try:
        words = html.unescape(own_words(task_file))
        h = task_io.attested_headers(task_file.read_text(encoding="utf-8", errors="replace")).headers
        names = {**task_hold.agent_name(result_dir), h.get("user_id") or "": h.get("sender_name") or ""}
        who, rest, mention = _lead_mention(words, {_same_id(who): name for who, name in names.items()})
    except (OSError, ValueError):  # a link or a character number nobody can read
        return "", False
    line = _plain(_SHAPING.sub("", rest))
    return ("", False) if line not in _LINES else (line, True) if mention else (f"{who} {_plain(words)}", False)


def _from_an_agent(task_file: Path) -> bool:
    """The server's word on the sender where the task has it (its list of the room's agents, or a count of agent
    messages in a row), else the name its agents end in. An older agent's name says nothing: it reads as a person."""
    try:
        h = task_io.attested_headers(task_file.read_text(encoding="utf-8", errors="replace")).headers
    except OSError:
        return False
    sender = (h.get("user_id") or "").strip().lower()
    listed = [m.strip().lower() for m in (h.get("room_agent_members") or "").split(",")]
    return bool(sender) and (sender.split(":", 1)[0].endswith(".agent") or sender in listed or bool(h.get("agent_chain_run")))


def is_a_line(task_file: Path, result_dir: Path) -> bool:
    """Whether the message is nothing but one of these lines, from another agent. It asks for nothing, and a line
    back would have two agents answer each other for good. From anyone else it is a message like any other."""
    return _line_in(task_file, result_dir)[1] and _from_an_agent(task_file)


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
    from . import owner_ask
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
        if (not is_message(item) or item.get("held") or sender == me
                or is_a_line(Path(item["task_file"]), result_dir) or owner_ask.only_read(cfg, tid)):
            continue
        ts = _due(traces, result_dir, tid, arrived, now)
        if ts is None or any(
                (line := traces.get(_notice(result_dir, other["task_id"], ts).stem)) and line[1] and line[0] >= arrived
                for other, _arrived in items
                if (other.get("sender") or "").lower() == sender and other.get("room_id") == item.get("room_id")):
            continue
        words = (LATE_LINE if ts == task_hold.LATE_TS
                 else OWNER_OVERDUE_LINE if task_io.turn_policy(item).kind == task_io.OWNER else OVERDUE_LINE)
        if say(result_dir, tid, task_fields(Path(item["task_file"]), result_dir, instance) or {}, words, ts) == QUEUED:
            traces[_notice(result_dir, tid, ts).stem] = (now, True)
            said += 1
    return said
