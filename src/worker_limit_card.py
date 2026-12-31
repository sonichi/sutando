"""One owner card for all pool workers stopped by the same usage limit.

Each worker keeps its own limit requirement (`hitl.tui_gate.LIMIT_EPISODE`): its monitor and the
pool's sweep raise, answer and close it as before. Those are marked `hitl.manager.ON_SHARED_CARD`,
so they are records, not messages. `sync` derives the card the owner sees from the open ones: one
per runtime, account and limited model, edited as workers join or leave and closed with the last.

What to recommend is limit_auto_switch's choice, never decided here. The owner's sentences are the
constants below, and only there.
"""
from __future__ import annotations

import hashlib
import re
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional

SOURCE = "worker-limit"     # the shared card's `subject.source`
FACTS = "limit_facts"       # what a worker's own record knows of its limit

# -- what the owner reads ----------------------------------------------------
TITLE_ONE = "{who} is at {limit}"
TITLE_MANY = "{n} workers are at {limit}"
MODEL_LIMIT = "the {model} limit"
ANY_LIMIT = "the usage limit"
SWITCH = "I recommend switching to {model}, so work can go on now."
WAIT_EVERY = "I recommend waiting: this limit covers every model."
WAIT = "I recommend waiting: I see no other model to switch to."
UNTIL = "{who} can't continue until {when}."
NO_TIME = "{who} can't continue. I can't read when it ends."

_SEAT = re.compile(r"^(?:worker )?(.*?)(?: \([0-9a-f]{32}\))?$")


def is_member(req) -> bool:
    from hitl.manager import ON_SHARED_CARD
    return bool((req.subject or {}).get(ON_SHARED_CARD))


def limit_facts(workspace: Path, session: str, runtime: Optional[str], prompt: Optional[str], pane: Optional[str],
                known: Optional[Dict] = None) -> Dict:
    """What `prompt` (else `pane`) says of this worker's limit, over what is `known` of it already: a
    screen that repaints with less never takes a fact away."""
    import core_limit_hold
    import limit_auto_switch
    import recovery_actions
    from hitl import recovery
    known = dict(known or {})
    said, one_model = limit_auto_switch.named_model(workspace, runtime, prompt, pane)
    current = recovery_actions.session_model(workspace, session)
    model = limit_auto_switch.family(said or (current if one_model else None)) or (said or "").lower()
    now = time.time()
    limit = core_limit_hold.classify_text(prompt or "", now)
    facts = {"name": known.get("name"), "model": model or known.get("model") or "",
             "every": bool(known.get("every") or (limit and limit.all_models)),
             "until": (limit.reset_at if limit else None) or known.get("until"),
             "account": known.get("account") or core_limit_hold.limit_account(workspace, session) or ""}
    facts["list_at"] = _list_at(workspace, runtime)
    if facts["model"]:
        row = limit_auto_switch.pick(workspace, runtime, current, facts["model"])
        facts["switch"] = {"id": recovery.action_id(recovery.SWITCH_MODEL, row["key"]), "model": row["label"]} if row else None
    return facts


def _list_at(workspace: Path, runtime: Optional[str]):
    """Which read of the runtime's model list is current: a later one gives every row a new button id."""
    import runtime_models
    return (runtime_models.read(workspace, runtime) or {}).get("at")


def _complete(facts: Dict, workspace: Path, runtime: Optional[str]) -> bool:
    return bool((facts.get("model") or facts.get("every")) and facts.get("until") and facts.get("account")
                and facts.get("list_at") == _list_at(workspace, runtime))


def raise_member(manager, workspace: Path, req, name: str, prompt: Optional[str], pane: Optional[str] = None):
    """`manager.create(req)` for a worker's usage-limit requirement, shown on the shared card. When that
    can't be done the worker's own card is shown instead: a limit is never silent."""
    from hitl.manager import ON_SHARED_CARD
    try:
        with manager.store.locked():
            have = next((r for r in manager.active() if (r.runtime, r.kind, r.guard) == (req.runtime, req.kind, req.guard)
                         and (r.device or {}).get("id") == (req.device or {}).get("id")), None)
            if have is not None and not is_member(have):
                return manager.create(req)          # a card of its own from before: it stays one until it closes
            facts = dict((have.subject or {}).get(FACTS) or {}) if have is not None else {}
            if not _complete(facts, workspace, req.runtime):
                fresh = {**limit_facts(workspace, str(req.subject["session"]), req.runtime, prompt, pane, facts),
                         "name": _SEAT.match(name).group(1) or name}
                if have is not None and fresh != facts:
                    have.subject = {**have.subject, FACTS: fresh}
                    manager.store.save(have)
                facts = fresh
            req.subject = {**(req.subject or {}), ON_SHARED_CARD: True, FACTS: facts}
            # The shared card first: a stop in between must not leave a record nobody sees.
            sync(manager, joining=req if have is None else None)
            return manager.create(req)
    except Exception as exc:  # noqa: BLE001 - never let the shared card silence a limit
        print(f"shared limit card failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return _on_its_own(manager, req)


def _on_its_own(manager, req):
    from hitl.manager import ON_SHARED_CARD
    req.subject = {k: v for k, v in (req.subject or {}).items() if k != ON_SHARED_CARD}
    with manager.store.locked():
        got = manager.create(req)
        if is_member(got):
            got.subject = {k: v for k, v in got.subject.items() if k != ON_SHARED_CARD}
            manager.store.save(got)
        return got


def _guard(req) -> str:
    facts = (req.subject or {}).get(FACTS) or {}
    cause = "\n".join([req.runtime, str(facts.get("account") or ""), str(facts.get("model") or "")])
    return f"{SOURCE}:{hashlib.sha256(cause.encode()).hexdigest()[:16]}"


def _names(members: List) -> str:
    names = [str(m.subject[FACTS].get("name") or m.subject["session"]) for m in members]
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _card(guard: str, members: List):
    """The shared card for `members`, as it should read now."""
    from core_quota_notice import reset_from_epoch
    from hitl.recovery import SEAT_MODEL_SWITCH
    from hitl.schema import HumanRequirement
    facts = [m.subject[FACTS] for m in members]
    model = facts[0].get("model") or ""
    limit = MODEL_LIMIT.format(model=model.capitalize()) if model else ANY_LIMIT
    who = _names(members)
    switch = next((f["switch"] for f in facts if f.get("switch")), None)
    ends = max((f["until"] for f in facts if f.get("until")), default=None)
    advice = (SWITCH.format(model=switch["model"]) + " " + SEAT_MODEL_SWITCH if switch
              else WAIT_EVERY if not model and any(f.get("every") for f in facts) else WAIT)
    return HumanRequirement(
        kind="core-blocked", runtime=members[0].runtime, guard=guard,
        title=TITLE_ONE.format(who=who, limit=limit) if len(members) == 1 else TITLE_MANY.format(n=len(members), limit=limit),
        message=f"{advice}\n\n{UNTIL.format(who=who, when=reset_from_epoch(ends)) if ends else NO_TIME.format(who=who)}",
        device={"id": guard, "name": "worker pool"}, subject={"source": SOURCE, "remind": False})


def sync(manager, joining=None) -> List[str]:
    """Make the shared cards say what the open worker records say; returns the ids it raised, edited or
    closed. Safe to repeat: nothing is written when nothing changed."""
    from hitl.schema import STATUS_PENDING
    done = []
    with manager.store.locked():
        active = manager.active()
        cards = {r.guard: r for r in active if (r.subject or {}).get("source") == SOURCE}
        causes: Dict[str, List] = {}
        for m in sorted([r for r in active if is_member(r)] + ([joining] if joining is not None else []),
                        key=lambda r: r.created_at):
            causes.setdefault(_guard(m), []).append(m)
        for guard, members in causes.items():
            want, have = _card(guard, members), cards.pop(guard, None)
            if have is None:
                done.append(manager.create(want).id)
            elif have.status == STATUS_PENDING and (have.title, have.message, have.actions) != (want.title, want.message, want.actions):
                have.title, have.message, have.actions = want.title, want.message, want.actions
                have.revision += 1
                have.updated_at = time.time()
                manager.store.save(have)
                done.append(have.id)
        for card in cards.values():
            manager.resolve(card.id)
            done.append(card.id)
    return done
