"""Owner decision cards: one builder for a choice request and one store handle per workspace.

Every producer of a button card for the owner (report-feedback, the worker pool, pending
questions) builds its HumanRequirement here, so the action list, the turn-on-click default
and the store location are one policy; the projector and the reply handler do the rest.
"""

from __future__ import annotations

import math
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

from .manager import HitlManager, HitlStore, default_store
from .schema import STATUS_CANCELLED, STATUS_PENDING, Action, HumanRequirement

CHOICE_KIND = "choice"
ACTION_KIND = "confirmation"


def manager_for(workspace: Optional[Path] = None) -> HitlManager:
    """The workspace's HITL store: the bridge projects what is created here and applies the clicks."""
    return HitlManager(HitlStore(default_store(Path(workspace) if workspace is not None else None)))


def new_id() -> str:
    """A requirement id allocated before the card is stored, so a record can name it first."""
    return f"hitl_{uuid.uuid4().hex[:12]}"


def as_action(a: Any) -> Action:
    """An Action from an Action, an {id, label[, kind]} mapping or an (id, label[, kind]) pair."""
    if isinstance(a, Action):
        return a
    if isinstance(a, dict):
        return Action(id=str(a["id"]), kind=str(a.get("kind") or ACTION_KIND), label=str(a["label"]))
    a = tuple(a)
    return Action(id=str(a[0]), kind=str(a[2]) if len(a) > 2 else ACTION_KIND, label=str(a[1]))


def choice_request(question: str, actions: Iterable[Any], guard: str, subject: Dict[str, Any], *,
                   runtime: str, title: str = "", device: Optional[Dict[str, str]] = None,
                   kind: str = CHOICE_KIND, turn_on_action: bool = True,
                   req_id: Optional[str] = None, room: str = "",
                   expires_at: Optional[float] = None) -> HumanRequirement:
    """One button per action. `guard` keys the card to the producer's own record, so the
    store dedupes a repeat; with `turn_on_action` the applied click reaches the core as a task.
    `room` is the owner-only room the card is posted in and answered from; empty, the owner's DM.
    `expires_at` (epoch seconds, kept as a whole second, rounded up) is when a card nobody answered expires."""
    acts = [as_action(a) for a in actions]
    if not acts:
        raise ValueError("a choice card needs at least one action")
    if len({a.id for a in acts}) != len(acts):
        raise ValueError("action ids must be unique on one card")
    req = HumanRequirement(kind=kind, runtime=runtime, message=question, title=title, guard=guard,
                           device=device, actions=acts, subject=dict(subject or {}),
                           turn_on_action=turn_on_action, room=room,
                           expires_at=None if expires_at is None else float(math.ceil(expires_at)))
    if req_id is not None:
        req.id = req_id
    return req


def create_choice(question: str, actions: Iterable[Any], guard: str, subject: Dict[str, Any], *,
                  runtime: str, title: str = "", device: Optional[Dict[str, str]] = None,
                  kind: str = CHOICE_KIND, turn_on_action: bool = True,
                  manager: Optional[HitlManager] = None,
                  workspace: Optional[Path] = None,
                  expires_at: Optional[float] = None) -> HumanRequirement:
    """Build and store the card; returns the stored requirement (an existing one on a repeat)."""
    req = choice_request(question, actions, guard, subject, runtime=runtime, title=title,
                         device=device, kind=kind, turn_on_action=turn_on_action, expires_at=expires_at)
    return (manager or manager_for(workspace)).create(req)


def archive_unposted(manager: HitlManager, req_id: str, now: float) -> None:
    """Archive a settled card no lane is left to post: its last state is recorded as current first."""
    done = manager.store.load(req_id)
    if done is not None and done.terminal:
        manager.record_projection(done.id, done.revision, None)
        manager.archive_if_settled(done.id, now)


def withdraw_worker_cards(worker: str, workspace: Optional[Path] = None, now: Optional[float] = None,
                          manager: Optional[HitlManager] = None) -> list:
    """Cancel every open card `worker`'s own agent asked (`subject.by_worker`), for a worker being retired:
    its lane posts nothing more, so no lane could update or answer them. Each is recorded as current
    without a post and archived. One the owner already answered is kept: its answer goes to the core.
    Returns the withdrawn cards' titles and messages, for the owner's notice."""
    import time  # noqa: PLC0415
    manager = manager or manager_for(workspace)
    now = time.time() if now is None else now
    withdrawn = []
    for req in manager.store.all():
        if req.terminal or (req.subject or {}).get("by_worker") != worker:
            continue
        with manager.store.locked():  # a click takes this lock too, so none lands before the cancel
            live = manager.store.load(req.id)
            if live is None or live.status != STATUS_PENDING:
                continue
            manager.cancel(req.id)
        done = manager.store.load(req.id)
        if done is None or done.status != STATUS_CANCELLED:
            continue  # answered or settled meanwhile: not withdrawn
        archive_unposted(manager, done.id, now)
        withdrawn.append(req.message.splitlines()[0] if req.message else req.title)
    return withdrawn
