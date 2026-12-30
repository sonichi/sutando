#!/usr/bin/env python3
"""The app-send playbook's only writer of its result: reads the app's message, writes the note's frame.

The task text is `app_send ` and one JSON object (v, app, page, room, link, allowed_by,
allowed_at, text). This script parses it strictly, writes the heading, quotes the app's text
(every line marked, web addresses left out, length limited) and adds the agent's offer as a
separate, labelled line. Fields are shown as quoted strings. The shared writer
(`src/trigger_result.py`) neutralizes result markers, skips a repeat and publishes.

Usage:
  quote_app_send.py check   --task-file <task>
  quote_app_send.py publish --task-file <task> --offer <sentence> [--warning <sentence>] <result path>
  quote_app_send.py skip    --task-file <task> <result path>

`check` prints `deliver` (exit 0) or `skip: <why>` (exit 3). `publish` publishes `[no-send]` for
an event type or tier that is not commons.app_send / guest, an empty text or a repeat. A body
it cannot read gets one fixed sentence (a more exact one for a removed private key). It refuses
(exit 2, nothing written) an offer that is empty, longer than two sentences, holds a web
address or repeats the app's text.
"""
from __future__ import annotations

import argparse
import datetime
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]  # lint-workspace-resolution: allow-repo-root
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))
from chat_secret_filter import PRIVATE_KEY_TYPE, redaction_marker  # noqa: E402
from local_task_protocol import parse_task_headers_by_layout  # noqa: E402

from trigger_result import SKIP_BODY, labels, publish, quote, skip_reason  # noqa: E402

EVENT_TYPE = "commons.app_send"
EMPTY_TEXT = "the text is empty"
UNREADABLE_NOTE = "An app sent something, but I couldn't read it, so nothing of it was kept."
KEY_REMOVED_NOTE = ("An app sent something, but it was removed because it looked like a private key. "
                    "Nothing else was kept.")
PREFIX = "app_send "
KEYS = frozenset(("v", "app", "page", "room", "link", "allowed_by", "allowed_at", "text"))
REQUIRED = ("app", "link", "allowed_by", "allowed_at", "text")
FIELD_LIMIT, TEXT_LIMIT, LINE_LIMIT, OFFER_LIMIT = 80, 600, 12, 300
LINK_LEFT_OUT = "[link left out, see the app's page]"
# With a scheme, "www.", "mailto:", or a host name and a path ("example.com/pay").
_URL_RE = re.compile(r"(?i)\b(?:https?://|www\.|mailto:)\S+|(?<![\w@.-])(?:[\w-]+\.)+[a-z]{2,}/\S*")
_LINK_RE = re.compile(r"https?://\S{1,2040}")
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def _no_duplicates(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"the field {key} appears twice")
        out[key] = value
    return out


def parse_message(task_text: str):
    """(message, None) or (None, why): one `app_send ` object on the task line and nothing after it."""
    line = parse_task_headers_by_layout(task_text).body.split("\n", 1)[0]
    if not line.startswith(PREFIX):
        return None, "the task text is not an app_send message"
    try:
        obj, end = json.JSONDecoder(object_pairs_hook=_no_duplicates).raw_decode(line[len(PREFIX):])
    except ValueError as e:
        return None, f"the message is not one JSON object ({e})"
    if line[len(PREFIX):][end:].strip():
        return None, "something follows the message's JSON object"
    if not isinstance(obj, dict) or set(obj) != KEYS:
        return None, "the message does not have exactly the fields v, app, page, room, link, allowed_by, allowed_at, text"
    if type(obj["v"]) is not int or obj["v"] != 1:
        return None, "the message version is not 1"
    for key in KEYS - {"v"}:
        if not isinstance(obj[key], str):
            return None, f"the field {key} is not a string"
    for key in REQUIRED:
        if not obj[key].strip():
            return None, EMPTY_TEXT if key == "text" else f"the field {key} is empty"
    try:
        datetime.datetime.strptime(obj["allowed_at"], "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None, "allowed_at is not an ISO 8601 UTC time"
    return obj, None


def key_removed(task_text: str) -> bool:
    """The bridge replaced the task line with its private-key redaction marker (event type already matched)."""
    headers = parse_task_headers_by_layout(task_text)
    return (headers.get("event_type") or "").strip() == EVENT_TYPE \
        and headers.body.split("\n", 1)[0].strip() == redaction_marker(PRIVATE_KEY_TYPE)


def owner_zone(task_text: str):
    """The IANA zone named by the task's `local_time:` header, else UTC."""
    value = parse_task_headers_by_layout(task_text).get("local_time") or ""
    try:
        import zoneinfo
        return zoneinfo.ZoneInfo(value.split()[-1])
    except Exception:  # noqa: BLE001 -- no or unknown zone: show UTC
        return datetime.timezone.utc


def local_time(allowed_at: str, zone) -> str:
    when = datetime.datetime.strptime(allowed_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    here = when.astimezone(zone)
    return f"{here:%B} {here.day}, {here.year}, {here.hour % 12 or 12}:{here:%M %p %Z}"


def field(value: str) -> str:
    """A field as one quoted string, web addresses left out: it cannot start another part of the note."""
    flat = " ".join(_URL_RE.sub("[link left out]", _CONTROL_RE.sub(" ", value)).split())
    if len(flat) > FIELD_LIMIT:
        flat = flat[:FIELD_LIMIT - 1] + "…"
    return json.dumps(flat, ensure_ascii=False)


def quoted_text(text: str) -> tuple[list[str], bool]:
    """The app's text as marked lines: web addresses replaced, line and length limits applied."""
    text = _URL_RE.sub(LINK_LEFT_OUT, _CONTROL_RE.sub(" ", text.replace("\r\n", "\n").replace("\r", "\n")))
    cut = len(text) > TEXT_LIMIT
    lines = text[:TEXT_LIMIT].split("\n")
    if len(lines) > LINE_LIMIT:
        lines, cut = lines[:LINE_LIMIT], True
    return ["> " + line if line else ">" for line in lines], cut


def _norm(s: str) -> str:
    return " ".join(s.split()).casefold()


def offer_problem(offer: str, text: str, what: str = "offer", sentences: int = 2) -> str | None:
    one = offer.strip()
    if not one:
        return f"the {what} is empty"
    if "\n" in one or len(one) > OFFER_LIMIT:
        return f"the {what} must be one line of at most {OFFER_LIMIT} characters"
    if len([s for s in _SENTENCE_SPLIT.split(one) if s.strip()]) > sentences:
        return f"the {what} is longer than {sentences} sentence{'s' if sentences > 1 else ''}"
    if _URL_RE.search(one):
        return f"the {what} holds a web address"
    low = _norm(one)
    if _norm(text) in low or any(len(_norm(l)) >= 15 and _norm(l) in low for l in text.split("\n")):
        return f"the {what} repeats the app's text word for word"
    return None


def build_note(msg: dict, zone, offer: str, warning: str = "") -> str:
    where = f" in {field(msg['room'])}" if msg["room"].strip() else ""
    lines = [f"App {field(msg['app'])}{where} sent this by itself. You didn't press anything."]
    page = f"Page: {field(msg['page'])}. " if msg["page"].strip() else ""
    lines.append(f"{page}Allowed by {field(msg['allowed_by'])} on {local_time(msg['allowed_at'], zone)}.")
    marked, cut = quoted_text(msg["text"])
    lines += ["It sent this text (every line starts with \">\"):", *marked, ""]
    if cut:
        lines.append("(Cut here; the rest is on the app's page.)")
    link = msg["link"].strip()
    if _LINK_RE.fullmatch(link):
        lines.append(f"Page link, if the page still exists: {link}")
    if warning.strip():
        lines.append(f"Careful, from your agent: {warning.strip()}")
    lines.append(f"Your agent's offer (not from the app): {offer.strip()}")
    return quote("\n".join(lines)) + "\n"


def marks_problem(task_text: str) -> str | None:
    """Why the header's event type or tier is not the one this playbook answers, else None."""
    headers = parse_task_headers_by_layout(task_text)
    event = (headers.get("event_type") or "").strip()
    tier = (headers.get("access_tier") or "").strip()
    if event != EVENT_TYPE:
        return f"the event type is {event or 'missing'}, not {EVENT_TYPE}"
    return None if tier == "guest" else f"the tier is {tier or 'missing'}, not guest"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("check", "publish", "skip"):
        p = sub.add_parser(name)
        p.add_argument("--task-file", required=True, type=Path)
        if name != "check":
            p.add_argument("result")
            for flag in ("--title", "--outcome", "--parent"):
                p.add_argument(flag)
        if name == "publish":
            p.add_argument("--offer", default="")
            p.add_argument("--warning", default="")
    args = ap.parse_args(argv)
    task_text = args.task_file.read_text(encoding="utf-8", errors="replace")
    msg, unreadable = None, None
    reason = marks_problem(task_text)
    if not reason:
        msg, unreadable = parse_message(task_text)
        reason = EMPTY_TEXT if unreadable == EMPTY_TEXT else skip_reason(args.task_file)
        if key_removed(task_text):
            msg, unreadable = None, KEY_REMOVED_NOTE
        elif unreadable and unreadable != EMPTY_TEXT:
            unreadable = UNREADABLE_NOTE
    fixed = unreadable if unreadable != EMPTY_TEXT else None
    if args.cmd == "check":
        print(f"skip: {reason}" if reason else "deliver (the script publishes one fixed sentence, not a note)"
              if fixed else "deliver")
        return 3 if reason else 0
    if args.cmd == "skip" or reason:
        if reason:
            print(f"quote_app_send: {reason}; published {SKIP_BODY}", file=sys.stderr)
        return publish(args.result, SKIP_BODY + "\n", labels(args))
    if fixed:
        print(f"quote_app_send: published a fixed sentence: {fixed}", file=sys.stderr)
        return publish(args.result, quote(fixed) + "\n", labels(args))
    for what, value, count in (("offer", args.offer, 2), ("warning", args.warning, 1)):
        if what == "warning" and not value.strip():
            continue
        problem = offer_problem(value, msg["text"], what, count)
        if problem:
            print(f"quote_app_send: {problem}; nothing published", file=sys.stderr)
            return 2
    return publish(args.result, build_note(msg, owner_zone(task_text), args.offer, args.warning), labels(args))


if __name__ == "__main__":
    raise SystemExit(main())
