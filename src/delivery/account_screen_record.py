"""A local-only copy of the drawn "belongs to another account" screen, with every name replaced.

Nobody has recorded the real screen: the fixtures are drawings. So when the monitor sees it, covered or
refused, one copy of the drawn block (title down to the key hint) is kept under
the workspace's `account-screens` state folder, with the pane width, the Claude Code version and what the parser
decided. Addresses and organisation names become letters of the same width (one letter per distinct name, so
two accounts stay two), spaces and punctuation stay, so the wrapping is kept. A line that is not a known line
of the screen keeps only its shape. One file per distinct drawing, at most KEEP of them, the oldest dropped.
It is never put in a card, a room, the relay or a PR. Never raises.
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
_KNOWN = re.compile(
    r"^(?:This session belongs to another account|Started as\b|Logged in as\b|Copy this session to\b|Continue this session as\b|"
    r"(?:[❯›]\s*)?(?:Exit Claude Code|Change login|Copy to .* and continue|Continue, and don't ask again for .*|Continue|Go Back)$|"
    r"Enter to confirm\b|Continuing this conversation\b|account\.$|You won't be asked again\b)")
_PLAIN_START = ("another account",)
# What may follow the last account on a line of the screen; any other tail is text that is not the screen's.
_TAIL = re.compile(r"\s*(?:and continue)?[?.]?\s*")


def _letters(text: str, letter: str) -> str:
    """`text` with each letter or digit replaced by `letter` (two for a wide character), everything else kept."""
    out = []
    for ch in text:
        if ch.isalnum():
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


def mask_line(line: str, names: _Names) -> str:
    """One known line with its addresses and organisations masked; any other line keeps only its shape."""
    clean = sag._clean(line)
    start = clean.lstrip("❯› ").strip()
    if not _KNOWN.match(start):
        return _letters(line, "x")
    out, pos = [], 0
    for m in _ADDRESS.finditer(line):
        out.append(line[pos:m.start()])
        out.append(names.address(m.group(0)))
        pos = m.end()
        if line.startswith(" (", pos):
            end = _group_end(line, pos + 1)
            if end is None:  # cut or wrapped: the rest of the line is the name
                out.append(" (" + names.org(line[pos + 2:]))
                pos = len(line)
            else:
                out.append(" (" + names.org(line[pos + 2:end - 1]) + ")")
                pos = end
    tail = line[pos:]
    out.append(tail if not _ADDRESS.search(line) or _TAIL.fullmatch(tail) else _letters(tail, "x"))
    text = "".join(out)
    m = re.match(r"^(\s*(?:[│┃║|]\s*)?Started as\s+)(.*)$", text)
    if m and not _ADDRESS.search(line) and m.group(2).strip().lower() not in _PLAIN_START:
        text = m.group(1) + _letters(m.group(2), "x")
    return text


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
        key = hashlib.sha256(json.dumps(lines).encode()).hexdigest()[:16]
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
