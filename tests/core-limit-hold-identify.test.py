#!/usr/bin/env python3
"""A usage-limit hold knows which limit it is and when it resets, and waits for that reset.

Pinned here:
  * a record written by the status line recorder (no credential proxy: the desktop's default)
    carries no per-window status, so the window that is fully used names the limit and its reset;
  * the hold record says which window ran out (`window`), whether every model is covered
    (`all_models`) and the provider's reset (`reset_at`), and `reason` says the same in words;
  * a usage limit whose reset is known is held until that reset, however far: one launch at the
    reset, none before it;
  * the newest evidence decides the hold and takes the reset it does not state from the other
    record of the same refusal, only one still ahead, of the same window and covering this model;
    a limit that has lifted lends nothing, nor does a model's own limit to one on every model,
    and a record that lifts at another time lends no scope;
    while an account-wide window is used up it names the limit, with its own reset, and a window
    whose reset has passed names nothing;
  * a limit that covers every model offers another account, never another model or the
    model card;
  * a usage limit whose reset cannot be read is tried again every 5 minutes, one launch per try and
    none in between, with one DM and a card kept up (renewed every 30 minutes) for the whole pause;
    a model or account switch, or a limit that needs other help, starts a new pause and DM, also
    when it extends a hold; the card is renewed by whichever gate call has a presenter; a rate limit
    keeps its growing backoff.

Run: python3 tests/core-limit-hold-identify.test.py
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

import core_limit_hold as clh  # noqa: E402
import quota_record  # noqa: E402

NOW = 1_800_000_000.0
ACCOUNT = "3f9a2b0c1d2e4f56"
MODEL = "claude-opus-5-5"
P = "anthropic-ratelimit-unified-"


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def status_line_record(five_hour: tuple, seven_day: tuple, detail: str = "") -> dict:
    """The quota record as the production writers leave it for a core that calls Anthropic
    directly: one status line reading, then the StopFailure hook's rate_limit. Each window is
    (used percent, resets_at)."""
    status = {"model": {"id": MODEL},
              "rate_limits": {"five_hour": {"used_percentage": five_hour[0], "resets_at": five_hour[1]},
                              "seven_day": {"used_percentage": seven_day[0], "resets_at": seven_day[1]}}}
    rec = quota_record.route({}, ACCOUNT, True,
                             lambda e: quota_record.record_from_statusline(e, status, NOW - 60))
    return quota_record.route(rec, ACCOUNT, True,
                              lambda e: quota_record.record_with_rate_limit(e, NOW - 30, detail))


def proxy_record(lane: str, reset_in: float) -> dict:
    """The credential proxy's record after a refusal: the provider's own status for `lane`."""
    return {
        "available": False, "last_checked": iso(NOW - 30),
        "headers": {f"{P}status": "rejected", f"{P}{lane}-status": "rejected",
                    f"{P}{lane}-utilization": "1.0", f"{P}{lane}-reset": str(int(NOW + reset_in))},
        "recent_rejections": [{"ts": iso(NOW - 30), "status": 429, "path": "/v1/messages", "model": MODEL,
                               "snippet": '{"type":"error","error":{"type":"rate_limit_error"}}'}],
    }


class Workspace(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.ws = Path(self.td.name)
        (self.ws / "state").mkdir()

    def tearDown(self):
        self.td.cleanup()

    def hold(self) -> dict:
        return json.loads((self.ws / "state" / clh.HOLD_FILE).read_text())

    def decide(self, at: float, quota: dict, **kw):
        kw.setdefault("launch_model", MODEL)
        return clh.decide(self.ws, at, quota=quota, **kw)


class StatusLineRecord(Workspace):
    """The 2026-12-07 walk: a fresh install at the account's weekly limit, no credential proxy."""

    def test_the_weekly_window_that_is_used_up_gives_the_reset(self):
        weekly = NOW + 65 * 3600
        rec = status_line_record((12.0, NOW + 3 * 3600), (100.0, weekly))
        self.assertEqual(rec["source"], "statusline")
        self.assertNotIn(f"{P}7d-status", rec["headers"], "the status line recorder writes no window status")
        self.assertFalse(self.decide(NOW, rec, launch_account=ACCOUNT).launch)
        hold = self.hold()
        self.assertEqual(hold["reset_at"], weekly, "the hold fell back to its backoff: the reset was in the record")
        self.assertEqual(hold["until"], weekly + clh.RESET_GRACE_S)
        self.assertEqual((hold["window"], hold["all_models"]), (clh.SEVEN_DAY, True))
        self.assertEqual(hold["account"], ACCOUNT)
        self.assertIn("core paused: weekly usage limit on all models, resets ", hold["reason"])

    def test_the_five_hour_window_is_named(self):
        soon = NOW + 2 * 3600
        rec = status_line_record((100.0, soon), (40.0, NOW + 4 * 86400))
        self.decide(NOW, rec, launch_account=ACCOUNT)
        hold = self.hold()
        self.assertEqual((hold["window"], hold["all_models"], hold["reset_at"]), (clh.FIVE_HOUR, True, soon))
        self.assertIn("core paused: 5-hour usage limit on all models, resets ", hold["reason"])

    def test_a_window_that_has_renewed_since_the_reading_names_nothing(self):
        # The weekly reading was at 100%, but its reset has passed: it says nothing about now.
        rec = status_line_record((12.0, NOW + 3 * 3600), (100.0, NOW - 60), "You've reached your Fable limit.")
        self.assertEqual(clh._record_limit(rec["headers"], NOW)[1:], (None, None))
        self.decide(NOW, rec, launch_account=ACCOUNT)
        self.assertIsNot(self.hold().get("all_models"), True)
        notice = next((self.ws / "results").glob("proactive-*.txt")).read_text()
        self.assertIn('"switch to sonnet"', notice)
        self.assertNotIn('send "switch account" here', notice)

    def test_a_window_below_its_limit_is_never_guessed(self):
        # A refusal with both windows under 100% is some other cap: no reset is taken from them.
        rec = status_line_record((60.0, NOW + 3600), (80.0, NOW + 4 * 86400))
        self.decide(NOW, rec, launch_account=ACCOUNT)
        hold = self.hold()
        self.assertIsNone(hold["reset_at"])
        self.assertEqual((hold["window"], hold["all_models"]), (None, None))
        self.assertEqual(hold["until"], NOW + clh.BACKOFF_BASE_S)
        self.assertIn("core paused: usage limit on claude-opus-5-5, retrying ", hold["reason"])


class ProxyRecord(Workspace):
    def test_an_account_wide_window_covers_every_model(self):
        self.decide(NOW, proxy_record("7d", 3 * 86400))
        hold = self.hold()
        self.assertEqual((hold["window"], hold["all_models"]), (clh.SEVEN_DAY, True))
        self.assertIn("weekly usage limit on all models", hold["reason"])

    def test_a_model_lane_is_that_models_own(self):
        self.decide(NOW, proxy_record("7d_oi", 3 * 86400))
        hold = self.hold()
        self.assertEqual((hold["window"], hold["all_models"]), (clh.SEVEN_DAY, False))
        self.assertIn("weekly usage limit on claude-opus-5-5", hold["reason"])

    def test_two_spent_windows_name_the_one_that_holds_every_model_first(self):
        def spent(**lanes) -> dict:
            headers = {f"{P}status": "rejected"}
            for lane, reset_in in lanes.items():
                headers.update({f"{P}{lane}-status": "rejected", f"{P}{lane}-utilization": "1.0"})
                if reset_in is not None:
                    headers[f"{P}{lane}-reset"] = str(int(NOW + reset_in))
            return headers
        # For the next hour no model helps; after it, the model's own week is the next hold's.
        self.assertEqual(clh._record_limit(spent(**{"5h": 3600, "7d_oi": 3 * 86400}), NOW),
                         (NOW + 3600, clh.FIVE_HOUR, True))
        self.assertEqual(clh._record_limit(spent(**{"7d_oi": 3 * 86400}), NOW + 3700),
                         (NOW + 3 * 86400, clh.SEVEN_DAY, False))
        self.assertEqual(clh._record_limit(spent(**{"5h": 3 * 3600, "7d_oi": 3600}), NOW),
                         (NOW + 3 * 3600, clh.FIVE_HOUR, True))
        self.assertEqual(clh._record_limit(spent(**{"5h": 3600, "7d": 3 * 86400}), NOW),
                         (NOW + 3 * 86400, clh.SEVEN_DAY, True))
        # With no reset of its own, the window on every model does not take the model's week.
        self.assertEqual(clh._record_limit(spent(**{"5h": None, "7d_oi": 3 * 86400}), NOW),
                         (None, clh.FIVE_HOUR, True))
        both = spent(**{"5h": None})
        both[f"{P}reset"] = str(int(NOW + 3600))
        self.assertEqual(clh._record_limit(both, NOW), (NOW + 3600, clh.FIVE_HOUR, True))

    def test_a_rate_limit_names_no_window(self):
        rec = proxy_record("7d", 3600)
        rec["headers"] = {}
        self.decide(NOW, rec)
        hold = self.hold()
        self.assertEqual(hold["kind"], "rate-limit")
        self.assertNotIn("window", hold)
        self.assertIn("core paused: rate limit on claude-opus-5-5", hold["reason"])


class BannerWords(unittest.TestCase):
    def test_window_and_scope(self):
        for text, window, all_models in (
                ("5-hour limit reached ∙ resets 3pm", clh.FIVE_HOUR, True),
                ("You've hit your session limit · resets 3pm", clh.FIVE_HOUR, True),
                ("You've hit your weekly limit · resets Dec 10, 4am", clh.SEVEN_DAY, True),
                ("Opus weekly limit reached ∙ resets Oct 20, 9am", clh.SEVEN_DAY, False),
                ("Sonnet 5 weekly limit reached ∙ resets Oct 20, 9am", clh.SEVEN_DAY, False),
                ("You've reached your Fable limit.", None, False),
                # "reached your <word> limit" is one model's cap only when the word is a model.
                ("You've reached your weekly limit", clh.SEVEN_DAY, True),
                ("You've reached your session limit", clh.FIVE_HOUR, True),
                ("You've hit your limit · resets 11am", None, None)):
            lim = clh.classify_text(text, NOW)
            self.assertIsNotNone(lim, text)
            self.assertEqual((lim.window, lim.all_models), (window, all_models), text)

    def test_a_rate_limit_has_neither(self):
        lim = clh.classify_text("API Error: 429 rate limited", NOW)
        self.assertEqual((lim.kind, lim.window, lim.all_models), ("rate-limit", None, None))


class WaitsForTheReset(Workspace):
    def test_one_launch_at_the_reset_and_none_before(self):
        reset = NOW + 65 * 3600
        rec = proxy_record("7d", 65 * 3600)
        self.assertFalse(self.decide(NOW, rec).launch)
        early = [at for at in range(int(NOW) + 1800, int(reset), 1800) if self.decide(float(at), rec).launch]
        self.assertEqual(early, [], "the core was launched before its weekly limit reset")
        self.assertTrue(self.decide(reset + clh.RESET_GRACE_S + 1, rec).launch)

    def test_another_account_still_resumes_at_once(self):
        rec = proxy_record("7d", 65 * 3600)
        self.assertFalse(self.decide(NOW, rec, launch_account="A").launch)
        self.assertTrue(self.decide(NOW + 60, rec, launch_account="B").launch)

    def test_the_newest_evidence_takes_the_reset_it_lacks(self):
        # The limit screen is newer than the provider's 429 and states no time.
        screen = clh.Limit("usage-limit", NOW - 5, None, MODEL, clh.PANE_SOURCE)
        self.decide(NOW, proxy_record("7d", 65 * 3600), evidence=(screen,))
        hold = self.hold()
        self.assertEqual(hold["source"], clh.PANE_SOURCE)
        self.assertEqual(hold["reset_at"], NOW + 65 * 3600)
        self.assertEqual((hold["window"], hold["all_models"]), (clh.SEVEN_DAY, True))

    def test_a_rate_limit_does_not_lend_its_reset_to_a_usage_limit(self):
        screen = clh.Limit("usage-limit", NOW - 5, None, MODEL, clh.PANE_SOURCE)
        throttle = clh.Limit("rate-limit", NOW - 20, NOW + 900, MODEL, "cli-transcript")
        self.assertIsNone(clh._filled(screen, [screen, throttle]).reset_at)

    def test_a_reset_already_past_or_of_another_window_is_not_lent(self):
        weekly = clh.classify_text("You've hit your weekly limit", NOW - 5, MODEL, clh.PANE_SOURCE)
        self.assertEqual(weekly.window, clh.SEVEN_DAY)
        session = clh.Limit("usage-limit", NOW - 40, NOW + 3600, MODEL, "provider-record", clh.FIVE_HOUR, True)
        past = clh.Limit("usage-limit", NOW - 900, NOW - 60, MODEL, "cli-transcript", clh.SEVEN_DAY, True)
        self.assertIsNone(clh._filled(weekly, [weekly, session], NOW).reset_at)
        self.assertIsNone(clh._filled(weekly, [weekly, past], NOW).reset_at)
        week = clh.Limit("usage-limit", NOW - 40, NOW + 86400, MODEL, "provider-record", clh.SEVEN_DAY, True)
        self.assertEqual(clh._filled(weekly, [weekly, week], NOW).reset_at, NOW + 86400)

    def test_a_limit_that_lifts_at_another_time_lends_no_scope(self):
        banner = clh.Limit("usage-limit", NOW - 5, NOW + 72 * 3600, MODEL, clh.PANE_SOURCE)
        wide = clh.Limit("usage-limit", NOW - 30, NOW + 3600, MODEL, "provider-record", clh.FIVE_HOUR, True)
        got = clh._filled(banner, [banner, wide], NOW)
        self.assertEqual((got.reset_at, got.window, got.all_models), (NOW + 72 * 3600, None, None))
        # A banner's reset is to the hour; the record it rounds is the same limit.
        rounded = clh.Limit("usage-limit", NOW - 5, NOW + 3600, MODEL, clh.PANE_SOURCE)
        exact = clh.Limit("usage-limit", NOW - 30, NOW + 2100, MODEL, "provider-record", clh.FIVE_HOUR, True)
        got = clh._filled(rounded, [rounded, exact], NOW)
        self.assertEqual((got.reset_at, got.window, got.all_models), (NOW + 3600, clh.FIVE_HOUR, True))

    def test_a_lifted_limit_lends_no_scope_either(self):
        bare = clh.Limit("usage-limit", NOW - 5, None, MODEL, clh.PANE_SOURCE)
        lifted = clh.Limit("usage-limit", NOW - 900, NOW - 60, MODEL, "cli-transcript", clh.SEVEN_DAY, True)
        got = clh._filled(bare, [bare, lifted], NOW)
        self.assertEqual((got.reset_at, got.window, got.all_models), (None, None, None))

    def test_a_models_own_reset_is_not_lent_to_a_limit_on_every_model(self):
        wide = clh.Limit("usage-limit", NOW - 5, None, MODEL, clh.PANE_SOURCE, clh.SEVEN_DAY, True)
        lane = clh.Limit("usage-limit", NOW - 30, NOW + 3 * 86400, MODEL, "provider-record", clh.SEVEN_DAY, False)
        self.assertIsNone(clh._filled(wide, [wide, lane], NOW).reset_at)

    def test_another_models_own_limit_lends_no_reset(self):
        fable = clh.classify_text("You've reached your Fable limit.", NOW - 5, None, clh.PANE_SOURCE)
        opus_week = clh.Limit("usage-limit", NOW - 30, NOW + 5 * 86400, MODEL, "provider-record",
                              clh.SEVEN_DAY, False)
        self.assertIsNone(clh._filled(fable, [fable, opus_week], NOW).reset_at)
        # A launch model the gate cannot tell lets both through: the Fable pause is not held 5 days.
        d = self.decide(NOW, proxy_record("7d_oi", 5 * 86400), launch_model=None, evidence=(fable,))
        self.assertEqual(d.hold["until"], NOW + clh.BACKOFF_BASE_S)

    def test_a_models_own_cap_keeps_its_scope(self):
        # The banner names one model; the record's account-wide window lends its reset, not its scope.
        cap = clh.classify_text("You've reached your Fable limit.", NOW - 5, MODEL, clh.PANE_SOURCE)
        wide = clh.Limit("usage-limit", NOW - 30, NOW + 3600, MODEL, "provider-record", clh.SEVEN_DAY, True)
        got = clh._filled(cap, [cap, wide])
        self.assertEqual((got.reset_at, got.window, got.all_models), (NOW + 3600, None, False))


class UnreadableReset(Workspace):
    """A weekly limit whose reset cannot be read: the core was refused before any status line
    reading, so the record holds only the refusal, and the refusal states no time. Every relaunch
    is refused again RUN_S seconds after it starts."""

    RUN_S = 30
    PROBE_S = 15
    BANNER = "You've hit your weekly limit"

    def refused(self, prev: dict, at: float) -> dict:
        return quota_record.route(prev, ACCOUNT, True,
                                  lambda e: quota_record.record_with_rate_limit(e, at, self.banner))

    def setUp(self):
        super().setUp()
        self.banner = self.BANNER

    def run_gate(self, hours: float, lifts_at: float = float("inf"), monitor: bool = False, **kw) -> tuple:
        """Ask the gate every PROBE_S seconds, as the supervisor does, for `hours`; a launched core
        runs until it is refused, and from `lifts_at` on it is not, so the run ends. With `monitor`
        the monitor, which has no card presenter, records each refusal first. Returns the launch
        times and how long each new hold waits."""
        rec = self.refused({}, NOW - self.RUN_S)
        launches, waits = [], []
        at, end, refused_at = NOW, NOW + hours * 3600, None
        while at < end:
            if refused_at is not None:
                at = max(at, refused_at)
                rec, refused_at = self.refused(rec, refused_at), None
                if monitor:
                    self.decide(at, rec, launch_account=ACCOUNT)
            self.clock = at
            d = self.decide(at, rec, launch_account=ACCOUNT, **kw)
            if d.launch:
                launches.append(at)
                if at >= lifts_at:
                    break
                refused_at = at + self.RUN_S
            elif d.hold.get("set_at") == at:
                waits.append(d.hold["until"] - at)
            at += self.PROBE_S
        return launches, waits

    def test_one_retry_every_five_minutes_and_no_tight_loop(self):
        launches, waits = self.run_gate(hours=3)
        self.assertIsNone(self.hold()["reset_at"])
        self.assertEqual(set(waits), {clh.BACKOFF_BASE_S},
                         f"the retries did not come every 5 minutes: holds of {waits} s")
        gaps = {b - a for a, b in zip(launches, launches[1:])}
        self.assertEqual(gaps, {clh.BACKOFF_BASE_S + self.RUN_S}, "one launch per hold, at its end")
        self.assertEqual(len(launches), 32, "3 hours of 5-minute holds and 30-second runs")

    def test_the_core_is_back_within_five_minutes_of_the_lift(self):
        lifts_at = NOW + 2 * 3600 + 7
        launches, _waits = self.run_gate(hours=4, lifts_at=lifts_at)
        self.assertGreaterEqual(launches[-1], lifts_at)
        self.assertLessEqual(launches[-1] - lifts_at, clh.BACKOFF_BASE_S + self.RUN_S,
                             "the core stayed paused long after its limit lifted")

    def tell(self, banner: str) -> tuple:
        """An hour of tries under `banner`, with the desktop's card presenter: (notices, cards)."""
        self.banner = banner
        entry = self.ws / "local-card.py"
        entry.write_text("")
        with mock.patch("subprocess.Popen") as popen:
            launches, _waits = self.run_gate(hours=1, card_entry=str(entry))
        self.assertGreater(len(launches), 5)
        notices = sorted((self.ws / "results").glob("proactive-*.txt"))
        return [p.read_text() for p in notices], [call.args[0] for call in popen.call_args_list]

    def test_the_owner_is_told_once_not_at_every_retry(self):
        # Each card presented also posts into the owner's DM, so a card per try is a DM per try.
        notices, cards = self.tell("")
        self.assertEqual(len(notices), 1, "one DM per try")
        self.assertIn("then every 5 minutes until the limit lifts", notices[0])
        self.assertIn('"switch to sonnet"', notices[0])
        self.assertLessEqual(len(cards), 1 + 3600 // clh.CARD_RENEW_S, "the card was presented again at every try")
        self.assertEqual(cards[0][2:4], ["present", "core-model"])

    def cards_up(self, monitor: bool = False) -> None:
        """Over 3 hours of tries a card is up at every minute of the pause, renewed every 30 minutes."""
        self.banner = ""
        entry = self.ws / "local-card.py"
        entry.write_text("")
        shown = []
        with mock.patch("subprocess.Popen", side_effect=lambda argv, **_kw: shown.append(
                (self.clock, int(argv[argv.index("--ttl") + 1])))):
            launches, _waits = self.run_gate(hours=3, monitor=monitor, card_entry=str(entry))
        self.assertGreater(len(launches), 30)
        bare = [t - NOW for t in range(int(shown[0][0]), int(launches[-1]), 60)
                if not any(at <= t < at + ttl for at, ttl in shown)]
        self.assertEqual(bare, [], "the pause went on with no card up")
        self.assertLessEqual(len(shown), 1 + 3 * 3600 // clh.CARD_RENEW_S, "the card was renewed at every try")

    def test_the_card_stays_up_for_the_whole_pause(self):
        self.cards_up()

    def test_the_card_stays_up_when_the_monitor_sees_each_refusal_first(self):
        self.cards_up(monitor=True)

    def card_fails(self, which: int) -> None:
        """The `which`-th card spawn of the pause raises; the next gate call starts it, and a card
        is up at every minute from then on."""
        self.banner = ""
        entry = self.ws / "local-card.py"
        entry.write_text("")
        tries, shown = [], []

        def popen(argv, **_kw):
            tries.append(self.clock)
            if len(tries) == which:
                raise OSError("the card could not start")
            shown.append((self.clock, int(argv[argv.index("--ttl") + 1])))
        with mock.patch("subprocess.Popen", side_effect=popen):
            launches, _waits = self.run_gate(hours=3, card_entry=str(entry))
        self.assertGreater(len(tries), which, "a card that failed to start was never tried again")
        self.assertLessEqual(tries[which] - tries[which - 1], self.PROBE_S)
        bare = [t - NOW for t in range(int(tries[which]), int(launches[-1]), 60)
                if not any(at <= t < at + ttl for at, ttl in shown)]
        self.assertEqual(bare, [], "the pause went on with no card up after the failed start")

    def test_a_card_that_fails_to_start_is_tried_again(self):
        self.card_fails(1)

    def test_a_card_renewal_that_fails_to_start_is_tried_again(self):
        self.card_fails(2)

    def monitor_extends(self, presenter_first: bool) -> list:
        """A live core's limit screen, seen by the monitor (no presenter), extends each hold as it
        ends, before any launch; the launcher keeps asking with its presenter. With `presenter_first`
        False the monitor also recorded the first refusal. Returns the cards shown (time, ttl)."""
        entry = self.ws / "local-card.py"
        entry.write_text("")
        shown = []
        first = clh.Limit("usage-limit", NOW - 5, None, MODEL, clh.PANE_SOURCE)
        with mock.patch("subprocess.Popen", side_effect=lambda argv, **_kw: shown.append(
                (self.clock, int(argv[argv.index("--ttl") + 1])))):
            self.clock = NOW
            self.decide(NOW, {}, evidence=(first,), launch_account=ACCOUNT,
                        card_entry=str(entry) if presenter_first else None)
            for at in range(int(NOW) + self.PROBE_S, int(NOW) + 3 * 3600, self.PROBE_S):
                self.clock = float(at)
                if at >= self.hold()["until"]:
                    screen = clh.Limit("usage-limit", at - 1, None, MODEL, clh.PANE_SOURCE)
                    self.decide(at, {}, evidence=(screen,), launch_account=ACCOUNT)
                self.assertFalse(self.decide(at, {}, launch_account=ACCOUNT, card_entry=str(entry)).launch)
        self.assertEqual(len(list((self.ws / "results").glob("proactive-*.txt"))), 1)
        start = NOW if presenter_first else NOW + self.PROBE_S
        bare = [t - start for t in range(int(start), int(NOW) + 3 * 3600, 60)
                if not any(at <= t < at + ttl for at, ttl in shown)]
        self.assertEqual(bare, [], "the pause went on with no card up")
        self.assertLessEqual(len(shown), 1 + 3 * 3600 // clh.CARD_RENEW_S)
        return shown

    def test_the_card_stays_up_when_the_monitor_extends_the_hold(self):
        self.monitor_extends(presenter_first=True)

    def test_a_pause_the_monitor_recorded_first_gets_its_card_from_the_launcher(self):
        shown = self.monitor_extends(presenter_first=False)
        self.assertEqual(shown[0][0], NOW + self.PROBE_S, "the first gate call with a presenter showed no card")
        self.assertIs(self.hold()["card_presented"], True)

    def test_a_pause_whose_surface_is_another_card_gets_no_model_card(self):
        entry = self.ws / "local-card.py"
        entry.write_text("")
        first = clh.Limit("usage-limit", NOW - 5, None, MODEL, clh.PANE_SOURCE)
        with mock.patch("subprocess.Popen") as popen:
            self.decide(NOW, {}, evidence=(first,), launch_account=ACCOUNT, card_surface=True)
            at = self.hold()["until"]
            screen = clh.Limit("usage-limit", at - 1, None, MODEL, clh.PANE_SOURCE)
            self.decide(at, {}, evidence=(screen,), launch_account=ACCOUNT)
            self.assertFalse(self.decide(at + 1, {}, launch_account=ACCOUNT, card_entry=str(entry)).launch)
        popen.assert_not_called()
        self.assertEqual(self.hold().get("notice_surface"), "card")

    def test_a_hold_extended_by_a_limit_that_needs_other_help_tells_the_owner_again(self):
        # Every model was out; the monitor extends the hold with the model's own limit, before any launch.
        wide = clh.Limit("usage-limit", NOW - 5, None, MODEL, clh.PANE_SOURCE, clh.SEVEN_DAY, True)
        self.assertFalse(self.decide(NOW, {}, evidence=(wide,), launch_account=ACCOUNT).launch)
        at = self.hold()["until"]
        own = clh.Limit("usage-limit", at - 1, None, MODEL, clh.PANE_SOURCE, clh.SEVEN_DAY, False)
        self.assertFalse(self.decide(at, {}, evidence=(own,), launch_account=ACCOUNT).launch)
        notices = [p.read_text() for p in (self.ws / "results").glob("proactive-*.txt")]
        self.assertEqual(len(notices), 2, "the one-model limit went on under the every-model DM")
        self.assertTrue(any('"switch to sonnet"' in n for n in notices), notices)

    def test_a_limit_of_another_scope_on_the_next_try_is_a_new_pause(self):
        # The first refusal named no scope; the next one says every model is covered.
        first = clh.Limit("usage-limit", NOW - 5, None, MODEL, clh.PANE_SOURCE)
        self.assertFalse(self.decide(NOW, {}, evidence=(first,), launch_account=ACCOUNT).launch)
        let_out = NOW + clh.BACKOFF_BASE_S
        self.assertTrue(self.decide(let_out, {}, launch_account=ACCOUNT).launch)
        self.assertEqual(self.hold()["released_by"], "timer")
        wide = clh.Limit("usage-limit", let_out + 30, None, MODEL, clh.PANE_SOURCE, clh.SEVEN_DAY, True)
        self.assertFalse(self.decide(let_out + 35, {}, evidence=(wide,), launch_account=ACCOUNT).launch)
        notices = [p.read_text() for p in (self.ws / "results").glob("proactive-*.txt")]
        self.assertEqual(len(notices), 2, "the every-model limit went out under the one-model DM")
        self.assertTrue(any('send "switch account" here' in n for n in notices), notices)

    def test_a_model_switch_starts_a_new_pause(self):
        sonnet = "claude-sonnet-5"
        opus_cap = clh.Limit("usage-limit", NOW - 5, None, MODEL, clh.PANE_SOURCE)
        self.assertFalse(self.decide(NOW, {}, evidence=(opus_cap,), launch_account=ACCOUNT).launch)
        self.assertTrue(self.decide(NOW + 60, {}, launch_model=sonnet, launch_account=ACCOUNT).launch)
        self.assertEqual(self.hold()["released_by"], "switch")
        sonnet_cap = clh.Limit("usage-limit", NOW + 90, None, sonnet, clh.PANE_SOURCE)
        self.assertFalse(self.decide(NOW + 95, {}, evidence=(sonnet_cap,), launch_model=sonnet,
                                     launch_account=ACCOUNT).launch)
        notices = [p.read_text() for p in (self.ws / "results").glob("proactive-*.txt")]
        self.assertEqual(len(notices), 2, "the new model's pause went out under the old one's DM")
        self.assertTrue(any(sonnet in n for n in notices), notices)

    def notices(self) -> list:
        return [p.read_text() for p in (self.ws / "results").glob("proactive-*.txt")]

    def test_a_reset_in_milliseconds_is_no_reset_and_one_dm(self):
        # The reviewer's probe: six refusals naming a reset in epoch ms, each 30 s after its release.
        at, holds = NOW, []
        for _ in range(6):
            cap = clh.Limit("usage-limit", at - 1, (at + 3600) * 1000, MODEL, "provider-record", clh.SEVEN_DAY, True)
            d = self.decide(at, {}, evidence=(cap,), launch_account=ACCOUNT)
            self.assertFalse(d.launch)
            holds.append((d.hold["until"] - at, d.hold["reset_at"]))
            at = d.hold["until"]
            self.assertTrue(self.decide(at, {}, launch_account=ACCOUNT).launch)
            at += 30
        notices = self.notices()
        self.assertEqual(len(notices), 1, "one DM per try")
        self.assertEqual(holds, [(clh.BACKOFF_BASE_S, None)] * 6, "a reset the gate cannot wait for was kept")
        self.assertIn("then every 5 minutes until the limit lifts", notices[0])
        self.assertNotIn("It resets", notices[0])

    def test_any_reset_it_cannot_wait_for_reads_as_none(self):
        for bad in (NOW - 60, -60.0, float("nan"), float("inf"), NOW + clh.MAX_RESET_WAIT_S + 60, "soon"):
            with self.subTest(reset=bad), tempfile.TemporaryDirectory() as td:
                (Path(td) / "state").mkdir()
                cap = clh.Limit("usage-limit", NOW - 5, bad, MODEL, clh.PANE_SOURCE, clh.SEVEN_DAY, True)
                d = clh.decide(Path(td), NOW, quota={}, evidence=(cap,), launch_model=MODEL,
                               launch_account=ACCOUNT)
                self.assertIsNone(d.hold["reset_at"])
                self.assertEqual(d.hold["until"], NOW + clh.BACKOFF_BASE_S)
                self.assertIn("weekly usage limit on all models, retrying ", d.hold["reason"])

    def test_a_limit_of_another_window_on_the_next_try_is_a_new_pause(self):
        # The reviewer's probe: held on the 5-hour window, the try after it refused by the weekly one.
        session = clh.Limit("usage-limit", NOW - 5, None, MODEL, clh.PANE_SOURCE, clh.FIVE_HOUR, True)
        self.assertFalse(self.decide(NOW, {}, evidence=(session,), launch_account=ACCOUNT).launch)
        let_out = self.hold()["until"]
        self.assertTrue(self.decide(let_out, {}, launch_account=ACCOUNT).launch)
        week = clh.Limit("usage-limit", let_out + 29, None, MODEL, clh.PANE_SOURCE, clh.SEVEN_DAY, True)
        self.assertFalse(self.decide(let_out + 29, {}, evidence=(week,), launch_account=ACCOUNT).launch)
        self.assertEqual(len(self.notices()), 2, "the weekly limit went on under the 5-hour DM")
        self.assertIn("weekly usage limit on all models", self.hold()["notice_line"])

    def test_a_hold_extended_by_a_limit_of_another_window_tells_the_owner_again(self):
        session = clh.Limit("usage-limit", NOW - 5, None, MODEL, clh.PANE_SOURCE, clh.FIVE_HOUR, True)
        self.assertFalse(self.decide(NOW, {}, evidence=(session,), launch_account=ACCOUNT).launch)
        at = self.hold()["until"]
        week = clh.Limit("usage-limit", at - 1, None, MODEL, clh.PANE_SOURCE, clh.SEVEN_DAY, True)
        self.assertFalse(self.decide(at, {}, evidence=(week,), launch_account=ACCOUNT).launch)
        self.assertEqual(len(self.notices()), 2, "the weekly limit extended the hold under the 5-hour DM")
        self.assertIn("weekly usage limit on all models", self.hold()["notice_line"])

    def test_the_pause_keeps_its_window_when_a_try_names_none(self):
        week = clh.classify_text("Opus weekly limit reached", NOW - 5, MODEL, clh.PANE_SOURCE)
        self.assertEqual((week.window, week.all_models), (clh.SEVEN_DAY, False))
        self.assertFalse(self.decide(NOW, {}, evidence=(week,), launch_account=ACCOUNT).launch)
        let_out = self.hold()["until"]
        self.assertTrue(self.decide(let_out, {}, launch_account=ACCOUNT).launch)
        bare = clh.classify_text("You've reached your Opus limit.", let_out + 29, MODEL, clh.PANE_SOURCE)
        self.assertEqual((bare.window, bare.all_models), (None, False))
        self.assertFalse(self.decide(let_out + 29, {}, evidence=(bare,), launch_account=ACCOUNT).launch)
        hold = self.hold()
        self.assertEqual(len(self.notices()), 1)
        self.assertEqual(hold["window"], clh.SEVEN_DAY, "the pause lost its window, so another window would go on under it")
        self.assertIn("weekly usage limit on ", hold["reason"])

    def test_the_pause_keeps_its_scope_when_a_try_names_none(self):
        week = clh.classify_text(self.BANNER, NOW - 5, MODEL, clh.PANE_SOURCE)
        self.assertEqual((week.window, week.all_models), (clh.SEVEN_DAY, True))
        self.assertFalse(self.decide(NOW, {}, evidence=(week,), launch_account=ACCOUNT).launch)
        let_out = self.hold()["until"]
        self.assertTrue(self.decide(let_out, {}, launch_account=ACCOUNT).launch)
        bare = clh.classify_text("Wait for your usage limit to reset", let_out + 29, MODEL, clh.PANE_SOURCE)
        self.assertEqual((bare.window, bare.all_models), (None, None))
        self.assertFalse(self.decide(let_out + 29, {}, evidence=(bare,), launch_account=ACCOUNT).launch)
        hold = self.hold()
        self.assertEqual(len(self.notices()), 1, "a try that names no scope sent a DM offering another model")
        self.assertEqual((hold["window"], hold["all_models"]), (clh.SEVEN_DAY, True))
        self.assertIn("weekly usage limit on all models", hold["reason"])

    def reading(self, prev: dict, at: float, used: float) -> dict:
        """A status line reading at `at`: both windows `used` percent, their resets fixed and ahead."""
        status = {"model": {"id": MODEL},
                  "rate_limits": {"five_hour": {"used_percentage": used, "resets_at": NOW + 3 * 3600},
                                  "seven_day": {"used_percentage": used, "resets_at": NOW + 4 * 86400}}}
        return quota_record.route(prev, ACCOUNT, True,
                                  lambda e: quota_record.record_from_statusline(e, status, at))

    def on_disk(self, rec: dict) -> dict:
        (self.ws / "state" / "quota-state.json").write_text(json.dumps(rec))
        return rec

    def resume(self, used: float, via: str) -> int:
        """Released, then a reading of `used` percent at +10 s seen by the monitor's tick on the running
        core (or a launch), then refused at +99 s: the reviewer's probe. Returns how many DMs went out."""
        rec = self.on_disk(self.refused(self.reading({}, NOW - 60, 40.0), NOW - self.RUN_S))
        self.assertFalse(self.decide(NOW, None, launch_account=ACCOUNT).launch)
        let_out = self.hold()["until"]
        self.assertTrue(self.decide(let_out, None, launch_account=ACCOUNT).launch)
        rec = self.on_disk(self.reading(rec, let_out + 10, used))
        if via == "monitor":
            self.assertIsNone(clh.release_pane_hold(self.ws, let_out + 11))
        else:
            self.assertTrue(self.decide(let_out + 11, None, launch_account=ACCOUNT).launch)
        self.on_disk(self.refused(rec, let_out + 99))
        self.assertFalse(self.decide(let_out + 100, None, launch_account=ACCOUNT).launch)
        self.assertIsNone(self.hold()["reset_at"])
        return len(self.notices())

    def test_a_run_the_provider_served_ends_the_pause(self):
        for via in ("monitor", "launch"):
            with self.subTest(via=via):
                self.tearDown()
                self.setUp()
                self.assertEqual(self.resume(41.0, via), 2, "a refusal after a served run went on under the old DM")

    def test_a_reading_still_refused_is_no_resume(self):
        # The numbers did not move since the refusal, so the record still reads it refused.
        for via in ("monitor", "launch"):
            with self.subTest(via=via):
                self.tearDown()
                self.setUp()
                self.assertEqual(self.resume(40.0, via), 1)

    def released(self) -> tuple:
        """Held on a refusal in the record, then let out: the record and the release time."""
        rec = self.on_disk(self.refused(self.reading({}, NOW - 60, 40.0), NOW - self.RUN_S))
        self.assertFalse(self.decide(NOW, None, launch_account=ACCOUNT).launch)
        let_out = self.hold()["until"]
        self.assertTrue(self.decide(let_out, None, launch_account=ACCOUNT).launch)
        return rec, let_out

    def test_a_reading_just_after_a_refusal_is_no_resume(self):
        # The try was refused at +20 and the gate has not run yet; a reading 2 s on is not a served run.
        rec, let_out = self.released()
        rec = self.on_disk(self.reading(self.refused(rec, let_out + 20), let_out + 22, 41.0))
        clh.release_pane_hold(self.ws, let_out + 23)
        self.assertNotIn("resumed_at", self.hold())
        self.assertFalse(self.decide(let_out + 25, None, launch_account=ACCOUNT).launch)
        self.assertEqual(len(self.notices()), 1)

    def test_the_monitor_looks_for_a_resume_only_while_a_next_try_could_follow(self):
        rec, let_out = self.released()
        self.on_disk(self.reading(rec, let_out + 10, 41.0))
        clh.release_pane_hold(self.ws, let_out + clh.BACKOFF_BASE_S)
        self.assertNotIn("resumed_at", self.hold())
        clh.release_pane_hold(self.ws, let_out + 11)
        self.assertEqual(self.hold()["resumed_at"], let_out + 11)

    def test_a_reading_at_its_limit_is_no_resume(self):
        # No refusal reached the record (only the screen showed one), so only its numbers can say.
        cap = clh.Limit("usage-limit", NOW - 5, None, MODEL, clh.PANE_SOURCE, clh.SEVEN_DAY, True)
        rec = self.on_disk(self.reading({}, NOW - 60, 100.0))
        self.assertFalse(self.decide(NOW, None, evidence=(cap,), launch_account=ACCOUNT).launch)
        let_out = self.hold()["until"]
        self.assertTrue(self.decide(let_out, None, launch_account=ACCOUNT).launch)
        self.on_disk(self.reading(rec, let_out + 10, 100.0))
        clh.release_pane_hold(self.ws, let_out + 11)
        self.assertNotIn("resumed_at", self.hold())
        cap = clh.Limit("usage-limit", let_out + 29, None, MODEL, clh.PANE_SOURCE, clh.SEVEN_DAY, True)
        self.assertFalse(self.decide(let_out + 30, None, evidence=(cap,), launch_account=ACCOUNT).launch)
        self.assertEqual(len(self.notices()), 1)

    def pane_pause(self, used: float, via: str) -> int:
        """The re-review's probe: the screen shows a usage limit while the record reads 40 % with no 429.
        Let out at +300 s, the record is written again at +310 s with `used` percent and a new time, then
        the screen shows the limit again at +329 s. Returns how many DMs went out."""
        rec = self.on_disk(self.reading({}, NOW - 60, 40.0))
        screen = clh.Limit("usage-limit", NOW - 5, None, MODEL, clh.PANE_SOURCE)
        self.assertFalse(self.decide(NOW, None, evidence=(screen,), launch_account=ACCOUNT).launch)
        let_out = self.hold()["until"]
        self.assertTrue(self.decide(let_out, None, launch_account=ACCOUNT).launch)
        self.on_disk(self.reading(rec, let_out + 10, used))
        if via == "monitor":
            self.assertIsNone(clh.release_pane_hold(self.ws, let_out + 11))
        else:
            self.assertTrue(self.decide(let_out + 11, None, launch_account=ACCOUNT).launch)
        screen = clh.Limit("usage-limit", let_out + 29, None, MODEL, clh.PANE_SOURCE)
        self.assertFalse(self.decide(let_out + 30, None, evidence=(screen,), launch_account=ACCOUNT).launch)
        return len(self.notices())

    def test_a_reading_only_recorded_again_is_no_resume(self):
        # Only its time moved (the transcript or the clock), so nothing says the provider served a run.
        for via in ("monitor", "launch"):
            with self.subTest(via=via):
                self.tearDown()
                self.setUp()
                self.assertEqual(self.pane_pause(40.0, via), 1, "a re-recorded reading ended the pause")

    def test_a_reading_whose_numbers_moved_ends_a_screen_only_pause(self):
        for via in ("monitor", "launch"):
            with self.subTest(via=via):
                self.tearDown()
                self.setUp()
                self.assertEqual(self.pane_pause(41.0, via), 2)

    def test_a_reset_in_milliseconds_does_not_hide_the_one_the_screen_read(self):
        screen = clh.Limit("usage-limit", NOW - 30, NOW + 3600, MODEL, clh.PANE_SOURCE)
        for record_reset, held_to in (((NOW + 3600) * 1000, NOW + 3600), (NOW + 3 * 3600, NOW + 3 * 3600)):
            with self.subTest(record_reset=record_reset):
                (self.ws / "state" / clh.HOLD_FILE).unlink(missing_ok=True)
                record = clh.Limit("usage-limit", NOW - 5, record_reset, MODEL, "provider-record", clh.SEVEN_DAY)
                d = self.decide(NOW, {}, evidence=(screen, record), launch_account=ACCOUNT)
                self.assertEqual((d.hold["reset_at"], d.hold["until"]), (held_to, held_to + clh.RESET_GRACE_S))

    def test_a_limit_that_has_lifted_lends_the_screen_no_scope(self):
        lifted = clh.Limit("usage-limit", NOW - 600, NOW - 60, MODEL, "provider-record", clh.SEVEN_DAY, True)
        screen = clh.Limit("usage-limit", NOW - 5, None, MODEL, clh.PANE_SOURCE)
        d = self.decide(NOW, {}, evidence=(lifted, screen), launch_account=ACCOUNT)
        self.assertEqual((d.hold["window"], d.hold["all_models"]), (None, None))

    def card_comes_down(self, wide: bool, monitor: bool) -> list:
        """A one-model pause with its card up, then on its next try a refusal on every model (`wide`) or
        on the model alone, recorded by the presenter or first by the monitor. Returns the cards dismissed."""
        log = self.ws / "cards.log"
        entry = self.ws / "local-card.py"
        entry.write_text(
            f"import sys\nopen({str(log)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
            "if sys.argv[1] == 'list':\n"
            "    print('lc_other restart-core - Restart the core')\n"
            "    print('lc_room core-model !room:s.space Pick a model')\n"
            "    print('lc_model core-model - Pick a model')\n"
            "    print('3 live card(s) in cards.json; templates: core-model, restart-core')\n")
        first = clh.Limit("usage-limit", NOW - 5, None, MODEL, clh.PANE_SOURCE)
        with mock.patch("subprocess.Popen") as popen:
            self.decide(NOW, {}, evidence=(first,), launch_account=ACCOUNT, card_entry=str(entry))
            let_out = self.hold()["until"]
            self.assertTrue(self.decide(let_out, {}, launch_account=ACCOUNT, card_entry=str(entry)).launch)
            cap = clh.Limit("usage-limit", let_out + 30, None, MODEL, clh.PANE_SOURCE, clh.SEVEN_DAY, wide)
            if monitor:
                self.decide(let_out + 31, {}, evidence=(cap,), launch_account=ACCOUNT)
            self.assertFalse(self.decide(let_out + 35, {}, evidence=(cap,), launch_account=ACCOUNT,
                                         card_entry=str(entry)).launch)
            if wide:
                self.assertIs(self.hold().get("card_presented"), False, "the presenter left the card up")
            self.assertFalse(self.decide(let_out + 50, {}, launch_account=ACCOUNT, card_entry=str(entry)).launch)
        calls = [c.args[0] for c in popen.call_args_list]
        self.assertEqual(calls[0][2:4], ["present", "core-model"])
        for argv in calls[1:]:
            if "present" not in argv:
                subprocess.run(argv, timeout=30, check=True)
        lines = log.read_text().splitlines() if log.exists() else []
        return [line.split()[1] for line in lines if line.startswith("dismiss")]

    def test_the_model_card_comes_down_when_the_limit_covers_every_model(self):
        self.assertEqual(self.card_comes_down(wide=True, monitor=False), ["lc_model"])
        self.assertIs(self.hold().get("card_presented"), False)

    def test_the_model_card_comes_down_at_the_next_try_after_the_monitor_saw_it(self):
        self.assertEqual(self.card_comes_down(wide=True, monitor=True), ["lc_model"])
        self.assertIs(self.hold().get("card_presented"), False)

    def test_the_model_card_stays_for_the_models_own_limit(self):
        self.assertEqual(self.card_comes_down(wide=False, monitor=False), [])

    def test_a_new_pause_the_monitor_saw_first_gets_its_own_card(self):
        # Another window is another pause: the launcher shows its card, not the last pause's.
        entry = self.ws / "local-card.py"
        entry.write_text("")
        first = clh.Limit("usage-limit", NOW - 5, None, MODEL, clh.PANE_SOURCE, clh.FIVE_HOUR)
        with mock.patch("subprocess.Popen") as popen:
            self.decide(NOW, {}, evidence=(first,), launch_account=ACCOUNT, card_entry=str(entry))
            let_out = self.hold()["until"]
            self.assertTrue(self.decide(let_out, {}, launch_account=ACCOUNT, card_entry=str(entry)).launch)
            weekly = clh.Limit("usage-limit", let_out + 30, None, MODEL, clh.PANE_SOURCE, clh.SEVEN_DAY)
            self.decide(let_out + 31, {}, evidence=(weekly,), launch_account=ACCOUNT)
            self.assertFalse(self.decide(let_out + 35, {}, launch_account=ACCOUNT, card_entry=str(entry)).launch)
        shown = [c.args[0] for c in popen.call_args_list if "present" in c.args[0]]
        self.assertEqual(len(shown), 2, "the new pause was left under the last one's card")
        self.assertEqual(len(self.notices()), 2)

    def test_a_first_reading_after_the_release_is_no_resume(self):
        # With no numbers at the release there is nothing for a reading to have moved from.
        screen = clh.Limit("usage-limit", NOW - 5, None, MODEL, clh.PANE_SOURCE)
        self.assertFalse(self.decide(NOW, None, evidence=(screen,), launch_account=ACCOUNT).launch)
        let_out = self.hold()["until"]
        self.assertTrue(self.decide(let_out, None, launch_account=ACCOUNT).launch)
        self.on_disk(self.reading({}, let_out + 10, 41.0))
        clh.release_pane_hold(self.ws, let_out + 11)
        self.assertNotIn("resumed_at", self.hold())

    def test_a_hold_an_earlier_version_wrote_with_an_unusable_reset_goes_on(self):
        # The previous version stored the reset it could not wait for; its next try is still this pause.
        for stored in (NOW * 1000, float("inf"), float("nan"), NOW - 60):
            with self.subTest(stored=stored):
                self.tearDown()
                self.setUp()
                ms = clh.Limit("usage-limit", NOW - 5, NOW * 1000, MODEL, clh.PANE_SOURCE)
                self.assertFalse(self.decide(NOW, {}, evidence=(ms,), launch_account=ACCOUNT).launch)
                clh._write_hold(self.ws, dict(self.hold(), reset_at=stored))
                legacy = clh.read_hold(self.ws)
                let_out = self.hold()["until"]
                self.assertTrue(self.decide(let_out, {}, launch_account=ACCOUNT).launch)
                ms = clh.Limit("usage-limit", let_out + 29, NOW * 1000, MODEL, clh.PANE_SOURCE)
                self.assertFalse(self.decide(let_out + 30, {}, evidence=(ms,), launch_account=ACCOUNT).launch)
                self.assertEqual(len(self.notices()), 1, "a stored unusable reset opened a second pause")
                self.assertIn("retrying", clh.status_line(legacy))

    def test_a_stored_reset_that_has_passed_is_still_read(self):
        # Control: a reset the gate could wait for when the hold was set stays, though it is past now.
        hour = clh.Limit("usage-limit", NOW - 5, NOW + 3600, MODEL, clh.PANE_SOURCE)
        self.assertFalse(self.decide(NOW, {}, evidence=(hour,), launch_account=ACCOUNT).launch)
        self.assertEqual(clh.read_hold(self.ws)["reset_at"], NOW + 3600)
        self.assertTrue(self.decide(NOW + 3660, {}, launch_account=ACCOUNT).launch)
        self.assertEqual(clh.read_hold(self.ws)["reset_at"], NOW + 3600)

    def test_a_limit_on_every_model_offers_the_account_and_no_model_card(self):
        notices, cards = self.tell(self.BANNER)
        self.assertEqual(len(notices), 1, "one DM per try")
        self.assertIn("weekly usage limit on all models, retrying ", notices[0])
        self.assertIn('send "switch account" here', notices[0])
        self.assertEqual(cards, [], "a model card for a limit no model gets round")

    def test_a_rate_limit_still_backs_off(self):
        throttle = clh.Limit("rate-limit", NOW, None, MODEL, "provider-record")
        self.assertEqual([clh._hold_until(throttle, n, NOW) - NOW for n in (1, 2, 3, 9)],
                         [300, 600, 1200, clh.BACKOFF_CAP_S])


class WhatHelps(Workspace):
    def notice(self) -> str:
        files = sorted((self.ws / "results").glob("proactive-*.txt"))
        self.assertEqual(len(files), 1, files)
        return files[0].read_text()

    def card_body(self, quota: dict) -> str:
        entry = self.ws / "local-card.py"
        entry.write_text("")
        with mock.patch("subprocess.Popen") as popen:
            self.decide(NOW, quota, card_entry=str(entry))
        argv = popen.call_args[0][0]
        self.assertEqual(argv[1:5], [str(entry), "present", "core-model", "--set"])
        return argv[5]

    def test_every_model_limited_offers_another_account(self):
        entry = self.ws / "local-card.py"
        entry.write_text("")
        with mock.patch("subprocess.Popen") as popen:
            self.decide(NOW, proxy_record("7d", 65 * 3600), card_entry=str(entry))
        # The core-model card's controls change the model, which this limit covers too.
        popen.assert_not_called()
        notice = self.notice()
        self.assertIn("weekly usage limit on all models, resets ", notice)
        self.assertIn('send "switch account" here', notice)
        for offer in ("switch to sonnet", "pick a model", "another model"):
            self.assertNotIn(offer, notice)

    def test_one_models_limit_still_offers_another_model(self):
        body = self.card_body(proxy_record("7d_oi", 65 * 3600))
        self.assertTrue(body.endswith("Pick another model to keep working now."), body)
        self.assertIn('"switch to sonnet"', self.notice())


if __name__ == "__main__":
    unittest.main()
