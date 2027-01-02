#!/usr/bin/env python3
"""Morning briefing for Sutando.

Runs daily at 6:57am via cron. No external credentials needed.
Sources: weather (Open-Meteo), the agent-written Google-calendar cache, macOS
Calendar + Reminders (owner opt-in only: they raise a macOS permission prompt),
overnight Discord DMs, pending questions, system health.

Output: results/proactive-<ts>.txt (voice speaks it) + Discord DM.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib.request import urlopen
from urllib.error import URLError

# Sibling scripts are launched with cwd=WORKSPACE, so their paths must not depend
# on it. Defensive only: Python >=3.11 already absolutises __file__ (bpo-20443).
_SRC_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_SRC_DIR))
from workspace_default import resolve_workspace  # noqa: E402
from result_publish import publish_text  # noqa: E402
from util_paths import personal_path  # noqa: E402

_MACOS_TOOLS_SCRIPTS = _SRC_DIR.parent / "skills" / "macos-tools" / "scripts"
sys.path.insert(0, str(_MACOS_TOOLS_SCRIPTS))
try:
    import native_pim_consent as consent  # noqa: E402  (the one denial/opt-in policy)
except ImportError:  # the skill is optional: without it the local apps are simply not read
    consent = None

WORKSPACE = resolve_workspace()
RESULTS_DIR = WORKSPACE / "results"
STATE_DIR = WORKSPACE / "state"

# Agent-written cache of the owner's real (Google Workspace) calendar. This
# standalone script cannot reach the Station connector, but the core agent can —
# it writes today's events here during the morning cron. See get_calendar_events.
CALENDAR_CACHE_FILE = STATE_DIR / "calendar-today.json"

# Why the calendar came back None, when the owner can act on it; None = plain "couldn't read".
# Owner-facing: never a config key or tool name; the operator opt-in is documented in SKILL.md.
CALENDAR_UNREAD_NOTE: str | None = None
CALENDAR_UNREAD_PLAIN = "I couldn't read your calendar this morning."
NO_CALENDAR_SOURCE_NOTE = (
    "I couldn't read your calendar: Google Calendar isn't connected. "
    "You can connect it in s.space."
)
NO_MACOS_TOOLS_NOTE = (
    "I couldn't read your calendar: the local Calendar app isn't available on this Mac. "
    "You can connect Google Calendar in s.space."
)
CALENDAR_DENIED_NOTE = (
    "I couldn't read your calendar: macOS denied Calendar access "
    "(System Settings → Privacy & Security → Automation); I won't ask again."
)
# Why reminders came back None, when the owner can act on it; None = say nothing extra.
# Reminders the owner never turned on are not news, so that case carries no note.
REMINDERS_UNREAD_NOTE: str | None = None
NO_REMINDERS_SKILL_NOTE = "I couldn't read your reminders: the local Reminders app isn't available on this Mac."
PENDING_UNREAD_NOTE = "I couldn't check your pending questions just now."
PHONE_DOWN_NOTE = "Phone calls can't reach you right now."
# health-check.py emits these rows only when the phone feature is set up on this host.
PHONE_HEALTH_ITEMS = ("ngrok", "tailscale-funnel", "conversation-server")

# Weather codes → one-word description
WEATHER_CODES = {
    0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "overcast",
    45: "foggy", 48: "foggy",
    51: "drizzly", 53: "drizzly", 55: "drizzly",
    61: "rainy", 63: "rainy", 65: "heavy rain",
    71: "snowy", 73: "snowy", 75: "heavy snow",
    80: "showery", 81: "showery", 82: "heavy showers",
    95: "stormy", 96: "stormy", 99: "stormy",
}


def _run_applescript(script: str, timeout: int = 8) -> tuple[str | None, str]:
    """Run an AppleScript and return (stdout, stderr).

    Returns (output_text, "") on success, (None, error_text) on failure.
    Callers that only need the output can ignore the second element.
    """
    try:
        r = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True, text=True, timeout=timeout
        )
        if r.returncode == 0:
            return r.stdout.strip(), ""
        return None, r.stderr.strip()
    except (subprocess.TimeoutExpired, OSError):
        return None, ""


def weather_coordinates() -> Optional[tuple[float, float]]:
    """Return configured, valid coordinates without assuming a location."""
    from sutando_config import config_get
    try:
        lat = float(config_get("WEATHER_LAT"))
        lon = float(config_get("WEATHER_LON"))
    except (TypeError, ValueError):
        return None
    if -90 <= lat <= 90 and -180 <= lon <= 180:
        return lat, lon
    return None


def weather_location_configured() -> bool:
    return weather_coordinates() is not None


def get_weather() -> Optional[str]:
    """Fetch current conditions only for a configured location."""
    coordinates = weather_coordinates()
    if coordinates is None:
        return None
    lat, lon = coordinates
    try:
        from sutando_config import config_get
        unit = (config_get("WEATHER_UNIT", "fahrenheit") or "fahrenheit").strip().lower()
        if unit not in ("fahrenheit", "celsius"):
            unit = "fahrenheit"
        unit_symbol = "°F" if unit == "fahrenheit" else "°C"

        url = (
            f"https://api.open-meteo.com/v1/forecast"
            f"?latitude={lat}&longitude={lon}"
            f"&current=temperature_2m,weather_code"
            f"&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max"
            f"&timezone=auto&forecast_days=1&temperature_unit={unit}"
        )
        with urlopen(url, timeout=8) as resp:
            d = json.loads(resp.read())
        cur = d["current"]
        day = d["daily"]
        temp = round(cur["temperature_2m"])
        code = cur["weather_code"]
        high = round(day["temperature_2m_max"][0])
        low = round(day["temperature_2m_min"][0])
        rain = day["precipitation_probability_max"][0]
        desc = WEATHER_CODES.get(code, "variable")
        rain_note = f", {rain}% chance of rain" if rain >= 30 else ""
        return f"{temp}{unit_symbol} and {desc}, high of {high}, low of {low}{rain_note}"
    except (URLError, KeyError, ValueError, OSError):
        return None


def _read_calendar_cache() -> list[dict] | None:
    """Read today's calendar from the agent-written Google cache.

    This script cannot reach the owner's Google Workspace calendar (the Station
    connector is agent-only), but the core agent can — during the morning cron
    it writes ``state/calendar-today.json``::

        {"date": "YYYY-MM-DD", "events": [{"raw": "9:30am Standup"}, ...]}

    Returns the events list when the cache is present and stamped for TODAY,
    else None (absent / stale / corrupt — never show yesterday's schedule, and
    never a ``"state": "disconnected"`` record, which replaces the day's events).
    """
    try:
        data = json.loads(CALENDAR_CACHE_FILE.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("date") != datetime.now().strftime("%Y-%m-%d"):
        return None
    if data.get("state") == "disconnected":
        return None
    raw_events = data.get("events")
    if not isinstance(raw_events, list):
        return None
    events: list[dict] = []
    for ev in raw_events:
        start = ""
        if isinstance(ev, dict):
            raw = (ev.get("raw") or "").strip()
            cal = ev.get("calendar", "")
            start = str(ev.get("start") or "").strip()
        else:
            raw, cal = str(ev).strip(), ""
        if raw:
            out = {"raw": raw, "calendar": cal}
            # This loop rebuilds each event, so any field not named here is
            # dropped — `start` must be carried or _next_event() never fires.
            if start:
                out["start"] = start
            events.append(out)
    return events


def _google_cache_configured() -> bool:
    """True when this host has a Google-calendar cache on disk, whatever it
    holds.

    The fallback is reached when the cache is absent, stale OR corrupt, so
    only ABSENCE is evidence the owner's calendar is not in Google. A file
    that exists but cannot be parsed — truncated, half-written, or drifted
    off the schema — means blind, and a blind source is never a clear day.
    Parsing it to decide this inverted the answer on exactly those hosts.
    """
    try:
        # Lexical: a dangling symlink is a BROKEN cache, and exists() calls it
        # absent — the one filesystem shape that renders a false clear day.
        os.lstat(CALENDAR_CACHE_FILE)
    except FileNotFoundError:
        return False
    except OSError:
        # A probe that cannot answer is not evidence of absence.
        return True
    return True


def _parse_start(ev: dict):
    """Return an aware datetime for `ev['start']`, or None if absent/unparseable.

    `start` is optional by design: the gws producer supplies an ISO timestamp,
    while piped connector events and the macOS AppleScript fallback do not. A
    missing or malformed value must never be treated as "now" or as the epoch —
    either would silently reorder the day.
    """
    raw = str(ev.get("start") or "").strip()
    if not raw:
        return None
    # A bare YYYY-MM-DD is an ALL-DAY event: the DAY is known, the time of day is
    # not, and midnight would read as already-past for the rest of the day.
    if "T" not in raw and ":" not in raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:                 # naive but time-bearing: assume local
        dt = dt.astimezone()
    return dt


def _all_starts_known(events: list[dict]) -> bool:
    """True only if EVERY event has a usable start.

    Both time-based claims assert something about the whole day, so partial
    knowledge cannot support either: one unknown-time event may be upcoming.
    """
    return bool(events) and all(_parse_start(e) is not None for e in events)


def _last_event(events: list[dict]):
    """The latest event by parsed start — not list order, which may be unsorted."""
    dated = [(s, e) for e in events if (s := _parse_start(e)) is not None]
    return max(dated, key=lambda pair: pair[0])[1] if dated else None


def _next_event(events: list[dict], now=None):
    """The earliest event still ahead of `now`, or None.

    Events with no parseable start are skipped rather than assumed upcoming.
    """
    now = now or datetime.now().astimezone()
    future = [(s, e) for e in events
              if (s := _parse_start(e)) is not None and s > now]
    return min(future, key=lambda pair: pair[0])[1] if future else None


def _calendar_source() -> str:
    from sutando_config import config_get_env_first
    return (config_get_env_first("MORNING_BRIEFING_CALENDAR_SOURCE", "") or "").strip().lower()


def _native_pim_opted_in() -> bool:
    """Owner opt-in for the local Calendar/Reminders apps. They raise a macOS
    permission prompt, so an unattended cron never touches them unasked."""
    if _calendar_source() == "macos":
        return True
    if consent is None:
        return False
    return consent.env_allows() or consent.consent_marker(STATE_DIR).exists()


def _calendar_denied_marker() -> Path:
    return consent.denial_marker("Calendar", STATE_DIR)


def get_calendar_events() -> list[dict] | None:
    """Today's calendar events, or None when no source could be read.

    Source order:
      1. The Google-calendar cache (``state/calendar-today.json``) written by the
         core agent from the Station connector — the default, and the ONLY source
         that sees the owner's Google Workspace calendar.
      2. Local macOS Calendar.app via AppleScript — only when the owner opted in
         with ``MORNING_BRIEFING_CALENDAR_SOURCE=macos`` (or
         ``SUTANDO_ALLOW_NATIVE_PIM=1``). It raises a macOS Automation prompt,
         so it never runs unasked. An EMPTY result is only trusted on hosts that
         have never written a Google cache; where one exists, empty means blind.

    ``MORNING_BRIEFING_CALENDAR_SOURCE=google`` pins the cache as the only trusted
    source: missing/stale → None ("couldn't read"), never a local read. With no
    source at all, None comes with ``CALENDAR_UNREAD_NOTE`` naming the fix.

    Returns a list of events ([] means verified empty) or None when the calendar
    could not be read — callers must not render None as "clear".

    Respects MORNING_BRIEFING_SKIP_CALENDARS (comma-separated list of calendar
    names to exclude, e.g. "Home,Wedding,Birthdays"; case-insensitive).
    """
    global CALENDAR_UNREAD_NOTE
    CALENDAR_UNREAD_NOTE = None
    cached = _read_calendar_cache()
    if cached is not None:
        return cached
    if _calendar_source() == "google":
        # Trusted source expected but unavailable — do NOT fall back to a local
        # read that can't see the work calendar and would look falsely "clear".
        print(
            "  calendar: google source expected but cache missing/stale — reporting unread",
            file=sys.stderr,
        )
        if _google_reported_disconnected():
            CALENDAR_UNREAD_NOTE = NO_CALENDAR_SOURCE_NOTE
        return None
    if _native_pim_opted_in():
        return _read_local_calendar()
    # No cache is not proof of no connector: only the connector's own answer is.
    if _google_reported_disconnected():
        CALENDAR_UNREAD_NOTE = NO_CALENDAR_SOURCE_NOTE
    print(
        "  calendar: no Google cache for today and the local Calendar.app is opt-in "
        "(MORNING_BRIEFING_CALENDAR_SOURCE=macos); "
        f"connector reported disconnected: {CALENDAR_UNREAD_NOTE is not None}; reporting unread",
        file=sys.stderr,
    )
    return None


def _google_reported_disconnected() -> bool:
    """True when today's calendar record is the connector's own "not connected" answer."""
    try:
        data = json.loads(CALENDAR_CACHE_FILE.read_text())
    except (OSError, ValueError):
        return False
    return (isinstance(data, dict) and data.get("state") == "disconnected"
            and data.get("date") == datetime.now().strftime("%Y-%m-%d"))


_CALENDAR_SCRIPT = '''
set theDate to (current date)
set hours of theDate to 0
set minutes of theDate to 0
set seconds of theDate to 0
set endDate to theDate + (24 * 60 * 60)
set output to ""
tell application "Calendar"
    repeat with cal in every calendar
        set calName to name of cal
        set evts to (every event of cal whose start date >= theDate and start date < endDate)
        repeat with ev in evts
            set evTitle to summary of ev
            set evStart to start date of ev
            set h to hours of evStart
            set m to minutes of evStart
            set ampm to "am"
            if h >= 12 then
                set ampm to "pm"
                if h > 12 then set h to h - 12
            end if
            if h = 0 then set h to 12
            set mStr to m as text
            if m < 10 then set mStr to "0" & mStr
            set output to output & calName & "\\t" & h & ":" & mStr & ampm & " " & evTitle & "\\n"
        end repeat
    end repeat
end tell
return output
'''


def _record_calendar_denial(marker: Path) -> None:
    consent.record_denial("Calendar", STATE_DIR)
    print(
        "  calendar: Automation permission denied (-1743). Recorded in "
        f"{marker.name}; the local read stays off until the owner grants Calendar under "
        f"System Settings → Privacy & Security → Automation and runs `{consent.GRANT_COMMAND}`.",
        file=sys.stderr,
    )


def _read_local_calendar() -> list[dict] | None:
    """One AppleScript read of Calendar.app — never launches the app, never retries.
    A stored denial (-1743) is final: recorded once, later runs skip the read."""
    global CALENDAR_UNREAD_NOTE
    if consent is None:
        CALENDAR_UNREAD_NOTE = NO_MACOS_TOOLS_NOTE
        print("  calendar: local read needs the macos-tools skill (native_pim_consent); not installed",
              file=sys.stderr)
        return None
    marker = _calendar_denied_marker()
    if marker.exists():
        CALENDAR_UNREAD_NOTE = CALENDAR_DENIED_NOTE
        print(f"  calendar: automation denied earlier ({marker.name}); not asking again",
              file=sys.stderr)
        return None
    result, err = _run_applescript(_CALENDAR_SCRIPT, timeout=10)
    if result is None:
        if err:
            print(f"  calendar: AppleScript error — {err}", file=sys.stderr)
        if consent.is_denied(err):
            CALENDAR_UNREAD_NOTE = CALENDAR_DENIED_NOTE
            _record_calendar_denial(marker)
        return None
    from sutando_config import config_get
    skip_cals_raw = config_get("MORNING_BRIEFING_SKIP_CALENDARS", "") or ""
    skip_cals = {c.strip().lower() for c in skip_cals_raw.split(",") if c.strip()}
    # Dedup by (time_str, title) — cross-calendar duplication (#966).
    seen: set[str] = set()
    events = []
    for line in result.splitlines():
        line = line.strip()
        if not line:
            continue
        # New format: "CalendarName\t10:30am Title"
        if "\t" in line:
            cal_name, _, event_str = line.partition("\t")
        else:
            cal_name, event_str = "", line
        # Filter by calendar skip-list (closes #964).
        if cal_name.lower() in skip_cals:
            continue
        event_str = event_str.strip()
        # Skip untitled events (closes #967): drop if nothing follows the
        # time token (AppleScript returns "10:30am " with empty title).
        parts = event_str.split(" ", 1)
        if len(parts) < 2 or not parts[1].strip():
            continue
        # Dedup cross-calendar events with identical time+title (#966).
        key = event_str.lower()
        if key in seen:
            continue
        seen.add(key)
        events.append({"raw": event_str, "calendar": cal_name})
    if not events and _google_cache_configured():
        # Local Calendar.app carries none of the Google work account here, so
        # an empty read is "I cannot see it", never "the day is clear".
        print(
            "  calendar: local read empty but this host has a Google cache — reporting unread",
            file=sys.stderr,
        )
        return None
    return events


def get_reminders() -> "list[str] | None":
    """Today's and overdue reminders, or None when the query could not run.

    None and [] are different facts and the caller relies on the difference:
    [] is a verified-empty list, None is "I do not know". Returning [] for a
    timeout let `synthesize()` fold an unanswered query into "Everything looks
    clean" — the same shape as the 2026-07-21 falsely-clear calendar bug
    (#2256), which is why `get_calendar_events()` already draws this line.
    """
    global REMINDERS_UNREAD_NOTE
    REMINDERS_UNREAD_NOTE = None
    if not _native_pim_opted_in():
        print("  reminders: local Reminders.app is opt-in "
              "(MORNING_BRIEFING_CALENDAR_SOURCE=macos); not read", file=sys.stderr)
        return None
    script_path = _MACOS_TOOLS_SCRIPTS / "reminders.py"
    if consent is None or not script_path.exists():
        REMINDERS_UNREAD_NOTE = NO_REMINDERS_SKILL_NOTE
        print("  reminders: local read needs the macos-tools skill; not installed", file=sys.stderr)
        return None
    try:
        # The host opt-in was verified above; it is passed as the env consent,
        # never as --owner-asked (nobody asked in a conversation here).
        r = subprocess.run(
            [sys.executable, str(script_path), "list", "--due-today"],
            capture_output=True, text=True, timeout=10,
            env={**os.environ, consent.ENV: "1"},
        )
        if r.returncode != 0:
            return None
        items = []
        # reminders.py prints the human-readable sentinel "No reminders."
        # (exit 0) when the due-today list is empty — skip it so the empty
        # state doesn't get counted as a single reminder and rendered as
        # "Reminders due: No reminders.".
        empty_sentinels = {"no reminders.", "no reminders"}
        for line in r.stdout.splitlines():
            line = line.strip()
            if line and not line.startswith("#") and line.lower() not in empty_sentinels:
                items.append(line)
        # No cap here, for the same reason as get_health_issues(): the renderer
        # is the only place that can still see the total it is omitting from.
        return _demote_stale_reminders(items)
    except (subprocess.TimeoutExpired, OSError):
        return None


# TWO years, not one: the due clause gives only year granularity, so `year_now - 1`
# would demote a December item in January — one month overdue, not a year.
_STALE_YEARS = 2
# Anchored to the literal `(due` so a lowercase "due" in a TITLE cannot supply the year;
# any 4-digit run, because an alternation of plausible years cannot match a corrupt one.
_DUE_YEAR_RE = re.compile(r"\(due\b[^)]*?\b(\d{4})\b")


def _reminder_due_year(line):
    """The year in a reminder's `(due …)` clause, or None. Takes the LAST clause: the
    real one is appended, so a title containing `(due …)` cannot win."""
    m = _DUE_YEAR_RE.findall(line)
    return int(m[-1]) if m else None


def _demote_stale_reminders(items, now=None):
    """Move reminders overdue by >= two calendar years to the END. Never drops; an
    unparseable date keeps its position so a format change cannot bury a live one."""
    year_now = (datetime.fromtimestamp(now) if now else datetime.now()).year
    cutoff = year_now - _STALE_YEARS
    fresh, stale = [], []
    for it in items:
        y = _reminder_due_year(it)
        (stale if (y is not None and y <= cutoff) else fresh).append(it)
    return fresh + stale


def get_overnight_discord(now: float | None = None) -> list[str]:
    """Owner Discord DMs from the last 8 hours, newest last (max 5).

    Reads the TASK FILES the bridge writes, not `logs/discord-bridge.log`.

    The log cannot answer this question. Its docstring promised an 8-hour window
    and the code computed `cutoff = time.time() - 8 * 3600` and then never used
    it: the effective window was `splitlines()[-200:]`, a line count. That is not
    an oversight that a one-line patch fixes — the `[msg] #DM` lines carry no
    timestamp at all (measured 2026-08-02: 10 of 6,754 lines in the live log had
    an ISO stamp, and none of them were message lines), so there is nothing for a
    time cutoff to compare against. Meanwhile the line window silently shrinks as
    the bridge gets chattier: on the same log, all 9 matching DM lines sat at
    indices 596-6177 while the window began at 6,554, so the briefing reported
    ZERO overnight messages on a day that had them. The failure direction is
    false-clean, which is the worst one for a daily briefing.

    The bridge already writes a properly timestamped record of every DM it
    processes: `tasks/task-<id>.txt`, archived to `tasks/archive/` after
    handling, each carrying an ISO `timestamp:`, `source:`, `channel_name:` and
    `access_tier:`. Reading those makes the promised 8-hour filter actually
    implementable, with no new instrumentation.

    Owner DMs are `source: discord` + `channel_name: DM` + `access_tier: owner`.
    The tier check is what replaces the old sender-name exclusion: peer bots post
    to shared channels as `team`, so they cannot reach this list.
    """
    now = time.time() if now is None else now
    cutoff = now - 8 * 3600
    tasks_dir = WORKSPACE / "tasks"
    archive = tasks_dir / "archive"
    found: list[tuple[float, str]] = []
    # The archive is MONTH-PARTITIONED (`tasks/archive/YYYY-MM/<id>.txt`, PR
    # #591); the flat form is legacy and only holds tasks archived before it.
    # Scanning the flat form alone reproduces the very false-clean this function
    # exists to fix: measured on the live workspace, 280 flat vs 178 month-
    # partitioned, and in an 8-hour window 1 owner DM flat vs 2 missed. One
    # level deep, matching discord-bridge.py's own `archive.glob(f"*/{id}.txt")`
    # — not rglob, which would walk unbounded depth.
    globs = ((tasks_dir, "task-*.txt"),
             (archive, "task-*.txt"),
             (archive, "*/task-*.txt"))
    for directory, pattern in globs:
        if not directory.is_dir():
            continue
        for path in directory.glob(pattern):
            try:
                head = path.read_text(errors="replace")
            except OSError:
                continue
            fields = dict(re.findall(r"^([a-z_]+):[ \t]*(.*)$", head, re.M))
            if fields.get("source") != "discord":
                continue
            if fields.get("channel_name") != "DM":
                continue
            if fields.get("access_tier", "owner") != "owner":
                continue
            stamp = fields.get("timestamp", "")
            try:
                when = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
            except ValueError:
                continue
            # BOTH edges. Only the lower one was enforced, so a single
            # future-dated timestamp counted as "overnight" in every briefing
            # until the wall clock caught up — unbounded, and the mirror image
            # of the false-clean this function exists to fix. The risk is not
            # theoretical now that briefing truth rests on mutable on-disk
            # stamps: clock skew, a hand-edited file, or imported state all
            # produce one. Both bounds inclusive: `cutoff` is 8h ago exactly,
            # and a task written this instant must still count.
            if not cutoff <= when <= now:
                continue
            body = ""
            m = re.search(r"^task:[ \t]*(.*)$", head, re.M)
            if m:
                body = m.group(1).strip()[:80]
            found.append((when, body))
    found.sort()
    return [body for _when, body in found[-5:]]


import pending_questions_reader  # noqa: E402
import skill_roots  # noqa: E402


#: The briefing is SPOKEN (voice reads results/proactive-morning-*.txt) as well as
#: DM'd, so a title clipped mid-word is read aloud as a mid-word fragment. A hard
#: `title[:60]` produced, from a real 2026-08-02 run:
#:     "WIRE - awaiting your verdict / steer (no urgency; nothing bl"
#: - cut inside "blocked", and leaving an unmatched "(" so the parenthetical never
#: closes. Clip on a word boundary instead, and drop a parenthetical that the clip
#: left open rather than speaking half of it.
def _cut_at_imbalance(s: str) -> str:
    """Truncate `s` at the first bracket that cannot be matched, either way.

    Both directions matter and only one was handled before. Stripping a leading
    "(" shifts the slice window one character right, which can pull the matching
    ")" into the output ALONE -- the mirror image of the orphan being removed:

        clip_for_speech("(abcdefghi) long trailing title", 11) -> "abcdefghi)..."

    A single left-to-right pass covers both: an unmatched ")" truncates before
    itself; anything still open at the end truncates before the FIRST unmatched
    "(" (not the last -- cutting at the first is what guarantees balance when
    several are open).
    """
    stack: list[int] = []
    for i, ch in enumerate(s):
        if ch == "(":
            stack.append(i)
        elif ch == ")":
            if not stack:
                return s[:i]
            stack.pop()
    return s[:stack[0]] if stack else s


#: The briefing is SPOKEN (voice reads results/proactive-morning-*.txt) as well as
#: DM'd, so a title clipped mid-word is read aloud as a mid-word fragment. A hard
#: `title[:60]` produced, from a real 2026-08-02 run:
#:     "WIRE - awaiting your verdict / steer (no urgency; nothing bl"
#: - cut inside "blocked", and leaving an unmatched "(" so the parenthetical never
#: closes. Clip on a word boundary instead, and never emit an unbalanced bracket.
def clip_for_speech(text: str, limit: int) -> str:
    """Clip to <= limit chars without cutting a word or orphaning a bracket.

    Returns text unchanged when it already fits, so the common case is untouched
    -- including text that is ALREADY unbalanced at the source. The contract is
    "clipping must not create an orphan", not "rewrite titles we did not clip".
    """
    text = text.strip()
    if len(text) <= limit:
        return text

    def _shorten(s: str) -> str:
        # limit - 1 reserves the ellipsis, so the result is never over the limit.
        head = s[:limit - 1]
        cut = head.rfind(" ")
        if cut > 0:
            head = head[:cut]
        return _cut_at_imbalance(head).rstrip(" ,;:-\u2014/(")

    head = _shorten(text)
    if not head:
        # The whole window sat inside a parenthetical opening at character 0.
        # Drop the bracket and re-shorten -- through the SAME balance guard, which
        # is what the first version of this fix missed.
        head = _shorten(text.lstrip("(").lstrip())
    return head + "\u2026"


def get_pending_questions() -> dict:
    """{"count": n | None, "link": str | None, "unavailable": bool, "reason": str | None} from
    the one pending-questions reader. The briefing speaks a COUNT and where to open it, never
    the questions themselves: they are sent as they come up, not re-delivered on a schedule.
    An unreadable room is `count` None — said as unknown, never as none.
    """
    g = pending_questions_reader.gather(WORKSPACE, skill_roots.declared(pending_questions_reader.DECLARATION, WORKSPACE))
    for note in g["notes"]:
        print(f"  pending questions: {note}", file=sys.stderr)
    if g["unavailable"]:
        print(f"  pending questions: unavailable — {g['reason']}", file=sys.stderr)
    return {"count": None if g["unavailable"] else len(g["waiting"]), "link": g.get("link"),
            "unavailable": g["unavailable"], "reason": g["reason"]}


def pending_summary(pending) -> str:
    """The count for the log line: a number, or "unknown (room unreachable)"."""
    if not isinstance(pending, dict):
        return str(len(pending or []))
    return "unknown (room unreachable)" if pending.get("count") is None else str(pending["count"])


def pending_line(pending) -> Optional[str]:
    """The spoken/DM'd sentence for the count, or None when there is nothing to say."""
    if not pending:
        return None
    if not isinstance(pending, dict):  # a bare list of titles: only its length is said
        pending = {"count": len(pending)}
    if pending.get("unavailable") or pending.get("count") is None:
        return PENDING_UNREAD_NOTE  # the reason is logged by get_pending_questions()
    n = pending["count"]
    if not n:
        return None
    where = f" Open it: {pending['link']}." if pending.get("link") else ""
    noun = "One pending question is" if n == 1 else f"{n} pending questions are"
    return f"{noun} waiting in your Pending questions database.{where}"


def get_health_issues() -> "list[str] | None":
    """Failed health items, or None when the check could not run.

    Same contract as `get_reminders`: [] means the check ran and found nothing,
    None means it did not run. A timed-out health check returning [] made the
    briefing assert a clean system it had never inspected.
    """
    hc = _SRC_DIR / "health-check.py"
    if not hc.exists():
        return None
    try:
        r = subprocess.run(
            [sys.executable, str(hc)],
            capture_output=True, text=True, timeout=30,
            cwd=str(WORKSPACE)
        )
        issues = []
        for line in r.stdout.splitlines():
            if "✗" in line:  # only real failures, not warns (warns are expected/known)
                # Format: "  ✗ <name>   <status>   <detail>"
                # Strip the symbol and collapse whitespace
                clean = re.sub(r'^\s*[✗⚠]\s*', '', line)
                # Split on 2+ spaces to get name, status, detail
                parts = re.split(r'\s{2,}', clean.strip())
                if len(parts) >= 3:
                    name, status, detail = parts[0], parts[1], parts[2]
                    issues.append(f"{name}: {detail}")
                elif parts:
                    issues.append(parts[0])
        # A non-zero exit is AMBIGUOUS here and must not be read as failure
        # alone: health-check.py ends in `sys.exit(1 if issues else 0)`, so
        # non-zero is its normal way of saying "I found problems" — and those
        # problems are exactly what this function is for. The crash case is
        # non-zero WITH nothing parseable (import error, traceback on stderr,
        # empty stdout): the run produced no verdict at all, so the answer is
        # "unknown", not "clean".
        if r.returncode != 0 and not issues:
            return None
        for issue in issues:  # the briefing may shorten a detail; the log keeps it whole
            print(f"  health: {issue}", file=sys.stderr)
        # No cap here: the count is what makes a partial list honest, and a cap
        # applied before the renderer destroys it. synthesize() bounds the prose.
        return issues
    except (subprocess.TimeoutExpired, OSError):
        return None


def _health_name(issue: str) -> str:
    """The check name of a get_health_issues() item ("name: detail")."""
    return issue.split(":", 1)[0].strip()


# What only an operator can act on: a config assignment, an exception name, a URL, an HTTP status.
_OPERATOR_ONLY = re.compile(r"[A-Z_]{6,}=|\b\w*(?:Error|Exception)\b|\b(?:https?|wss?)://|\(\s*\d{3}\s*\)")


def _health_for_owner(issue: str) -> str:
    """The item as the owner reads it: "name: detail", or the name alone when the detail is operator-only."""
    return _health_name(issue) if _OPERATOR_ONLY.search(issue) else issue


def synthesize(weather, events, reminders, discord_msgs, pending_qs, health_issues,
               *, weather_location_known=True) -> str:
    now = datetime.now()
    hour = now.hour
    if hour < 12:
        greeting = "Good morning"
    elif hour < 17:
        greeting = "Good afternoon"
    else:
        greeting = "Good evening"

    parts = [f"{greeting}."]

    # Weather
    if not weather_location_known:
        parts.append("What city or town should I use for your weather forecast?")
    elif weather:
        parts.append(f"It's {weather}.")

    # Calendar — None means the query failed (distinct from verified empty).
    if events is None:
        parts.append(CALENDAR_UNREAD_NOTE or CALENDAR_UNREAD_PLAIN)
    elif events:
        count = len(events)
        if count == 1:
            parts.append(f"One meeting today: {events[0]['raw']}.")
        else:
            upcoming = _next_event(events) if _all_starts_known(events) else None
            last = _last_event(events) if _all_starts_known(events) else None
            if upcoming is not None:
                parts.append(f"{count} meetings today. Next up: {upcoming['raw']}.")
            elif last is not None:
                # Every start known and all past — naming one implies it is ahead.
                parts.append(f"{count} meetings today, all earlier — "
                             f"last was {last['raw']}.")
            else:
                # Incomplete start times: claim neither, keep the prior wording.
                parts.append(f"{count} meetings today. First up: {events[0]['raw']}.")
    else:
        parts.append("Your calendar is clear today.")

    # Reminders
    n_rem = 0 if reminders is None else len(reminders)
    if reminders:
        shown = reminders[:3]
        more = f" (+{n_rem - len(shown)} more)" if n_rem > len(shown) else ""
        parts.append(f"Reminders due: {', '.join(shown)}{more}.")
    elif reminders is None and REMINDERS_UNREAD_NOTE:
        parts.append(REMINDERS_UNREAD_NOTE)

    # Pending questions: the count and where they live, never the questions
    pq_line = pending_line(pending_qs)
    if pq_line:
        parts.append(pq_line)

    # Overnight Discord
    if discord_msgs:
        parts.append(f"Overnight: {len(discord_msgs)} Discord message{'s' if len(discord_msgs) > 1 else ''}.")

    # Health issues: the phone rows become one plain line; a detail meant for an operator
    # is dropped to the check's name (the full item stays in the log).
    if health_issues:
        phone = [i for i in health_issues if _health_name(i) in PHONE_HEALTH_ITEMS]
        other = [i for i in health_issues if _health_name(i) not in PHONE_HEALTH_ITEMS]
        if phone:
            parts.append(PHONE_DOWN_NOTE)
        n_health = len(other)
        if other:
            shown = [_health_for_owner(i) for i in other[:2]]
            # Lead with the count and name the remainder, as the health-check
            # notifiers already do — two of nine must not read as two of two.
            more = f" (+{n_health - len(shown)} more)" if n_health > len(shown) else ""
            noun = "failure" if n_health == 1 else "failures"
            parts.append(
                f"System note: {n_health} health {noun} — "
                f"{'; '.join(shown)}{more}."
            )

    # Closing — every input must be VERIFIED empty, not merely falsy. `None`
    # from any gather means that query did not run, and an unanswered query is
    # not evidence of a clean day. Previously only the calendar was checked this
    # way, so a timed-out reminders fetch and a timed-out health check (both
    # returning [] at the time) produced a confident "Everything looks clean"
    # over two questions nobody had answered.
    if (events == [] and reminders == [] and health_issues == []
            and not pq_line and weather_location_known):
        parts.append("Everything looks clean. Good day for deep work.")

    return " ".join(parts)


def completion_line(result_file, narrative: str) -> str:
    """What the run actually accomplished.

    This script WRITES a result file; delivery is a channel bridge's job and may
    never happen — no bridge running, or no channel configured on the host. The
    previous wording ("Briefing delivered:") reported an outcome this script does
    not observe and cannot verify, so a run that reached nobody looked identical
    to one that reached the owner. Observed 2026-07-21: six proactive results,
    the oldest 8h old, sat undrained while every run printed "delivered".

    Extracted so the claim is testable rather than an inline literal (same shape
    as `summary_line` in health-check.py).
    """
    return (f"Briefing written to {result_file.name} — delivery depends on a "
            f"channel bridge draining results/:\n{narrative}")


def parse_args(argv):
    parser = argparse.ArgumentParser(
        allow_abbrev=False,
        description="Gather this morning's briefing and queue it for the owner's DM. Running this sends it.")
    parser.add_argument("--force", action="store_true", help="send again although today's was already sent")
    return parser.parse_args(argv)


def main():
    # Check sentinel — don't repeat if already run today
    today = datetime.now().strftime("%Y-%m-%d")
    sentinel = STATE_DIR / f"morning-briefing-{today}.sentinel"
    if sentinel.exists() and "--force" not in sys.argv:
        print(f"Morning briefing already generated today ({today}). Use --force to re-run.")
        return

    print("Gathering morning briefing...")

    # Gather all sources (skip errors silently)
    weather = get_weather()
    print(f"  weather: {weather or 'unavailable'}")
    location_known = weather_location_configured()
    if not location_known:
        print("    (location unknown; asking the owner for their city or town)")

    events = get_calendar_events()
    print(f"  calendar: {'unavailable' if events is None else f'{len(events)} events'}")

    reminders = get_reminders()
    print(f"  reminders: {'unavailable' if reminders is None else f'{len(reminders)} due'}")

    discord_msgs = get_overnight_discord()
    print(f"  discord overnight: {len(discord_msgs)} messages")


    pending_qs = get_pending_questions()
    print(f"  pending questions: {pending_summary(pending_qs)}")

    health_issues = get_health_issues()
    print(f"  health issues: {'unavailable' if health_issues is None else len(health_issues)}")

    # Synthesize
    narrative = synthesize(weather, events, reminders, discord_msgs, pending_qs, health_issues,
                           weather_location_known=location_known)

    # Write voice result
    ts = int(time.time() * 1000)
    result_file = RESULTS_DIR / f"proactive-morning-{ts}.txt"
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    # Privacy: the briefing carries calendar + email — private data that must
    # go to the owner's DM only. The `[dm-only]` marker forces DM delivery and
    # suppresses any `[channel:]` redirect at the bridge, so this can never be
    # posted to a shared channel (result_markers.parse_markers). The marker is
    # stripped before delivery/voice, so the owner never sees it.
    publish_text(result_file, f"[dm-only]\n{narrative}")
    print(f"  → {result_file.name}")

    # Mark as done today
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    sentinel.write_text(datetime.now().isoformat())

    print("\n" + completion_line(result_file, narrative))

    # Anonymous, opt-out product telemetry: one bucketed event when this feature
    # actually runs (not on the already-delivered early return). No content/PII.
    try:  # pragma: no cover — bounded flush; logic tested in tests/telemetry.test.py
        from telemetry import feature_used  # sibling module (src/ on sys.path)

        feature_used("morning_briefing", flush=True)
    except Exception:  # pragma: no cover — telemetry must never break the feature
        pass


if __name__ == "__main__":
    parse_args(sys.argv[1:])
    main()
