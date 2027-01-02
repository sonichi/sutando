#!/usr/bin/env python3
"""A notice for the owner alone goes to the owner's DM through the proactive outbox, or nowhere.

Speech in a room names that room and asks `owner_channel.py --channel <id>`. A notice for
the owner names no room and is never placed from recent activity. It is queued `[dm-only]`
under a name bound to this connection's agent, its owner and its verified owner DM, and
destined to the one bridge that can check them; that bridge sends it only after reading,
right before the send, that the room holds exactly that agent and its owner.

One ledger entry per key and episode keeps the notice's one identity from the first run to
the caller's acknowledgement. It counts as sent only on an outbox receipt for the room it
was bound to that names the posted message, and stays `sent` until `--ack`. An entry that is not acknowledged is never
dropped, and nothing is ever queued for a key and episode the ledger already holds: a
missing receipt is not read as unsent. A ledger that cannot be read queues nothing.

CLI: `owner_notice.py --key <dedup key> --episode <id> --message <text> [--workspace <ws>]`
prints `sent|pending|held <key> <reason>`; exit 0 only on `sent`. Run it again with the
same key and episode on a later pass. After `sent`, record the key as surfaced, then run it
with `--ack`. A new notice for the same key is a new `--episode`. `--forget` takes one back
that no longer holds, or that nobody will ask for again.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import time
from pathlib import Path
from typing import Callable, NamedTuple, Optional

try:  # pragma: no cover - the packaged copy (ag2-sparrow) takes these
    from .file_lock import locked_file
    from .outbox import dispatch_unsettled, list_items
    from .proactive_routing import PROACTIVE_OUTBOX_DIRNAME, owner_notice_filename
    from .result_markers import neutralize_markers
    from .result_publish import publish_text
    from .result_publish import publish_text as _write_whole
except ImportError:  # pragma: no cover - flat src/
    from file_lock import locked_file
    from outbox import dispatch_unsettled, list_items
    from proactive_routing import PROACTIVE_OUTBOX_DIRNAME, owner_notice_filename
    from result_markers import neutralize_markers
    from result_publish import publish_text
    from result_publish import publish_text as _write_whole

LEDGER = "owner-notices.json"
ACKED_KEPT = 32
SENT, PENDING, HELD = "sent", "pending", "held"
QUEUED, DELIVERED, ACKED = "queued", "delivered", "acked"
# Park reasons that state the message never left; any other reason leaves the send in doubt.
NOT_DELIVERED_REASONS = ("permanent-refusal",)
NOT_DELIVERED_PREFIXES = ("withdrawn:",)


# A room message's id, which only a message that was posted has.
_EVENT_ID = re.compile(r"\$\S{1,254}")


class LedgerUnreadable(Exception):
    """The ledger exists but is not the record this module writes."""


class Home(NamedTuple):
    """Where one connection keeps its state and results, and who its verified (agent, owner, owner DM) is now
    ("" three times when not verified). The core passes a workspace instead; a bridge with no workspace, this."""
    state: Path
    results: Path
    connection: "Callable[[], tuple]"
    named: "Callable[[str], str]" = str     # a notice's file name as the lane that is to send it claims it


def home_of(where) -> Home:
    """`where` when it is a Home, else the Home of that workspace (None: the resolved one)."""
    if isinstance(where, Home):
        return where
    if where is None:
        from workspace_default import resolve_workspace  # noqa: PLC0415 - the core's alone
        where = resolve_workspace(migrate=False)
    workspace = Path(where)
    return Home(workspace / "state", workspace / "results", lambda: verified_connection(workspace))


def write_state(path: Path, data: dict) -> None:
    """Write a JSON record whole: a reader sees the old one or the new one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_whole(path, json.dumps(data, ensure_ascii=False, sort_keys=True) + "\n", mode=0o600)


def verified_connection(workspace: Path) -> "tuple[str, str, str]":
    """(agent, owner, owner DM) of this connection's routing record, only when the room's members
    were checked against that owner; ("", "", "") otherwise."""
    from owner_room_access import owner_dm, owner_routing  # noqa: PLC0415 - the core's alone
    routing = owner_routing(Path(workspace))
    agent, owner = (str(routing.get(k) or "").strip() for k in ("identity", "owner"))
    room = owner_dm(routing)
    return (agent, owner, room) if routing.get("private") is True and agent and owner and room else ("", "", "")


def connection_of(where, owner: str) -> "tuple | None":
    """The one check of whose a note is, asked wherever a note bound to `owner` is queued, claimed or sent: the
    verified connection while `owner` is its owner, ("", "", "") while none is verified (the note waits), and None
    when the note is nobody's here, because another owner is verified or none was named (it is discarded)."""
    now = home_of(where).connection()
    return now if owner and now[1] in ("", owner) else None


def entry_id(key: str, episode: str) -> str:
    return json.dumps([key, episode])


def read_ledger(workspace: "Path | Home") -> dict:
    """Every entry by entry_id; {} only when no ledger was ever written. LedgerUnreadable for
    anything else that is not a whole, well-formed ledger: its entries cannot be presumed absent."""
    try:
        d = json.loads((home_of(workspace).state / LEDGER).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise LedgerUnreadable(str(exc)) from exc
    if not isinstance(d, dict) or not all(
            isinstance(e, dict) and isinstance(e.get("name"), str) and e["name"]
            and e.get("state") in (QUEUED, DELIVERED, ACKED) for e in d.values()):
        raise LedgerUnreadable("not a ledger of named entries")
    return d


def _write_ledger(home: Home, ledger: dict) -> None:
    """Every unacknowledged entry, and only the newest ACKED_KEPT acknowledged ones."""
    acked = sorted((k for k, e in ledger.items() if e.get("state") == ACKED),
                   key=lambda k: ledger[k].get("acked") or ledger[k].get("since") or 0)
    dropped = set(acked[:-ACKED_KEPT]) if len(acked) > ACKED_KEPT else set()
    write_state(home.state / LEDGER, {k: e for k, e in ledger.items() if k not in dropped})


def _receipt(home: Home, stem: str) -> Optional[dict]:
    """The outbox item of the notice queued as `stem`: delivered first, else set aside, else None."""
    items = [r for r in list_items(home.results / PROACTIVE_OUTBOX_DIRNAME)
             if str(r.get("item_id") or "").rsplit("~", 1)[0] == stem]
    for status in ("DELIVERED", "PARKED"):
        found = next((r for r in items if r.get("status") == status), None)
        if found is not None:
            return found
    return None


def _never_left(receipt: dict) -> bool:
    """Whether a set-aside item states that nothing was delivered and no send is in doubt."""
    reason = str(receipt.get("reason") or "")
    return not dispatch_unsettled(receipt) and (
        reason in NOT_DELIVERED_REASONS or reason.startswith(NOT_DELIVERED_PREFIXES))


def _publish(home: Home, entry: dict, ledger: dict) -> None:
    """Write the entry's file under its own name; the ledger says so only once it is written."""
    path = home.results / f"{entry['name']}.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    publish_text(path, f"[dm-only]\n{entry['text']}\n")
    entry["published"] = True
    _write_ledger(home, ledger)


def _queue(home: Home, eid: str, key: str, message: str, ledger: dict,
           whose: Optional[str]) -> "tuple[str, str]":
    bound = home.connection() if whose is None else connection_of(home, whose)
    if bound is None:
        return HELD, "it was for an owner this connection no longer has; nothing was queued"
    agent, owner, room = bound
    if not room:
        return HELD, "this connection has no verified owner and owner DM yet; nothing was queued"
    token = f"{hashlib.sha256(eid.encode('utf-8')).hexdigest()[:16]}-{time.time_ns()}"
    entry = {"name": home.named(owner_notice_filename(token, agent, owner, room))[:-len(".txt")], "room": room,
             "text": neutralize_markers(message).strip(), "published": False, "state": QUEUED,
             "key": key, "since": int(time.time())}
    ledger[eid] = entry
    # Recorded first, with its text: a run that dies before the file is written resumes this name.
    _write_ledger(home, ledger)
    _publish(home, entry, ledger)
    return PENDING, "queued for the owner DM"


def _hold(home: Home, entry: dict, ledger: dict, why: str) -> "tuple[str, str]":
    """HELD, with the reason kept on the entry for whoever reads the ledger."""
    if entry.get("held") != why:
        entry["held"] = why
        _write_ledger(home, ledger)
    return HELD, why


def _settle(home: Home, eid: str, key: str, message: str, ledger: dict,
            whose: Optional[str]) -> "tuple[str, str]":
    entry = ledger.get(eid)
    if entry is None:
        if not message.strip():
            return HELD, "no message to queue"
        return _queue(home, eid, key, message, ledger, whose)
    if entry["state"] in (DELIVERED, ACKED):
        return SENT, ("already sent and acknowledged" if entry["state"] == ACKED
                      else "delivered to the owner DM; acknowledge it with --ack once it is recorded")
    stem = entry["name"]
    receipt = _receipt(home, stem)
    if receipt is None:
        if any(home.results.glob(f"{stem}.*")):
            if entry.get("published") is not True:
                entry["published"] = True
                _write_ledger(home, ledger)
            return PENDING, "queued for the owner DM, not delivered yet"
        if entry.get("published") is not True and not any(home.results.rglob(f"*{stem}*")):
            _publish(home, entry, ledger)
            return PENDING, "queued for the owner DM (resumed under the same name)"
        return _hold(home, entry, ledger,
                     "it left the queue without a delivery receipt; held, not queued again and not counted as sent")
    if receipt.get("status") == "PARKED":
        if _never_left(receipt):
            del ledger[eid]
            _write_ledger(home, ledger)
            return HELD, f"not delivered ({receipt.get('reason')}); the next run queues it again"
        return _hold(home, entry, ledger,
                     f"its send has no known outcome ({receipt.get('reason') or 'no reason'}); held, not queued again")
    if receipt.get("destination") != entry.get("room"):
        return _hold(home, entry, ledger,
                     "its receipt does not name the owner DM it was queued for; not counted as sent")
    if not (isinstance(receipt.get("provider_ref"), str) and _EVENT_ID.fullmatch(receipt["provider_ref"])):
        return _hold(home, entry, ledger,
                     "its receipt names no message in the owner DM; held, not queued again and not counted as sent")
    entry.update(state=DELIVERED)
    entry.pop("text", None)
    entry.pop("held", None)
    _write_ledger(home, ledger)
    return SENT, "delivered to the owner DM; acknowledge it with --ack once it is recorded"


def _locked(home: Home):
    return locked_file(home.state / f"{LEDGER}.lock")


def notify(workspace: "Path | Home", key: str, message: str, episode: str = "",
           whose: Optional[str] = None) -> "tuple[str, str]":
    """(SENT | PENDING | HELD, why) for one key and episode, under the ledger's lock. The notice
    is queued at most once, bound to the connection, owner and owner DM verified then, and keeps
    that one name whatever a later run finds. SENT on a receipt for that room, and on every run
    after it; an outcome that is not known is HELD. `whose`: the owner it was written for, and it is queued
    for no other (None: whoever is the owner now)."""
    home = home_of(workspace)
    with _locked(home):
        try:
            ledger = read_ledger(home)
        except LedgerUnreadable as exc:
            return HELD, (f"the notice ledger cannot be read ({exc}); nothing was queued. Check the owner DM, "
                          f"then repair or move aside state/{LEDGER}")
        return _settle(home, entry_id(key, episode), key, message, ledger, whose)


def acknowledge(workspace: "Path | Home", key: str, episode: str = "") -> "tuple[bool, str]":
    """The caller has recorded this delivered notice: its entry may now age out. False, and
    nothing changed, unless the entry is delivered or already acknowledged."""
    home = home_of(workspace)
    with _locked(home):
        try:
            ledger = read_ledger(home)
        except LedgerUnreadable as exc:
            return False, f"the notice ledger cannot be read ({exc})"
        entry = ledger.get(entry_id(key, episode))
        if entry is None or entry["state"] not in (DELIVERED, ACKED):
            return False, "there is no delivered notice for this key and episode to acknowledge"
        if entry["state"] == DELIVERED:
            # With its time: the bound drops the acknowledgements made longest ago, and the file is sorted by name.
            entry.update(state=ACKED, acked=time.time())
            _write_ledger(home, ledger)
        return True, "acknowledged"


def forget(workspace: "Path | Home", key: str, episode: str = "") -> None:
    """Delete a notice that is not to be sent any more, its words included; one a bridge has already taken
    stays bound to the owner it was queued for."""
    home = home_of(workspace)
    with _locked(home):
        ledger = read_ledger(home)
        entry = ledger.pop(entry_id(key, episode), None)
        if entry is not None:
            (home.results / f"{entry['name']}.txt").unlink(missing_ok=True)
            _write_ledger(home, ledger)


def held_entries(workspace: "Path | Home") -> "list[tuple[str, str, int]]":
    """(key, reason, since) of every held notice, for a health surface; raises LedgerUnreadable."""
    return [(str(e.get("key") or ""), str(e["held"]), int(e.get("since") or 0))
            for e in read_ledger(workspace).values() if e.get("state") == QUEUED and e.get("held")]


def main(argv=None) -> int:
    from quiet_args import QuietParser
    ap = QuietParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--workspace", default="", help="default: the resolved workspace")
    ap.add_argument("--key", required=True, help="what this notice is deduplicated by")
    ap.add_argument("--episode", default="", help="which notice for this key; a new one is a new episode")
    ap.add_argument("--message", default="", help="the notice text; needed the first time a key is seen")
    ap.add_argument("--ack", action="store_true", help="the caller has recorded this sent notice")
    ap.add_argument("--forget", action="store_true", help="it is not to be sent any more, or nobody asks for it again")
    a = ap.parse_args(argv)
    if a.workspace:
        workspace = Path(a.workspace)
    else:
        from workspace_default import resolve_workspace  # noqa: PLC0415 - the core's alone
        workspace = resolve_workspace()
    if a.forget:
        try:
            forget(workspace, a.key, a.episode)
        except LedgerUnreadable as exc:
            print(f"held: the notice ledger cannot be read ({exc})")
            return 3
        print(f"forgotten {a.key}")
        return 0
    if a.ack:
        ok, why = acknowledge(workspace, a.key, a.episode)
        print(f"acked {a.key} {why}" if ok else f"held: {why}")
        return 0 if ok else 3
    state, why = notify(workspace, a.key, a.message, a.episode)
    print(f"{state} {a.key} {why}" if state != HELD else f"{state}: {why}")
    if state == HELD:
        print(f"owner_notice: held: {why}", file=sys.stderr)
    return 0 if state == SENT else 3


if __name__ == "__main__":
    sys.exit(main())
