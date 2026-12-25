"""The glance's way over this connection (docs/agent-glance.md): the events of the agents in the terminal list
go out, and the owner's answers come in.

The events and every rule about a question belong to the agent-glance skill; without it, or while
AGENT_GLANCE_ENABLED is off, nothing is sent. This module decides whose they are: an agent is in a terminal when
its process runs on the tty of a pane of that very session. An answer is taken only for an agent that is in the
list now. All of it runs on threads of its own, so a view's output and keys never wait for it.
"""
from __future__ import annotations

import asyncio
import json
import os
import secrets
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple, Optional

import skill_config
from glance_activity import Activity
from terminal_session import TerminalSession, panes

SKILL = Path(__file__).resolve().parents[2] / "agent-glance"
EVERY_S, OFF_S, REFRESH_S = 1.0, 30.0, 5.0
# An answer is begun only while its result can still leave within our own 10 s; glance.answer may look for LOOK_S first.
ANSWER_S, LOOK_S = 9.0, 4.5
ANSWERING = 8
KINDS = {"claude": "claude-code", "codex": "codex"}
_answers = ThreadPoolExecutor(ANSWERING, "glance-answer")


class Seat(NamedTuple):
    terminal: str
    session: TerminalSession
    pane: str                      # "" when nothing of it is to be read
    record: Optional[dict] = None  # None: an agent program whose hooks do not report
    kind: str = ""
    pid: int = 0

    @property
    def source(self) -> tuple:
        program = (self.record["agent"], self.record["pid"]) if self.record else (self.kind, self.pid)
        return self.terminal, self.session.key, self.pane, program


class _Batch(dict):
    """Only the frames go on the wire. Their pinned sources stay on the computer."""

    def __init__(self, frames, seats):
        super().__init__(frames)
        self.sources = {s.record["agent"]: s.source for s in seats if s.record}


def _programs(ttys: "set[str]") -> "dict[int, tuple[str, str]] | None":
    """{pid: (its tty, its program's name)} of the processes on these panes' ttys; None when they could not be seen."""
    if not ttys:
        return {}
    try:
        r = subprocess.run(["ps", "-t", ",".join(sorted(ttys)), "-o", "pid=,tty=,comm="], capture_output=True, text=True,
                           errors="replace", timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    rows = (line.split(None, 2) for line in r.stdout.splitlines())
    # A pane always has a process, so none at all means ps did not say.
    return {int(row[0]): (row[1], os.path.basename(row[2])) for row in rows if len(row) == 3} or None


async def _quiet(ws) -> None:
    """Wait, for 2 s at most, until what is already written to the connection has left: output goes first."""
    transport = getattr(ws, "transport", None)
    for _ in range(40):
        if transport is None or not transport.get_write_buffer_size():
            return
        await asyncio.sleep(0.05)


class Glances:
    """The glances of one connection's terminals, kept over its reconnects."""

    def __init__(self, terminals, log, root: "Path | None" = None):
        self._terminals, self._log, self._root = terminals, log, root
        self._looks = ThreadPoolExecutor(1, "glance")
        self._activity = Activity()
        self._was: "dict[str, str]" = {}                 # agent: the terminal it was last seen running in
        self._raw: "dict[tuple[str, int], str]" = {}     # (terminal, pid): the id given to a program without hooks
        self._answering, self._failed, self._on = 0, "", False
        self._reading = None
        self._shown = {}  # question -> (connection, pinned source), replaced whenever withdrawn

    def _skill(self):
        """agent-glance's own interface, or None while it is off or not installed."""
        manifest, scripts = SKILL / "manifest.json", str(SKILL / "scripts")
        if not manifest.is_file() or not skill_config.enabled("AGENT_GLANCE_ENABLED", manifest):
            return None
        if scripts not in sys.path:
            sys.path.append(scripts)
        import glance
        self._root = self._root or glance.gs.directory()
        return glance

    def _seats(self, gs) -> "tuple[list[Seat], list[dict]] | None":
        """(one agent for each terminal of the list, every record that runs in one of them); None when not seen."""
        here = self._terminals.look(fresh=True)
        shown = panes([session for session, _, _ in here]) if here is not None else None
        programs = _programs({tty for _, _, tty, _ in shown}) if shown is not None else None
        if programs is None:
            return None
        records = [r for r in map(gs.load, sorted(self._root.glob("*.json"))) if r]
        seats, held, placed = [], [], set()
        for session, ident, _ in here:
            mine = {pane: (tty, front) for one, pane, tty, front in shown if one.key == session.key}
            socket = os.path.realpath(session.socket)
            live = [r for r in records if r["agent"] not in placed and r["pane"] and r["pane"][1] in mine
                    and os.path.realpath(r["pane"][0]) == socket
                    and programs.get(r["pid"], ("",))[0] == mine[r["pane"][1]][0]]
            ended = [r for r in records if self._was.get(r["agent"]) == ident and not gs.alive(r["pid"])]
            placed.update(r["agent"] for r in live)
            held += live
            front = {tty: pane for pane, (tty, is_front) in mine.items() if is_front}
            silent = min(((pid, KINDS[name], front[tty]) for pid, (tty, name) in programs.items()
                          if tty in front and name in KINDS), default=None)
            if live:
                one = max(live, key=lambda r: (mine[r["pane"][1]][1], r["updated"]))
                seats.append(Seat(ident, session, one["pane"][1], one))
            elif silent:
                seats.append(Seat(ident, session, silent[2], None, silent[1], silent[0]))
            elif ended:
                seats.append(Seat(ident, session, "", max(ended, key=lambda r: r["updated"])))
        return seats, held

    def events(self) -> "dict[str, dict] | None":
        """{agent: its frame} for each agent of the list now, {} while off, None when it could not be seen."""
        glance = self._skill()
        self._on = glance is not None
        if glance is None:
            return {}
        gs, seen = glance.gs, self._seats(glance.gs)
        if seen is None:
            return None
        self._raw = {(s.terminal, s.pid): self._raw.get((s.terminal, s.pid)) or "a-" + secrets.token_hex(8)
                     for s in seen[0] if s.record is None}
        signals = self._activity.sample(seen[0])
        out = {}
        for seat in seen[0]:
            if seat.record:
                event = gs.event(seat.record)
            else:
                event = {**gs.raw_event(self._raw[seat.terminal, seat.pid], gs.capture([seat.session.socket, seat.pane]),
                                        why="no_hooks"), "kind": seat.kind, **signals.get(seat.source, {})}
            out[event["agent"]] = {"type": "glance", "event": event,
                                   **({"terminal": seat.terminal} if self._terminals.listed else {})}
        # The worker can lose eligibility or change programs without the pane moving.
        if seen[0]:
            still = self._seats(gs) if self._skill() is not None else None
            if still is None or {s.source for s in seen[0]} - {s.source for s in still[0]}:
                return None
        return _Batch(out, seen[0])

    async def _refresh(self):
        # Cancelling a wait cannot stop a running thread. Drop late results and never queue another look behind one.
        if self._reading is not None and not self._reading.done():
            return None
        self._reading = self._looks.submit(self.events)
        return await asyncio.wait_for(asyncio.wrap_future(self._reading), REFRESH_S)

    def answer(self, question, picks, began: float, shown=None) -> str:
        """A rejected preflight is definite. Once handed over, a failure might still have applied the answer."""
        def allowed():
            return bool(shown and self._shown.get(question) is shown and time.monotonic() < began + ANSWER_S)

        try:
            glance = self._skill()
            if glance is None or not glance.gs.answers_enabled():
                return "terminal"
            if shown is not None and not allowed():
                return "gone"
            seen = self._seats(glance.gs)
            left = began + ANSWER_S - time.monotonic() - LOOK_S
            if seen is None or left <= 0:
                return "terminal"
            if not allowed() or not any(s.pane and s.record and s.source == shown[1] and
                                        question in [*(q["id"] for q in s.record["questions"]),
                                                     (s.record["answer"] or {}).get("question")] for s in seen[0]):
                return "gone"
        except Exception as e:  # noqa: BLE001 - no answer has been handed over
            self._log(f"{self._terminals.label}: an answer check failed ({type(e).__name__})")
            return "terminal"
        return glance.answer(self._root, question, picks, wait_s=min(5.0, left), allowed=allowed)

    async def reply(self, ws, frame: dict) -> None:
        """Answer one `glance_answer`. Without a result the relay says the answer may still count, so a failure
        that could have come after it was given is left at that."""
        request, began = frame.get("request"), time.monotonic()
        if not isinstance(request, str) or not 0 < len(request) <= 64:
            return
        said = "terminal"
        if self._answering < ANSWERING:
            self._answering += 1
            try:
                question = frame.get("question")
                shown = self._shown.get(question) if isinstance(question, str) else None
                said = await asyncio.get_running_loop().run_in_executor(
                    _answers, self.answer, question, frame.get("picks"), began, shown if shown and shown[0] is ws else ())
            except Exception as e:  # noqa: BLE001 - the type only: a message could quote the question
                self._log(f"{self._terminals.label}: an answer failed ({type(e).__name__})")
                return
            finally:
                self._answering -= 1
        await ws.send(json.dumps({"type": "glance_result", "request": request, "result": said}))

    async def tell(self, ws) -> None:
        """Send every agent's event now, and again whenever it changes, for as long as this connection lasts."""
        self._shown, self._was = {}, {}
        try:
            await self._publish(ws)
        finally:
            self._shown, self._was = {}, {}

    async def _publish(self, ws):
        sent: "dict[str, dict]" = {}
        while True:
            # Let any backpressure wait finish before capturing and rechecking eligibility.
            await _quiet(ws)
            now, failed = None, ""
            try:
                now = await self._refresh()
            except Exception as e:  # noqa: BLE001 - the views do not need the glance
                failed = type(e).__name__
            if failed and failed != self._failed:
                self._log(f"{self._terminals.label}: the glance could not be made ({failed})")
            self._failed = failed
            uncertain = now is None
            sources = getattr(now, "sources", {})
            now = now or {}
            # An idempotent retry can ask for a result already shown, never grant a new question from a past answer.
            keep = {}
            for agent, source in sources.items():
                event = now[agent]["event"]
                q = event["question"]
                for key in (q["id"] if q and q["answerable"] else None, (event["answer"] or {}).get("question")):
                    shown = self._shown.get(key)
                    if shown and shown[1] == source:
                        keep[key] = shown
            self._shown = keep
            self._was = {agent: source[0] for agent, source in sources.items()}
            why = "unavailable" if uncertain else "ended"
            left = {agent: _ended(frame, why) for agent, frame in sent.items() if agent not in now}
            for agent, frame in {**left, **now}.items():
                if sent.get(agent) != frame:
                    await ws.send(json.dumps(frame, ensure_ascii=False))
                    q = frame["event"]["question"]
                    if q and q["answerable"] and agent in sources:
                        self._shown.setdefault(q["id"], (ws, sources[agent]))
            sent = now
            await asyncio.sleep(EVERY_S if self._on or uncertain else OFF_S)

    def close(self) -> None:
        self._looks.shutdown(wait=False)


def _ended(frame: dict, why: str) -> dict:
    return {**frame, "event": {**frame["event"], "state": "offline", "why": why, "since": int(time.time()),
                               "headline": None, "lines": [], "question": None, "waiting": 0, "answer": None}}
