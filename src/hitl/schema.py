"""HITL v1 domain model + wire contract (space.ag2.hitl).

Layering: RuntimeEvent -> HumanRequirement (this module, domain model)
-> space.ag2.hitl (wire contract, `to_wire()`) -> RequirementCard (UI).
State here is authority; every Matrix event is a projection of one revision.
"""

from __future__ import annotations

import math
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from . import held
from .host import device_host

WIRE_FIELD = "space.ag2.hitl"
# Follow-up notice tag: which cards a reminder or recovery message is about.
NOTICE_FIELD = "space.ag2.hitl_notice"
# The subject fields a card may show. The rest of `subject` is the producer's own bookkeeping
# (claims, tokens, leases, session keys) and never leaves the host.
WIRE_SUBJECT_FIELDS = ("tool", "input", "options", "choices")
# A recovery card also shows its tap's receipt outcome (hitl.recovery), so a client knows the answer.
WIRE_RECEIPT_OUTCOMES = ("done", "refused", "stale", "failed")
# subject key: the line a card closed by an agent's word shows as its result ("Answered in chat: Approve").
CLOSED_NOTE = "closed_note"


# Canonical JSON's integer range; a number outside it is refused like a float.
WIRE_INT_MAX = 2 ** 53 - 1


def wire_safe(value: Any) -> Any:
    """`value` with only canonical-JSON numbers at any depth: an integral float within
    +-WIRE_INT_MAX becomes an int, any other float or out-of-range int its repr string."""
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        if value.is_integer() and -WIRE_INT_MAX <= value <= WIRE_INT_MAX:
            return int(value)
        return repr(value)
    if isinstance(value, int):
        return value if -WIRE_INT_MAX <= value <= WIRE_INT_MAX else repr(value)
    if isinstance(value, dict):
        return {k: wire_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [wire_safe(v) for v in value]
    return value

KINDS = frozenset(
    {"auth", "permission", "choice", "confirmation", "billing", "external_action",
     "core-blocked", "unknown"}
)

CATEGORY_BLOCKED = "blocked"
CATEGORY_DECISION = "decision"
# Mirrors ag2-space/cinny-webclient src/app/components/message/hitlCategory.ts
# (#847). An unlisted kind is BLOCKED: under-stating a block strands the user.
_KIND_CATEGORY = {
    "auth": CATEGORY_BLOCKED,
    "permission": CATEGORY_BLOCKED,
    "billing": CATEGORY_BLOCKED,
    "external_action": CATEGORY_BLOCKED,
    "choice": CATEGORY_DECISION,
    "confirmation": CATEGORY_DECISION,
}


def category_of(kind: "str | None") -> str:
    """Which of the two presentations this kind gets."""
    return _KIND_CATEGORY.get(kind or "", CATEGORY_BLOCKED)

STATUS_PENDING = "pending"
STATUS_IN_PROGRESS = "in_progress"
STATUS_RESOLVED = "resolved"
STATUS_CANCELLED = "cancelled"
STATUS_EXPIRED = "expired"
TERMINAL_STATUSES = frozenset({STATUS_RESOLVED, STATUS_CANCELLED, STATUS_EXPIRED})
# pending may resolve directly (a readiness probe can clear a requirement the
# user fixed out-of-band, with no action click ever arriving).
LEGAL_TRANSITIONS = {
    STATUS_PENDING: frozenset({STATUS_IN_PROGRESS, *TERMINAL_STATUSES}),
    STATUS_IN_PROGRESS: frozenset(TERMINAL_STATUSES),
}


@dataclass
class Action:
    id: str
    kind: str
    label: str

    def to_wire(self) -> Dict[str, str]:
        return {"id": self.id, "kind": self.kind, "label": self.label}


@dataclass
class HumanRequirement:
    kind: str
    runtime: str
    message: str
    id: str = field(default_factory=lambda: f"hitl_{uuid.uuid4().hex[:12]}")
    status: str = STATUS_PENDING
    revision: int = 1
    # Opaque driver token for the live runtime interaction beneath the
    # requirement (TUI screen hash, ACP request id). Never interpreted here.
    guard: str = ""
    device: Optional[Dict[str, str]] = None
    title: str = ""
    actions: List[Action] = field(default_factory=list)
    # Task ids blocked on this requirement; resumed when it resolves.
    blocked_task_ids: List[str] = field(default_factory=list)
    # The action id a human chose (set on apply_action) — what a blocking
    # hook driver reads to turn a card click into its permissionDecision.
    chosen_action: Optional[str] = None
    # What is being asked, structurally (e.g. {"tool": "Bash", "input": "..."}):
    # the policy reads this; the message stays the human rendering.
    subject: Dict[str, Any] = field(default_factory=dict)
    # "policy" when the Manager auto-answered it: never projected as a card.
    decided_by: Optional[str] = None
    # A payload beyond the chosen action (free text, multi-select labels): set by
    # apply_action from ActionReply.answer; None for pure button clicks.
    answer: Optional[Any] = None
    # Epoch seconds after which a requirement nobody answered is expired (`overdue`).
    expires_at: Optional[float] = None
    # The applied click also reaches the core as a task, so an executor that runs
    # at the end of an agent turn (a Stop hook) runs now, not after an unrelated turn.
    turn_on_action: bool = False
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    # The room the card is for; when set, a reply from any other room is stale.
    room: str = ""
    # The revision the accepted tap answered: with `chosen_action`, which tap the card is on.
    accepted_revision: Optional[int] = None
    # The event id of that tap; "" on a card accepted before this was kept, or by a caller that has none.
    accepted_event: str = ""
    # The older request this one takes the place of, and on that one, the request that took its place.
    replaces: str = ""
    replaced_by: str = ""

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            self.kind = "unknown"

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES

    def overdue(self, now: float) -> bool:
        """Still unanswered at or past its `expires_at`. An accepted click is never overdue."""
        return self.status == STATUS_PENDING and self.expires_at is not None and now >= self.expires_at

    def transition(self, new_status: str, guard: Optional[str] = None) -> None:
        """Move to new_status, bumping revision. Raises on an illegal move."""
        allowed = LEGAL_TRANSITIONS.get(self.status, frozenset())
        if new_status not in allowed:
            raise StaleRequirementError(
                f"illegal transition {self.status} -> {new_status} for {self.id}"
            )
        self.status = new_status
        if guard is not None:
            self.guard = guard
        self.revision += 1
        self.updated_at = time.time()

    def refresh_guard(self, guard: str) -> None:
        """The underlying runtime interaction changed (e.g. TUI repaint):
        new guard, new revision, same status. Old cards go stale."""
        if self.terminal:
            raise StaleRequirementError(f"{self.id} is terminal ({self.status})")
        self.guard = guard
        self.revision += 1
        self.updated_at = time.time()

    def reopen(self) -> None:
        """The same card asks again: pending, its choice cleared, as a new revision, so a tap
        on any earlier revision is stale."""
        if self.terminal:
            raise StaleRequirementError(f"{self.id} is terminal ({self.status})")
        self.status = STATUS_PENDING
        self.chosen_action = None
        self.accepted_revision = None
        self.accepted_event = ""
        self.answer = None
        self.revision += 1
        self.updated_at = time.time()

    def shown_message(self) -> str:
        """The message a reader sees, with where a held-back tap stands (hitl.held)."""
        return held.shown(self)

    def closed_note(self) -> str:
        """The note a closed card carries, else ""."""
        note = (self.subject or {}).get(CLOSED_NOTE)
        return " ".join(note.split()) if self.terminal and isinstance(note, str) else ""

    def wire_device(self) -> Optional[Dict[str, str]]:
        """The device as a reader sees it: the producer's dict plus `host` (this
        machine's label) when the producer left it out. Every card, one place.
        Assumes the store is per-host: `state/` is not carried by default, so the
        serializing machine is the terminal's. A `vault.sync.include` covering
        `state/` would break that; a producer that knows a remote host must set
        `host` itself."""
        if not self.device:
            return None
        device = dict(self.device)
        if not device.get("host"):
            host = device_host()
            if host:
                device["host"] = host
        return device

    def wire_outcome(self) -> Optional[Dict[str, str]]:
        """What came of the human's answer, for the card's result line (the client reads `running`,
        `done`, `failed` and neutral `closed`): `running` once an answer was taken and is being applied;
        `done` once the driver that sent it saw the runtime carry on (`subject.driven_settled`);
        `failed` when a driver gave it up, with the driver's own words (`subject.driver_note`, never
        `answer`, which holds what the human submitted); `closed` when a driver sent the answer
        (`subject.driven_at`) and the card closed with no such evidence, which is never read as success.
        None for a card nobody answered, and for a closed card no driver handled: its status says it.
        A card whose Yes was held back (hitl.held) says that it closed without one."""
        unpressed = held.closed(self)
        if unpressed:
            return dict(state="closed", text=unpressed)
        said = self.closed_note()
        if said:
            return dict(state="closed", text=held.fit(said))
        if not self.chosen_action or self.decided_by == "policy":
            return None
        subject = self.subject or {}
        if self.status == STATUS_IN_PROGRESS:
            return dict(state="running")
        note = subject.get("driver_note")
        if self.status == STATUS_EXPIRED and isinstance(note, str) and note.strip():
            return dict(state="failed", text=" ".join(note.split())[:200])
        if self.status == STATUS_RESOLVED and subject.get("driven_settled"):
            return dict(state="done")
        if self.terminal and subject.get("driven_at"):
            return dict(state="closed")
        return None

    def to_wire(self) -> Dict[str, Any]:
        wire: Dict[str, Any] = {
            "id": self.id,
            "kind": self.kind,
            "runtime": self.runtime,
            "status": self.status,
            "revision": self.revision,
            "guard": self.guard,
            "message": self.shown_message(),
        }
        if self.title:
            wire["title"] = self.title
        device = self.wire_device()
        if device:
            wire["device"] = device
        if self.actions:
            wire["actions"] = [a.to_wire() for a in self.actions]
        subject = {k: self.subject[k] for k in WIRE_SUBJECT_FIELDS if k in (self.subject or {})}
        receipt = (self.subject or {}).get("receipt")
        if isinstance(receipt, dict) and receipt.get("outcome") in WIRE_RECEIPT_OUTCOMES:
            # A recovery tap's answer: its outcome and time only, the rest of the receipt stays on the host.
            at = receipt.get("at")
            subject["receipt"] = {"outcome": receipt["outcome"],
                                  **({"at": at} if isinstance(at, int) and not isinstance(at, bool)
                                     and 0 <= at <= WIRE_INT_MAX else {})}
        if (self.subject or {}).get("superseded") is True:
            subject["superseded"] = True  # closed for a fresh card: a done receipt here is not success
        effects = held.effects(self)
        if effects:
            subject["effects"] = effects
        if subject:
            wire["subject"] = subject
        outcome = self.wire_outcome()
        if outcome:
            wire["outcome"] = outcome
        if self.expires_at is not None:
            # A whole second, rounded up: never earlier than the producer named.
            whole = isinstance(self.expires_at, float) and abs(self.expires_at) <= WIRE_INT_MAX
            wire["expires_at"] = math.ceil(self.expires_at) if whole else self.expires_at
        if self.turn_on_action:
            wire["turn_on_action"] = True
        if self.replaces:
            wire["replaces"] = self.replaces
        if self.replaced_by:
            wire["replaced_by"] = self.replaced_by
        # `answer` is inbound-only (what the human typed back); a card never
        # renders it, so it is persisted but deliberately not on the wire.
        return wire_safe(wire)


class StaleRequirementError(Exception):
    """The action or transition refers to a version of the requirement (or of
    the runtime interaction beneath it) that no longer exists."""


@dataclass
class ActionReply:
    """Wire shape of a user action: {hitl_id, expected_revision, action_id, guard}."""

    hitl_id: str
    expected_revision: int
    action_id: str
    guard: str
    # Optional payload for actions that carry more than a click: free text, a
    # list of selected labels. Stored on the requirement as `answer`.
    answer: Optional[Any] = None
    # Where the reply came from and who sent it, as the transport attests them.
    room: str = ""
    sender: str = ""
    # The tap's own event id, from the transport, never from the payload.
    event_id: str = ""

    @classmethod
    def from_wire(cls, payload: Dict[str, Any]) -> "ActionReply":
        try:
            return cls(
                hitl_id=str(payload["hitl_id"]),
                expected_revision=int(payload["expected_revision"]),
                action_id=str(payload["action_id"]),
                guard=str(payload.get("guard", "")),
                answer=payload.get("answer"),
                room=str(payload.get("room") or ""),
                sender=str(payload.get("sender") or ""),
            )
        except (KeyError, TypeError, ValueError) as e:
            raise MalformedActionError(f"bad action payload: {e}") from e


class MalformedActionError(Exception):
    pass


def validate_action(req: HumanRequirement, reply: ActionReply) -> Action:
    """The three-layer stale gate. Returns the matched Action or raises.

    expected_revision guards the HITL object the user saw; guard guards the
    live runtime interaction beneath it; room, when the requirement names one,
    guards where the click may come from. Any mismatch -> STALE: the driver
    must never deliver a keystroke/response for an interaction that moved.
    """
    if reply.hitl_id != req.id:
        raise MalformedActionError(f"action for {reply.hitl_id}, requirement is {req.id}")
    if req.terminal:
        raise StaleRequirementError(f"{req.id} already {req.status}")
    if reply.expected_revision != req.revision:
        raise StaleRequirementError(
            f"{req.id}: action against revision {reply.expected_revision}, now {req.revision}"
        )
    if reply.guard != req.guard:
        raise StaleRequirementError(f"{req.id}: guard mismatch (interaction changed)")
    if req.room and reply.room != req.room:
        raise StaleRequirementError(f"{req.id}: reply from another room")
    for action in req.actions:
        if action.id == reply.action_id:
            return action
    raise MalformedActionError(f"{req.id}: unknown action id {reply.action_id!r}")
