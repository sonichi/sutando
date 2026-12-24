"""The checks a script-style Python suite names, for flaky_key.scenarios(). Standard library only.

Such a suite has no test function per check: it calls its own reporter, `check("title", condition)`,
which prints `ok` or `FAIL` and the title. The reporter is a function defined in the file whose
print puts such a verdict before one of its parameters; that parameter's argument is the title.
A name is never guessed: a reporter from another file, or a title held in a variable, gives none.
"""
from __future__ import annotations

import ast
import functools
import re

from shell_scenarios import check_extent, listed_checks, title_of

_VERDICT = re.compile(r"(?<![\w-])(?:(ok|OK|PASS|PASSED|✓|✅)|(not ok|FAIL|FAILED|✖|✗|❌))(?![\w-])")


def _pieces(node) -> list:
    """What an expression prints, in order: ("text", s), ("name", id), or ("var", "") for the rest."""
    if isinstance(node, ast.Constant):
        return [("text", node.value)] if isinstance(node.value, str) else [("var", "")]
    if isinstance(node, ast.JoinedStr):
        return [p for v in node.values for p in _pieces(v)]
    if isinstance(node, ast.FormattedValue):
        return _pieces(node.value)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _pieces(node.left) + _pieces(node.right)
    if isinstance(node, ast.IfExp):
        return _pieces(node.body) + _pieces(node.orelse)
    if isinstance(node, ast.Name):
        return [("name", node.id)]
    return [("var", "")]


def _called(call) -> str:
    f = call.func
    return f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""


def _reporter(function) -> "tuple[int, str, set] | None":
    """(index, name of the title parameter, the verdicts printed before it), or None for no reporter."""
    params = [a.arg for a in function.args.posonlyargs + function.args.args]
    title, says = None, set()
    for call in ast.walk(function):
        if not (isinstance(call, ast.Call) and _called(call) == "print"):
            continue
        seen = set()
        for kind, s in (p for arg in call.args for p in _pieces(arg)):
            if kind == "text":
                seen |= {"pass" if m.group(1) else "fail" for m in _VERDICT.finditer(s)}
            elif kind == "name" and s in params and seen:
                if title not in (None, s):
                    return None  # two prints name two parameters: which is the title is a guess
                title, says = s, says | seen
                break
    return None if title is None else (params.index(title), title, says)


@functools.lru_cache(maxsize=8)
def _checks(text: str) -> tuple:
    """((title, start, end, "pass"/"fail"/"both"), ...) for each check the suite reports, in file order."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return ()
    functions = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    reporters = {f.name: r for f in functions if not f.name.startswith("test") and (r := _reporter(f))}
    if not reporters:
        return ()
    inside = {id(n) for f in functions if f.name in reporters for n in ast.walk(f)}
    starts = [0]
    for line in text.split("\n"):
        starts.append(starts[-1] + len(line) + 1)
    out = []
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call) or _called(call) not in reporters or id(call) in inside:
            continue
        at, name, says = reporters[_called(call)]
        # `self.check("title")` passes one argument fewer than the method takes.
        at -= isinstance(call.func, ast.Attribute)
        given = next((k.value for k in call.keywords if k.arg == name),
                     call.args[at] if 0 <= at < len(call.args) else None)
        if given is None:
            continue
        title = title_of([("text", s) if kind == "text" else ("var", s) for kind, s in _pieces(given)])
        if title:
            verdict = "both" if len(says) == 2 else next(iter(says))
            out.append((title, starts[call.lineno - 1], starts[call.end_lineno] - 1, verdict))
    return tuple(sorted(out, key=lambda c: c[1]))


def python_checks(text: str) -> list:
    """(title, offset of its line) per check a script-style Python suite names; [] for any other file."""
    return listed_checks(_checks(text or ""))


def python_check_extent(text: str, title: str) -> "tuple[int, int]":
    """1-based (first, last) lines of the check `title`, by shell_extent's rule."""
    return check_extent(text, _checks(text), title)
