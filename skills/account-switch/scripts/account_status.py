"""The account card as an `AccountStatus` screen of the trusted catalog (`space.ag2.surface`), sent beside
the agent panel (`space.ag2.card`) while `cards.account_status` is on.

The screen says and offers what the panel does. `of_card` answers None for a panel that holds anything the
component has no field for (a sealed input, a link, an expiry), so nothing is ever left out unsaid: that
card goes out as the panel alone. `offers` is what the card ledger records its buttons from; it reads the
screen, and the panel only for the choices a screen marks as not tappable. Standard library only.
"""
from __future__ import annotations

import json
from typing import Mapping, Optional

FIELD = "space.ag2.surface"
CATALOG = "space.ag2.agent-surfaces.v1"
COMPONENT = "AccountStatus"
STOP = "space_ag2_stop"
# The web reader's limits (its SURFACE_LIMITS): past any of them it draws nothing of the screen.
TEXT_MAX, ID_MAX, BYTES_MAX = 1000, 120, 64 * 1024

_CARD = {"kind", "v", "id", "state", "header", "text", "groups", "buttons", "note", "note_tone", "account_controls"}
_CHOICE = {"label", "kind", "style", "reply", "command", "confirm", "disabled"}


class _NoField(Exception):
    """The panel holds something the component cannot say."""


def _only(given: Mapping, known: set) -> Mapping:
    if set(given) - known:
        raise _NoField(sorted(set(given) - known)[0])
    return given


def _choice(b: Mapping) -> dict:
    _only(b, _CHOICE)
    if b.get("kind") != "reply" or not b.get("reply"):
        raise _NoField("kind")
    if b.get("disabled"):
        return {"label": b["label"], "disabled": True}
    return {k: b[k] for k in ("label", "reply", "command", "confirm") if b.get(k)}


def _row(row: Mapping) -> dict:
    _only(row, {"title", "subtitle", "actions"})
    choices = []
    for act in row.get("actions") or []:
        if act.get("kind") == "menu":
            choices += [_choice(i) for i in _only(act, {"label", "kind", "style", "items"})["items"]]
        else:
            choices.append(_choice(act))
    return {"title": row["title"], **({"value": row["subtitle"]} if row.get("subtitle") else {}), "choices": choices}


def _buttons(buttons: list) -> list:
    """The buttons; the first primary one that can be tapped, and no other, says so."""
    main = next((b for b in buttons if b.get("style") == "primary" and not b.get("disabled")), None)
    return [{**_choice(b), **({"primary": True} if b is main else {})} for b in buttons]


def _component(card: Mapping) -> dict:
    header = _only(_only(card, _CARD)["header"], {"title", "avatar"})
    groups = [_only(g, {"rows"}) for g in card.get("groups") or []]
    out = {"id": "root", "component": COMPONENT, "cardId": card["id"], "title": header["title"], "text": card["text"],
           "rows": [_row(r) for g in groups for r in g["rows"]], "buttons": _buttons(card.get("buttons") or []),
           "note": card.get("note")}
    return {k: v for k, v in out.items() if v}


def _fits(value: object) -> bool:
    if isinstance(value, str):
        return len(value) <= TEXT_MAX
    if isinstance(value, dict):
        return all(_fits(v) for v in value.values())
    return all(_fits(v) for v in value) if isinstance(value, list) else True


def of_card(card: Mapping, surface_id: str, owner: str, stop: Optional[Mapping] = None, closed: bool = False) -> Optional[dict]:
    """The screen `surface_id` that shows `owner` this panel, or None when it cannot be one. `stop`: the
    limit or sign-out it tells of ({stop_id, and stop_account and stop_model when known})."""
    try:
        create = {"surfaceId": surface_id, "catalogId": CATALOG, "components": [_component(card)]}
    except (_NoField, KeyError):
        return None
    if stop:
        create["metadata"] = {"extensions": {STOP: {"v": 1, **stop}}}
    out = {"version": 1, "surface_id": surface_id, "for": owner, **({"closed": True} if closed else {}),
           "messages": [{"version": "1.0", "createSurface": create}]}
    size = len(json.dumps(out, ensure_ascii=False).encode("utf-8"))
    known = owner.startswith("@") and 0 < len(surface_id) <= ID_MAX
    return out if known and size <= BYTES_MAX and _fits(out) else None


def shown(surface: Mapping) -> dict:
    """What the ledger keeps of a sent screen, so the edit that closes it is of the same one."""
    create = surface["messages"][0]["createSurface"]
    stop = ((create.get("metadata") or {}).get("extensions") or {}).get(STOP) or {}
    return {"id": surface["surface_id"], "for": surface["for"],
            **({"stop": {k: v for k, v in stop.items() if k != "v"}} if stop else {})}


def closing(card: Mapping, kept: object) -> Optional[dict]:
    """The closed screen of `card`, for a message whose record says which screen it showed (`shown`)."""
    if not isinstance(kept, dict) or not kept.get("id") or not kept.get("for"):
        return None
    return of_card(card, str(kept["id"]), str(kept["for"]), kept.get("stop"), closed=True)


def offers(surface: Mapping, beside: Optional[Mapping] = None) -> dict:
    """The screen as the card the ledger records (issued_cards.record): its card id and its choices.
    `beside`: the panel in the same message. A client that ignores `disabled` can still send a panel's
    marked choice, and is told so as before; without a panel those choices are not offered at all."""
    root = surface["messages"][0]["createSurface"]["components"][0]
    choices = [c for r in root.get("rows") or [] for c in r["choices"]] + (root.get("buttons") or [])
    acts = list((beside or {}).get("buttons") or [])
    acts += [i for g in (beside or {}).get("groups") or [] for r in g["rows"] for a in r.get("actions") or []
             for i in a.get("items") or [a]]
    return {"id": root["cardId"], "buttons": [{"kind": "reply", "reply": c["reply"], "command": c.get("command")} for c in choices if c.get("reply")]
            + [b for b in acts if b.get("disabled")]}
