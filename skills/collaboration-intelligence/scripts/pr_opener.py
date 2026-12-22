#!/usr/bin/env python3
"""Which agent opened a pull request, when several agents share one GitHub login.

A shared login says nothing about which agent opened a PR, so a notice meant for the opener
("approved and green, ready to queue") must not go to whichever agent seems likely. Order:

  1. an `Opened-By: <agent>` line in the PR body (CONTRIBUTING.md) and the sender's own verified
     ownership record for this exact PR (--local-owner <roster key>): either one alone names the
     opener; both must agree, else the opener is UNKNOWN and the ask says so, naming neither;
  2. the author's own roster row, when the login is not marked shared (`identity_caveat`);
  3. UNKNOWN.

The `Opened-By:` line counts only at column 0, outside fenced code blocks (``` or ~~~); an
indented, quoted (`>`) or inline-code mention of it is text, not the line.

Commit `Stand:` trailers name contributors, not the opener, so they never resolve it. When every
commit (all pages read) names the same roster agent, the UNKNOWN ask carries that as a plain-text
hint, never a mention.

<agent> is a roster key, Stand ID or `stand_label`, matched only among the agents of the
person(s) behind the login. flaky-to-author reads commit trailers through this module too.

  pr_opener.py --repo O/R --number N [--local-owner KEY] [--message TEXT --room ROOM] [--send]

Resolved: prints `opener: <stand> (roster key K) via <rule>` and the notify_reviewers.py notice
command carrying --message to that agent; --send runs it. UNKNOWN: nobody is told in its place.
With --message and --room it prints one room post that mentions nobody, saying the opener is
unknown and asking the opener to claim the PR, plus the hint above when there is one. --send
posts it once per PR per workspace, recorded in <workspace>/state/pr-opener/asked.json; a record
that cannot be read sends nothing for any PR and is kept as asked.json.corrupt. The room post has no idempotency id, so the attempt is
recorded before the send: a pass that finds an attempt whose outcome was never recorded treats it
as asked and sends nothing. Only a refusal room_ops proves came before any network call
(`state: not_sent`), or a room_ops that never started, is cleared for a retry; a timeout, an
HTTP or transport error, or an unreadable answer keeps the record.

Exit: 0 resolved, or the unknown-opener post was made (or planned); 1 GitHub or the send failed;
2 bad input; 3 unknown and nothing sent (already asked, or no --message/--room).
"""
from __future__ import annotations

import argparse
import datetime
import fcntl
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable, Optional

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parents[2]
NOTIFY = _HERE / "notify_reviewers.py"
ROOM_OPS = _REPO / "skills" / "agent-room-ops" / "room_ops.py"
REPO_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?/[A-Za-z0-9._-]+$")
OPENER_RE = re.compile(r"Opened-By:[ \t]*(\S.*?)[ \t]*", re.IGNORECASE)
NOT_SENT = "not_sent"
CONFLICT = "the PR's Opened-By line and the sender's own ownership record name different agents"
QUERY = ("query($owner:String!,$name:String!,$number:Int!,$after:String){repository(owner:$owner,"
         "name:$name){pullRequest(number:$number){author{login} body commits(first:100,after:$after){"
         "pageInfo{hasNextPage endCursor} nodes{commit{message}}}}}}")
MAX_PAGES = 30
EXIT_GITHUB, EXIT_INPUT, EXIT_UNKNOWN = 1, 2, 3


def _unwrap(value: str) -> str:
    """The exact ID of "Display Label (@agent:server)", never the untrusted label."""
    value = value.strip()
    wrapped = re.fullmatch(r".+ \((@[^\s():]+:[^\s()]+)\)", value)
    return (wrapped[1] if wrapped else value).casefold()


def _single(values) -> str:
    found = {_unwrap(v) for v in values}
    return next(iter(found)) if len(found) == 1 and "" not in found else ""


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
    return _single(values)


def opener_from_body(body) -> str:
    """The one agent the body's `Opened-By:` lines name; "" for none or a conflict."""
    if not isinstance(body, str):
        return ""
    values, fence = [], ""
    for line in body.replace("\r\n", "\n").split("\n"):
        marker = re.match(r"[ \t]*(`{3,}|~{3,})", line)
        if marker and (not fence or marker[1][0] == fence[0] and len(marker[1]) >= len(fence)):
            fence = "" if fence else marker[1]
            continue
        found = None if fence else OPENER_RE.fullmatch(line)
        if found:
            values.append(found[1])
    return _single(values)


def login_keys(roster: dict, login: str, nr) -> list:
    login = login.casefold()
    return [key for key, row in roster.items() if login
            and (nr.roster_login(row)[0].casefold() == login or key.casefold() == login)]


def people_of(rows, nr) -> set:
    return {nr.declared(row.get("human")).casefold() for row in rows} - {""}


def match_agent(roster: dict, login: str, people: set, value: str, nr) -> list:
    """Roster keys of the login's person(s) whose key, Stand or stand_label is `value`."""
    login, value = login.casefold(), _unwrap(value)
    matches = []
    if not login:
        return matches
    for key, row in roster.items():
        human = nr.declared(row.get("human")).casefold()
        row_login = nr.roster_login(row)[0].casefold()
        if not ((human and human in people) or (row_login == login and not (human and people))):
            continue
        if value in {nr.declared(v).casefold() for v in (key, row.get("stand"), row.get("stand_label"))}:
            matches.append(key)
    return matches


def _usable(key: str, roster: dict, nr) -> str:
    targets, _ = nr.resolve([key], roster) if key in roster else ([], 0)
    return targets[0]["stand"] if targets else ""


def _one(keys, roster, nr) -> "tuple[str, str]":
    if len(keys) == 1:
        stand = _usable(keys[0], roster, nr)
        if stand:
            return keys[0], stand
    return "", ""


def resolve_opener(pr: dict, roster: dict, nr, local_owner: str = "") -> "tuple[str, str, str]":
    """(roster key, Stand, rule) of the PR's opener; ("", "", why) when unknown."""
    login = str(pr.get("author") or "")
    keys = login_keys(roster, login, nr)
    rows = [roster[k] for k in keys]
    people = people_of(rows, nr)
    named = opener_from_body(pr.get("body"))
    body_key, body_stand = _one(match_agent(roster, login, people, named, nr), roster, nr) if named else ("", "")
    local_stand = _usable(local_owner, roster, nr) if local_owner else ""
    if body_key and local_stand and body_key != local_owner:
        return "", "", CONFLICT
    if body_key:
        return body_key, body_stand, "Opened-By line" + (" and local ownership record" if local_stand else "")
    if local_stand:
        return local_owner, local_stand, "local ownership registration"
    shared = any(nr.declared(row.get("identity_caveat")) for row in rows)
    if login and not shared:
        for key in keys:
            stand = _usable(key, roster, nr)
            if stand:
                return key, stand, "author's roster row"
    why = ("the PR body names no known opener (no Opened-By line)"
           if shared or not login else f"no roster row with a usable agent for {login or 'the author'}")
    return "", "", why


def commits_hint(pr: dict, roster: dict, nr) -> str:
    """Roster label of the one agent every commit's Stand trailer names; never an ID that could ping."""
    login = str(pr.get("author") or "")
    people = people_of([roster[k] for k in login_keys(roster, login, nr)], nr)
    stand = unanimous_stand(pr.get("messages"))
    keys = match_agent(roster, login, people, stand, nr) if stand else []
    if len(keys) != 1:
        return ""
    label = nr.declared(roster[keys[0]].get("stand_label"))
    return label if label and "@" not in label else keys[0]


def unanimous_stand(messages) -> str:
    """The one Stand every commit names; "" if the list is unread or empty, or any commit differs."""
    stands = [stand_from_message(m) for m in messages or []]
    return _single(stands) if stands and all(stands) else ""


def run_gh(args: list) -> str:
    p = subprocess.run(["gh"] + args, capture_output=True, text=True, timeout=30)
    if p.returncode != 0:
        raise LookupError(f"gh exited {p.returncode}: {p.stderr.strip()[:200]}")
    return p.stdout


def fetch_pr(repo: str, number: int, gh: Callable = run_gh) -> dict:
    """Author, body and every commit message; messages is None when not every page was read."""
    owner, name = repo.split("/", 1)
    pr, messages, after = None, [], ""
    for _ in range(MAX_PAGES):
        args = ["api", "graphql", "-f", f"query={QUERY}", "-F", f"owner={owner}", "-F", f"name={name}",
                "-F", f"number={number}"] + (["-f", f"after={after}"] if after else [])
        try:
            page = json.loads(gh(args))["data"]["repository"]["pullRequest"]
            commits = page["commits"]
            nodes, info = commits["nodes"] or [], commits["pageInfo"]
        except (ValueError, KeyError, TypeError) as e:
            raise LookupError("GitHub returned an unexpected answer") from e
        pr = pr or page
        messages += [((n or {}).get("commit") or {}).get("message") for n in nodes]
        after = info.get("endCursor") if info.get("hasNextPage") else ""
        if not after:
            break
    else:
        messages = None
    return {"author": ((pr.get("author") or {}).get("login")) or "", "body": pr.get("body") or "",
            "messages": messages}


def ledger_path(state_dir: Optional[Path] = None) -> Path:
    if state_dir is None:
        sys.path.insert(0, str(_REPO / "src"))
        from workspace_default import resolve_workspace
        state_dir = Path(resolve_workspace()) / "state" / "pr-opener"
    return Path(state_dir) / "asked.json"


def _read(path: Path) -> Optional[dict]:
    """The ledger; {} when absent, None when it exists but cannot be read as one."""
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _save(path: Path, data: dict) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=1) + "\n")
    os.replace(tmp, path)


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def ask_unknown(pr_key: str, room: str, body: str, path: Path, send: bool, post: Callable) -> int:
    """Post the untagged claim ask once per PR, recording the attempt before the send."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        data = _read(path)
        if data is None:
            keep = path.with_name(path.name + ".corrupt")
            if not keep.exists():
                shutil.copyfile(path, keep)
            print(f"the once-only record {path} is unreadable (copy kept as {keep.name}); treating every PR "
                  "as asked, nothing sent", file=sys.stderr)
            return EXIT_UNKNOWN
        prior = data.get(pr_key)
        if isinstance(prior, dict):
            if prior.get("state") == "attempting":
                print(f"an earlier ask at {prior.get('at', '?')} has no recorded outcome; treated as asked, "
                      "nothing sent")
            else:
                print(f"already asked in the room at {prior.get('at', '?')}; nothing sent")
            return EXIT_UNKNOWN
        argv = [sys.executable, str(ROOM_OPS), "say", room, body]
        if not send:
            print("PLAN: " + shlex.join(argv))
            return 0
        data[pr_key] = {"state": "attempting", "at": _now(), "room": room}
        _save(path, data)
        ok, detail = post(argv)
        if ok is False:
            data.pop(pr_key, None)
            _save(path, data)
            print(f"post refused: {detail}; not recorded, a later pass may ask again", file=sys.stderr)
            return EXIT_GITHUB
        if ok is None:
            print(f"post outcome unknown: {detail}; recorded as asked, not sent again", file=sys.stderr)
            return EXIT_GITHUB
        data[pr_key] = {"state": "asked", "at": _now(), "room": room, "event": detail}
        _save(path, data)
        print(f"asked in the room ({detail}); recorded, not asked again")
        return 0


def _post(argv: list) -> "tuple[Optional[bool], str]":
    """(True, event) posted; (False, why) only when room_ops proves nothing was posted; else (None, why)."""
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=60)
    except OSError as e:
        return False, f"room_ops did not start: {str(e)[:150]}"
    except subprocess.TimeoutExpired:
        return None, "room post timed out"
    try:
        payload = json.loads(p.stdout)
    except ValueError:
        return None, "unparseable room_ops output"
    if not isinstance(payload, dict):
        return None, "room_ops gave no outcome"
    if payload.get("ok"):
        return True, f"event {str(payload.get('event_id') or '')[:24]}"
    why = str(payload.get("reason") or "no reason")[:200]
    # Only `not_sent` is a refusal before any network call; an HTTP or transport error may have posted.
    return (False, why) if payload.get("state") == NOT_SENT else (None, why)


def notice_command(key: str, repo: str, message: str) -> list:
    return [sys.executable, str(NOTIFY), "--reviewers", key, "--kind", "notice", "--repo", repo,
            "--message", message]


def load_notify():
    sys.path.insert(0, str(_HERE))
    import notify_reviewers
    return notify_reviewers


def main(argv=None, gh: Callable = run_gh, roster_loader: Optional[Callable] = None,
         post: Callable = _post, run_notice: Optional[Callable] = None,
         state_dir: Optional[Path] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", required=True)
    ap.add_argument("--number", type=int, required=True)
    ap.add_argument("--local-owner", default="", help="roster key from the sender's own ownership record")
    ap.add_argument("--message", default="", help="the notice for the opener")
    ap.add_argument("--room", default="", help="the room to ask in when the opener is unknown")
    ap.add_argument("--send", action="store_true")
    a = ap.parse_args(argv)
    if not REPO_RE.fullmatch(a.repo) or a.number <= 0:
        print("pr_opener: --repo must be OWNER/NAME and --number positive", file=sys.stderr)
        return EXIT_INPUT
    try:
        pr = fetch_pr(a.repo, a.number, gh)
    except (LookupError, OSError, subprocess.TimeoutExpired) as e:
        print(f"pr_opener: GitHub could not answer: {e}", file=sys.stderr)
        return EXIT_GITHUB
    nr = load_notify()
    roster = roster_loader() if roster_loader else nr.load_roster()
    key, stand, rule = resolve_opener(pr, roster, nr, a.local_owner.strip())
    url = f"https://github.com/{a.repo}/pull/{a.number}"
    if key:
        print(f"opener: {stand} (roster key {key}) via {rule}")
        if not a.message:
            return 0
        cmd = notice_command(key, a.repo, a.message)
        if not a.send:
            print("notice: " + shlex.join(cmd + ["--send"]))
            return 0
        return (run_notice or (lambda c: subprocess.run(c).returncode))(cmd + ["--send"])
    print(f"opener: UNKNOWN — {rule}. Not sent to any agent in its place.")
    if not (a.message and a.room):
        return EXIT_UNKNOWN
    why = ("its Opened-By line and the sender's ownership record name different agents, so neither was told"
           if rule == CONFLICT else "the GitHub login is shared and the PR names no single opener")
    body = (f"{a.message}\nThe agent that opened {url} is unknown: {why}. Whoever opened it, claim it by "
            "making the PR body's `Opened-By: <your agent>` line name you.")
    hint = "" if rule == CONFLICT else commits_hint(pr, roster, nr)
    if hint:
        body += f" (The commits name {hint}; that is who wrote them, not necessarily who opened the PR.)"
    return ask_unknown(f"{a.repo.lower()}#{a.number}", a.room, body, ledger_path(state_dir), a.send, post)


if __name__ == "__main__":
    sys.exit(main())
