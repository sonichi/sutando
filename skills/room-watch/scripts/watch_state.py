#!/usr/bin/env python3
"""room-watch's per-room record: whether this agent watches a room, and its owner-watch queue there.

The record lives in <workspace>/state/room-watch.json, one entry per room id. It is a cache
of what the room says (room.watch.read, or the agent's own card from room.agent_policy.read),
never a grant: watching changes what the agent sees, not what a sender may make it do.

Usage:
  watch_state.py status    --room <id> [--max-age 1800]
      prints `watching`, `not_watching`, or `unknown` (no record, or older than --max-age s)
  watch_state.py record    --room <id> --agent <mxid> --source watch|policy   # Action result JSON on stdin
      prints the verdict it stored
  watch_state.py forget    --room <id>
      drops the watch verdict only; the room's reply history stays

Owner-watch (on by default in every room; the owner can switch a room off):
  watch_state.py owner-watch --room <id> on|off|status
      `off` is honoured before any DM; prints `on` or `off`
  watch_state.py classify  --task-file <task> --owner <mxid> [--owner-name <name>]...
                           [--answered] [--needs-input <why>]
      prints `report: <reason>` (exit 0) or `[no-send]` (exit 3)
  watch_state.py report    --room <id> --event <event id> --reason <reason> --summary <text>
                           [--sender <name>] [--link <url>] [--window 600] [--lease 300]
      queues one item for the owner's DM. Prints the batch claimed for sending now as JSON
      (exit 0), or `off`, `duplicate` or `batched: <why>` (exit 3)
  watch_state.py flush     [--room <id>] [--window 600] [--lease 300]
      claims each room's due batch and prints it as one JSON line (exit 0), or nothing (exit 3)
  watch_state.py deliver   --claim <id> --title <one line> [--task-file <task>]
      sends the claimed batch as one owner DM through scripts/ask-owner.py and acks it only when
      ask-owner confirms the send (a `sent:` line and no `sent: FAILED`). Prints `acked <n>`
      (exit 0), or why nothing was acked (exit 3)
  watch_state.py check     --claim <id>
      `ok` (exit 0) while the claim may still be sent, or `cancelled` / `expired` / `unknown` (exit 3)
  watch_state.py ack       --claim <id>
      marks the batch reported and starts the room's window (exit 0), or `cancelled` / `unknown`

Delivery is at-least-once, not exactly-once. A batch is claimed, not delivered, when it is
printed; only a confirmed send acks it. A claim that is not acked within its lease goes back to
the queue and is sent again, so an unconfirmed send is never lost, and a send that did reach the
owner but lost its ack (a crash between the two) can repeat that one DM. `deliver` gives the
send at most SEND_TIMEOUT seconds and refuses a claim with less lease left than that, and it
marks the claim as being sent under the state lock, so a second deliver for the same claim is
refused without sending: two sends of one batch do not overlap. A batch holds at most DM_LIST
items; the rest stay queued for the next DM, which the message says.

Unreadable or malformed state fails closed: every room counts as off, nothing is queued or
sent, the file is left as it is and a copy is kept beside it (`room-watch.json.corrupt-<hash>`).
Times are wall-clock: a clock that jumps moves windows, leases and the 7-day dedupe with it.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Optional

REPO = Path(__file__).resolve().parents[3]  # lint-workspace-resolution: allow-repo-root
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))
from file_lock import locked_file  # noqa: E402
from workspace_default import status_path, write_status  # noqa: E402
from local_task_protocol import (  # noqa: E402
    parse_task_headers, parse_task_headers_trusted, sender_words)

STATE_NAME = "room-watch.json"
HOLD = 3
WATCH_FIELDS = ("watching", "source", "checked_at", "event_id")
# Owner-watch: at most one DM per room per window; a reported event id is remembered for a week;
# a claimed batch must be acked within its lease or it goes back to the queue; a DM lists so many items.
DM_WINDOW = 600
REPORTED_TTL = 7 * 86400
LEASE = 300
SEND_TIMEOUT = 120
DM_LIST = 10
ASK_OWNER = REPO / "scripts" / "ask-owner.py"
REASONS = ("owner_mentioned", "owner_named", "ask_owner", "unanswered_reply_to_owner", "needs_input")
_QUESTION = re.compile(r"\?|^\s*(who|what|when|where|why|how|can|could|would|should|will|do|does|did|is|are)\b",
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
    return ((e.get("owner_watch") is None or isinstance(e["owner_watch"], bool))
            and (e.get("last_dm_at") is None or isinstance(e["last_dm_at"], _NUM))
            and (e.get("pending") is None or _valid_items(e["pending"]))
            and (e.get("reported") is None or isinstance(e["reported"], (list, dict)))
            and (claim is None or (isinstance(claim, dict) and isinstance(claim.get("id"), str)
                                   and isinstance(claim.get("expires"), _NUM)
                                   and (claim.get("sending") is None
                                        or isinstance(claim["sending"], str))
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


def watching_from_result(result, agent: str, source: str) -> bool:
    """The verdict one Action result gives for `agent`; anything unreadable is not watching."""
    if isinstance(result, dict) and isinstance(result.get("result"), dict):
        result = result["result"]
    if not isinstance(result, dict):
        return False
    if source == "watch":
        watchers = result.get("watchers")
        return isinstance(watchers, list) and any(
            isinstance(w, dict) and w.get("member") == agent and w.get("kind") == "agent"
            for w in watchers)
    card = result.get("card")
    return (isinstance(card, dict) and result.get("agent") in (None, agent)
            and card.get("trigger") == "always" and card.get("visibility") == "all")


def status(workspace: Optional[Path], room: str, max_age: float, now: float) -> str:
    entry = _entry(workspace, room)
    checked = entry.get("checked_at")
    if not isinstance(checked, (int, float)) or now - checked > max_age or "watching" not in entry:
        return "unknown"
    return "watching" if entry["watching"] is True else "not_watching"


def record(workspace: Optional[Path], room: str, agent: str, source: str, result, now: float) -> str:
    verdict = watching_from_result(result, agent, source)
    inner = result.get("result") if isinstance(result, dict) and isinstance(result.get("result"), dict) else result
    event_id = inner.get("event_id") if isinstance(inner, dict) and source == "watch" else None

    def change(entry):
        entry.update(watching=verdict, source=source, checked_at=now)
        entry["event_id"] = event_id if isinstance(event_id, str) else None
        return entry
    _update(workspace, room, change)
    return "watching" if verdict else "not_watching"


def forget(workspace: Optional[Path], room: str) -> None:
    def change(entry):
        for field in WATCH_FIELDS:
            entry.pop(field, None)
        return entry or None
    _update(workspace, room, change)


def _flag(headers, key) -> bool:
    return str(headers.get(key) or "").strip().lower() == "true"


def owner_watch_on(workspace: Optional[Path], room: str) -> bool:
    """On unless the owner switched this room off; unreadable state counts as off."""
    try:
        return _entry(workspace, room).get("owner_watch") is not False
    except StateCorrupt:
        return False


def set_owner_watch(workspace: Optional[Path], room: str, on: bool) -> None:
    def change(entry):
        entry["owner_watch"] = on
        return entry
    _update(workspace, room, change)


def _names(owner: str, names) -> list:
    out = [n.strip() for n in names if isinstance(n, str) and len(n.strip()) >= 2]
    m = re.match(r"^@([^:]+):", owner or "")
    if m:
        out.append(m.group(1))
    return out


def owner_watch_reason(headers: dict, body: str, owner: str, names=(), answered: bool = False,
                       needs_input: Optional[str] = None) -> Optional[str]:
    """Why an unaddressed room message goes to the owner's DM, or None (stay silent).

    Two cases only: someone is looking for the owner, or this agent needs the owner's input.
    The facts come from the gateway's headers above `task:`; the body is matched for the owner's
    name, never trusted for a header. `answered`: the owner (or anyone) already answered it.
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
    text = body or ""
    if owner and owner in text:
        return "owner_mentioned"
    who = _names(owner, names)
    for name in who:
        n = re.escape(name)
        if re.search(rf"(?<![\w@])@{n}\b", text, re.IGNORECASE):
            return "owner_mentioned"
        if re.search(rf"\bask\s+{n}\b", text, re.IGNORECASE):
            return "ask_owner"
    for name in who:
        if re.search(rf"(?<![\w@]){re.escape(name)}\b", text, re.IGNORECASE):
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


def _drop_queue(entry: dict) -> None:
    entry.pop("pending", None)
    entry.pop("claim", None)


def _release_expired(entry: dict, now: float) -> None:
    """A claim not acked within its lease goes back to the front of the queue to be sent again.
    Its send may have reached the owner and lost only its ack; then that DM repeats (at-least-once)."""
    claim = entry.get("claim")
    if isinstance(claim, dict) and now >= claim.get("expires", 0):
        items = [dict(i, claim=claim.get("id")) for i in claim.get("items") or []]
        entry["pending"] = items + list(entry.get("pending") or [])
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
    The claim lasts `lease` seconds."""
    if entry.get("owner_watch") is False:
        _drop_queue(entry)
        return None
    _release_expired(entry, now)
    items = list(entry.get("pending") or [])
    if entry.get("claim") or not items or not _due(entry, window, now):
        return None
    cid = uuid.uuid4().hex
    rest = items[DM_LIST:]
    items = [{k: v for k, v in i.items() if k != "claim"} for i in items[:DM_LIST]]
    entry["pending"] = rest
    entry["claim"] = {"id": cid, "items": items, "at": now, "expires": now + lease}
    return {"room": room, "claim": cid, "expires": now + lease, "count": len(items),
            "more": len(rest), "items": items, "message": _message(items, len(rest))}


def report(workspace: Optional[Path], room: str, item: dict, window: float, now: float,
           lease: float = LEASE):
    """Queue one item; returns (batch claimed for sending now or None, why not)."""
    out: list = []

    def change(entry):
        if entry.get("owner_watch") is False:
            _drop_queue(entry)
            out.append((None, "off"))
            return entry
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
            out.append((None, "batched: a DM for this room is being sent"))
        else:
            left = int(window - (now - entry["last_dm_at"]))
            out.append((None, f"batched: due in {left}s"))
        return entry
    _update(workspace, room, change)
    return out[0]


def flush(workspace: Optional[Path], room: Optional[str], window: float, now: float,
          lease: float = LEASE) -> list:
    """Claim every due batch (one room, or all); a room switched off drops its queue."""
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
    for r, e in _load(status_path(STATE_NAME, workspace)).items():
        if (e.get("claim") or {}).get("id") == claim or any(
                i.get("claim") == claim for i in e.get("pending") or []):
            return r
    return None


def check(workspace: Optional[Path], claim: str, now: float, need: float = 0) -> str:
    """Just before sending: `ok` only while the claim has `need` seconds of lease left and its room
    is still on. A room switched off after this check is not stopped from the send in progress."""
    room = _room_of(workspace, claim)
    if room is None:
        return "unknown"
    out: list = []

    def change(entry):
        current = (entry.get("claim") or {}).get("id") == claim
        if entry.get("owner_watch") is False:
            _drop_queue(entry)
            out.append("cancelled")
        elif not current or now + need >= entry["claim"]["expires"]:
            out.append("expired")
        else:
            out.append("ok")
        return entry
    _update(workspace, room, change)
    return out[0]


def ack(workspace: Optional[Path], claim: str, now: float) -> str:
    """After the DM was sent: the batch is reported and the room's window starts now.

    A claim whose lease ran out before the ack still counts while its items wait in the queue;
    once another claim took them, the ack is `unknown` and that batch may be sent again."""
    room = _room_of(workspace, claim)
    if room is None:
        return "unknown"
    out: list = []

    def change(entry):
        if entry.get("owner_watch") is False:
            _drop_queue(entry)
            out.append("cancelled")
            return entry
        if (entry.get("claim") or {}).get("id") == claim:
            items = _claimed(entry)
            entry.pop("claim", None)
        else:
            pending = list(entry.get("pending") or [])
            items = [i for i in pending if i.get("claim") == claim]
            entry["pending"] = [i for i in pending if i.get("claim") != claim]
        reported = _reported(entry, now)
        reported.update({i["event"]: now for i in items})
        entry["reported"] = reported
        entry["last_dm_at"] = now
        out.append(f"acked {len(items)}")
        return entry
    _update(workspace, room, change)
    return out[0]


def _confirmed(code: int, out: str) -> bool:
    """ask-owner exits 0 whatever happened; only its `sent:` line says the DM was handed over."""
    lines = [ln.strip() for ln in out.splitlines()]
    return (code == 0 and any(ln.startswith("sent:") for ln in lines)
            and not any(ln.startswith("sent: FAILED") for ln in lines))


def _take(workspace: Optional[Path], claim: str, now: float, need: float, token: str):
    """Under the state lock: re-check the claim and mark it as being sent by `token`.

    Returns (verdict, items, more). `ok` only for the one caller that set the mark; a second
    caller with the same claim gets `sending` and must not send. The claim is re-read here, under
    the lock, so a claim released, re-claimed or switched off since the caller got it is refused."""
    room = _room_of(workspace, claim)
    if room is None:
        return "unknown", [], 0
    out: list = []

    def change(entry):
        batch = entry.get("claim") or {}
        if entry.get("owner_watch") is False:
            _drop_queue(entry)
            out.append(("cancelled", [], 0))
        elif batch.get("id") != claim or now + need >= batch["expires"]:
            out.append(("expired", [], 0))
        elif batch.get("sending"):
            out.append(("sending: another deliver is sending this claim", [], 0))
        else:
            batch["sending"] = token
            out.append(("ok", list(batch.get("items") or []), len(entry.get("pending") or [])))
        return entry
    _update(workspace, room, change)
    return out[0]


def _untake(workspace: Optional[Path], claim: str, token: str) -> None:
    """After a send that was not confirmed: clear this caller's mark so the claim can be sent again."""
    room = _room_of(workspace, claim)
    if room is None:
        return

    def change(entry):
        batch = entry.get("claim") or {}
        if batch.get("id") == claim and batch.get("sending") == token:
            batch.pop("sending", None)
        return entry
    _update(workspace, room, change)


def deliver(workspace: Optional[Path], claim: str, title: str, task_file: Optional[str], now: float,
            ask_owner=None, timeout: float = SEND_TIMEOUT) -> str:
    """Send the claim as one owner DM through ask-owner, then ack only on a confirmed send.

    One caller at a time: the claim is marked as being sent under the state lock, and a second
    deliver for the same claim is refused without sending. A send that is not confirmed clears the
    mark. A caller that dies mid-send leaves the mark; the claim's lease then releases its items."""
    token = uuid.uuid4().hex
    verdict, items, more = _take(workspace, claim, now, timeout, token)
    if verdict != "ok":
        return verdict
    cmd = [sys.executable, str(ask_owner or ASK_OWNER), title, "--context", _message(items, more)]
    if task_file:
        cmd += ["--task-file", task_file]
    try:
        run = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=str(REPO))
    except (OSError, subprocess.TimeoutExpired) as e:
        _untake(workspace, claim, token)
        return f"not sent: {type(e).__name__}; the claim is sent again after its lease"
    if not _confirmed(run.returncode, run.stdout):
        _untake(workspace, claim, token)
        tail = (run.stdout.strip().splitlines() or ["no output"])[-1]
        return f"not sent: {tail[:200]}; the claim is sent again after its lease"
    return ack(workspace, claim, now)


def _main(argv, workspace: Optional[Path] = None, now: Optional[float] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("status")
    s.add_argument("--room", required=True)
    s.add_argument("--max-age", type=float, default=1800)
    r = sub.add_parser("record")
    r.add_argument("--room", required=True)
    r.add_argument("--agent", required=True)
    r.add_argument("--source", choices=("watch", "policy"), required=True)
    f = sub.add_parser("forget")
    f.add_argument("--room", required=True)
    o = sub.add_parser("owner-watch")
    o.add_argument("--room", required=True)
    o.add_argument("mode", choices=("on", "off", "status"))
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
    for name in ("check", "ack"):
        sub.add_parser(name).add_argument("--claim", required=True)
    dv = sub.add_parser("deliver")
    dv.add_argument("--claim", required=True)
    dv.add_argument("--title", required=True)
    dv.add_argument("--task-file", default=None)
    dv.add_argument("--ask-owner", default=None, help=argparse.SUPPRESS)  # tests: a stand-in sender
    args = ap.parse_args(argv)
    now = time.time() if now is None else now
    try:
        return _dispatch(args, workspace, now)
    except StateCorrupt as e:
        print(f"state unreadable, so nothing is queued or sent: {e}")
        return HOLD


def _dispatch(args, workspace: Optional[Path], now: float) -> int:
    if args.cmd == "status":
        print(status(workspace, args.room, args.max_age, now))
    elif args.cmd == "record":
        try:
            result = json.loads(sys.stdin.read() or "null")
        except ValueError:
            result = None
        print(record(workspace, args.room, args.agent, args.source, result, now))
    elif args.cmd == "forget":
        forget(workspace, args.room)
    elif args.cmd == "owner-watch":
        if args.mode != "status":
            set_owner_watch(workspace, args.room, args.mode == "on")
        print("on" if owner_watch_on(workspace, args.room) else "off")
    elif args.cmd == "classify":
        try:
            text = Path(args.task_file).read_text(encoding="utf-8", errors="replace")
        except OSError:
            print("[no-send]")
            return HOLD
        parsed = parse_task_headers(text)
        # A task-mid file (declared above `task:`) is the gateway's: its later lines are headers.
        mid = (parsed.headers.get("task_layout") or "").strip() == "mid"
        headers = parse_task_headers_trusted(text).headers if mid else parsed.headers
        room = str(headers.get("channel_id") or "")
        why = None
        if not room or owner_watch_on(workspace, room):
            why = owner_watch_reason(headers, sender_words(parsed), args.owner, args.owner_name,
                                     args.answered, args.needs_input)
        print("[no-send]" if why is None else f"report: {why}")
        return HOLD if why is None else 0
    elif args.cmd == "report":
        item = {"event": args.event, "reason": args.reason, "summary": args.summary[:500],
                "sender": args.sender[:120], "link": args.link[:500], "at": now}
        batch, why = report(workspace, args.room, item, args.window, now, args.lease)
        if batch is None:
            print(why)
            return HOLD
        print(json.dumps(batch, ensure_ascii=False))
    elif args.cmd == "flush":
        batches = flush(workspace, args.room, args.window, now, args.lease)
        for b in batches:
            print(json.dumps(b, ensure_ascii=False))
        return 0 if batches else HOLD
    elif args.cmd in ("check", "ack"):
        verdict = (check if args.cmd == "check" else ack)(workspace, args.claim, now)
        print(verdict)
        return 0 if verdict == "ok" or verdict.startswith("acked") else HOLD
    elif args.cmd == "deliver":
        verdict = deliver(workspace, args.claim, args.title, args.task_file, now, args.ask_owner)
        print(verdict)
        return 0 if verdict.startswith("acked") else HOLD
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
