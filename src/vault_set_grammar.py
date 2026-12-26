"""Pure, dependency-free `vault set KEY VALUE` grammar: finds each command, reads its value, or redacts it.

Canonical source for `vault_intercept.py` and the vendored ag2-sparrow copy; no imports beyond `re`/`typing`.

A value is one unquoted word, or anything between quotes (straight, curly, angle or backtick). When it is
neither (more words follow on the line, or a quote is never closed) it cannot be told where the value ends, so
the command has no value and everything it may cover goes with it: the rest of the line, or for a quote never
closed the rest of the message, up to the next command.
"""
from __future__ import annotations

import re
from typing import Callable, NamedTuple, Optional

# White space of any script, and the zero-width characters that are not white space to `re`.
_SP = r"[\s​⁠﻿]"
_NAME = r"[^\s​⁠﻿=]+"
_COMMAND = re.compile(rf"\bvault{_SP}+set{_SP}+", re.IGNORECASE)
# KEY stops at the first space or `=`, so `=` isn't swallowed.
_KEY = re.compile(rf"(?!vault{_SP}+set{_SP})({_NAME})(?:{_SP}*={_SP}*|{_SP}+)", re.IGNORECASE)
_SPLIT = re.compile(rf"{_SP}+")

_DOUBLE, _SINGLE, _BACK = "\"“”„‟«»＂", "'‘’‚‛‹›＇", "`"
_ALIKE = {q: kind for kind in (_DOUBLE, _SINGLE, _BACK) for q in kind}
_STRAIGHT = "\"'`"
_PUNCTUATION = ".,!?;"

# What a cleaned command holds in place of its value; cleaning it again changes nothing.
_CLEANED = re.compile(r"\[(?:vault: |VAULT-|STORED-IN-KEYCHAIN)")
# Who a message is for, a tag, or a list or quote mark: what may stand before a command that opens a line.
_OPENING = re.compile(r"(?:\s|\[[^\]\n]*\]|<@[^>\s]*>|@\S+(?=\s|$)|[/>*_~`\-])*")
_OPENS_A_LINE = re.compile(rf"\n(?:[^\S\n]|\[[^\]\n]*\]|<@[^>\s]*>|@\S+(?=\s|$)|[/>*_~`\-])*(?=vault{_SP}+set{_SP})",
                           re.IGNORECASE)
# A file a bridge names on the message's line; it is no part of a value, and stays.
_ATTACHED = re.compile(r"\[(?:[\w-]+: https?://|(?:File|Photo) attached(?: \([^)\n]*\))?: )[^\]\n]*\]")
# A key file pasted without quotes runs over many lines.
_KEY_BLOCK, _KEY_BLOCK_END = re.compile(r"-----BEGIN "), re.compile(r"-----END [^\n]*")
_WORD = re.compile(r"[^\W\d_]{1,20}(?:['’\-][^\W\d_]{1,20})*[.,!?;:)…\"”]*")


class Command(NamedTuple):
    key: str              # the name as typed; "" when it starts with a quote, so may be part of the value
    value: Optional[str]  # None when the value is neither one word nor one quoted text
    quoted: bool
    mention: bool         # an ordinary sentence that only mentions the command


def _is_mention(text: str, start: int, key: str, rest: str) -> bool:
    """The command stands inside a line, its name is a plain lowercase word, and only plain words follow."""
    before = text[text.rfind("\n", 0, start) + 1:start]
    if _OPENING.fullmatch(before) or not re.fullmatch(r"[a-z]+", key):
        return False
    words = [w for w in _SPLIT.split(rest) if w]
    return all(_WORD.fullmatch(w) and (w[1:] == w[1:].lower() or w == w.upper()) for w in words)


def _closing(text: str, opened: int) -> "tuple[int, int]":
    """(where the quote opened at `opened` closes, or -1; where the search ends without it). A straight quote
    closes with itself, a curly one with any of its kind. A command that opens a later line ends the search."""
    quote = text[opened]
    m = re.compile(f"[{quote if quote in _STRAIGHT else _ALIKE[quote]}]").search(text, opened + 1)
    closed = m.start() if m else len(text)
    if text.find("\n", opened, closed) >= 0:
        later = _OPENS_A_LINE.search(text, opened, closed)
        if later:
            return -1, later.start()
    return (closed if m else -1), closed


def _read(text: str, start: int, key: str, at: int, limit: int) -> "tuple[Command, int]":
    """The command whose value starts at `at`, and where what it covers ends; `limit` is the next command."""
    shown = "" if key[0] in _ALIKE else key
    if text[at] in _ALIKE:
        closed, reach = _closing(text, at)
        if closed < 0:
            return Command(shown, None, True, False), reach
        after = _COMMAND.search(text, closed)
        tail_end = min(i for i in (text.find("\n", closed), after.start() if after else -1, len(text)) if i >= 0)
        tail = text[closed + 1:tail_end]
        alone = not tail or _SPLIT.match(tail) or re.match(rf"[{_PUNCTUATION}](?:{_SP}|$)", tail)
        if alone and shown and not any(c in _ALIKE[text[at]] for c in tail):
            return Command(shown, text[at + 1:closed], True, False), closed + 1
        return Command(shown, None, True, False), tail_end
    line_end = text.find("\n", at, limit)
    line_end = limit if line_end < 0 else line_end
    if _KEY_BLOCK.search(text, at, line_end):
        end = _KEY_BLOCK_END.search(text, at)
        return Command(shown, None, False, False), end.end() if end else len(text)
    rest = _ATTACHED.sub(" ", text[at:line_end])
    words = [w for w in _SPLIT.split(rest) if w]
    mention = _is_mention(text, start, key, rest)
    value = None
    if len(words) == 1 and shown:
        value = words[0][:-1] if len(words[0]) > 1 and words[0][-1] in _PUNCTUATION else words[0]
    return Command(shown, value, False, mention), line_end


def replace_commands(text: str, handle: "Callable[[Command], Optional[str]]") -> str:
    """`text` with each command, and all its value may cover, replaced by what `handle` answers for it; None
    leaves it as it stands. An attached file it covers, and white space at its end, are kept."""
    out, done = [], 0
    m = _COMMAND.search(text)
    while m:
        named = _KEY.match(text, m.end())
        at = named.end() if named else m.end()
        following = _COMMAND.search(text, at)
        if not named or at >= len(text) or (following and following.start() == at):
            m = following
            continue
        limit = following.start() if following else len(text)
        if _CLEANED.match(text, at):
            m = _COMMAND.search(text, at)
            continue
        command, end = _read(text, m.start(), named.group(1), at, limit)
        replacement = handle(command)
        if replacement is not None:
            covered = text[m.start():end]
            files = [] if command.quoted and command.value is not None else _ATTACHED.findall(covered)
            kept = covered[len(covered.rstrip()):]
            out += (text[done:m.start()], " ".join([replacement, *files]), kept)
            done = end
        m = _COMMAND.search(text, end)
    return "".join(out) + text[done:]


def redact_vault_commands(text: str, *, placeholder: str = "[vault: non-owner tier — ignored]") -> str:
    """Scrub vault-set commands from `text` without touching any store."""
    if not text:
        return text
    return replace_commands(
        text, lambda c: None if c.mention else f"vault set {c.key or '[name]'} {placeholder}")
