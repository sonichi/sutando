"""late(text, now): the sentences that set a date well ahead for work and name nothing it waits for.
ahead(text, now): every sentence that names a time well ahead, whatever it says about it.

Words only, English only: nothing is looked up, and a wrong answer costs one question.
"""
from __future__ import annotations

import datetime as dt
import re
from typing import List, Optional

MONTHS = "january february march april may june july august september october november december".split()
DAYS = "monday tuesday wednesday thursday friday saturday sunday".split()
MONTH = {name[:n]: i + 1 for i, name in enumerate(MONTHS) for n in (3, len(name))}
DAY = {name[:n]: i for i, name in enumerate(DAYS) for n in (3, len(name))}
_M = "|".join(sorted(MONTH, key=len, reverse=True))
_D = "|".join(sorted(DAY, key=len, reverse=True))
ZONES = {"PT": "America/Los_Angeles", "PST": "America/Los_Angeles", "PDT": "America/Los_Angeles",
         "PACIFIC": "America/Los_Angeles", "MT": "America/Denver", "CT": "America/Chicago",
         "ET": "America/New_York", "EST": "America/New_York", "EDT": "America/New_York",
         "EASTERN": "America/New_York", "UTC": "UTC", "GMT": "UTC"}

CLOCK = re.compile(r"\b(1[0-2]|0?[1-9])(?::([0-5]\d))?\s?(AM|PM)\b|\b(noon|midnight)\b", re.I)
ZONE = re.compile(r"\s*\(?(" + "|".join(ZONES) + r")\b", re.I)
DATE = re.compile(rf"\b({_M})\b\.? (\d{{1,2}})\b(?:,? (20\d\d)\b)?", re.I)
WEEKDAY = re.compile(rf"\b({_D})\b", re.I)
_TIME = rf"(?:tomorrow|tonight|today|noon|midnight|(?:{_D})\b|(?:{_M})\b\.? \d|\d{{1,2}}(?::\d\d)?\s?(?:AM|PM))"
DUE = re.compile(rf"\b(?:by|due|no later than)\b:?[\s*_~]*(?:around |about |latest |on |in |the )?{_TIME}", re.I)

# One time as written, its day and clock together. A short day name needs its capital: "sat" and "sun" are words.
_CLOCK = rf"(?:{CLOCK.pattern})(?:{ZONE.pattern}\)?)?"
_CLOCKS = rf"{_CLOCK}(?:\s?(?:-|–|to|and)\s?{_CLOCK})?"
_DAY = (rf"(?:(?:next )?\b(?:{'|'.join(DAYS)}|(?-i:{'|'.join(d[:3].title() for d in DAYS)}))\b"
        rf"|{DATE.pattern}|\b(?:tomorrow|tonight|today)\b)")
MOMENT = re.compile(rf"(?:{_CLOCKS},? (?:on )?)?{_DAY}(?:,? {_DAY})*"
                    rf"(?:(?:(?!{_DAY}).){{0,20}}?{_CLOCKS}(?!,? (?:on )?{_DAY}))?|{_CLOCKS}", re.I)

# A date somebody else set, or one that is already history.
TOLD = re.compile(r"\b(?:promised|reminder|was|were|had|did|merged|arrived|landed|closed|missed|instead of"
                  r"|not by|rather than)\b", re.I)
_NAME = rf"(?-i:(?!(?:{'|'.join(d.title() for d in DAY)}|{'|'.join(m.title() for m in MONTH)})\b)[A-Z][a-z]+)"
_WHO = rf"(?:the|it|he|she|they|his|her|their|your|somebody|someone|{_NAME})"
WAIT = re.compile(
    r"\b(?:wait(?:s|ing)? (?:for|on)|waits?:|as soon as|once |after (?!\d|noon|that\b|you)|because"
    rf"|depends? on|blocked (?:by|on)|until {_WHO}|when {_WHO}|before {_WHO}|needs? {_NAME}|so that"
    r"|booked|meeting|class starts|lecture|asleep|sleeping|expires?|runs? out|out of office|vacation|holiday"
    r"|without (?:an|a) (?:answer|no|yes))\b", re.I)


def _clean(text: str) -> str:
    text = re.sub(r"```.*?```", "", text, flags=re.S)
    text = "\n".join(line for line in text.split("\n") if not line.lstrip().startswith(">"))
    text = re.sub(r"`[^`\n]*`", " code ", text)
    text = re.sub(r"[\"“][^\"”]{0,400}[\"”]", " quote ", text)
    return re.sub(r"https?://\S+", " link ", text)


def sentences(text: str) -> List[str]:
    parts = re.split(r"\n|(?<=[.!?]) |(?<=[.!?]\*\*) ", _clean(text))
    return [part.strip() for part in parts if part.strip()]


def when(words: str, now: dt.datetime) -> Optional[dt.datetime]:
    """The moment the words name, in the zone they name (else `now`'s); None when they name none."""
    clock = CLOCK.search(words)
    zone = ZONE.match(words, clock.end()) if clock else None
    if zone:
        try:
            from zoneinfo import ZoneInfo
            now = now.astimezone(ZoneInfo(ZONES[zone[1].upper()]))
        except Exception:  # noqa: BLE001 - no zone data: the computer's own zone
            pass
    today, day = now.date(), None
    named, weekday = DATE.search(words), WEEKDAY.search(words)
    if named:
        try:
            day = dt.date(int(named[3] or today.year), MONTH[named[1].lower()], int(named[2]))
            # No year written: in January, "December 28" is the one just past.
            if not named[3] and (today - day).days > 180:
                day = day.replace(year=today.year + 1)
            elif not named[3] and (day - today).days > 300:
                day = day.replace(year=today.year - 1)
        except ValueError:
            day = None
    if day is None and re.search(r"\btomorrow\b", words, re.I):
        day = today + dt.timedelta(1)
    elif day is None and weekday:
        days = (DAY[weekday[1].lower()] - today.weekday()) % 7
        day = today + dt.timedelta(days or 7 * bool(re.search(r"\bnext $", words[:weekday.start()], re.I)))
    if day is None and clock is None:
        return None
    hour, minute = 18, 0
    if clock and clock[4]:
        hour = 12 if clock[4].lower() == "noon" else 23
    elif clock:
        hour = int(clock[1]) % 12 + (12 if clock[3].upper() == "PM" else 0)
        minute = int(clock[2] or 0)
    return dt.datetime.combine(day or today, dt.time(hour, minute), now.tzinfo)


def ahead(text: str, now: Optional[dt.datetime] = None, minutes: float = 120) -> List[str]:
    now = now or dt.datetime.now().astimezone()

    def far(words: str) -> bool:
        at = when(words, now)
        # Today's date with no clock sets no time.
        return at is not None and (at - now).total_seconds() > minutes * 60 and (
            at.date() != now.date() or bool(CLOCK.search(words)))

    return [line for line in sentences(text)
            if not TOLD.search(line) and any(far(m[0]) for m in MOMENT.finditer(line))]


def late(text: str, now: Optional[dt.datetime] = None, minutes: float = 120) -> List[str]:
    now = now or dt.datetime.now().astimezone()
    lines, found = sentences(text), []
    for i, line in enumerate(lines):
        due = DUE.search(line)
        at = when(line[due.start():due.start() + 70], now) if due else None
        if at is None or (at - now).total_seconds() <= minutes * 60 or TOLD.search(line):
            continue
        if not any(WAIT.search(near) for near in lines[i:i + 2]):
            found.append(line)
    return found
