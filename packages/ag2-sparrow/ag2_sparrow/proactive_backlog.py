"""Which held owner-directed proactive files are folded into one summary instead of sent singly.

Only a plain notice (`proactive-<digits>`) may fold, or a question the store says is closed
(`proactive-ask-*`); every other name (answers, messages about a task, owner notices, anything unknown)
takes the normal path. A group is one writer: the `.by-<worker>` and `.to-<channel>` tags of the name.
More than five old files in a group fold into one summary that keeps those tags; up to five go out whole.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime
from typing import Callable, Iterable, Optional

STALE_AFTER_S = 24 * 3600
MIN_FOLDED = 6
MAX_LISTED = 5
SUMMARY_STEM = "proactive-backlog-"
_NAME = re.compile(r"\Aproactive-(?P<id>[^.]+)(?P<tags>(?:\.by-[a-z0-9][a-z0-9-]{0,31})?(?:\.to-[a-z0-9_-]+)?)\.txt\Z")


def _parts(name: str):
    m = _NAME.match(name)
    return (m.group("id"), m.group("tags")) if m else (None, None)


def writer(name: str) -> str:
    """The writer a name stands for: its `.by-<worker>` and `.to-<channel>` tags, "" for none."""
    return _parts(name)[1] or ""


def question_id(name: str) -> str:
    """The ask id a question file is named for (its `-pointer` form and tags removed)."""
    ident = _parts(name)[0] or ""
    return ident[: -len("-pointer")] if ident.endswith("-pointer") else ident


def plan(held: Iterable, now: float, question_open: Optional[Callable] = None) -> set:
    """The names among `held`, pairs of (name, mtime), to fold: per writer, the old plain notices and
    closed questions when more than five. `question_open(ask id)` is True, False or None (unknown);
    only False lets a question fold, and a failing hook folds nothing."""
    groups: dict = {}
    for name, mtime in held:
        ident, tags = _parts(name)
        if ident is None or now - mtime < STALE_AFTER_S:
            continue
        if ident.isdigit() or (ident.startswith("ask-") and _closed(question_open, name)):
            groups.setdefault(tags, set()).add(name)
    return {n for names in groups.values() if len(names) >= MIN_FOLDED for n in names}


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
    """(file name, body) for `items`, triples of (name, mtime, text) of one writer. The name keeps the
    writer's tags and follows from the set of files alone, so a rerun after a crash publishes the same item."""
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
    return f"{SUMMARY_STEM}{key}{_parts(items[0][0])[1]}.txt", "\n".join(lines) + "\n"
