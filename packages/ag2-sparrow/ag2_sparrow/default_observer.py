"""👀 observed-receipt: a chain-transparent tee reacting to other actors' fresh
messages. OPT-IN (SPARROW_OBSERVE_REACT=1) — it scopes by room_id alone, less the
rooms the agent watches quietly (`RoomWatch`), where nothing of it may be seen."""
from __future__ import annotations

import json
import os
import queue
import threading
import time
from pathlib import Path

from . import agent_triggers, diagnostics

# 👀 = "observed" — distinct from the task-intake ack the gateway emits
# server-side, so a glance separates "seen" from "accepted as a task".
OBSERVE_REACTION = "\U0001F440"

# Bounded at-least-once dedup: a redelivered (re-drained) event must not
# double-react. FIFO eviction; 4096 message-ids ≈ weeks of a busy room.
_SEEN_CAP = 4096

# Pending-receipt bound: past this a wedged endpoint drops receipts rather
# than blocking — a stale "seen just now" is worth less than a live drain.
_QUEUE_CAP = 256

# Max message age (s) to react to; SPARROW_OBSERVE_MAX_AGE_S overrides, <=0
# disables. A first drain replays full room history — do not 👀 all of it.
_MAX_AGE_S_DEFAULT = 300.0


# An empty poll counts for a message only this long (s) after it: its task may come a little later than its event.
_SETTLE_S = 5.0

# How long (s) a receipt waits to learn whether its room is watched quietly; then it is dropped.
_UNKNOWN_MAX_S = 300.0


class RoomWatch:
    """Which rooms the agent watches quietly. An event does not say; the tasks do: in such a room the platform
    serves every message as a task that carries its watch words (`agent_triggers.served_facts`).

    The list is kept in `path`, as a restart must not forget it: the task that named a room is not served again.
    With no list to load, or one that cannot be read or written, nothing is known for a while, or at all."""

    def __init__(self, path: "Path | None" = None):
        self._path = path
        self._quiet: set = set()
        self._empty_at = self._known_from = float("-inf")
        self._told = threading.Condition()
        self._load()

    def _load(self) -> None:
        if self._path is None:
            return
        try:
            rooms = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(rooms, list) or not all(isinstance(r, str) for r in rooms):
                raise ValueError("not a list of rooms")
            self._quiet = set(rooms)
        except FileNotFoundError:       # a first run: no message from before it may still get a receipt
            self._known_from = time.monotonic() + _UNKNOWN_MAX_S
            self._keep()
        except (OSError, ValueError):
            self._known_from = float("inf")

    def _keep(self) -> None:
        if self._path is None:
            return
        tmp = self._path.with_name(f".{self._path.name}.{os.getpid()}.tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(sorted(self._quiet)), encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError:
            self._known_from = float("inf")

    def heard(self, tasks, whole: bool = True) -> None:
        """One poll's tasks. `whole` False: it timed out, asked for one task only or held an entry that is no
        task, so an empty list does not say that nothing is waiting."""
        with self._told:
            before = set(self._quiet)
            for task in tasks:
                room = str(task.get("channel_id") or "")
                if not room or task.get("channel_kind") == "dm":
                    continue
                facts = agent_triggers.served_facts(task)
                if "room_watch" in facts or facts.get("watch_mode", agent_triggers.WATCH_ANSWER) != agent_triggers.WATCH_ANSWER:
                    self._quiet.add(room)
                elif "mentions_you" in task:        # a room message with no such word: not watched, or no longer
                    self._quiet.discard(room)
            if self._quiet != before:
                self._keep()
            if whole and not tasks:
                self._empty_at = time.monotonic()
            self._told.notify_all()

    def quiet(self, room: str, since: float) -> "bool | None":
        """Whether nothing may be shown in `room` for a message that came at `since`. None: not known yet, as no
        poll has come back empty since, so its task may still be on its way."""
        with self._told:
            if room in self._quiet:
                return True
            return False if self._empty_at >= max(since + _SETTLE_S, self._known_from) else None

    def wait(self, timeout: float) -> None:
        with self._told:
            self._told.wait(timeout)


class ReactObserverHandler:
    """Tee: react 👀 to others' new messages, then delegate offer(). `react` is
    injected by the adapter edge; this module never names the room-verb endpoint.
    With `watch`, a receipt goes only once its room is known not to be watched quietly."""

    def __init__(self, inner, react, agent_mxid: str, log=print,
                 queue_cap: int = _QUEUE_CAP, max_age_s: "float | None" = None,
                 watch: "RoomWatch | None" = None):
        self._inner = inner
        self._react = react
        self._mxid = agent_mxid
        self._watch = watch
        self._log = log
        if max_age_s is None:
            try:
                max_age_s = float(os.environ.get("SPARROW_OBSERVE_MAX_AGE_S")
                                  or _MAX_AGE_S_DEFAULT)
            except ValueError:
                max_age_s = _MAX_AGE_S_DEFAULT
        self._max_age_s = max_age_s
        self._seen: set = set()
        self._order: list = []
        self._queue: queue.Queue = queue.Queue(maxsize=queue_cap)
        self._worker = None
        self._worker_lock = threading.Lock()

    # ---- chain transparency: the consumer contract passes straight through
    @property
    def last_path(self):
        return getattr(self._inner, "last_path", None)

    def has_pending(self) -> bool:
        hp = getattr(self._inner, "has_pending", None)
        return bool(hp()) if callable(hp) else False

    def offer(self, event: dict) -> list:
        try:
            self._maybe_react(event)
        except Exception as e:  # noqa: BLE001 — courtesy signal, never breaks the chain
            self._log(f"react-observer: swallowed {diagnostics.describe(e)}")
        return self._inner.offer(event)

    # ---- the receipt itself
    def _maybe_react(self, event) -> None:
        if not isinstance(event, dict) or event.get("type") != "message.created":
            return
        if not self._mxid or event.get("actor_id") == self._mxid:
            # No own-mxid means self-echo can't be detected — reacting to our
            # own messages is noise, so without it the receipt stays off.
            return
        room = event.get("room_id")
        # content.message_id is the reactable id — the envelope's own event_id
        # names the delivery, not the message.
        msg_id = (event.get("content") or {}).get("message_id")
        if not room or not msg_id or msg_id in self._seen:
            return
        self._mark_seen(msg_id)
        # Replayed backlog is marked seen but NOT reacted. ts is epoch-millis;
        # a missing/unusable ts counts as live so the feature can't go silent.
        if self._max_age_s > 0:
            ts = event.get("ts")
            if isinstance(ts, (int, float)) and ts > 0:
                if (time.time() - ts / 1000.0) > self._max_age_s:
                    return
        try:
            self._queue.put_nowait((msg_id, room, time.monotonic()))
        except queue.Full:
            self._log(f"react-observer: queue full, dropping receipt for {msg_id}")
            return
        self._ensure_worker()

    # ---- asynchronous delivery (a slow /react must never stall the drain)
    def _ensure_worker(self) -> None:
        w = self._worker
        if w is not None and w.is_alive():
            return
        with self._worker_lock:
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(
                    target=self._deliver_loop, name="react-observer", daemon=True)
                self._worker.start()

    def _deliver_loop(self) -> None:
        while True:
            msg_id, room, since = self._queue.get()
            try:
                if self._may_show(msg_id, room, since):
                    self._send(msg_id, room)
            finally:
                self._queue.task_done()

    def _may_show(self, msg_id, room, since: float) -> bool:
        while self._watch is not None:
            quiet = self._watch.quiet(str(room), since)
            if quiet is not None:
                return not quiet
            if time.monotonic() - since > _UNKNOWN_MAX_S:
                self._log(f"react-observer: not known whether the room is watched, dropping receipt for {msg_id}")
                return False
            self._watch.wait(1.0)
        return True

    def _send(self, msg_id, room) -> None:
        try:
            self._react(room, msg_id, OBSERVE_REACTION)
        # Duplicate-react rejections (a previous run already reacted) and
        # permission degrades are benign for a courtesy receipt.
        except Exception as e:  # noqa: BLE001 — the worker must never die
            self._log(f"react-observer: error reacting to {msg_id}: {diagnostics.describe(e)} (ignored)")

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait until queued receipts are delivered (tests / graceful stops)."""
        deadline = time.monotonic() + timeout
        while self._queue.unfinished_tasks:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.01)
        return True

    def _mark_seen(self, msg_id) -> None:
        self._seen.add(msg_id)
        self._order.append(msg_id)
        if len(self._order) > _SEEN_CAP:
            self._seen.discard(self._order.pop(0))
