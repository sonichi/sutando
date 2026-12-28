"""The command a Claude Code permission dialog asks about, read from a pane capture.

The card's question line alone ("can't rule out a dangerous removal ... proceed?") gives the
owner nothing to decide on. This takes the dialog's box lines apart: the command, the reason
under the dashed rule, the question. Pure text in, text out; dependency-light so every session
kind that raises a card gets the same reading.
"""
from __future__ import annotations

import re
import unicodedata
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


# A client shows a card's first line and folds the rest behind "Details"; past this length (in the
# UTF-16 units a client counts) it also folds what follows the line's first sentence end.
FIRST_LINE_MAX = 120
# Characters with no ink that Unicode files under letters, marks or symbols.
_BLANK = frozenset("\u034f\u115f\u1160\u17b4\u17b5\u2800\u3164\uffa0") | {chr(c) for c in range(0xFE00, 0xFE10)}
# A client draws such a link as "owner/repo#12" and drops the rest of its path.
_GITHUB_ITEM = re.compile(r"https://github\.com(?=/[^/\s]+/[^/\s]+/(?:pull|issues)/\d)")


def _one_line(lines: list) -> str:
    """The command on one line: a line end shows as "⏎", a character nobody could see as its code."""
    def seen(ch):
        if ch in " \t":
            return " "
        hidden = ch in _BLANK or unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Zs", "Zl", "Zp")
        return f"\\u{{{ord(ch):x}}}" if hidden else ch
    shown = (" ".join("".join(map(seen, ln)).split()) for ln in lines)
    return _GITHUB_ITEM.sub("https://GitHub.com", " ⏎ ".join(ln for ln in shown if ln))


def _clipped(text: str, room: int, focus) -> str:
    """`text` cut to about `room` characters: its start, its end and the first `focus` word."""
    half = room // 2
    hit = next((m for w in focus for m in [re.search(rf"(?<![\w-]){re.escape(w)}(?![\w-])", text, re.I)] if m), None)
    if hit is None or hit.end() <= half or hit.start() >= len(text) - half:
        return f"{text[:half].rstrip()} … {text[len(text) - half:].lstrip()}"
    third = room // 3
    lo = max(third, hit.start() - third // 4)
    return " … ".join(part.strip() for part in (text[:third], text[lo:lo + third], text[len(text) - third:]))


def first_line(lines: list, focus, redact, start_hidden: bool, below_whole: bool, from_record: bool) -> str:
    """The card's first line, all a reader sees before opening "Details": it names what will run, and
    says so when that is cut or its start is not known, and where the whole command is."""
    text = redact(_one_line(lines))

    def line(shown, cut):
        said = ["cut"] if cut else []
        said += ["start hidden"] if start_hidden else []
        said = [", ".join(said)] if said else []
        if said:
            said.append("all below in Details" if below_whole and not start_hidden else "all in the terminal")
        said += ["from the session's record"] if from_record else []
        note = f" ({'; '.join(said)})" if said else ""
        return redact(f"Wants to run{note}: “{'… ' if start_hidden else ''}{shown}”")

    def fits(got):
        return len(got.encode("utf-16-le", "surrogatepass")) // 2 <= FIRST_LINE_MAX
    whole = line(text, False)
    if fits(whole):
        return whole
    room = min(len(text) - 1, FIRST_LINE_MAX)
    while room > 6 and not fits(line(_clipped(text, room, focus), True)):
        room -= 1
    return line(_clipped(text, room, focus), True)


def _squash(text: str) -> str:
    return "".join((text or "").split())


MIN_VISIBLE = 12
RECORD_NOTE = ("The full command is taken from the session's record, not from the screen: "
               "compare it with the screen, which shows only its end.")
_PLACEHOLDER = "[REDACTED]"
_KEYLIKE = re.compile(r"[A-Za-z0-9_+=-]{24,}")


def _the_one(candidates, visible: str):
    """(command, from_record) for the one distinct candidate that ENDS with `visible` (whitespace
    ignored); None for none, several, or too little visible text. A candidate is a command (the
    CLI's own request for this dialog) or a (command, "record") pair (found in transcripts)."""
    sv = _squash(visible)
    if len(sv) < MIN_VISIBLE:
        return None
    seen = {}
    for c in candidates if isinstance(candidates, (list, tuple)) else [candidates]:
        command, origin = (c, "hook") if isinstance(c, str) else (c[0], c[1]) if isinstance(c, tuple) and len(c) == 2 else (None, None)
        if isinstance(command, str) and _squash(command).endswith(sv):
            have = seen.setdefault(_squash(command), [command, set()])
            have[1].add(origin)
    if len(seen) != 1:
        return None
    command, origins = next(iter(seen.values()))
    return command, "hook" not in origins


def _marked(text: str, redacted: str):
    """Index ranges of `text` the redaction changed (the shared start and end are skipped)."""
    import difflib
    lo = 0
    while lo < min(len(text), len(redacted)) and text[lo] == redacted[lo]:
        lo += 1
    hi = 0
    while hi < min(len(text), len(redacted)) - lo and text[-1 - hi] == redacted[-1 - hi]:
        hi += 1
    a, b = text[lo:len(text) - hi], redacted[lo:len(redacted) - hi]
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    return [(lo + i1, lo + i2) for tag, i1, i2, _, _ in sm.get_opcodes() if tag in ("replace", "delete")]


def scrub_lines(lines: list, redact, screen: bool, hidden: bool) -> list:
    """`lines` with secrets blotted out before any cutting. Lines read off the screen may be one
    line wrapped, so a key split over two lines is found on the joined text as well as line by
    line; with the start hidden a key's own prefix may be gone, so long key-like runs go too."""
    flat = "\n".join(lines)
    forms = [flat]
    if screen:
        forms.append("".join(lines))
    mark = [False] * len("".join(lines))
    starts, pos = [], 0
    for ln in lines:
        starts.append(pos)
        pos += len(ln)
    for form in forms:
        where, j = {}, 0
        for i, ch in enumerate(form):
            if ch != "\n":
                where[i] = j
                j += 1
        red = redact(form)
        spans = _marked(form, red) if red != form else []
        for i1, i2 in spans:
            for k in range(i1, i2):
                if k in where:
                    mark[where[k]] = True
        if screen and hidden:
            for m in _KEYLIKE.finditer(form):
                run = m.group(0)
                if any(c.isdigit() for c in run) and any(c.isalpha() for c in run):
                    for k in range(m.start(), m.end()):
                        mark[where[k]] = True
    out = []
    for n, ln in enumerate(lines):
        buf, run = [], False
        for k, ch in enumerate(ln):
            if mark[starts[n] + k]:
                if not run:
                    buf.append(_PLACEHOLDER)
                run = True
            else:
                buf.append(ch)
                run = False
        out.append("".join(buf))
    return out


def card_text(screen: Optional[str], history=None, redact=None, command=None) -> Optional[str]:
    """The card body for a command dialog: one line naming the command (`first_line`), the command
    in a code block, the reason, the question; None when `screen` is no command dialog. When the
    dialog's top is cut, the full command comes from `command` (a callable returning candidates, see `_the_one`) only when exactly one
    candidate ENDS with the visible text, and the card says when that came from a transcript;
    else from `history` (a longer capture) when it shows the top; else the screen text with a
    warning. Secrets are blotted out of every line before any cutting; `redact` is also applied
    to the whole text, and without one nothing is shown."""
    got = read(screen)
    if got is None or redact is None:
        return None
    lines, note, screen_lines = got["command"], "", True
    if got["missing"] and command is not None:
        found = _the_one(command(), "".join(lines))
        if found:
            lines, screen_lines = found[0].splitlines() or lines, False
            note = RECORD_NOTE if found[1] else ""
            got["missing"] = ""
    if got["missing"].startswith("The top of") and history is not None:
        longer = read(history())
        if longer is not None and not longer["missing"] and _squash("".join(longer["command"])).endswith(_squash("".join(lines))):
            lines, got["missing"] = longer["command"], ""
    lines = scrub_lines(lines, redact, screen_lines, bool(got["missing"]))
    focus = focus_words(got["reason"], lines)
    text, _ = shorten(lines, focus)
    fence = _fence(text)
    parts = [first_line(lines, focus, redact, bool(got["missing"]), text == "\n".join(lines), bool(note))]
    parts += [line for line in (note, got["missing"]) if line]
    parts.append(f"{fence}\n{text}\n{fence}")
    if got["reason"]:
        parts.append(got["reason"])
    parts.append(got["question"])
    return redact("\n\n".join(parts))
