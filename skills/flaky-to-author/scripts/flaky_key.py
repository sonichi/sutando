"""The identity of a flaky-test tracker issue, shared by the code that files one and the code that checks one.

flaky-to-author.py writes `make_key(repo, file, scenario)` into the issue body, publishes only
`canonical_run()` links and prints the `cite_line()` that names the flake. flaky_gate.py (the
owner-question gate) reads each cited flake with `parse_cites()`, its tracker's key with
`read_key()` and the cited file's other scenarios with `scenario_titles()`, so a question reaches
the owner only about flakes it names exactly. Standard library only.
"""
from __future__ import annotations

import bisect
import json
import re
from typing import Callable, Optional
from urllib.parse import urlsplit

CITE_HINT = "Put each flaky: line on its own line, with nothing after the scenario name"

_KEY = re.compile(r"<!--\s*flaky-key\s+(\{.*?\})\s*-->")
_CITE = re.compile(r"^[ \t]*flaky:[ \t]+([A-Za-z0-9-]+/[A-Za-z0-9._-]+)#([0-9]+)[ \t]+(\S+?)::(.+?)[ \t]*$",
                   re.M)
_PY_TEST = re.compile(r"^[ \t]*(?:async[ \t]+)?(?:def|class)[ \t]+(test\w*|Test\w*)", re.M)
_Q = r"(['\"`])((?:\\.|(?!\1)[^\\\n])+)\1"
# test("t"), it.only("t"), and the table forms test.each([...])("t %s") / test.each`table`("t").
_TITLE_CALL = re.compile(r"\b(?:test|it|describe|suite|context|specify)(?:\.\w+)*\s*"
                         r"(?:\((?:[^()]|\([^()]*\))*\)\s*|`[^`]*`\s*)?\(\s*" + _Q)
_PARAM_ID = re.compile(r"\bid\s*=\s*" + _Q)
_PARAM_IDS = re.compile(r"\bids\s*=\s*\[([^\]]*)\]")
_STRING = re.compile(_Q)
# defineSurface('name', {...}) or defineSurface('name', ident), the object then being `const ident = {`.
_SURFACE_CALL = re.compile(r"\bdefineSurface\s*\(\s*" + _Q + r"\s*,\s*(?:(\{)|([A-Za-z_$][\w$]*)\s*,?\s*\))")
_SPREAD = re.compile(r"\.\.\.\s*([A-Za-z_$][\w$]*)\s*[,}]")
_REGEX_AFTER = set("(,=:[!&|?{};+-*%<>~^\n")
_CONDITIONS = {"if", "while", "for", "with"}
_REGEX_KEYWORDS = {"return", "typeof", "case", "in", "of", "delete", "void", "throw", "new", "else",
                   "do", "instanceof", "yield", "await"}
_OBJECT_KEY = re.compile(r"(?:async\s+)?(?:" + _Q + r"|([A-Za-z_$][\w$]*))\s*[:(,}]")
_RUN_PATH = re.compile(r"^/([A-Za-z0-9-]+)/([A-Za-z0-9._-]+)/actions/runs/([0-9]+)(?:/job/([0-9]+))?/?$")
_RUN_IN_TEXT = re.compile(r"https://github\.com/[A-Za-z0-9-]+/[A-Za-z0-9._-]+/actions/runs/[0-9]+"
                          r"(?:/job/[0-9]+)?[^\s)>\]\"']*")


def make_key(repo: str, file: str, scenario: str) -> str:
    """The hidden marker line naming this tracker's repo, test file and scenario."""
    data = json.dumps({"repo": repo, "file": file, "scenario": scenario}, sort_keys=True)
    data = data.replace("-->", "--\\u003e")  # JSON-equal, and cannot close the HTML comment
    return f"<!-- flaky-key {data} -->"


def read_key(body: str) -> Optional[dict]:
    """The key an issue body carries, or None when it has none or it is malformed."""
    m = _KEY.search(body or "")
    if not m:
        return None
    try:
        data = json.loads(m.group(1))
    except ValueError:
        return None
    if not isinstance(data, dict) or not all(isinstance(data.get(k), str) and data.get(k)
                                             for k in ("repo", "file", "scenario")):
        return None
    return data


def key_matches(key: Optional[dict], repo: str, file: str, scenario: str) -> bool:
    """Exact identity; only the repo compares case-insensitively, as GitHub does."""
    return bool(key) and key["repo"].lower() == repo.lower() and key["file"] == file \
        and key["scenario"] == scenario


def cite_line(repo: str, number: int, file: str, scenario: str) -> str:
    """The line a question carries to name one flake and its tracker."""
    return f"flaky: {repo}#{number} {file}::{scenario}"


def parse_cites(text: str) -> list:
    """{repo, number, file, scenario, line} per `cite_line()` in text, first seen first."""
    out = []
    for m in _CITE.finditer(text or ""):
        cite = {"repo": m.group(1), "number": int(m.group(2)), "file": m.group(3),
                "scenario": m.group(4), "line": m.group(0).strip()}
        if cite not in out:
            out.append(cite)
    return out


def _past_literal(text: str, i: int) -> int:
    """The index just past the string, template, regex literal or comment at text[i]; i if none."""
    if text.startswith("//", i):
        end = text.find("\n", i)
        return len(text) if end < 0 else end
    if text.startswith("/*", i):
        end = text.find("*/", i + 2)
        return len(text) if end < 0 else end + 2
    quote, j = text[i], i + 1
    if quote == "/":
        return _past_regex(text, i)
    if quote not in "'\"`":
        return i
    while j < len(text) and text[j] != quote and (quote == "`" or text[j] != "\n"):
        if text[j] == "\\":
            j += 2
        elif quote == "`" and text.startswith("${", j):
            j = _past_close(text, j + 1)
        else:
            j += 1
    return min(j + 1, len(text))


def _past_close(text: str, i: int) -> int:
    """The index just past the bracket that closes the one at text[i]."""
    depth, j = 0, i
    while j < len(text):
        k = _past_literal(text, j)
        if k != j:
            j = k
            continue
        if text[j] in "([{":
            depth += 1
        elif text[j] in ")]}":
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    return len(text)


def _word_before_paren(text: str, k: int) -> str:
    """The word before the "(" that the ")" at text[k] closes, e.g. "if"; "" when not found."""
    depth, j = 0, k
    while j >= max(0, k - 2000):
        if text[j] in "'\"`":
            j = _open_quote(text, j) - 1
            continue
        depth += {")": 1, "(": -1}.get(text[j], 0)
        if depth == 0:
            return re.search(r"[\w$]*$", text[max(0, j - 12):j].rstrip()).group()
        j -= 1
    return ""


def _open_quote(text: str, j: int) -> int:
    """The offset of the unescaped quote that opens the string whose closing quote is text[j]."""
    p = j - 1
    while p >= 0 and not (text[p] == text[j] and (p == 0 or text[p - 1] != "\\")):
        p -= 1
    return max(p, 0)


def _code_at(text: str) -> "Callable[[int], bool]":
    """A test of whether an offset is code, not inside a string, template, regex or comment."""
    spans, j = [], 0
    while j < len(text):
        k = _past_literal(text, j)
        if k != j:
            spans.append((j, k))
            j = k
        else:
            j += 1
    starts = [a for a, _ in spans]

    def is_code(pos: int) -> bool:
        i = bisect.bisect_right(starts, pos) - 1
        return i < 0 or not spans[i][0] <= pos < spans[i][1]
    return is_code


def _past_regex(text: str, i: int) -> int:
    """The index just past a regex literal starting at text[i], or i when that "/" is division."""
    k = i - 1
    while k >= 0:
        if text[k] in " \t":
            k -= 1
        elif text[k] == "/" and k > 0 and text[k - 1] == "*" and text.rfind("/*", 0, k - 1) >= 0:
            k = text.rfind("/*", 0, k - 1) - 1
        else:
            break
    word = re.search(r"[\w$]*$", text[max(0, k - 11):k + 1]).group()
    after_condition = k >= 0 and text[k] == ")" and _word_before_paren(text, k) in _CONDITIONS
    if k >= 0 and text[k] not in _REGEX_AFTER and word not in _REGEX_KEYWORDS and not after_condition:
        return i
    j, in_class = i + 1, False
    while j < len(text) and text[j] != "\n":
        if text[j] == "\\":
            j += 2
            continue
        if text[j] == "/" and not in_class:
            return j + 1
        in_class = (in_class or text[j] == "[") and text[j] != "]"
        j += 1
    return i


def _bracket_pairs(text: str) -> list:
    """(open, close) offsets of every bracket pair in code, strings, regexes and comments skipped."""
    pairs, stack, j = [], [], 0
    while j < len(text):
        k = _past_literal(text, j)
        if k != j:
            j = k
            continue
        if text[j] in "([{":
            stack.append(j)
        elif text[j] in ")]}" and stack:
            pairs.append((stack.pop(), j))
        j += 1
    return pairs


def _declared_object(text: str, name: str, at: int, is_code: "Callable[[int], bool]",
                     pairs: list) -> int:
    """The offset of the "{" that the `const name = {` (or let/var) declaration visible at offset
    `at` opens: the innermost one whose enclosing blocks all enclose `at` too; -1 when none is."""
    def enclosing(pos: int) -> set:
        return {pair for pair in pairs if pair[0] < pos < pair[1]}
    around, best = enclosing(at), (-1, -1)
    for decl in re.finditer(rf"\b(?:const|let|var)\s+{re.escape(name)}\s*=\s*\{{", text):
        scope = enclosing(decl.start())
        if is_code(decl.start()) and scope <= around and len(scope) >= best[0]:
            best = (len(scope), decl.end() - 1)
    return best[1]


def _object_keys(text: str, start: int, is_code: "Callable[[int], bool]", pairs: list,
                 seen: frozenset = frozenset()) -> list:
    """(key, offset) per top-level key of the object literal whose "{" is text[start], including
    the keys of a `...name` spread of an object declared in the same file. A later key of the
    same name overrides an earlier one, as in JavaScript: its offset wins."""
    found, depth, j, at_key = [], 0, start, False
    while j < len(text):
        if at_key and not text[j].isspace() and text[j:j + 2] not in ("//", "/*"):
            at_key = False
            m = _OBJECT_KEY.match(text, j)
            spread = _SPREAD.match(text, j)
            if m:
                found.append((m.group(2) or m.group(3), j))
            elif spread and spread.group(1) not in seen:
                inner = _declared_object(text, spread.group(1), j, is_code, pairs)
                if inner >= 0:
                    found += _object_keys(text, inner, is_code, pairs, seen | {spread.group(1)})
        k = _past_literal(text, j)
        if k != j:
            j = k
            continue
        if text[j] in "([{":
            depth += 1
            at_key = depth == 1
        elif text[j] in ")]}":
            depth -= 1
            if depth == 0:
                break
        elif text[j] == "," and depth == 1:
            at_key = True
        j += 1
    last = {}
    for name, pos in found:
        last[name] = pos
    return [(name, last[name]) for name in dict.fromkeys(name for name, _ in found)]


def _surface_keys(text: str) -> list:
    """(key, offset) per top-level key of each object a defineSurface() call registers."""
    found, is_code, pairs = [], _code_at(text), None
    for call in _SURFACE_CALL.finditer(text):
        if not is_code(call.start()):
            continue
        pairs = _bracket_pairs(text) if pairs is None else pairs
        start = (call.start(3) if call.group(3)
                 else _declared_object(text, call.group(4), call.start(), is_code, pairs))
        if start >= 0:
            found += [k for k in _object_keys(text, start, is_code, pairs) if k not in found]
    return found


def key_extent(text: str, title: str, line: int) -> "tuple[int, int]":
    """1-based (first, last) lines of the defineSurface() key `title` declared on 0-based `line`:
    from the key to the end of its value, the "," or bracket that closes the property."""
    pos = next(p for name, p in _surface_keys(text) if name == title and text.count("\n", 0, p) == line)
    depth, j = 0, pos
    while j < len(text):
        k = _past_literal(text, j)
        if k != j:
            j = k
            continue
        if text[j] in "([{":
            depth += 1
        elif text[j] in ")]}":
            if depth == 0:
                break
            depth -= 1
        elif text[j] == "," and depth == 0:
            break
        j += 1
    end = len(text[:j].rstrip())
    return line + 1, text.count("\n", 0, max(end - 1, pos)) + 1


def scenarios(text: str) -> list:
    """(title, 0-based line, kind) per scenario a test file defines, in file order: kind "def" for a
    Python test function or class, "call" for the quoted title of a test()/it()/describe() call
    (with .only/.skip/.each and its table) or a pytest parametrize id, "key" for a top-level key of
    the object a defineSurface('name', {...}) call registers (a WebKit acceptance page). The one
    discovery rule both the router (flaky-to-author.py) and the owner gate (flaky_gate.py) use."""
    text = text or ""
    found = [(m.group(1), m.start(1), "def") for m in _PY_TEST.finditer(text)]
    found += [(name, pos, "key") for name, pos in _surface_keys(text)]
    found += [(m.group(2), m.start(), "call") for m in _TITLE_CALL.finditer(text)]
    found += [(m.group(2), m.start(), "call") for m in _PARAM_ID.finditer(text)]
    for m in _PARAM_IDS.finditer(text):
        found += [(q.group(2), m.start(1) + q.start(), "call") for q in _STRING.finditer(m.group(1))]
    return [(t, text.count("\n", 0, pos), kind) for t, pos, kind in sorted(found, key=lambda f: f[1])]


def scenario_titles(text: str) -> list:
    """Every scenario title `scenarios()` finds, once each, first seen first."""
    return list(dict.fromkeys(t for t, _, _ in scenarios(text)))


def canonical_run(url: str, repo: str) -> Optional[str]:
    """The Actions run (or job) permalink in `repo`, rebuilt from its ids; None for anything else."""
    try:
        parts = urlsplit((url or "").strip())
    except ValueError:
        return None
    if parts.scheme != "https" or parts.netloc.lower() != "github.com" or parts.username or parts.port:
        return None
    m = _RUN_PATH.match(parts.path)
    if not m or f"{m.group(1)}/{m.group(2)}".lower() != repo.lower():
        return None
    run = f"https://github.com/{repo}/actions/runs/{m.group(3)}"
    return f"{run}/job/{m.group(4)}" if m.group(4) else run


def all_runs(text: str) -> list:
    """Canonical run links for any repo found in free text, first seen first."""
    out = []
    for raw in _RUN_IN_TEXT.findall(text or ""):
        path = urlsplit(raw).path.split("/")
        run = canonical_run(raw.rstrip(".,;:"), f"{path[1]}/{path[2]}")
        if run and run not in out:
            out.append(run)
    return out


def runs_in(text: str, repo: str) -> list:
    """Canonical run links for `repo` found in free text, first seen first."""
    out = []
    for raw in _RUN_IN_TEXT.findall(text or ""):
        run = canonical_run(raw.rstrip(".,;:"), repo)
        if run and run not in out:
            out.append(run)
    return out
