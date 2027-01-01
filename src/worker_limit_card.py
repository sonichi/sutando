"""One owner card for all pool workers stopped by the same usage limit.

Each worker keeps its own limit requirement (`hitl.tui_gate.LIMIT_EPISODE`): its monitor and the
pool's sweep raise, answer and close it as before. Those are marked `hitl.manager.ON_SHARED_CARD`,
so they are records, not messages. `sync` derives the card the owner sees from the open ones: one
per runtime, account and limited model, edited as workers join or leave and closed with the last.
A tap on it is taken by `hand_out` as the same tap on each worker's record, whose own monitor checks
and runs it as if it had been tapped there; the shared card says how it went when all have answered.

What to recommend is limit_auto_switch's choice, never decided here. The owner's sentences are the
constants below, and only there.
"""
from __future__ import annotations

import hashlib
import re
import sys
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

SOURCE = "worker-limit"     # the shared card's `subject.source`
FACTS = "limit_facts"       # what a worker's own record knows of its limit
WAIT_ID = "wait"

# The shared card's own `subject`: HANDED is {worker record id: its revision} of the tap handed out,
# RESULT how the last tap went ({"switched": n, "failed": {id: why}}), WAITING the owner's choice to wait.
HANDED, RESULT, WAITING = "handed", "result", "waiting"

# A worker that has not answered a tap by then no longer keeps the buttons away.
HANDED_S = 600.0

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
SWITCH_ALL = "Switch all {n} to {model}"
WAIT_UNTIL = "Wait until {when}"
WAIT_ONLY = "Wait"
OK_WAITING = "Waiting, as you chose. They go on when the limit ends."
SWITCHED = "{n} switched."
STILL = "{who} is still blocked: {why}"
STILL_NO_WHY = "{who} is still blocked."
NOT_TAKEN = "The tap did not reach the workers. Please tap again."

_SEAT = re.compile(r"^(?:worker )?(.*?)(?: \([0-9a-f]{32}\))?$")


def seat_name(name: str) -> str:
    """A worker's own name out of the seat label its monitor or the sweep uses."""
    return _SEAT.match(name).group(1) or name


def is_member(req) -> bool:
    from hitl.manager import ON_SHARED_CARD
    return (req.subject or {}).get(ON_SHARED_CARD) is True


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
    from hitl.schema import STATUS_PENDING
    try:
        with manager.store.locked():
            have = next((r for r in manager.active() if (r.runtime, r.kind, r.guard) == (req.runtime, req.kind, req.guard)
                         and (r.device or {}).get("id") == (req.device or {}).get("id")), None)
            if have is not None and not is_member(have):
                return manager.create(req)          # a card of its own from before: it stays one until it closes
            facts = dict((have.subject or {}).get(FACTS) or {}) if have is not None else {}
            if not _complete(facts, workspace, req.runtime):
                fresh = {**limit_facts(workspace, str(req.subject["session"]), req.runtime, prompt, pane, facts),
                         "name": seat_name(name)}
                if have is not None and fresh != facts:
                    have.subject = {**have.subject, FACTS: fresh}
                    if have.status == STATUS_PENDING and fresh["list_at"] != facts.get("list_at"):
                        # A new read of the model list gives its buttons new ids: the old ones run nothing.
                        have.actions = list(req.actions)
                        have.subject.update({k: v for k, v in (req.subject or {}).items() if k != FACTS})
                        have.revision += 1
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
        if (got.subject or {}).get(ON_SHARED_CARD):
            got.subject = {k: v for k, v in got.subject.items() if k != ON_SHARED_CARD}
            manager.store.save(got)
        return got


def _guard(req) -> str:
    facts = (req.subject or {}).get(FACTS) or {}
    cause = "\n".join([req.runtime, str(facts.get("account") or ""), str(facts.get("model") or "")])
    return f"{SOURCE}:{hashlib.sha256(cause.encode()).hexdigest()[:16]}"


def _names(members: List) -> str:
    return listed([str(m.subject[FACTS].get("name") or m.subject["session"]) for m in members])


def listed(names: List[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _buttons(members: List, first: Optional[str], when: str, waiting: bool) -> List:
    """What the shared card offers, the recommended one (`first`, else waiting) first: one worker's own
    buttons, or what every worker at the limit can take."""
    from hitl import recovery
    from hitl.schema import Action
    actions = list(members[0].actions)
    if len(members) > 1:
        shared = set.intersection(*({a.id for a in m.actions if recovery.is_recovery(a.id)} for m in members))
        actions = [Action(a.id, a.kind, SWITCH_ALL.format(n=len(members), model=a.label.removeprefix("Switch to "))
                          if a.id.startswith(recovery.SWITCH_MODEL + ":") else a.label)
                   for a in actions if a.id in shared]
    actions.sort(key=lambda a: a.id != first)
    if not waiting:
        at = 1 if any(a.id == first for a in actions) else 0
        actions.insert(at, Action(WAIT_ID, "confirmation", WAIT_UNTIL.format(when=when) if when else WAIT_ONLY))
    return actions


def _sooner(member) -> str:
    """How one worker goes on sooner, in the words of its own card."""
    from hitl import recovery, tui_gate
    controls = [a.id for a in member.actions if recovery.is_recovery(a.id)]
    menu = bool((member.subject or {}).get("option_for_action"))
    said = tui_gate.limit_unblock(member.subject["session"], member.runtime, controls=controls or None, menu=menu)
    return said.replace(tui_gate.RETRY_LINE, tui_gate.RETRY_SEAT_LINE)


def _result(members: List, result: Optional[Dict]) -> List[str]:
    """How the last tap went, for the workers still here."""
    lines = [SWITCHED.format(n=result["switched"])] if result and result.get("switched") else []
    if result and result.get("not_taken"):
        lines.append(NOT_TAKEN)
    for m in members:
        if m.id in ((result or {}).get("failed") or {}):
            why = result["failed"][m.id]
            lines.append((STILL if why else STILL_NO_WHY).format(who=_names([m]), why=why))
    return lines


def _card(guard: str, members: List, have=None):
    """The shared card for `members`, as it should read now; `have` is the card as it stands."""
    from core_quota_notice import reset_from_epoch
    from hitl.recovery import SEAT_MODEL_SWITCH
    from hitl.schema import HumanRequirement
    was = (have.subject or {}) if have is not None else {}
    facts = [m.subject[FACTS] for m in members]
    model = facts[0].get("model") or ""
    limit = MODEL_LIMIT.format(model=model.capitalize()) if model else ANY_LIMIT
    who = _names(members)
    switch = next((f["switch"] for f in facts if f.get("switch")), None)
    ends = max((f["until"] for f in facts if f.get("until")), default=None)
    when = reset_from_epoch(ends) if ends else ""
    waiting = bool(was.get(WAITING))
    buttons = _buttons(members, switch["id"] if switch else None, when, waiting)
    offered = bool(switch) and any(a.id == switch["id"] for a in buttons)
    advice = (OK_WAITING if waiting
              else SWITCH.format(model=switch["model"]) + ("" if offered else " " + SEAT_MODEL_SWITCH) if switch
              else WAIT_EVERY if not model and any(f.get("every") for f in facts) else WAIT)
    return HumanRequirement(
        kind="core-blocked", runtime=members[0].runtime, guard=guard,
        title=TITLE_ONE.format(who=who, limit=limit) if len(members) == 1 else TITLE_MANY.format(n=len(members), limit=limit),
        message="\n\n".join([advice, UNTIL.format(who=who, when=when) if when else NO_TIME.format(who=who),
                             *([_sooner(members[0])] if len(members) == 1 else []),
                             *_result(members, was.get(RESULT))]),
        actions=buttons, device={"id": guard, "name": "worker pool"},
        subject={"source": SOURCE, "remind": False, "recovery": True})


def sync(manager, joining=None) -> List[str]:
    """`sync_cards` for the usage-limit cards."""
    return sync_cards(manager, SOURCE, is_member, _guard, _card, joining)


def sync_cards(manager, source: str, member: Callable, guard_of: Callable, card_of: Callable, joining=None) -> List[str]:
    """Make the shared cards of `source` say what the open worker records say (`member`, grouped by
    `guard_of`, worded by `card_of`); returns the ids it raised, edited or closed. Safe to repeat:
    nothing is written when nothing changed."""
    from hitl.schema import STATUS_CANCELLED, STATUS_PENDING
    done = []
    with manager.store.locked():
        active = manager.active()
        cards = {r.guard: r for r in active if (r.subject or {}).get("source") == source}
        causes: Dict[str, List] = {}
        for m in sorted([r for r in active if member(r)] + ([joining] if joining is not None else []),
                        key=lambda r: r.created_at):
            causes.setdefault(guard_of(m), []).append(m)
        for guard, members in causes.items():
            have = cards.pop(guard, None)
            want = card_of(guard, members, have)
            if have is None:
                done.append(manager.create(want).id)
            elif have.status == STATUS_PENDING and _shown(have) != _shown(want):
                have.title, have.message, have.actions, have.device = _shown(want)
                have.revision += 1
                have.updated_at = time.time()
                manager.store.save(have)
                done.append(have.id)
        for card in cards.values():
            # Its last worker may be gone, not working again: then nothing may say that the work went on.
            last = max((r for r in manager.store.all() if member(r) and guard_of(r) == card.guard),
                       key=lambda r: r.updated_at, default=None)
            (manager.cancel if last is not None and last.status == STATUS_CANCELLED else manager.resolve)(card.id)
            done.append(card.id)
    return done


def _shown(card) -> tuple:
    return card.title, card.message, card.actions, card.device


def step(manager, workspace: Path, now: Optional[float] = None) -> None:
    """One tick of any session's monitor, before it runs its own taps: give a tap on a shared card to its
    workers, and once they have answered say on the card how it went. One monitor at a time does it."""
    if not any((r.subject or {}).get("source") == SOURCE for r in manager.active()):
        return
    from hitl.schema import STATUS_IN_PROGRESS
    at = time.time() if now is None else now
    with manager.store.locked():
        active = manager.active()
        for card in [r for r in active if (r.subject or {}).get("source") == SOURCE and r.status == STATUS_IN_PROGRESS]:
            members = [m for m in active if is_member(m) and _guard(m) == card.guard]
            if card.chosen_action == WAIT_ID:
                manager.reopen(card.id, _keep({WAITING: True}))
            elif HANDED in card.subject:
                _answered(manager, workspace, card, members, at)
            else:
                hand_out(manager, workspace, card, members, at)
    sync(manager)


def _keep(facts: Dict):
    """A `reopen` patch: the shared card's last tap replaced by what `facts` says of it."""
    def patch(card) -> None:
        card.subject = {**{k: v for k, v in card.subject.items() if k not in (HANDED, RESULT, WAITING)}, **facts}
    return patch


def hand_out(manager, workspace: Path, card, members: List, now: float) -> None:
    """The tap `card` accepted, given to each waiting worker's record as a tap of its own."""
    import json

    import recovery_actions
    from hitl import recovery
    from hitl.schema import STATUS_PENDING, ActionReply
    aid, tap = str(card.chosen_action), {}
    path = recovery.actions_dir(workspace) / f"{card.id}.json"
    keyed = any(aid in ((m.subject or {}).get("option_for_action") or {}) for m in members)
    if recovery.is_recovery(aid) and not keyed:
        try:
            tap = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            if now - float(card.updated_at) >= recovery_actions.ORPHAN_CLICK_S:
                manager.reopen(card.id, _keep({RESULT: {"not_taken": True}}))
            return      # the reply handler writes it just after it takes the tap
    handed = {}
    for m in members:
        if m.status != STATUS_PENDING or not any(a.id == aid for a in m.actions):
            continue
        reply = ActionReply(hitl_id=m.id, expected_revision=m.revision, action_id=aid, guard=m.guard,
                            room=m.room, event_id=card.accepted_event)
        manager.apply_action(reply)
        handed[m.id] = reply.expected_revision
        if tap:
            recovery.write_action(workspace, reply, str(tap.get("sender") or ""), str(tap.get("room") or ""),
                                  now=tap.get("at"), tapped_at=tap.get("tapped_at"))
    card.subject = {**card.subject, HANDED: handed}
    manager.store.save(card)
    if tap:
        path.unlink(missing_ok=True)


def _answered(manager, workspace: Path, card, members: List, now: float) -> None:
    """Once no worker still runs the tap: the card asks again, saying who went on and who did not."""
    import recovery_actions
    from hitl import recovery
    from hitl.schema import STATUS_IN_PROGRESS
    handed, aid = card.subject[HANDED], str(card.chosen_action)
    left = {m.id: m for m in members if m.id in handed}
    if any(m.status == STATUS_IN_PROGRESS for m in left.values()) and now - float(card.updated_at) < HANDED_S:
        return
    if not handed:
        manager.reopen(card.id, _keep({RESULT: {"not_taken": True}}))
        return
    failed = {}
    for rid in left if recovery.is_recovery(aid) else ():      # a menu's own wait leaves the limit standing
        got = recovery_actions._receipt_of(workspace, left[rid], aid, handed[rid]) or {}
        if got.get("outcome") != "done" or aid != recovery.REFRESH_OPTIONS:
            failed[rid] = str(got.get("reason") or "")
    switched = sum(1 for rid in handed if rid not in left and aid.startswith(recovery.SWITCH_MODEL + ":")
                   and (recovery.read_receipt(workspace, rid) or {}).get("outcome") == "done")
    manager.reopen(card.id, _keep({RESULT: {"switched": switched, "failed": failed}}))
