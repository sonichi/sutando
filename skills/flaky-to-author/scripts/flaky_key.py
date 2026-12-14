"""The identity of a flaky-test tracker issue, shared by the code that files one and the code that checks one.

flaky-to-author.py writes `make_key(repo, file, scenario)` into the issue body, publishes only
`canonical_run()` links and prints the `cite_line()` that names the flake. flaky_gate.py (the
owner-question gate) reads each cited flake with `parse_cites()`, its tracker's key with
`read_key()` and the cited file's other scenarios with `scenario_titles()`, so a question reaches
the owner only about flakes it names exactly. Standard library only.
"""
from __future__ import annotations

import json
import re
from typing import Optional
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


def scenarios(text: str) -> list:
    """(title, 0-based line, kind) per scenario a test file defines, in file order: kind "def" for a
    Python test function or class, "call" for the quoted title of a test()/it()/describe() call
    (with .only/.skip/.each and its table) or a pytest parametrize id. The one discovery rule both
    the router (flaky-to-author.py) and the owner gate (flaky_gate.py) use."""
    text = text or ""
    found = [(m.group(1), m.start(1), "def") for m in _PY_TEST.finditer(text)]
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
