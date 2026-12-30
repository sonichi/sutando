"""Which held owner-directed proactive files are folded into one summary instead of sent singly.

A file is folded when it is older than STALE_AFTER_S and is not an open question. A question is told
by its name (`proactive-ask-*`), never by its words. Up to five old files (a normal weekend) go out as
they are; only a flood is summarised. The originals are archived as `<name>-summarised-<ns>.txt`.
"""
from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Callable, Iterable, Optional

STALE_AFTER_S = 24 * 3600
MIN_FOLDED = 6
MAX_LISTED = 5
QUESTION_STEM, SUMMARY_STEM = "proactive-ask-", "proactive-backlog-"


def _base(name: str) -> str:
    return name.split(".", 1)[0]


def question_id(name: str) -> str:
    """The ask id a question file is named for (its `-pointer` form and tags removed)."""
    base = _base(name)[len("proactive-"):]
    return base[: -len("-pointer")] if base.endswith("-pointer") else base


def plan(held: Iterable, now: float, question_open: Optional[Callable] = None) -> set:
    """The names among `held`, pairs of (name, mtime), to fold. `question_open(ask id)` is True, False
    or None (unknown); only False lets an old question fold, and a failing hook folds nothing."""
    stale = {n for n, m in held
             if now - m >= STALE_AFTER_S and not n.startswith(SUMMARY_STEM)
             and (not n.startswith(QUESTION_STEM) or _closed(question_open, n))}
    return stale if len(stale) >= MIN_FOLDED else set()


def _closed(question_open, name: str) -> bool:
    try:
        return question_open is not None and question_open(question_id(name)) is False
    except Exception:  # noqa: BLE001 — unknown means open: it is sent
        return False


def _first_line(text: str) -> str:
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("["):
            return line[:100]
    return "(no text)"


def summary(items: list) -> "tuple[str, str]":
    """(file name, body) for `items`, triples of (name, mtime, text). The name follows from the set of
    files alone, so a rerun after a crash publishes the same item and the outbox sends it once."""
    items = sorted(items, key=lambda i: (i[1], i[0]))
    key = hashlib.sha256("\n".join(i[0] for i in items).encode()).hexdigest()[:12]
    day = lambda t: (lambda d: f"{d:%B} {d.day}")(datetime.fromtimestamp(t))  # noqa: E731 - the computer's own zone
    first, last, n = day(items[0][1]), day(items[-1][1]), len(items)
    when = f"on {first}" if first == last else f"between {first} and {last}"
    shown = items[-MAX_LISTED:]
    head = (f"{n} older message{'s' if n > 1 else ''} from me didn't reach you {when}. "
            + (f"The newest {len(shown)}:" if n > 1 else "Here it is:"))
    lines = [head] + [f"- {_first_line(text)}" for _, _, text in shown]
    if n > MAX_LISTED:
        lines.append(f"- and {n - MAX_LISTED} earlier one{'s' if n - MAX_LISTED > 1 else ''}")
    lines.append("I kept them all. Ask me if you want to read one.")
    return f"{SUMMARY_STEM}{key}.txt", "\n".join(lines) + "\n"
