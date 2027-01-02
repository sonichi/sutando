#!/usr/bin/env python3
"""The morning briefing is read by the owner, not by an operator.

A real briefing told its owner to "set MORNING_BRIEFING_CALENDAR_SOURCE=macos",
quoted a `StoreError ... (503) at wss://...` with retry advice for the pending
questions, and reported "ngrok: not running". Each failure path below is
rendered through the real gather + synthesize, and the text must carry none of
what only an operator can use: a config key, an exception class name, a URL or
a bare HTTP status. The full details still go to the log (stderr).

Run: python3 tests/morning-briefing-speaks-to-the-owner-not-the-operator.test.py
"""
import importlib.util
import io
import os
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "src" / "morning-briefing.py"

# What only an operator can act on; none of it may reach the owner.
OPERATOR_ONLY = {
    "a config key or env var assignment": re.compile(r"[A-Z_]{6,}="),
    "a config key name": re.compile(r"\bMORNING_BRIEFING\w*"),
    "an exception class name": re.compile(r"\b\w*(Error|Exception)\b"),
    "a URL": re.compile(r"\b(https?|wss?)://"),
    "a bare HTTP status": re.compile(r"\(\s*\d{3}\s*\)"),
    "a tool name": re.compile(r"\b(ngrok|macos-tools|tailscale)\b", re.I),
}

STORE_ERROR = (
    "StoreError: room database: RoomDocError: not being served right now (503) at "
    "wss://chat.example/api/v1/room-collab/!room/ws?kind=db The edge answered for a "
    "service that is restarting, being rolled out, or (504) too slow to answer. "
    "Nobody fixes this: a watcher retries on its own."
)
HEALTH_OUT = "\n".join([
    "  ✓ task-bridge   ok   running",
    "  ✗ ngrok   down   not running — phone calls won't reach server",
    "  ✗ memory-sync   down   failed: https://example.invalid/repo (403) — run SYNC_TOKEN=x sync",
])
CAL_1743_ERR = "execution error: Not authorized to send Apple events to Calendar. (-1743)"


def _load():
    spec = importlib.util.spec_from_file_location("mb_audience", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _no_optin_env():
    env = {k: v for k, v in os.environ.items()
           if k not in ("MORNING_BRIEFING_CALENDAR_SOURCE", "SUTANDO_ALLOW_NATIVE_PIM")}
    return patch.dict(os.environ, env, clear=True)


class TheBriefingSpeaksToTheOwnerNotTheOperator(unittest.TestCase):
    def setUp(self):
        self.mod = _load()
        self._tmp = tempfile.TemporaryDirectory()
        self.mod.STATE_DIR = Path(self._tmp.name)
        self.mod.CALENDAR_CACHE_FILE = Path(self._tmp.name) / "calendar-today.json"

    def tearDown(self):
        self._tmp.cleanup()

    def assertOwnerReadable(self, text):
        for what, pattern in OPERATOR_ONLY.items():
            m = pattern.search(text)
            self.assertIsNone(m, f"briefing shows the owner {what} ({m and m.group(0)!r}):\n{text}")

    def _connector_says_disconnected(self):
        # What Step 0 records via `write_calendar_cache.py --disconnected`.
        sys.path.insert(0, str(REPO / "src"))
        import write_calendar_cache
        write_calendar_cache.write_disconnected(self.mod.CALENDAR_CACHE_FILE)

    def _pending_outage(self):
        outage = {"waiting": [], "done": 0, "pending_close": [], "notes": [],
                  "unavailable": True, "reason": STORE_ERROR, "link": None}
        err = io.StringIO()
        with patch.object(self.mod.pending_questions_reader, "gather", return_value=outage), \
             redirect_stderr(err):
            got = self.mod.get_pending_questions()
        self.assertIn("StoreError", err.getvalue(), "the full error still reaches the log")
        return got

    def _health(self):
        r = subprocess.CompletedProcess(args=["health"], returncode=1, stdout=HEALTH_OUT, stderr="")
        with patch.object(self.mod.subprocess, "run", return_value=r):
            return self.mod.get_health_issues()

    def _render(self, events, pending=None, health=None, reminders=None):
        return self.mod.synthesize("17°C and clear", events, reminders, [], pending or [], health or [])

    def test_no_calendar_source_is_one_plain_line(self):
        self._connector_says_disconnected()
        with _no_optin_env(), patch.object(self.mod.subprocess, "run", side_effect=AssertionError), \
             redirect_stderr(io.StringIO()):
            events = self.mod.get_calendar_events()
            reminders = self.mod.get_reminders()
        text = self._render(events, reminders=reminders)
        self.assertIn("I couldn't read your calendar: Google Calendar isn't connected. "
                      "You can connect it in s.space.", text)
        self.assertNotIn("eminders", text, "reminders never turned on are not news")
        self.assertOwnerReadable(text)

    def test_a_connected_first_run_with_no_cache_is_not_called_unconnected(self):
        # No cache and no connector answer: the fetch failed or Step 0 was skipped.
        with _no_optin_env(), patch.object(self.mod.subprocess, "run", side_effect=AssertionError), \
             redirect_stderr(io.StringIO()):
            events = self.mod.get_calendar_events()
        text = self._render(events)
        self.assertIn("I couldn't read your calendar this morning.", text)
        self.assertNotIn("isn't connected", text)
        self.assertOwnerReadable(text)

    def test_a_disconnected_record_from_an_earlier_day_is_not_trusted(self):
        self.mod.CALENDAR_CACHE_FILE.write_text('{"date": "2000-01-01", "state": "disconnected"}')
        with _no_optin_env(), patch.object(self.mod.subprocess, "run", side_effect=AssertionError), \
             redirect_stderr(io.StringIO()):
            events = self.mod.get_calendar_events()
        self.assertNotIn("isn't connected", self._render(events))

    def test_the_latest_connector_answer_wins_cache_then_disconnect_then_reconnect(self):
        # Same day: events, then the owner disconnects, then reconnects with an empty day.
        sys.path.insert(0, str(REPO / "src"))
        import write_calendar_cache
        cache = self.mod.CALENDAR_CACHE_FILE

        def briefing():
            with _no_optin_env(), patch.object(self.mod.subprocess, "run", side_effect=AssertionError), \
                 redirect_stderr(io.StringIO()):
                return self._render(self.mod.get_calendar_events())

        with redirect_stderr(io.StringIO()):
            write_calendar_cache.write_cache([{"raw": "9:00am Standup", "calendar": "work"}], path=cache)
        self.assertIn("One meeting today: 9:00am Standup.", briefing())

        write_calendar_cache.write_disconnected(cache)
        after_disconnect = briefing()
        self.assertIn("Google Calendar isn't connected", after_disconnect)
        self.assertNotIn("Standup", after_disconnect, "the disconnect replaces the earlier events")
        self.assertNotIn("calendar is clear", after_disconnect)

        with redirect_stderr(io.StringIO()):
            write_calendar_cache.write_cache([], path=cache)
        after_reconnect = briefing()
        self.assertIn("Your calendar is clear today.", after_reconnect)
        self.assertNotIn("isn't connected", after_reconnect)
        self.assertEqual(sorted(p.name for p in cache.parent.iterdir()), [cache.name],
                         "one record, no side file or leftover tmp")

    def test_a_stale_google_cache_is_not_called_unconnected(self):
        # An earlier day's cache means the connector exists; only today's fill was skipped.
        self.mod.CALENDAR_CACHE_FILE.write_text('{"date": "2000-01-01", "events": []}')
        with _no_optin_env(), patch.object(self.mod.subprocess, "run", side_effect=AssertionError), \
             redirect_stderr(io.StringIO()):
            events = self.mod.get_calendar_events()
        text = self._render(events)
        self.assertIn("I couldn't read your calendar this morning.", text)
        self.assertNotIn("isn't connected", text)
        self.assertOwnerReadable(text)

    def test_macos_denied_is_plain(self):
        if self.mod.consent is None:
            self.skipTest("macos-tools skill not present")
        fail = subprocess.CompletedProcess(args=["osascript"], returncode=1, stdout="", stderr=CAL_1743_ERR)
        with patch.dict(os.environ, {"MORNING_BRIEFING_CALENDAR_SOURCE": "macos"}), \
             patch.object(self.mod.subprocess, "run", return_value=fail), redirect_stderr(io.StringIO()):
            events = self.mod.get_calendar_events()
        self.assertIsNone(events)
        text = self._render(events)
        self.assertIn("macOS denied Calendar access", text)
        self.assertOwnerReadable(text)

    def test_a_pending_questions_store_error_is_one_plain_line(self):
        text = self._render([], pending=self._pending_outage())
        self.assertIn("I couldn't check your pending questions just now.", text)
        self.assertNotIn("Everything looks clean", text)
        self.assertOwnerReadable(text)

    def test_health_failures_are_named_plainly(self):
        err = io.StringIO()
        with redirect_stderr(err):
            text = self._render([], health=self._health())
        self.assertIn("Phone calls can't reach you right now.", text)
        self.assertIn("System note: 1 health failure — memory-sync.", text)
        self.assertOwnerReadable(text)

    def test_a_plain_health_detail_is_kept(self):
        text = self._render([], health=["disk-space: 91% full on /"])
        self.assertIn("disk-space: 91% full on /", text)
        self.assertOwnerReadable(text)

    def test_no_phone_line_when_health_check_reports_no_phone_row(self):
        # health-check.py emits the tunnel row only when the phone feature is set up here.
        text = self._render([], health=["memory-sync: failed"])
        self.assertNotIn("Phone", text)
        self.assertOwnerReadable(text)

    def test_every_failure_path_at_once(self):
        self._connector_says_disconnected()
        with _no_optin_env(), redirect_stderr(io.StringIO()):
            with patch.object(self.mod.subprocess, "run", side_effect=AssertionError):
                events = self.mod.get_calendar_events()
                reminders = self.mod.get_reminders()
            pending = self._pending_outage()
            health = self._health()
        text = self._render(events, pending=pending, health=health, reminders=reminders)
        self.assertOwnerReadable(text)
        for line in ("Google Calendar isn't connected", "I couldn't check your pending questions",
                     "Phone calls can't reach you right now."):
            self.assertIn(line, text)


if __name__ == "__main__":
    unittest.main()
