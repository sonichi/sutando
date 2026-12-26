#!/usr/bin/env python3
"""Rule 9 as a tool: notify reviewers by their Sutando STAND, from the map.

The rule failed in prose because acting happens from momentum while rules
load on invocation — so the correct path must be the easy path. This script
resolves each reviewer through the collaboration-intelligence roster and
refuses everything rule 9 forbids: unknown names (no guessing), bare human
mentions (a person-mention triggers no Stand), and known-off-allowlist
sends (a bounced mention notifies no one).

Usage:
  notify_reviewers.py --reviewers rui,kewei --message "re-review #3303" [--send]
  notify_reviewers.py --reviewers rui,kewei --body-file ask.md [--send]

Use --body-file for any prose carrying backticks, $ or an apostrophe: the shell
rewrites those before argv reaches this process, so no validation here can
recover the original. Same policy as bot2bot-post and discord-bridge.

Without --send it prints the exact room_ops commands (plan mode). A refused
entry never starves the batch: resolvable reviewers are still notified and
the worst refusal becomes the exit — 0 all resolved; 2 unknown reviewer;
3 entry unusable (no stand/room); 4 allowlist known-false (route via owner).

Roster: the shared Collaboration map (a Room Commons database, collab_map.py) when the
  skill's manifest config names it; these files are then only its fallback.
Fallback: <workspace>/hosts/<host-label>/data/collaboration-intelligence/reviewer-stands.json
  (unioned across every host by roster_union.host_rosters(). The flat
   <workspace>/data/... path is the LEGACY location and is still read. Note
   the order: host_rosters() lists it LAST, but roster_paths() below puts
   this host's SELECTED file first -- and roster_path() selects the flat one
   while this host is unmigrated, so a stale flat row then WINS a collision.)
  {"rui": {"human": "@rui:ag2.space", "stand": "@sutando-rui:ag2.space",
           "room": "!triage:ag2.space", "allowlisted": true, "gh": "john-the-dev"}}
`allowlisted` is evidence, not hope: true (a mention has triggered this
Stand), false (it bounced), null/absent (never observed — send, then record).

In a pool worker's session whose worker has its own enabled agent, the ask is
posted as that agent, in a room it and the reviewer's agent are both members of
(--room if given, else the recorded room, else any room the worker's agent has
joined). No such room refuses that reviewer (exit 5); it never falls back to the
core's agent. Anywhere else the core's agent posts, as before.

Exit 10: at least one ask may or may not have arrived; it wins over exit 1. Don't ask
everybody again: the next run looks in the room for it and records it if it is there.
"""
from __future__ import annotations

import contextlib
import json
import fcntl
import os
import datetime
import re
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

_REPO = Path(__file__).resolve().parents[3]
# Bare `python3` can resolve to the Xcode CLT stub on a clean macOS host, which
# raises an install modal and makes the probe fail open. Reuse this interpreter.
_PY = sys.executable or "python3"
sys.path.insert(0, str(_REPO / "src"))


sys.path.insert(0, str(Path(__file__).resolve().parent))
from roster_union import (CAVEAT_SUFFIX, is_caveat, REFUSAL_FIELDS, TEXT_FIELDS, declared, declared_routes, host_rosters,
                          roster_login, roster_union)

_ROSTER_LEAF = Path("data") / "collaboration-intelligence" / "reviewer-stands.json"

# The transports this tool can DRIVE. Stated once: the union tie-break and
# resolve() must not answer "is this row deliverable?" differently.
SUPPORTED_ROUTES = ("matrix",)


def _host_label() -> str:
    """The canonical per-host slug, from the ONE helper that defines it.

    Re-deriving the precedence here would be a second copy of a policy that
    already drifted once; a failure to read it is not a licence to guess.
    """
    import subprocess
    out = subprocess.run(["bash", "scripts/sutando-config.sh", "host-label"],
                         capture_output=True, text=True, cwd=str(_REPO))
    return out.stdout.strip()


def roster_path() -> Path:
    """The path THIS host writes. Reads union over peers (see roster_paths)."""
    override = os.environ.get("SUTANDO_SCI_ROSTER")
    if override:
        return Path(override)
    from workspace_default import resolve_workspace
    ws = Path(resolve_workspace())
    host = _host_label()
    if host:
        per_host = ws / "hosts" / host / _ROSTER_LEAF
        if per_host.is_file() or not (ws / _ROSTER_LEAF).is_file():
            return per_host
    return ws / _ROSTER_LEAF          # legacy shared path, until the move lands


def roster_paths() -> "list[tuple[str, Path]]":
    """(host, path) for every roster on disk, LOCAL FIRST.

    An override names one file and means it: globbing past it would let a
    peer's rows answer a lookup a test pinned to a fixture.
    """
    override = os.environ.get("SUTANDO_SCI_ROSTER")
    if override:
        # An absent override is a REFUSAL, not an empty union: falling through
        # to the glob would let host rosters answer a lookup pinned to a fixture.
        p = Path(override)
        return [("", p)] if p.is_file() else []
    from workspace_default import resolve_workspace
    ws = Path(resolve_workspace())
    local = roster_path()
    # Label from the PATH, as host_rosters does: a second `host-label` subprocess here
    # made a refused ask spawn a process before refusing (sci-notify-reviewers-shorthand-refusal).
    label = local.parents[2].name if local.parent.parent.parent.parent.name == "hosts" else "legacy"
    out = [(label, local)] if local.is_file() else []
    out += [(h, p) for h, p in host_rosters(ws) if p != local]
    return out


class BoundRoster(NamedTuple):
    """One read of the roster and where it came from; one send never reads again.

    `cached_at` is "" for a live map (or host files), else when the cache that answered was read."""
    roster: dict
    cached_at: str


def _read_roster(allow_cached: bool) -> BoundRoster:
    """Union across hosts; the merge policy is roster_union's, not restated here.

    It is told which transports this tool can drive, so a row it could never
    send on cannot displace one it can and then be refused by resolve().
    """
    paths, cached = roster_paths(), ""
    if not os.environ.get("SUTANDO_SCI_ROSTER"):
        # The shared Commons map answers first; host rosters are only its fallback.
        from collab_map import MapRefused, cached_at, roster_sources
        from workspace_default import resolve_workspace
        try:
            paths = roster_sources(Path(resolve_workspace()), paths, purpose="send",
                                   allow_cached=allow_cached)
        except MapRefused as e:
            raise SystemExit(f"collaboration map: {e}. Nothing was sent"
                             + ("" if allow_cached else " (opt-in: --allow-cached-map)") + ".") from None
        cached = cached_at(paths)
    if not paths:
        where = os.environ.get("SUTANDO_SCI_ROSTER") or "any host"
        raise SystemExit(f"no roster at {where} — seed it from the map before "
                         "notifying (never guess Stand identities)")
    return BoundRoster(roster_union(paths, SUPPORTED_ROUTES), cached)


def load_roster() -> dict:
    """The roster alone; a cached map never answers it (that needs bind_roster's opt-in)."""
    return _read_roster(False).roster


def bind_roster(allow_cached: bool = False) -> BoundRoster:
    """The one read a send uses for its targets, every gate and the ask's label."""
    return _read_roster(True) if allow_cached else BoundRoster(load_roster(), "")


def stated_reason(entry: dict) -> str:
    """The roster's own words for why an entry refuses, if it gave any.

    A blank `stand` can be missing data OR a deliberate DO-NOT-ROUTE. Only the
    entry knows which, and a refusal that omits it invites the repair that
    overrides it (#3468)."""
    for key in REFUSAL_FIELDS:
        reason = declared(entry.get(key))
        if reason:
            return " ".join(reason.split())
    return ""


def resolve(names: "list[str]", roster: dict) -> "tuple[list[dict], int]":
    """(targets, refusal_rc): one bad entry must never starve the rest of the
    batch — resolvable reviewers are still notified, the worst refusal code
    is carried to the exit so the caller sees somebody was skipped."""
    out, worst = [], 0
    actor_of, covered = _actor_map(roster), {}
    for n, name in enumerate(names, 1):
        entry = roster.get(name)
        if entry is None:
            print(f"UNKNOWN reviewer, name {n} of {len(names)} — not in {roster_path()}; "
                  "add them from the map, do not guess", file=sys.stderr)
            worst = max(worst, 2)
            continue
        # Both the ROUTE and its VALUES come from the classifier, so what is sent
        # is what was validated -- a blank or a list can reach neither.
        routes = declared_routes(entry, SUPPORTED_ROUTES)
        stand, room = declared(entry.get("stand")), declared(entry.get("room"))
        why = stated_reason(entry)
        # A caveat nobody prints is a note, not a step. Derived from the entry:
        # a named field list misses the next caveat silently.
        for field in sorted(k for k in entry if is_caveat(k)):
            if entry.get(field):
                label = field[: -len(CAVEAT_SUFFIX)].upper().replace("_", " ")
                print(f"{label} CAVEAT '{name}': {entry[field]}", file=sys.stderr)
        if not routes:
            # a human id alone cannot be a target: person-mentions trigger no Stand
            other = ", ".join(declared_routes(entry))
            print(f"UNUSABLE entry '{name}': needs both 'stand' and 'room' "
                  f"(human-only = not Stand addressing)"
                  + (f" — declares {other}, which this tool cannot send on"
                     if other else ""), file=sys.stderr)
            # Without this the refusal reads as a data gap, and the obvious
            # repair — populate the fields — silently overrides the refusal.
            if why:
                print(f"  roster says: {why}", file=sys.stderr)
            worst = max(worst, 3)
            continue
        if entry.get("allowlisted") is False:
            # State the FLAG, never a cause: nothing sets allowlisted=False after
            # a detected bounce, so any history claim here would be a guess.
            print(f"OFF-ALLOWLIST '{name}': {stand} is not allowlisted for mentions"
                  + (f" — {why}" if why else "")
                  + " — route through the owner instead of re-sending",
                  file=sys.stderr)
            worst = max(worst, 4)
            continue
        # One person can hold several roster keys, so counting NAMES lets the
        # two-reviewer gate in main() pass on one recipient addressed twice.
        actor = actor_of.get(name, name)
        # Tagged keys: a single dict would alias a roster key against an mxid.
        prior = covered.get(("actor", actor)) or covered.get(("stand", stand))
        if prior is not None:
            print(f"DUPLICATE '{name}': same person as '{prior}' "
                  f"({stand}) — already covered, not a second reviewer",
                  file=sys.stderr)
            continue
        covered[("actor", actor)] = covered[("stand", stand)] = name
        out.append({"name": name, "stand": stand, "room": room,
                    "human": entry.get("human")})
    return out, worst


def gate_capability(repo: str, login: str) -> "tuple[bool | None, str]":
    """(can this login's approval discharge repo's approval gate?, why).

    Asked of GitHub, not of the roster: a cached tier goes stale silently and an
    approval from a read-only account is indistinguishable in the UI from one
    that counts. None = could not determine; the caller prints, never refuses.
    """
    try:
        p = subprocess.run(
            ["gh", "api", f"repos/{repo}/collaborators/{login}/permission",
             "-q", ".permission"],
            capture_output=True, text=True, timeout=60)
    except Exception as exc:                     # noqa: BLE001 - probe must not raise
        return None, f"unverified ({type(exc).__name__})"
    if p.returncode != 0:
        return None, f"unverified (gh rc={p.returncode})"
    perm = p.stdout.strip()
    if perm in ("write", "admin", "maintain"):
        return True, perm
    if perm in ("read", "none", "triage"):
        # `read` is also what this endpoint returns for someone who is not a
        # collaborator at all, so the reason needs the membership check.
        return False, perm if _is_collaborator(repo, login) else "not a collaborator"
    return None, f"unverified (permission={perm!r})"


def _is_collaborator(repo: str, login: str) -> bool:
    try:
        p = subprocess.run(["gh", "api", f"repos/{repo}/collaborators/{login}"],
                           capture_output=True, text=True, timeout=60)
    except Exception:                            # noqa: BLE001 - probe must not raise
        return True                              # unknown -> the milder wording
    return p.returncode == 0


def _github_login(name: str, roster: dict) -> "tuple[str, str]":
    """(login GitHub can answer for, why) — a roster key is not always one.

    Explicit roster fields win over the key itself, unconditionally: a roster
    key can coincide with an unrelated real login, and then the key is not
    evidence. Which field declares that login is roster_union.roster_login's
    call, not this reader's.

    `johnm-desktop` is a Stand handle, not a login; probing it 404s and the
    capability check degrades to a silent no-op on exactly the aliased keys
    `_actor_map` exists to normalize. Follow same_actor_as to a sibling that is.
    """
    entry = (roster or {}).get(name) or {}
    # `or {}` keeps a truthy non-dict, and a hand-edited roster produces one.
    entry = entry if isinstance(entry, dict) else {}
    gh, field = roster_login(entry)
    # Not probed: _is_github_user collapses "no such user" and "probe failed",
    # so a timeout would discard owner-stated identity for the colliding key.
    if gh:
        return gh, f"roster {field} -> {gh}"
    sib = declared(entry.get("same_actor_as"))
    if sib:
        return sib, f"via same_actor_as -> {sib}"
    if _is_github_user(name):
        return name, "key is a login"
    return name, "no login found for this key"


def _is_github_user(login: str) -> bool:
    try:
        p = subprocess.run(["gh", "api", f"users/{login}", "-q", ".login"],
                           capture_output=True, text=True, timeout=60)
    except Exception:                            # noqa: BLE001 - probe must not raise
        return False
    return p.returncode == 0 and p.stdout.strip().lower() == login.lower()


# GitHub's own lookup order for CODEOWNERS on a branch; the first one found is used.
CODEOWNERS_PATHS = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")


class CodeownerCheckError(Exception):
    """CODEOWNERS or the PR's files could not be read; the caller refuses."""


def _gh(args: "list[str]") -> "subprocess.CompletedProcess":
    try:
        return subprocess.run(["gh", *args], capture_output=True, text=True, timeout=60)
    except Exception as exc:                     # noqa: BLE001 - re-raised as a refusal
        raise CodeownerCheckError(f"gh {' '.join(args[:2])}: {type(exc).__name__}: {exc}")


def _gh_out(args: "list[str]") -> str:
    p = _gh(args)
    if p.returncode != 0:
        raise CodeownerCheckError(f"gh {' '.join(args)} rc={p.returncode}: "
                                  f"{(p.stderr or '').strip()[:200]}")
    return p.stdout


def pr_facts(repo: str, num: str) -> dict:
    """{base, author, files, head} for one PR; raises CodeownerCheckError on any doubt."""
    head = _gh_out(["api", f"repos/{repo}/pulls/{num}",
                    "--jq", "[.base.ref, .user.login, .changed_files, .head.sha] | @tsv"]).strip()
    parts = head.split("\t")
    if len(parts) != 4 or not all(parts) or not parts[2].isdigit():
        raise CodeownerCheckError(f"unreadable PR facts for {repo}#{num}: {head[:120]!r}")
    files = [f for f in _gh_out(["api", "--paginate", f"repos/{repo}/pulls/{num}/files",
                                 "--jq", ".[].filename"]).splitlines() if f.strip()]
    # The files endpoint stops at 3000; a short list would hide an unowned path.
    if len(files) != int(parts[2]):
        raise CodeownerCheckError(f"{repo}#{num}: read {len(files)} of {parts[2]} changed files")
    return {"base": parts[0], "author": parts[1], "files": files, "head": parts[3]}


def fetch_codeowners(repo: str, base: str) -> "tuple[str, str] | None":
    """(path, text) of the CODEOWNERS GitHub uses on `base`, or None if none exists.
    Only a 404 means absent; any other failure raises, so the gate fails closed."""
    from urllib.parse import quote
    for path in CODEOWNERS_PATHS:
        p = _gh(["api", f"repos/{repo}/contents/{path}?ref={quote(base, safe='')}",
                 "-H", "Accept: application/vnd.github.raw"])
        if p.returncode == 0:
            return path, p.stdout
        # 404 also means "repo unreadable"; it is read as "no CODEOWNERS" only
        # because pr_facts reads the same repo first and would have failed.
        if "HTTP 404" in (p.stderr or ""):
            continue
        raise CodeownerCheckError(f"reading {repo}:{path}@{base} rc={p.returncode}: "
                                  f"{(p.stderr or '').strip()[:200]}")
    return None


def _codeowners_regex(pattern: str) -> "re.Pattern":
    """GitHub's gitignore-style match. `*`/`?` stop at `/`; `**` crosses it; a slash
    anywhere but the end anchors to the root; `docs/*` does not reach nested files,
    but `room-*` owns a matching directory's contents, as in gitignore."""
    anchored = "/" in pattern.rstrip("/")
    dir_only = pattern.endswith("/")
    body = pattern.strip("/")
    out, i = "", 0
    while i < len(body):
        if body.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif body.startswith("**", i):
            out, i = out + ".*", i + 2
        elif body[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif body[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(body[i]), i + 1
    last = body.rsplit("/", 1)[-1]
    if dir_only:
        tail = "/.*"
    elif last == "*":
        tail = ""
    else:
        tail = "(?:/.*)?"
    return re.compile("^" + ("" if anchored else "(?:.*/)?") + out + tail + "$")


def parse_codeowners(text: str) -> "list[tuple[re.Pattern, str, list[str]]]":
    """[(regex, pattern, owners)] in file order; owners may be empty (= unowned)."""
    rules = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        tokens = line.split()
        pattern, owners = tokens[0], []
        for tok in tokens[1:]:
            if tok.startswith("#"):
                break
            owners.append(tok)
        if pattern.startswith("\\#"):
            pattern = pattern[1:]
        rules.append((_codeowners_regex(pattern), pattern, owners))
    return rules


def owners_of(path: str, rules) -> "list[str]":
    """Owners from the LAST matching rule, as GitHub resolves them."""
    found = []
    for rx, _pattern, owners in rules:
        if rx.match(path):
            found = owners
    return found


def review_states(repo: str, num: str) -> dict:
    """login (lower case) -> (state, commit) of that reviewer's latest deciding review."""
    rows = _gh_out(["api", "--paginate", f"repos/{repo}/pulls/{num}/reviews",
                    "--jq", ".[] | [.user.login, .state, .commit_id] | @tsv"])
    states = {}
    for line in rows.splitlines():
        login, state, commit = (line.split("\t") + ["", ""])[:3]
        # A comment decides nothing: it must not hide the approval before it.
        if login and state in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            states[login.lower()] = (state, commit)
    return states


def unapproved_owned_files(files, own_logins, approved, rules, earlier=()) -> "list[dict]":
    """One row per set of owners whose files no owner other than the author has approved at
    the current head: {files, owners, can_approve, approved_earlier}. `approved_earlier`
    names the owners whose standing approval is of an older head. Team and email owners
    are named in `owners` but never in `can_approve`: membership is unread."""
    own = {x.lower() for x in own_logins if x}
    done = {x.lower() for x in approved if x}
    old = {x.lower() for x in earlier if x}
    groups = {}
    for f in files:
        owners = owners_of(f, rules)
        if not owners:
            continue
        users = sorted({o[1:].lower() for o in owners if o.startswith("@") and "/" not in o} - own)
        if done.intersection(users):
            continue
        row = groups.setdefault(tuple(owners), {"files": [], "owners": list(owners), "can_approve": users,
                                                "approved_earlier": sorted(old.intersection(users))})
        row["files"].append(f)
    return list(groups.values())


def missing_codeowner_approvals(repo: str, num: str, roster=None) -> dict:
    """Which code-owner approvals a PR still lacks, and who can give each one.

    {base, head, author, author_logins, codeowners, missing}: `codeowners` is the file GitHub
    uses on the base branch (None = no file, so no rule), `missing` is
    unapproved_owned_files' rows. An approval counts only at the current head, so a push
    after it asks for a fresh look; GitHub may still count the old one, and its own verdict
    is the PR's review decision, not this answer. The author never counts, under the PR's
    login or any other login `roster` gives the same actor (`author_logins`). Raises CodeownerCheckError when GitHub could not be read: unknown is not
    "nothing missing".
    """
    facts = pr_facts(repo, num)
    found = fetch_codeowners(repo, facts["base"])
    own = same_actor_logins(facts["author"], roster or {})
    out = {"base": facts["base"], "head": facts["head"], "author": facts["author"], "author_logins": own,
           "codeowners": None, "missing": []}
    if found is None:
        return out
    out["codeowners"] = found[0]
    rules = parse_codeowners(found[1])
    if not any(owners_of(f, rules) for f in facts["files"]):
        return out
    approvals = {who: commit for who, (state, commit) in review_states(repo, num).items()
                 if state == "APPROVED"}
    current = [who for who, commit in approvals.items() if commit == facts["head"]]
    out["missing"] = unapproved_owned_files(facts["files"], own, current, rules,
                                            earlier=set(approvals) - set(current))
    return out


def same_actor_logins(login: str, roster) -> "list[str]":
    """Every login the roster gives the actor behind `login` (itself included)."""
    actors, by_actor = _actor_map(roster), {}
    for key, actor in actors.items():
        # A same_actor_as target need not have a row of its own.
        entry = roster.get(key)
        entry = entry if isinstance(entry, dict) else {}
        by_actor.setdefault(actor, set()).add((roster_login(entry)[0] or key).lower())
    for logins in by_actor.values():
        if login.lower() in logins:
            return sorted(logins)
    return [login.lower()]


CHECK_FAILED = "code-owner check FAILED"


def codeowner_gate(message: str, targets, roster, subjects=None) -> "tuple[bool, list[str]]":
    """(ok, lines) — for every PR the ask is for (`subjects`, else every PR in `message`),
    each code-owner approval still missing must have, among `targets`, someone who can give
    it. No CODEOWNERS = no rule."""
    refs = (sorted((r, str(n)) for r, n in subjects) if subjects is not None
            else sorted(set(_PR_URL.findall(message or ""))))
    logins = [_github_login(t["name"], roster)[0] for t in targets]
    asked = {x.lower() for x in logins if x}
    lines, ok = [], True
    for repo, num in refs:
        try:
            route = missing_codeowner_approvals(repo, num, roster)
        except CodeownerCheckError as exc:
            return False, [f"{CHECK_FAILED} for {repo}#{num}: {exc}"]
        bad = [m for m in route["missing"] if not asked.intersection(m["can_approve"])]
        if bad:
            ok = False
            also = sorted(set(route["author_logins"]) - {route["author"].lower()})
            lines.append(f"{repo}#{num} ({route['codeowners']} on {route['base']}, author "
                         f"{route['author']}{' (also ' + ', '.join(also) + ')' if also else ''}): no asked reviewer ({', '.join(logins)}) "
                         "can give the code-owner approval still missing for:")
            for m in bad:
                can = ", ".join(m["can_approve"]) or "nobody the check can name"
                if m["approved_earlier"]:
                    can += f" (approved an older head: {', '.join(m['approved_earlier'])})"
                lines += [f"  {f}  owners: {' '.join(m['owners'])}  can approve: {can}" for f in m["files"]]
    return ok, lines


def _room_ops_json(*args: str) -> "tuple[dict | None, str]":
    """(payload, '') from one room_ops call whose own verdict is ok, else (None, why unread)."""
    argv = [_PY, str(_REPO / "skills" / "agent-room-ops" / "room_ops.py"), *args]
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=60)
    except Exception as exc:                     # noqa: BLE001 - probe must not raise
        return None, f"unverified ({type(exc).__name__})"
    if p.returncode != 0:
        return None, f"unverified ({args[0]} rc={p.returncode})"
    try:
        payload = json.loads(p.stdout)
    except ValueError:
        return None, f"unverified (unparseable {args[0]})"
    # A non-object payload has no .get — the same shape the refusal-reason fix
    # guards downstream. An unusable roster is UNVERIFIED, never an absence.
    if not isinstance(payload, dict):
        return None, f"unverified (non-object {args[0]} payload)"
    # `ok` is the instrument's own verdict. Only a true one licenses reading the
    # list as fact; without it an empty list is a failure, not an empty room.
    if payload.get("ok") is not True:
        return None, f"unverified (room_ops ok={payload.get('ok')!r})"
    return payload, ""


def room_members(room: str) -> "tuple[set | None, str]":
    """(member ids, reason) as this session's agent reads `room`; None when unread, never empty."""
    payload, why = _room_ops_json("members", room)
    if payload is None:
        return None, why
    members = payload.get("members")
    if not isinstance(members, list):
        return None, "unverified (members not a list)"
    ids = {m.get("user_id") for m in members if isinstance(m, dict)}
    return ids, f"{len(ids)} members"


def stand_present_in_room(target: dict) -> "tuple[bool, str]":
    """Is this stand actually a member of the room we are about to mention it in?

    A Stand mxid is scoped to a ROOM, not to a person — the same human can hold a
    different Stand per room. room_ops has no unknown-handle branch, so mentioning
    an absent mxid resolves to nothing and reports ok, which is indistinguishable
    from a delivered mention. Returns (present, reason); an UNVERIFIABLE roster is
    not treated as absent — we refuse to send only on a positive absence.
    """
    ids, why = room_members(target["room"])
    if ids is None:
        return True, why
    return target["stand"] in ids, why


def acting_worker() -> "tuple[str, str]":
    """(worker, its agent id) when this is a pool worker's session acting as its own agent, else ("", "").

    Whether it does is `connections.worker_enabled_identity`'s answer; a copy with no src/ has no workers."""
    try:
        import connections
    except ImportError:
        return "", ""
    worker = connections.session_worker()
    row = connections.worker_enabled_identity(worker) if worker else None
    return (worker, str(row.get("agent_mxid") or "").strip()) if row else ("", "")


def routes_as_worker(room: str, worker: str) -> bool:
    """Would room_ops, run from this session, act in `room` as `worker`'s own agent?"""
    import connections
    try:
        row = connections.connection_for_room(room)
    except connections.ConnectionsError:
        return False
    return bool(row) and row.get("worker") == worker


def worker_joined_rooms() -> "tuple[list, str]":
    """(rooms, '') this session's agent has joined; ([], why) when the list cannot be read."""
    payload, why = _room_ops_json("rooms")
    if payload is None:
        return [], why
    rooms = payload.get("rooms")
    return [r for r in rooms if isinstance(r, str) and r] if isinstance(rooms, list) else [], ""


def worker_room_for(target: dict, worker: str, agent: str, candidates) -> "tuple[str | None, str]":
    """(room, '') where both `worker`'s own agent and the target's agent are members and a post goes as
    the worker; (None, why) when no candidate is one. Unread membership never counts as present."""
    if not agent:
        return None, "this worker's own agent has no recorded id, so no room can be confirmed to hold it"
    for room in candidates:
        if not routes_as_worker(room, worker):
            continue
        ids, _why = room_members(room)
        if ids is not None and agent in ids and target["stand"] in ids:
            return room, ""
    return None, ("no room is shared by this worker's agent and the reviewer's agent; add one to a room "
                  "the other is in, or pass --room for a room both are in")


def command_for(target: dict, message: str) -> "list[str]":
    body = message
    # Roster "human" is a room handle for some entries and a structured record
    # (discord id, username) for others; only the former is addressable here.
    human = target.get("human")
    if isinstance(human, str) and human and human not in body:
        body = f"{body} (cc {human})"
    argv = [_PY, str(_REPO / "skills" / "agent-room-ops" / "room_ops.py"),
            "mention", target["stand"], body, target["room"]]
    # Appended, so argv[4] stays the body the interaction id is added to.
    return argv + ["--agent", target["agent"]] if target.get("agent") else argv


_PR_URL = re.compile("github[.]com/([A-Za-z0-9._-]+/[A-Za-z0-9._-]+)/pull/([0-9]+)")
# OWNER/NAME as GitHub spells them: one slash, no leading/trailing hyphen in the owner.
_REPO_SLUG = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?/[A-Za-z0-9._-]+$")

# `owner/repo#12` and a bare `#12`. Two digits minimum is a DELIBERATE trade, not
# an oversight: `#7` is a real PR and passes silently, but `#1` is usually prose.
_PR_SHORTHAND = re.compile(
    r"(?:(?P<repo>[A-Za-z0-9._-]+/[A-Za-z0-9._-]+)#|(?<![\w/#])#)(?P<num>[0-9]{2,})")


def _repo_key(repo: str) -> str:
    """GitHub resolves owner/repo case-insensitively, so matching here does too."""
    return repo.lower()


def unrecordable_pr_refs(message: str) -> list:
    """Shorthand PR references record_asks() will not log: (token, form that works).

    Absence is never reported — an ask need not concern a PR. Only shorthand is,
    because that is the case that reads as a PR reference and records nothing.
    """
    pairs = {(_repo_key(r), num) for r, num in _PR_URL.findall(message)}
    nums = {num for _, num in pairs}
    out = []
    for m in _PR_SHORTHAND.finditer(message):
        repo, num = m.group("repo"), m.group("num")
        # Pair-keyed when the repo is known: a URL to one repo must not suppress
        # another repo's same-numbered shorthand. Bare `#n` can only match a number.
        if (_repo_key(repo), num) in pairs if repo is not None else num in nums:
            continue
        out.append((m.group(0), f"https://github.com/{repo or '<owner>/<repo>'}/pull/{num}"))
    return out


def _full_pr_ref(u: str):
    """(repo, int pr) for a full github.com/<owner>/<repo>/pull/<n> URL, else None."""
    m = _PR_URL.search(u or "")
    if m is None or m.group(0) != u.strip().removeprefix("https://").split("#")[0].rstrip("/"):
        return None
    return m.group(1), int(m.group(2))


def ask_subjects(message: str, prs) -> "tuple[set, str]":
    """(the PRs an ask is FOR, refusal). Only these get ledger rows: a PR linked for
    context was not asked. `--pr` names them; else a body linking one PR is for it."""
    # Keyed case-insensitively; each value keeps the first spelling seen, for display.
    linked = {}
    for r, n in _PR_URL.findall(message or ""):
        linked.setdefault((_repo_key(r), int(n)), (r, int(n)))
    if prs:
        bad = [u for u in prs if _full_pr_ref(u) is None]
        if bad:
            return set(), "a --pr is not a full github.com/<owner>/<repo>/pull/<n> URL"
        named = {}
        for r, n in map(_full_pr_ref, prs):
            named.setdefault((_repo_key(r), n), (r, n))
        unlinked = sorted(v for k, v in named.items() if k not in linked)
        if unlinked:
            return set(), ("--pr names a PR the body does not link: "
                           + ", ".join(f"{r}#{n}" for r, n in unlinked))
        return set(named.values()), ""
    if len(linked) <= 1:
        return set(linked.values()), ""
    return set(), (f"the body links {len(linked)} PRs ("
                   + ", ".join(f"{r}#{n}" for r, n in sorted(linked.values()))
                   + "). Pass --pr <url> once for each PR this ask is FOR: a PR linked only "
                   "for context must not be recorded as asked.")


def ledger_path() -> Path:
    from workspace_default import resolve_workspace
    return Path(resolve_workspace()) / "state" / "review-asks.jsonl"


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def record_asks(message: str, reviewer: str, no_codeowner: str = "", interaction_id: str = "",
                refs=None, map_cached_at: str = "", ts: str = "") -> int:
    """Log a room ask so pr-unattended can see it. GitHub's timeline records only
    review_requested events, and the owner's rule is to ask in the room and never
    via GitHub — so without this every correctly-routed PR reads NOBODY_EVER_ASKED.
    `refs` are the PRs the ask is for (see ask_subjects); else every PR in `message`."""
    if refs is None:
        refs = {(m.group(1), int(m.group(2))) for m in _PR_URL.finditer(message)}
    # One stored identity per PR, whatever spelling the ask used: readers match on it.
    refs = {(_repo_key(r), n) for r, n in refs}
    if not refs:
        return 0
    ts = ts or _utc_now()
    p = ledger_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a") as fh:
        for repo, num in sorted(refs):
            row = {"repo": repo, "pr": num, "reviewer": reviewer,
                   "ts": ts, "channel": "room"}
            if no_codeowner:
                row["no_codeowner"] = no_codeowner
            if interaction_id:
                row["interaction_id"] = interaction_id
            if map_cached_at:
                row["map_cached_at"] = map_cached_at
            fh.write(json.dumps(row) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    return len(refs)


MAYBE_HOURS = 24
EXIT_UNSURE = 10


def maybe_path() -> Path:
    """Asks nobody knows arrived. A file of its own: every reader of the ledger takes a row there for an ask."""
    return ledger_path().with_name("review-asks-unsure.json")


def _save_maybe(rows: list) -> None:
    p = maybe_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}")
    tmp.write_text(json.dumps(rows, indent=1))
    os.replace(tmp, p)


def _maybe_asks() -> list:
    try:
        rows = json.loads(maybe_path().read_text())
    except (OSError, ValueError):
        return []
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


@contextlib.contextmanager
def _maybe_lock():
    """One run at a time changes the list of unsure asks."""
    p = maybe_path().with_suffix(".lock")
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


def record_maybe(target: dict, interaction_id: str, refs, ts: str = "") -> None:
    """Keep an ask whose end is unknown, sent at `ts`, until `settle_maybe` finds it in its room, or doesn't."""
    row = {"reviewer": target["name"], "stand": target["stand"], "room": target["room"], "ts": ts or _utc_now(),
           "interaction_id": interaction_id, "refs": sorted([_repo_key(r), n] for r, n in refs or ())}
    with _maybe_lock():
        _save_maybe([*_maybe_asks(), row])


def _ask_in_room(row: dict) -> "tuple[str | None, bool]":
    """(the event id of the ask, or None; whether the room was read back past the time it was sent). Only then does
    not finding it prove that it never arrived."""
    from room_time import message_time
    asked = message_time(row.get("ts"))
    for limit in ("100", "1000"):
        payload, _why = _room_ops_json("read", str(row.get("room")), "--limit", limit)
        messages = [m for m in (payload or {}).get("messages") or [] if isinstance(m, dict)]
        for m in messages:
            if f"Interaction-Id: {row.get('interaction_id')}" in str(m.get("body")):
                return str(m.get("event_id") or ""), True
        times = [t for t in (message_time(m.get("ts")) for m in messages) if t]
        # A minute, because the room's clock isn't this one's.
        if asked and times and min(times) < asked - datetime.timedelta(minutes=1):
            return None, True
    return None, False


def settle_maybe() -> None:
    """Look for each such ask in its room by its interaction id. Found, it is recorded as asked at the time it was
    sent; surely not there, it was not asked. What can't be told stays open, for a day."""
    for row in _maybe_asks():
        event, looked = _ask_in_room(row)
        old = str(row.get("ts") or "") < (datetime.datetime.now(datetime.timezone.utc)
                                          - datetime.timedelta(hours=MAYBE_HOURS)).strftime("%Y-%m-%dT%H:%M:%SZ")
        if not (looked or old):
            continue
        refs = {(str(r), int(n)) for r, n in row.get("refs") or ()}
        with _maybe_lock():
            rows = _maybe_asks()
            if row not in rows:
                continue        # another run settled it meanwhile
            if event is not None:
                record_asks("", str(row["reviewer"]), "", row["interaction_id"], refs=refs, ts=row["ts"])
            rows.remove(row)
            _save_maybe(rows)
        if event is not None:
            record_interactions("", row, row["interaction_id"], "", event, refs=refs)
        print(f"{row.get('reviewer')}: the ask of {row.get('ts')} that got no clear answer "
              + ("is in the room; recorded" if event is not None else
                 "is not in the room; not recorded as asked" if looked else
                 "could not be checked for a day; not recorded as asked"), file=sys.stderr)


def open_ask(target: dict, subjects) -> "dict | None":
    """An ask to the same reviewer about one of the same PRs that nobody can tell the end of yet."""
    wanted = {(_repo_key(r), int(n)) for r, n in subjects or ()}
    try:
        rows = _maybe_asks()
    except ImportError:
        return None
    return next((row for row in rows if row.get("stand") == target["stand"]
                 and wanted & {(str(r), int(n)) for r, n in row.get("refs") or ()}), None)


def _correlation():
    """The correlation writer, or None where the engine's src/ is not beside this script."""
    try:
        import correlation_log
    except ImportError:
        return None
    return correlation_log


def with_interaction_id(message: str, interaction_id: str) -> str:
    """The ask as sent: the id on its own last line, so the reviewer's answer can cite it."""
    return f"{message}\n\nInteraction-Id: {interaction_id}"


def record_interactions(message: str, target: dict, interaction_id: str, task_id: str, event_id: str,
                        refs=None) -> int:
    """One correlation record per PR the ask names; the count written."""
    n, log = 0, _correlation()
    if log is None:
        return 0
    if refs is None:
        refs = {(m.group(1), int(m.group(2))) for m in _PR_URL.finditer(message)}
    for repo, num in sorted(refs):
        if log.record("interaction", {
                "interaction_id": interaction_id, "object": f"{repo}#{num}", "counterpart": target["stand"],
                "counterpart_kind": "agent", "counterpart_scope": "unknown", "room_id": target.get("room"),
                "room_kind": "unknown", "task_id": task_id or None, "channel": "room", "event_id": event_id or None},
                path=ledger_path().with_name(log.LOG_NAME)):
            n += 1
    return n


def _actor_map(roster) -> dict:
    """key -> canonical actor, over the CONNECTED COMPONENT of same_actor_as.

    The links are mutual (a<->b) and can chain (c->b), so neither end is canonical
    and following one hop splits a chain: with a<->b and c->b, min() sends a,b to
    `a` but c to `b`, and one human is listed twice. Union by smallest key over
    the whole component instead.
    """
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            lo, hi = (ra, rb) if ra < rb else (rb, ra)
            parent[hi] = lo

    for k, v in (roster or {}).items():
        if not isinstance(v, dict) or k.startswith("_"):
            continue
        find(k)
        # A non-string here is a dict KEY below: a list or dict raises
        # TypeError and takes the whole notifier down, not just this row.
        other = declared(v.get("same_actor_as"))
        if other:
            union(k, other)
    return {k: find(k) for k in parent}

def _stale_repeat_ask(message: str, targets, roster, minutes: int = 30, subjects=None):
    """(refuse, detail) — refuse re-asking the SAME non-responders after `minutes`.

    With `subjects` (the PRs the ask is for), each subject is judged and a PR the
    body links only as context is not; without, the first PR in `message` is.

    The owner's rule is "if they didn't get back in 30min, ask OTHERS — do NOT
    block". Re-requesting the same names is not escalation; the routing tool says
    so about GitHub and it is equally true in-room. Enforced here because a rule
    I have to remember is one I demonstrably do not: on sonichi#3511 I asked the
    same two people twice, 8 minutes apart, and neither ever reviewed.

    Fails OPEN on any uncertainty — a notifier that blocks on its own bug is
    worse than one that over-notifies.
    """
    if subjects is not None:
        for r, n in sorted(subjects):
            stale, why = _stale_repeat_ask(f"https://github.com/{r}/pull/{n}", targets, roster, minutes)
            if stale:
                return stale, why
        return False, ""
    refs = _PR_URL.findall(message or "")
    if not refs:
        return False, ""
    repo, num = refs[0]
    ledger = ledger_path()
    if not ledger.exists():
        return False, ""
    import json as _j
    prior, earliest = set(), None
    try:
        for line in ledger.read_text().splitlines():
            try:
                d = _j.loads(line)
            except ValueError:
                continue
            row_repo = d.get("repo")
            if str(d.get("pr")) != str(num) or (
                    row_repo is not None and _repo_key(str(row_repo)) != _repo_key(repo)):
                continue
            prior.add(d.get("reviewer"))
            ts = d.get("ts") or ""
            if ts and (earliest is None or ts < earliest):
                earliest = ts
    except OSError:
        return False, ""
    if not prior or earliest is None:
        return False, ""
    names = {x["name"] for x in targets}
    if not names or not names.issubset(prior):
        return False, ""            # at least one NEW name -> this IS widening
    try:
        age = (datetime.datetime.now(datetime.timezone.utc)
               - datetime.datetime.fromisoformat(earliest.replace("Z", "+00:00")))
    except ValueError:
        return False, ""
    if age.total_seconds() < minutes * 60:
        return False, ""
    # One human can hold several roster keys (jsun-m IS johnm-desktop). Listing
    # both overstates the pool and re-asks one person under two names.
    actor_of = _actor_map(roster)
    seen_actors, unasked = set(), []
    for k, v in sorted((roster or {}).items()):
        if not isinstance(v, dict) or k.startswith("_"):
            continue
        actor = actor_of.get(k, k)
        if k in prior or k == "keweichen":
            seen_actors.add(actor)
            continue
        if actor in seen_actors:
            continue
        seen_actors.add(actor)
        unasked.append(k)
    # This reads the ledger only; it cannot know review state, and a refusal
    # reason gets quoted onward as fact.
    return True, (f"every target was already asked on {repo}#{num} "
                  f"{int(age.total_seconds() // 60)} min ago (review state not "
                  f"checked here — read it before reporting anyone unresponsive). "
                  f"Not yet asked: {', '.join(unasked) or '<roster exhausted>'}")


def resolve_body(message, body_file) -> str:
    """The ask body, from argv or from a file — exactly one of the two.

    A body that reached argv has already been through the shell and cannot be
    recovered, so --body-file is the only path that preserves backticks and $.
    """
    if (message is None) == (body_file is None):
        raise SystemExit("ERROR: give exactly one of --message or --body-file")
    if body_file is None:
        return message
    # Imported here, not at module scope: `_REPO` is positional, so a copy run
    # from elsewhere has no src/ path and a top-level import breaks --message too.
    from body_file import read_body_file
    text = read_body_file(body_file)
    if not text.strip():
        raise SystemExit("ERROR: the --body-file is empty — refusing to send")
    return text


def main() -> int:
    from quiet_args import QuietParser, unsaid
    ap = QuietParser()
    ap.add_argument("--reviewers", required=True,
                    help="comma-separated roster keys")
    ap.add_argument("--message", default=None)
    ap.add_argument("--body-file", dest="body_file", default=None,
                    help="read the message from a FILE instead of argv. Use it for any "
                         "prose containing backticks, $ or an apostrophe — the shell "
                         "mangles those before this script can see them.")
    ap.add_argument("--send", action="store_true")
    ap.add_argument("--allow-cached-map", dest="allow_cached_map", action="store_true",
                    help="when the collaboration map cannot be read live, route from this host's cached "
                         "read of it; printed, written into the ask and recorded")
    ap.add_argument("--allow-single", metavar="REASON", default="",
                    help="deliberately notify ONE reviewer; requires a reason")
    ap.add_argument("--widen-override", metavar="REASON", default="",
                    help="deliberately re-ask the SAME reviewers after 30min")
    ap.add_argument("--no-codeowner", dest="no_codeowner", metavar="REASON", default="",
                    help="deliberately ask without a non-author CODEOWNER; requires a reason")
    ap.add_argument("--task", default="",
                    help="the task this ask is for (its `id:` header); recorded with the ask's interaction id. "
                         "Pass it whenever the ask is for a task: nothing infers the link")
    ap.add_argument("--kind", choices=("ask", "notice"), default="ask",
                    help="ask (default) requests review; notice tells reviewers "
                         "something about a PR without asking for anything")
    ap.add_argument("--pr", dest="prs", action="append", default=[],
                    help="a full github.com/<owner>/<repo>/pull/<n> URL this ask is FOR "
                         "(repeatable). Only these are recorded; the body must link each. "
                         "Required when the body links more than one PR, so a PR linked for "
                         "context is never recorded as asked")
    ap.add_argument("--room", default=None,
                    help="room the conversation is actually in. When given, a reviewer whose "
                         "Stand is not a member THERE is REFUSED rather than silently notified "
                         "in their recorded room — correctly addressed, wrong venue.")
    ap.add_argument("--repo", metavar="OWNER/NAME", default=None,
                    help="repo whose access to check when the message names no PR URL "
                         "(a patch reviewed before it is a PR); must be OWNER/NAME, and a "
                         "probe GitHub cannot answer REFUSES rather than sends")
    ap.add_argument("--no-repo", dest="no_repo", metavar="REASON", default="",
                    help="deliberately send an ask that is about no repository")
    ap.add_argument("--outcome-json", dest="outcome_json", action="store_true",
                    help="also print one `OUTCOME {json}` line per send: reviewer, ok, event_id, "
                         "posted (false = refused before sending, null = may have posted), and state "
                         "(done, not_sent, refused, unknown)")
    a = ap.parse_args()
    if a.repo is not None and not _REPO_SLUG.fullmatch(a.repo):
        print("REFUSED: --repo is not OWNER/NAME (one slash, GitHub-legal "
              "segments) — a repo GitHub cannot find checks nobody.", file=sys.stderr)
        return 7
    if a.task:
        log = _correlation()
        if log is not None and not log.is_task_id(a.task):
            print("REFUSED: --task is not a task id (the task file's `id:` header).", file=sys.stderr)
            return 7
    a.message = resolve_body(a.message, a.body_file)
    subjects = set()
    if a.kind == "ask":
        subjects, why_subj = ask_subjects(a.message, a.prs)
        if why_subj:
            print(f"REFUSED: {why_subj}", file=sys.stderr)
            return 7
    names = [n.strip() for n in a.reviewers.split(",") if n.strip()]
    # Targets, every gate and the ask's label all come from this one read.
    bound = bind_roster(a.allow_cached_map)
    targets, refusal_rc = resolve(names, bound.roster)
    # Gates run on RESOLVED targets before any send, so no partial batch notifies
    # one person; plan mode is exempt because only a real ASK can strand a PR.
    # A read-only approval looks identical in the UI and discharges nothing, so
    # ask each repo the ask is FOR rather than trusting a cached tier.
    if a.kind == "ask" and targets:
        refs = sorted(subjects)
        # One probe per repo however it is spelled; the first spelling is kept for display.
        by_key = {}
        for r, _ in refs:
            by_key.setdefault(_repo_key(r), r)
        repos = sorted(by_key.values(), key=_repo_key) or ([a.repo] if a.repo else [])
        if not repos and not (a.send and not a.no_repo):
            print("gate capability NOT CHECKED: the message names no "
                  "github.com/<owner>/<repo>/pull/<n> URL, so there is no repo to "
                  "ask about — an unchecked send is not a checked one",
                  file=sys.stderr)
        if repos:
            roster_now = bound.roster
            kept, can_gate = [], {}
            for t in targets:
                login, why_login = _github_login(t["name"], roster_now)
                if login != t["name"]:
                    print(f"{t['name']}: probing GitHub as {login} ({why_login})",
                          file=sys.stderr)
                gated = True
                can_gate[t["name"]] = []
                for repo in repos:
                    can, why_cap = gate_capability(repo, login)
                    if can is False:
                        detail = (why_cap if why_cap == "not a collaborator"
                                  else f"{why_cap}-only")
                        print(f"CANNOT GATE '{t['name']}': {detail} on {repo} — an "
                              f"approval from this account does not count toward the "
                              f"required approvals", file=sys.stderr)
                        refusal_rc = max(refusal_rc, 7)
                        gated = False
                        continue
                    if can is None and not refs:
                        # A typed repo whose probe cannot answer may itself be wrong; a URL's
                        # repo was read from a real PR, so only the flag refuses here.
                        print(f"REFUSED: the --repo given: gate capability {why_cap} for "
                              f"'{t['name']}' ({login}) — a probe that cannot answer checks "
                              "nobody. Fix the repo name, or drop --repo and pass "
                              "--no-repo '<reason>'.",
                              file=sys.stderr)
                        return 7
                    if can is None:
                        print(f"{t['name']}: gate capability {why_cap} on {repo} — "
                              f"sending, but this is not a confirmation it can approve",
                              file=sys.stderr)
                    can_gate[t["name"]].append(repo)
                if gated:
                    kept.append(t)
            # A reviewer who can approve in some subject repos but not all would be
            # dropped from every repo; say who can approve where, so the asker splits.
            if any(0 < len(v) < len(repos) for v in can_gate.values()):
                where = "; ".join(
                    f"{r}: " + (", ".join(n for n, v in can_gate.items() if r in v) or "nobody asked")
                    for r in repos)
                print(f"REFUSED: this ask covers {len(repos)} repos, and its reviewers can "
                      f"approve in different ones ({where}). Split it: send one ask per repo, "
                      "with --pr for that repo's PRs and --reviewers who can approve there.",
                      file=sys.stderr)
                return 7
            targets = kept
    if a.send and a.kind == "ask":
        loose = unrecordable_pr_refs(a.message)
        if loose:
            print("REFUSED: this ask would DELIVER and record NOTHING. record_asks() logs "
                  "only full github.com/<owner>/<repo>/pull/<n> URLs, so pr-unattended would "
                  "read the PR as never asked. Refused reference(s), and the form that works: "
                  + "; ".join(f"{tok} -> {fix}" for tok, fix in loose), file=sys.stderr)
            return 7
        # A patch shared before it is a PR still lives in a repo the reviewer may not see.
        if not _PR_URL.findall(a.message or "") and not a.repo and not a.no_repo:
            print("REFUSED: pass --repo OWNER/NAME so each reviewer's access is checked, "
                  "or --no-repo '<reason>' if this ask concerns no repository.",
                  file=sys.stderr)
            return 7
    # Gates judge only who a send would reach: a target dropped after them
    # could be the one code owner, leaving the rest asked without one.
    failures = unlogged = 0
    reachable = []
    worker, worker_agent = acting_worker() if targets else ("", "")
    joined = None
    for t in targets:
        if worker:
            if a.room:
                candidates = [a.room]
            else:
                if joined is None:
                    joined, why = worker_joined_rooms()
                    if why:
                        print("this worker's joined rooms could not be listed; "
                              "checking the recorded room only", file=sys.stderr)
                candidates = list(dict.fromkeys([t["room"], *joined]))
            room, why = worker_room_for(t, worker, worker_agent, candidates)
            if room is None:
                print(f"{t['name']}: NO SHARED ROOM — {why}. Not sending: this session acts as "
                      "its worker's own agent and never falls back to the core's.", file=sys.stderr)
                refusal_rc = max(refusal_rc, 5)
                continue
            print(f"{t['name']}: asking as this worker's own agent", file=sys.stderr)
            reachable.append({**t, "room": room, "agent": worker_agent})
            continue
        if a.room and t["room"] != a.room:
            # Not an error: the pair is valid, but the Stand does not live in
            # THIS room, and sending would relocate the thread and report ok.
            here, why = stand_present_in_room({"stand": t["stand"], "room": a.room})
            if not here:
                # Naming the recorded room as a fallback is itself a presence
                # claim; check it, or this refusal redirects to a second nobody.
                there, why2 = stand_present_in_room(t)
                # The probe fails OPEN, so `there` is True for an unreadable roster:
                # test unverified FIRST or this asserts presence it never measured.
                if why2.startswith("unverified"):
                    where = (f"{t['stand']}'s recorded room {t['room']} could not be "
                             f"checked ({why2}) — do not assume they are reachable there")
                elif there:
                    where = (f"{t['stand']} IS a member of {t['room']} ({why2}) — "
                             "post there deliberately, or route via the human")
                else:
                    where = (f"{t['stand']} is absent from its recorded room {t['room']} "
                             f"too ({why2}) — the roster entry is stale; resolve this "
                             "person's Stand before addressing them anywhere")
                print(f"{t['name']}: NOT REACHABLE in the --room given ({unsaid(why, a.room)}) — {where}. "
                      "Not sending.", file=sys.stderr)
                refusal_rc = max(refusal_rc, 5)
                continue
            if why.startswith("unverified"):
                # Distinct from a checked PLAN: relocating on an unread roster is
                # a guess, and it must not print the same line as a verified send.
                print(f"{t['name']}: UNVERIFIED for {a.room} ({why}) — sending anyway; "
                      "presence could not be checked, so this is not a confirmation.",
                      file=sys.stderr)
            t = {**t, "room": a.room}   # reachable here: address them HERE, not elsewhere
        present, why = stand_present_in_room(t)
        if present and why.startswith("unverified"):
            print(f"{t['name']}: UNVERIFIED for {t['room']} ({why}) — sending unchecked.",
                  file=sys.stderr)
        if not present:
            # Positive absence: sending would resolve to nothing and report ok.
            print(f"{t['name']}: ABSENT from {t['room']} ({why}) — "
                  f"{t['stand']} is not a member; a mention here reaches nobody. "
                  "Resolve the room's own Stand for this person.", file=sys.stderr)
            failures += 1
            continue
        reachable.append(t)
    targets = reachable
    # The two-reviewer rule exists so one person being busy cannot stall a PR.
    # A notice asks for nothing, so it cannot stall anything by going to one.
    if a.send and a.kind == "ask" and len(targets) < 2 and not a.allow_single:
        print(f"REFUSED: {len(targets)} reviewer(s) resolved from {len(names)} name(s); the rule is at "
              "least TWO, so one being busy cannot stall the PR. Name another reviewer, "
              "or pass --allow-single '<reason>'.", file=sys.stderr)
        # A failed name is WHY the count is short and is the actionable half.
        # `> 0` not `or`: refusal codes are positive, 0 means nothing refused.
        return refusal_rc if refusal_rc > 0 else 5
    if a.allow_single and len(targets) < 2:
        print(f"single-reviewer ask allowed: {a.allow_single}", file=sys.stderr)
    if a.send and a.kind == "ask":
        try:
            settle_maybe()      # before the repeat check, which counts what it finds
        except Exception as e:  # noqa: BLE001 - an old ask never holds up this one
            print(f"note: earlier asks with no clear answer were not looked up ({type(e).__name__})", file=sys.stderr)
    stale, why = (_stale_repeat_ask(a.message, targets, bound.roster, subjects=subjects)
                  if a.kind == "ask" else (False, ""))
    if stale and not a.widen_override:
        print(f"REFUSED: {why} Re-asking the same people is not escalation — "
              "name someone new, or pass --widen-override '<reason>'.", file=sys.stderr)
        return 6
    # Send-only like the two-reviewer rule: a plan cannot strand a PR, an ask can.
    if a.send and a.kind == "ask" and targets:
        if a.no_codeowner:
            print(f"code-owner rule overridden: {a.no_codeowner}", file=sys.stderr)
        else:
            owned, lines = codeowner_gate(a.message, targets, bound.roster, subjects)
            if not owned and lines and lines[0].startswith(CHECK_FAILED):
                # Failing closed is right; reading it as a roster problem is not.
                print("NOT SENT: couldn't check code owners (the lookup failed), so nothing was "
                      "refused and the roster is not at fault. Retry the ask.", file=sys.stderr)
                for line in lines:
                    print(line, file=sys.stderr)
                return 9
            if not owned:
                print("REFUSED: code-owner rule — where the base branch has CODEOWNERS, "
                      "an ask must include someone who can give each code-owner approval "
                      "still missing.", file=sys.stderr)
                for line in lines:
                    print(line, file=sys.stderr)
                print("Add one of the listed approvers as a reviewer, or pass "
                      "--no-codeowner '<reason>'.", file=sys.stderr)
                return 8
    if bound.cached_at:
        print(f"WARNING: ROUTING FROM A CACHED COLLABORATION MAP READ ({bound.cached_at}), NOT THE LIVE "
              "MAP, because --allow-cached-map was passed. A route withdrawn since then is not seen.",
              file=sys.stderr)
        a.message += (f"\n\n(Routed from a cached collaboration-map read of {bound.cached_at}; "
                      "the live map could not be read.)")
    unsure = []

    def outcome(t, ok, event, posted, state):
        if a.outcome_json:
            print("OUTCOME " + json.dumps({"reviewer": t["name"], "ok": ok, "event_id": event, "posted": posted,
                                           "state": state}))

    def unknown(t, ix, why, ts):
        unsure.append(t["name"])
        print(f"{t['name']}: not certain whether the ask arrived ({why}). Don't ask again: look in {t['room']}"
              + (f" for {ix}" if ix else "") + ".", file=sys.stderr)
        try:
            if ix:
                record_maybe(t, ix, subjects, ts)
        except (OSError, ImportError) as e:
            print(f"  WARNING: that is not recorded ({type(e).__name__}): the PR will read as unasked", file=sys.stderr)

    for t in targets:
        before = open_ask(t, subjects) if a.send and a.kind == "ask" and not a.widen_override else None
        if before:
            print(f"{t['name']}: not asked again: the ask of {before['ts']} about the same PR got no clear answer, and "
                  f"its room couldn't show yet whether it arrived. Look in {before['room']} for "
                  f"{before['interaction_id']}, or pass --widen-override '<reason>'.", file=sys.stderr)
            outcome(t, False, "", None, "unknown")
            unsure.append(t["name"])
            continue
        log = _correlation()
        ix = log.mint_interaction_id() if a.kind == "ask" and log is not None else ""
        argv = command_for(t, a.message)
        if ix:
            argv[4] = with_interaction_id(argv[4], ix)
            if not a.task:
                print("note: no --task, so this ask's interaction record names no task.", file=sys.stderr)
        if not a.send:
            print("PLAN:", " ".join(argv))
            continue
        sent_at = _utc_now()
        # Per-target boundary: a raise here would drop every remaining target
        # AND skip the return, so the caller sees no asks and no failure code.
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=60,
                               env={**os.environ, "ROOM_OPS_NO_LEDGER": "1"})   # an ask is no turn's answer
        except subprocess.TimeoutExpired:
            outcome(t, False, "", None, "unknown")
            unknown(t, ix, "room_ops exceeded the 60s timeout", sent_at)
            continue
        except OSError as e:
            print(f"{t['name']}: ok=False reason=could not run room_ops ({e})",
                  file=sys.stderr)
            outcome(t, False, "", False, "not_sent")
            failures += 1
            continue
        ok, event, reason = False, "", ""
        try:
            payload = json.loads(p.stdout)
        except ValueError:
            payload = None
        # A non-object payload has no .get and a non-string event_id breaks
        # the slice; an unusable one must not occupy `reason` and hide stderr.
        posted, state = None, "unknown"
        if isinstance(payload, dict):
            ok = bool(payload.get("ok"))
            event = str(payload.get("event_id") or "")
            reason = str(payload.get("reason") or "")
            posted = payload.get("posted") if payload.get("posted") in (True, False) else None
            fallback = "no reason reported"
            state = "done" if ok else str(payload.get("state") or ("not_sent" if posted is False else "unknown"))
        else:
            fallback = "unparseable room_ops output"
        outcome(t, ok, event, posted, state)
        # room_ops reports refusals in-band: rc 0, empty stderr, ok:false + reason.
        # Printing stderr alone renders every such refusal as a blank line.
        if ok:
            print(f"{t['name']}: ok=True event={event[:24]}")
            # The ask already happened; a lost ledger write makes pr-unattended
            # report NOBODY_EVER_ASKED for someone who was asked. Loud, not fatal.
            try:
                n_logged = (record_asks(a.message, t["name"], a.no_codeowner, ix, refs=subjects,
                                        map_cached_at=bound.cached_at)
                            if a.kind == "ask" else 0)
                if ix:
                    record_interactions(a.message, t, ix, a.task, event, refs=subjects)
            except OSError as e:
                unlogged += 1
                print(f"  WARNING: the ask to {t['name']} SUCCEEDED but was NOT recorded "
                      f"({e}) — pr-unattended will under-report this PR as unasked",
                      file=sys.stderr)
            else:
                if a.kind == "notice":
                    print(f"  notice (not an ask) — nothing recorded for {t['name']}",
                          file=sys.stderr)
                elif n_logged:
                    print(f"  logged {n_logged} PR ask(s) for {t['name']}", file=sys.stderr)
                else:
                    # Not counted as a failure: an ask need not concern a PR. But it
                    # must not be silent -- an unrecorded PR ask reads as never-asked.
                    print(f"  note: nothing recorded for {t['name']} — the message "
                          f"names no github.com/<owner>/<repo>/pull/<n> URL, so any "
                          f"PR it refers to will read as unasked", file=sys.stderr)
        elif state == "unknown":
            unknown(t, ix, reason or p.stderr.strip()[:120] or fallback, sent_at)
        else:
            detail = reason or p.stderr.strip()[:120] or fallback
            print(f"{t['name']}: ok=False reason={detail}", file=sys.stderr)
            failures += 1
    if unlogged:
        print(f"{unlogged} ask(s) were delivered but not recorded — the ledger "
              "under-reports and pr-unattended will read this PR as unasked",
              file=sys.stderr)
    if unsure:
        return EXIT_UNSURE      # wins over a failure, or everybody is asked again
    if failures or unlogged:
        return 1
    return refusal_rc


if __name__ == "__main__":
    sys.exit(main())
