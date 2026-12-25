#!/usr/bin/env python3
"""room-observe's queue of notes for the owner: at most one DM per room per ten minutes, each message once.

The record lives in <workspace>/state/room-observe.json, one entry per room id. Whether the agent observes a
room is the platform's to say, on each task (`watch_mode: observe`); there is no switch here.

Usage:
  observe_state.py classify  --task-file <task> --owner <mxid> [--owner-name <name>]...
                           [--answered] [--needs-input <why>]
      prints `report: <reason>` (exit 0) or `[no-send]` (exit 3)
  observe_state.py report    --room <id> --event <event id> --reason <reason> --summary <text>
                           [--sender <name>] [--link <url>] [--window 600] [--lease 300]
      queues one item for the owner's DM. Prints the batch claimed for sending now as JSON
      (exit 0), or `duplicate` or `batched: <why>` (exit 3)
  observe_state.py flush     [--room <id>] [--window 600] [--lease 300]
      asks after every DM handed over and not confirmed yet, then claims each room's due batch and
      prints it as one JSON line (exit 0), or nothing (exit 3)
  observe_state.py deliver   --claim <id> --title <one line>
      hands the batch to the owner's DM (src/owner_notice.py). Prints `delivered <n>` (exit 0) once
      the DM has its receipt, `queued: ...` while it has none, or why it was refused (exit 3)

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

import argparse
import hashlib
import json
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Optional

REPO = Path(__file__).resolve().parents[3]  # lint-workspace-resolution: allow-repo-root
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))
from agent_triggers import observed_message  # noqa: E402
from file_lock import locked_file  # noqa: E402

import owner_notice  # noqa: E402

from workspace_default import resolve_workspace, status_path, write_status  # noqa: E402
from local_task_protocol import (  # noqa: E402
    parse_task_headers, parse_task_headers_by_layout, reply_action_text, sender_words)

STATE_NAME = "room-observe.json"
HOLD = 3
DM_WINDOW = 600
REPORTED_TTL = 7 * 86400
LEASE = 300
UNSURE_AFTER = 3600
DM_LIST = 10
NOTICE_KEY = "room-observe"
REASONS = ("owner_mentioned", "owner_named", "ask_owner", "unanswered_reply_to_owner", "needs_input")
# Scripts written without spaces between words (and Korean, whose particles follow a name directly).
_UNSPACED = ("\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3005-\u3007\u3040-\u30ff\u31f0-\u31ff\u3400-\u4dbf\u4e00-\u9fff"
             "\uac00-\ud7a3\uf900-\ufaff\uff66-\uff9f\U00020000-\U0003ffff")
_SPACED = rf"[^\W{_UNSPACED}]"      # a letter or digit that joins on to the word beside it
_QUESTION = re.compile(r"[?？؟]|^\s*(who|what|when|where|why|how|can|could|would|should|will|do|does|did|is|are)\b",
                       re.IGNORECASE | re.MULTILINE)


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


def _update(workspace: Optional[Path], room: str, change) -> dict:
    """Apply change(entry) to one room's entry under the file lock; returns the new entry."""
    path = status_path(STATE_NAME, workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    with locked_file(path.with_name(STATE_NAME + ".lock")):
        data = _load(path)
        entry = data.get(room) if isinstance(data.get(room), dict) else {}
        entry = change(dict(entry))
        if entry is None:
            data.pop(room, None)
        else:
            data[room] = entry
        write_status(STATE_NAME, data, workspace)
    return entry or {}


def _entry(workspace: Optional[Path], room: str) -> dict:
    entry = _load(status_path(STATE_NAME, workspace)).get(room)
    return entry if isinstance(entry, dict) else {}


def _flag(headers, key) -> bool:
    return str(headers.get(key) or "").strip().lower() == "true"


def reports(workspace: Optional[Path], room: str, headers: dict) -> bool:
    """Whether this message may be reported (agent_triggers.observed_message); unreadable state reports nothing."""
    try:
        _entry(workspace, room)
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


def _claim(room: str, entry: dict, window: float, lease: float, now: float) -> Optional[dict]:
    """Claim the first DM_LIST queued items for one DM when it is due; the rest stay queued.
    The claim lasts `lease` seconds, and is for one owner."""
    _release_expired(entry, now)
    items = list(entry.get("pending") or [])
    if entry.get("claim") or not items or not _due(entry, window, now):
        return None
    cid = uuid.uuid4().hex
    batch = [i for i in items if i.get("owner") == items[0].get("owner")][:DM_LIST]
    rest = [i for i in items if i not in batch]
    items = batch
    entry["pending"] = rest
    entry["claim"] = {"id": cid, "items": items, "at": now, "expires": now + lease}
    return {"room": room, "claim": cid, "expires": now + lease, "count": len(items),
            "more": len(rest), "items": items, "message": _message(items, len(rest))}


def _home(workspace: Optional[Path]) -> Path:
    return Path(workspace) if workspace else resolve_workspace(migrate=False)


def _gone(workspace: Optional[Path], item: dict) -> bool:
    return owner_notice.connection_of(_home(workspace), str(item.get("owner") or "")) is None


def bind(workspace: Optional[Path], room: str, event: str, owner: str, now: float) -> bool:
    """Tie the note about `event` to the owner it is classified for, before anything else happens to it. The
    first owner stands: False when it was tied to another, or `owner` is not the one verified now."""
    if not event or _gone(workspace, {"owner": owner}):
        return False
    out: list = []

    def change(entry):
        kept = {e: b for e, b in (entry.get("bound") or {}).items() if now - b["at"] < REPORTED_TTL}
        out.append(kept.setdefault(event, {"owner": owner, "at": now})["owner"] == owner)
        entry["bound"] = kept
        return entry
    _update(workspace, room, change)
    return out[0]


def bound_owner(workspace: Optional[Path], room: str, event: str) -> str:
    """The owner the note about `event` was classified for, "" when it never was."""
    return str(((_entry(workspace, room).get("bound") or {}).get(event) or {}).get("owner") or "")


def _leave_behind(workspace: Optional[Path], room: Optional[str]) -> None:
    """Delete what was kept for an owner this agent no longer has: a note is never told to the next one."""
    def change(entry):
        if any(_gone(workspace, i) for i in _claimed(entry)):
            entry.pop("claim")
        entry["pending"] = [i for i in entry.get("pending") or [] if not _gone(workspace, i)]
        for key in ("unsure", "last_dm_at"):
            entry.pop(key, None)
        return entry
    for r, e in _load(status_path(STATE_NAME, workspace)).items():
        if room in (None, r) and any(_gone(workspace, i) for i in _claimed(e) + list(e.get("pending") or [])):
            if any(_gone(workspace, i) for i in _claimed(e)):
                try:
                    owner_notice.forget(_home(workspace), NOTICE_KEY, e["claim"]["id"])
                except owner_notice.LedgerUnreadable:
                    pass        # the claim goes, and nothing else queues its notice
            _update(workspace, r, change)


def report(workspace: Optional[Path], room: str, item: dict, window: float, now: float,
           lease: float = LEASE):
    """Queue one item for the owner it is bound to; returns (batch claimed for sending now or None, why not)."""
    out: list = []
    if _gone(workspace, item):
        return None, "discarded: this note is not for the owner this agent has now"

    def change(entry):
        event = item["event"]
        reported = _reported(entry, now)
        entry["reported"] = reported
        queued = list(entry.get("pending") or []) + _claimed(entry)
        if event in reported or any(q.get("event") == event for q in queued):
            out.append((None, "duplicate"))
            return entry
        entry["pending"] = list(entry.get("pending") or []) + [item]
        batch = _claim(room, entry, window, lease, now)
        if batch is not None:
            out.append((batch, ""))
        elif entry.get("claim"):
            out.append((None, "batched: a DM for this room is on its way"))
        else:
            left = int(window - (now - entry["last_dm_at"]))
            out.append((None, f"batched: due in {left}s"))
        return entry
    _update(workspace, room, change)
    return out[0]


def flush(workspace: Optional[Path], room: Optional[str], window: float, now: float,
          lease: float = LEASE) -> list:
    """Claim every due batch (one room, or all)."""
    _leave_behind(workspace, room)
    path = status_path(STATE_NAME, workspace)
    rooms = [room] if room else [r for r, e in _load(path).items()
                                 if isinstance(e, dict) and (e.get("pending") or e.get("claim"))]
    batches = []
    for r in rooms:
        def change(entry, r=r):
            batch = _claim(r, entry, window, lease, now)
            if batch is not None:
                batches.append(batch)
            return entry
        _update(workspace, r, change)
    return batches


def _room_of(workspace: Optional[Path], claim: str) -> Optional[str]:
    return next((r for r, e in _load(status_path(STATE_NAME, workspace)).items()
                 if (e.get("claim") or {}).get("id") == claim), None)


def _close(workspace: Optional[Path], room: str, claim: str, now: float, unsure: bool) -> int:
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
    _update(workspace, room, change)
    return sum(count)


def _ask_after(workspace: Optional[Path], room: str, now: float) -> str:
    """Where the room's handed-over DM is: `delivered <n>` on its receipt, else `queued: ...`. Asking again
    never sends again (owner_notice keeps one notice per claim)."""
    claim = _entry(workspace, room).get("claim") or {}
    if claim.get("handed") is None:
        return "unknown"
    home = _home(workspace)
    state, why = owner_notice.notify(home, NOTICE_KEY, claim["text"], claim["id"], str(claim["items"][0].get("owner") or ""))
    if state == owner_notice.SENT:
        done = _close(workspace, room, claim["id"], now, unsure=False)
        owner_notice.acknowledge(home, NOTICE_KEY, claim["id"])
        return f"delivered {done}"
    if state == owner_notice.HELD and now - claim["handed"] >= UNSURE_AFTER and _outcome_unknown(home, claim["id"]):
        _close(workspace, room, claim["id"], now, unsure=True)
        return f"set aside: {why}"
    return f"queued: {why}"


def _outcome_unknown(home: Path, claim: str) -> bool:
    try:
        return bool(owner_notice.read_ledger(home).get(owner_notice.entry_id(NOTICE_KEY, claim), {}).get("held"))
    except owner_notice.LedgerUnreadable:
        return False


def settle(workspace: Optional[Path], room: Optional[str], now: float) -> None:
    """Ask after every DM that was handed over and has no receipt yet (one room's, or all)."""
    _leave_behind(workspace, room)
    for r, e in _load(status_path(STATE_NAME, workspace)).items():
        if room in (None, r) and (e.get("claim") or {}).get("handed") is not None:
            _ask_after(workspace, r, now)


def deliver(workspace: Optional[Path], claim: str, title: str, now: float) -> str:
    """Hand the claim over as one owner DM. Its text is kept with the claim first, so a run that stops here
    is carried on by the next `flush`; a second call for the same claim only asks where the DM is."""
    _leave_behind(workspace, None)
    room = _room_of(workspace, claim)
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
    _update(workspace, room, change)
    return out[0] or _ask_after(workspace, room, now)


def _main(argv, workspace: Optional[Path] = None, now: Optional[float] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("classify")
    c.add_argument("--task-file", required=True)
    c.add_argument("--owner", required=True)
    c.add_argument("--owner-name", action="append", default=[])
    c.add_argument("--answered", action="store_true")
    c.add_argument("--needs-input", default=None)
    p = sub.add_parser("report")
    p.add_argument("--room", required=True)
    p.add_argument("--event", required=True)
    p.add_argument("--reason", choices=REASONS, required=True)
    p.add_argument("--summary", required=True)
    p.add_argument("--sender", default="")
    p.add_argument("--link", default="")
    p.add_argument("--window", type=float, default=DM_WINDOW)
    p.add_argument("--lease", type=float, default=LEASE)
    fl = sub.add_parser("flush")
    fl.add_argument("--room", default=None)
    fl.add_argument("--window", type=float, default=DM_WINDOW)
    fl.add_argument("--lease", type=float, default=LEASE)
    dv = sub.add_parser("deliver")
    dv.add_argument("--claim", required=True)
    dv.add_argument("--title", required=True)
    args = ap.parse_args(argv)
    now = time.time() if now is None else now
    try:
        return _dispatch(args, workspace, now)
    except StateCorrupt as e:
        print(f"state unreadable, so nothing is queued or sent: {e}")
        return HOLD


def _dispatch(args, workspace: Optional[Path], now: float) -> int:
    if args.cmd == "classify":
        try:
            text = Path(args.task_file).read_text(encoding="utf-8", errors="replace")
        except OSError:
            print("[no-send]")
            return HOLD
        parsed = parse_task_headers(text)
        headers = parse_task_headers_by_layout(text).headers
        room = str(headers.get("channel_id") or "")
        why = None
        if room and reports(workspace, room, headers):
            why = owner_watch_reason(headers, sender_words(parsed), args.owner, args.owner_name,
                                     args.answered, args.needs_input)
        if why and not bind(workspace, room, str(headers.get("source_message_id") or ""), args.owner, now):
            why = None
        print("[no-send]" if why is None else f"report: {why}")
        return HOLD if why is None else 0
    elif args.cmd == "report":
        item = {"event": args.event, "reason": args.reason, "summary": args.summary[:500],
                "sender": args.sender[:120], "link": args.link[:500], "at": now,
                "owner": bound_owner(workspace, args.room, args.event)}
        settle(workspace, args.room, now)
        batch, why = report(workspace, args.room, item, args.window, now, args.lease)
        if batch is None:
            print(why)
            return HOLD
        print(json.dumps(batch, ensure_ascii=False))
    elif args.cmd == "flush":
        settle(workspace, args.room, now)
        batches = flush(workspace, args.room, args.window, now, args.lease)
        for b in batches:
            print(json.dumps(b, ensure_ascii=False))
        return 0 if batches else HOLD
    elif args.cmd == "deliver":
        verdict = deliver(workspace, args.claim, args.title, now)
        print(verdict)
        return 0 if verdict.startswith("delivered") else HOLD
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
