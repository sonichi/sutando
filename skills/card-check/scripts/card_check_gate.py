#!/usr/bin/env python3
"""The card check: whether a decision card may go to the owner, off until CARD_CHECK=on.

Declared as this skill's `owner_question_gate` (skills/MANIFEST.md); `scripts/ask-owner.py` calls
`refusal(question, context, card)` before it sends or records anything. The sender states what the
check needs as lines of the context (`card-kind:`, `question-ref:`, `lead-asked:`, `lead-card:`,
`urgent: yes`, `tried-by:`, `Not tried:`, `pr-author:`, `pr-helper:`); the prose is not judged.

A card goes to the owner at once unless its kind is on the plain list. A plain question goes to the
lead agent first: the owner card is refused until the sender names the lead's card, and then until
the wait is over. Only a lead's card that was read lets a card say the lead did not answer; until a
reader exists the card must say the lead's card was not checked. At night a plain question that is not urgent waits for the morning. A merge
card must link the message of whoever tried the change, or say it was not tried.

The hook can only refuse, so a line the owner must read is asked for: the card is refused with the
exact line to add, and goes on once the context holds it. The check reads no lead state, runs no
timer and stores no card text. Settings are this skill's manifest `config`.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, NamedTuple, Optional

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]  # lint-workspace-resolution: allow-repo-root
MANIFEST = HERE.parent / "manifest.json"
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

STATE = ("state", "card-check")
ZEROS = "0" * 64
LIST_SIZE = 4
REASON_WORDS = 3
# The counted kind of a card that names a pull request by its identifier and is not declared a merge.
UNDECLARED = "names-a-pull-request-not-declared-as-a-merge"
# Kinds that stay the owner's whatever the list says; a list that holds one is broken.
NEVER_PLAIN = frozenset({"merge", "other", "test-site-restart", "skill-removal"})
KEYS = ("card-kind", "question-ref", "lead-asked", "lead-card", "urgent", "tried-by", "pr-author", "pr-helper")
_LINE = re.compile(rf"^[ \t]*({'|'.join(KEYS)})[ \t]*:[ \t]*(.*?)[ \t]*$", re.I | re.M)
_NOT_TRIED = re.compile(r"^[ \t]*(Not tried: (\S.*?))[ \t]*$", re.I | re.M)
_PR_LINK = re.compile(r"https?://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)", re.I)
_PR_SHORT = re.compile(r"(?<![\w./-])([\w.-]+/[\w.-]+)#(\d+)\b")
_PR_BARE = re.compile(r"(?<![\w/])#(\d+)\b")
_LINK = re.compile(r"^https?://\S+$", re.I)
# The did-not-answer line starts this way; only a lead's card that was read may put it on a card.
NO_ANSWER_PREFIX = "The lead was asked at "
END = "Nothing was sent."


class Decision(NamedTuple):
    """What the check decided for one card. `text` is the refusal, "" when the card goes on."""
    outcome: str           # sent | refused | waiting | withdrawn | line-needed
    would_go: str          # owner | lead | none
    rule: str
    message: str = ""
    text: str = ""
    lines: tuple = ()
    author_known: str = "n/a"


class Readers:
    """Everything the check reads from outside its own files. Nothing here reads the lead's state."""

    def pr_info(self, repo: str, number: int) -> Optional[dict]:
        """{"base", "draft", "head"} for a pull request, or None when GitHub cannot say."""
        try:
            p = subprocess.run(["gh", "api", f"repos/{repo}/pulls/{number}"],
                               capture_output=True, text=True, timeout=60)
            data = json.loads(p.stdout) if p.returncode == 0 else None
            return {"base": data["base"]["ref"], "draft": bool(data.get("draft")), "head": data["head"]["sha"]}
        except Exception:  # noqa: BLE001 - an unanswered lookup is "cannot be looked up"
            return None

    def lead_card(self, card_id: str) -> Optional[dict]:
        """The lead's card: {"question_ref", "state", "text", "asked_at"}; None when it cannot be
        read, which is always while no reader is built."""
        return None

    def try_message(self, link: str) -> Optional[dict]:
        """The linked try: {"sender", "text"}; None while no reader is built."""
        return None


class Offline(Readers):
    """Readers for a check that is switched off: it counts without asking any service."""

    def pr_info(self, repo: str, number: int) -> Optional[dict]:
        return None


def _config(key: str) -> str:
    import skill_config  # noqa: PLC0415
    return skill_config.config_value(key, manifest=MANIFEST)


def _on(cfg: Callable[[str], str], key: str) -> bool:
    try:
        return cfg(key).strip().lower() in ("1", "true", "yes", "on")
    except Exception:  # noqa: BLE001 - an unreadable switch is an off switch
        return False


def stated(context) -> dict:
    """The check's input lines in the context, by lower-cased key; the first of each key counts."""
    out: dict = {}
    for key, value in _LINE.findall(str(context or "")):
        out.setdefault(key.lower(), value)
    m = _NOT_TRIED.search(str(context or ""))
    if m:
        out["not-tried"], out["not-tried-line"] = m.group(2), m.group(1)
    return out


def list_hash(entries) -> str:
    """SHA-256 of the entries, lower-cased, sorted, joined by newlines."""
    return hashlib.sha256("\n".join(sorted(e.lower() for e in entries)).encode("utf-8")).hexdigest()


def plain_list(cfg: Callable[[str], str]) -> "tuple[list, str]":
    """(the plain kinds as configured, why the list is broken or "")."""
    try:
        entries = [e.lower() for e in cfg("CARD_CHECK_PLAIN_KINDS").split()]
        recorded = cfg("CARD_CHECK_PLAIN_KINDS_HASH").strip().lower()
    except Exception as e:  # noqa: BLE001 - an unreadable list is a broken list
        return [], f"it cannot be read ({type(e).__name__})"
    if not entries:
        return [], "it is empty"
    if len(set(entries)) != LIST_SIZE or len(entries) != LIST_SIZE:
        return entries, f"it has {len(entries)} entries, not {LIST_SIZE}"
    held = sorted(NEVER_PLAIN.intersection(entries))
    if held:
        return entries, f"it holds {held[0]}, which is never plain"
    if not recorded:
        return entries, "no hash is recorded for it"
    if list_hash(entries) != recorded:
        return entries, "its hash differs from the recorded hash"
    return entries, ""


def pull_requests(text: str) -> "tuple[list, bool]":
    """(each (repo, number) the text names, whether it names one by a number alone)."""
    named = [(r, int(n)) for r, n in _PR_LINK.findall(text)]
    rest = _PR_LINK.sub(" ", text)
    named += [(r, int(n)) for r, n in _PR_SHORT.findall(rest)]
    bare = bool(_PR_BARE.search(_PR_SHORT.sub(" ", rest)))
    return list(dict.fromkeys(named)), bare


def _zone(cfg):
    name = cfg("CARD_CHECK_OWNER_ZONE").strip()
    if not name:
        return None
    from zoneinfo import ZoneInfo  # noqa: PLC0415
    return ZoneInfo(name)


def _local(at: datetime, cfg) -> datetime:
    return at.astimezone(_zone(cfg))


def _clock(value: str) -> "tuple[int, int]":
    hour, minute = value.strip().split(":")
    return int(hour), int(minute)


def in_night(local: datetime, cfg) -> bool:
    """Whether a time in the owner's zone is inside the night hours; they may wrap midnight."""
    start, end, now = _clock(cfg("CARD_CHECK_NIGHT_START")), _clock(cfg("CARD_CHECK_NIGHT_END")), (local.hour, local.minute)
    return (start <= now < end) if start < end else (now >= start or now < end)


def night_end(local: datetime, cfg) -> datetime:
    """The first end of night at or after a time in the owner's zone."""
    hour, minute = _clock(cfg("CARD_CHECK_NIGHT_END"))
    end = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return end if end >= local else end + timedelta(days=1)


def shown_time(local: datetime) -> str:
    """A time with its zone, as the owner reads it: `6:05 PM PST`."""
    return f"{local.hour % 12 or 12}:{local.minute:02d} {'AM' if local.hour < 12 else 'PM'} {local.tzname()}"


def parse_time(value: str) -> Optional[datetime]:
    """A stated time as an aware datetime, or None; a time without a zone is not a time."""
    try:
        at = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else None


def _say(body: str) -> str:
    return f"card-check: {body} {END}"


def _held(rule, message, body, outcome="refused", would_go="lead", author="n/a") -> Decision:
    return Decision(outcome, would_go, rule, message, _say(body), (), author)


def _with_lines(context, first: list, last: list, decision: Decision) -> Decision:
    """`decision` when the context already holds every line the owner must read, else a refusal
    that gives the lines to add: the hook cannot add them itself."""
    rows = [r.strip() for r in str(context or "").splitlines() if r.strip()]
    missing = [t for _, t in first if not rows or rows[0] != t] + [t for _, t in last if t not in rows]
    ids = tuple(i for i, _ in first + last)
    if not missing:
        return decision._replace(lines=ids)
    where = ("as the first line of the context" if first and missing[0] == first[0][1] and len(missing) == 1
             else "as lines of the context, the first one first" if first else "as lines of the context")
    body = (f"this card may go to the owner once it says so. Add exactly, {where}: "
            + " and ".join(f"`{m}`" for m in missing) + ". Then send it again.")
    return decision._replace(outcome="line-needed", message="M13", text=_say(body), lines=ids)


def read_records(ws: Path) -> "tuple[list, bool]":
    """(the author records, whether the chain verifies from its first line)."""
    path = Path(ws, *STATE, "author-records.jsonl")
    if not path.exists():
        return [], True
    records, prev = [], ZEROS
    try:
        for row in path.read_text(encoding="utf-8").splitlines():
            if not row.strip():
                continue
            rec = json.loads(row)
            if rec.get("prev") != prev or rec.get("hash") != record_hash(rec):
                return records, False
            records.append(rec)
            prev = rec["hash"]
    except (OSError, ValueError, AttributeError):
        return records, False
    return records, True


def record_hash(rec: dict) -> str:
    """SHA-256 of prev, a newline, and the record without its hash as compact sorted JSON."""
    body = json.dumps({k: v for k, v in rec.items() if k != "hash"}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(f"{rec.get('prev')}\n{body}".encode("utf-8")).hexdigest()


def write_record(ws: Path, records: list, repo: str, number: int, author: str, helpers: list,
                 head: Optional[str], now: datetime) -> dict:
    """Append the author record for a pull request to the chain and return it."""
    rec = {"schema": 1, "repo": repo, "pr": number, "author": author, "helpers": helpers,
           "head_at_first_card": head or "", "recorded_at": now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "prev": records[-1]["hash"] if records else ZEROS}
    rec["hash"] = record_hash(rec)
    path = Path(ws, *STATE, "author-records.jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, sort_keys=True) + "\n")
    return rec


def author_ids(ws: Optional[Path], pr, said: dict, head, now, write: bool) -> "tuple[str, set]":
    """(yes | no | record-broken, every id that counts as the author). The first record for a pull
    request stands; one is written the first time a merge card names it and states its author."""
    if ws is None or pr is None:
        return "no", set()
    records, whole = read_records(ws)
    if not whole:
        return "record-broken", set()
    rec = next((r for r in records if (r.get("repo"), r.get("pr")) == (pr[0].lower(), pr[1])), None)
    if rec is None and write and said.get("pr-author"):
        try:
            rec = write_record(ws, records, pr[0].lower(), pr[1], said["pr-author"],
                               said.get("pr-helper", "").replace(",", " ").split(), head, now)
        except OSError:
            return "no", set()
    if rec is None:
        return "no", set()
    return "yes", {rec["author"], *rec.get("helpers", [])}


def merge_rules(context, said: dict, prs: list, now, ws, io: Readers, write: bool) -> Decision:
    """A merge card says who tried the change: a link to their message, or why nothing was tried.
    Every pull request the card names is checked; the first that fails refuses the card. An author
    is recorded only from a card that names one pull request: the record is kept for good."""
    link, reason = said.get("tried-by", ""), said.get("not-tried")
    if reason is not None and sum(1 for w in reason.split() if any(c.isalnum() for c in w)) < REASON_WORDS:
        return _held("R10", "M16", f"`Not tried:` needs a reason of at least {REASON_WORDS} words, so the owner can "
                     "tell why nothing was tried.", would_go="owner")
    if reason is None and not _LINK.match(link):
        return _held("R10", "M8", "a merge card needs a context line `tried-by: <link to the message of the agent or "
                     "person who tried it>`, or `Not tried: <reason>`. A name is not a link.", would_go="owner")
    tried = io.try_message(link) if reason is None else None
    knowns, unchecked = [], not prs
    for pr in prs:
        head = (io.pr_info(*pr) or {}).get("head")
        known, ids = author_ids(ws, pr, said, head, now, write and len(prs) == 1)
        knowns.append(known)
        if reason is not None:
            continue
        if tried is None or not head or (known != "yes" and len(prs) > 1):
            unchecked = True
        elif known == "yes" and tried.get("sender") in ids:
            return _held("R11", "M10", f"the linked try was sent by the author of {pr[0]}#{pr[1]} or the author's "
                         "helper. Someone else must try it.", would_go="owner", author=known)
        elif head[:7].lower() not in str(tried.get("text") or "").lower():
            return _held("R11", "M11", f"the linked try does not name commit {head[:7]} of {pr[0]}#{pr[1]}. The "
                         "change is tried again at this commit.", would_go="owner", author=known)
    known = ("record-broken" if "record-broken" in knowns
             else "yes" if knowns and all(k == "yes" for k in knowns) else "no")
    last = []
    if reason is not None:
        last.append(("L6", said["not-tried-line"]))
    elif unchecked:
        last.append(("L5", f"Try not checked: {link}"))
    if known != "yes":
        last.append(("L4", "Author not known."))
    return _with_lines(context, [], last, Decision("sent", "owner", "R10", author_known=known))


def lead_rules(context, kind: str, said: dict, now: datetime, cfg, io: Readers) -> Decision:
    """A plain question: the lead first, then the owner when the lead sends it up or the wait is over.
    Only a lead's card that was read says the lead did not answer; the sender's word never does."""
    ref, named = said.get("question-ref", ""), said.get("lead-card", "")
    stated_at = parse_time(said.get("lead-asked", ""))
    if not ref or not named:
        return _held("R5", "M1", f"this is a plain question ({kind}), so the lead answers first. Ask the lead "
                     f"({cfg('CARD_CHECK_LEAD').strip()}) in a direct chat with the lead only. Then send this card "
                     "again with the context lines `question-ref: <id>` and `lead-card: <the lead's card id>`. "
                     "Ask the owner only if the lead sends it up or does not answer.")
    card = io.lead_card(named)
    state, words = (card or {}).get("state"), ""
    if card is not None and card.get("question_ref") != ref:
        return _held("R9", "M6", "the lead's answer belongs to another card, not to this question. Ask the lead "
                     "on this question's own card.")
    if state == "chosen":
        return _held("R6", "M4", "the lead answered this question on its card. No owner card is needed.", would_go="none")
    if state == "withdrawn":
        return _held("R6", "M5", "this question was withdrawn.", outcome="withdrawn", would_go="none")
    sent = Decision("sent", "owner", "R6")
    if state == "owners":
        return _with_lines(context, [("L1", f"The lead recommends: {card.get('text') or 'ask the owner'}")], [], sent)
    if state == "words":
        words = " ".join(str(card.get("text") or "").split())
    read_at = parse_time(str((card or {}).get("asked_at") or ""))
    rows = [r.strip().casefold() for r in str(context or "").splitlines()]
    if read_at is None and any(r.startswith(NO_ANSWER_PREFIX.casefold()) for r in rows):
        return _held("R16", "M14", f"the context holds a line that starts `{NO_ANSWER_PREFIX}`, which is this check's "
                     "own line, and the lead's card was not read. Remove that line.")
    asked = max(read_at, stated_at) if read_at and stated_at else read_at or stated_at
    if asked is None:
        return _held("R7", "M15", "the wait starts when the lead was asked, and this card does not say when. Add "
                     "the context line `lead-asked: <time with its zone>`.")
    urgent = said.get("urgent", "").lower() in ("1", "true", "yes", "on")
    wait = int(cfg("CARD_CHECK_URGENT_WAIT_MINUTES" if urgent else "CARD_CHECK_WAIT_MINUTES"))
    here = _local(now, cfg)
    asked_local = _local(asked, cfg)
    ready, overnight = asked_local + timedelta(minutes=wait), False
    if not urgent and in_night(ready, cfg):
        ready, overnight = night_end(ready, cfg), True
    if not urgent and in_night(here, cfg):
        return _held("R7", "M3", "a plain question does not wake the owner. It waits for the lead, or until "
                     f"{shown_time(night_end(here, cfg))}.", outcome="waiting")
    if here < ready:
        left = -(-int((ready - here).total_seconds()) // 60)
        return _held("R6", "M2", f"the lead has {left} minutes left to answer.", outcome="waiting")
    if read_at is None:
        last = [("L8", "Lead's card not checked.")]
    else:
        last = [("L2", f"{NO_ANSWER_PREFIX}{shown_time(_local(read_at, cfg))} and did not answer.")]
    if words:
        last.append(("L3", f"The lead's advice, not an answer: {words}"))
    if overnight:
        waited = int((ready - asked_local).total_seconds()) // 60
        last.append(("L7", f"It waited {waited // 60} h {waited % 60:02d} min overnight for the lead."))
    return _with_lines(context, [], last, sent._replace(rule="R16" if read_at is None else "R7"))


def decide(question, context, card, *, now: datetime, cfg: Callable[[str], str], io: Readers,
           ws: Optional[Path] = None, write: bool = True) -> Decision:
    """The rules in order; the first that decides, decides. Raises nothing the caller must route on."""
    said, card = stated(context), dict(card or {})
    is_merge = card.get("kind") == "merge"
    kind = "merge" if is_merge else (said.get("card-kind") or card.get("kind") or "").strip().lower()
    prs, bare = pull_requests(f"{question or ''}\n{context or ''}")
    if is_merge:
        return merge_rules(context, said, prs, now, ws, io, write)
    owner = Decision("sent", "owner", "R1")
    entries, broken = plain_list(cfg)
    if kind not in entries:
        return owner
    if broken:
        return _held("R2", "M0", f"this card declares the kind {kind}, but the plain-kinds list is broken: {broken}. "
                     "Fix: restore CARD_CHECK_PLAIN_KINDS in skills/card-check/manifest.json to the four entries "
                     "the owner approved, so its hash equals CARD_CHECK_PLAIN_KINDS_HASH; only the owner changes "
                     "the list. Or send the card without the `card-kind:` line and it goes to the owner.", would_go="owner")
    if bare:
        return owner._replace(rule="R3")
    owner_branches = cfg("CARD_CHECK_OWNER_BRANCHES").split()
    for repo, number in prs:
        info = io.pr_info(repo, number)
        if info is None or info.get("base") in owner_branches:
            return owner._replace(rule="R3")
    if not cfg("CARD_CHECK_LEAD").strip():
        return owner._replace(rule="R4")
    return lead_rules(context, kind, said, now, cfg, io)


def count(ws: Path, said: dict, card: dict, decision: Decision, on: bool, now: datetime,
          names_pr: bool = False) -> None:
    """Append one row for this card: ids, kind and outcome only, never the card's text."""
    path = Path(ws, *STATE, "counts.jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    ref = said.get("question-ref") or f"q-{uuid.uuid4().hex[:12]}"
    seq = 1
    if path.exists():
        for row in path.read_text(encoding="utf-8").splitlines():
            try:
                seq += json.loads(row).get("question_ref") == ref
            except ValueError:
                continue
    kind = ("merge" if card.get("kind") == "merge" else UNDECLARED if names_pr
            else said.get("card-kind") or card.get("kind") or "not-known-yet")
    row = {"ts": now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "question_ref": ref, "card_seq": seq,
           "kind": kind.lower()[:60], "would_go": decision.would_go, "outcome": decision.outcome,
           "rule": decision.rule, "message": decision.message, "lines": list(decision.lines),
           "author_known": decision.author_known, "check_on": on, "answered_after_s": None, "wrong_stop": False}
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, sort_keys=True) + "\n")


def check(question, context, card, *, now: datetime, cfg: Callable[[str], str], io: Readers,
          ws_of: Callable[[], Path]) -> str:
    """Why this card may not go to the owner yet, or ""; counts the card when counting is on."""
    on, counting = _on(cfg, "CARD_CHECK"), _on(cfg, "CARD_CHECK_COUNT")
    if not on and not counting:
        return ""
    try:
        ws: Optional[Path] = ws_of()
    except Exception:  # noqa: BLE001 - without a workspace the rules still run; only records are lost
        ws = None
    decision = decide(question, context, card, now=now, cfg=cfg, io=io if on else Offline(), ws=ws, write=on)
    try:
        count(ws, stated(context), dict(card or {}), decision, on, now,
              names_pr=bool(pull_requests(f"{question or ''}\n{context or ''}")[0]))
    except Exception as e:  # noqa: BLE001 - counting never routes
        print(f"card-check: this card was not counted ({type(e).__name__}).", file=sys.stderr)
    return decision.text if on else ""


def _workspace() -> Path:
    from workspace_default import resolve_workspace  # noqa: PLC0415 - heavy loader
    return resolve_workspace(migrate=False)


def refusal(question: str, context, card=None) -> str:
    """The hook scripts/ask-owner.py calls."""
    return check(question, context, card, now=datetime.now(timezone.utc), cfg=_config, io=Readers(), ws_of=_workspace)
