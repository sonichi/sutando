"""One owner card for all pool workers signed out of the same account.

Each worker keeps its own signed-out requirements (its monitor's and the pool sweep's), raised and closed
as before: the monitor's only on proof that the worker is signed in again. They are marked
`hitl.manager.ON_SHARED_CARD`, so they are records, not messages. `sync` derives the card the owner sees
from the open ones, edited as workers join or leave and closed with the last. Its button opens a worker's
own terminal: a client's own sign-in button acts on the computer's main core, never on a worker.

A worker whose account can't be read has a card of its own. The owner's sentences are the constants below,
and only there.
"""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path
from typing import List

import worker_limit_card as shared

SOURCE = "worker-sign-in"   # the shared card's `subject.source`, and what a worker's record is marked with
FACTS = "sign_in_facts"     # {"name", "account" (a local digest, never shown)} of a worker's own record

# -- what the owner reads ----------------------------------------------------
TITLE_ONE = "{who} is signed out"
TITLE_MANY = "{n} workers are signed out"
ADVICE = "I recommend signing in again, so work can go on."
BLOCKED = "{who} can't continue until then."
HOW = {"claude": "Open {first}'s terminal, type /login and follow the steps.",
       "codex": "Open {first}'s terminal, run codex login and follow the steps."}
HOW_ELSE = "Open {first}'s terminal and sign in there."
THE_REST = "Anyone still signed out after that stays on this card."
OPEN = "Open {first}'s terminal"


def is_member(req) -> bool:
    from hitl.manager import ON_SHARED_CARD
    return (req.subject or {}).get(ON_SHARED_CARD) == SOURCE


def raise_member(manager, workspace: Path, req, name: str):
    """`manager.create(req)` for a signed-out worker's requirement, shown on the shared card. When that
    can't be done the worker's own card is shown instead: a sign-out is never silent."""
    import core_limit_hold
    from hitl.manager import AUTH_KIND, ON_SHARED_CARD
    try:
        with manager.store.locked():
            have = next((r for r in manager.active() if (r.runtime, r.kind) == (req.runtime, req.kind)
                         and (r.device or {}).get("id") == (req.device or {}).get("id")
                         and (r.guard == req.guard or req.kind == AUTH_KIND)), None)
            if have is not None and not is_member(have):
                return manager.create(req)          # a card of its own from before: it stays one until it closes
            session = str(req.subject["session"])
            facts = dict(have.subject[FACTS]) if have is not None else {"name": shared.seat_name(name)}
            if not facts.get("account"):
                facts["account"] = core_limit_hold.limit_account(workspace, session) or ""
            if have is not None and facts != have.subject[FACTS]:
                have.subject = {**have.subject, FACTS: facts}
                manager.store.save(have)
            req.subject = {**req.subject, ON_SHARED_CARD: SOURCE, FACTS: facts}
            # The shared card first: a stop in between must not leave a record nobody sees.
            sync(manager, joining=req if have is None else None)
            return manager.create(req)
    except Exception as exc:  # noqa: BLE001 - never let the shared card silence a sign-out
        print(f"shared sign-in card failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return shared._on_its_own(manager, req)


def _guard(req) -> str:
    account = req.subject[FACTS].get("account") or f"unknown:{req.subject['session']}"
    return f"{SOURCE}:{hashlib.sha256(f'{req.runtime}|{account}'.encode()).hexdigest()[:16]}"


def _card(guard: str, members: List, have=None):
    """The shared card for `members`, as it should read now. A worker with two records is named once."""
    from hitl.schema import Action, HumanRequirement
    workers = {m.subject["session"]: m.subject[FACTS]["name"] for m in members}
    session, first = next(iter(workers.items()))
    runtime, n, who = members[0].runtime, len(workers), shared.listed(list(workers.values()))
    return HumanRequirement(
        kind="core-blocked", runtime=runtime, guard=guard,
        title=TITLE_ONE.format(who=who) if n == 1 else TITLE_MANY.format(n=n),
        message="\n\n".join([ADVICE, BLOCKED.format(who=who), HOW.get(runtime, HOW_ELSE).format(first=first),
                             *([THE_REST] if n > 1 else [])]),
        actions=[Action("open_terminal", "open_terminal", OPEN.format(first=first))],
        device={"id": session, "name": first if n == 1 else "worker pool"}, subject={"source": SOURCE, "sign_in": True})


def sync(manager, joining=None) -> List[str]:
    """Make the sign-in cards say what the open worker records say (worker_limit_card.sync_cards). The one
    button is the viewer's own: a tap that still reached the store leaves the card waiting."""
    from hitl.schema import STATUS_IN_PROGRESS
    with manager.store.locked():
        for card in manager.active():
            if (card.subject or {}).get("source") == SOURCE and card.status == STATUS_IN_PROGRESS:
                manager.reopen(card.id)
        return shared.sync_cards(manager, SOURCE, is_member, _guard, _card, joining)
