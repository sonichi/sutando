"""The terminals one connection shows: which exist now, the random id each goes by, and what each is doing.

An id stands for one running tmux session. It is looked up here and nowhere else, is never derived from a
name, and a session that ends takes its id with it. `state` is the pane gate's own verdict. `line` is one
of the phrases below and never text from the screen, a title or a message.
"""
from __future__ import annotations

import os
import secrets
import threading
import unicodedata

import worker_terminals
from delivery.pane_gate import CLAUDE, CODEX, classify_pane
from terminal_session import TerminalSession, live, screens

MAX_TERMINALS, MAX_NAME = 16, 40
FIRST = object()
# Drawn as nothing, though Unicode calls them letters or marks.
INVISIBLE = frozenset("͏ᅟᅠ឴឵᠋᠌᠍᠏⠀ㅤﾠ")
# The gates that wait for the owner. The rest answer themselves, or are not known well enough to say so.
NEEDS = {
    "permission": "Waiting for a permission",
    "selection": "Waiting for a choice",
    "login": "Waiting for a sign-in",
    "session-account": "Waiting for a choice about its account",
    "session-limit": "Stopped at a usage limit",
    "folder-trust": "Asking whether to trust a folder",
    "bypass-permissions": "Asking to confirm its permission mode",
}


def clean(text: str, longest: int = MAX_NAME) -> str:
    """One line a person can see all of: no control, invisible or joining character, ordinary spaces only."""
    kept = "".join(" " if unicodedata.category(c)[0] == "Z" or c in "\t\r\n" else c for c in text
                   if c in "\t\r\n" or not (unicodedata.category(c)[0] == "C" or c in INVISIBLE
                                            or "︀" <= c <= "️" or "\U000e0100" <= c <= "\U000e01ef"))
    return " ".join(kept.split())[:longest].strip()


def doing(screen: str) -> "tuple[str, str]":
    """(state, line) of a captured screen; ("idle", "") whenever that is not certain."""
    for runtime in (CLAUDE, CODEX):
        verdict = classify_pane(screen, runtime)
        if verdict.state == "busy":
            if verdict.reason == "working":
                return "working", ""
            return ("needs", NEEDS[verdict.reason]) if verdict.reason in NEEDS else ("idle", "")
        if verdict.state != "unknown":
            break
    return "idle", ""


class Pool:
    """The pool's workers on one tmux server, as its records name them now, for a list that follows them."""

    def __init__(self, workspace, named, own_agents: bool, log):
        self._workspace, self._named, self._own_agents, self._log = workspace, frozenset(named), own_agents, log
        self.readable = False
        self._said: "dict[str, str]" = {}

    def now(self, like: TerminalSession) -> "list[tuple[TerminalSession, str]]":
        """Those on the server of `like`, except sessions the setting names itself."""
        try:
            workers, problem, own_agent = worker_terminals.read(self._workspace, own_agents=self._own_agents)
        except Exception as e:  # noqa: BLE001 - records that cannot be judged show no worker
            workers, problem, own_agent = [], f"the pool's records could not be read ({type(e).__name__})", ()
        self.readable = not problem
        self.say("records", f"{problem}; its workers are not shown" if problem else "")
        hidden = len(set(own_agent) - self._named)
        self.say("own", f'not shown: {hidden} with an agent of their own; "workers": "all" shows them'
                 if hidden else "")
        here, out = os.path.realpath(like.socket), []
        for worker in workers:
            if worker.session not in self._named and os.path.realpath(worker.socket) == here:
                try:
                    out.append((like.sibling(worker.session), clean(worker.name) or "Worker"))
                except ValueError:
                    continue
        return out

    def say(self, about: str, text: str) -> None:
        if text and self._said.get(about) != text:
            self._log(text)
        self._said[about] = text


class Terminals:
    """The terminals of one connection: the configured sessions, first the default, then the workers of `pool`.
    A name of None is a lone session that is shown without a list, as before there were several."""

    def __init__(self, sessions: "list[tuple[TerminalSession, str | None]]", pool: "Pool | None" = None):
        self._sessions, self._pool = sessions[:MAX_TERMINALS], pool
        # A look that read the pool earlier must not undo a later one.
        self._looking = threading.Lock()
        self.listed = any(name for _, name in self._sessions)
        self.label = ", ".join(session.name for session, _ in self._sessions) + (" and the pool" if pool else "")
        self.addresses = {session.key[:2] for session, _ in self._sessions}
        self._known: "dict[str, tuple[TerminalSession, str]]" = {}  # by tmux name: (the running one, its id)
        self._seen: "dict[str, tuple[str, tuple[str, str]]]" = {}   # by id: (last screen, what it said)
        self._shown: "frozenset[tuple]" = frozenset()

    def look(self, *, fresh: bool = False) -> "list[tuple[TerminalSession, str, str | None]] | None":
        """Bring the table up to date: (the running session, its id, its name) of each terminal in the list's order.
        None if tmux did not answer, or if fresh worker records were required and unavailable."""
        with self._looking:
            wanted = [*self._sessions, *(self._pool.now(self._sessions[0][0]) if self._pool else ())]
            if fresh and self._pool and not self._pool.readable:
                return None
            self.addresses.update(session.key[:2] for session, _ in wanted)
            running = live([session for session, _ in wanted])
            if running is None:
                # What tmux did not answer for stands, but never for a session that is no longer wanted.
                self._shown = frozenset(k for k in self._shown if k[1] in {session.name for session, _ in wanted})
                return None
            for name in [n for n in self._known if n not in running or running[n].key != self._known[n][0].key]:
                self._seen.pop(self._known.pop(name)[1], None)
            for name, session in running.items():
                self._known.setdefault(name, (session, "t-" + secrets.token_hex(8)))
            here = [(*self._known[session.name], name) for session, name in wanted if session.name in self._known]
            if self._pool:
                self._pool.say("many", f"more than {MAX_TERMINALS} terminals run; the newest workers are not shown"
                               if len(here) > MAX_TERMINALS else "")
            self._shown = frozenset(session.key for session, _, _ in here[:MAX_TERMINALS])
            return here[:MAX_TERMINALS]

    def shows(self, session: TerminalSession) -> bool:
        """Whether that very session was a terminal here at the last look, so a view of it may go on."""
        return session.key in self._shown

    def open(self, asked=FIRST) -> "tuple[TerminalSession, str] | None":
        """(the running session, its id) for an id from the list, or for the first terminal when none was asked."""
        here = [(session, ident) for session, ident, _ in self.look() or ()]
        if asked is FIRST:
            return here[0] if here else None
        return next((found for found in here if self.listed and found[1] == asked), None)

    def list(self) -> "list[dict] | None":
        """What a viewer may choose from now; None when that could not be seen."""
        here = self.look()
        if here is None:
            return None
        shown = screens([session for session, _, _ in here]) or [None] * len(here)
        out = []
        for (_, ident, name), screen in zip(here, shown):
            if screen is None:
                state, line = "idle", ""
            elif self._seen.get(ident, ("",))[0] == screen:
                state, line = self._seen[ident][1]
            else:
                state, line = doing(screen)
                self._seen[ident] = (screen, (state, line))
            out.append({"id": ident, "name": name, "state": state, **({"line": line} if line else {})})
        return out
