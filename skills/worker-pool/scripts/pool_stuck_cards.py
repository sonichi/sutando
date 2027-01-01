#!/usr/bin/env python3
"""The owner's card for what supervision has given up on by itself.

`pool_supervision` ends two ladders with `escalate`: a session that ended and was not brought back by
the one automatic restart, and a live session whose task watcher is lost and was not re-armed. A third
is a usage limit after its last automatic try. `escalate` is one tick's word; these cards are read off
the saved ladder on every sweep instead, so one that could not be written is written by the next sweep.

One card per worker and cause (the hitl guard), and only while it owes work: a worker nobody waits for
blocks nothing. It closes by itself once the worker runs again; a probe that got no answer closes nothing. "Restart this worker" is the same resume the ladder runs, in the sweep after the press.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent


def _sibling(name):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, _HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


wc = _sibling("pool_wedge_cards")
sup, ps = wc.sup, wc.ps

# What a card says it is about; HOLD: this tick says nothing either way, so an open card stands.
ENDED, WATCHER, LIMIT, HOLD = ps.CARD_ENDED, ps.CARD_WATCHER, "limit", "hold"
CARDS = ps.ESCALATION_CARDS
SESSION_OVER = "Its session ended."

# -- what the owner reads (the recommendation first, as on the other worker cards) --
ENDED_TITLE = "{who} has stopped"
ENDED_ADVICE = "I recommend restarting {who}. It keeps {kept}."
ENDED_AGAIN = "I recommend asking me why {who} does not start. You can also try the restart once more."
ENDED_WHY = "Its session ended, and the automatic restart did not bring it back. Tasks are waiting for it."
ENDED_WHY_AGAIN = "Its session ended, and the restart you asked for did not bring it back. Tasks are waiting for it."
ENDED_WHEN = "After your tap it starts within five minutes."
WATCHER_TITLE = "{who} does not pick up new tasks"
WATCHER_ADVICE = {"claude": "I recommend opening {who}'s terminal and sending it /startup --worker."}
WATCHER_ELSE = "I recommend opening {who}'s terminal and looking at what it shows."
WATCHER_WHY = "It is running, but new tasks no longer reach it, and some are waiting. The automatic fix did not work."
RESTART_LABEL = "Restart {who}"


def causes(state, observations: dict) -> dict:
    """{worker id: ENDED, WATCHER, LIMIT, HOLD, or None when it is fine} from the saved ladder and one tick."""
    out = {}
    for w, o in observations.items():
        ev = state.workers.get(w, ps.WorkerEvidence())
        alive, owes = o.get("session_alive"), o.get("work_outstanding")
        if o.get("paused"):
            out[w] = None
        elif alive is not True:
            # Gone but not given up on: the ladder's automatic restart comes first.
            out[w] = (HOLD if alive is None or not ev.escalated or owes is None else ENDED if owes else None)
        elif ev.limit_exhausted and o.get("pane") == ps.PANE_LIMIT and owes is True:
            out[w] = LIMIT
        elif ev.watcher_escalated:
            out[w] = WATCHER if owes is True else HOLD if owes is None else None
        else:
            out[w] = None
    return out


def _request(workspace, worker_id, cause, failed: bool):
    import worker_prompt_advice
    import worker_sign_in_card
    from hitl.cards import choice_request
    from hitl.schema import Action
    row = sup.supervised_workers(workspace).get(worker_id) or {}
    who, runtime = sup.pr.display_label(row, worker_id), row.get("runtime") or "claude"
    session = sup.wi.tmux_session_name(worker_id)
    if cause == ENDED:
        kept = "its conversation and its waiting tasks" if runtime == "claude" else "its waiting tasks"
        title, kind = ENDED_TITLE, "confirmation"
        advice = ENDED_AGAIN if failed else ENDED_ADVICE.replace("{kept}", kept)
        rest = [ENDED_WHY_AGAIN if failed else ENDED_WHY, ENDED_WHEN]
        actions = [Action(id=wc.RESTART_ACTION, kind="confirmation", label=RESTART_LABEL.format(who=who))]
    else:
        title, kind = WATCHER_TITLE, "core-blocked"
        advice, rest = WATCHER_ADVICE.get(runtime, WATCHER_ELSE), [WATCHER_WHY]
        actions = [Action(id="open_terminal", kind="open_terminal", label=worker_sign_in_card.OPEN.format(first=who))]
    socket = sup.run_socket(workspace, worker_id)
    return choice_request(
        "\n\n".join([worker_prompt_advice.first(advice, who), *rest]), actions, f"{wc.SOURCE}:{session}:{cause}",
        {"source": wc.SOURCE, "worker_id": worker_id, "session": session, "wedge": cause},
        runtime=runtime, title=title.format(who=who), kind=kind, turn_on_action=False,
        device={"id": session, "name": who, **({"socket": str(socket)} if socket else {})})


def _close_cards_of_ended_session(manager, worker_id) -> None:
    """A question the ended session asked can't be answered any more: its card would be a second one."""
    session = sup.wi.tmux_session_name(worker_id)
    for r in manager.active():
        subj = r.subject or {}
        if (subj.get("session") == session and subj.get("source") in (wc.SOURCE, wc.SEAT_SOURCE)
                and subj.get("wedge") != ENDED and r.status == "pending"):
            manager.cancel(r.id, note=SESSION_OVER)
    _sync_shared(manager)


def _sync_shared(manager) -> None:
    """A limit or a sign-out is shown on a card several workers share: it reads again what is left."""
    import worker_limit_card
    import worker_sign_in_card
    worker_sign_in_card.sync(manager)
    worker_limit_card.sync(manager)


def _raise(workspace, manager, worker_id, cause, failed=False) -> dict:
    if cause == ENDED:
        _close_cards_of_ended_session(manager, worker_id)
    made = manager.create(_request(workspace, worker_id, cause, failed))
    return {"outcome": "carded", "hitl_id": made.id, "cause": cause}


def _drive(workspace, manager, req, worker_id, recover) -> dict:
    """The pressed restart. An answer that names no end (tmux silent, the pool suspended) is asked again."""
    got = recover(worker_id)
    outcome = got.get("outcome")
    if outcome in ("recovered", "already-running"):
        manager.resolve(req.id)
    elif outcome in ("failed", "no-recorded-session"):
        manager.expire(req.id)
        got = {**got, "card": _raise(workspace, manager, worker_id, ENDED, failed=True)}
    return got


def run(workspace, observations: dict, *, recover, runner=None, manager=None) -> dict:
    """One sweep: raise what is owed, run pressed restarts, close what is over. `recover(worker_id)`
    is the ladder's own restart. Each worker is on its own: one that fails is reported, not raised."""
    found = causes(sup.load_state(workspace), observations)
    manager = manager or wc.manager_for(workspace)
    roster = sup.pr.load_roster(workspace)
    known = sup.supervised_workers(workspace) if roster else None    # None: unread, so nobody is "gone"
    raised, driven, closed, errors = {}, {}, [], {}
    for r in manager.active():
        subj = r.subject or {}
        w = subj.get("worker_id")
        if subj.get("source") != wc.SOURCE or subj.get("wedge") not in CARDS:
            continue
        gone = known is not None and w not in known
        now = None if gone else found.get(w, HOLD)
        try:
            if (r.chosen_action == wc.RESTART_ACTION and not gone and not observations.get(w, {}).get("paused")
                    and observations.get(w, {}).get("session_alive") is False):
                driven[w] = _drive(workspace, manager, r, w, recover)
                found[w] = HOLD                     # its card is settled for this sweep
            elif now not in (HOLD, subj["wedge"]):
                # Resolved says that the work went on: only for a worker that runs again.
                runs = observations.get(w, {}).get("session_alive") is True and not gone
                (manager.resolve if runs else manager.cancel)(r.id)
                closed.append(r.id)
        except Exception as e:  # noqa: BLE001 - one card of the sweep: the next sweep comes back to it
            errors[w] = f"{type(e).__name__}: {e}"
    for w, cause in found.items():
        try:
            if cause == LIMIT:
                raised[w] = wc.raise_card(workspace, w, ps.CARD_HUMAN, manager=manager,
                                          **({"runner": runner} if runner else {}))
            elif cause in CARDS:
                raised[w] = _raise(workspace, manager, w, cause)
        except Exception as e:  # noqa: BLE001 - as above
            errors[w] = f"{type(e).__name__}: {e}"
    return {"raised": raised, "restarts": driven, "closed": closed, **({"errors": errors} if errors else {})}
