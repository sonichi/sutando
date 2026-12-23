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
MAX_FOCUS_LINES = 8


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
        missing = f"The top {more.group(1)} lines of this dialog are hidden, so the start of the command may be missing."
    elif top is None:
        missing = "The top of this dialog scrolled off the screen, so the start of the command may be missing."
    if not command:
        return None
    return {"command": command, "reason": reason, "question": lines[q].strip(), "missing": missing}


def _fence(text: str) -> str:
    run = max((len(m) for m in re.findall(r"`+", text)), default=0)
    return "`" * max(3, run + 1)


_STOP = frozenset("""a an and or the this that these those it its to of in on at is are was be been being as so but if
you your we they not no can could would should will may might do does did don't doesn't can't cannot
run runs ran running read go ahead tell what whether sure way shell script command commands code claude
check checked checking rule ruled out dangerous removal removing delete deletes unable unsure unclear
because since with without for from by into than then there here too also only just such""".split())


def focus_words(reason: str, command: list) -> list:
    """Words the reason names that the command holds as whole words ("runs rm" -> rm)."""
    body = "\n".join(command)
    words = []
    for w in re.findall(r"[A-Za-z][A-Za-z0-9_-]{1,}", reason or ""):
        lw = w.lower()
        if lw not in _STOP and lw not in words and re.search(rf"(?<![\w-]){re.escape(w)}(?![\w-])", body, re.I):
            words.append(lw)
    return words


def shorten(command: list, focus=()) -> Tuple[str, int]:
    """(text, lines left out): the whole command when it fits, else its start, its end and
    every line holding a `focus` word (as many as fit), with each gap counted."""
    left = 0
    if len(command) > MAX_LINES:
        keep = set(range(HEAD_LINES)) | set(range(len(command) - HEAD_LINES, len(command)))
        hits = [i for i, ln in enumerate(command) if i not in keep
                and any(re.search(rf"(?<![\w-]){re.escape(w)}(?![\w-])", ln, re.I) for w in focus)]
        if len(hits) > MAX_FOCUS_LINES:
            half = MAX_FOCUS_LINES // 2
            hits = hits[:half] + hits[-half:]
        keep |= set(hits)
        out, gap = [], 0
        for i, ln in enumerate(command):
            if i in keep:
                if gap:
                    out.append(f"… {gap} lines left out …")
                    left += gap
                    gap = 0
                out.append(ln)
            else:
                gap += 1
        command = out
    text = "\n".join(command)
    if len(text) > MAX_CHARS:
        text = _cut_chars(text, focus)
    return text, left


def _cut_chars(text: str, focus) -> str:
    """`text` cut to MAX_CHARS: its start and end, and a window around the first focus word."""
    third = MAX_CHARS // 3
    hit = next((m for w in focus for m in [re.search(rf"(?<![\w-]){re.escape(w)}(?![\w-])", text, re.I)] if m), None)
    if hit is None or hit.start() < third or hit.start() > len(text) - third:
        return f"{text[:third * 3 // 2]}\n… {len(text) - third * 3} characters left out …\n{text[-third * 3 // 2:]}"
    lo = max(third, hit.start() - third // 2)
    hi = min(len(text) - third, lo + third)
    return (f"{text[:third]}\n… {lo - third} characters left out …\n{text[lo:hi]}\n"
            f"… {len(text) - third - hi} characters left out …\n{text[-third:]}")


def _squash(text: str) -> str:
    return "".join((text or "").split())


def _the_one(candidates, visible: str) -> Optional[str]:
    """The one distinct candidate command holding `visible` (whitespace ignored); None for none or several."""
    if isinstance(candidates, str):
        candidates = [candidates]
    seen = {}
    for c in candidates or []:
        if isinstance(c, str) and _squash(visible) in _squash(c):
            seen.setdefault(_squash(c), c)
    return next(iter(seen.values())) if len(seen) == 1 else None


def card_text(screen: Optional[str], history=None, redact=None, command=None) -> Optional[str]:
    """The card body for a command dialog: the command in a code block, the reason, the question;
    None when `screen` is no command dialog. When the dialog's top is cut, `command` (a callable
    returning the CLI's candidate full commands) is used when exactly one holds the visible text, else `history` (a longer capture) if it shows the top. `redact` is applied to the
    whole text; without one nothing is shown."""
    got = read(screen)
    if got is None or redact is None:
        return None
    lines = got["command"]
    if got["missing"] and command is not None:
        full = _the_one(command(), "".join(lines))
        if full:
            lines, got["missing"] = full.splitlines() or lines, ""
    if got["missing"].startswith("The top of") and history is not None:
        longer = read(history())
        if longer is not None and not longer["missing"] and _squash("".join(lines)) in _squash("".join(longer["command"])):
            lines, got["missing"] = longer["command"], ""
    text, _ = shorten(lines, focus_words(got["reason"], lines))
    fence = _fence(text)
    parts = [f"{fence}\n{text}\n{fence}"]
    if got["missing"]:
        parts.insert(0, got["missing"])
    if got["reason"]:
        parts.append(got["reason"])
    parts.append(got["question"])
    return redact("\n\n".join(parts))
