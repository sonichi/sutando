"""The terminals one connection shows: which exist now, the random id each goes by, and what each is doing.

An id stands for one running tmux session. It is looked up here and nowhere else, is never derived from a
name, and a session that ends takes its id with it. `state` is the pane gate's own verdict. `line` is one
of the phrases below and never text from the screen, a title or a message.
"""
from __future__ import annotations

import secrets
import unicodedata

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


class Terminals:
    """The configured sessions of one connection, first the default. A name of None is a lone session that
    is shown without a list, as before there were several."""

    def __init__(self, sessions: "list[tuple[TerminalSession, str | None]]"):
        self._sessions = sessions[:MAX_TERMINALS]
        self.listed = any(name for _, name in self._sessions)
        self.label = ", ".join(session.name for session, _ in self._sessions)
        self.addresses = {session.key[:2] for session, _ in self._sessions}
        self._known: "dict[str, tuple[TerminalSession, str]]" = {}  # by tmux name: (the running one, its id)
        self._seen: "dict[str, tuple[str, tuple[str, str]]]" = {}   # by id: (last screen, what it said)

    def _look(self) -> bool:
        """Bring the table up to date; False when tmux did not answer, which is not an empty table."""
        running = live([session for session, _ in self._sessions])
        if running is None:
            return False
        for name in [n for n in self._known if n not in running or running[n].key != self._known[n][0].key]:
            self._seen.pop(self._known.pop(name)[1], None)
        for name, session in running.items():
            self._known.setdefault(name, (session, "t-" + secrets.token_hex(8)))
        return True

    def open(self, asked=FIRST) -> "tuple[TerminalSession, str] | None":
        """(the running session, its id) for an id from the list, or for the first terminal when none was asked."""
        if not self._look():
            return None
        here = [self._known[session.name] for session, _ in self._sessions if session.name in self._known]
        if asked is FIRST:
            return here[0] if here else None
        return next((found for found in here if self.listed and found[1] == asked), None)

    def list(self) -> "list[dict] | None":
        """What a viewer may choose from now; None when that could not be seen."""
        if not self._look():
            return None
        here = [(*self._known[s.name], name) for s, name in self._sessions if s.name in self._known]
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
