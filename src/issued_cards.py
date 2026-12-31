"""The agent panel cards this agent itself posted, so a card click counts only as an answer to one of them.

Any room member can post a message that looks like a card, and the owner's tap on its button sends its
reply text as the owner. So a click acts only when it names a card recorded here (written when this
agent posted it), in the room it was posted in, replies to that card's own event, and carries a text
that card offered. One JSON file per workspace: event id -> {card id, room, lane, handler, offered reply
text -> its command ("" for plain words), picker, expiry}. A newer card with the same id in the same
room replaces the older record, so a settled card's buttons stop acting; the replaced event is kept as
retired, so a retried send the platform answers with it is a no-op and never displaces the newer card. A retired
record keeps what its card offered and which event replaced it (`by`), so a tap on it can be told apart from
a forgery and followed to the card that shows now (`successor`). The caller passes the
workspace; nothing here resolves it. Standard library only, plus file_lock and local_record.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Mapping, Optional

LEDGER = ("state", "agent-cards", "issued.json")
TTL_S = 3 * 86400
MAX_CARDS = 500
# Retired ids and send intents must outlive the live-card cap, or a replay under load finds neither.
MAX_RETIRED = 10 * MAX_CARDS


def ledger_path(workspace: Path) -> Path:
    return Path(workspace).joinpath(*LEDGER)


def _actions(card: Mapping[str, object]):
    """Every button, footer link, row action and menu item of `card`."""
    def walk(b: object):
        if isinstance(b, dict):
            yield b
            for item in b.get("items") or []:
                yield from walk(item)

    for b in card.get("buttons") or []:
        yield from walk(b)
    yield from walk(card.get("footer_link"))
    for grp in card.get("groups") or []:
        for row in (grp.get("rows") or []) if isinstance(grp, dict) else []:
            for act in (row.get("actions") or []) if isinstance(row, dict) else []:
                yield from walk(act)


def offered(card: Mapping[str, object]) -> dict:
    """{reply text: command} for every `reply` action of `card` and its shuffle; "" for a reply that is
    plain words. A text two actions give different commands is dropped: a click on it could mean either."""
    pairs = [(b["reply"].strip(), b["command"] if isinstance(b.get("command"), str) else "")
             for b in _actions(card) if b.get("kind") == "reply" and isinstance(b.get("reply"), str)]
    header = card.get("header")
    shuffle = header.get("shuffle") if isinstance(header, dict) else None
    if isinstance(shuffle, dict) and isinstance(shuffle.get("reply"), str):
        pairs.append((shuffle["reply"].strip(), ""))
    out: dict = {}
    for text, command in pairs:
        out[text] = command if out.get(text, command) == command else None
    return {t: c for t, c in out.items() if t and c is not None}


def sealed_offers(card: Mapping[str, object]) -> list:
    """The reply texts of `card` that hand over its sealed input (uses_input, on an input with a seal)."""
    inp = card.get("input")
    if not (isinstance(inp, dict) and isinstance(inp.get("seal"), dict)):
        return []
    offers = offered(card)
    return sorted({b["reply"].strip() for b in _actions(card) if b.get("kind") == "reply" and b.get("uses_input") is True
                   and isinstance(b.get("reply"), str) and b["reply"].strip() in offers})


def has_picker(card: Mapping[str, object]) -> bool:
    """Whether `card` holds a connect picker, whose no-match path replies "Connect <typed text>"."""
    return any(b.get("kind") == "connect_picker" for b in _actions(card))


def _load(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _read(path: Path) -> dict:
    cards = _load(path).get("cards")
    return cards if isinstance(cards, dict) else {}


# A limit or signed-out card must be found again when its stop is over, which a weekly limit takes 7 days to
# be. One that names its stop is kept until closed; one that names none, known by its offer, for this long more.
UNCLOSED_S = 5 * 86400
_STOP_OFFERS = ("retry now", "Sign in again")


def _unclosed(entry: object, now: float) -> bool:
    """Whether `entry`, past its time or not, is a limit or signed-out card nobody closed. Kept, not live: its
    buttons still stop acting at `expires_at`."""
    if not isinstance(entry, dict) or entry.get("why") == "settled":
        return False
    offers = entry.get("offers")
    return bool(entry.get("stop")) or (isinstance(offers, dict) and any(o in offers for o in _STOP_OFFERS)
                                       and float(entry.get("expires_at") or 0) > now - UNCLOSED_S)


def _retired(path: Path, now: float) -> dict:
    """{event id: {"why": "replaced" | "settled", "expires_at"}} of cards no longer live, unexpired."""
    got = _load(path).get("retired")
    return {k: v for k, v in (got.items() if isinstance(got, dict) else ())
            if isinstance(v, dict) and float(v.get("expires_at") or 0) > now}


def intend(workspace: Path, operation_id: str, *, now: Optional[float] = None) -> float:
    """Note, before the send, when the card sent as `operation_id` was first meant; a retried send keeps
    its first time. Pass the result to record() as `issued_at`, so a replayed older card never displaces
    a newer one even when its first record was lost."""
    from file_lock import locked_file
    from local_record import write_whole
    now = time.time() if now is None else now
    path = ledger_path(workspace)
    with locked_file(path.with_name(path.name + ".lock")):
        doc = _load(path)
        intents = {k: v for k, v in (doc.get("intents") or {}).items()
                   if isinstance(v, (int, float)) and v > now - TTL_S}
        # Strictly after every earlier intent, so two sends in one clock tick still have an order.
        first = intents.setdefault(str(operation_id), max([now] + [v + 1e-6 for v in intents.values()]))
        old = sorted(intents.items(), key=lambda kv: kv[1])[-MAX_RETIRED:]
        write_whole(path, {**doc, "intents": dict(old)})
    return float(first)


def record(workspace: Path, event_id: str, card: Mapping[str, object], *, room: str = "", lane: str = "",
           handler: str = "", now: Optional[float] = None, ttl_s: float = TTL_S,
           issued_at: Optional[float] = None, edited: bool = False, stop: str = "",
           surface: Optional[Mapping[str, object]] = None) -> bool:
    """Remember that this agent posted `card` as `event_id` in `room` on connection `lane`; `handler` is
    the script that runs its commands. Older records of the same card id in that room are dropped; a card
    issued before a live one of its id (`issued_at`, from intend()) is retired instead. With `edited`,
    `card` is what `event_id` shows now (an accepted edit of a card this agent posted there): that event's
    earlier record, live or retired, gives way to it. `stop`: the limit or sign-out the card tells of, so no
    tap on it ever reaches the card of another one. `surface`: the screen the message also shows, kept for the
    edit that closes it. False when the card offers no reply to remember, or
    was not kept."""
    if not (isinstance(event_id, str) and event_id.startswith("$")):
        return False
    payloads, picker, card_id = offered(card), has_picker(card), str(card.get("id") or "")
    sealed = {"sealed": sealed_offers(card)} if sealed_offers(card) else {}
    of_stop = {**({"stop": stop} if stop else {}), **({"surface": dict(surface)} if surface else {})}
    from file_lock import locked_file
    from local_record import write_whole
    now = time.time() if now is None else now
    path = ledger_path(workspace)
    with locked_file(path.with_name(path.name + ".lock")):
        live_cards = {k: v for k, v in _read(path).items()
                      if isinstance(v, dict) and (float(v.get("expires_at") or 0) > now or _unclosed(v, now))}
        gone = _load(path).get("retired")
        retired = {**{k: v for k, v in (gone.items() if isinstance(gone, dict) else ()) if _unclosed(v, now)},
                   **_retired(path, now)}
        # An event the platform hands back for a retried send is no newer card: a superseded or settled one
        # stays retired (a settled card's buttons never act twice), and a live one replaces nothing.
        if edited:
            was = live_cards.pop(event_id, None) or retired.get(event_id) or {}
            retired.pop(event_id, None)
            if not (payloads or picker):    # the edit has no buttons: the ones it replaced never act again
                retired[event_id] = _retire(dict(was, room=room or was.get("room")), "settled", now)
        elif event_id in retired:
            return False
        cards = dict(live_cards)
        order = now if issued_at is None else float(issued_at)
        if event_id not in live_cards:
            same = {k: v for k, v in live_cards.items()
                    if v.get("card_id") == card_id and str(v.get("room") or "") == room}
            newer = [k for k, v in same.items() if float(v.get("issued_at") or 0) > order]
            if newer:
                # Recorded after the card that replaced it: kept as it would be had it been recorded first.
                by = max(newer, key=lambda k: float(same[k].get("issued_at") or 0))
                mine = {"card_id": card_id, "offers": payloads, "picker": picker, "room": room, "lane": lane,
                        "handler": handler, "expires_at": now + ttl_s, **sealed, **of_stop}
                retired[event_id] = _retire(mine, "replaced", now, by=by)
                _save(path, cards, retired)
                return False
            for k, v in same.items():
                cards.pop(k)
                retired[k] = _retire(v, "replaced", now, by=event_id)
        if payloads or picker:
            cards[event_id] = {"card_id": card_id, "offers": payloads, "picker": picker, "room": room,
                               "lane": lane, "handler": handler, "expires_at": now + ttl_s, "issued_at": order,
                               **sealed, **of_stop}
        _save(path, cards, retired)
    return bool(payloads or picker)


def _save(path: Path, cards: dict, retired: dict) -> None:
    """Write the ledger under the caller's lock, keeping the send intents it holds."""
    from local_record import write_whole
    newest = sorted(cards.items(), key=lambda kv: kv[1]["expires_at"])[-MAX_CARDS:]
    old = sorted(retired.items(), key=lambda kv: float(kv[1].get("expires_at") or 0))[-MAX_RETIRED:]
    write_whole(path, {**_load(path), "cards": dict(newest), "retired": dict(old)})


def _retire_until(entry: object, now: float) -> float:
    """How long a retired id stays known: a full TTL from now at least, past a short-lived card's own life,
    so a send retried after the card expired still finds it retired."""
    own = float(entry.get("expires_at") or 0) if isinstance(entry, dict) else 0.0
    return max(own, now + TTL_S)


# What a retired record keeps of its card, so a later tap on it is still known as one on this agent's card.
_KEPT = ("room", "card_id", "lane", "handler", "offers", "picker", "sealed", "stop", "surface")


def _retire(entry: object, why: str, now: float, by: str = "") -> dict:
    """A retired id's record: the room, card id, connection, handler and offers its card had, when known,
    and `by`, the event that replaced it."""
    kept = {k: entry[k] for k in _KEPT if isinstance(entry, dict) and entry.get(k) not in (None, "")}
    return {"why": why, "expires_at": _retire_until(entry, now), **kept, **({"by": by} if by else {})}


def settle(workspace: Path, event_id: str, *, now: Optional[float] = None, stop: str = "") -> bool:
    """Forget the card posted as `event_id`, and with `stop` every other card of that stop, so no button of
    them acts again; False when none was known."""
    from file_lock import locked_file
    from local_record import write_whole
    path = ledger_path(workspace)
    with locked_file(path.with_name(path.name + ".lock")):
        cards, retired = _read(path), _load(path).get("retired") or {}
        over = {k: v for k, v in [*retired.items(), *cards.items()]
                if k == str(event_id or "") and isinstance(v, dict) and v.get("why") != "settled"}
        if stop:
            over.update({k: v for k, v in [*retired.items(), *cards.items()]
                         if isinstance(v, dict) and v.get("stop") == stop and v.get("why") != "settled"})
        if not over:
            return False
        for k, entry in over.items():
            cards.pop(k, None)
            retired[k] = _retire(entry, "settled", time.time() if now is None else now)
        write_whole(path, {**_load(path), "cards": cards, "retired": retired})
    return True


def of_stop(workspace: Path, stop: str) -> list:
    """The events of the cards that tell of `stop` and were not settled, live or replaced. Raises when the
    ledger exists and cannot be read: that is not "no card"."""
    path = ledger_path(workspace)
    if not path.exists():
        return []
    doc = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(doc, dict):
        raise ValueError("the card ledger is not an object")
    return [k for k, v in [*(doc.get("retired") or {}).items(), *(doc.get("cards") or {}).items()]
            if isinstance(v, dict) and stop and v.get("stop") == stop and v.get("why") != "settled"]


def unclosed(workspace: Path, event_id: str) -> Optional[dict]:
    """The record of the card posted as `event_id` that nobody settled, past its time or replaced too; else None."""
    path = ledger_path(workspace)
    for entry in (_read(path).get(str(event_id or "")), (_load(path).get("retired") or {}).get(str(event_id or ""))):
        if isinstance(entry, dict) and entry.get("why") != "settled":
            return entry
    return None


def live(workspace: Path, event_id: str, *, now: Optional[float] = None) -> Optional[dict]:
    """The unexpired record of the card this agent posted as `event_id`, else None."""
    entry = _read(ledger_path(workspace)).get(str(event_id or ""))
    now = time.time() if now is None else now
    if not isinstance(entry, dict) or float(entry.get("expires_at") or 0) <= now:
        return None
    return entry if isinstance(entry.get("offers"), dict) else None


def retired(workspace: Path, event_id: str, *, now: Optional[float] = None) -> Optional[dict]:
    """The record of the card this agent posted as `event_id` that is no longer live (replaced or settled),
    while it is still remembered; None for a live card or an id it does not know."""
    now = time.time() if now is None else now
    entry = _retired(ledger_path(workspace), now).get(str(event_id or ""))
    return entry if isinstance(entry, dict) else None


def successor(workspace: Path, event_id: str, *, now: Optional[float] = None) -> Optional[tuple]:
    """(event id, record) of the live card that replaced the retired card `event_id`, through any chain of
    replacements; None when it was settled, when nothing that replaced it is live now, or when a card on the
    way tells of another stop (limit or sign-out) than `event_id` did, which one that named none always does."""
    now = time.time() if now is None else now
    path = ledger_path(workspace)
    gone, cards, seen = _retired(path, now), _read(path), set()
    at = str(event_id or "")
    stop = (gone.get(at) or {}).get("stop")
    while at in gone and at not in seen:
        if gone[at].get("stop", stop) != stop:
            return None
        seen.add(at)
        nxt = str(gone[at].get("by") or "")
        if not nxt or gone[at].get("why") != "replaced":
            return None
        at = nxt
    entry = live(workspace, at, now=now) if at != str(event_id or "") else None
    if (entry or {}).get("stop", stop) != stop:
        return None
    return (at, entry) if entry is not None and isinstance(cards.get(at), dict) else None


def known(workspace: Path, event_id: str, *, now: Optional[float] = None) -> bool:
    """Whether the ledger holds any record of `event_id` as a card this agent posted: live, past its time but
    still kept, or retired and not yet forgotten."""
    path, event = ledger_path(workspace), str(event_id or "")
    return bool(event) and (isinstance(_read(path).get(event), dict)
                            or event in _retired(path, time.time() if now is None else now))


def issued(workspace: Path, event_id: str, room: str = "", *, now: Optional[float] = None) -> bool:
    """Whether this agent's ledger knows `event_id` as a card it posted, in `room` when one is given: live,
    or retired and not yet forgotten. A record that names no room vouches for none; an id it does not know
    may be anyone's message."""
    now = time.time() if now is None else now
    path = ledger_path(workspace)
    entry = _read(path).get(str(event_id or ""))
    if not (isinstance(entry, dict) and float(entry.get("expires_at") or 0) > now):
        entry = _retired(path, now).get(str(event_id or ""))
    return isinstance(entry, dict) and (not room or str(entry.get("room") or "") == room)


def main(argv=None) -> int:
    """`record --workspace W --event-id $E [--room R --lane L --handler H]` with the posted card (or its room.message.send payload) on stdin."""
    import argparse
    p = argparse.ArgumentParser(description="Remember a card this agent posted.")
    p.add_argument("verb", choices=("record",))
    p.add_argument("--workspace", required=True)
    p.add_argument("--event-id", required=True)
    p.add_argument("--room", default="")
    p.add_argument("--lane", default="")
    p.add_argument("--handler", default="")
    args = p.parse_args(argv)
    try:
        doc = json.loads(sys.stdin.read())
    except ValueError:
        print(json.dumps({"recorded": False, "why": "stdin is not JSON"}))
        return 2
    card = (((doc.get("extra_content") or {}).get("space.ag2.card")) if isinstance(doc, dict) else None) or doc
    ok = isinstance(card, dict) and record(Path(args.workspace), args.event_id, card, room=args.room, lane=args.lane,
                                        handler=args.handler)
    print(json.dumps({"recorded": bool(ok)}))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
