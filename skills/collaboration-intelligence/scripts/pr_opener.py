#!/usr/bin/env python3
"""Which agent opened a pull request, when several agents share one GitHub login.

A shared login says nothing about which agent opened a PR, so a notice meant for the opener
("approved and green, ready to queue") must not go to whichever agent seems likely. Order:

  1. the sender's own verified ownership record for this exact PR (--local-owner <roster key>)
     and, in a private repository only, an `Opened-By: <agent>` line in the PR body
     (CONTRIBUTING.md): either one alone names the opener; both must agree, else the opener is
     UNKNOWN and the ask says so, naming neither. On a repository GitHub does not report as
     private the line is ignored, so a public line routes nothing;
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
that cannot be read sends nothing for any PR and is kept as asked.json.corrupt. The room post has
no idempotency id, so the attempt is recorded (`attempting`) before the send, then its outcome:
`asked` (an event id came back), `unconfirmed` (room_ops answered but gave no event id), or
`unknown` (a timeout, an HTTP or transport error, or an unreadable answer). None of those is sent
again. Only a refusal room_ops proves came before any network call (`state: not_sent`), or a
room_ops that never started, is cleared for a retry.

Claiming: on a public repository the ask says to reply in the room. A room reply is not proof of
who opened a PR, so nothing here reads replies: the sender's agent or person judges the claim and
re-runs with --local-owner <roster key> --message ... --send. When the PR has a record here, that
notice goes through the same once-only policy as the ask (deliver_once): `notifying` before the
send; `notified` only with a confirmed event id; a refusal before sending restores the record;
anything else, including no event id, is `notice_unknown`, never resent (exit 5); a stale
`notifying` gets the same aged look-up. notify_reviewers reports the outcome (--outcome-json).
With no record a resolved notice is sent unrecorded.

An `attempting` (or `notifying`) record means the send was cut off before its outcome was written; it is never
sent again. Younger than PR_OPENER_LOOKUP_AFTER_HOURS (manifest config, default 24) it counts as
asked. Older, the room's latest messages are read once for the earlier post: it counts only
when its sender is the actor recorded with that attempt, its text hash matches, it carries an
event id, and it has a timestamp at or after the recorded attempt time. A record with no actor,
a message with no timestamp or one that predates the attempt is never a receipt. Found, it is
recorded as asked;
not found or not readable, it is recorded as `unknown` and reported once as needing a person
(exit 5). A miss in recent history is not proof the post never landed.

Exit codes:
  0  resolved; or the unknown-opener ask was posted, planned, or found by the look-up
  1  GitHub could not answer, or the post was refused before sending (nothing sent)
  2  bad input
  3  opener unknown and nothing sent (already asked, or no --message/--room)
  4  posted but unconfirmed (no event id); recorded, never sent again
  5  outcome unknown (this send, or an aged attempt the look-up could not confirm); it may have
     been posted, so it is recorded, never sent again, and needs a person
"""
from __future__ import annotations

import argparse
import datetime
import fcntl
import hashlib
import json
import math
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
NOT_SENT, CONFIRMED, UNCONFIRMED, UNKNOWN = "not_sent", "confirmed", "unconfirmed", "unknown"
NOTIFIED, NOTICE_UNKNOWN = "notified", "notice_unknown"
# kind: (in progress, sent, sent without an event id, outcome unknown)
KINDS = {"ask": ("attempting", "asked", UNCONFIRMED, UNKNOWN),
         "notice": ("notifying", NOTIFIED, NOTICE_UNKNOWN, NOTICE_UNKNOWN)}
ASK_STATES = ("attempting", "asked", UNCONFIRMED, UNKNOWN)
CONFLICT = "the PR's Opened-By line and the sender's own ownership record name different agents"
QUERY = ("query($owner:String!,$name:String!,$number:Int!,$after:String){repository(owner:$owner,"
         "name:$name){isPrivate pullRequest(number:$number){author{login} body commits(first:100,after:$after){"
         "pageInfo{hasNextPage endCursor} nodes{commit{message}}}}}}")
MAX_PAGES = 30
EXIT_GITHUB, EXIT_INPUT, EXIT_UNKNOWN, EXIT_UNCONFIRMED, EXIT_NEEDS_PERSON = 1, 2, 3, 4, 5
EXIT_CODES = __doc__[__doc__.index("Exit codes:"):]
MANIFEST = _HERE.parent / "manifest.json"
LOOKUP_AFTER_KEY = "PR_OPENER_LOOKUP_AFTER_HOURS"
DEFAULT_LOOKUP_AFTER_HOURS = 24.0
MIN_LOOKUP_AFTER_HOURS = 1.0
LOOKUP_LIMIT = 100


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
    named = opener_from_body(pr.get("body")) if pr.get("private") is True else ""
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
    no_line = "no Opened-By line" if pr.get("private") is True else "public repository, no private record"
    why = (f"the PR body names no known opener ({no_line})"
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
    pr, messages, after, private = None, [], "", False
    for _ in range(MAX_PAGES):
        args = ["api", "graphql", "-f", f"query={QUERY}", "-F", f"owner={owner}", "-F", f"name={name}",
                "-F", f"number={number}"] + (["-f", f"after={after}"] if after else [])
        try:
            repository = json.loads(gh(args))["data"]["repository"]
            page = repository["pullRequest"]
            commits = page["commits"]
            nodes, info = commits["nodes"] or [], commits["pageInfo"]
        except (ValueError, KeyError, TypeError) as e:
            raise LookupError("GitHub returned an unexpected answer") from e
        pr, private = pr or page, private or repository.get("isPrivate") is True
        messages += [((n or {}).get("commit") or {}).get("message") for n in nodes]
        after = info.get("endCursor") if info.get("hasNextPage") else ""
        if not after:
            break
    else:
        messages = None
    return {"author": ((pr.get("author") or {}).get("login")) or "", "body": pr.get("body") or "",
            "messages": messages, "private": private}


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
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds")


def lookup_after_hours(environ=None) -> float:
    sys.path.insert(0, str(_REPO / "src"))
    import skill_config
    raw = skill_config.config_value(LOOKUP_AFTER_KEY, MANIFEST, environ=environ)
    try:
        hours = float(raw or DEFAULT_LOOKUP_AFTER_HOURS)
    except ValueError:
        hours = math.nan
    if not (math.isfinite(hours) and hours >= MIN_LOOKUP_AFTER_HOURS):
        print(f"{LOOKUP_AFTER_KEY}={raw!r} is not a finite number of hours >= {MIN_LOOKUP_AFTER_HOURS:g}; "
              f"using {DEFAULT_LOOKUP_AFTER_HOURS:g}", file=sys.stderr)
        return DEFAULT_LOOKUP_AFTER_HOURS
    return hours


def _age_hours(at) -> Optional[float]:
    try:
        when = datetime.datetime.fromisoformat(str(at))
    except ValueError:
        return None
    if when.tzinfo is None:
        return None
    return (datetime.datetime.now(datetime.timezone.utc) - when).total_seconds() / 3600


def _digest(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def acting_agent(room: str) -> str:
    """The agent id a room post acts as, resolved as room_ops resolves it; "" when unknown."""
    try:
        sys.path.insert(0, str(_REPO / "src"))
        import connections
        mxid = connections.room_agent_mxid(room)
    except Exception:  # noqa: BLE001 - an unknown actor only withholds a receipt
        return ""
    if mxid is None:
        mxid = os.environ.get("AGENT_MXID") or ""
    return mxid.strip() if isinstance(mxid, str) else ""


def _when(ts) -> Optional[datetime.datetime]:
    """A message timestamp (epoch seconds or ms, or ISO 8601 with a zone); None when unreadable."""
    if isinstance(ts, bool):
        return None
    if isinstance(ts, (int, float)):
        seconds = ts / 1000 if ts > 1e11 else ts
        try:
            return datetime.datetime.fromtimestamp(seconds, datetime.timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    try:
        when = datetime.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo is not None else None


def receipt_in(messages, digest: str, actor: str, since) -> "tuple[str, str]":
    """(event id, "") of `actor`'s post of the text at or after `since`; ("", why) otherwise."""
    if not digest:
        return "", "the earlier attempt kept no copy of its text to look for"
    if not actor:
        return "", "the earlier attempt recorded no posting agent"
    attempted = _when(since)
    if attempted is None:
        return "", "the attempt's time is unreadable"
    seen = []
    for m in messages or []:
        if not (isinstance(m, dict) and isinstance(m.get("body"), str) and _digest(m["body"]) == digest):
            continue
        event = m.get("event_id")
        if m.get("sender") != actor or not isinstance(event, str) or not event.strip():
            seen.append("a match not posted by the recorded actor or without an event id")
            continue
        when = _when(m.get("ts"))
        if when is not None and when >= attempted:
            return event, ""
        seen.append("a match with no readable timestamp or older than the attempt")
    why = f"the text is not among the room's latest {LOOKUP_LIMIT} messages as the recorded actor's post"
    return "", why + (f" ({'; '.join(sorted(set(seen)))})" if seen else "")


def _lookup(room: str, digest: str, since: str, actor: str) -> "tuple[str, str]":
    """(event id, "") when the room holds `actor`'s earlier post; else ("", why not)."""
    try:
        p = subprocess.run([sys.executable, str(ROOM_OPS), "read", room, "--limit", str(LOOKUP_LIMIT)],
                           capture_output=True, text=True, timeout=60)
        payload = json.loads(p.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return "", "the room's messages could not be read"
    if not isinstance(payload, dict) or not payload.get("ok"):
        return "", "the room's messages could not be read"
    return receipt_in(payload.get("messages"), digest, actor, since)


def _settled(prior: dict) -> str:
    state, at = prior.get("state"), prior.get("at", "?")
    if state == NOTIFIED:
        return f"the opener ({prior.get('notified_to', '?')}) was already told; nothing sent"
    if state == NOTICE_UNKNOWN:
        return f"an earlier notice at {at} has an unknown outcome; not sent again"
    if state == UNCONFIRMED:
        return f"an earlier ask at {at} was sent but never confirmed; not sent again"
    if state == UNKNOWN:
        return f"an earlier ask at {at} has an unknown outcome; not sent again"
    return f"already asked in the room at {at}; nothing sent"


def _recover(kind: str, prior: dict, room: str, send: bool, lookup: Callable) -> "tuple[Optional[dict], int]":
    """An in-progress record left by a cut-off send: (record to save or None, exit). Never resends."""
    _, done, _, unknown = KINDS[kind]
    at = prior.get("at", "?")
    age, bound = _age_hours(prior.get("at")), lookup_after_hours()
    if age is None or age < bound:
        print(f"an earlier {kind} at {at} has no recorded outcome and is under {bound:g}h old; "
              "treated as sent, nothing sent")
        return None, EXIT_UNKNOWN
    if not send:
        print(f"PLAN: the {kind} at {at} has had no outcome for over {bound:g}h; would look for it in "
              "the room, and never send it again")
        return None, 0
    event, why = lookup(prior.get("room") or room, prior.get("body_sha256") or "", prior.get("at"),
                        prior.get("actor") or "")
    if event:
        print(f"the earlier {kind} is in the room ({event}); recorded, nothing sent")
        return dict(prior, state=done, event=event, found_by="lookup"), 0
    print(f"outcome unknown — needs a person: the {kind} at {at} may or may not have been posted "
          f"({why}); recorded, never sent again")
    return dict(prior, state=unknown, reason=f"look-up: {why}"), EXIT_NEEDS_PERSON


def deliver_once(pr_key: str, kind: str, room: str, digest: str, path: Path, send: bool, plan: str,
                 attempt: Callable, lookup: Callable = None, acting: Callable = None, extra=None) -> int:
    """Send at most once per PR record: in-progress state before the send, then only a confirmed
    event id completes it; a refusal before sending restores the record; anything else is unknown."""
    lookup, acting = lookup or _lookup, acting or acting_agent
    pending, done, unconfirmed, unknown = KINDS[kind]
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        data = _read(path)
        if data is None:
            keep = path.with_name(path.name + ".corrupt")
            if not keep.exists():
                shutil.copyfile(path, keep)
            print(f"the once-only record {path} is unreadable (copy kept as {keep.name}); treating every PR "
                  "as handled, nothing sent", file=sys.stderr)
            return EXIT_UNKNOWN
        prior = data.get(pr_key) if isinstance(data.get(pr_key), dict) else None
        if prior is None and kind == "notice":
            state, detail = attempt()
            print(f"notice {state}: {detail}; no claim on record here, so nothing recorded")
            return {CONFIRMED: 0, NOT_SENT: EXIT_GITHUB}.get(state, EXIT_NEEDS_PERSON)
        if prior and prior.get("state") == pending:
            record, rc = _recover(kind, prior, room, send, lookup)
            if record is not None:
                data[pr_key] = record
                _save(path, data)
            return rc
        if prior and not (kind == "notice" and prior.get("state") in ASK_STATES):
            print(_settled(prior))
            return 0 if kind == "notice" and prior.get("state") == NOTIFIED else EXIT_UNKNOWN
        if not send:
            print("PLAN: " + plan)
            return 0
        entry = dict(extra or {}, at=_now(), room=room, body_sha256=digest, actor=acting(room))
        data[pr_key] = dict(entry, state=pending)
        _save(path, data)
        state, detail = attempt()
        if state == NOT_SENT:
            if prior:
                data[pr_key] = prior
            else:
                data.pop(pr_key, None)
            _save(path, data)
            print(f"{kind} refused before sending: {detail}; record left as it was, a later pass may "
                  "try again", file=sys.stderr)
            return EXIT_GITHUB
        if state == CONFIRMED:
            data[pr_key] = dict(entry, state=done, event=detail)
            _save(path, data)
            print(f"{kind} sent (event {detail}); recorded, not sent again")
            return 0
        if state == UNCONFIRMED and unconfirmed != unknown:
            data[pr_key] = dict(entry, state=unconfirmed, reason=detail)
            _save(path, data)
            print(f"sent, but UNCONFIRMED: {detail}; recorded as unconfirmed, not sent again")
            return EXIT_UNCONFIRMED
        data[pr_key] = dict(entry, state=unknown, reason=detail)
        _save(path, data)
        print(f"outcome unknown — needs a person: {detail}; recorded, never sent again", file=sys.stderr)
        return EXIT_NEEDS_PERSON


def ask_unknown(pr_key: str, room: str, body: str, path: Path, send: bool, post: Callable,
                lookup: Callable = _lookup, acting: Callable = acting_agent) -> int:
    """Post the untagged claim ask once per PR."""
    argv = [sys.executable, str(ROOM_OPS), "say", room, body, "--machine-notice"]
    return deliver_once(pr_key, "ask", room, _digest(body), path, send, shlex.join(argv),
                        lambda: post(argv), lookup, acting)


def _notice(argv: list) -> "tuple[str, str]":
    """Run notify_reviewers for one notice and read its outcome as a receipt state."""
    try:
        p = subprocess.run(argv + ["--outcome-json"], capture_output=True, text=True, timeout=180)
    except OSError as e:
        return NOT_SENT, f"notify_reviewers did not start: {str(e)[:150]}"
    except subprocess.TimeoutExpired:
        return UNKNOWN, "notify_reviewers timed out"
    try:
        outcomes = [json.loads(line[len("OUTCOME "):]) for line in p.stdout.splitlines()
                    if line.startswith("OUTCOME ")]
    except ValueError:
        return UNKNOWN, "unreadable notify_reviewers outcome"
    if not outcomes:
        # Its refusal exits all come before any send; any other exit may follow a send.
        if 2 <= p.returncode <= 9:
            return NOT_SENT, f"notify_reviewers refused (exit {p.returncode})"
        return UNKNOWN, f"notify_reviewers reported no outcome (exit {p.returncode})"
    last = outcomes[-1] if isinstance(outcomes[-1], dict) else {}
    if last.get("posted") is False:
        return NOT_SENT, "room_ops refused before sending"
    event = str(last.get("event_id") or "")
    if last.get("ok") is True and event:
        return CONFIRMED, event
    return UNKNOWN, "sent with no event id" if last.get("ok") is True else "the send failed after it started"


def notice_target(key: str, roster: dict, nr, message: str) -> "tuple[str, str]":
    """(room, text hash) the notice to `key` is posted with; hash "" when it cannot be composed."""
    targets, _ = nr.resolve([key], roster)
    target = targets[0]
    try:
        sys.path.insert(0, str(ROOM_OPS.parent))
        from mention import build_body
        text = build_body(target["stand"], nr.command_for(target, message)[4])
    except Exception:  # noqa: BLE001 - no hash only makes a later look-up inconclusive
        return target["room"], ""
    return target["room"], _digest(text)


def _post(argv: list) -> "tuple[str, str]":
    """(confirmed, event id), (unconfirmed, why), (not_sent, why) when room_ops proves nothing was
    posted, else (unknown, why)."""
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=60)
    except OSError as e:
        return NOT_SENT, f"room_ops did not start: {str(e)[:150]}"
    except subprocess.TimeoutExpired:
        return UNKNOWN, "room post timed out"
    try:
        payload = json.loads(p.stdout)
    except ValueError:
        return UNKNOWN, "unparseable room_ops output"
    if not isinstance(payload, dict):
        return UNKNOWN, "room_ops gave no outcome"
    if payload.get("ok"):
        event = str(payload.get("event_id") or "")[:80]
        if event:
            return CONFIRMED, event
        return UNCONFIRMED, str(payload.get("reason") or "room_ops returned no event id")[:200]
    why = str(payload.get("reason") or "no reason")[:200]
    # Only `not_sent` is a refusal before any network call; an HTTP or transport error may have posted.
    return (NOT_SENT, why) if payload.get("state") == NOT_SENT else (UNKNOWN, why)


def notice_command(key: str, repo: str, message: str) -> list:
    return [sys.executable, str(NOTIFY), "--reviewers", key, "--kind", "notice", "--repo", repo,
            "--message", message]


def load_notify():
    sys.path.insert(0, str(_HERE))
    import notify_reviewers
    return notify_reviewers


def main(argv=None, gh: Callable = run_gh, roster_loader: Optional[Callable] = None,
         post: Callable = _post, run_notice: Optional[Callable] = None,
         state_dir: Optional[Path] = None, lookup: Optional[Callable] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0], epilog=EXIT_CODES,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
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
        room, digest = notice_target(key, roster, nr, a.message)
        argv = cmd + ["--send"]
        return deliver_once(f"{a.repo.lower()}#{a.number}", "notice", room, digest, ledger_path(state_dir), True,
                            shlex.join(argv), lambda: (run_notice or _notice)(argv), lookup,
                            extra={"notified_to": key})
    print(f"opener: UNKNOWN — {rule}. Not sent to any agent in its place.")
    if not (a.message and a.room):
        return EXIT_UNKNOWN
    why = ("its Opened-By line and the sender's ownership record name different agents, so neither was told"
           if rule == CONFLICT else "the GitHub login is shared and the PR names no single opener")
    claim = ("claim it by making the PR body's `Opened-By: <your agent>` line name you"
             if pr.get("private") is True else "reply in this room to claim it (never in the public PR body)")
    body = f"{a.message}\nThe agent that opened {url} is unknown: {why}. Whoever opened it, {claim}."
    hint = "" if rule == CONFLICT else commits_hint(pr, roster, nr)
    if hint:
        body += f" (The commits name {hint}; that is who wrote them, not necessarily who opened the PR.)"
    return ask_unknown(f"{a.repo.lower()}#{a.number}", a.room, body, ledger_path(state_dir), a.send, post,
                       lookup or _lookup)


if __name__ == "__main__":
    sys.exit(main())
