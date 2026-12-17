"""The identity of a flaky-test tracker issue, shared by the code that files one and the code that checks one.

flaky-to-author.py writes `make_key(repo, file, scenario)` into the issue body, publishes only
`canonical_run()` links and prints the `cite_line()` that names the flake. flaky_gate.py (the
owner-question gate) reads each cited flake with `parse_cites()`, its tracker's key with
`read_key()` and the cited file's other scenarios with `scenario_titles()`, so a question reaches
the owner only about flakes it names exactly. Standard library only.
"""
from __future__ import annotations

import bisect
import functools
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
_COMPUTED_KEY = re.compile(r"\[\s*(['\"])((?:\\.|(?!\1)[^\\\n])+)\1\s*\]\s*[:(]")
_SPREAD = re.compile(r"\.\.\.\s*([A-Za-z_$][\w$]*)\s*[,}]")
_REGEX_AFTER = set("(,=:[!&|?{};+-*%<>~^\n")
_CONDITIONS = {"if", "while", "for", "with"}
_WORD = re.compile(r"[\w$]+")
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
    """The index just past the string, template, regex literal or comment starting at text[i], or i
    when none starts there. One forward pass over the whole text decides them all (`_literals`)."""
    return _literals(text).get(i, i)


def _literals(text: str) -> dict:
    """{start: end} of each top-level string, template, regex literal and comment in text."""
    return _lexed(text)[0]


@functools.lru_cache(maxsize=8)
def _lexed(text: str) -> "tuple[dict, list]":
    """The literal spans of text, and the (start, end) of the code inside them: each template's
    `${...}` and each JSX element's `{...}`."""
    spans: dict = {}
    holes: list = []
    _lex(text, 0, spans, holes=holes)
    return spans, holes


def _lex(text: str, j: int, spans: Optional[dict], close: bool = False, holes: Optional[list] = None) -> int:
    """Lex code forward from text[j], recording literal spans in `spans` when given. A "/" starts a
    regex after an operator, a keyword like `return`, a line start or an if/while/for/with
    condition's ")"; otherwise it divides. With `close`, return just past the "}" closing a `${`."""
    prev, word, depth, parens, after_condition, n = "\n", "", 0, [], False, len(text)
    while j < n:
        c = text[j]
        if text.startswith("//", j):
            end = n if text.find("\n", j) < 0 else text.find("\n", j)
        elif text.startswith("/*", j):
            end = n if text.find("*/", j + 2) < 0 else text.find("*/", j + 2) + 2
        elif c in "'\"`":
            end = _past_string(text, j, holes)
        elif c == "/" and (prev in _REGEX_AFTER or word in _REGEX_KEYWORDS or (prev == ")" and after_condition)):
            end = _past_regex(text, j)
        elif (c == "<" and prev != "<" and (prev in _REGEX_AFTER or word in _REGEX_KEYWORDS)
              and re.match(r"[A-Za-z>]", text[j + 1:j + 2])):
            end = _past_jsx(text, j, holes)
        else:
            end = j
        if end != j:
            if spans is not None:
                spans[j] = end
            if c != "/" or text[j + 1:j + 2] not in "/*":
                prev, word = "a", ""
            j = end
            continue
        if c.isspace():
            j += 1
            continue
        m = _WORD.match(text, j)
        if m:
            if not (m.group() == "await" and word == "for"):  # `for await (...)` is still a for condition
                prev, word = m.group()[-1], "" if prev == "." else m.group()  # `x.return` is a property
            j = m.end()
            continue
        if text.startswith(("++", "--"), j):
            if prev not in _REGEX_AFTER and word not in _REGEX_KEYWORDS:
                prev, word = "a", ""
            j += 2
            continue
        if (c == "!" and prev not in _REGEX_AFTER and word not in _REGEX_KEYWORDS
                and not (prev == ")" and after_condition) and not _line_start(text, j)):
            prev, word = "a", ""  # TypeScript's non-null `x!`: the operand goes on, so a "/" divides
            j += 1
            continue
        if c == "(":
            parens.append(word in _CONDITIONS)
        elif c == ")":
            after_condition = parens.pop() if parens else False
        elif c == "{":
            depth += 1
        elif c == "}":
            if close and depth == 0:
                return j + 1
            depth -= 1
        prev, word = c, ""
        j += 1
    return n


def _line_start(text: str, j: int) -> bool:
    """Whether only spaces or tabs stand between text[j] and the line break or start before it."""
    k = j - 1
    while k >= 0 and text[k] in " \t":
        k -= 1
    return k < 0 or text[k] == "\n"


def _past_string(text: str, i: int, holes: Optional[list] = None) -> int:
    """The index just past the quoted string or template starting at text[i]."""
    quote, j = text[i], i + 1
    while j < len(text) and text[j] != quote and (quote == "`" or text[j] != "\n"):
        if text[j] == "\\":
            j += 2
        elif quote == "`" and text.startswith("${", j):
            j = _hole(text, j + 2, holes)
        else:
            j += 1
    return min(j + 1, len(text))


def _hole(text: str, j: int, holes: Optional[list]) -> int:
    """Lex the code from text[j] to its closing "}", noting its span in holes; the index past it."""
    end = _lex(text, j, None, close=True, holes=holes)
    if holes is not None:
        holes.append((j, end - 1))
    return end


def _past_jsx(text: str, i: int, holes: Optional[list] = None) -> int:
    """The index just past the JSX element starting with the "<" at text[i], or i when it never
    closes (a TypeScript generic such as `<T>(x: T) => x`). Its text children are plain text (an
    apostrophe opens no string); attribute strings and `{...}` are lexed."""
    depth, j, n, found = 0, i, len(text), ([] if holes is not None else None)
    while j < n:
        if text[j] == "{":
            j = _hole(text, j + 1, found)
        elif text[j] == "<":
            closing, closed = text.startswith("</", j), False
            j += 2 if closing else 1
            while j < n and text[j] != ">":
                if text[j] in "'\"":
                    end = text.find(text[j], j + 1)
                    j = n if end < 0 else end + 1
                    continue
                if text[j] == "{":
                    j = _hole(text, j + 1, found)
                    continue
                closed = text.startswith("/>", j)
                j += 1
            j += 1
            depth += -1 if closing else (0 if closed else 1)
            if depth <= 0:
                if holes is not None:
                    holes.extend(found)
                return min(j, n)
        else:
            j += 1
    return i


def _past_regex(text: str, i: int) -> int:
    """The index just past the regex literal whose opening "/" is text[i]; i if it never closes."""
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


def _code_at(text: str) -> "Callable[[int], bool]":
    """A test of whether an offset is code, not inside a string, template, regex or comment."""
    spans = sorted(_literals(text).items())
    starts = [a for a, _ in spans]

    def is_code(pos: int) -> bool:
        i = bisect.bisect_right(starts, pos) - 1
        return i < 0 or not spans[i][0] <= pos < spans[i][1]
    return is_code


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


def _declared_object(text: str, name: str, is_code: "Callable[[int], bool]", pairs: list) -> int:
    """The offset of the "{" of `name`'s object when the file uses `name` only to declare it once, as a
    top-level `const|let|var name = {...}`, and to register or spread it; else -1. Any other use (a
    second binding, a parameter, a reassignment, a mutation) leaves a static read unable to tell
    which object a reference means, so its keys are never guessed."""
    refs = {call.start(4) for call in _SURFACE_CALL.finditer(text) if call.group(4) == name}
    holes, found = _lexed(text)[1], -1
    for use in re.finditer(rf"(?<![\w$]){re.escape(name)}(?![\w$])", text):
        at, before = use.start(), text[max(0, use.start() - 20):use.start()].rstrip()
        literal = re.compile(r"\s*=\s*\{").match(text, use.end())
        in_hole = any(a <= at < b for a, b in holes)  # code inside a template's ${} or JSX's {}
        if (not is_code(at) and not in_hole) or at in refs:
            continue
        if before.endswith("..."):
            if _spread_in_literal(text, at, pairs):
                continue
            return -1  # a rest binding, `f(...cases)` or a nested spread: not a plain copy of the object
        if before.endswith("."):  # another object's property
            continue
        if (found < 0 and not in_hole and literal and re.search(r"\b(?:const|let|var)$", before)
                and not any(o < at < c for o, c in pairs)):
            found = literal.end() - 1
            continue
        return -1
    return found


def _spread_in_literal(text: str, at: int, pairs: list) -> bool:
    """Whether the `...name` at text[at] sits directly in a defineSurface('s', {...}) object or a top-level
    `const|let|var x = {...}` one, where it can only copy the object, never bind a new name."""
    around = [(o, c) for o, c in pairs if o < at < c]
    if not around:
        return False
    o = max(around)[0]
    if text[o] != "{":
        return False
    if any(call.start(3) == o for call in _SURFACE_CALL.finditer(text) if call.group(3)):
        return True
    return len(around) == 1 and bool(re.search(r"\b(?:const|let|var)\s+[A-Za-z_$][\w$]*\s*=\s*$", text[:o]))


def _object_keys(text: str, start: int, is_code: "Callable[[int], bool]", pairs: list,
                 seen: frozenset = frozenset()) -> "tuple[list, bool]":
    """(key, offset, sure) per top-level key of the object literal whose "{" is text[start],
    including the keys of a `...name` spread of an object declared in the same file, and whether
    the object has an entry that can't be read. A later key of the same name overrides an earlier
    one, as in JavaScript: its offset wins. Any entry but a plain, quoted or ['quoted'] key or a
    readable spread (an accessor, an escaped or numeric name, a spread or computed key it can't
    resolve) may override any key before it: those keys are not sure. Type arguments in a value
    (`make<A, B>`) leave unreadable which commas end a key, so then no key of the object is sure."""
    found, unread, typed, depth, j, at_key = [], False, False, 0, start, False
    while j < len(text):
        if at_key and not text[j].isspace() and text[j:j + 2] not in ("//", "/*"):
            at_key = False
            m = _OBJECT_KEY.match(text, j) or _COMPUTED_KEY.match(text, j)
            spread = _SPREAD.match(text, j)
            keys, entry_unread = [], text[j] != "}"
            if m and "\\" not in m.group(0):
                keys, entry_unread = [(m.group(2) or m.group(3), j, True)], False
            elif spread and spread.group(1) not in seen:
                inner = _declared_object(text, spread.group(1), is_code, pairs)
                if inner >= 0:
                    keys, entry_unread = _object_keys(text, inner, is_code, pairs, seen | {spread.group(1)})
            if entry_unread:
                found, unread = [(name, pos, False) for name, pos, _ in found], True
            found += keys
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
        elif (text[j] == "<" and depth == 1 and re.match(r"[\w$]", text[j - 1])
              and not re.match(r"[\d<=+\-!\s]", text[j + 1:j + 2])):
            typed = True  # `make<T>(...)`; a digit, operator or space after "<" makes it a comparison
        j += 1
    if typed:
        found, unread = [(name, pos, False) for name, pos, _ in found], True
    last = {}
    for name, pos, sure in found:
        last[name] = (pos, sure)
    return [(name, *last[name]) for name in dict.fromkeys(name for name, _, _ in found)], unread


def _surface_keys(text: str) -> list:
    """(key, offset, sure) per top-level key of each object a defineSurface() call registers."""
    found, is_code, pairs = [], _code_at(text), None
    for call in _SURFACE_CALL.finditer(text):
        if not is_code(call.start()):
            continue
        pairs = _bracket_pairs(text) if pairs is None else pairs
        start = (call.start(3) if call.group(3)
                 else _declared_object(text, call.group(4), is_code, pairs))
        if start >= 0:
            found += [k for k in _object_keys(text, start, is_code, pairs)[0] if k not in found]
    return found


def key_extent(text: str, title: str, line: int) -> "tuple[int, int]":
    """1-based (first, last) lines of the defineSurface() key `title` declared on 0-based `line`:
    from the key to the end of its value, the "," or bracket that closes the property."""
    pos = next(p for name, p, _ in _surface_keys(text) if name == title and text.count("\n", 0, p) == line)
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
    found += [(name, pos, "key" if sure else "unsure-key") for name, pos, sure in _surface_keys(text)]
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
