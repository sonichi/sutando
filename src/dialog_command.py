"""The command a Claude Code permission dialog asks about, read from a pane capture.

The card's question line alone ("can't rule out a dangerous removal ... proceed?") gives the
owner nothing to decide on. This takes the dialog's box lines apart: the command, the reason
under the dashed rule, the question. Pure text in, text out; dependency-light so every session
kind that raises a card gets the same reading.
"""
from __future__ import annotations

import re
from typing import Optional, Tuple

_OPTION = re.compile(r"^\s*(?:❯\s*)?\d+\.\s+\S")
_QUESTION = re.compile(r"^\s*(?:Do you want|Would you like|Allow)\b.*\?\s*$")
_RULE = re.compile(r"^[\s─━═╭╮╰╯┌┐└┘╌╍┄┅┈┉-]+$")
_DASHED = re.compile(r"^\s*[╌╍┄┅┈┉]{3,}\s*$")
_EDGE_START = "─━═╭┌╔"
_MORE_ABOVE = re.compile(r"^\s*↑\s*(\d+)\s+more\s+lines?\b")
_TITLE = re.compile(r"^\s*(?:Bash command|Command|Shell command)\s*$", re.I)
MAX_LINES = 24
HEAD_LINES = 12
MAX_CHARS = 3600


def _unbox(line: str) -> str:
    s = line.rstrip()
    st = s.lstrip()
    if st.startswith("│"):
        st = st[1:]
        return st[1:] if st.startswith(" ") else st
    return s


def read(screen: Optional[str]) -> Optional[dict]:
    """{"command": [lines], "reason": str, "question": str, "missing": str} for the dialog at the
    bottom of `screen`, or None when it is not a command dialog (no dashed rule between a command
    and its reason). `missing` is "" when the dialog's top was seen, else a short sentence."""
    lines = (screen or "").splitlines()
    q = next((i for i in range(len(lines) - 1, -1, -1)
              if _QUESTION.match(lines[i]) and i + 1 < len(lines) and _OPTION.match(lines[i + 1])), None)
    if q is None:
        return None
    top, i = None, q - 1
    while i >= 0:
        s = lines[i].strip()
        if s and not s.startswith("│") and not _DASHED.match(s):
            top = i
            break
        i -= 1
    body = lines[(top + 1 if top is not None else 0):q]
    dashes = [n for n, ln in enumerate(body) if _DASHED.match(ln.strip())]
    if not dashes:
        return None
    cut = dashes[-1]
    command = [_unbox(ln) for ln in body[:cut]]
    reason = " ".join(" ".join(_unbox(ln).split()) for ln in body[cut + 1:] if _unbox(ln).strip())
    while command and not command[0].strip():
        command.pop(0)
    while command and not command[-1].strip():
        command.pop()
    if command and _TITLE.match(command[0]):
        command.pop(0)
    more = _MORE_ABOVE.match(next((ln for ln in lines[q:] if _MORE_ABOVE.match(ln)), ""))
    missing = ""
    if more:
        missing = f"the first {more.group(1)} lines of the command are not shown by the terminal"
    elif top is None:
        missing = "the start of the command is not shown: it scrolled off the screen"
    if not command:
        return None
    return {"command": command, "reason": reason, "question": lines[q].strip(), "missing": missing}


def _fence(text: str) -> str:
    run = max((len(m) for m in re.findall(r"`+", text)), default=0)
    return "`" * max(3, run + 1)


def shorten(command: list) -> Tuple[str, int]:
    """(text, lines left out): the whole command when it fits, else its start and end."""
    left = 0
    if len(command) > MAX_LINES:
        left = len(command) - 2 * HEAD_LINES
        command = command[:HEAD_LINES] + [f"… {left} lines left out …"] + command[-HEAD_LINES:]
    text = "\n".join(command)
    if len(text) > MAX_CHARS:
        half = MAX_CHARS // 2
        text = f"{text[:half]}\n… {len(text) - 2 * half} characters left out …\n{text[-half:]}"
    return text, left


def card_text(screen: Optional[str], history=None, redact=None) -> Optional[str]:
    """The card body for a command dialog: the command in a code block, the reason, the question;
    None when `screen` is no command dialog. `history` (a callable returning a longer capture) is
    asked only when the start is missing and the terminal does not say lines are hidden.
    `redact` is applied to the whole text; without one nothing is shown."""
    got = read(screen)
    if got is None or redact is None:
        return None
    if got["missing"].startswith("the start") and history is not None:
        longer = read(history())
        if longer is not None and not longer["missing"]:
            got = longer
    text, _ = shorten(got["command"])
    fence = _fence(text)
    parts = [f"{fence}\n{text}\n{fence}"]
    if got["missing"]:
        parts.insert(0, f"Note: {got['missing']}.")
    if got["reason"]:
        parts.append(got["reason"])
    parts.append(got["question"])
    return redact("\n\n".join(parts))
