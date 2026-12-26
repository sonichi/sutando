#!/usr/bin/env python3
"""The `/usage` report lanes: parsing (src/quota_record.py), the record merge, staleness and the
quota_status.v1 projection (src/quota_status.py), the fetcher's cadence and backoff
(skills/quota-tracker/scripts/usage_report.py), and the top-tier lane in read-quota / quota-tier.

Run: python3 tests/quota-usage-report.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "quota-tracker" / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ROOT / "src"))

import claude_account
import quota_record as qr
import quota_status as qs
import usage_report as ur

T0 = 1_800_000_000.0
NOENV: dict = {}


def _iso(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def _report(rows=None):
    """The shape `/usage` returned live (values changed, nothing that names an account)."""
    if rows is None:
        rows = [
            {"kind": "weekly_all", "group": "weekly", "percent": 52, "resets_at": _iso(T0 + 86400),
             "scope": None, "severity": "normal", "is_active": True},
            {"kind": "weekly_scoped", "group": "weekly", "percent": 37, "resets_at": _iso(T0 + 86400),
             "scope": {"model": {"display_name": "Fable"}, "surface": None},
             "severity": "normal", "is_active": False},
        ]
    return {"session": {"total_cost_usd": 0, "model_usage": {}},
            "rate_limits": {"limits": rows,
                            "extra_usage": {"is_enabled": False, "monthly_limit": None, "used_credits": None,
                                            "utilization": None, "currency": "USD"}}}


def _stream(report):
    lines = [{"type": "system", "subtype": "init"},
             {"type": "assistant", "message": {"content": [{"type": "text", "text": "Current week"}]},
              "usage_report": report},
             {"type": "result", "subtype": "success", "num_turns": 0, "local_command": "usage"}]
    return "\n".join(json.dumps(m) for m in lines) + "\n"


class Parse(unittest.TestCase):
    def test_live_shape_gives_the_scoped_lane_and_the_all_model_week(self):
        lanes = qr.lanes_from_usage_report(_report())
        self.assertEqual(lanes["weekly_scoped"], [{"model": "Fable", "used_pct": 37.0,
                                                    "resets_at": qr.iso(T0 + 86400)}])
        self.assertEqual(lanes["weekly_all"]["used_pct"], 52.0)
        self.assertNotIn("session", lanes)

    def test_session_row_is_kept_and_unknown_kinds_and_bad_rows_are_skipped(self):
        lanes = qr.lanes_from_usage_report(_report([
            {"kind": "session", "percent": 12.5, "resets_at": _iso(T0 + 3600)},
            {"kind": "monthly_new_thing", "percent": 3, "resets_at": None},
            {"kind": "weekly_scoped", "percent": "41", "scope": {"model": {"display_name": "Opus"}}},
            {"kind": "weekly_scoped", "percent": 9, "scope": None},
            {"kind": "weekly_scoped", "percent": 9, "scope": {"model": {"display_name": "  "}}},
            "junk", {"percent": 4},
            {"kind": "weekly_scoped", "percent": 20, "resets_at": "not a time",
             "scope": {"model": {"display_name": "Sonnet"}}},
        ]))
        self.assertEqual(lanes["session"], {"used_pct": 12.5, "resets_at": qr.iso(T0 + 3600)})
        self.assertEqual(lanes["weekly_scoped"], [{"model": "Sonnet", "used_pct": 20.0, "resets_at": None}])

    def test_no_usable_row_is_nothing(self):
        for bad in (None, {}, {"rate_limits": None}, {"rate_limits": {"limits": None}}, "x",
                    {"rate_limits": {"limits": {"kind": "session"}}}, _report([]),
                    _report([{"kind": "weekly_scoped", "percent": 5, "scope": None},
                             {"kind": "monthly_new_thing", "percent": 3}, "junk"])):
            with self.subTest(bad=bad):
                self.assertIsNone(qr.lanes_from_usage_report(bad))

    def test_percent_is_range_checked(self):
        def lane(pct):
            got = qr.lanes_from_usage_report(_report([{"kind": "weekly_scoped", "percent": pct,
                                                       "scope": {"model": {"display_name": "Fable"}}}]))
            return got["weekly_scoped"][0]["used_pct"] if got else None
        self.assertEqual(lane(250), 100.0)
        self.assertEqual(lane(100), 100.0)
        for bad in (-1, float("nan"), float("inf"), float("-inf"), True):
            with self.subTest(bad=bad):
                self.assertIsNone(lane(bad))

    def test_model_name_keeps_only_plain_characters(self):
        got = qr.lanes_from_usage_report(_report([{"kind": "weekly_scoped", "percent": 4,
                                                   "scope": {"model": {"display_name": "Fa\nble: 7d window"}}}]))
        self.assertEqual(got["weekly_scoped"][0]["model"], "Fable 7d window")

    def test_stream_json_yields_the_report(self):
        self.assertEqual(ur.parse_stream("not json\n" + _stream(_report())), _report())
        self.assertIsNone(ur.parse_stream(_stream(None)))
        self.assertIsNone(ur.parse_stream(""))


class Merge(unittest.TestCase):
    PREV = {"source": "statusline", "utilization_7d": 0.47, "last_checked": "2026-12-05T09:00:00.000Z"}

    def test_report_block_is_added_and_every_other_field_kept(self):
        out = qr.record_from_usage_report(self.PREV, qr.lanes_from_usage_report(_report()), T0, 1800)
        self.assertEqual(out["utilization_7d"], 0.47)
        self.assertEqual(out["usage_report"]["read_at"], qr.iso(T0))
        self.assertEqual(out["usage_report"]["stale_after_s"], 1800)

    def test_an_older_report_does_not_replace_a_newer_one(self):
        newer = qr.record_from_usage_report(self.PREV, qr.lanes_from_usage_report(_report()), T0, 1800)
        self.assertIsNone(qr.record_from_usage_report(newer, {"weekly_scoped": []}, T0 - 5, 1800))

    def test_a_status_line_write_carries_the_report_across(self):
        held = qr.record_from_usage_report(self.PREV, qr.lanes_from_usage_report(_report()), T0, 1800)
        status = {"rate_limits": {"seven_day": {"used_percentage": 48, "resets_at": T0 + 86400}}}
        out = qr.record_from_statusline(held, status, T0 + 10, now=T0 + 10)
        self.assertEqual(out["usage_report"], held["usage_report"])
        self.assertEqual(out["utilization_7d"], 0.48)

    def test_a_rate_limit_keeps_the_report(self):
        held = qr.record_from_usage_report(self.PREV, qr.lanes_from_usage_report(_report()), T0, 1800)
        self.assertEqual(qr.record_with_rate_limit(held, T0 + 5)["usage_report"], held["usage_report"])


class Accounts(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.ws = root / "ws"
        (self.ws / "state").mkdir(parents=True)
        self.core = self._login(root / "core", "acct-A")
        self.other = self._login(root / "other", "acct-B")
        patch = mock.patch.object(claude_account, "core_config_dir", return_value=self.core)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(self._tmp.cleanup)

    @staticmethod
    def _login(d, uuid):
        d.mkdir()
        (d / ".claude.json").write_text(json.dumps({"oauthAccount": {"accountUuid": uuid}}))
        return str(d)

    def _rec(self):
        return json.loads((self.ws / "state" / "quota-state.json").read_text())

    def test_each_account_files_its_own_lanes(self):
        self.assertTrue(qr.record_usage_report(self.ws, _report(), 1800, now=T0,
                                               config_dir=self.core, core_dir=self.core))
        other = _report([{"kind": "weekly_scoped", "percent": 90, "resets_at": _iso(T0 + 3600),
                          "scope": {"model": {"display_name": "Fable"}}}])
        self.assertTrue(qr.record_usage_report(self.ws, other, 1800, now=T0,
                                               config_dir=self.other, core_dir=self.core))
        rec = self._rec()
        self.assertEqual(rec["usage_report"]["weekly_scoped"][0]["used_pct"], 37.0)
        mine = rec["accounts"][claude_account.account_key(self.other)]
        self.assertEqual(mine["usage_report"]["weekly_scoped"][0]["used_pct"], 90.0)

    def test_a_report_with_no_rows_or_an_unidentified_login_writes_nothing(self):
        self.assertFalse(qr.record_usage_report(self.ws, {"rate_limits": None}, 1800, now=T0,
                                                config_dir=self.core, core_dir=self.core))
        bare = Path(self._tmp.name) / "bare"
        bare.mkdir()
        self.assertFalse(qr.record_usage_report(self.ws, _report(), 1800, now=T0,
                                                config_dir=str(bare), core_dir=self.core))
        self.assertFalse((self.ws / "state" / "quota-state.json").exists())


def _record(read_at=T0, stale=1800, reset=T0 + 86400, five=True):
    rec = {"source": "statusline", "utilization_7d": 0.52, "resets_at_7d": qr.iso(T0 + 86400),
           "limit_state": "allowed", "last_checked": qr.iso(T0)}
    if five:
        rec.update(utilization_5h=0.10, resets_at_5h=qr.iso(T0 + 3600))
    rec["usage_report"] = {"weekly_scoped": [
        {"model": "Fable", "used_pct": 37.0, "resets_at": qr.iso(reset)},
        {"model": "Opus", "used_pct": 61.0, "resets_at": qr.iso(reset)}],
        "session": {"used_pct": 33.0, "resets_at": qr.iso(T0 + 3600)},
        "read_at": qr.iso(read_at), "stale_after_s": stale}
    return rec


class Staleness(unittest.TestCase):
    def test_fresh_lanes_most_used_first(self):
        self.assertEqual([r["model"] for r in qs.scoped_lanes(_record(), now=T0 + 60)], ["Opus", "Fable"])

    def test_a_report_older_than_its_stale_bound_is_dropped(self):
        self.assertEqual(qs.scoped_lanes(_record(), now=T0 + 1801), [])
        self.assertIsNone(qs.report_window(_record(), "session", now=T0 + 1801))

    def test_a_held_lane_above_100_reads_as_100_and_a_negative_one_is_dropped(self):
        rec = _record()
        rec["usage_report"]["weekly_scoped"][0]["used_pct"] = 250.0
        rec["usage_report"]["weekly_scoped"][1]["used_pct"] = -5.0
        self.assertEqual(qs.scoped_lanes(rec, now=T0 + 60),
                         [{"model": "Fable", "used_pct": 100.0, "resets_at": int(T0 + 86400)}])

    def test_a_lane_whose_window_has_reset_is_dropped(self):
        self.assertEqual(qs.scoped_lanes(_record(reset=T0 + 30), now=T0 + 60), [])

    def test_a_malformed_row_is_no_window(self):
        rec = _record()
        rec["usage_report"]["session"] = {"used_pct": "lots"}
        self.assertIsNone(qs.report_window(rec, "session", now=T0))
        rec["usage_report"]["weekly_scoped"] = ["junk", {"model": "", "used_pct": 3}]
        self.assertEqual(qs.scoped_lanes(rec, now=T0), [])

    def test_a_report_from_the_future_or_unstamped_is_not_current(self):
        self.assertEqual(qs.scoped_lanes(_record(read_at=T0 + 3600), now=T0), [])
        rec = _record()
        del rec["usage_report"]["read_at"]
        self.assertEqual(qs.scoped_lanes(rec, now=T0), [])
        self.assertEqual(qs.scoped_lanes(None, now=T0), [])


class LastScoped(unittest.TestCase):
    """An old report: shown with its age, never beside or as a current one."""

    def test_an_old_report_is_shown_with_its_age(self):
        self.assertEqual(qs.last_scoped(_record(), now=T0 + 60), [])
        got = qs.last_scoped(_record(), now=T0 + 7200)
        self.assertEqual(got[0], {"model": "Opus", "used_pct": 61.0, "resets_at": int(T0 + 86400),
                                  "read_at": int(T0), "age_s": 7200})
        self.assertEqual([r["model"] for r in got], ["Opus", "Fable"])

    def test_what_makes_a_report_someone_elses_or_over_still_drops_it(self):
        self.assertEqual(qs.last_scoped(_record(), now=T0 + 7200, since=T0 + 1), [])
        self.assertEqual(qs.last_scoped(_record(reset=T0 + 3600), now=T0 + 7200), [])
        self.assertEqual(qs.last_scoped(_record(read_at=T0 + 9999), now=T0), [])
        self.assertEqual(qs.last_scoped(None, now=T0), [])
        with mock.patch.object(qr, "report_of_another_account", return_value=True):
            self.assertEqual(qs.last_scoped(_record(), now=T0 + 7200), [])

    def test_no_decision_and_no_heartbeat_block_sees_it(self):
        rec = _record(five=False)
        self.assertEqual(qs.scoped_lanes(rec, now=T0 + 7200), [])
        self.assertIsNone(qs.report_window(rec, "session", now=T0 + 7200))
        block = qs.project(rec, now=T0 + 7200, scoped=True)
        self.assertFalse({"weekly_scoped", "weekly_scoped_last", "five_hour"} & set(block))

    def test_show_adds_it_only_with_scoped_and_only_beside_a_block(self):
        import core_recovery_state
        last = [{"model": "Fable", "used_pct": 3.0, "resets_at": None, "read_at": 1, "age_s": 2}]

        def show(args, block):
            out = io.StringIO()
            with mock.patch.object(qs, "read", return_value=block), \
                    mock.patch.object(qs, "unknown", return_value=None), \
                    mock.patch.object(qs, "read_last_scoped", return_value=last), \
                    mock.patch.object(core_recovery_state, "recorded_runtime", return_value="claude"), \
                    mock.patch.object(qs, "resolve_workspace", return_value="/nonexistent"), redirect_stdout(out):
                self.assertEqual(qs.main(args), 0)
            return json.loads(out.getvalue())
        self.assertEqual(show(["show", "--scoped"], {"v": 1}), {"v": 1, "weekly_scoped_last": last})
        self.assertEqual(show(["show"], {"v": 1}), {"v": 1})
        self.assertIsNone(show(["show", "--scoped"], None))

    def test_it_is_read_for_the_core_login_only(self):
        with mock.patch.object(qs, "_quota_record", return_value={"any": 1}), \
                mock.patch.object(qs, "_core_account", return_value="A"), \
                mock.patch.object(qs.qa, "record_for_account", return_value=_record()):
            for between, runtime, shown in ((False, None, True), (True, None, False), (None, None, False),
                                            (False, "codex", False)):
                with self.subTest(between=between, runtime=runtime), \
                        mock.patch.object(qs, "_core_move", return_value=(between, None)):
                    got = qs.read_last_scoped(Path("/nonexistent"), runtime=runtime, now=T0 + 7200)
                    self.assertEqual(bool(got), shown)


def _only(*rows):
    return qr.lanes_from_usage_report(_report([
        {"kind": "weekly_all", "percent": 53, "resets_at": _iso(T0 + 86400)}, *rows]))


def _model(name, percent, reset=T0 + 86400):
    return {"kind": "weekly_scoped", "percent": percent, "resets_at": _iso(reset),
            "scope": {"model": {"display_name": name}}}


class MissingModelLine(unittest.TestCase):
    """An answer that lacks a model's line, or gives it no number, is no reading of that model."""

    def _held(self, *rows):
        rec = {"source": "statusline", "utilization_7d": 0.52, "resets_at_7d": qr.iso(T0 + 86400)}
        return qr.record_from_usage_report(rec, _only(*rows), T0, 1800)

    def test_the_last_value_stays_with_its_own_age_across_reads(self):
        rec = self._held(_model("Fable", 37))
        for n, rows in enumerate(((), (_model("Fable", None),), (_model("Fable", "x"),)), 1):
            rec = qr.record_from_usage_report(rec, _only(*rows), T0 + n * 600, 1800)
            self.assertEqual(rec["usage_report"]["weekly_scoped"], [])
        self.assertEqual(rec["usage_report"]["weekly_all"]["used_pct"], 53.0)
        self.assertEqual(qs.scoped_lanes(rec, now=T0 + 1800)[0]["used_pct"], 37.0)
        self.assertEqual(qs.scoped_lanes(rec, now=T0 + 1801), [], "fresh by its own reading, not the later one's")
        self.assertEqual(qs.last_scoped(rec, now=T0 + 1801), [{
            "model": "Fable", "used_pct": 37.0, "resets_at": int(T0 + 86400), "read_at": int(T0), "age_s": 1801}])

    def test_only_the_missing_model_is_kept_and_a_new_reading_replaces_it(self):
        rec = qr.record_from_usage_report(self._held(_model("Fable", 37), _model("Opus", 5)),
                                          _only(_model("Opus", 6)), T0 + 3600, 1800)
        self.assertEqual([r["model"] for r in rec["usage_report"][qr.SCOPED_KEPT]], ["Fable"])
        self.assertEqual([(r["model"], r["used_pct"]) for r in qs.scoped_lanes(rec, now=T0 + 3600)], [("Opus", 6.0)])
        self.assertEqual([r["model"] for r in qs.last_scoped(rec, now=T0 + 3600)], ["Fable"])
        rec = qr.record_from_usage_report(rec, _only(_model("Fable", 40), _model("Opus", 6)), T0 + 4200, 1800)
        self.assertNotIn(qr.SCOPED_KEPT, rec["usage_report"])
        self.assertEqual(qs.last_scoped(rec, now=T0 + 4200), [])

    def test_a_kept_value_ends_with_its_window_its_week_or_its_account(self):
        short = self._held(_model("Fable", 37, T0 + 3000))
        self.assertNotIn(qr.SCOPED_KEPT, qr.record_from_usage_report(short, _only(), T0 + 3600, 1800)["usage_report"])
        undated = self._held({**_model("Fable", 37), "resets_at": None})
        undated["usage_report"].pop("weekly_all")
        week = qr.lanes_from_usage_report(_report([{"kind": "session", "percent": 1}]))
        self.assertNotIn(qr.SCOPED_KEPT,
                         qr.record_from_usage_report(undated, week, T0 + 8 * 86400, 1800)["usage_report"])
        held = {"usage_report": self._held(_model("Fable", 37))["usage_report"]}
        other = {**_only(), "weekly_all": {"used_pct": 5.0, "resets_at": qr.iso(T0 + 300000)}}
        self.assertNotIn(qr.SCOPED_KEPT, qr.record_from_usage_report(held, other, T0 + 600, 1800)["usage_report"])
        moved = qr.record_from_usage_report(self._held(_model("Fable", 37)), _only(), T0 + 600, 1800)
        self.assertEqual(qs.scoped_lanes(moved, now=T0 + 700, since=T0 + 300), [])
        self.assertEqual(qs.last_scoped(moved, now=T0 + 7200, since=T0 + 300), [])


WEEK = T0 + 86400


def _line(week, five=None, five_reset=T0 + 3600, reset=WEEK):
    limits = {"seven_day": {"used_percentage": week, "resets_at": reset}}
    if five is not None:
        limits["five_hour"] = {"used_percentage": five, "resets_at": five_reset}
    return {"rate_limits": limits}


def _week(percent, reset=WEEK):
    return qr.lanes_from_usage_report(_report([
        {"kind": "weekly_all", "percent": percent, "resets_at": None if reset is None else _iso(reset)}]))


class ShownWeek(unittest.TestCase):
    """The 7-day window the app shows follows a newer fresh report; what decides anything reads the stored figure."""

    def _stored(self, week=99, at=T0 - 600):
        return qr.record_from_statusline({}, _line(week, five=40), at, by_reply=True)

    def test_the_shown_week_is_the_fresh_reports_and_the_deciding_one_is_the_stored_figure(self):
        rec = qr.record_from_usage_report(self._stored(), _week(36), T0, 1800)
        shown = qs.project(rec, now=T0 + 600, shown=True)
        self.assertEqual(shown["seven_day"], {"used_pct": 36.0, "resets_at": int(WEEK)})
        self.assertEqual(shown["last_checked"], int(T0 - 600), "the 5-hour figure beside it was read then")
        self.assertEqual(qs.project(rec, now=T0 + 600)["seven_day"]["used_pct"], 99.0)
        self.assertEqual(qs.project(rec, now=T0 + 600)["last_checked"], int(T0 - 600))

    def test_only_the_seven_day_window_and_its_age_differ(self):
        rec = qr.record_from_usage_report(self._stored(), _week(36), T0, 1800)
        shown, decided = qs.project(rec, now=T0 + 600, shown=True), qs.project(rec, now=T0 + 600)
        drop = lambda b: {k: v for k, v in b.items() if k not in ("seven_day", "last_checked")}  # noqa: E731
        self.assertEqual(drop(shown), drop(decided))

    def test_while_a_limit_stands_the_figure_is_the_stored_one_so_no_figure_sits_beside_a_hold_it_contradicts(self):
        rec = qr.record_with_rate_limit(self._stored(), T0 - 300)
        rec = qr.record_from_usage_report(rec, _week(36), T0, 1800)
        shown = qs.project(rec, now=T0 + 600, shown=True)
        self.assertEqual((shown["seven_day"]["used_pct"], shown["limit_state"]), (99.0, "rejected"))
        self.assertEqual(shown["resumes_at"], int(T0 + 3600), "the time the switch goes by: the report freed the week part")
        self.assertEqual(shown, qs.project(rec, now=T0 + 600))

    def test_a_report_that_is_old_stale_without_a_reset_or_not_newer_is_not_shown(self):
        stored = self._stored()
        cases = {"older than the figure": (qr.record_from_usage_report(stored, _week(36), T0 - 700, 1800), T0 + 60),
                 "equal to its time": (qr.record_from_usage_report(stored, _week(36), T0 - 600, 1800), T0 + 60),
                 "stale": (qr.record_from_usage_report(stored, _week(36), T0, 1800), T0 + 1801),
                 "no reset": (qr.record_from_usage_report(stored, _week(36, None), T0, 1800), T0 + 60)}
        for name, (rec, now) in cases.items():
            with self.subTest(name):
                self.assertEqual(qs.project(rec, now=now, shown=True)["seven_day"]["used_pct"], 99.0)

    def test_a_used_up_figure_of_unknown_time_is_kept(self):
        rec = {"source": "statusline", "utilization_7d": 1.0, "resets_at_7d": _iso(WEEK)}
        rec = qr.record_from_usage_report(rec, _week(60), T0, 1800)
        self.assertEqual(qs.project(rec, now=T0 + 60, shown=True)["seven_day"]["used_pct"], 100.0)

    def test_a_kept_figures_own_time_is_its_checked_at(self):
        rec = qr.record_from_statusline({}, _line(96), T0 - 600, by_reply=True)
        rec = qr.record_from_statusline(rec, _line(50, five=10), T0 + 100, by_reply=True)   # 50 refused: 96 kept
        rec = qr.record_from_usage_report(rec, _week(60), T0, 1800)
        self.assertEqual(qs.project(rec, now=T0 + 200, shown=True)["seven_day"]["used_pct"], 60.0)

    def _both(self, week, five, five_reset=T0 + 3600):
        return qr.lanes_from_usage_report(_report([
            {"kind": "weekly_all", "percent": week, "resets_at": _iso(WEEK)},
            {"kind": "session", "percent": five, "resets_at": _iso(five_reset)}]))

    def test_the_time_is_never_newer_than_the_five_hour_figure_beside_it(self):
        rec = qr.record_from_usage_report(self._stored(at=T0 - 7200), _week(36), T0, 1800)
        shown = qs.project(rec, now=T0 + 600, shown=True)
        self.assertEqual((shown["five_hour"]["used_pct"], shown["seven_day"]["used_pct"]), (40.0, 36.0))
        self.assertEqual(shown["last_checked"], int(T0 - 7200))

    def test_a_report_that_names_both_windows_gives_both(self):
        rec = qr.record_from_usage_report(self._stored(at=T0 - 7200), self._both(36, 12), T0, 1800)
        shown = qs.project(rec, now=T0 + 600, shown=True)
        self.assertEqual((shown["five_hour"]["used_pct"], shown["seven_day"]["used_pct"], shown["last_checked"]),
                         (12.0, 36.0, int(T0)))
        self.assertEqual(qs.project(rec, now=T0 + 600)["five_hour"]["used_pct"], 40.0, "what decides is unchanged")

    def test_a_five_hour_figure_newer_than_the_report_is_kept(self):
        rec = qr.record_from_statusline({}, _line(96, five=5), T0 - 600, by_reply=True)
        rec = qr.record_from_statusline(rec, _line(50, five=10), T0 + 100, by_reply=True)
        rec = qr.record_from_usage_report(rec, self._both(60, 7), T0, 1800)
        shown = qs.project(rec, now=T0 + 200, shown=True)
        self.assertEqual((shown["five_hour"]["used_pct"], shown["seven_day"]["used_pct"], shown["last_checked"]),
                         (10.0, 60.0, int(T0)))

    def test_a_used_up_week_that_keeps_the_account_out_is_shown_as_used_up(self):
        rec = qr.record_from_usage_report(self._stored(week=100), _week(36), T0, 1800)
        self.assertEqual(qs.project(rec, now=T0 + 600, shown=True)["seven_day"]["used_pct"], 100.0)

    def test_a_used_up_five_hour_window_that_keeps_the_account_out_is_shown_as_used_up(self):
        rec = qr.record_from_statusline({}, _line(99, five=100), T0 - 600, by_reply=True)
        rec = qr.record_from_usage_report(rec, self._both(36, 12), T0, 1800)
        shown = qs.project(rec, now=T0 + 600, shown=True)
        self.assertEqual((shown["five_hour"]["used_pct"], shown["seven_day"]["used_pct"], shown["last_checked"]),
                         (100.0, 36.0, int(T0 - 600)))
        after = qs.project(rec, now=T0 + 1200, shown=True)
        self.assertEqual(after["five_hour"]["used_pct"], 100.0, "until its reset")

    def test_once_the_report_goes_stale_the_stored_figure_and_its_old_time_come_back(self):
        rec = qr.record_from_usage_report(self._stored(), _week(36), T0, 1800)
        back = qs.project(rec, now=T0 + 1801, shown=True)
        self.assertEqual((back["seven_day"]["used_pct"], back["last_checked"]), (99.0, int(T0 - 600)))

    def test_the_block_the_app_gets_is_the_shown_one_and_nothing_that_decides_asks_for_it(self):
        with mock.patch.object(qs, "_core_record", return_value=({"x": 1}, None)), \
                mock.patch.object(qs, "project", return_value=None) as project:
            qs.read(Path("/nonexistent"), now=T0)
        self.assertTrue(project.call_args.kwargs.get("shown"))


class HoldEnd(unittest.TestCase):
    def test_the_week_is_held_when_either_figure_is_above_the_ceiling_and_names_a_reset_ahead(self):
        L, WK = T0, T0 + 5 * 86400
        for name, week, fresh, want in (
                ("stored 97 with no reset, fresher 96 with one", {"used_pct": 97.0, "resets_at": None}, {"used_pct": 96.0, "resets_at": WK}, WK),
                ("stored 96 with one, fresher 97 with none", {"used_pct": 96.0, "resets_at": WK}, {"used_pct": 97.0, "resets_at": None}, WK),
                ("stored 97 passed, fresher 96 ahead", {"used_pct": 97.0, "resets_at": L - 5}, {"used_pct": 96.0, "resets_at": WK}, WK),
                ("both above, the later reset", {"used_pct": 97.0, "resets_at": WK - 86400}, {"used_pct": 96.0, "resets_at": WK}, WK),
                ("neither above 95", {"used_pct": 90.0, "resets_at": WK}, {"used_pct": 95.0, "resets_at": WK}, L + 18000),
                ("none has a reset ahead", {"used_pct": 97.0, "resets_at": None}, {"used_pct": 96.0, "resets_at": L - 5}, L + 18000)):
            with self.subTest(name):
                figs = {"five": None, "week": dict(week, at=L - 600), "fresh": fresh}
                self.assertEqual(qs.hold_end(L, figs, None, L + 60, 95.0, 18000.0)[0], WK if want == WK else want)

    def test_no_record_holds_for_the_floor_from_the_limit(self):
        self.assertEqual(qs.hold_end(T0, qs.figures_at(None, T0), None, T0 + 60, 95.0, 18000.0), (T0 + 18000, True))


class Projection(unittest.TestCase):
    def test_scoped_lanes_are_sent_only_when_asked(self):
        block = qs.project(_record(), now=T0 + 60, scoped=True)
        self.assertEqual(block["weekly_scoped"][0], {"model": "Opus", "used_pct": 61.0,
                                                      "resets_at": int(T0 + 86400)})
        self.assertNotIn("weekly_scoped", qs.project(_record(), now=T0 + 60))
        self.assertNotIn("weekly_scoped", qs.project(_record(), now=T0 + 7200, scoped=True))
        self.assertLessEqual(len(json.dumps(block)), 1024)

    def test_session_row_fills_only_a_missing_five_hour_window(self):
        self.assertEqual(qs.project(_record(), now=T0 + 60)["five_hour"]["used_pct"], 10.0)
        self.assertEqual(qs.project(_record(five=False), now=T0 + 60)["five_hour"]["used_pct"], 33.0)
        self.assertNotIn("five_hour", qs.project(_record(five=False), now=T0 + 7200))

    def test_a_lane_change_is_a_move(self):
        a = qs.project(_record(), now=T0 + 60, scoped=True)
        b = json.loads(json.dumps(a))
        self.assertFalse(qs.moved(a, b))
        b["weekly_scoped"][0]["used_pct"] += 2
        self.assertTrue(qs.moved(a, b))
        b["weekly_scoped"] = b["weekly_scoped"][:1]
        self.assertTrue(qs.moved(a, b))


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TopTierLane(unittest.TestCase):
    """read-quota.py shows the most-used fresh lane as the top-tier weekly lane; quota-tier binds on it."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = Path(self._tmp.name)
        (self.ws / "state").mkdir()

    def _read(self, record, argv):
        import time as _time
        now = _time.time()
        record = json.loads(json.dumps(record).replace(qr.iso(T0), qr.iso(now)))
        record["headers"] = {"anthropic-ratelimit-unified-status": "allowed",
                             "anthropic-ratelimit-unified-5h-utilization": "0.10",
                             "anthropic-ratelimit-unified-5h-reset": str(int(now + 3600)),
                             "anthropic-ratelimit-unified-7d-utilization": "0.52",
                             "anthropic-ratelimit-unified-7d-reset": str(int(now + 2 * 86400))}
        for lane in record["usage_report"]["weekly_scoped"]:
            lane["resets_at"] = qr.iso(now + 2 * 86400)
        (self.ws / "state" / "quota-state.json").write_text(json.dumps(record))
        env = {"SUTANDO_WORKSPACE": str(self.ws), "SUTANDO_TEST_MODE": "1"}
        with mock.patch.dict(os.environ, env):
            mod = _load("read_quota_lane_under_test", SCRIPTS / "read-quota.py")
            mod._update_burn_rate = lambda *a, **k: None
            mod.trusted_record = lambda data, account=None: data
            os.environ["ANTHROPIC_BASE_URL"] = f"{mod._PROXY_SCHEME}://127.0.0.1:{mod._PROXY_PORT}"
            out, real = io.StringIO(), sys.argv
            sys.argv = list(argv)
            try:
                with redirect_stdout(out):
                    try:
                        mod.main()
                    except SystemExit:
                        pass
            finally:
                sys.argv = real
        return out.getvalue()

    def test_human_and_json_output_carry_the_lane(self):
        out = self._read(_record(), ["read-quota.py"])
        self.assertIn("7d-oi window (Opus): 61% used, 39% remaining", out)
        d = json.loads(self._read(_record(), ["read-quota.py", "--json"]))
        self.assertEqual((d["utilization_7d_oi"], d["model_7d_oi"]), (0.61, "Opus"))

    def test_a_stale_report_adds_no_lane(self):
        rec = _record()
        rec["usage_report"]["stale_after_s"] = -1
        self.assertNotIn("7d-oi", self._read(rec, ["read-quota.py"]))

    def test_an_over_limit_lane_binds_the_tier_as_exhausted(self):
        rec = _record()
        rec["usage_report"]["weekly_scoped"][1]["used_pct"] = 250.0
        out = self._read(rec, ["read-quota.py"])
        self.assertIn("7d-oi window (Opus): 100% used, 0% remaining", out)
        qt = _load("quota_tier_over_under_test", ROOT / "skills" / "proactive-loop" / "scripts" / "quota-tier.py")
        buf, real = io.StringIO(), sys.stdin
        sys.stdin = io.StringIO(out)
        try:
            with redirect_stdout(buf):
                rc = qt.main([])
        finally:
            sys.stdin = real
        self.assertEqual(rc, 0, buf.getvalue())
        self.assertIn("TIER MINIMAL (bound by 7d-oi)", buf.getvalue())

    def test_the_lane_binds_the_tier(self):
        rec = _record()
        rec["usage_report"]["weekly_scoped"][1]["used_pct"] = 99.0
        out = self._read(rec, ["read-quota.py"])
        qt = _load("quota_tier_lane_under_test", ROOT / "skills" / "proactive-loop" / "scripts" / "quota-tier.py")
        buf, real = io.StringIO(), sys.stdin
        sys.stdin = io.StringIO(out)
        try:
            with redirect_stdout(buf):
                rc = qt.main([])
        finally:
            sys.stdin = real
        self.assertEqual(rc, 0, buf.getvalue())
        self.assertIn("bound by 7d-oi", buf.getvalue())


class Fetcher(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.ws = root / "ws"
        (self.ws / "state").mkdir(parents=True)
        self.cd = root / "cfg"
        self.cd.mkdir()
        (self.cd / ".claude.json").write_text(json.dumps({"oauthAccount": {"accountUuid": "acct-A"}}))
        patch = mock.patch.object(claude_account, "core_config_dir", return_value=str(self.cd))
        patch.start()
        self.addCleanup(patch.stop)
        self.calls = []

    def _run(self, now, report=None, ok=True, **kw):
        def fetcher(binary, config_dir):
            self.calls.append((binary, config_dir))
            return (report or _report()) if ok else None
        return ur.run_once(self.ws, str(self.cd), "/bin/claude-test", now=now, fetcher=fetcher,
                           environ=NOENV, **kw)

    def _state(self):
        return json.loads(next((self.ws / "state" / ur.STATE_DIR).glob("*.json")).read_text())

    def test_success_records_then_waits_one_interval(self):
        self.assertEqual(self._run(T0), "recorded")
        self.assertEqual(self._state(), {"next_at": T0 + 600, "failures": 0})
        self.assertEqual(self._run(T0 + 599), "not_due")
        self.assertEqual(len(self.calls), 1)
        rec = json.loads((self.ws / "state" / "quota-state.json").read_text())
        self.assertEqual(rec["usage_report"]["stale_after_s"], 600 * ur.STALE_FACTOR)

    def test_failures_back_off_and_a_success_resets(self):
        self.assertEqual(self._run(T0, ok=False), "failed")
        self.assertEqual(self._state()["next_at"], T0 + 600)
        self.assertEqual(self._run(T0 + 600, ok=False), "failed")
        self.assertEqual(self._state(), {"next_at": T0 + 600 + 1200, "failures": 2, "last_failure": {
            "at": qr.iso(T0 + 600), "attempts": [{"reason": "no_usable_row"}]}})
        self.assertEqual(ur.backoff(600, 20), ur.MAX_BACKOFF_S)
        self.assertEqual(self._run(T0 + 1800), "recorded")
        self.assertEqual(self._state(), {"next_at": T0 + 2400, "failures": 0})

    def test_an_answer_without_a_model_line_says_so_and_keeps_the_last_value(self):
        week = {"kind": "weekly_all", "percent": 53, "resets_at": _iso(T0 + 86400)}
        self.assertEqual(self._run(T0), "recorded")
        for n, rows in enumerate(([week], [week, _model("Fable", None)], [week, _model("Opus", 5)]), 1):
            at = T0 + 600 * n
            self.assertEqual(self._run(at, report=_report(rows)), "recorded")
            self.assertEqual(self._state(), {"next_at": at + 600, "failures": 0,
                                             "note": {"at": qr.iso(at), "reason": "no_model_row"}})
            rec = json.loads((self.ws / "state" / "quota-state.json").read_text())
            self.assertEqual(rec["usage_report"][qr.SCOPED_KEPT][0]["used_pct"], 37.0)
        self.assertEqual(self._run(T0 + 2400), "recorded")
        self.assertIn("note", self._state(), "Opus is missing now")
        self.assertEqual(self._run(T0 + 90000, report=_report([_model("Fable", 1, T0 + 99999)])), "recorded")
        self.assertNotIn("note", self._state())

    def test_why_a_fetch_failed_is_kept(self):
        attempts = [{"request": "get_usage", "reason": "timeout", "timeout_s": 60}]

        def fetcher(*_):
            raise ur.FetchFailed(attempts)
        self.assertEqual(ur.run_once(self.ws, str(self.cd), "/bin/claude-test", now=T0, fetcher=fetcher,
                                     environ=NOENV), "failed")
        self.assertEqual(self._state(), {"next_at": T0 + 600, "failures": 1,
                                         "last_failure": {"at": qr.iso(T0), "attempts": attempts}})
        self.assertEqual(ur.run_once(self.ws, str(self.cd), None, now=T0 + 600, environ=NOENV), "failed")
        self.assertEqual(self._state()["last_failure"]["attempts"], [{"reason": "no_binary"}])

    def test_a_report_with_no_usable_row_is_a_failure_and_keeps_the_last_good_block(self):
        self.assertEqual(self._run(T0), "recorded")
        held = json.loads((self.ws / "state" / "quota-state.json").read_text())["usage_report"]
        self.assertEqual(self._run(T0 + 600, report=_report([])), "failed")
        self.assertEqual(self._run(T0 + 1200, report=_report([{"kind": "weekly_scoped", "percent": -1}])),
                         "failed")
        self.assertEqual({k: self._state()[k] for k in ("next_at", "failures")},
                         {"next_at": T0 + 1200 + 1200, "failures": 2})
        self.assertEqual(json.loads((self.ws / "state" / "quota-state.json").read_text())["usage_report"], held)

    def test_a_malformed_report_is_a_failure_and_changes_no_record(self):
        self.assertEqual(self._run(T0, report={"rate_limits": "nope"}), "failed")
        self.assertFalse((self.ws / "state" / "quota-state.json").exists())

    def test_disabled_busy_and_forced(self):
        self.assertEqual(ur.run_once(self.ws, str(self.cd), "x", now=T0, fetcher=lambda *a: _report(),
                                     environ={"QUOTA_USAGE_REPORT_ENABLED": "false"}), "disabled")
        self._run(T0)
        self.assertEqual(self._run(T0 + 1, force=True), "recorded")
        from file_lock import try_lock_fd
        lock = next((self.ws / "state" / ur.STATE_DIR).glob("*.lock"))
        fd = os.open(str(lock), os.O_RDWR)
        try:
            self.assertTrue(try_lock_fd(fd))
            self.assertEqual(self._run(T0 + 5000), "busy")
        finally:
            os.close(fd)

    def test_a_session_held_on_its_launch_login_fetches_and_files_nothing(self):
        held = ("digest-A", "digest-B", "held")
        with mock.patch.object(qr, "_account_change", return_value=held):
            self.assertEqual(self._run(T0), "off_folder")
            self.assertFalse(ur.maybe_spawn(self.ws, str(self.cd), now=T0 + 9999,
                                            environ={"CLAUDE_CODE_EXECPATH": sys.executable}, spawn=self.calls.append))
            self.assertFalse(qr.record_usage_report(self.ws, _report(), 1800, now=T0, config_dir=str(self.cd)))
        self.assertEqual(self.calls, [])
        self.assertFalse((self.ws / "state" / "quota-state.json").exists())
        self.assertEqual(self._state()["next_at"], T0 + 600)

    def test_a_folder_signed_in_elsewhere_during_the_fetch_files_nothing(self):
        def fetcher(binary, config_dir):
            (self.cd / ".claude.json").write_text(json.dumps({"oauthAccount": {"accountUuid": "acct-B"}}))
            return _report()
        self.assertEqual(ur.run_once(self.ws, str(self.cd), "/bin/claude-test", now=T0, fetcher=fetcher,
                                     environ=NOENV), "unchanged")
        self.assertFalse((self.ws / "state" / "quota-state.json").exists())

    def test_a_sign_in_change_between_the_check_and_the_routing_files_nothing(self):
        probed = claude_account.account_key(str(self.cd))
        real = qr._who

        def who_after_switch(*a, **k):
            (self.cd / ".claude.json").write_text(json.dumps({"oauthAccount": {"accountUuid": "acct-B"}}))
            return real(*a, **k)
        with mock.patch.object(qr, "_who", side_effect=who_after_switch):
            self.assertFalse(qr.record_usage_report(self.ws, _report(), 1800, now=T0,
                                                    config_dir=str(self.cd), probed=probed))
        self.assertFalse((self.ws / "state" / "quota-state.json").exists())
        self.assertTrue(qr.record_usage_report(self.ws, _report(), 1800, now=T0, config_dir=str(self.cd),
                                               probed=claude_account.account_key(str(self.cd))))

    def test_interval_has_a_floor(self):
        self.assertEqual(ur.interval({"QUOTA_USAGE_REPORT_INTERVAL_S": "30"}), ur.MIN_INTERVAL_S)
        self.assertEqual(ur.interval({"QUOTA_USAGE_REPORT_INTERVAL_S": "junk"}), ur.DEFAULT_INTERVAL_S)
        self.assertEqual(ur.interval(NOENV), ur.DEFAULT_INTERVAL_S)

    def test_spawn_only_when_due_with_a_binary_and_a_config_dir(self):
        spawned = []
        env = {"CLAUDE_CODE_EXECPATH": sys.executable}
        self.assertTrue(ur.maybe_spawn(self.ws, str(self.cd), now=T0, environ=env, spawn=spawned.append))
        self.assertIn("--config-dir", spawned[0])
        self._run(T0)
        self.assertFalse(ur.maybe_spawn(self.ws, str(self.cd), now=T0 + 1, environ=env, spawn=spawned.append))
        self.assertFalse(ur.maybe_spawn(self.ws, None, now=T0 + 9999, environ=env, spawn=spawned.append))
        self.assertFalse(ur.maybe_spawn(self.ws, str(self.cd), now=T0 + 9999, environ={"PATH": "/nonexistent"},
                                        spawn=spawned.append))
        self.assertEqual(len(spawned), 1)

    def test_spawn_detaches_and_the_cli_runs_one_fetch(self):
        with mock.patch.object(ur.subprocess, "Popen") as popen:
            ur._spawn(["x"])
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        out = io.StringIO()
        with mock.patch.object(ur, "run_once", return_value="not_due") as run, redirect_stdout(out):
            self.assertEqual(ur.main(["--config-dir", str(self.cd), "--workspace", str(self.ws),
                                      "--claude", "/bin/claude-test"]), 0)
        self.assertEqual(run.call_args.args[:3], (self.ws, str(self.cd), "/bin/claude-test"))
        self.assertEqual(out.getvalue().strip(), "not_due")

    def test_fetch_runs_isolated_and_asks_for_the_plan_rows_only(self):
        seen = {}

        def fake_run(cmd, **kw):
            seen.update(cmd=cmd, **kw)
            return mock.Mock(returncode=0, stdout=_answer(_report()).encode(), stderr=b"")
        with mock.patch.object(ur.subprocess, "run", side_effect=fake_run):
            self.assertEqual(ur.fetch("/bin/claude-test", str(self.cd)), _report())
        self.assertEqual(seen["env"]["CLAUDE_CONFIG_DIR"], str(self.cd))
        self.assertFalse(any(k.startswith(("CLAUDE_CODE", "SUTANDO")) for k in seen["env"]))
        self.assertNotEqual(seen["cwd"], os.getcwd())
        for flag in ("--tools", "--no-session-persistence", "--setting-sources", "--max-turns"):
            self.assertIn(flag, seen["cmd"])
        self.assertNotIn("/usage", seen["cmd"])
        self.assertEqual(json.loads(seen["input"])["request"], {"subtype": "get_usage", "skip_behaviors": True})


def _answer(report, **over):
    return json.dumps({"type": "control_response", "response": {
        "subtype": "success", "request_id": ur.REQUEST_ID, "response": report, **over}}) + "\n"


class RealProcess(unittest.TestCase):
    """`fetch` against a stand-in CLI run as a real process, which logs each request it gets."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.asked = self.root / "asked"

    def _cli(self, light, slash="exit 9"):
        cli = self.root / "claude-test"
        (self.root / "light.out").write_text(_answer(_report()))
        (self.root / "refused.out").write_text(_answer(None, subtype="error", error="Unsupported control request subtype: get_usage"))
        (self.root / "rowless.out").write_text(_answer({"rate_limits": None}))
        (self.root / "slash.out").write_text(_stream(_report()))
        cli.write_text(f"""#!/bin/sh
cd '{self.root}'
if [ "$2" = /usage ]; then echo slash >> asked; {slash}; fi
echo light >> asked; read line; {light}
""")
        cli.chmod(0o755)
        return str(cli)

    def _why(self, light, slash="exit 9", timeout=20):
        with self.assertRaises(ur.FetchFailed) as got:
            ur.fetch(self._cli(light, slash), str(self.root), timeout=timeout)
        return got.exception.attempts

    def test_the_light_request_is_enough(self):
        self.assertEqual(ur.fetch(self._cli("cat light.out"), str(self.root)), _report())
        self.assertEqual(self.asked.read_text().split(), ["light"])

    def test_a_cli_that_refuses_it_is_asked_the_old_way(self):
        for light in ("cat refused.out", "echo unknown option >&2; exit 1", "true", "cat rowless.out"):
            with self.subTest(light=light):
                self.asked.unlink(missing_ok=True)
                self.assertEqual(ur.fetch(self._cli(light, "cat slash.out; exit 0"), str(self.root)), _report())
                self.assertEqual(self.asked.read_text().split(), ["light", "slash"])

    def test_each_request_keeps_its_own_reason(self):
        self.assertEqual(self._why("cat refused.out", "echo; echo Not logged in >&2; exit 3"), [
            {"request": "get_usage", "reason": "refused", "error": "request not supported"},
            {"request": "/usage", "reason": "exit", "exit_code": 3, "stderr": "not signed in"}])
        self.assertEqual(self._why("cat rowless.out", "exit 0"), [
            {"request": "get_usage", "reason": "no_usable_row"}, {"request": "/usage", "reason": "no_answer"}])
        self.assertEqual([a["reason"] for a in self._why("true", "exit 0")], ["no_answer", "no_answer"])

    def test_a_timeout_says_so_and_does_not_start_the_heavier_request(self):
        self.assertEqual(self._why("echo waiting >&2; exec sleep 30", timeout=1),
                         [{"request": "get_usage", "reason": "timeout", "timeout_s": 1, "stderr": "unknown error (7 characters)"}])
        self.assertEqual(self.asked.read_text().split(), ["light"])

    def test_a_complete_answer_counts_whatever_the_exit_code(self):
        self.assertEqual(ur.fetch(self._cli("cat light.out; exit 1"), str(self.root)), _report())
        self.assertEqual(ur.fetch(self._cli("true", "cat slash.out; exit 1"), str(self.root)), _report())

    def test_an_answer_printed_before_a_slow_exit_counts(self):
        self.assertEqual(ur.fetch(self._cli("cat light.out; exec sleep 30"), str(self.root), timeout=2), _report())

    def test_a_rate_limited_answer_does_not_start_a_second_request(self):
        limited = json.loads(_answer(None, subtype="error", error="Request failed with status code 429"))
        unread = [json.loads(_answer({"rate_limits_available": True, "rate_limits": limits}))
                  for limits in (None, {"five_hour": {"utilization": 9}})]
        refused = {"request": "get_usage", "reason": "refused", "error": "rate limited"}
        for answer, why in ((limited, refused), *((a, {"request": "get_usage", "reason": "usage_not_read"}) for a in unread)):
            with self.subTest(answer=answer):
                self.asked.unlink(missing_ok=True)
                (self.root / "answer").write_text(json.dumps(answer) + "\n")
                self.assertEqual(self._why("cat answer", "cat slash.out; exit 0"), [why])
                self.assertEqual(self.asked.read_text().split(), ["light"])

    def test_limits_that_could_not_be_read_stop_there_on_any_exit_code(self):
        (self.root / "answer").write_text(_answer({"rate_limits_available": True, "rate_limits": None}))
        self.assertEqual(self._why("cat answer; echo odd >&2; exit 1", "cat slash.out; exit 0"), [
            {"request": "get_usage", "reason": "usage_not_read", "exit_code": 1, "stderr": "unknown error (3 characters)"}])
        self.assertEqual(self.asked.read_text().split(), ["light"])

    def test_a_rate_limit_beside_an_unsupported_text_counts_first(self):
        for light in ("echo unknown option, status 429 >&2; exit 1", "cat refused.out; echo status 429 >&2"):
            with self.subTest(light=light):
                self.asked.unlink(missing_ok=True)
                self.assertEqual(self._why(light, "cat slash.out; exit 0")[0]["stderr"], "rate limited")
                self.assertEqual(self.asked.read_text().split(), ["light"])

    def test_a_binary_that_cannot_start(self):
        with self.assertRaises(ur.FetchFailed) as got:
            ur.fetch(str(self.root / "gone"), str(self.root))
        self.assertEqual(got.exception.attempts,
                         [{"request": "get_usage", "reason": "not_started", "error": "FileNotFoundError"}])


class KnownError(unittest.TestCase):
    WORDS = {word for word, _pattern in ur.ERRORS}

    def test_known_errors_are_stored_as_their_word(self):
        for text, word in (("Unsupported control request subtype: get_usage", "request not supported"),
                           ("error: unknown option '--input-format'", "request not supported"),
                           ("Request failed with status code 429", "rate limited"),
                           ("Not logged in. Please run /login", "not signed in"),
                           ("status 503", "server error"),
                           ("connect ECONNREFUSED", "network error"),
                           ("ENOSPC: no space left on device", "no disk space"),
                           ("EACCES: permission denied, open 'x'", "permission denied")):
            with self.subTest(text=text):
                self.assertEqual(ur.known_error(text), word)
        self.assertEqual(ur.known_error("  \n"), "")
        self.assertEqual(ur.known_error(None), "")

    def test_no_part_of_the_text_is_ever_stored(self):
        for private in ("sam@example.com", "Sam Example", "AB12-CD34", "/home/sam/My Files/x.json", "203.0.113.9",
                        "+1 555 0100", "inv\u200bented-0123456789abcdef", "2001:db8::1"):
            for text in (private, f"Not logged in: {private}", f"{private}\nstatus 503"):
                with self.subTest(text=text):
                    got = ur.known_error(text)
                    self.assertTrue(got in self.WORDS or got == f"unknown error ({len(text)} characters)", got)


class StatusLineHook(unittest.TestCase):
    def _main(self, status, ws):
        import statusline_config as cfg
        mod = _load("statusline_record_usage", SCRIPTS / "statusline-record.py")
        calls = []
        out = io.TextIOWrapper(io.BytesIO(), write_through=True)
        with mock.patch.object(cfg, "workspace", return_value=ws), \
                mock.patch.object(cfg, "passthrough_command", return_value=None), \
                mock.patch.object(ur, "maybe_spawn", side_effect=lambda *a, **k: calls.append(a)), \
                mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": "/cfg-test"}), \
                mock.patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(status).encode()))), \
                mock.patch.object(sys, "stdout", out):
            mod.main()
        return calls

    def test_a_subscribers_render_asks_for_a_fetch_with_its_workspace(self):
        with tempfile.TemporaryDirectory() as d:
            status = {"rate_limits": {"seven_day": {"used_percentage": 5, "resets_at": T0}}}
            self.assertEqual(self._main(status, Path(d)), [(Path(d), "/cfg-test")])
            self.assertEqual(self._main({"model": {"id": "x"}}, Path(d)), [])

    def test_a_failing_fetch_check_never_costs_the_render(self):
        import statusline_config as cfg
        mod = _load("statusline_record_usage_fail", SCRIPTS / "statusline-record.py")
        buf = io.BytesIO()
        out = io.TextIOWrapper(buf, write_through=True)
        status = {"rate_limits": {"seven_day": {"used_percentage": 5, "resets_at": T0}}}
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(cfg, "workspace", return_value=Path(d)), \
                mock.patch.object(cfg, "passthrough_command", return_value=None), \
                mock.patch.object(ur, "maybe_spawn", side_effect=RuntimeError("boom")), \
                mock.patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(status).encode()))), \
                mock.patch.object(sys, "stdout", out):
            mod.main()
        self.assertIn("7d 5%", buf.getvalue().decode())

    def test_the_short_line_shows_a_recorded_lane(self):
        mod = _load("statusline_record_short", SCRIPTS / "statusline-record.py")
        with mock.patch.object(mod, "_scoped_lanes", return_value=[{"model": "Fable", "used_pct": 41.0}]), \
                mock.patch.object(mod, "_account_label", return_value=""):
            line = mod._short_line({"rate_limits": {"seven_day": {"used_percentage": 48}}})
        self.assertEqual(line, "7d 48% · Fable 41%")


if __name__ == "__main__":
    unittest.main(verbosity=1)
