#!/usr/bin/env python3
"""Send a flaky test to the test's author, not to the owner.

Usage:
  python3 skills/flaky-to-author/scripts/flaky-to-author.py --repo OWNER/NAME --test-file PATH --scenario NAME \\
      --run URL [--issue N] [--not-a-duplicate REASON] [--task ID] [--dry-run]

Steps, all against the repo's default branch on GitHub:
  1. Find the scenario in the test file with flaky_key.scenarios(): a Python test `def` or
     `class` (its body runs to the next line indented no deeper), or a quoted title of a
     test()/it()/describe() call, `.each` table forms included, or a pytest parametrize id (its
     extent runs until that line's brackets close), or a top-level key of the object a
     `defineSurface('name', {...})` call registers (from the key to the end of its value).
  2. Name the author with GraphQL `blame` over those lines. The author is the GitHub login whose
     commits last touched the most of the scenario's lines. A tie goes to the login that wrote the
     scenario's declaration line (not a preceding decorator). Lines from commits with no linked GitHub account, or
     from a `[bot]` account, count for nobody.
  3. Find the open tracker issue: its body carries the hidden key (flaky_key.py) naming exactly
     this repo, PATH and NAME. --issue N must be such a tracker too, or nothing is written. With
     none, after the duplicate-check gate (skills/proactive-loop/scripts/gh-duplicate-check.py)
     passes, open "flaky: NAME in PATH" carrying that key. Either way it is assigned to the author
     and records the run. --run must be an Actions run (or job) permalink in --repo; only the link
     rebuilt from its ids is published.
     It then prints the line `flaky: OWNER/NAME#N PATH::NAME` that a question to the owner about
     this flake must carry (this skill's owner-question gate, flaky_gate.py, refuses one without it).
  4. Look the author up in the collaboration-intelligence reviewer roster (the loader
     notify_reviewers.py uses), print their agent, and print the notify_reviewers.py command
     that sends them the ask.

The default branch is resolved to one commit, and both the file read and the blame use it.

--dry-run reads GitHub and the roster but opens, assigns and comments on nothing; its ask is a
preview without --send and no `flaky:` line is printed.

Exit: 0 done; 1 GitHub could not answer, or bad input; 3 no author can be named (the scenario
is missing, more than one scenario in the file has that title, or no line has a login); 4 the author
has no agent in the roster (the issue is still filed); 5 the duplicate-check gate did not pass;
6 --issue N is not this scenario's open tracker.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Callable, Optional

REPO = Path(__file__).resolve().parents[3]  # lint-workspace-resolution: allow-repo-root
DUP_CHECK = REPO / "skills" / "proactive-loop" / "scripts" / "gh-duplicate-check.py"
sys.path.insert(0, str(Path(__file__).resolve().parent))
from flaky_key import (CITE_HINT, canonical_run, cite_line, key_extent, key_matches, make_key,  # noqa: E402
                       read_key, runs_in, scenarios)

NOTIFY = Path("skills") / "collaboration-intelligence" / "scripts" / "notify_reviewers.py"

EXIT_GITHUB, EXIT_NO_AUTHOR, EXIT_NO_AGENT, EXIT_DUPLICATE, EXIT_NOT_TRACKER = 1, 3, 4, 5, 6
_REPO_SLUG = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?/[A-Za-z0-9._-]+$")
# Local paths, room ids and handles, and host names never go into an issue.
_PRIVATE = re.compile(r"/(?:Users|home|private)/|![\w-]+:[\w.-]+|@[\w.-]+:[\w.-]+|\b[\w-]+\.local\b")

BLAME_QUERY = """
query($owner: String!, $name: String!, $ref: String!, $path: String!) {
  repository(owner: $owner, name: $name) {
    object(expression: $ref) {
      ... on Commit {
        blame(path: $path) {
          ranges { startingLine endingLine commit { oid author { user { login } } } }
        }
      }
    }
  }
}
"""


class GhError(RuntimeError):
    """A gh call failed; the message says which."""


class UncertainScenario(ValueError):
    """The scenario is in the file, but which lines are its own can't be read statically."""


class AmbiguousScenario(ValueError):
    """More than one scenario in the file has this title; `lines` are their 1-based lines."""

    def __init__(self, lines: list):
        super().__init__(lines)
        self.lines = lines


def run_gh(args: list) -> str:
    try:
        p = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise GhError(f"gh {args[0]}: {type(e).__name__}: {e}") from e
    if p.returncode != 0:
        raise GhError(f"gh {' '.join(args[:3])}: rc={p.returncode} {p.stderr.strip()[:200]}")
    return p.stdout


def run_dup_check(repo: str, title: str) -> "tuple[int, str]":
    if not DUP_CHECK.is_file():
        return 2, f"the duplicate-check gate is not installed ({DUP_CHECK.name} missing)"
    p = subprocess.run([sys.executable, str(DUP_CHECK), "--repo", repo, "--title", title],
                       capture_output=True, text=True, timeout=300)
    return p.returncode, (p.stdout + p.stderr).strip()


def load_notify():
    spec = importlib.util.spec_from_file_location("notify_reviewers", REPO / NOTIFY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _json(gh: Callable, args: list):
    out = gh(args)
    try:
        return json.loads(out)
    except ValueError as e:
        raise GhError(f"gh {' '.join(args[:3])}: unparseable output") from e


def default_branch(gh: Callable, repo: str) -> str:
    return gh(["api", f"repos/{repo}", "--jq", ".default_branch"]).strip()


def head_sha(gh: Callable, repo: str, branch: str) -> str:
    """The branch's commit now, so the file read and the blame see the same tree."""
    sha = gh(["api", f"repos/{repo}/commits/{branch}", "--jq", ".sha"]).strip()
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise GhError(f"{branch} did not resolve to a commit sha")
    return sha


def file_text(gh: Callable, repo: str, path: str, ref: str) -> str:
    return gh(["api", "-H", "Accept: application/vnd.github.raw",
               f"repos/{repo}/contents/{path}?ref={ref}"])


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _code(line: str, comment: str) -> str:
    """The line without its one-line string literals and trailing comment, for bracket counting."""
    out, quote, escaped = [], "", False
    for ch in line:
        if quote:
            escaped, quote = (False, quote) if escaped else (ch == "\\", "" if ch == quote else quote)
            continue
        if ch in "'\"`":
            quote = ch
            continue
        out.append(ch)
    return "".join(out).split(comment)[0]


def _depth(code: str) -> int:
    return sum(code.count(c) for c in "([{") - sum(code.count(c) for c in ")]}")


def _python_extent(lines: list, i: int) -> "tuple[int, int]":
    base, start = _indent(lines[i]), i
    for k in range(i - 1, -1, -1):
        text = lines[k].strip()
        if text.startswith("@") and _indent(lines[k]) == base:
            start = k
        elif not text or (_indent(lines[k]) <= base and text[0] not in ")]}"):
            break
    j, depth = i, _depth(_code(lines[i], "#"))
    while depth > 0 and j < len(lines) - 1:
        j += 1
        depth += _depth(_code(lines[j], "#"))
    if not _code(lines[j], "#").rstrip().endswith(":"):
        return start + 1, j + 1
    end = j
    for k in range(j + 1, len(lines)):
        if not lines[k].strip():
            continue
        if _indent(lines[k]) <= base:
            break
        end = k
    return start + 1, end + 1


def _bracket_extent(lines: list, i: int) -> "tuple[int, int]":
    depth, opened = 0, False
    for k in range(i, len(lines)):
        for ch in _code(lines[k], "//"):
            if ch in "([{":
                depth, opened = depth + 1, True
            elif ch in ")]}":
                depth -= 1
        if opened and depth <= 0:
            return i + 1, k + 1
    return i + 1, len(lines)


def locate_with_declaration(text: str, scenario: str) -> "Optional[tuple[int, int, int]]":
    """1-based (first, last, declaration), using the same scenario matcher as the owner gate."""
    lines = text.splitlines()
    hits = [(i, kind) for title, i, kind in scenarios(text) if title == scenario]
    if len(hits) > 1:
        raise AmbiguousScenario([i + 1 for i, _ in hits])
    if not hits:
        return None
    i, kind = hits[0]
    if kind == "unsure-key":
        raise UncertainScenario("its object has an entry that can't be read (a spread, an accessor, a "
                                "computed or escaped key, or type arguments), which may replace it or "
                                "hide where it ends")
    if kind == "key":
        first, last = key_extent(text, scenario, i)
    else:
        first, last = _python_extent(lines, i) if kind == "def" else _bracket_extent(lines, i)
    return first, last, i + 1


def locate(text: str, scenario: str) -> "Optional[tuple[int, int]]":
    """1-based inclusive scenario extent; decorators are included for line counts."""
    span = locate_with_declaration(text, scenario)
    return span[:2] if span else None


def blame_lines(gh: Callable, repo: str, ref: str, path: str) -> list:
    """[(first, last, login or "", oid or "")] for every blame range of the file at ref."""
    owner, name = repo.split("/", 1)
    data = _json(gh, ["api", "graphql", "-f", f"query={BLAME_QUERY}", "-f", f"owner={owner}",
                      "-f", f"name={name}", "-f", f"ref={ref}", "-f", f"path={path}"])
    try:
        ranges = data["data"]["repository"]["object"]["blame"]["ranges"]
    except (KeyError, TypeError) as e:
        raise GhError(f"blame of {path} at {ref}: no ranges in the answer") from e
    out = []
    for r in ranges:
        commit = r.get("commit") or {}
        user = (commit.get("author") or {}).get("user") or {}
        out.append((int(r["startingLine"]), int(r["endingLine"]), user.get("login") or "",
                    commit.get("oid") or ""))
    return out


def name_author(ranges: list, first: int, last: int, declaration: Optional[int] = None
                ) -> "tuple[str, dict]":
    """(author login or "", lines per login) for lines first..last, by the rule in --help."""
    counts, first_login = {}, ""
    anchor = declaration if declaration is not None else first
    for lo, hi, login, *_ in ranges:
        if not login or login.lower().endswith("[bot]"):
            continue
        n = min(hi, last) - max(lo, first) + 1
        if n > 0:
            counts[login] = counts.get(login, 0) + n
        if lo <= anchor <= hi:
            first_login = login
    if not counts:
        return "", counts
    top = max(counts.values())
    leaders = [k for k, v in counts.items() if v == top]
    return (first_login if first_login in leaders else sorted(leaders)[0]), counts


def issue_title(scenario: str, test_file: str) -> str:
    return f"flaky: {scenario} in {test_file}"


def issue_body(repo: str, scenario: str, test_file: str, first: int, last: int, run: str) -> str:
    return (f"The test scenario `{scenario}` in `{test_file}` (lines {first}-{last} on the default "
            f"branch) failed intermittently.\n\nFailing run: {run}\n\n"
            "It is assigned to the scenario's main author by `git blame`, who is best placed to "
            "fix it. Filed by `skills/flaky-to-author/scripts/flaky-to-author.py`.\n\n"
            f"{make_key(repo, test_file, scenario)}\n")


def tracker_problem(issue: dict, repo: str, test_file: str, scenario: str) -> str:
    """Why `issue` is not this scenario's open tracker, or "" when it is."""
    if "pull_request" in issue:
        return "it is a pull request"
    if issue.get("state") != "open":
        return "it is not open"
    key = read_key(issue.get("body") or "")
    if key is None:
        return f"its body has no flaky key; add the line {make_key(repo, test_file, scenario)} to adopt it"
    if not key_matches(key, repo, test_file, scenario):
        return f"its key names {key['file']} / {key['scenario']}"
    return ""


def find_open_issue(gh: Callable, repo: str, test_file: str, scenario: str) -> Optional[dict]:
    q = f'repo:{repo} is:issue is:open in:title flaky "{scenario}"'
    items = _json(gh, ["api", "-X", "GET", "search/issues", "-f", f"q={q}", "-f", "per_page=30"])
    for it in items.get("items") or []:
        if not tracker_problem(it, repo, test_file, scenario):
            return it
    return None


def run_recorded(gh: Callable, repo: str, issue: dict, run: str) -> bool:
    if run in runs_in(issue.get("body") or "", repo):
        return True
    comments = _json(gh, ["api", f"repos/{repo}/issues/{issue['number']}/comments?per_page=100"])
    return any(run in runs_in((c or {}).get("body") or "", repo) for c in comments or [])


def _logins(issue: dict) -> list:
    return [(a or {}).get("login", "") for a in issue.get("assignees") or []]


def ensure_assigned(gh: Callable, repo: str, issue: dict, author: str) -> dict:
    if author.lower() in (x.lower() for x in _logins(issue)):
        return issue
    out = _json(gh, ["api", "-X", "POST", f"repos/{repo}/issues/{issue['number']}/assignees",
                     "-f", f"assignees[]={author}"])
    if author.lower() not in (x.lower() for x in _logins(out)):
        raise GhError(f"GitHub did not assign {author} to #{issue['number']} (not assignable in {repo}?)")
    return out


def find_agent(roster: dict, author: str, nr) -> "tuple[str, str, str]":
    """(roster key, Stand, why) for the author's agent; key "" when none."""
    keys = [k for k, row in roster.items() if nr.roster_login(row)[0].lower() == author.lower()]
    keys += [k for k in roster if k.lower() == author.lower() and k not in keys]
    if not keys:
        return "", "", f"no roster row names GitHub login {author}"
    for key in keys:
        targets, _ = nr.resolve([key], roster)
        if targets:
            return key, targets[0]["stand"], ""
    return "", "", f"roster row(s) {', '.join(keys)} for {author} have no usable agent"


def blame_commit(ranges: list, author: str, declaration: int, last: int) -> str:
    """Use the declaration's commit if it belongs to the winner, else a unique plurality."""
    counts = {}
    for lo, hi, login, oid in ranges:
        n = min(hi, last) - max(lo, declaration) + 1
        if n <= 0 or login != author:
            continue
        if lo <= declaration <= hi:
            return oid
        counts[oid] = counts.get(oid, 0) + n
    leaders = [oid for oid in counts if counts[oid] == max(counts.values())]
    return leaders[0] if len(leaders) == 1 else ""


def commit_stand(gh: Callable, repo: str, oid: str) -> str:
    """Read a single unambiguous Stand field from the final commit trailer block."""
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid):
        return ""
    try:
        message = _json(gh, ["api", f"repos/{repo}/commits/{oid}"])["commit"]["message"]
    except (GhError, KeyError, TypeError):
        return ""
    return stand_from_message(message)


def stand_from_message(message) -> str:
    """Read ordinary trailers or agreeing Stand lines in a GitHub squash body."""
    if not isinstance(message, str):
        return ""
    message = message.rstrip().replace("\r\n", "\n")
    parts = re.split(r"\n[ \t]*\n", message)
    if len(parts) < 2:
        return ""
    footer = [re.fullmatch(r"([A-Za-z0-9-]+):[ \t]*(.*)", line)
              for line in parts[-1].splitlines()]
    if not all(footer):
        return ""
    # GitHub puts squashed messages before a dashed separator, then its footer;
    # only that shape admits body Stand lines, not prose in an ordinary commit.
    squash = len(parts) >= 3 and re.fullmatch(r"-{8,}", parts[-2])
    if squash and any(m[1].casefold() == "co-authored-by" for m in footer):
        values = re.findall(r"^Stand:[ \t]*([^\n]*)$", "\n\n".join(parts[:-2]),
                            re.MULTILINE | re.IGNORECASE)
        values += [m[2] for m in footer if m[1].casefold() == "stand"]
    else:
        values = [m[2] for m in footer if m[1].casefold() == "stand"]
    stands = set()
    for value in values:
        value = value.strip()
        # The configured trailer is often "Display Label (@agent:server)".
        # Use only the exact ID, never the untrusted display label.
        wrapped = re.fullmatch(r".+ \((@[^\s():]+:[^\s()]+)\)", value)
        stands.add((wrapped[1] if wrapped else value).casefold())
    return next(iter(stands)) if len(stands) == 1 and "" not in stands else ""


def shared_default() -> str:
    try:
        config = json.loads((Path(__file__).resolve().parents[1] / "manifest.json").read_text())
        key = config.get("config", {}).get("default_shared_login_agent")
    except (OSError, ValueError, AttributeError):
        return ""
    return key.strip() if isinstance(key, str) else ""


def shared_agent(roster: dict, author: str, nr, gh: Callable, repo: str, oid: str
                 ) -> "tuple[str, str, str]":
    """Fallback only for a marked shared login, never an explicit refusal."""
    author = author.casefold()
    rows = [row for key, row in roster.items()
            if nr.roster_login(row)[0].casefold() == author or key.casefold() == author]
    if (not any(nr.declared(row.get("identity_caveat")) for row in rows)
            or any(row.get("allowlisted") is False or nr.stated_reason(row) for row in rows)):
        return "", "", ""
    people = {nr.declared(row.get("human")).casefold() for row in rows} - {""}
    stand = commit_stand(gh, repo, oid).casefold()
    if stand:
        matches = []
        for key, row in roster.items():
            human = nr.declared(row.get("human")).casefold()
            login = nr.roster_login(row)[0].casefold()
            if not ((human and human in people) or (login == author and not (human and people))):
                continue
            fields = (key, row.get("stand"), row.get("stand_label"))
            if stand in {nr.declared(value).casefold() for value in fields}:
                matches.append(key)
        if len(matches) == 1:
            targets, _ = nr.resolve(matches, roster)
            if targets:
                return matches[0], targets[0]["stand"], "Stand trailer"
    key = shared_default()
    if key in roster:
        targets, _ = nr.resolve([key], roster)
        if targets:
            return key, targets[0]["stand"], "shared-login manifest default"
    return "", "", ""


def notify_command(key: str, repo: str, message: str, task: str = "", send: bool = True) -> str:
    argv = ["python3", str(NOTIFY), "--reviewers", key, "--kind", "ask", "--repo", repo,
            "--allow-single", "a flaky test goes to its author", "--message", message]
    if task:
        argv += ["--task", task]
    return " ".join(shlex.quote(a) for a in argv + (["--send"] if send else []))


def main(argv=None, gh: Callable = run_gh, dup_check: Callable = run_dup_check,
         roster_loader: Optional[Callable] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", required=True, help="OWNER/NAME")
    ap.add_argument("--test-file", required=True, help="the test file, relative to the repo root")
    ap.add_argument("--scenario", required=True, help="the test's name as written in the file")
    ap.add_argument("--run", required=True, help="URL of the run where it failed")
    ap.add_argument("--issue", type=int, default=None, help="use this issue instead of searching")
    ap.add_argument("--not-a-duplicate", metavar="REASON", default="",
                    help="open a new issue although the duplicate-check gate named candidates")
    ap.add_argument("--task", default="", help="task id, passed on to notify_reviewers.py")
    ap.add_argument("--dry-run", action="store_true", help="open, assign and comment on nothing")
    a = ap.parse_args(argv)
    path = a.test_file.strip()
    path = path[2:] if path.startswith("./") else path
    run = canonical_run(a.run, a.repo) if _REPO_SLUG.match(a.repo) else None
    if run is None or path.startswith("/"):
        print("flaky-to-author: --repo must be OWNER/NAME, --test-file repo-relative and --run a "
              "run permalink in that repo (https://github.com/OWNER/NAME/actions/runs/ID[/job/ID])",
              file=sys.stderr)
        return EXIT_GITHUB
    a.run = run
    if _PRIVATE.search(" ".join((path, a.scenario, a.run))):
        print("flaky-to-author: an argument carries a local path, room id or host name; it would "
              "be published in the issue. Nothing was done.", file=sys.stderr)
        return EXIT_GITHUB
    try:
        branch = default_branch(gh, a.repo)
        ref = head_sha(gh, a.repo, branch)
        try:
            span = locate_with_declaration(file_text(gh, a.repo, path, ref), a.scenario)
        except AmbiguousScenario as amb:
            print(f"flaky-to-author: {len(amb.lines)} scenarios in {path} on {branch} are titled "
                  f"{a.scenario!r} (lines {', '.join(map(str, amb.lines))}); no author can be named. "
                  "Rename one, or ask the team, not the owner.", file=sys.stderr)
            return EXIT_NO_AUTHOR
        except UncertainScenario as why:
            print(f"flaky-to-author: scenario {a.scenario!r} in {path} on {branch}: {why}; no author "
                  "can be named. Ask the team, not the owner.", file=sys.stderr)
            return EXIT_NO_AUTHOR
        if span is None:
            print(f"flaky-to-author: no scenario {a.scenario!r} in {path} on {branch}; no author can "
                  "be named", file=sys.stderr)
            return EXIT_NO_AUTHOR
        first, last, declaration = span
        ranges = blame_lines(gh, a.repo, ref, path)
        author, counts = name_author(ranges, first, last, declaration)
    except GhError as e:
        print(f"flaky-to-author: GitHub could not answer: {e}", file=sys.stderr)
        return EXIT_GITHUB
    print(f"scenario: {path}:{first}-{last} on {branch} at {ref[:12]}")
    if not author:
        print(f"flaky-to-author: no line of {a.scenario} has a GitHub login in blame; no author "
              "can be named. Ask the team, not the owner.", file=sys.stderr)
        return EXIT_NO_AUTHOR
    print(f"author: {author} ({counts[author]} of {last - first + 1} lines; others: "
          + (", ".join(f"{k} {v}" for k, v in sorted(counts.items()) if k != author) or "none") + ")")

    rc, issue_url = 0, ""
    try:
        issue_url, rc = _issue(a, gh, dup_check, path, first, last, author)
    except GhError as e:
        print(f"flaky-to-author: GitHub could not answer: {e}", file=sys.stderr)
        rc = EXIT_GITHUB
    number = issue_url.rstrip("/").rsplit("/", 1)[-1]
    if not rc and not a.dry_run and number.isdigit():
        print(f"cite: {cite_line(a.repo, int(number), path, a.scenario)}")
        print(f"Cite hint: {CITE_HINT}.")

    rule = "direct roster match"
    try:
        nr = load_notify()
        roster = roster_loader() if roster_loader else nr.load_roster()
        key, stand, why = find_agent(roster, author, nr)
        if not key:
            key, stand, fallback = shared_agent(
                roster, author, nr, gh, a.repo, blame_commit(ranges, author, declaration, last))
            if fallback:
                rule = fallback
    except (SystemExit, Exception) as e:  # noqa: BLE001 — a missing roster is "no agent", said why
        key, stand, why = "", "", f"roster unreadable: {e}"
    if not key:
        print(f"agent: NONE — {why}. Add the author's row to the reviewer roster, or reach them "
              "on GitHub through the issue.", file=sys.stderr)
        return rc or EXIT_NO_AGENT
    print(f"agent: {stand} (roster key {key}) via {rule}")
    if rc:
        return rc
    if a.dry_run:
        msg = f"Flaky test {a.scenario} in {path} (failing run: {a.run}): preview only."
        print("ask (dry run — not sent, not assigned): "
              f"{notify_command(key, a.repo, msg, a.task, send=False)}")
        return rc
    recipient = ("you as its author" if rule != "shared-login manifest default"
                 else "the shared GitHub login; you are its default triage agent")
    msg = (f"Flaky test {a.scenario} in {path} is assigned to {recipient}: {issue_url} "
           f"(failing run: {a.run}). Could you take a look?")
    print(f"ask: {notify_command(key, a.repo, msg, a.task)}")
    return rc


def _issue(a, gh: Callable, dup_check: Callable, path: str, first: int, last: int,
           author: str) -> "tuple[str, int]":
    """(issue URL or "", exit code) after finding or opening the issue, assigned to author."""
    if a.issue is not None:
        issue = _json(gh, ["api", f"repos/{a.repo}/issues/{a.issue}"])
        why = tracker_problem(issue, a.repo, path, a.scenario)
        if why:
            print(f"flaky-to-author: #{a.issue} is not the open tracker of {a.scenario} in {path}: "
                  f"{why}. Nothing was written.", file=sys.stderr)
            return "", EXIT_NOT_TRACKER
    else:
        issue = find_open_issue(gh, a.repo, path, a.scenario)
    if issue is not None:
        url = issue.get("html_url", "")
        if a.dry_run:
            print(f"issue: {url} (dry run: would assign {author} and link the run)")
            return url, 0
        issue = ensure_assigned(gh, a.repo, issue, author)
        if not run_recorded(gh, a.repo, issue, a.run):
            comment = f"Failed again: {a.run}"
            gh(["api", "-X", "POST", f"repos/{a.repo}/issues/{issue['number']}/comments",
                "-f", f"body={comment}"])
        print(f"issue: {url} (assigned to {author})")
        return url, 0
    title = issue_title(a.scenario, path)
    body = issue_body(a.repo, a.scenario, path, first, last, a.run)
    if a.not_a_duplicate:
        print(f"duplicate check skipped: {a.not_a_duplicate}")
    else:
        drc, out = dup_check(a.repo, title)
        if out:
            print(out)
        if drc != 0:
            print("flaky-to-author: the duplicate-check gate did not pass; nothing was opened. If a "
                  "candidate is this scenario's issue, re-run with --issue N; if none is, re-run "
                  "with --not-a-duplicate '<reason>'.", file=sys.stderr)
            return "", EXIT_DUPLICATE
    if a.dry_run:
        print(f"issue: none open (dry run: would open {title!r} assigned to {author})")
        return "", 0
    made = _json(gh, ["api", "-X", "POST", f"repos/{a.repo}/issues", "-f", f"title={title}",
                      "-f", f"body={body}", "-f", f"assignees[]={author}"])
    made = ensure_assigned(gh, a.repo, made, author)
    url = made.get("html_url", "")
    print(f"issue: {url} (opened, assigned to {author})")
    return url, 0


if __name__ == "__main__":
    sys.stdout.reconfigure(line_buffering=True)
    sys.exit(main())
