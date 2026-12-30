"""Pure matching for the agent-mentions gate: aliases from mxids and labels, and the names a body uses."""
from __future__ import annotations

import re
from collections import defaultdict

MIN_LETTERS = 3
STOPWORDS = frozenset({
    "the", "and", "for", "you", "bot", "agent", "agents", "team", "user", "owner", "main", "core",
    "pro", "dev", "test", "one", "two", "new", "old", "all", "any", "app", "api", "fast", "blue",
})
_AGENT_LOCALPART = re.compile(r"(?:^|[._-])agent$")
_MXID = re.compile(r"@[\w.=/+-]+:[\w.-]+")
_FENCE = re.compile(r"^\s*(```|~~~)")
_INLINE = re.compile(r"`[^`\n]*`")
_URL = re.compile(r"<?\b(?:https?|ftp)://[^\s>)\]]+>?|\bwww\.[^\s>)\]]+")


def localpart(mxid: str) -> str:
    return mxid.lstrip("@").split(":", 1)[0]


def is_agent_mxid(mxid: str) -> bool:
    return bool(_AGENT_LOCALPART.search(localpart(mxid).lower()))


def _tokens(text: str) -> tuple:
    return tuple(t for t in re.split(r"[^a-z0-9]+", text.lower()) if t)


def _usable(tokens: tuple) -> bool:
    joined = "".join(tokens)
    return sum(c.isalpha() for c in joined) >= MIN_LETTERS and joined not in STOPWORDS


def aliases(mxids, labels=None) -> dict:
    """{mxid: set of token tuples} the body may use for each agent, ambiguity not yet resolved."""
    labels = labels or {}
    bases = {m: _tokens(_AGENT_LOCALPART.sub("", localpart(m).lower())) for m in mxids}
    firsts = defaultdict(int)
    for toks in bases.values():
        if len(toks) > 1:
            firsts[toks[0]] += 1
    out = {}
    for mxid, toks in bases.items():
        forms = {toks}
        if len(toks) > 1 and firsts[toks[0]] >= 2:
            forms.add(toks[1:])
        label = _tokens(labels.get(mxid) or "")
        if label:
            forms.add(label)
        out[mxid] = {f for f in forms if f and _usable(f)}
    return out


def enforceable(table: dict) -> dict:
    """{alias tokens: mxid} for aliases naming exactly one mxid; a shared alias is dropped."""
    owners = defaultdict(set)
    for mxid, forms in table.items():
        for f in forms:
            owners["".join(f)].add(mxid)
    return {f: next(iter(owners["".join(f)])) for forms in table.values() for f in forms
            if len(owners["".join(f)]) == 1}


def _regions(text: str) -> "list[tuple[int, str, bool]]":
    """(offset, line without its terminator, held back) for every `splitlines()` line: fenced code
    with its fences and quoted lines are held back. `prose` and `strip_optouts` both read this, so
    they agree on every line boundary."""
    out, fence, offset = [], None, 0
    for raw in text.splitlines(keepends=True):
        line = raw.rstrip("\r\n\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029")
        m = _FENCE.match(line)
        if fence:
            held = True
            if m and m.group(1) == fence:
                fence = None
        elif m:
            fence, held = m.group(1), True
        else:
            held = line.lstrip().startswith(">")
        out.append((offset, line, held))
        offset += len(raw)
    return out


def _scrub(line: str, repl) -> str:
    """`line` with inline code, URLs and mxids replaced by `repl(match)`: one line at a time, so no
    span reaches over a line separator, whichever one the body uses."""
    for pattern in (_INLINE, _URL, _MXID):
        line = pattern.sub(repl, line)
    return line


def prose(text: str) -> str:
    """The body without quoted lines, fenced code, inline code, URLs and mxids."""
    return "\n".join(_scrub(line, lambda m: " ") for _, line, held in _regions(text) if not held)


def _pattern(tokens: tuple) -> "re.Pattern":
    body = r"[ \t._-]*".join(re.escape(t) for t in tokens)
    return re.compile(r"(?<![\w.-])(?P<at>@)?(?P<name>" + body + r")(?![\w@]|[-.:]\w)", re.I)


def _has_mxid(text: str, mxid: str) -> bool:
    """The full mxid as a token in `text`: no longer localpart or server name around it."""
    return bool(re.search(r"(?<![\w@.=+-])" + re.escape(mxid) + r"(?![\w-]|[.:]\w)", text, re.I))


def mention_text(text: str) -> str:
    """The body without quoted lines, fenced code and inline code; URLs stay, a link target counts."""
    kept, fence = [], None
    for line in text.splitlines():
        m = _FENCE.match(line)
        if fence:
            if m and m.group(1) == fence:
                fence = None
            continue
        if m:
            fence = m.group(1)
        elif not line.lstrip().startswith(">"):
            kept.append(line)
    return _INLINE.sub(" ", "\n".join(kept))


def unmentioned(text: str, table: dict) -> "list[tuple[str, str]]":
    """[(name as written, mxid)] for each agent named in prose, not as `~Name`, without a real mention."""
    names = enforceable(table)
    scan, found = prose(text), {}
    for tokens in sorted(names, key=lambda t: -len("".join(t))):
        for m in _pattern(tokens).finditer(scan):
            before = scan[:m.start()]
            tilde = before.endswith("~") and not before.endswith("~~")
            scan = scan[:m.start()] + " " * (m.end() - m.start()) + scan[m.end():]
            if not tilde:
                found.setdefault(names[tokens], m.group("name"))
    live = mention_text(text)
    return [(name, mxid) for mxid, name in found.items() if not _has_mxid(live, mxid)]


def _mask(text: str) -> str:
    """`text` with the held-back lines, inline code, URLs and mxids blanked, same length and offsets."""
    chars = list(text)
    for offset, line, held in _regions(text):
        chars[offset:offset + len(line)] = " " * len(line) if held else _scrub(line, lambda m: " " * len(m.group(0)))
    return "".join(chars)


def strip_optouts(text: str, table: dict) -> str:
    """`text` without the `~` in front of an agent's name: the marker only tells the gate not to
    count that mention, so it is removed before delivery. Only the exact form `unmentioned` reads as
    an opt-out is touched: not `~~Name~~`, and not a `~` in code, a quote, a URL or before any other word."""
    names, scan, cut = enforceable(table), _mask(text), []
    for tokens in sorted(names, key=lambda t: -len("".join(t))):
        for m in _pattern(tokens).finditer(scan):
            before = scan[:m.start()]
            if before.endswith("~") and not before.endswith("~~"):
                cut.append(m.start() - 1)
            scan = scan[:m.start()] + " " * (m.end() - m.start()) + scan[m.end():]
    for i in sorted(set(cut), reverse=True):
        text = text[:i] + text[i + 1:]
    return text
