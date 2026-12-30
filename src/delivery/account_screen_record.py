"""A local-only copy of the drawn "belongs to another account" screen, with every name replaced.

Nobody has recorded the real screen: the fixtures are drawings. So when the monitor sees it, covered or
refused, one copy of the drawn block (title down to the key hint) is kept under
the workspace's `account-screens` state folder, with the pane width, the Claude Code version and what the parser
decided. Addresses and organisation names become letters of the same width (one letter per distinct name, so
two accounts stay two), spaces and punctuation stay, so the wrapping is kept. A line that is not a known line
of the screen keeps only its shape. One file per distinct drawing (the row marker is ignored when deciding that), at
most KEEP of them, the oldest dropped. Accents and vowel signs are dropped, their base letters masked. It is never put in a card, a room, the relay or a PR. Never raises.
"""
import hashlib
import json
import os
import re
import time
import unicodedata
from pathlib import Path
from typing import List, Optional

from delivery import session_account_gate as sag

KEEP = 6
FOLDER = "account-screens"
_ADDRESS = re.compile(r"[^\s()@?,…]+@[^\s()?,…]*")
_PERSONAL = "'s Organization"
# The screen's own fixed text, and nothing else: everything not in this list is masked, on every line.
KNOWN_PHRASES = (
    "This session belongs to another account", "Started as", "Logged in as", "another account",
    "This session belongs to another organization", "another organization", "organization",
    "Copy this session to", "Continue this session as", "Exit Claude Code", "Change login", "Copy to", "and continue",
    "Continue, and don't ask again for", "Continue", "Go Back",
    "Enter to confirm", "Esc to exit", "Esc to cancel",
    "Continuing this conversation in a new account shares its history, including the files that Claude read, with that",
    "Continuing this conversation under", "account", "You won't be asked again about sessions started as",
    "You won't be asked again for", "while you're logged in as",
)
_PHRASES = re.compile(r"(?<![^\W_])(?:" + "|".join(re.escape(p) for p in sorted(KNOWN_PHRASES, key=len, reverse=True)) + r")(?![^\W_])")


_ENCLOSING = ("CIRCLED", "SQUARED", "SQUARE ", "PARENTHESIZED", "REGIONAL INDICATOR")


def _spells(ch: str) -> bool:
    """Whether `ch` is a letter or digit, or an enclosed, squared or parenthesised form of one (circled kana and
    hangul, squared words, flag letters): by its Unicode name, then whether it normalises to a letter or is named one."""
    if ch.isalnum():
        return True
    name = unicodedata.name(ch, "")
    if not any(word in name for word in _ENCLOSING):
        return False
    return any(c.isalnum() for c in unicodedata.normalize("NFKC", ch)) or "LETTER" in name


def _letters(text: str, letter: str) -> str:
    """`text` with each letter or digit replaced by `letter` (two for a wide character), everything else kept."""
    out = []
    for ch in text:
        if unicodedata.category(ch)[0] == "M":
            continue  # an accent or a vowel sign has no width of its own: dropped, the base letter is masked
        if _spells(ch):
            out.append(letter * (2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1))
        else:
            out.append(ch)
    return "".join(out)


class _Names:
    def __init__(self):
        self.addresses, self.orgs = {}, {}

    def address(self, text: str) -> str:
        k = self.addresses.setdefault(text.lower(), len(self.addresses))
        return _letters(text, "abcdefghijklmnop"[k % 16])

    def org(self, text: str) -> str:
        if text.endswith(_PERSONAL) and _ADDRESS.fullmatch(text[: -len(_PERSONAL)]):
            return self.address(text[: -len(_PERSONAL)]) + _PERSONAL
        k = self.orgs.setdefault(text.lower(), len(self.orgs))
        return _letters(text, "ABCDEFGHIJKLMNOP"[k % 16])


def _group_end(text: str, start: int) -> Optional[int]:
    """The index just past the parenthesis that closes the one opening at `start`, None when unclosed."""
    depth = 0
    for i in range(start, len(text)):
        depth += (text[i] == "(") - (text[i] == ")")
        if depth == 0:
            return i + 1
    return None


def _readable(raw: str) -> str:
    """`raw` with every letter and digit masked except inside an exact known phrase."""
    out, pos = [], 0
    for m in _PHRASES.finditer(raw):
        out += [_letters(raw[pos:m.start()], "x"), m.group(0)]
        pos = m.end()
    out.append(_letters(raw[pos:], "x"))
    return "".join(out)


def mask_line(line: str, names: _Names) -> str:
    """One line with every address and organisation masked by name and everything else masked unless it is
    an exact known phrase of the screen, so a line nobody foresaw keeps only its shape."""
    out, pos = [], 0
    while True:
        m = _ADDRESS.search(line, pos)  # from where the last name ended: an address inside an organisation is not asked twice
        if m is None:
            break
        out += [_readable(line[pos:m.start()]), names.address(m.group(0))]
        pos = m.end()
        if line.startswith(" (", pos):
            end = _group_end(line, pos + 1)
            inner = line[pos + 2:] if end is None else line[pos + 2:end - 1]  # cut or wrapped: the rest is the name
            out += [" (", names.org(inner)] + ([")"] if end is not None else [])
            pos = len(line) if end is None else end
    out.append(_readable(line[pos:]))
    return "".join(out)


def block(text: str) -> List[str]:
    """The screen's lines, from its last title to the key hint under it ([] when there is no title)."""
    lines = [sag._SGR.sub("", ln).rstrip() for ln in (text or "").splitlines()]
    titles = [i for i, ln in enumerate(lines) if sag.SIGNATURE.search(ln)]
    if not titles:
        return []
    top = titles[-1]
    end = next((j for j in range(top + 1, min(len(lines), top + 24)) if sag._HINT.search(lines[j])), None)
    return lines[top:(end + 1) if end is not None else min(len(lines), top + 24)]


def mask(text: str) -> List[str]:
    names = _Names()
    return [mask_line(ln, names) for ln in block(text)]


def record(workspace, text: str, *, width, version, decided: str, now: Optional[float] = None) -> Optional[Path]:
    """Keep the masked block unless this drawing is already kept; the path written, else None. `width` and
    `version` are values or callables, asked only when a file is to be written."""
    try:
        lines = mask(text)
        if not lines:
            return None
        key = hashlib.sha256(json.dumps([re.sub(r"[❯›]", " ", ln) for ln in lines]).encode()).hexdigest()[:16]  # the selection marker is not a new drawing
        from workspace_default import status_path, write_status
        folder = status_path(FOLDER, Path(workspace))
        path = folder / f"{key}.json"
        if path.exists():
            return None
        ask = lambda v: v() if callable(v) else v  # noqa: E731
        write_status(f"{FOLDER}/{key}.json", {"screen": lines, "width": ask(width), "claude_code": ask(version),
                                              "decided": decided, "at": int(time.time() if now is None else now)}, Path(workspace))
        os.chmod(folder, 0o700)  # the files are 0600 (mkstemp); the folder is the owner's too
        files = sorted(folder.glob("*.json"), key=lambda p: (p.stat().st_mtime, p.name))
        for old in files[:-KEEP]:
            old.unlink(missing_ok=True)
        return path
    except Exception:  # noqa: BLE001 - a record that cannot be kept never takes down the monitor
        return None
