"""The queue of notes for the owner about rooms an agent only reads: when a message is worth one, at most one
DM per room per ten minutes, each message once. One owner for its two users: skills/room-observe, whose
agent words the note, and the ag2-sparrow bridge, a sync_from_src copy.

The record is state/room-observe.json, one entry per room id. Whether the agent observes a room is the
platform's to say, on each task (agent_triggers.observed_message); there is no switch here. `where` is a
workspace, or an owner_notice.Home for a bridge that has none.

A batch is one owner_notice, with the claim as its identity: it is queued once however often it is
asked after, and counts as delivered only on the outbox receipt for the owner's checked DM, which
exists only with the room message's event id. Until then nothing is marked reported, the room's ten
minutes do not start, and no other batch of that room goes out; `flush` and `report` ask again. A
claim never handed over goes back to the queue after its lease. A DM whose outcome stays unknown for
UNSURE_AFTER is never sent again: it is set aside, and the room's next DM says so. A batch holds at
most DM_LIST items; the rest stay queued for the next DM, which the message says.

Unreadable or malformed state fails closed: nothing is reported, queued or
sent, the file is left as it is and a copy is kept beside it (`room-observe.json.corrupt-<hash>`).
Times are wall-clock: a clock that jumps moves windows, leases and the 7-day dedupe with it.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from pathlib import Path
from typing import Optional, Union

try:  # pragma: no cover - the packaged copy (ag2-sparrow) takes these
    from . import owner_notice
    from .agent_triggers import observed_message
    from .file_lock import locked_file
    from .local_task_protocol import (
        parse_task_headers, parse_task_headers_by_layout, reply_action_text, sender_words)
except ImportError:  # pragma: no cover - flat src/
    import owner_notice
    from agent_triggers import observed_message
    from file_lock import locked_file
    from local_task_protocol import (
        parse_task_headers, parse_task_headers_by_layout, reply_action_text, sender_words)

Where = Union[Path, "owner_notice.Home", None]
STATE_NAME = "room-observe.json"
DM_WINDOW = 600
REPORTED_TTL = 7 * 86400
LEASE = 300
UNSURE_AFTER = 3600
DM_LIST = 10
ANSWERS_KEPT = 500
NOTICE_KEY = "room-observe"
REASONS = ("owner_mentioned", "owner_named", "ask_owner", "unanswered_reply_to_owner", "needs_input")
# Scripts written without spaces between words (and Korean, whose particles follow a name directly).
_UNSPACED = ("\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3005-\u3007\u3040-\u30ff\u31f0-\u31ff\u3400-\u4dbf\u4e00-\u9fff"
             "\uac00-\ud7a3\uf900-\ufaff\uff66-\uff9f\U00020000-\U0003ffff")
_SPACED = rf"[^\W{_UNSPACED}]"      # a letter or digit that joins on to the word beside it
_QUESTION = re.compile(r"[?？؟]|^\s*(who|what|when|where|why|how|can|could|would|should|will|do|does|did|is|are)\b",
                       re.IGNORECASE | re.MULTILINE)


def _state(where: Where) -> Path:
    return owner_notice.home_of(where).state / STATE_NAME


class StateCorrupt(Exception):
    """The state file exists but cannot be read as a valid record: fail closed."""


_NUM = (int, float)


def _valid_items(items) -> bool:
    return isinstance(items, list) and all(
        isinstance(i, dict) and isinstance(i.get("event"), str) for i in items)


def _valid_entry(e) -> bool:
    if not isinstance(e, dict):
        return False
    claim = e.get("claim")
    return ((e.get("last_dm_at") is None or isinstance(e["last_dm_at"], _NUM))
            and (e.get("pending") is None or _valid_items(e["pending"]))
            and (e.get("bound") is None or (isinstance(e["bound"], dict) and all(
                isinstance(b, dict) and isinstance(b.get("owner"), str) and isinstance(b.get("at"), _NUM)
                for b in e["bound"].values())))
            and (e.get("reported") is None or isinstance(e["reported"], (list, dict)))
            and (e.get("answers") is None or isinstance(e["answers"], dict))
            and (claim is None or (isinstance(claim, dict) and isinstance(claim.get("id"), str)
                                   and isinstance(claim.get("expires"), _NUM)
                                   and (claim.get("handed") is None
                                        or (isinstance(claim["handed"], _NUM) and isinstance(claim.get("text"), str)))
                                   and _valid_items(claim.get("items")))))


def _keep_copy(path: Path, raw: bytes) -> Path:
    copy = path.with_name(f"{path.name}.corrupt-{hashlib.sha256(raw).hexdigest()[:12]}")
    if not copy.exists():
        copy.write_bytes(raw)
    return copy


def _load(path: Path) -> dict:
    """The whole record; {} when there is none. Raises StateCorrupt, after keeping a copy of the
    file beside it, when the file is unreadable or not a valid record. It is never rewritten."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise StateCorrupt(f"{path}: {e}") from e
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        data = None
    if not isinstance(data, dict) or not all(_valid_entry(e) for e in data.values()):
        raise StateCorrupt(f"{path} is not a valid record; a copy is kept at {_keep_copy(path, raw)}")
    return data


def _update(where: Where, room: str, change) -> dict:
    """Apply change(entry) to one room's entry under the file lock; returns the new entry."""
    path = _state(where)
    path.parent.mkdir(parents=True, exist_ok=True)
    with locked_file(path.with_name(STATE_NAME + ".lock")):
        data = _load(path)
        entry = data.get(room) if isinstance(data.get(room), dict) else {}
        entry = change(dict(entry))
        if entry is None:
            data.pop(room, None)
        else:
            data[room] = entry
        owner_notice.write_state(path, data)
    return entry or {}


def _entry(where: Where, room: str) -> dict:
    entry = _load(_state(where)).get(room)
    return entry if isinstance(entry, dict) else {}


def _flag(headers, key) -> bool:
    return str(headers.get(key) or "").strip().lower() == "true"


def reports(where: Where, room: str, headers: dict) -> bool:
    """Whether this message may be reported (agent_triggers.observed_message); unreadable state reports nothing."""
    try:
        _entry(where, room)
    except StateCorrupt:
        return False
    return observed_message(headers)


def _names(owner: str, names) -> list:
    out = [n.strip() for n in names if isinstance(n, str) and len(n.strip()) >= 2]
    m = re.match(r"^@([^:]+):", owner or "")
    if m:
        out.append(m.group(1))
    return out


# Given names that are also English words: one counts only as _calls_on reads it, never as the bare word.
_WORD_NAMES = frozenset("""
    angel april art august autumn bill chance chase chip cliff crystal dale dawn drew eve faith frank grace grant
    guy hazel herb hope hunter joy june lance lane mark may mercy miles olive page pat patience pearl penny prince
    ray reed rich rob rock rose ruby sage scout sky skip star sterling stone sue summer sunny ward will willow
""".split())
_GREETING = r"(?:(?i:hi|hey|hello|dear|ok|okay|thanks|please|good morning|and|so)\s*,?\s+)?"


def _calls_on(name: str, text: str) -> bool:
    """Whether `text` speaks to or asks for a person called `name`, a name that is also a word: written with its
    capital, and set off by a comma at the start or end of a sentence, "Name, can you", "ask Name", "where is Name"."""
    n = re.escape(name[0].upper() + name[1:])
    start, stop = r"(?:^|[.!?。！？\n])\s*", r"\s*(?:$|[.!?。！？\n])"
    return any(re.search(p, text) for p in (
        rf"{start}{_GREETING}{n}\s*[,，]", rf"[,，]\s*{n}{stop}",
        rf"{start}{_GREETING}{n}\s+(?:can|could|would|will|are|do|did|have)\s+you\b",
        rf"\b(?i:where is|where's|where’s)\s+{n}(?!{_SPACED})"))


def _name_pattern(name: str) -> str:
    """`name` as a word of its own; in a script without spaces, wherever it stands."""
    end = rf"(?!{_SPACED})" if re.match(_SPACED, name[-1]) else ""
    return re.escape(name) + end


def _name_start(name: str) -> str:
    return rf"(?<!{_SPACED})(?<!@)" if re.match(_SPACED, name[0]) else "(?<!@)"


def owner_watch_reason(headers: dict, body: str, owner: str, names=(), answered: bool = False,
                       needs_input: Optional[str] = None) -> Optional[str]:
    """Why an unaddressed room message goes to the owner's DM, or None (stay silent).

    Two cases only: someone is looking for the owner, or this agent needs the owner's input.
    The facts come from the gateway's headers above `task:`; the body is matched for the owner's
    name, never trusted for a header. `answered`: the owner, or a reply to that message, already answered it.
    """
    if needs_input and needs_input.strip():
        return "needs_input"
    sender = str(headers.get("user_id") or "")
    if (owner and sender == owner) or answered:
        return None
    if _flag(headers, "owner_mentioned"):
        return "owner_mentioned"
    mentions = [m.strip() for m in str(headers.get("mentions") or "").split(",")]
    if owner and owner in mentions:
        return "owner_mentioned"
    text = reply_action_text(body or "")       # the sender's own words, never those they quote
    if owner and owner in text:
        return "owner_mentioned"
    who = _names(owner, names)
    for name in who:
        n = _name_pattern(name)
        if re.search(rf"(?<!{_SPACED})(?<!@)@{n}", text, re.IGNORECASE):
            return "owner_mentioned"
        if name.lower() in _WORD_NAMES:
            if re.search(rf"\b(?i:ask)\s+{_name_pattern(name[0].upper() + name[1:])}", text):
                return "ask_owner"
        elif re.search(rf"\bask\s+{n}", text, re.IGNORECASE):
            return "ask_owner"
    for name in who:
        if name.lower() in _WORD_NAMES:
            if _calls_on(name, text):
                return "owner_named"
        elif re.search(_name_start(name) + _name_pattern(name), text, re.IGNORECASE):
            return "owner_named"
    if owner and str(headers.get("replied_to") or "") == owner and _QUESTION.search(text):
        return "unanswered_reply_to_owner"
    return None


def _reported(entry: dict, now: float) -> dict:
    """Reported event id -> when it was reported, without ids older than REPORTED_TTL."""
    got = entry.get("reported")
    if isinstance(got, list):  # the first format: a bare list of ids
        got = {e: now for e in got if isinstance(e, str)}
    return _recent(got, now)


def _recent(got, now: float) -> dict:
    """The ids seen within REPORTED_TTL, of a record of id -> when."""
    if not isinstance(got, dict):
        return {}
    return {e: t for e, t in got.items() if isinstance(t, (int, float)) and now - t < REPORTED_TTL}


def _claimed(entry: dict) -> list:
    claim = entry.get("claim")
    return list(claim.get("items") or []) if isinstance(claim, dict) else []


def _release_expired(entry: dict, now: float) -> None:
    """A claim whose lease ran out before it was handed over goes back to the front of the queue."""
    claim = entry.get("claim")
    if isinstance(claim, dict) and claim.get("handed") is None and now >= claim.get("expires", 0):
        entry["pending"] = _claimed(entry) + list(entry.get("pending") or [])
        entry.pop("claim", None)


def _message(items: list, more: int) -> str:
    lines = []
    for i in items:
        who = f"{i['sender']}: " if i.get("sender") else ""
        link = f" {i['link']}" if i.get("link") else ""
        lines.append(f"- {who}{i.get('summary', '')}{link}")
    if more:
        lines.append(f"+{more} more, in the next DM")
    return "\n".join(lines)


def _due(entry: dict, window: float, now: float) -> bool:
    last = entry.get("last_dm_at")
    return not isinstance(last, (int, float)) or now - last >= window


def _claim(room: str, entry: dict, window: float, lease: float, now: float, settle_s: float = 0) -> Optional[dict]:
    """Claim the first DM_LIST queued items for one DM when it is due; the rest stay queued.
    The claim lasts `lease` seconds, and is for one owner. `settle_s`: only once the oldest item is that old."""
    _release_expired(entry, now)
    items = list(entry.get("pending") or [])
    if entry.get("claim") or not items or not _due(entry, window, now) \
            or now - float(items[0].get("at") or 0) < settle_s:
        return None
    cid = uuid.uuid4().hex
    batch = [i for i in items if i.get("owner") == items[0].get("owner")][:DM_LIST]
    rest = [i for i in items if i not in batch]
    items = batch
    entry["pending"] = rest
    entry["claim"] = {"id": cid, "items": items, "at": now, "expires": now + lease}
    return {"room": room, "claim": cid, "expires": now + lease, "count": len(items),
            "more": len(rest), "items": items, "message": _message(items, len(rest))}


def _add(entry: dict, item: dict, now: float) -> bool:
    """Queue `item` in the room's entry; False when its message was already reported or queued."""
    entry["reported"] = _reported(entry, now)
    pending = list(entry.get("pending") or [])
    if item["event"] in entry["reported"] or any(q.get("event") == item["event"] for q in pending + _claimed(entry)):
        return False
    entry["pending"] = pending + [item]
    return True


def enqueue(where: Where, room: str, item: dict, now: float) -> bool:
    """Queue one item and claim nothing; False for one already reported or queued, or bound to an owner this
    agent does not have now."""
    out: list = []
    if _gone(where, item):
        return False

    def change(entry):
        out.append(_add(entry, item, now))
        return entry
    _update(where, room, change)
    return out[0]


def drop(where: Where, room: str, gone, now: float, once: str = "") -> int:
    """Take queued items for which `gone(item)` out, never one already claimed, and remember them as over: the
    same message delivered again is not queued again. `once`: the id of the message that answers them, which
    does so the first time it is seen, never when it is delivered again. Returns how many went."""
    if not once and not any(gone(i) for i in _entry(where, room).get("pending") or []):
        return 0
    out: list = []

    def change(entry):
        pending, seen = list(entry.get("pending") or []), _recent(entry.get("answers"), now)
        over = [] if once in seen else [i for i in pending if gone(i)]
        if once:
            entry["answers"] = dict(list({**seen, once: seen.get(once, now)}.items())[-ANSWERS_KEPT:])
        entry["pending"] = [i for i in pending if i not in over]
        entry["reported"] = {**_reported(entry, now), **{i["event"]: now for i in over}}
        out.append(len(over))
        return entry
    _update(where, room, change)
    return out[0]


def _gone(where: Where, item: dict) -> bool:
    return owner_notice.connection_of(where, str(item.get("owner") or "")) is None


def bind(where: Where, room: str, event: str, owner: str, now: float) -> bool:
    """Tie the note about `event` to the owner it is classified for, before anything else happens to it. The
    first owner stands: False when it was tied to another, or `owner` is not the one verified now."""
    if not event or _gone(where, {"owner": owner}):
        return False
    out: list = []

    def change(entry):
        kept = {e: b for e, b in (entry.get("bound") or {}).items() if now - b["at"] < REPORTED_TTL}
        out.append(kept.setdefault(event, {"owner": owner, "at": now})["owner"] == owner)
        entry["bound"] = kept
        return entry
    _update(where, room, change)
    return out[0]


def bound_owner(where: Where, room: str, event: str) -> str:
    """The owner the note about `event` was classified for, "" when it never was."""
    return str(((_entry(where, room).get("bound") or {}).get(event) or {}).get("owner") or "")


def _leave_behind(where: Where, room: Optional[str]) -> None:
    """Delete what was kept for an owner this agent no longer has: a note is never told to the next one."""
    def change(entry):
        if any(_gone(where, i) for i in _claimed(entry)):
            entry.pop("claim")
        entry["pending"] = [i for i in entry.get("pending") or [] if not _gone(where, i)]
        for key in ("unsure", "last_dm_at"):
            entry.pop(key, None)
        return entry
    for r, e in _load(_state(where)).items():
        if room in (None, r) and any(_gone(where, i) for i in _claimed(e) + list(e.get("pending") or [])):
            if any(_gone(where, i) for i in _claimed(e)):
                try:
                    owner_notice.forget(where, NOTICE_KEY, e["claim"]["id"])
                except owner_notice.LedgerUnreadable:
                    pass        # the claim goes, and nothing else queues its notice
            _update(where, r, change)


def report(where: Where, room: str, item: dict, window: float, now: float,
           lease: float = LEASE):
    """Queue one item for the owner it is bound to; returns (batch claimed for sending now or None, why not)."""
    out: list = []
    if _gone(where, item):
        return None, "discarded: this note is not for the owner this agent has now"

    def change(entry):
        if not _add(entry, item, now):
            out.append((None, "duplicate"))
            return entry
        batch = _claim(room, entry, window, lease, now)
        if batch is not None:
            out.append((batch, ""))
        elif entry.get("claim"):
            out.append((None, "batched: a DM for this room is on its way"))
        else:
            left = int(window - (now - entry["last_dm_at"]))
            out.append((None, f"batched: due in {left}s"))
        return entry
    _update(where, room, change)
    return out[0]


def flush(where: Where, room: Optional[str], window: float, now: float,
          lease: float = LEASE, settle_s: float = 0) -> list:
    """Claim every due batch (one room, or all)."""
    _leave_behind(where, room)
    path = _state(where)
    rooms = [room] if room else [r for r, e in _load(path).items()
                                 if isinstance(e, dict) and (e.get("pending") or e.get("claim"))]
    batches = []
    for r in rooms:
        def change(entry, r=r):
            batch = _claim(r, entry, window, lease, now, settle_s)
            if batch is not None:
                batches.append(batch)
            return entry
        _update(where, r, change)
    return batches


def _room_of(where: Where, claim: str) -> Optional[str]:
    return next((r for r, e in _load(_state(where)).items()
                 if (e.get("claim") or {}).get("id") == claim), None)


def _close(where: Where, room: str, claim: str, now: float, unsure: bool) -> int:
    """The batch is over: its items are reported and the room's window starts. Returns how many there were."""
    count = []

    def change(entry):
        if (entry.get("claim") or {}).get("id") != claim:
            return entry
        items = _claimed(entry)
        entry.pop("claim")
        entry["reported"] = {**_reported(entry, now), **{i["event"]: now for i in items}}
        entry["last_dm_at"] = now
        entry.pop("unsure", None)
        if unsure:
            entry["unsure"] = True
        count.append(len(items))
        return entry
    _update(where, room, change)
    return sum(count)


def _ask_after(where: Where, room: str, now: float) -> str:
    """Where the room's handed-over DM is: `delivered <n>` on its receipt, else `queued: ...`. Asking again
    never sends again (owner_notice keeps one notice per claim)."""
    claim = _entry(where, room).get("claim") or {}
    if claim.get("handed") is None:
        return "unknown"
    home = owner_notice.home_of(where)
    state, why = owner_notice.notify(home, NOTICE_KEY, claim["text"], claim["id"], str(claim["items"][0].get("owner") or ""))
    if state == owner_notice.SENT:
        done = _close(where, room, claim["id"], now, unsure=False)
        owner_notice.acknowledge(home, NOTICE_KEY, claim["id"])
        return f"delivered {done}"
    if state == owner_notice.HELD and now - claim["handed"] >= UNSURE_AFTER and _outcome_unknown(home, claim["id"]):
        _close(where, room, claim["id"], now, unsure=True)
        return f"set aside: {why}"
    return f"queued: {why}"


def _outcome_unknown(home: owner_notice.Home, claim: str) -> bool:
    try:
        return bool(owner_notice.read_ledger(home).get(owner_notice.entry_id(NOTICE_KEY, claim), {}).get("held"))
    except owner_notice.LedgerUnreadable:
        return False


def settle(where: Where, room: Optional[str], now: float) -> None:
    """Ask after every DM that was handed over and has no receipt yet (one room's, or all)."""
    _leave_behind(where, room)
    for r, e in _load(_state(where)).items():
        if room in (None, r) and (e.get("claim") or {}).get("handed") is not None:
            _ask_after(where, r, now)


def deliver(where: Where, claim: str, title: str, now: float) -> str:
    """Hand the claim over as one owner DM. Its text is kept with the claim first, so a run that stops here
    is carried on by the next `flush`; a second call for the same claim only asks where the DM is."""
    _leave_behind(where, None)
    room = _room_of(where, claim)
    if room is None:
        return "unknown"
    out: list = []

    def change(entry):
        batch = entry.get("claim") or {}
        if batch.get("id") != claim:
            out.append("unknown")
        elif batch.get("handed") is not None:
            out.append("")
        elif now >= batch["expires"]:
            out.append("expired")
        else:
            lines = [" ".join(title.split())[:200], _message(_claimed(entry), len(entry.get("pending") or []))]
            if entry.get("unsure"):
                lines.append("An earlier note about this room may not have reached you.")
            batch.update(handed=now, text="\n".join(lines))
            out.append("")
        return entry
    _update(where, room, change)
    return out[0] or _ask_after(where, room, now)


def reason_to_report(where: Where, text: str, names=(), answered: bool = False,
                     needs_input: Optional[str] = None, *, now: float, owner: str = "",
                     log=lambda _line: None) -> Optional[str]:
    """owner_watch_reason for a task file's text, when `reports` allows any. The owner is the one the gateway wrote
    when the message arrived (`watched_for`), whoever it is by now; the note is bound to them. Only where that
    line is empty (nobody was checked then) or missing (an older gateway) is it `owner`, else the one checked now."""
    headers = parse_task_headers_by_layout(text).headers
    room = str(headers.get("channel_id") or "")
    if not room or not reports(where, room, headers):
        return None
    arrived_for = str(headers.get("watched_for") or "").strip()
    owner = arrived_for or owner.strip() or owner_notice.home_of(where).connection()[1]
    why = owner_watch_reason(headers, sender_words(parse_task_headers(text)), owner, names, answered, needs_input)
    if not why:
        return None
    event = str(headers.get("source_message_id") or "")
    if not bind(where, room, event, owner, now):
        log(f"room-observe: {event or 'a message with no id'} is told to nobody: "
            + ("it is for an owner this agent does not have now" if owner else "no owner is known"))
        return None
    if not arrived_for:
        log(f"room-observe: {event} does not say whose it was when it arrived; it is bound to the owner of now")
    return why
