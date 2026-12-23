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

from python_checks import python_checks
from shell_scenarios import printed_as, shell_scenarios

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
_G = r"(?:\s|//[^\n]*(?![^\n])|/\*(?:[^*]|\*(?!/))*\*/)"  # a space or a whole comment, one way only
# defineSurface('name', {...}) or defineSurface('name', ident[, options]), the object then being `const ident = {`.
_SURFACE_CALL = re.compile(r"(?<![\w$])defineSurface" + _G + r"*\(" + _G + "*" + _Q + _G + r"*," + _G
                           + r"*(?:(\{)|([A-Za-z_$][\w$]*)" + _G + r"*[,)])")
_AS_CONST = re.compile(_G + r"*\bas\b" + _G + r"*\bconst\b")
_GAP = re.compile(_G + "*")
_INIT = re.compile(_G + r"*=" + _G + r"*\{")
_DECLARED = re.compile(r"\b(?:const|let|var)" + _G + r"+([A-Za-z_$][\w$]*)" + _G + r"*=" + _G + r"*$")
_GOES_ON = re.compile(r"[.(\[`+\-*/%<>=&|^?:,!~]|(?:in|instanceof|as|satisfies)\b")
_COMPUTED_KEY = re.compile(r"\[" + _G + r"*(['\"])((?:\\.|(?!\1)[^\\\n])+)\1" + _G + r"*\]" + _G + r"*[:(]")
_SPREAD_END = re.compile(_G + r"*[,}]")
_MEMBER = re.compile(_G + r"*(?:\?\.|\.|\[)")
_SPREAD = re.compile(r"\.\.\." + _G + r"*([A-Za-z_$][\w$]*)" + _G + r"*[,}]")
_TYPE_CHAR = re.compile(r"[\w$\s.,\[\]'\"]")
_CALL_AFTER = re.compile(_G + r"*\(")
_REGEX_AFTER = set("(,=:[!&|?{};+-*%<>~^\n")
_CONDITIONS = {"if", "while", "for", "with"}
_WORD = re.compile(r"[\w$]+")
_REGEX_KEYWORDS = {"return", "typeof", "case", "in", "of", "delete", "void", "throw", "new", "else",
                   "do", "instanceof", "yield", "await", "break", "continue", "debugger"}
_OBJECT_KEY = re.compile(r"(?:async(?![\w$])" + _G + r"*)?(?:" + _Q + r"|([A-Za-z_$][\w$]*))" + _G + r"*[:(,}]")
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


class _GaveUp(Exception):
    """Failed JSX reads cost more than the budget `_lexed` gives them."""


class _Reading:
    """One read of a file, shared by the code in its holes: what failed JSX reads may still scan (None:
    read no JSX), whether a "/" after a "}" was read as a regex, as after a block, though it divides
    after an object (`{} / 2`), and where each JSX element's last tag starts."""

    def __init__(self, jsx: Optional[int]):
        self.jsx, self.doubt, self.tags = jsx, False, []


@functools.lru_cache(maxsize=8)
def _lexed(text: str) -> "tuple[dict, list, bool]":
    """The literal spans of text, the (start, end) of the code inside them (each template's `${...}`
    and each JSX element's `{...}`), and whether no key in it can be sure: it was read again with no
    JSX because `<`s that are not JSX cost more than a few passes over it, a "/" after a "}" may be
    a regex or a division, or a JSX element may be a TypeScript cast (`_tag_in_literal`)."""
    reading = _Reading(4 * len(text) + 10_000)
    try:
        spans, holes = {}, []
        _lex(text, 0, spans, reading, holes=holes)
        return spans, holes, reading.doubt or _tag_in_literal(text, reading.tags)
    except _GaveUp:
        spans, holes = {}, []
        _lex(text, 0, spans, _Reading(None), holes=holes)
        return spans, holes, True


def _tag_in_literal(text: str, tags: list) -> bool:
    """Whether one of these JSX tags is in a string, template or comment when text is read with no
    JSX, as `</any>` is in `<any>value, f('</any>')`: a cast whose "JSX" hides the code after it."""
    if not tags:
        return False
    plain = {}
    _lex(text, 0, plain, _Reading(None))
    spans = sorted((a, b) for a, b in plain.items() if text[a] != "/" or text[a + 1:a + 2] in "/*")
    starts = [a for a, _ in spans]
    return any(i >= 0 and t < spans[i][1] for t in tags for i in [bisect.bisect_right(starts, t) - 1])


def _lex(text: str, j: int, spans: Optional[dict], reading: _Reading, close: bool = False,
         holes: Optional[list] = None) -> int:
    """Lex code forward from text[j], recording literal spans in `spans` when given. A "/" starts a
    regex after an operator, a "}", a keyword like `return` or `continue` (and its label; `of` only in
    a for-of header), the start of the code or an if/while/for/with condition's ")"; otherwise it divides.
    JSX is read only while `reading.jsx` is a budget. With `close`, return just past the "}" closing a
    `${`."""
    prev, word, depth, parens, after_condition, n = "\n", "", 0, [], False, len(text)
    word_end, of_keyword = 0, False
    while j < n:
        c = text[j]
        op = c in "/<+-!" and (prev in _REGEX_AFTER or (word in _REGEX_KEYWORDS
                                                        and (word != "of" or of_keyword)))
        if text.startswith("//", j):
            end = n if text.find("\n", j) < 0 else text.find("\n", j)
        elif text.startswith("/*", j):
            end = n if text.find("*/", j + 2) < 0 else text.find("*/", j + 2) + 2
        elif c in "'\"`":
            end = _past_string(text, j, reading, holes)
        elif c == "/" and (op or (prev == ")" and after_condition)):
            end = _past_regex(text, j)
            reading.doubt = reading.doubt or (end != j and prev == "}")
        elif c == "<" and reading.jsx is not None and prev != "<" and op and re.match(r"[A-Za-z>]", text[j + 1:j + 2]):
            end = _past_jsx(text, j, reading, holes)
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
            label = word in ("break", "continue") and "\n" not in text[word_end:j]
            if m.group() == "of":  # `for (x of`, `for (o.p of`, `for ([a] of`; not after `let`, an operator or ";"
                of_keyword = parens[-1:] == ["for"] and (prev in ")]}" or re.match(r"[\w$]", prev) if not word else (
                    word not in _REGEX_KEYWORDS | {"const", "let", "var"} or (word == "of" and not of_keyword)))
            if not (m.group() == "await" and word == "for") and not label:  # `for await (...)` is still a for condition
                prev, word = m.group()[-1], "" if prev in ".#" else m.group()  # `x.return`, `#return` are names
            j = word_end = m.end()
            continue
        if text.startswith(("++", "--"), j):
            if not op:
                prev, word = "a", ""
            j += 2
            continue
        if c == "!" and not op and not (prev == ")" and after_condition) and not _line_start(text, j):
            prev, word = "a", ""  # TypeScript's non-null `x!`: the operand goes on, so a "/" divides
            j += 1
            continue
        if c == "(":
            parens.append(word if word in _CONDITIONS else "")
        elif c == ")":
            after_condition = bool(parens.pop()) if parens else False
        elif c == ";" and parens[-1:] == ["for"]:
            parens[-1] = "for;"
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


def _past_string(text: str, i: int, reading: _Reading, holes: Optional[list] = None) -> int:
    """The index just past the quoted string or template starting at text[i]."""
    quote, j = text[i], i + 1
    while j < len(text) and text[j] != quote and (quote == "`" or text[j] != "\n"):
        if text[j] == "\\":
            j += 2
        elif quote == "`" and text.startswith("${", j):
            j = _hole(text, j + 2, reading, holes)
        else:
            j += 1
    return min(j + 1, len(text))


def _hole(text: str, j: int, reading: _Reading, holes: Optional[list]) -> int:
    """Lex the code from text[j] to its closing "}", noting its span in holes; the index past it."""
    end = _lex(text, j, None, reading, close=True, holes=holes)
    if holes is not None:
        holes.append((j, end - 1))
    return end


def _past_jsx(text: str, i: int, reading: _Reading, holes: Optional[list]) -> int:
    """The index just past the JSX element starting with the "<" at text[i], or i when it is none: it
    never closes, or its text holds a "}" or ">", which JSX text cannot (`<T>(x: T) => x`, `<T,>`).
    Its text children are plain text (an apostrophe opens no string); attribute strings and `{...}`
    are lexed. What a failed read scanned is charged to `reading.jsx`; past it, raise _GaveUp."""
    depth, j, n, found = 0, i, len(text), []
    while j < n and text[j] not in "}>":
        if text[j] == "{":
            j = _hole(text, j + 1, reading, found)
            continue
        if text[j] != "<":
            j += 1
            continue
        tag, closing, closed = j, text.startswith("</", j), False
        j += 2 if closing else 1
        while j < n and text[j] != ">":
            if text[j] in "'\"":
                end = text.find(text[j], j + 1)
                j = n if end < 0 else end + 1
            elif text[j] == "{":
                j = _hole(text, j + 1, reading, found)
            else:
                closed, j = text.startswith("/>", j), j + 1
        if j >= n:
            break
        j += 1
        depth += -1 if closing else (0 if closed else 1)
        if depth <= 0:
            if holes is not None:
                holes.extend(found)
            reading.tags.append(tag)
            return j
    reading.jsx -= j - i
    if reading.jsx < 0:
        raise _GaveUp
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


@functools.lru_cache(maxsize=8)
def _code_at(text: str) -> "Callable[[int], bool]":
    """A test of whether an offset is code, not inside a string, template, regex or comment."""
    spans = sorted(_literals(text).items())
    starts = [a for a, _ in spans]

    def is_code(pos: int) -> bool:
        i = bisect.bisect_right(starts, pos) - 1
        return i < 0 or not spans[i][0] <= pos < spans[i][1]
    return is_code


def _bracket_pairs(text: str) -> "tuple[list, bool]":
    """(open, close) offsets of every bracket pair in code, strings, regexes and comments skipped, and
    whether every closer closes an opener of its own kind and none is left open: when one doesn't,
    a literal was misread (`{} / (a / b)` read as a regex), and no key of the file is sure."""
    pairs, stack, j, sound = [], [], 0, True
    while j < len(text):
        k = _past_literal(text, j)
        if k != j:
            j = k
            continue
        if text[j] in "([{":
            stack.append(j)
        elif text[j] in ")]}":
            sound = sound and bool(stack) and text[stack[-1]] + text[j] in ("()", "[]", "{}")
            if stack:
                pairs.append((stack.pop(), j))
        j += 1
    return pairs, sound and not stack


@functools.lru_cache(maxsize=8)
def _surface_calls(text: str) -> tuple:
    """The defineSurface() calls in the code of text; `x.defineSurface(...)` calls another function."""
    is_code = _code_at(text)
    return tuple(call for call in _SURFACE_CALL.finditer(text)
                 if is_code(call.start()) and not _code_before(text, call.start()).endswith("."))


@functools.lru_cache(maxsize=8)
def _comment_starts(text: str) -> dict:
    """{end: start} of each top-level comment in text."""
    return {end: start for start, end in _literals(text).items() if text.startswith(("//", "/*"), start)}


def _code_before(text: str, at: int, width: int = 20) -> str:
    """The last `width` characters before text[at] once the spaces and comments just before it are dropped."""
    k, comments = at, _comment_starts(text)
    while k > 0 and (text[k - 1].isspace() or k in comments):
        k = comments.get(k, k - 1)
    return text[max(0, k - width):k]


def _declared_object(text: str, name: str, is_code: "Callable[[int], bool]", pairs: list,
                     decls: Optional[dict] = None) -> int:
    """The offset of the "{" of `name`'s object when the file uses `name` only to declare it once, as a
    top-level `const|let|var name = {...}` whose whole initializer is that literal, and to register
    or spread it; else -1. Any other use (a second binding, a parameter, a reassignment, a mutation,
    `{...}.x`) leaves a static read unable to tell which object a reference means, so its keys are
    never guessed."""
    decls = {} if decls is None else decls
    if name not in decls:
        decls[name] = 0  # in progress: a cycle of spreads is left to the caller's self-spread check
        decls[name] = _declared_object_once(text, name, is_code, pairs, decls)
    return decls[name]


def _declared_object_once(text: str, name: str, is_code: "Callable[[int], bool]", pairs: list,
                          decls: dict) -> int:
    refs = {call.start(4) for call in _surface_calls(text) if call.group(4) == name}
    holes, found = _lexed(text)[1], -1
    for use in re.finditer(rf"(?<![\w$]){re.escape(name)}(?![\w$])", text):
        at, before = use.start(), _code_before(text, use.start())
        literal = _INIT.match(text, use.end())
        in_hole = any(a <= at < b for a, b in holes)  # code inside a template's ${} or JSX's {}
        if (not is_code(at) and not in_hole) or at in refs:
            continue
        if before.endswith("..."):
            if _SPREAD_END.match(text, use.end()) and _spread_in_literal(text, at, pairs, is_code, decls):
                continue
            return -1  # a rest binding, `f(...cases)` or a nested spread: not a plain copy of the object
        if before.endswith("."):  # another object's property
            continue
        if (found < 0 and not in_hole and literal and re.search(r"\b(?:const|let|var)$", before)
                and not any(o < at < c for o, c in pairs)):
            found = literal.end() - 1
            continue
        return -1
    close = next((c for o, c in pairs if o == found), -1) if found >= 0 else -1
    return found if close >= 0 and _whole_literal(text, close, argument=False) else -1


def _whole_literal(text: str, close: int, argument: bool) -> bool:
    """Whether the object literal closing at text[close] is the whole of a call's argument, or of a
    declaration's initializer: what follows ends it (`as const` aside), as `.x`, `[k]` or `|| y` don't."""
    as_const = _AS_CONST.match(text, close + 1)
    gap = _GAP.match(text, as_const.end() if as_const else close + 1)
    k = gap.end()
    if argument:
        return text[k:k + 1] in (",", ")")
    return k == len(text) or text[k] in ";," or ("\n" in gap.group() and not _GOES_ON.match(text, k))


def _spread_in_literal(text: str, at: int, pairs: list, is_code: "Callable[[int], bool]", decls: dict) -> bool:
    """Whether the `...name` at text[at] sits directly in a defineSurface('s', {...}) object or a top-level
    `const|let|var x = {...}` one, where it can only copy the object, never bind a new name."""
    around = [(o, c) for o, c in pairs if o < at < c]
    if not around:
        return False
    o, c = max(around)
    if text[o] != "{":
        return False
    if any(call.start(3) == o for call in _surface_calls(text) if call.group(3)):
        return _whole_literal(text, c, argument=True)
    # `{ ...cases } = x` is a destructuring that assigns cases: the literal must end the initializer
    copy = _DECLARED.search(text, max(0, o - 400), o)
    # a copy shares each scenario's object, so it too may only be registered or spread
    return (len(around) == 1 and bool(copy) and _whole_literal(text, c, argument=False)
            and _declared_object(text, copy.group(1), is_code, pairs, decls) >= 0)


def _named_object_keys(text: str, name: str, is_code: "Callable[[int], bool]", pairs: list,
                       memo: dict) -> "tuple[list, bool]":
    """(keys, unread) of the object `_declared_object` finds for `name`, each read once per file in
    `memo`. A name met again while its own object is being read is unread, and sets memo[None]. When
    another use (a mutation, an alias, a reassignment) leaves its one top-level declaration unread,
    that literal's keys are listed, none sure, so a question naming one is still seen to name it."""
    if name not in memo:
        memo[name] = None
        start = _declared_object(text, name, is_code, pairs)
        if start >= 0:
            memo[name] = _object_keys(text, start, is_code, pairs, memo)[:2]
        else:
            decls = [m.end() - 1 for m in re.finditer(r"\b(?:const|let|var)" + _G + r"+" + re.escape(name)
                                                      + _G + r"*=" + _G + r"*\{", text)
                     if is_code(m.start()) and not any(o < m.start() < c for o, c in pairs)]
            close = next((c for o, c in pairs if decls and o == decls[0]), -1)
            keys = []
            if (len(decls) == 1 and close >= 0 and _whole_literal(text, close, argument=False)
                    and _same_binding_only(text, name, decls[0], is_code, pairs)):
                keys = [(key, pos, False) for key, pos, _ in _object_keys(text, decls[0], is_code, pairs, memo)[0]]
            memo[name] = (keys, True)
    elif memo[name] is None:
        memo[None] = True
        return [], True
    return memo[name]


def _same_binding_only(text: str, name: str, literal: int, is_code: "Callable[[int], bool]", pairs: list) -> bool:
    """Whether every use of `name` besides its declaration (whose "{" is text[literal]) is a member
    access, a plain `...name` spread or a defineSurface() argument: none of them can bind a new
    object to the name, so the declared literal is still the one a mutation or an alias changed."""
    refs, holes = {call.start(4) for call in _surface_calls(text) if call.group(4) == name}, _lexed(text)[1]
    for use in re.finditer(rf"(?<![\w$]){re.escape(name)}(?![\w$])", text):
        at, before, init = use.start(), _code_before(text, use.start()), _INIT.match(text, use.end())
        declaration = init is not None and init.end() - 1 == literal
        in_hole = any(a <= at < b for a, b in holes)
        if (not is_code(at) and not in_hole) or at in refs or declaration:
            continue
        if before.endswith("..."):  # a copy in a literal, never a rest binding of a new name
            around = [(o, c) for o, c in pairs if o < at < c]
            o = max(around)[0] if around else -1
            copy = o >= 0 and text[o] == "{" and (any(call.start(3) == o for call in _surface_calls(text))
                                                  or (len(around) == 1 and _DECLARED.search(text, max(0, o - 400), o)))
            if _SPREAD_END.match(text, use.end()) and copy:
                continue
            return False
        if not before.endswith(".") and not _MEMBER.match(text, use.end()):  # `x.cases` is another object's
            return False
    return True


def _type_args_at(text: str, j: int, memo: dict) -> bool:
    """Whether the "<" at text[j] opens a type-argument list, nested to any depth and followed by
    "(": `<A, B <C <D>>> (`. `&&`, `||`, `?` or any other operator make it a comparison."""
    if j not in memo:
        opened, k = [], j  # one pass answers every "<" it passes, so a long chain is read once
        while k < len(text):
            c = text[k]
            if c == "<":
                opened.append(k)
            elif c == ">":
                memo[opened.pop()] = bool(_CALL_AFTER.match(text, k + 1))
                if not opened:
                    break
            elif (c in "|&" and text[k + 1:k + 2] == c) or (c not in "|&" and not _TYPE_CHAR.match(c)):
                break
            k += 1
        memo.update(dict.fromkeys(opened, False))
    return memo[j]


def _object_keys(text: str, start: int, is_code: "Callable[[int], bool]", pairs: list,
                 memo: dict) -> "tuple[list, bool, int]":
    """(key, offset, sure) per top-level key of the object literal whose "{" is text[start],
    including the keys of a `...name` spread of an object declared in the same file, whether the
    object has an entry that can't be read, and the offset of its closing "}" (-1 if none). A later
    key of the same name overrides an earlier one, as in JavaScript: its offset wins. Any entry but a
    plain, quoted or ['quoted'] key or a readable spread (an accessor, an escaped or numeric name, a
    spread or computed key it can't resolve) may override any key before it: those keys are not
    sure, nor is `__proto__`, which may set the prototype. Type arguments or a type assertion in a
    value (`make<A, B>`, `make <A, B>(`, `<T,>(x: T) => x`, `<T>v`) leave unreadable which commas end
    a key: then no key of the object is sure."""
    found, unread, typed, depth, j, at_key, close = [], False, False, 0, start, False, -1
    angles = {}
    prev = "{"
    while j < len(text):
        if at_key and not text[j].isspace() and text[j:j + 2] not in ("//", "/*"):
            at_key = False
            m = _OBJECT_KEY.match(text, j) or _COMPUTED_KEY.match(text, j)
            spread = _SPREAD.match(text, j)
            keys, entry_unread = [], text[j] != "}"
            if m and "\\" not in m.group(0):
                name = m.group(2) or m.group(3)
                keys, entry_unread = [(name, j, name != "__proto__")], False
            elif spread:
                keys, entry_unread = _named_object_keys(text, spread.group(1), is_code, pairs, memo)
            if entry_unread:
                found, unread = [(name, pos, False) for name, pos, _ in found], True
            found += keys
        k = _past_literal(text, j)
        if k != j:
            prev = prev if text[j:j + 2] in ("//", "/*") else "a"
            j = k
            continue
        c = text[j]
        if c in "([{":
            depth += 1
            at_key = depth == 1
        elif c in ")]}":
            depth -= 1
            if depth == 0:
                close = j
                break
        elif c == "," and depth == 1:
            at_key = True
        elif c == "<" and depth == 1 and text[j + 1:j + 2] not in ("<", "=") and prev != "<":
            if prev in _REGEX_AFTER or (re.match(r"[\w$]", text[j - 1])
                                        and not re.match(r"[\d+\-!\s]", text[j + 1:j + 2])):
                typed = True  # `<T>v` or `make<T>(...)`; a digit or operator after "<" makes it a comparison
            elif _type_args_at(text, j, angles):
                typed = True  # `make <A, B>(...)`; `count < limit, b: total > floor` has no `(` after a list
        if not c.isspace():
            prev = c
        j += 1
    if typed:
        found, unread = [(name, pos, False) for name, pos, _ in found], True
    last = {}
    for name, pos, sure in found:
        last[name] = (pos, sure)
    return [(name, *last[name]) for name in dict.fromkeys(name for name, _, _ in found)], unread, close


def _surface_keys(text: str) -> list:
    """(key, offset, sure) per top-level key of each object a defineSurface() call registers. No key
    is sure when `_lexed` says so, the file's brackets don't pair or an object spreads itself."""
    if not _SURFACE_CALL.search(text):
        return []  # nothing to read, so the file is never lexed
    found, is_code, memo, calls = [], _code_at(text), {}, _surface_calls(text)
    pairs, sound = _bracket_pairs(text) if calls else ([], True)
    for call in calls:
        if call.group(3):
            keys, _, close = _object_keys(text, call.start(3), is_code, pairs, memo)
            if close >= 0 and not _whole_literal(text, close, argument=True):
                continue  # `{...}.x` or `{...} || y`: the literal is only part of the argument
        else:
            keys = _named_object_keys(text, call.group(4), is_code, pairs, memo)[0]
        found += [k for k in keys if k not in found]
    if _lexed(text)[2] or not sound or memo.get(None):
        found = [(name, pos, False) for name, pos, _ in found]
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
    the object a defineSurface('name', {...}) call registers (a WebKit acceptance page), "shell" for a
    check a shell suite reports by title (shell_scenarios.py), "check" for one a script-style Python
    suite does (python_checks.py). The one discovery rule both the router (flaky-to-author.py) and the owner gate (flaky_gate.py) use."""
    text = text or ""
    found = [(m.group(1), m.start(1), "def") for m in _PY_TEST.finditer(text)]
    found += [(name, pos, "key" if sure else "unsure-key") for name, pos, sure in _surface_keys(text)]
    found += [(m.group(2), m.start(), "call") for m in _TITLE_CALL.finditer(text)]
    found += [(m.group(2), m.start(), "call") for m in _PARAM_ID.finditer(text)]
    found += [(title, pos, "shell") for title, pos in shell_scenarios(text)]
    found += [(title, pos, "check") for title, pos in python_checks(text)]
    for m in _PARAM_IDS.finditer(text):
        found += [(q.group(2), m.start(1) + q.start(), "call") for q in _STRING.finditer(m.group(1))]
    return [(t, text.count("\n", 0, pos), kind) for t, pos, kind in sorted(found, key=lambda f: f[1])]


def scenario_titles(text: str) -> list:
    """Every scenario title `scenarios()` finds, once each, first seen first."""
    return list(dict.fromkeys(t for t, _, _ in scenarios(text)))


def written_name(text: str, name: str) -> str:
    """The title the file gives the scenario called `name`: `name` itself when a scenario has it, else
    the one shell or Python check that prints it (`waits (6s)` is `waits (…s)`), else `name` unchanged."""
    titles = scenario_titles(text)
    if name in titles:
        return name
    prints = [t for t, _, kind in scenarios(text) if kind in ("shell", "check") and printed_as(t, name)]
    return prints[0] if len(set(prints)) == 1 else name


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
