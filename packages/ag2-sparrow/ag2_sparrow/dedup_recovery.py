#!/usr/bin/env python3
"""Recovery for a `[deduped: <holder>]` result whose holder never answered.

`result_markers.dedup_decision` decides; this binds that decision to a
workspace and performs the filesystem half, so every adapter keeps only its
own routing and notification.

Returns a `(action, payload)` plan rather than acting on the channel itself:
adapters differ in whether sending is sync or async, and keeping that at the
edge makes the policy testable without a live bridge.
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import sys
import time
import uuid
from pathlib import Path

# This file is bundled verbatim into ag2_sparrow, where its siblings are
# package submodules; in src/ they are flat modules. Support both.
try:  # pragma: no cover - exercised by whichever context imports it
    from .local_task_protocol import (
        find_archived_task, find_result, instance_local_id, valid_archive_lookup_id)
    from .result_markers import (
        asker_and_place,
        asker_is_agent,
        build_requeued_task,
        dedup_cross_channel_target,
        dedup_cross_sender_target,
        dedup_decision,
        dedup_requeue_count,
        dedup_same_relay_asker,
        task_channel_id,
        task_source,
        task_user_id,
        parse_markers,
        without_request,
    )
    from .task_archive import find_task_file
except ImportError:  # pragma: no cover - flat src/ import path
    from local_task_protocol import (
        find_archived_task, find_result, instance_local_id, valid_archive_lookup_id)
    from result_markers import (
        asker_and_place,
        asker_is_agent,
        build_requeued_task,
        dedup_cross_channel_target,
        dedup_cross_sender_target,
        dedup_decision,
        dedup_requeue_count,
        dedup_same_relay_asker,
        task_channel_id,
        task_source,
        task_user_id,
        parse_markers,
        without_request,
    )
    from task_archive import find_task_file

__all__ = [
    "plan_dedup_recovery",
    "resolve_holder_id",
    "classify_holder_delivery",
    "report_disposition",
    "shown_holder",
    "report_record",
    "asked_by_agent",
    "may_ask_again",
    "task_text",
    "NO_ANSWER_FOUND",
    "SOMEBODY_ELSES",
    "ANOTHER_CHATS",
    "NOT_CONFIRMED",
]

# What the asker reads: no id, tier or marker. `report_record` is the log line that has them.
_AGAIN = "Please send it to me again."
NO_ANSWER_FOUND = ("I haven't answered your message. I put it together with another one, and I can't find an answer "
                   f"there. {_AGAIN}")
SOMEBODY_ELSES = ("I haven't answered your message. I put it together with one from somebody else, so any answer went "
                  f"to them. {_AGAIN}")
ANOTHER_CHATS = ("I haven't answered your message. I put it together with one from another chat, so any answer went "
                 f"there. {_AGAIN}")
NOT_CONFIRMED = ("I can't confirm that you got an answer to your message. I put it together with another one. "
                 "If you don't see the answer, please send it to me again.")


# The same person in the same conversation is asked to send again once in this time, however many of theirs go wrong.
ASK_AGAIN_EVERY_S = 3600.0
_ASKED_DIR = ".asked-again"


def _may_ask_again(results_dir: Path, task_id: str, task_text) -> bool:
    """Whether this line may ask for the message once more. Each resend is a task of its own, so this alone ends a
    circle with an agent nobody knows to be one. What cannot be noted is not asked. A task that does not name both the
    asker and the place could be anybody's, so it is not counted."""
    who, place = asker_and_place(task_text)
    if not who or not place:
        return True
    key = hashlib.sha256(f"{who}\n{place}".encode("utf-8", "surrogatepass")).hexdigest()[:32]
    folder, now = results_dir / _ASKED_DIR, time.time()
    note = folder / key
    try:
        folder.mkdir(parents=True, exist_ok=True)
        for old in folder.iterdir():
            with contextlib.suppress(FileNotFoundError):        # another bridge tidied it first
                if not 0 <= now - old.stat().st_mtime < ASK_AGAIN_EVERY_S:
                    old.unlink()
        try:
            with open(note, "x", encoding="utf-8") as f:
                f.write(task_id)
        except FileExistsError:
            noted = note.read_text(encoding="utf-8")
            if not noted:                       # a stop came between the note and its content
                note.write_text(task_id, encoding="utf-8")
            return noted in ("", task_id)       # the same line, tried again
    except OSError as e:
        print(f"dedup {task_id}: not asked to send again, it could not be noted ({e})", file=sys.stderr)
        return False
    return True


def task_text(tasks_dir: Path, task_id: str) -> str | None:
    """The task, live or archived; the core archives most before a line about them goes out."""
    return _read(_find_task(Path(tasks_dir), task_id))


def asked_by_agent(tasks_dir: Path, task_id: str) -> bool:
    """`asker_is_agent` for a task by its id."""
    return asker_is_agent(task_text(tasks_dir, task_id))


def may_ask_again(results_dir, task_id: str, text) -> bool:
    """Whether a line to whoever asked `text` may ask for it once more: never an agent, which would do so at once, and
    nobody twice in an hour."""
    return not asker_is_agent(text) and _may_ask_again(Path(results_dir), task_id, text)


def _line_for(line: str, results_dir, task_id: str, task_text) -> str:
    return line if may_ask_again(results_dir, task_id, task_text) else without_request(line)


def shown_holder(holder_id) -> str:
    """The holder for a log line. One that is no valid id is sender-controlled: its shape, never its bytes."""
    holder = (holder_id or "").strip()
    return holder if not holder or valid_archive_lookup_id(holder) else f"<malformed, {len(holder)} chars>"


def report_record(task_id: str, holder_id, line) -> str:
    """The log line for a report to the asker."""
    return f"unresolved for {task_id} (put together with {shown_holder(holder_id) or 'no task'}); its line: {line}"


def _read(path) -> str | None:
    if path is None:
        return None
    try:
        return path.read_text()
    except OSError:
        return None


def classify_holder_delivery(record, body, live: bool) -> str:
    """Separate an existing answer's pending state from its provider receipt."""
    if not body or not isinstance(body, str):
        return "failed" if record else "missing"
    parsed = parse_markers(body)
    if any(a.kind == "skip" for a in parsed.actions):
        if record and record.get("status") == "DELIVERED" and any(
                a.kind == "skip" and a.value == "REPLIED" for a in parsed.actions):
            return "accepted"
        return "missing"
    if any(a.kind == "redirect" for a in parsed.actions):
        return "failed"
    if record and record.get("status") == "DELIVERED":
        return "accepted"
    if record and record.get("status") == "PARKED":
        return "failed"
    return "pending" if live else "failed"


def plan_dedup_recovery(
    results_dir: Path,
    tasks_dir: Path,
    task_id: str,
    holder_id: str | None,
    asking_channel,
    new_task_id: str,
    commit_identity=None,
    channel_dir: str = "",
    holder_delivery_state=None,
) -> tuple[str, str | None]:
    """Decide and perform the filesystem half of dedup recovery.

    Returns one of:
      ``("honour", None)``     — the holder answered; archive as before.
      ``("requeue", new_id)``  — a re-ask was written; route its reply.
      ``("report", message)``  — tell the asker; do not re-ask again.
      ``("defer", None)``      — nothing was changed; retry on a later pass.
      ``("wait", holder)``     — an existing answer awaits gateway acceptance.

    ``commit_identity(new_task_id)`` runs BEFORE the task file is published and
    must return True. A re-ask visible to the watcher without its routing
    committed is executed anyway, so a failed commit would leave a live orphan
    and the next pass would add another.

    ``new_task_id`` must belong to this original alone (a hash of ``task_id``,
    or ``fresh_reask_id()``): an existing task with the same body is taken as
    this caller's own re-ask, so an id shared across originals hands one
    original's re-ask, and its route, to another.

    A ``new_task_id`` already published with the body this call builds is not
    written again: a caller that retries with the same id gets the same re-ask.
    An id that already holds anything else (another original's re-ask on a
    colliding id, or an answer whose task cannot be read) is never claimed:
    the plan is ``defer``, so the caller retries with a fresh id.
    """
    holder = (holder_id or "").strip()
    orig_text = _read(_find_task(Path(tasks_dir), task_id))
    # `find_result` refuses a malformed id, so recovery would read "delivered
    # nothing" and carry these bytes into the re-ask. Reject; never echo them.
    if holder and not valid_archive_lookup_id(holder):
        return "report", _line_for(NO_ANSWER_FOUND, results_dir, task_id, orig_text)
    holder = resolve_holder_id(Path(tasks_dir), task_id, holder)
    holder_text = _read(find_result(Path(results_dir), holder)) if holder else None

    decision = dedup_decision(holder_text, orig_text)
    holder_task = (_read(find_task_file(Path(tasks_dir), holder)
                         or find_archived_task(Path(tasks_dir), holder)) if holder else None)
    destination = asking_channel or task_channel_id(orig_text)
    cross_channel = dedup_cross_channel_target(destination, holder_task, task_source(orig_text))
    cross_sender = (dedup_cross_sender_target(task_user_id(orig_text), holder_task)
                    if orig_text and (decision == "honour" or holder_delivery_state is not None) else None)
    reason = "cross-channel" if cross_channel else "cross-sender" if cross_sender else "holder-empty"
    line = ANOTHER_CHATS if cross_channel else SOMEBODY_ELSES if cross_sender else NO_ANSWER_FOUND
    if holder_delivery_state is not None and holder and not (cross_channel or cross_sender):
        state = holder_delivery_state(holder)
        if state != "missing":
            same_route = ((task_channel_id(holder_task) == destination
                           and task_user_id(orig_text)
                           and task_user_id(orig_text) == task_user_id(holder_task))
                          if destination else dedup_same_relay_asker(orig_text, holder_task))
            compatible = (orig_text and holder_task
                          and task_source(orig_text) == task_source(holder_task)
                          and same_route)
            if not compatible:
                return "report", _line_for(NOT_CONFIRMED, results_dir, task_id, orig_text)
            if state == "accepted":
                return "honour", None
            if state == "pending":
                return "wait", holder
            return "report", _line_for(NOT_CONFIRMED, results_dir, task_id, orig_text)
    if decision == "honour" and not (cross_channel or cross_sender):
        return "honour", None
    if dedup_requeue_count(orig_text) >= 1:
        return "report", _line_for(line, results_dir, task_id, orig_text)

    if (decision == "requeue" or cross_channel or cross_sender) and orig_text:
        body = build_requeued_task(
            orig_text, new_task_id, dedup_requeue_count(orig_text) + 1,
            destination, holder,
            reason=reason,
            channel_dir=channel_dir,
        )
        mine = _published_as(Path(tasks_dir), Path(results_dir), new_task_id, body)
        if mine is False:
            return "defer", None                         # the id is someone else's
        if commit_identity is not None and not commit_identity(new_task_id):
            return "defer", None
        if mine:
            return "requeue", new_task_id
        try:
            _publish_once(Path(tasks_dir) / f"{new_task_id}.txt", body)
        except FileExistsError:
            # A concurrent pass took the name: the same re-ask, or a collision.
            if _published_as(Path(tasks_dir), Path(results_dir), new_task_id, body):
                return "requeue", new_task_id
            return "defer", None
        except OSError:
            # Cannot re-ask; fall through to telling the asker rather than
            # silently archiving against a delivery that never happened.
            return "report", _line_for(line, results_dir, task_id, orig_text)
        return "requeue", new_task_id

    return "report", _line_for(line, results_dir, task_id, orig_text)


def _find_task(tasks_dir: Path, task_id: str) -> "Path | None":
    return find_task_file(tasks_dir, task_id) or find_archived_task(tasks_dir, task_id)


def resolve_holder_id(tasks_dir: Path, task_id: str, holder: str) -> str:
    """The holder under the name its task is stored by. A named gateway instance prefixes the
    ids it stores, and a marker may name the holder by the unprefixed id its task file shows."""
    local = instance_local_id(task_id, holder) if holder else None
    if local is None or _find_task(tasks_dir, holder) or not _find_task(tasks_dir, local):
        return holder
    return local


def fresh_reask_id() -> str:
    """A re-ask id for a caller with no deterministic identity of its own: its
    millisecond part keeps the shape readers parse, the random part keeps two
    originals asked in the same millisecond from ever sharing one."""
    return f"task-{int(time.time() * 1000)}-{uuid.uuid4().hex[:12]}"


def _published_as(tasks_dir: Path, results_dir: Path, task_id: str, body: str) -> "bool | None":
    """None when nothing holds the id; True when its task is this very re-ask;
    False when anything else holds it, including an answer with no readable task."""
    task = find_task_file(tasks_dir, task_id) or find_archived_task(tasks_dir, task_id)
    if task is None:
        return False if find_result(results_dir, task_id) else None
    try:
        return task.read_text() == body
    except OSError:
        return False


def _publish_once(path: Path, body: str) -> None:
    """Make the task visible complete and never over an existing one: a
    private temp name, then a hard link that refuses a taken name."""
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(body)
    try:
        os.link(tmp, path)
    finally:
        try:
            tmp.unlink()
        except OSError as e:                        # the outcome is the link's, never the cleanup's
            print(f"dedup re-ask {path.name}: temp {tmp.name} was not removed ({e})", file=sys.stderr)


def report_disposition(action: str, delivered=None) -> str:
    """Is this exchange terminal, given what the adapter's send actually did?

    ``delivered`` is the adapter's own outcome for the send the plan asked for:
    ``True`` confirmed, ``False`` refused/failed, ``None`` unknown. Only the
    ``report`` action consults it — the other actions do not send.

    Returns ``"archive"`` (retire task + result) or ``"retain"`` (leave both in
    place so a later pass retries). An unrecognised action retains: this decides
    whether an unanswered request survives, so the unknown case fails closed.

    Separated from ``plan_dedup_recovery`` because the plan is made before the
    send and this is decided after it; every adapter owns the send and none of
    them should own the rule for what a failed one means.
    """
    if action == "report":
        return "archive" if delivered is True else "retain"
    if action in ("honour", "requeue"):
        return "archive"
    return "retain"
