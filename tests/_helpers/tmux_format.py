"""The subset of tmux's format language the pane-key fences use, evaluated as the tmux server does.

Covers `#{name}` variables, `#{&&:a,b}`, `#{||:a,b}`, `#{==:a,b}`, `#{!=:a,b}`, `#{m:glob,s}`, and the
pane search `#{C:text}` / `#{C/r:regex}` / `#{C/ri:regex}`: each visible row, trailing blanks dropped,
searched top down; the 1-based row number of the first match, else "0". `#` escapes the next character.
POSIX ERE is evaluated with Python's `re`, which agrees with it on the escaped literals, bracket
expressions, anchors and `*`/`+` that the fences build. Anything else raises, so a fence using syntax
this evaluator does not model fails its test rather than passing on a guess.
"""
from __future__ import annotations

import fnmatch
import re
from typing import Dict, List


class Unsupported(ValueError):
    pass


def _split(body: str) -> List[str]:
    """Top-level comma-separated arguments of a `#{op:...}` body."""
    parts, depth, cur, i = [], 0, [], 0
    while i < len(body):
        c = body[i]
        if c == "#" and i + 1 < len(body):
            if body[i + 1] == "{":
                depth += 1
            cur.append(body[i:i + 2])
            i += 2
            continue
        if c == "}" and depth:
            depth -= 1
        if c == "," and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(c)
        i += 1
    parts.append("".join(cur))
    return parts


def _close(s: str, start: int) -> int:
    """Index of the `}` closing the `#{` whose body starts at `start`."""
    depth, i = 1, start
    while i < len(s):
        if s[i] == "#" and i + 1 < len(s):
            depth += s[i + 1] == "{"
            i += 2
            continue
        if s[i] == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise Unsupported("unterminated #{")


def _truthy(v: str) -> bool:
    return v not in ("", "0")


def _search(lines: List[str], pattern: str, regex: bool, ignore: bool) -> str:
    for n, line in enumerate(lines):
        line = line.rstrip()
        if regex:
            hit = re.search(pattern, line, re.I if ignore else 0)
        else:
            hit = fnmatch.fnmatchcase(line.lower() if ignore else line, f"*{pattern.lower() if ignore else pattern}*")
        if hit:
            return str(n + 1)
    return "0"


def expand(fmt: str, variables: Dict[str, str], lines: List[str]) -> str:
    out, i = [], 0
    while i < len(fmt):
        c = fmt[i]
        if c != "#" or i + 1 >= len(fmt):
            out.append(c)
            i += 1
            continue
        nxt = fmt[i + 1]
        if nxt != "{":
            out.append(nxt)
            i += 2
            continue
        end = _close(fmt, i + 2)
        out.append(_item(fmt[i + 2:end], variables, lines))
        i = end + 1
    return "".join(out)


def _item(body: str, variables: Dict[str, str], lines: List[str]) -> str:
    m = re.match(r"(&&|\|\||==|!=|m|C(?:/[ri]+)?):", body)
    if not m:
        if body not in variables:
            raise Unsupported(f"unknown variable {body!r}")
        return str(variables[body])
    op, rest = m.group(1), body[m.end():]
    if op.startswith("C"):
        flags = op[2:] if "/" in op else ""
        return _search(lines, rest, "r" in flags, "i" in flags)
    args = _split(rest)
    if len(args) != 2:
        raise Unsupported(f"{op} takes two arguments")
    a, b = (expand(x, variables, lines) for x in args)
    if op == "&&":
        return "1" if _truthy(a) and _truthy(b) else "0"
    if op == "||":
        return "1" if _truthy(a) or _truthy(b) else "0"
    if op == "==":
        return "1" if a == b else "0"
    if op == "!=":
        return "1" if a != b else "0"
    return "1" if fnmatch.fnmatchcase(b, a) else "0"


def holds(fmt: str, variables: Dict[str, str], lines: List[str]) -> bool:
    """What `if-shell -F` decides for `fmt` on a pane drawing `lines`."""
    return _truthy(expand(fmt, variables, lines))
