"""The checks a shell test suite names, for flaky_key.scenarios(). Standard library only.

A shell suite has no test declaration: a check is the call that reports it, `check $? "title"` or
`ok "title"` / `bad "title"`. Which argument is the title comes from the suite's own reporter: a
function defined in the file that prints `ok`, `PASS` or `FAIL` followed by one of its arguments. A
check printed directly (`echo "  FAIL: title"`) counts too. A name is never guessed: a reporter from
another file, a title with too little fixed text and a file that can't be read as shell give none.

A title is what the source says, with each part the shell fills in (`${elapsed}`, `$(count)`) shown
as VARIABLE, so one check keeps one name from run to run.
"""
from __future__ import annotations

import functools
import re
from typing import Optional

VARIABLE = "…"
MIN_FIXED = 8  # letters and digits a title with a variable part must keep: `$1` alone names nothing

_SHEBANG = re.compile(r"#![^\n]*\b(?:ba|da|z|k)?sh\b")
_FUNCTION = re.compile(r"(?:function[ \t]+)?([A-Za-z_][\w-]*)[ \t]*\(\)\s*(?=[{(])")
_NAME = re.compile(r"[A-Za-z_]\w*|[0-9@*#?$!-]")
_HEREDOC = re.compile(r"<<(-?)[ \t]*(['\"]?)([\w.-]+)\2")
_ASSIGN = re.compile(r"[A-Za-z_]\w*\+?=")
_OPENS = {"!", "{", "if", "then", "elif", "else", "while", "until", "do", "time"}
_VERDICT = re.compile(r"\s*(?:(ok|OK|PASS|✓)|(not ok|FAIL|FAILED|✖|✗))(?![\w-])[ \t]*(?::|-(?=[ \t]))?[ \t]*")


class Unreadable(Exception):
    """The file doesn't lex as shell (a quote or an expansion never closes)."""


class Word:
    """One shell word: its span and its parts, ("text", s) or ("var", source of the expansion)."""

    def __init__(self, start: int):
        self.start, self.end, self.parts, self.quoted = start, start, [], False

    def add(self, kind: str, s: str) -> None:
        if kind == "text" and self.parts and self.parts[-1][0] == "text":
            self.parts[-1] = ("text", self.parts[-1][1] + s)
        else:
            self.parts.append((kind, s))

    def plain(self) -> Optional[str]:
        """The word's text when it is an unquoted literal, as a command name or a keyword is."""
        return "".join(s for _, s in self.parts) if not self.quoted and all(k == "text" for k, _ in self.parts) else None


class Command:
    """A simple command: its words, and the innermost function whose body holds it."""

    def __init__(self, words: list, function: Optional[int]):
        self.words, self.function = words, function


def _past(text: str, i: int, close: str) -> int:
    """The index just past the `close` that ends the expansion whose inside starts at text[i]."""
    pairs = {")": "(", "}": "{"}
    depth, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == "\\":
            i += 2
        elif c == "'" and close != '"':
            i = _find(text, "'", i + 1) + 1
        elif c == '"':
            i = _past_double(text, i + 1)
        elif text.startswith(("$(", "${"), i):
            i = _past(text, i + 2, ")" if text[i + 1] == "(" else "}")
        elif c == "`":
            i = _find(text, "`", i + 1) + 1
        elif c == pairs[close]:
            depth, i = depth + 1, i + 1
        elif c == close:
            if depth == 0:
                return i + 1
            depth, i = depth - 1, i + 1
        else:
            i += 1
    raise Unreadable


def _find(text: str, c: str, i: int) -> int:
    at = text.find(c, i)
    if at < 0:
        raise Unreadable
    return at


def _past_double(text: str, i: int) -> int:
    return _double(text, i, None)


def _double(text: str, i: int, word: Optional[Word]) -> int:
    """Read a double-quoted string from just past its opening quote; the index past the closing one."""
    n = len(text)
    while i < n and text[i] != '"':
        if text[i] == "\\" and i + 1 < n:
            if word is not None and text[i + 1] != "\n":
                word.add("text", text[i + 1] if text[i + 1] in '"\\$`' else text[i:i + 2])
            i += 2
            continue
        end = _expansion(text, i)
        if word is not None:
            word.add(*(("var", text[i:end]) if end > i else ("text", text[i])))
        i = max(end, i + 1)
    if i >= n:
        raise Unreadable
    return i + 1


def _expansion(text: str, i: int) -> int:
    """The index past the `$x`, `${...}`, `$(...)` or backquoted expansion at text[i], or i."""
    if text[i] == "`":
        return _find(text, "`", i + 1) + 1
    if text[i] != "$":
        return i
    if text.startswith(("$(", "${"), i):
        return _past(text, i + 2, ")" if text[i + 1] == "(" else "}")
    m = _NAME.match(text, i + 1)
    return m.end() if m else i


def _word(text: str, i: int) -> Word:
    w, n = Word(i), len(text)
    while i < n and text[i] not in " \t\n;&|()<>":
        c = text[i]
        if c == "\\":
            if text[i + 1:i + 2] != "\n":
                w.add("text", text[i + 1:i + 2])
            i += 2
        elif c == "'" or text.startswith("$'", i):
            start = i + (2 if c == "$" else 1)
            end, w.quoted = _find(text, "'", start), True
            w.add("text", text[start:end])
            i = end + 1
        elif c == '"':
            w.quoted = True
            i = _double(text, i + 1, w)
        else:
            end = _expansion(text, i)
            w.add(*(("var", text[i:end]) if end > i else ("text", c)))
            i = max(end, i + 1)
    w.end = i
    return w


def _commands(text: str) -> "tuple[list, list]":
    """(every simple command in file order, the name of each function defined, by its index)."""
    out, functions, words, docs = [], [], [], []
    stack, body, i, n = [], None, 0, len(text)  # stack: the function each open "{" belongs to

    def flush():
        if words:
            inside = next((f for f in reversed(stack) if f is not None), None)
            out.append(Command(list(words), inside))
            words.clear()

    while i < n:
        c = text[i]
        if c == "\n":
            flush()
            i += 1
            for strip, tag in docs:
                while i < n:
                    end = text.find("\n", i)
                    end = n if end < 0 else end
                    line, i = text[i:end], end + 1
                    if (line.lstrip("\t") if strip else line) == tag:
                        break
            docs = []
            continue
        if c in " \t" or text.startswith("\\\n", i):
            i += 1 if c in " \t" else 2
            continue
        if c == "#":
            end = text.find("\n", i)
            i = n if end < 0 else end
            continue
        if text.startswith("<<<", i):
            i += 3
            continue
        doc = _HEREDOC.match(text, i)
        if doc:
            docs.append((bool(doc.group(1)), doc.group(3)))
            i = doc.end()
            continue
        if text.startswith(("<(", ">("), i):  # a process substitution: a word of its own
            i = _past(text, i + 2, ")")
            continue
        if not words:
            fn = _FUNCTION.match(text, i)
            if fn:
                functions.append(fn.group(1))
                body, i = len(functions) - 1, fn.end()
                if text[i] == "(":  # name() ( ... ): read as commands of no function
                    body, i = None, i + 1
                continue
        if c in ";&|()<>":
            if c not in "<>" and not (c == "&" and (text[i - 1:i] in "<>" or text[i + 1:i + 2] == ">")):
                flush()
            i += 1
            continue
        w = _word(text, i)
        i = w.end
        plain = w.plain()
        if not words and plain == "{":
            stack.append(body)
            body = None
        elif not words and plain == "}":
            if stack:
                stack.pop()
        elif words or plain not in _OPENS:
            words.append(w)
    flush()
    return out, functions


def _call(command: Command) -> list:
    """The command's words from its name on, its leading `X=y` assignments dropped."""
    k = 0
    while k < len(command.words) and command.words[k].parts and command.words[k].parts[0][0] == "text" \
            and _ASSIGN.match(command.words[k].parts[0][1]):
        k += 1
    return command.words[k:]


def _printed(words: list) -> list:
    """The parts an `echo` or `printf` command prints, or [] for another command. printf's `%s` and the
    like stand for its next argument."""
    name = words[0].plain() if words else None
    if name == "echo":
        rest = words[1:]
        while rest and re.fullmatch(r"-[neE]+", rest[0].plain() or ""):
            rest = rest[1:]
        return [p for k, w in enumerate(rest) for p in ([("text", " ")] if k else []) + w.parts]
    if name != "printf" or len(words) < 2:
        return []
    args, out = list(words[2:]), []
    for kind, s in words[1].parts:
        if kind == "var":
            out.append((kind, s))
            continue
        for k, piece in enumerate(re.split(r"%[-+ #0-9.*]*[a-zA-Z]", s)):
            if k:
                out += args.pop(0).parts if args else []
            out.append(("text", piece.replace("\\n", "").replace("\\t", " ")))
    return out


def _after_verdict(parts: list) -> "tuple[list, str]":
    """(the parts printed after a leading ok/PASS/FAIL, "pass", "fail" or "" when there is none)."""
    parts = [p for p in parts if p[1]]
    if not parts or parts[0][0] != "text":
        return [], ""
    m = _VERDICT.match(parts[0][1])
    if not m or (m.end() == len(parts[0][1]) and len(parts) == 1):
        return [], ""
    rest = parts[0][1][m.end():]
    return ([("text", rest)] if rest else []) + parts[1:], "pass" if m.group(1) else "fail"


def _reporters(commands: list, functions: list) -> dict:
    """{function: (its title's argument number, {"pass", "fail"})} for the functions that print a
    verdict and then one of their arguments, themselves or through another such function. A name
    defined twice, or one whose verdicts take their title from different arguments, reports nothing."""
    known: dict = {}
    for _ in range(3):  # a check() over ok() over say(): deeper nesting is not read
        found = {name: _reporter(commands, k, known) for k, name in enumerate(functions)
                 if functions.count(name) == 1}
        found = {name: value for name, value in found.items() if value}
        if found == known:
            break
        known = found
    return known


def _reporter(commands: list, index: int, known: dict) -> Optional[tuple]:
    shifted, local, at, says = 0, {}, set(), set()
    for command in commands:
        if command.function != index:
            continue
        words = _call(command)
        name = words[0].plain() if words else None
        assigned = words[1:] if name in ("local", "declare", "typeset", "readonly") \
            else command.words[:len(command.words) - len(words)]
        if name == "shift":
            count = words[1].plain() if len(words) > 1 else "1"
            shifted = shifted + int(count) if (count or "").isdigit() else 10_000
        for w in assigned:
            m = _ASSIGN.match(w.parts[0][1]) if w.parts and w.parts[0][0] == "text" else None
            if m:
                value = [p for p in [("text", w.parts[0][1][m.end():])] + w.parts[1:] if p[1]]
                local[m.group()[:-1]] = _argument(value[0], {}, shifted) if len(value) == 1 else None
        if name in known:
            place, verdicts = known[name]
            title = words[place].parts if place < len(words) else []
        else:
            title, verdict = _after_verdict(_printed(words))
            verdicts = {verdict} if verdict else set()
        if verdicts and title and title[0][0] == "var":
            number = _argument(title[0], local, shifted)
            if number:
                at.add(number)
                says |= verdicts
    return (at.pop(), says) if len(at) == 1 else None


def _argument(part: tuple, local: dict, shifted: int) -> Optional[int]:
    """The caller's argument number an expansion stands for: `$2`, `${2}`, `${2:-}`, or a local of it."""
    m = re.fullmatch(r"\$(?:(\w+)|\{(\w+)(?::?-[^}]*)?\})", part[1]) if part[0] == "var" else None
    if not m:
        return None
    name = m.group(1) or m.group(2)
    return int(name) + shifted if name.isdigit() and name != "0" else local.get(name)


def title_of(parts: list) -> str:
    """The parts as one title, or "" when they span lines or keep too little fixed text."""
    title = re.sub(f"{VARIABLE}+", VARIABLE, "".join(s if k == "text" else VARIABLE for k, s in parts)).strip()
    fixed = re.sub(r"\W", "", title.replace(VARIABLE, ""))
    if "\n" in title or not re.search("[^\\W\\d_]{2}", fixed) or (VARIABLE in title and len(fixed) < MIN_FIXED):
        return ""
    return title


def _line(text: str, pos: int) -> int:
    return text.count("\n", 0, pos)


@functools.lru_cache(maxsize=8)
def _parsed(text: str) -> "Optional[tuple[list, list]]":
    """`_commands(text)`, or None for a shell suite that can't be read; no commands for any other file."""
    if not _SHEBANG.match(text):
        return [], []
    try:
        return _commands(text)
    except (Unreadable, IndexError, RecursionError):
        return None


def unreadable(text: str) -> bool:
    """Whether this is a shell suite whose checks can't be read: it may have some, unlike a file that
    lists none, so a caller that needs them all must not take the empty list for an answer."""
    return _parsed(text or "") is None


@functools.lru_cache(maxsize=8)
def _checks(text: str) -> tuple:
    """((title, start, end, "pass"/"fail"/"both"), ...) for each check the suite reports, in file order."""
    commands, functions = _parsed(text) or ([], [])
    reporters, out = _reporters(commands, functions), []
    for command in commands:
        words = _call(command)
        if command.function is not None and functions[command.function] in reporters:
            continue  # the reporter's own words
        reporter = reporters.get(words[0].plain() or "") if words else None
        if reporter:
            at, says = reporter
            parts, verdict = (words[at].parts if at < len(words) else []), "both" if len(says) == 2 else next(iter(says))
        else:
            parts, verdict = _after_verdict(_printed(words))
            if not re.match(r"[\w\"'`(.\-/]", "".join(s for k, s in parts if k == "text")[:1] or ""):
                continue  # `FAIL — 2 failed`: the suite's own summary, not a check
        title = title_of(parts)
        if title:
            out.append((title, words[0].start, words[-1].end, verdict))
    return tuple(out)


def shell_scenarios(text: str) -> list:
    """(title, offset) per check a shell suite names; [] for a file with no shell shebang. One check
    reported by an `ok` in one branch and a `bad` in others is one scenario, at its first line; a
    title that can pass in two places is listed twice, so nobody is named for it."""
    return listed_checks(_checks(text or ""))


def listed_checks(checks: tuple) -> list:
    """The rule above, over ((title, start, end, verdict), ...)."""
    passes = {}
    for title, _, _, verdict in checks:
        passes[title] = passes.get(title, 0) + (verdict != "fail")
    out, seen = [], set()
    for title, start, _, verdict in checks:
        if passes[title] <= 1 and title in seen:
            continue
        if passes[title] <= 1 or verdict != "fail":
            seen.add(title)
            out.append((title, start))
    return out


def shell_extent(text: str, title: str) -> "tuple[int, int]":
    """1-based (first, last) lines of the check `title`: every line that reports it, and the lines
    just above with no blank line between and not part of an earlier check."""
    return check_extent(text, _checks(text), title)


def check_extent(text: str, checks: tuple, title: str) -> "tuple[int, int]":
    """The rule above, over ((title, start, end, verdict), ...)."""
    mine = [(start, end) for t, start, end, _ in checks if t == title]
    first, last = _line(text, mine[0][0]), max(_line(text, end) for _, end in mine)
    floor = max((_line(text, end) + 1 for t, _, end, _ in checks if t != title and end <= mine[0][0]), default=0)
    lines = text.splitlines()
    while first > floor and first > 1 and lines[first - 1].strip():
        first -= 1
    return first + 1, last + 1


def printed_as(title: str, name: str) -> bool:
    """Whether `name` is the title as a run prints it: its fixed text in order, anything for each VARIABLE."""
    first, *rest = title.split(VARIABLE)
    if not rest or "\n" in name or not name.startswith(first):
        return title == name
    at = len(first)
    for piece in rest[:-1]:
        found = name.find(piece, at)
        if found < 0:
            return False
        at = found + len(piece)
    return name.endswith(rest[-1]) and len(name) - len(rest[-1]) >= at


def named_in(title: str, prose: str) -> bool:
    """Whether prose names a title that has a VARIABLE part: its fixed pieces in order on one line,
    ignoring case, a fixed end standing at a word's edge. The earliest fit leaves the most room for
    the next piece, so nothing is tried twice."""
    ends = title.lower().split(VARIABLE)
    pieces = [p for p in ends if p]
    if len(ends) < 2 or not pieces:
        return False
    for line in prose.lower().splitlines():
        at = 0
        for k, piece in enumerate(pieces):
            found = _edge(line, piece, at, k == 0 and bool(ends[0]), k == len(pieces) - 1 and bool(ends[-1]))
            if found < 0:
                break
            at = found + len(piece)
        else:
            return True
    return False


def _edge(line: str, piece: str, at: int, before: bool, after: bool) -> int:
    """The first place `piece` stands in line from `at` on, at a word's edge where asked; else -1."""
    at = line.find(piece, at)
    while at >= 0:
        end = at + len(piece)
        if not (before and at and re.match(r"\w", line[at - 1])) and not (after and re.match(r"\w", line[end:end + 1])):
            return at
        at = line.find(piece, at + 1)
    return -1
