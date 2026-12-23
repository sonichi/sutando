"""One broker verification bound to a single HTTPS poll and its one lease."""
from __future__ import annotations

import re
import secrets
import time

from . import gateway_instance, local_task_protocol


HEADER = "X-Sparrow-Intake-Nonce"
FIELD = "intake_owner_v1"
_FIELDS = {"nonce", "task_id", "lease_id", "agent_mxid", "owner_mxid", "issued_at_ms"}


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


class _Bound(dict):
    """Keep the verification outside JSON keys and discard it on ordinary dict copies."""

    def __init__(self, value: dict, proof: Challenge):
        super().__init__(value)
        self.proof = proof


def _take(value) -> Challenge | None:
    return vars(value).pop("proof", None) if isinstance(value, _Bound) else None


def tasks(reply, served: list) -> list:
    """Transfer once, after normal task list validation."""
    proof = _take(reply)
    if proof and len(served) == 1 and isinstance(served[0], dict):
        return [_Bound(served[0], proof)]
    return served


def take_task(task: dict) -> Challenge | None:
    """Detach before intake can defer, copy or stage the task."""
    proof = _take(task)
    generation = task.get("execution_generation", 1)
    if (proof and proof.task_id == task.get("id") and proof.lease_id == task.get("lease_id")
            and task.get("ack_first", False) is False and "wake" not in task
            and type(generation) is int and generation == 1):
        return proof
    return None


class Challenge:
    def __init__(self, request, credential: tuple[int, str]):
        self.credential = credential
        self.url = request.full_url
        self.nonce = secrets.token_hex(16)
        self.started = _now_ms()
        request.add_unredirected_header(HEADER, self.nonce)

    def bind(self, response, reply):
        """Only this request's direct response can supply the optional top-level field."""
        if not isinstance(reply, dict):
            return reply
        data = reply.pop(FIELD, None)
        served = reply.get("tasks")
        if (getattr(response, "status", None) != 200 or getattr(response, "url", None) != self.url
                or reply.keys() != {"tasks"} or not isinstance(data, dict)
                or data.keys() != _FIELDS or data["nonce"] != self.nonce
                or not isinstance(served, list) or len(served) != 1 or not isinstance(served[0], dict)):
            return reply
        task = served[0]
        tid, lease, issued = data["task_id"], data["lease_id"], data["issued_at_ms"]
        if (not local_task_protocol.valid_broker_id(tid) or tid != task.get("id")
                or not isinstance(lease, str) or not re.fullmatch(r"lease-[0-9a-f]{12}", lease)
                or lease != task.get("lease_id") or type(issued) is not int or not self.started <= issued <= _now_ms()):
            return reply
        self.task_id, self.lease_id = tid, lease
        self.agent, self.owner = data["agent_mxid"], data["owner_mxid"]
        self.issued, self.received = issued, time.monotonic()
        return _Bound(reply, self)

    def consume(self, identity: str, credential: tuple[int, str], timeout: float) -> str:
        owner, self.owner = self.owner, ""
        if (credential != self.credential or identity != self.agent
                or not identity or not gateway_instance.MATRIX_USER_RE.fullmatch(identity)
                or not 0 <= _now_ms() - self.issued <= timeout * 1000
                or not 0 <= time.monotonic() - self.received <= timeout):
            return ""
        return gateway_instance.owner_mxid(owner, identity)
