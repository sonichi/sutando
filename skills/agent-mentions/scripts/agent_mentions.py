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


def prose(text: str) -> str:
    """The body without quoted lines, fenced code, inline code, URLs and mxids."""
    kept, fence = [], None
    for line in text.splitlines():
        m = _FENCE.match(line)
        if fence:
            if m and m.group(1) == fence:
                fence = None
            continue
        if m:
            fence = m.group(1)
            continue
        if not line.lstrip().startswith(">"):
            kept.append(line)
    out = _INLINE.sub(" ", "\n".join(kept))
    return _MXID.sub(" ", _URL.sub(" ", out))


ADDRESS_PHRASES = ("ask", "ping", "tell", "over to", "hand to", "handing to", "handed to", "needs", "please")
_AFTER_PHRASE = re.compile(r"\b(?:" + "|".join(p.replace(" ", r"\s+") for p in ADDRESS_PHRASES)
                           + r")[ \t]*:?[ \t]+$", re.I)
NEGATIONS = ("not", "n't", "never", "no need to", "without")
_NEGATED = re.compile(r"(?:" + "|".join(re.escape(n) if n == "n't" else r"\b" + n.replace(" ", r"\s+") for n in NEGATIONS)
                      + r")[ \t]+(?:(?:need|have|want|going)[ \t]+to[ \t]+|to[ \t]+)?$", re.I)
_FOR_TO = (re.compile(r"\bfor[ \t]+$", re.I), re.compile(r"^[ \t]+to\b", re.I))
_SENTENCE_START = re.compile(r"(?:^|\n|[.!?][ \t]+)[ \t>*_-]*$")
_VOCATIVE = re.compile(r"^[ \t]?[,:](?!\w)")


def _pattern(tokens: tuple) -> "re.Pattern":
    body = r"[ \t._-]*".join(re.escape(t) for t in tokens)
    return re.compile(r"(?<![\w.-])(?P<at>@)?(?P<name>" + body + r")(?![\w@]|[-.:]\w)", re.I)


def _addressed(scan: str, m: "re.Match") -> bool:
    """A fixed set of syntactic positions: `@Name`, `Name,`/`Name:` opening a sentence or line,
    or the name right after an address phrase (ADDRESS_PHRASES, `for Name to`)."""
    before, after = scan[:m.start()], scan[m.end():]
    if m.group("at"):
        return True
    if _SENTENCE_START.search(before) and _VOCATIVE.match(after):
        return True
    phrase = _AFTER_PHRASE.search(before)
    if phrase:
        return not _NEGATED.search(before[:phrase.start()].rstrip(" \t") + " ")
    return bool(_FOR_TO[0].search(before) and _FOR_TO[1].match(after))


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


def unmentioned(text: str, table: dict) -> "list[tuple[str, str, bool]]":
    """[(name as written, mxid, addressed)] for each agent named in prose without a real mention."""
    names = enforceable(table)
    scan, found = prose(text), {}
    for tokens in sorted(names, key=lambda t: -len("".join(t))):
        for m in _pattern(tokens).finditer(scan):
            hit = _addressed(scan, m)
            scan = scan[:m.start()] + " " * (m.end() - m.start()) + scan[m.end():]
            name, was = found.get(names[tokens], (m.group("name"), False))
            found[names[tokens]] = (name, was or hit)
    live = mention_text(text)
    return [(name, mxid, hit) for mxid, (name, hit) in found.items() if not _has_mxid(live, mxid)]
