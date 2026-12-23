"""The owner-question gate this skill declares (`owner_question_gate` in its manifest).

scripts/ask-owner.py finds it by that field and calls `refusal(question, context)`: a question that
mentions a flaky test in prose (a path such as flaky-to-author.py is not a mention) goes to the
owner only when every flake it is about is cited as `flaky: OWNER/NAME#N FILE::SCENARIO` (the line
flaky-to-author.py prints; the scenario runs to the end of the line), each cited issue is that
flake's open, assigned tracker by its flaky key, no other scenario of a cited file and no test file
or `test_*` name outside those lines is named, and every Actions run cited is recorded on a tracker.
Anything GitHub cannot answer refuses. Returns why it refuses, or "".
"""
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from flaky_key import CITE_HINT, all_runs, key_matches, parse_cites, read_key, scenario_titles  # noqa: E402
from shell_scenarios import named_in, unreadable  # noqa: E402

_FLAKY = re.compile(r"(?<![\w./-])flak(?:y|ey|e|es|ed|iness)(?![\w-]|[./]\w)", re.I)
# What names a test outside a cite line: a test file path, or a Python test function.
_TEST_PATH = re.compile(r"(?<![\w./-])[\w./-]*test[\w./-]*\.(?:py|ts|tsx|js|mjs|cjs|sh)(?![\w-])", re.I)
_TEST_NAME = re.compile(r"(?<![\w./-])test_\w+")
FLAKY_FIX = ("python3 skills/flaky-to-author/scripts/flaky-to-author.py --repo <owner/name> --test-file <path> "
             "--scenario <name> --run <url>")


def mentions_flaky(*texts) -> bool:
    """A flaky-test word in prose; one inside a path or file name (flaky-to-author.py) is not."""
    return any(_FLAKY.search(t or "") for t in texts)


def gh_json(path: str):
    """GitHub's answer for one API path; raises when GitHub cannot say."""
    p = subprocess.run(["gh", "api", path], capture_output=True, text=True, timeout=60)
    if p.returncode != 0:
        raise RuntimeError(f"gh rc={p.returncode} {p.stderr.strip()[:120]}")
    return json.loads(p.stdout)


def gh_text(path: str) -> str:
    """A file's raw text from GitHub; raises when GitHub cannot say."""
    p = subprocess.run(["gh", "api", "-H", "Accept: application/vnd.github.raw", path],
                       capture_output=True, text=True, timeout=60)
    if p.returncode != 0:
        raise RuntimeError(f"gh rc={p.returncode} {p.stderr.strip()[:120]}")
    return p.stdout


def tracker_problem(cite: dict) -> "tuple[str, dict]":
    """(why the cited issue is not this flake's open, assigned tracker or "", the issue)."""
    issue = gh_json(f"repos/{cite['repo']}/issues/{cite['number']}")
    if "pull_request" in issue:
        return "is a pull request", issue
    if issue.get("state") != "open":
        return "is not open", issue
    if not [a for a in issue.get("assignees") or [] if (a or {}).get("login")]:
        return "has no assignee", issue
    key = read_key(issue.get("body") or "")
    if key is None:
        return "is not a flaky-to-author tracker (no flaky key)", issue
    if not key_matches(key, cite["repo"], cite["file"], cite["scenario"]):
        return f"tracks {key['file']}::{key['scenario']}, not {cite['file']}::{cite['scenario']}", issue
    return "", issue


def _prose(text: str, cites: list) -> str:
    for c in cites:
        text = text.replace(c["line"], "")
    return text


# One to three plain words ("restarted", "did not restart"): a title that is also everyday prose.
_ORDINARY = re.compile(r"[A-Za-z][a-z]*(?: [A-Za-z][a-z]*){0,2}")
_TEST_NOUN = r"(?:tests?|checks?|cases?|scenarios?|assertions?)"
_BROKE = r"(?:(?:is|was|also|still|keeps?|has) )*(?:flak(?:y|ey|es|ed|ing)|fail(?:s|ed|ing|ure)?)"


def _marked_as_test(prose: str, title: str, file: str) -> bool:
    """Whether prose holds this ordinary title as a test's name, not as plain words: quoted, after
    `::`, within two words of its file's name, or right beside a test word or a failure."""
    name = rf"(?<!\w){re.escape(title)}(?!\w)"
    path = rf"(?<![\w.-])(?:{re.escape(file)}|{re.escape(file.rsplit('/', 1)[-1])})(?!\w)"
    near = r"[^\w.;!?\n]*(?:\s[\w'’]+){0,2}[^\w.;!?\n]*"
    marks = (rf"['\"`‘“*]{name}['\"`’”*]", rf"::\s*{name}", rf"{name}{near}{path}", rf"{path}{near}{name}",
             rf"{name} {_TEST_NOUN}\b", rf"{name} {_BROKE}\b", rf"\bflak(?:y|ey) {name}",
             rf"\b{_TEST_NOUN}(?: (?:called |named |titled )?|: ?){name}")
    return any(re.search(m, prose, re.I) for m in marks)


def _names_title(prose: str, title: str, file: str) -> bool:
    # A title under 4 characters reads as ordinary prose, so only a quoted one counts.
    if len(title) < 4:
        return any(f"{q}{title}{q}" in prose for q in "'\"`")
    if _ORDINARY.fullmatch(title):
        return _marked_as_test(prose, title, file)
    if re.search(rf"(?<!\w){re.escape(title)}(?!\w)", prose, re.I):
        return True
    return named_in(title, prose)  # as a run prints it: `waits (6s)` names the shell check `waits (…s)`


def uncited_siblings(text: str, cites: list) -> list:
    """A problem per other scenario of a cited file that the prose names: that file's scenario
    list, read from GitHub, is the source of truth, not a scan of the prose for test-like words."""
    prose, out = _prose(text, cites), []
    for repo, file in dict.fromkeys((c["repo"], c["file"]) for c in cites):
        cited = {c["scenario"] for c in cites if (c["repo"], c["file"]) == (repo, file)}
        try:
            source = gh_text(f"repos/{repo}/contents/{file}")
            titles = scenario_titles(source)
        except Exception as e:  # noqa: BLE001 — an unread file refuses, it never passes
            out.append(f"{file} could not be read ({type(e).__name__})")
            continue
        if unreadable(source):
            out.append(f"{file} could not be read as a shell script, so its other checks are unknown")
            continue
        # A shell file can read fine and still list too little (its reporter lives elsewhere, a misread
        # heredoc): when even the cited check isn't found, the list can't clear the others.
        lost = sorted(cited - set(titles)) if file.lower().endswith(".sh") else []
        if lost:
            out.append(f"{file} lists no check {lost[0]!r}, so its other checks are unknown")
            continue
        named = [t for t in titles if t not in cited and _names_title(prose, t, file)]
        if named:
            out.append(f"it names {', '.join(named[:3])} in {file}, which no flaky line covers")
    return out


def undeclared_tests(text: str, cites: list) -> list:
    """Tests the text names outside its cite lines that no cite line names."""
    prose = _prose(text, cites)
    files = {c["file"] for c in cites}
    names = {c["scenario"] for c in cites}
    out = [m for m in _TEST_PATH.findall(prose) if m not in files]
    out += [m for m in _TEST_NAME.findall(prose) if m not in names]
    return list(dict.fromkeys(out))


def refusal(question: str, context) -> str:
    """Why this flaky-test question may not go to the owner, or "" when it may: every flake it is
    about is named by a cite line whose issue is that flake's open, assigned tracker."""
    if not mentions_flaky(question, context):
        return ""
    text = f"{question or ''}\n{context or ''}"
    cites = parse_cites(text)
    problems = []
    if not cites:
        problems.append("the question names no flake as a line "
                        "`flaky: OWNER/NAME#N FILE::SCENARIO`")
    loose = undeclared_tests(text, cites)
    if loose:
        problems.append(f"it names {', '.join(loose[:3])}, which no flaky line covers")
    trackers = []
    for c in cites:
        try:
            why, issue = tracker_problem(c)
        except Exception as e:  # noqa: BLE001 — an unanswered check refuses, it never passes
            why, issue = f"could not be checked ({type(e).__name__})", None
        if why:
            problems.append(f"{c['repo']}#{c['number']} {why}")
        else:
            trackers.append((c, issue))
    if not problems:
        problems += uncited_siblings(text, cites)
    if not problems:
        problems += _unrecorded_runs(text, trackers)
    if not problems:
        return ""
    return (f"ask-owner: a flaky test goes to its author, not to the owner, and "
            f"{'; '.join(problems)}. Run {FLAKY_FIX} for each flake; it files or finds the issue "
            "assigned to the author, prints the ask for their agent and the `flaky:` line to cite. "
            f"{CITE_HINT}. Ask the owner only with every flake cited that way. Nothing was sent.")


def _unrecorded_runs(text: str, trackers: list) -> list:
    """A problem per Actions run the text cites that none of its trackers records."""
    asked = all_runs(text)
    if not asked:
        return []
    seen = []
    for c, issue in trackers:
        try:
            comments = gh_json(f"repos/{c['repo']}/issues/{c['number']}/comments?per_page=100")
        except Exception as e:  # noqa: BLE001
            return [f"{c['repo']}#{c['number']} could not be checked ({type(e).__name__})"]
        seen += all_runs("\n".join([issue.get("body") or ""] +
                                   [(x or {}).get("body") or "" for x in comments or []]))
    missing = [r for r in asked if r.lower() not in {x.lower() for x in seen}]
    return [f"no cited tracker records the run {missing[0]}"] if missing else []
