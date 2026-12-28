"""Why the Claude Code session cannot answer, read from its pane for the server (stop_report).

Three kinds of sign, and only the first is told as a stop:
- firm: Claude Code's own limit menu, live; or its own error or sign-in screen as the last thing on the pane.
- doubtful: words that read like a stop anywhere on the pane (a limit banner without its menu, a reply, a
  tool's output), a turn that ended without an answer (the `park` verb), a new session, a startup dialog, a
  stall. They tell nothing, and end "healthy".
- evidence that it works: a task the session answered (the `stage` verb), or a limit's reset time gone by.
Healthy is told only while the newest evidence is newer than the newest sign, firm or doubtful. A limit whose
menu was closed stands until its reset time or an answer. One small record in the root's state folder keeps
that across a restart of the supervisor; the words told to the owner are quota_card's, not these."""
from __future__ import annotations

import collections
import hashlib
import datetime
import json
import re
import zoneinfo

from ... import claude_local_records as records, stop_report
from ...cli_wedge_patterns import ABNORMAL_PATTERNS
from . import detector, quota_card

FILE = "claude-local-stop.json"
_DOUBT = tuple(rx for name, rx in ABNORMAL_PATTERNS
               if name in ("quota-limit", "out-of-credits", "needs-login", "api-error", "network-error"))
_RULE = re.compile(r"^[\s─-╿]*$")
_DONE = re.compile(r"^\s*[✻✳✶✢✽·*]\s.*\bfor \d+(?:h|m|s)\b")      # "✻ Worked for 3s", under a finished turn
_PROMPT = re.compile(r"^\s*❯(?!\s*\d+\.\s)")
# The input box's upper edge, which may name the session.
_BORDER = re.compile(r"^\s*─{4,}(?: \S.* ─+)?\s*$")
# Drawn between the last message and the box: notices at the right (effort level, update, tmux hint), a plugin's
# band with its fold mark, the note that it will not go on by itself.
_NOTICE = re.compile(r"^ {12,}\S|^\s*(?:\S \w+ · /effort|✔ Update installed\b.*|tmux detected · .*)\s*$"
                     r"|\S\s{3,}\[[-+]\]\s*$|^\s*⎿\s+Automatic continue stopped · ")
_BLOCK = re.compile(r"^\s*(?P<mark>[⎿⏺●])\s*(?P<text>.*)$")
_TOOL = re.compile(r"^\s*[⏺●]\s+\w[\w .:-]*\(")                # a tool's call: the ⎿ under it is that tool's output
# Whole lines Claude Code prints itself when it cannot call the model, by its own openings.
_LOGIN_LINE = re.compile(
    r"(?:not logged in|login expired|login reached its time limit|invalid api key|oauth (?:access )?token (?:has )?"
    r"(?:expired|been revoked|revoked)|api error: 40[13]\b.{0,600}?)\s·\s(?:(?:please )?run /login\b.{0,160}|sign in again to continue)"
    r"|please run /login\s·\sapi error\b.*|(?:✗ )?401 oauth (?:access )?token has expired\. re-authenticate to continue\.", re.I)
_LOGIN_BARE = re.compile(r"please run /login", re.I)
_CREDITS_LINE = re.compile(r"credit balance (?:is )?too low\.?(?:\s·\s.*)?", re.I)
_CREDITS_OUT = re.compile(r"(?:you're|your organization is) out of (?:usage |extra )?credits\b.{0,160}", re.I)
_PINNED = re.compile(r"^\s*⚠\s+Usage limit reached\b", re.I)      # under the box, while it waits a limit out
_LOGIN_SCREEN = re.compile(r"^\s*Select login method:?\s*$", re.I)
_SAID = re.compile(r"resets (?:(?P<day>[A-Za-z0-9 ]+), )?(?P<clock>[0-9:]+[ap]m)(?: \((?P<zone>[^)]+)\))?")


def reset_at(said: str, at: float) -> "float | None":
    """`quota_card.reset_words` as epoch seconds: the first such moment after `at`, in the zone it names (else
    this computer's); None when it says none or names one this computer does not know."""
    found = _SAID.fullmatch(said or "")
    if not found:
        return None
    try:
        zone = zoneinfo.ZoneInfo(found.group("zone")) if found.group("zone") else None
        clock = found.group("clock")
        clock = datetime.datetime.strptime(clock, "%I:%M%p" if ":" in clock else "%I%p").time()
        seen = datetime.datetime.fromtimestamp(at, zone)
        if not found.group("day"):
            when = datetime.datetime.combine(seen.date(), clock, zone)
            return (when if when > seen else when + datetime.timedelta(days=1)).timestamp()
        day, month = sorted(found.group("day").split(), key=str.isalpha)
        for year in (seen.year, seen.year + 1):
            date = datetime.datetime.strptime("%s %s %d" % (month.title(), day, year), "%b %d %Y").date()
            when = datetime.datetime.combine(date, clock, zone).timestamp()
            if when > at:
                return when
    except (ValueError, OSError, zoneinfo.ZoneInfoNotFoundError):
        pass
    return None


def _above_box(lines: list) -> list:
    """The rows above the input box. Rows under it (helpers, a status line) carry the same marks as messages."""
    for i in range(len(lines) - 1, 0, -1):
        if _PROMPT.match(lines[i]) and _BORDER.match(lines[i - 1]):
            return lines[:i - 1]
    prompt = max((i for i, ln in enumerate(lines) if _PROMPT.match(ln)), default=None)
    if prompt is not None and not any(_BLOCK.match(ln) for ln in lines[prompt + 1:]):
        return lines[:prompt]
    return lines


def last_block(text: str) -> "tuple[str, str]":
    """(mark, text) of the last thing said above the input box, its wrapped lines joined; ('', '') when that
    is not one marked block (a running turn's spinner, a reply of several paragraphs) or is a tool's output."""
    lines = _above_box(str(text or "").splitlines())
    while lines and any(rx.search(lines[-1]) for rx in (_RULE, _DONE, _NOTICE)):
        lines = lines[:-1]
    under = []
    for i in range(len(lines) - 1, -1, -1):
        found = _BLOCK.match(lines[i])
        if found:
            above = next((ln for ln in reversed(lines[:i]) if ln.strip()), "")
            if found.group("mark") == "⎿" and _TOOL.match(above):
                break
            return found.group("mark"), " ".join([found.group("text").strip(), *reversed(under)]).strip()
        if not lines[i].startswith("    "):
            break
        under.append(lines[i].strip())
    return "", ""


def login_screen(text: str) -> bool:
    """Whether Claude Code's sign-in choice is what the session waits at: its title with the pane's last
    numbered rows, the caret on one, under it."""
    lines = [ln for ln in str(text or "").splitlines() if ln.strip()]
    title = max((i for i, ln in enumerate(lines) if _LOGIN_SCREEN.match(ln)), default=None)
    if title is None:
        return False
    rows = [ln for ln in lines[title + 1:] if re.match(r"^\s*(?:❯\s*)?\d+\.\s", ln)]
    return bool(rows) and any("❯" in ln for ln in rows) and not any(_PROMPT.match(ln) for ln in lines[title + 1:])


def firm(text: str) -> "str | None":
    """The stop the session sits at now, by Claude Code's own signs only."""
    if detector.limit_menu(text):
        return stop_report.USAGE_LIMIT
    if login_screen(text):
        return stop_report.SIGNED_OUT
    mark, said = last_block(text)
    if _LOGIN_LINE.fullmatch(said) or mark == "⎿" and _LOGIN_BARE.fullmatch(said):
        return stop_report.SIGNED_OUT
    credits = _CREDITS_LINE.fullmatch(said) or mark == "⎿" and _CREDITS_OUT.fullmatch(said)
    return stop_report.OUT_OF_CREDITS if credits else None


def doubts(text: str) -> collections.Counter:
    """The lines of the pane that read like a stop, whoever wrote them."""
    lines = (" ".join(detector._DECOR.sub("", ln).split()) for ln in str(text or "").splitlines())
    return collections.Counter(ln for ln in lines if _PINNED.match(ln) or any(rx.match(ln) for rx in _DOUBT))


def _mark(line: str) -> str:
    """What is kept of a doubtful line: enough to know it again, not its words."""
    return hashlib.sha256(line.encode("utf-8")).hexdigest()[:16]


def _own_banner(line: str, rec: dict) -> bool:
    """Whether `line` is the banner of the limit kept (its reset words, or the hint under it), back in view."""
    return bool(rec.get("said")) and (bool(quota_card._HINT.match(line)) or quota_card.reset_words(line) == rec["said"])


def _load(root) -> dict:
    try:
        rec = json.loads((records.state_dir(root) / FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return rec if isinstance(rec, dict) else {}


def look(root, report, text: str, at: float, session: str = "", stuck: bool = False) -> None:
    """One reading of the pane `text` (what repeats a task's words left out by the caller): tells `report`
    a stop, healthy, or nothing. `stuck`: the session waits at a startup dialog or has stalled."""
    kept = rec = _load(root)
    if rec.get("session") != session:
        rec = {"session": session}          # a new session: what stopped the one before proves nothing here
        report.doubt(at)
    answered, failed = records.turn_times(root)
    report.worked(answered)
    report.doubt(failed)
    seen = doubts(text)
    why = firm(text)
    if why:
        said = quota_card.reset_words(text) if why == stop_report.USAGE_LIMIT else ""
        if rec.get("why") != why or (said and said != rec.get("said")):
            rec = dict(rec, why=why, said=said, until=reset_at(said, at) if said else None)
        rec = dict(rec, seen=at, unsure=False)
        report.doubt(at)
    else:
        known = rec.get("doubts") or {}
        fresh = any(n > known.get(_mark(ln), 0) and not _own_banner(ln, rec) for ln, n in seen.items())
        if fresh or stuck:
            report.doubt(at)
        if rec.get("why"):
            until = rec.get("until")
            rec = dict(rec, unsure=bool(rec.get("unsure") or fresh))
            over = answered > float(rec.get("seen") or 0) or until is None or at >= until
            if over and until is not None and at >= until and not rec["unsure"]:
                report.worked(until)
            if over:
                rec = {"session": session}
    rec = dict(rec, doubts={_mark(ln): n for ln, n in seen.items()})
    if rec != kept:
        records.write_durable(records.state_dir(root) / FILE, json.dumps(rec, sort_keys=True).encode("utf-8"))
    until = rec.get("until")
    report.stand(rec.get("why"), until if until is not None and until > at else None)
