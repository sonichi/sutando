#!/usr/bin/env python3
"""Tests for src/cron-runner.py — the OS-supervised reliable cron scheduler.

Covers the four things that must not regress:
  1. The 5-field cron matcher, including the crons.json expressions this host
     actually uses (`*/5`, `57 6 * * *`, `*/30`, `2 6 * * *`) and the standard
     DOM/DOW OR-semantics when both fields are restricted.
  2. `due_since` catch-up: a fire that landed while the machine was asleep is
     still caught on the next tick, bounded to one catch-up per entry.
  3. `emit_task`: task-file shape (prompt vs prompt_skill, source/tier/priority).
  4. `run()` tick: only `"launchd": true` entries fire; state is persisted so a
     fired entry does not re-fire on the next tick.

Run: python3 tests/cron-runner.test.py
"""
from __future__ import annotations

import calendar
import importlib.util
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.process_group import wait_exited  # noqa: E402

# This suite drives the real `run()` tick, which emits cron telemetry via
# `_emit_cron_telemetry` -> `task_processed(..., flush=True)`. The flush path is
# a BLOCKING `urlopen` to the PostHog host, so without this every tick here
# makes a real network request and the suite's timing becomes a function of an
# external service. `test_run_acquires_shared_state_lock` gives the worker
# `join(2)`; a tick measured at 0.72-0.82s against that 2s ceiling is a ~2x
# margin, which holds on an idle laptop and intermittently does not on a shared
# clean-install runner:
#
#   0.716s run()
#    └─ 0.713s _emit_cron_telemetry
#        └─ 0.678s urllib.request.urlopen        <- real network
#
# Opting out drops the tick to 0.001-0.002s (~1100x margin) and makes the suite
# hermetic. `opted_out()` is re-read on every capture and never cached, so
# setting it here covers every test in the file. Same lever, and the same
# clean-install motivation, as agent-api-task-field-injection.test.py and
# github-webhook-access-tier.test.py.
#
# The two tests that assert telemetry DOES fire are unaffected: one replaces
# `telemetry.task_processed` wholesale, the other runs a subprocess against a
# fake `telemetry.py` that never consults the opt-out.
os.environ["SUTANDO_TELEMETRY"] = "0"

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("cron_runner", REPO / "src" / "cron-runner.py")
assert _spec and _spec.loader
cr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cr)  # type: ignore

_failures: list[str] = []


def check(cond: bool, msg: str) -> None:
    if cond:
        print(f"  ok: {msg}")
    else:
        print(f"  FAIL: {msg}")
        _failures.append(msg)


# --- 1. cron matcher --------------------------------------------------------
def _lt(y, mo, d, h, mi):
    """Local struct_time for the given wall-clock fields."""
    return time.localtime(time.mktime((y, mo, d, h, mi, 0, 0, 0, -1)))


def test_parse_field():
    check(cr._parse_field("*", 0, 59) == set(range(0, 60)), "'*' expands full range")
    check(cr._parse_field("*/5", 0, 59) == {0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55},
          "'*/5' minute steps")
    check(cr._parse_field("1-5", 0, 6) == {1, 2, 3, 4, 5}, "'1-5' range")
    check(cr._parse_field("7", 0, 23) == {7}, "single value")
    check(cr._parse_field("1,15,30", 0, 59) == {1, 15, 30}, "comma list")
    check(cr._parse_field("*/3", 1, 31) == set(range(1, 32, 3)), "'*/3' day-of-month steps")
    check(cr._parse_field("0-10/2", 0, 59) == {0, 2, 4, 6, 8, 10}, "'A-B/N' stepped range")


def test_matches_realworld():
    # main-loop */5 — matches on multiples of 5, not otherwise.
    check(cr.cron_matches("*/5 * * * *", _lt(2026, 7, 2, 6, 5)), "*/5 matches :05")
    check(not cr.cron_matches("*/5 * * * *", _lt(2026, 7, 2, 6, 6)), "*/5 skips :06")
    # morning-briefing 57 6 * * * — only 06:57.
    check(cr.cron_matches("57 6 * * *", _lt(2026, 7, 2, 6, 57)), "57 6 matches 06:57")
    check(not cr.cron_matches("57 6 * * *", _lt(2026, 7, 2, 7, 57)), "57 6 skips 07:57")
    check(not cr.cron_matches("57 6 * * *", _lt(2026, 7, 2, 6, 58)), "57 6 skips 06:58")
    # loop-engineering-digest 2 6 * * * — only 06:02.
    check(cr.cron_matches("2 6 * * *", _lt(2026, 7, 2, 6, 2)), "2 6 matches 06:02")
    check(not cr.cron_matches("2 6 * * *", _lt(2026, 7, 2, 6, 3)), "2 6 skips 06:03")
    # pending-questions */30 — :00 and :30.
    check(cr.cron_matches("*/30 * * * *", _lt(2026, 7, 2, 6, 0)), "*/30 matches :00")
    check(cr.cron_matches("*/30 * * * *", _lt(2026, 7, 2, 6, 30)), "*/30 matches :30")
    check(not cr.cron_matches("*/30 * * * *", _lt(2026, 7, 2, 6, 15)), "*/30 skips :15")


def test_dom_dow_or_semantics():
    # Both DOM and DOW restricted → fire if EITHER matches (standard cron).
    # 2026-07-02 is a Thursday (dow=4). Expr: dom=1, dow=4 → matches via dow.
    check(cr.cron_matches("0 6 1 * 4", _lt(2026, 7, 2, 6, 0)),
          "DOM+DOW both restricted: matches on DOW alone (Thu)")
    # 2026-07-01 is a Wednesday (dow=3). Expr: dom=1, dow=4 → matches via dom.
    check(cr.cron_matches("0 6 1 * 4", _lt(2026, 7, 1, 6, 0)),
          "DOM+DOW both restricted: matches on DOM alone (the 1st)")
    # 2026-07-03 Friday, dom=3 → neither dom=1 nor dow=4 → no fire.
    check(not cr.cron_matches("0 6 1 * 4", _lt(2026, 7, 3, 6, 0)),
          "DOM+DOW both restricted: no match when neither hits")
    # Only DOM restricted (dow=*) → AND semantics degrade to DOM-only.
    check(cr.cron_matches("0 6 3 * *", _lt(2026, 7, 3, 6, 0)), "DOM-only matches the 3rd")
    check(not cr.cron_matches("0 6 3 * *", _lt(2026, 7, 2, 6, 0)), "DOM-only skips the 2nd")
    # Standard cron accepts 7 as an alias for Sunday (0). 2026-07-05 is Sunday.
    check(cr.cron_matches("0 6 * * 7", _lt(2026, 7, 5, 6, 0)),
          "dow=7 matches Sunday (7 is alias for 0 per POSIX cron)")
    check(cr.cron_matches("0 6 * * 0", _lt(2026, 7, 5, 6, 0)),
          "dow=0 also matches Sunday")


def test_dow_range_normalization_with_7():
    # Regression (sonichi review 2026-07-18): 7→0 must be folded at the SET
    # level, not substituted on the raw field string. A raw re.sub(r"\b7\b",
    # "0", dow) corrupts ranges — "5-7"→"5-0" (empty set, NEVER fires) and
    # "0-7"→"0-0" (Sundays only) — the exact silent-miss class this runner
    # exists to kill.
    # July 2026: 07-01 Wed(3), 07-02 Thu(4), 07-03 Fri(5), 07-04 Sat(6),
    #            07-05 Sun(0/7), 07-06 Mon(1).
    # "5-7" = Fri, Sat, Sun (7 is Sunday) → fire Fri/Sat/Sun, skip Thu/Mon.
    check(cr.cron_matches("0 6 * * 5-7", _lt(2026, 7, 3, 6, 0)), "dow 5-7 matches Fri")
    check(cr.cron_matches("0 6 * * 5-7", _lt(2026, 7, 4, 6, 0)), "dow 5-7 matches Sat")
    check(cr.cron_matches("0 6 * * 5-7", _lt(2026, 7, 5, 6, 0)),
          "dow 5-7 matches Sun (7 folds to 0)")
    check(not cr.cron_matches("0 6 * * 5-7", _lt(2026, 7, 2, 6, 0)), "dow 5-7 skips Thu")
    check(not cr.cron_matches("0 6 * * 5-7", _lt(2026, 7, 6, 6, 0)), "dow 5-7 skips Mon")
    # "0-7" = every day of the week → fire on any day.
    check(cr.cron_matches("0 6 * * 0-7", _lt(2026, 7, 2, 6, 0)), "dow 0-7 matches Thu")
    check(cr.cron_matches("0 6 * * 0-7", _lt(2026, 7, 5, 6, 0)), "dow 0-7 matches Sun")
    check(cr.cron_matches("0 6 * * 0-7", _lt(2026, 7, 1, 6, 0)), "dow 0-7 matches Wed")
    # A range without 7 is unaffected by the fold.
    check(cr.cron_matches("0 6 * * 5-6", _lt(2026, 7, 3, 6, 0)), "dow 5-6 matches Fri")
    check(not cr.cron_matches("0 6 * * 5-6", _lt(2026, 7, 5, 6, 0)), "dow 5-6 skips Sun")


def test_every_3_days_dom():
    # New agent-landscape schedule uses */3 day-of-month. Verify it fires on
    # the 1st, 4th, 7th... and not on the 2nd/3rd.
    expr = "4 6 */3 * *"
    check(cr.cron_matches(expr, _lt(2026, 7, 1, 6, 4)), "*/3 DOM matches the 1st")
    check(cr.cron_matches(expr, _lt(2026, 7, 4, 6, 4)), "*/3 DOM matches the 4th")
    check(not cr.cron_matches(expr, _lt(2026, 7, 2, 6, 4)), "*/3 DOM skips the 2nd")
    check(not cr.cron_matches(expr, _lt(2026, 7, 4, 6, 5)), "*/3 DOM respects minute")


def test_bad_expr_raises():
    try:
        cr.cron_matches("1 2 3", _lt(2026, 7, 2, 6, 0))
        check(False, "4-field expr should raise ValueError")
    except ValueError:
        check(True, "malformed expr raises ValueError")


def test_month_filter():
    # Line 108: cron_matches returns False when the month field doesn't match.
    # expr "0 6 * 7 *" fires only in July (month=7). August (tm_mon=8) must reject.
    check(not cr.cron_matches("0 6 * 7 *", _lt(2026, 8, 1, 6, 0)),
          "month filter rejects a date outside the specified month")


# --- 2. due_since catch-up --------------------------------------------------
def _epoch(y, mo, d, h, mi):
    return int(time.mktime((y, mo, d, h, mi, 0, 0, 0, -1)))


def _mark_core_alive(root: Path, now: int) -> None:
    cr.CORE_ALIVE_FILE = root / "state" / "cores" / "test.alive"
    cr.CORE_ALIVE_FILE.parent.mkdir(parents=True, exist_ok=True)
    cr.CORE_ALIVE_FILE.write_text("{}")
    import os
    os.utime(cr.CORE_ALIVE_FILE, (now, now))


def test_due_since_catchup():
    fire = _epoch(2026, 7, 2, 6, 2)  # 06:02 digest fire
    # Machine "woke" at 06:10; last recorded fire was yesterday 06:03.
    last = _epoch(2026, 7, 1, 6, 3)
    now = _epoch(2026, 7, 2, 6, 10)
    check(cr.due_since("2 6 * * *", last, now),
          "due_since catches a fire that landed before the current tick")
    # No fire in the window → not due.
    last2 = _epoch(2026, 7, 2, 6, 3)
    now2 = _epoch(2026, 7, 2, 6, 10)
    check(not cr.due_since("2 6 * * *", last2, now2),
          "due_since false when no fire-minute in window")
    # Catch-up is bounded — a fire older than MAX_CATCHUP_SECONDS is not
    # resurrected. last is 3 days ago, but window only looks back 24h.
    last3 = _epoch(2026, 6, 28, 0, 0)
    now3 = _epoch(2026, 7, 2, 6, 10)  # 06:02 fire today is within 24h → still due
    check(cr.due_since("2 6 * * *", last3, now3),
          "today's fire still due even with an ancient last-fire (bounded window)")


# --- 3. emit_task shape -----------------------------------------------------
def test_emit_task_prompt():
    with tempfile.TemporaryDirectory() as d:
        cr.TASKS_DIR = Path(d)
        path = cr.emit_task("digest", {"prompt": "do the thing"})
        body = path.read_text()
        check(path.name.startswith("task-cron-digest-"), "task filename carries name")
        check("task: do the thing" in body, "prompt body written")
        check("source: cron" in body, "source is cron")
        check("user_id: cron-runner" in body, "user_id is cron-runner")
        check("access_tier: owner" in body, "access_tier owner")
        check("priority: low" in body, "priority low")


def test_emit_task_emits_cron_telemetry():
    # PR #2274 CR (liususan091219): the telemetry allowlist added `cron`, but
    # emit_task never emitted task_processed, so DAU/WAU under-counted
    # cron-driven activity and the bucket could never fire. Assert the emit now
    # fires with source "cron" exactly once at the write site.
    import telemetry
    calls: list[str] = []
    orig = telemetry.task_processed
    telemetry.task_processed = lambda source, **kw: calls.append(source)
    try:
        with tempfile.TemporaryDirectory() as d:
            cr.TASKS_DIR = Path(d)
            cr.emit_task("digest", {"prompt": "do the thing"})
        check(calls == ["cron"], f"emit_task fires task_processed('cron') once (got {calls})")
    finally:
        telemetry.task_processed = orig


def test_cron_telemetry_survives_runner_exit():
    # Regression for the one-shot launchd lifecycle: the default telemetry
    # sender uses a daemon thread, which dies with cron-runner. A subprocess
    # stub records a receipt only for the bounded synchronous path, then the
    # parent verifies the receipt after that process has exited.
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        receipt = root / "receipt.txt"
        (root / "telemetry.py").write_text(
            "import os\n"
            "from pathlib import Path\n"
            "def task_processed(source, *, flush=False):\n"
            "    if flush:\n"
            "        Path(os.environ['CRON_TELEMETRY_RECEIPT']).write_text(source)\n"
        )
        code = (
            "import importlib.util,sys\n"
            f"sys.path.insert(0, {str(root)!r})\n"
            "import telemetry\n"
            f"spec=importlib.util.spec_from_file_location('cron_runner', {str(REPO / 'src' / 'cron-runner.py')!r})\n"
            "mod=importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(mod)\n"
            "mod._emit_cron_telemetry()\n"
        )
        env = os.environ.copy()
        env["PYTHONPATH"] = str(root)
        env["CRON_TELEMETRY_RECEIPT"] = str(receipt)
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=REPO,
            env=env,
            capture_output=True,
            text=True,
        )
        check(proc.returncode == 0, f"cron telemetry subprocess exits cleanly ({proc.stderr})")
        check(receipt.read_text() == "cron",
              "synchronous cron telemetry receipt exists after runner exits")


def test_emit_task_prompt_skill():
    with tempfile.TemporaryDirectory() as d:
        cr.TASKS_DIR = Path(d)
        path = cr.emit_task("brief", {"prompt_skill": "morning-briefing"})
        body = path.read_text()
        check("task: /morning-briefing" in body, "prompt_skill rendered as slash command")


def test_emit_task_coalesces_pending_fires():
    # Published payloads remain immutable, even while a consumer is claiming.
    # One outstanding fire represents missed intervals without a backlog.
    with tempfile.TemporaryDirectory() as d:
        cr.TASKS_DIR = Path(d)
        p1 = cr.emit_task("digest", {"prompt": "fire 1"})
        time.sleep(0.002)  # distinct millisecond id for the second fire
        p2 = cr.emit_task("digest", {"prompt": "fire 2"})
        files = list(Path(d).glob("task-cron-digest-*.txt"))
        check(len(files) == 1, "same-entry pending fires coalesce to one file")
        check(p1 == p2, "coalescing retains the outstanding task identity")
        check("task: fire 1" in files[0].read_text(), "published payload is immutable")
        p1.unlink()  # model the consumer retiring the completed fire
        p3 = cr.emit_task("digest", {"prompt": "fire 3"})
        check("task: fire 3" in p3.read_text(), "a retired fire permits a fresh emission")


def test_emit_task_retires_an_answered_task_left_live_by_a_crash():
    # The publisher archived the answer, then stopped before moving the task file.
    import local_task_protocol
    from datetime import datetime
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        orig_tasks = cr.TASKS_DIR
        cr.TASKS_DIR = root / "tasks"
        try:
            stale = cr.emit_task("digest", {"prompt": "fire 1"})
            month = local_task_protocol.archive_month_dir(root / "results", datetime.now().isoformat())
            month.mkdir(parents=True)
            (month / stale.name).write_text("[no-send] done\n", encoding="utf-8")
            time.sleep(0.002)  # distinct millisecond id for the next fire
            fresh = cr.emit_task("digest", {"prompt": "fire 2"})
            check(fresh != stale, "an answered task is not coalesced into")
            check("task: fire 2" in fresh.read_text(), "the next fire writes a new task")
            check(not stale.exists(), "the answered task left tasks/")
            check([p.name for p in cr.TASKS_DIR.glob("archive/*/*.txt")] == [stale.name],
                  "the answered task is archived, never deleted")
            check(sorted(p.name for p in cr.TASKS_DIR.glob("*.txt")) == [fresh.name],
                  "only the new fire is live")
            again = cr.emit_task("digest", {"prompt": "fire 3"})
            check(again == fresh, "an unanswered fire is still coalesced into")
        finally:
            cr.TASKS_DIR = orig_tasks


def test_emit_task_quarantines_an_answered_task_it_cannot_archive():
    import local_task_protocol
    from datetime import datetime
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        orig_tasks = cr.TASKS_DIR
        cr.TASKS_DIR = root / "tasks"
        try:
            stale = cr.emit_task("digest", {"prompt": "fire 1"})
            month = local_task_protocol.archive_month_dir(root / "results", datetime.now().isoformat())
            month.mkdir(parents=True)
            (month / stale.name).write_text("[no-send] done\n", encoding="utf-8")
            (cr.TASKS_DIR / "archive").write_text("", encoding="utf-8")  # a file makes the move fail
            time.sleep(0.002)
            fresh = cr.emit_task("digest", {"prompt": "fire 2"})
            marker = stale.with_name(stale.name + ".archive-failed")
            check(fresh != stale and "task: fire 2" in fresh.read_text(), "the next fire still writes a new task")
            check(marker.exists() and "task: fire 1" in marker.read_text(), "the answered task is quarantined intact")
            check(not stale.exists(), "the quarantined task left the live glob")
        finally:
            cr.TASKS_DIR = orig_tasks


def test_emit_task_coalesces_when_the_answered_task_cannot_be_retired():
    # archive_file declining the move leaves the task outstanding, so the fire still coalesces.
    import local_task_protocol
    import task_archive
    from datetime import datetime
    from unittest import mock
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        orig_tasks = cr.TASKS_DIR
        cr.TASKS_DIR = root / "tasks"
        try:
            stale = cr.emit_task("digest", {"prompt": "fire 1"})
            month = local_task_protocol.archive_month_dir(root / "results", datetime.now().isoformat())
            month.mkdir(parents=True)
            (month / stale.name).write_text("[no-send] done\n", encoding="utf-8")
            with mock.patch.object(task_archive, "archive_file", return_value=False):
                check(cr._retired_if_answered(stale) is False, "a declined move is not reported as retired")
                again = cr.emit_task("digest", {"prompt": "fire 2"})
            check(again == stale and stale.exists(), "the fire coalesces into the task that stayed live")
            check(not list(cr.TASKS_DIR.glob("archive/*/*.txt")), "nothing was archived")
        finally:
            cr.TASKS_DIR = orig_tasks


def test_emit_task_fails_open_when_the_answer_check_raises():
    import task_disposition
    from unittest import mock
    with tempfile.TemporaryDirectory() as d:
        orig_tasks = cr.TASKS_DIR
        cr.TASKS_DIR = Path(d) / "tasks"
        try:
            stale = cr.emit_task("digest", {"prompt": "fire 1"})
            with mock.patch.object(task_disposition, "task_disposition", side_effect=RuntimeError("boom")):
                check(cr._retired_if_answered(stale) is False, "a failing check reports not retired")
                again = cr.emit_task("digest", {"prompt": "fire 2"})
            check(again == stale and stale.exists(), "a failing check never costs the fire: it coalesces")
        finally:
            cr.TASKS_DIR = orig_tasks


def test_emit_task_coalesce_respects_entry_boundary():
    # The coalesce sweep must not delete a DIFFERENT entry whose slug shares a
    # prefix — cleaning "sync" must leave "sync-workspace"'s pending task alone.
    with tempfile.TemporaryDirectory() as d:
        cr.TASKS_DIR = Path(d)
        other = cr.emit_task("sync-workspace", {"prompt": "keep me"})
        cr.emit_task("sync", {"prompt": "new sync fire"})
        check(other.exists(), "prefix-sharing sibling entry's pending task is preserved")
        check(len(list(Path(d).glob("task-cron-sync-workspace-*.txt"))) == 1,
              "sync-workspace file untouched by 'sync' emit")


# --- 3b. _load_json fallback -------------------------------------------------
def test_load_json_fallback():
    # Lines 141-142: _load_json returns the default when the file is missing or
    # contains invalid JSON — guards the "first-ever run" and corrupt-state cases.
    import json
    check(cr._load_json(Path("/nonexistent/__cron_runner_test__.json"), []) == [],
          "_load_json returns default list when file is missing")
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        f.write("not valid json {{{")
        bad_path = Path(f.name)
    try:
        check(cr._load_json(bad_path, {}) == {},
              "_load_json returns default dict for invalid JSON")
    finally:
        bad_path.unlink(missing_ok=True)


# --- 4. run() tick: launchd-flag filtering + state persistence --------------
def test_run_only_fires_launchd_entries():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        cr.TASKS_DIR = root / "tasks"
        cr.CRONS_FILE = root / "crons.json"
        cr.STATE_FILE = root / "state" / "cron-runner-state.json"
        # A launchd-owned entry that is due, and a session-owned one that is
        # also "due" by expression but must be skipped.
        now = _epoch(2026, 7, 2, 6, 2)
        import json
        cr.CRONS_FILE.write_text(json.dumps([
            {"name": "digest", "cron": "2 6 * * *", "prompt": "x", "launchd": True},
            {"name": "session-loop", "cron": "*/5 * * * *", "prompt_skill": "proactive-loop"},
        ]))
        # Seed state so "last" is just before today's fire (forces due).
        cr.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        cr.STATE_FILE.write_text(json.dumps({
            "digest": _epoch(2026, 7, 2, 6, 1),
            "session-loop": _epoch(2026, 7, 2, 6, 1),
        }))
        _mark_core_alive(root, now)
        emitted = cr.run(now_epoch=now)
        check(emitted == ["digest"], "only the launchd entry fires, session entry skipped")
        files = list(cr.TASKS_DIR.glob("task-cron-*.txt"))
        check(len(files) == 1, "exactly one task file emitted")

        # Second tick at the same minute — state was persisted, so no re-fire.
        emitted2 = cr.run(now_epoch=now)
        check(emitted2 == [], "no double-fire: persisted state suppresses re-emit")


def test_run_skips_entry_marked_disabled():
    # `"disabled": true` was read by health-check only, so the launchd runner
    # kept emitting parked entries.
    import json
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        cr.TASKS_DIR = root / "tasks"
        cr.CRONS_FILE = root / "crons.json"
        cr.STATE_FILE = root / "state" / "cron-runner-state.json"
        now = _epoch(2026, 7, 2, 6, 2)
        cr.CRONS_FILE.write_text(json.dumps([
            {"name": "parked", "cron": "2 6 * * *", "prompt": "x",
             "launchd": True, "disabled": True},
            {"name": "parked-by-name-DISABLED", "cron": "2 6 * * *", "prompt": "x",
             "launchd": True},
            {"name": "live", "cron": "2 6 * * *", "prompt": "x", "launchd": True},
        ]))
        cr.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        cr.STATE_FILE.write_text(json.dumps({
            "parked": _epoch(2026, 7, 2, 6, 1),
            "parked-by-name-DISABLED": _epoch(2026, 7, 2, 6, 1),
            "live": _epoch(2026, 7, 2, 6, 1),
        }))
        _mark_core_alive(root, now)
        emitted = cr.run(now_epoch=now)
        check(emitted == ["live"], "a disabled entry does not fire; the live one still does")
        files = sorted(f.name for f in cr.TASKS_DIR.glob("task-cron-*.txt"))
        check(len(files) == 1, "exactly one task file emitted, for the live entry")
        check(all("parked" not in f for f in files), "no task file for a parked entry")


def test_disabled_entry_boundary_advances_so_reenable_is_clean():
    # Skipping without advancing state would leave `last` stale, so re-enabling
    # an entry replays a slot from while it was off.
    import json
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        cr.TASKS_DIR = root / "tasks"
        cr.CRONS_FILE = root / "crons.json"
        cr.STATE_FILE = root / "state" / "cron-runner-state.json"
        now = _epoch(2026, 7, 2, 6, 2)
        cr.CRONS_FILE.write_text(json.dumps([
            {"name": "parked", "cron": "2 6 * * *", "prompt": "x",
             "launchd": True, "disabled": True},
        ]))
        cr.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        cr.STATE_FILE.write_text(json.dumps({"parked": _epoch(2026, 7, 1, 6, 1)}))
        _mark_core_alive(root, now)
        emitted = cr.run(now_epoch=now)
        state = json.loads(cr.STATE_FILE.read_text())
        # Without the no-emit assertion this passes on the unfixed runner too:
        # a fired entry advances the same boundary.
        check(emitted == [], "parked entry emitted nothing")
        check(state.get("parked") == now, "boundary advanced while parked")

        # Re-enable: the entry is live again but its slot already passed, so the
        # next tick in the same minute must not emit a catch-up fire.
        cr.CRONS_FILE.write_text(json.dumps([
            {"name": "parked", "cron": "2 6 * * *", "prompt": "x", "launchd": True},
        ]))
        emitted = cr.run(now_epoch=now)
        check(emitted == [], "re-enabling does not replay the slot missed while parked")


def test_run_skips_entry_missing_name_or_expr():
    # Line 183: `continue` for entries missing name or cron — defensive guard
    # against malformed crons.json entries (typo or partial write).
    import json
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        cr.TASKS_DIR = root / "tasks"
        cr.CRONS_FILE = root / "crons.json"
        cr.STATE_FILE = root / "state" / "cron-runner-state.json"
        now = _epoch(2026, 7, 2, 6, 2)
        cr.CRONS_FILE.write_text(json.dumps([
            {"cron": "2 6 * * *", "prompt": "x", "launchd": True},  # missing name
            {"name": "no-cron", "prompt": "x", "launchd": True},     # missing cron
        ]))
        cr.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        cr.STATE_FILE.write_text(json.dumps({}))
        emitted = cr.run(now_epoch=now)
        check(emitted == [], "entries missing name or cron are silently skipped")


def test_run_skips_entry_with_bad_cron_expr():
    # Lines 189-191: ValueError from a malformed cron expression is caught and
    # the entry is skipped with a stderr message (does not crash the runner).
    import io
    import json
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        cr.TASKS_DIR = root / "tasks"
        cr.CRONS_FILE = root / "crons.json"
        cr.STATE_FILE = root / "state" / "cron-runner-state.json"
        now = _epoch(2026, 7, 2, 6, 2)
        cr.CRONS_FILE.write_text(json.dumps([
            {"name": "bad", "cron": "not a valid expr", "prompt": "x", "launchd": True},
        ]))
        cr.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        cr.STATE_FILE.write_text(json.dumps({}))
        buf = io.StringIO()
        import sys as _sys
        old_stderr = _sys.stderr
        _sys.stderr = buf
        try:
            emitted = cr.run(now_epoch=now)
        finally:
            _sys.stderr = old_stderr
        check(emitted == [], "entry with bad cron expr is skipped")
        check("skipping bad" in buf.getvalue(), "skip message written to stderr")


def test_emit_task_name_sanitization():
    # Names with spaces or slashes are slugified so task IDs and filenames
    # remain valid (no embedded directory separators or whitespace).
    with tempfile.TemporaryDirectory() as d:
        cr.TASKS_DIR = Path(d)
        path = cr.emit_task("daily digest", {"prompt": "x"})
        check("daily-digest" in path.name, "space in name becomes hyphen in filename")
        path2 = cr.emit_task("reports/morning", {"prompt": "x"})
        check("/" not in path2.name, "slash in name does not create path segment")
        check(path2.exists(), "file created at TASKS_DIR (no subdirectory)")


def test_emit_task_task_field_is_last():
    # `task:` must come AFTER the structured header fields so a multi-line
    # prompt body cannot forge source/user_id/access_tier/priority.
    with tempfile.TemporaryDirectory() as d:
        cr.TASKS_DIR = Path(d)
        path = cr.emit_task("test", {"prompt": "line1\nsource: evil\naccess_tier: other"})
        body = path.read_text()
        task_pos = body.index("task:")
        source_pos = body.index("source:")
        check(task_pos > source_pos, "task: field appears after source: (injection guard)")


def test_run_no_state_catches_up():
    # When cron-runner-state.json is absent (fresh install or reinstall),
    # a daily entry whose fire-minute is within MAX_CATCHUP_SECONDS must
    # still emit on the first tick — not silently drop.
    import json
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        cr.TASKS_DIR = root / "tasks"
        cr.CRONS_FILE = root / "crons.json"
        cr.STATE_FILE = root / "state" / "cron-runner-state.json"
        # "now" is 10 minutes after the scheduled 06:00 fire.
        now = _epoch(2026, 7, 2, 6, 10)
        cr.CRONS_FILE.write_text(json.dumps([
            {"name": "daily", "cron": "0 6 * * *", "prompt": "brief", "launchd": True},
        ]))
        _mark_core_alive(root, now)
        # No state file → first run; must catch up within MAX_CATCHUP_SECONDS.
        emitted = cr.run(now_epoch=now)
        check(emitted == ["daily"], "no-state first run catches up the missed daily cron")


def test_run_entry_added_to_a_ticking_runner_baselines_instead_of_catching_up():
    # A new entry fired a slot from before it existed; 07:30 keeps the
    # 07:00 slot inside the lateness budget, which would otherwise drop it.
    import json
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        cr.TASKS_DIR = root / "tasks"
        cr.CRONS_FILE = root / "crons.json"
        cr.STATE_FILE = root / "state" / "cron-runner-state.json"
        added = _epoch(2026, 10, 10, 7, 30)
        cr.CRONS_FILE.write_text(json.dumps([
            {"name": "digest", "cron": "0 6 * * *", "prompt": "x", "launchd": True},
            {"name": "readiness-morning", "cron": "0 7 * * *", "prompt": "y", "launchd": True},
        ]))
        cr.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        cr.STATE_FILE.write_text(json.dumps({"digest": added - 60}))
        _mark_core_alive(root, added)
        check(cr.run(now_epoch=added) == [], "a newly added entry does not fire a slot before it existed")
        state = json.loads(cr.STATE_FILE.read_text())
        check(state.get("readiness-morning") == added, "the new entry's baseline is the tick that first saw it")

        # Its next real slot still fires.
        tomorrow = _epoch(2026, 10, 11, 7, 0)
        _mark_core_alive(root, tomorrow)
        check("readiness-morning" in cr.run(now_epoch=tomorrow), "the first slot after the baseline fires")


def test_run_shell_command_entry_added_to_a_ticking_runner_does_not_launch():
    # shell_command entries skip the lateness budget, so any slot in the last day fired.
    import contextlib
    import io
    import json
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        original_repo_root = cr.REPO_ROOT
        _point_runner_at(root)
        try:
            now = _epoch(2026, 10, 10, 8, 15)
            cr.CRONS_FILE.write_text(json.dumps([
                {"name": "mechanical", "cron": "0 7 * * *", "shell_command": "true", "launchd": True},
            ]))
            cr.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            cr.STATE_FILE.write_text(json.dumps({}))
            with contextlib.redirect_stdout(io.StringIO()):
                emitted = cr.run(now_epoch=now)
            check(emitted == [], "a newly added shell job is not launched for a slot before it existed")
        finally:
            cr.REPO_ROOT = original_repo_root


def test_run_does_not_queue_for_dead_core_and_recovers_recent_slot():
    import json
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        cr.TASKS_DIR = root / "tasks"
        cr.CRONS_FILE = root / "crons.json"
        cr.STATE_FILE = root / "state" / "cron-runner-state.json"
        cr.CORE_ALIVE_FILE = root / "state" / "cores" / "test.alive"
        now = _epoch(2026, 7, 2, 6, 2)
        cr.CRONS_FILE.write_text(json.dumps([
            {"name": "digest", "cron": "2 6 * * *", "prompt": "x", "launchd": True},
        ]))
        cr.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        prior = _epoch(2026, 7, 2, 6, 1)
        cr.STATE_FILE.write_text(json.dumps({"digest": prior}))

        emitted = cr.run(now_epoch=now)
        check(emitted == [], "dead core receives no cron task")
        check(not cr.TASKS_DIR.exists(), "dead core leaves no queued task file")
        check(
            json.loads(cr.STATE_FILE.read_text())["digest"] == prior,
            "dead-core tick preserves boundary for short catch-up",
        )

        _mark_core_alive(root, now + 60)
        emitted = cr.run(now_epoch=now + 60)
        check(emitted == ["digest"], "recent missed slot recovers after core returns")


def test_run_drops_stale_catchup_slot():
    import io
    import json
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        cr.TASKS_DIR = root / "tasks"
        cr.CRONS_FILE = root / "crons.json"
        cr.STATE_FILE = root / "state" / "cron-runner-state.json"
        fire = _epoch(2026, 7, 2, 6, 0)
        # Past THIS job's budget, not a flat constant: the budget scales with the
        # period, so hard-coding the floor stops exercising the drop path.
        now = fire + cr.emit_lateness_budget("0 6 * * *", fire) + 60
        cr.CRONS_FILE.write_text(json.dumps([
            {"name": "briefing", "cron": "0 6 * * *", "prompt": "x", "launchd": True},
        ]))
        cr.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        cr.STATE_FILE.write_text(json.dumps({"briefing": fire - 60}))
        _mark_core_alive(root, now)
        stderr = io.StringIO()
        import contextlib
        with contextlib.redirect_stderr(stderr):
            emitted = cr.run(now_epoch=now)
        check(emitted == [], "stale catch-up slot is not emitted")
        check("dropping stale slot for briefing" in stderr.getvalue(),
              "stale drop is observable")
        check(not cr.TASKS_DIR.exists(), "stale slot leaves no task file")


def test_drop_line_is_timestamped():
    """A drop is the ONLY record that a slot was skipped, so it must be datable.

    The log carried no timestamps, so drops could be counted but never correlated
    with a sleep window or attributed to a day — the gap #2754 and #3232 both hit.
    """
    import contextlib
    import io
    import json
    import re
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        cr.TASKS_DIR = root / "tasks"
        cr.CRONS_FILE = root / "crons.json"
        cr.STATE_FILE = root / "state" / "cron-runner-state.json"
        fire = _epoch(2026, 7, 2, 6, 0)
        # Past THIS job's budget, not a flat constant: the budget scales with the
        # period, so hard-coding the floor stops exercising the drop path.
        now = fire + cr.emit_lateness_budget("0 6 * * *", fire) + 60
        cr.CRONS_FILE.write_text(json.dumps([
            {"name": "briefing", "cron": "0 6 * * *", "prompt": "x", "launchd": True},
        ]))
        cr.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        cr.STATE_FILE.write_text(json.dumps({"briefing": fire - 60}))
        _mark_core_alive(root, now)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            cr.run(now_epoch=now)
        line = stderr.getvalue()
        check(re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z cron-runner: dropping",
                       line),
              f"drop line starts with an ISO-8601 UTC stamp, got: {line[:60]!r}")
        # The stamp is a PREFIX, not a replacement: the existing substring
        # assertion above must keep passing.
        check("dropping stale slot for briefing" in line,
              "stamping preserves the searchable message")


def _wait_for(pred, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.1)
    return pred()


def _point_runner_at(root: Path) -> None:
    cr.TASKS_DIR = root / "tasks"
    cr.CRONS_FILE = root / "crons.json"
    cr.STATE_FILE = root / "state" / "cron-runner-state.json"
    cr.REPO_ROOT = root
    cr.CORE_ALIVE_FILE = root / "state" / "cores" / "absent.alive"


def test_run_executes_shell_command_without_core_or_task_file():
    """A shell job runs with no core heartbeat, emits no task, and its output
    and non-zero exit land in its own log."""
    import contextlib
    import io
    import json
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        original_repo_root = cr.REPO_ROOT
        _point_runner_at(root)
        try:
            fire = _epoch(2026, 7, 2, 6, 2)
            cr.CRONS_FILE.write_text(json.dumps([
                {
                    "name": "mechanical",
                    "cron": "2 6 * * *",
                    "shell_command": (
                        "python3 -c \"from pathlib import Path; import sys; "
                        "Path('shell-marker').write_text('ok'); print('stdout-ok'); "
                        "print('stderr-ok', file=sys.stderr); sys.exit(3)\""
                    ),
                    "prompt": "must not become an agent turn",
                    "launchd": True,
                },
            ]))
            cr.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            cr.STATE_FILE.write_text(json.dumps({"mechanical": fire - 60}))
            with contextlib.redirect_stdout(io.StringIO()):
                emitted = cr.run(now_epoch=fire)

            check(emitted == ["mechanical"], "shell command is recorded as launched")
            log_path = cr._shell_log_path("mechanical")
            check(_wait_for(lambda: log_path.exists() and "exit_code=" in log_path.read_text()),
                  "shell job writes its own per-job log")
            check((root / "shell-marker").read_text() == "ok", "shell command runs from repo root")
            check(not cr.TASKS_DIR.exists(), "shell command does not emit an agent task")
            log = log_path.read_text()
            check("exit_code=3" in log and "stdout-ok" in log and "stderr-ok" in log,
                  "non-zero exit, stdout and stderr are persisted in the job log")
        finally:
            cr.REPO_ROOT = original_repo_root


def test_run_does_not_wait_for_a_long_shell_job():
    """A long mechanical job must not hold the tick (and its state lock), or
    every other launchd cron waits behind it."""
    import contextlib
    import io
    import json
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        original_repo_root = cr.REPO_ROOT
        _point_runner_at(root)
        try:
            fire = _epoch(2026, 7, 2, 6, 2)
            _mark_core_alive(root, fire)
            cr.CRONS_FILE.write_text(json.dumps([
                {"name": "slow", "cron": "2 6 * * *", "launchd": True,
                 "shell_command": "sleep 4; echo done > slow-marker"},
                {"name": "digest", "cron": "2 6 * * *", "launchd": True, "prompt": "x"},
            ]))
            cr.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            cr.STATE_FILE.write_text(json.dumps({"slow": fire - 60, "digest": fire - 60}))
            started = time.monotonic()
            with contextlib.redirect_stdout(io.StringIO()):
                emitted = cr.run(now_epoch=fire)
            elapsed = time.monotonic() - started
            check(elapsed < 2.0, f"tick returns while the shell job still runs ({elapsed:.2f}s)")
            check(sorted(emitted) == ["digest", "slow"], "both entries fire in the same tick")
            check(not (root / "slow-marker").exists(), "shell job was still running at tick end")
            check(len(list(cr.TASKS_DIR.glob("task-cron-digest-*.txt"))) == 1,
                  "the prompt entry is emitted without waiting for the shell job")
            check(not list(cr.TASKS_DIR.glob("task-cron-slow-*.txt")),
                  "the shell job never becomes a task for the core")
            slow_log = cr._shell_log_path("slow")
            check(_wait_for(lambda: slow_log.exists() and "exit_code=0" in slow_log.read_text()),
                  "the detached shell job completes on its own")
        finally:
            cr.REPO_ROOT = original_repo_root


def test_overlapping_fire_is_skipped():
    """A fire that lands while the previous run still holds the job lock is
    skipped and logged, never stacked."""
    import contextlib
    import io
    import json
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        original_repo_root = cr.REPO_ROOT
        _point_runner_at(root)
        try:
            first = _epoch(2026, 7, 2, 6, 2)
            cr.CRONS_FILE.write_text(json.dumps([
                {"name": "every-minute", "cron": "* * * * *", "launchd": True,
                 "shell_command": "echo run >> runs.txt; sleep 4"},
            ]))
            cr.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            cr.STATE_FILE.write_text(json.dumps({"every-minute": first - 60}))
            runs = root / "runs.txt"
            with contextlib.redirect_stdout(io.StringIO()):
                cr.run(now_epoch=first)
                check(_wait_for(runs.exists, 10), "first fire starts")
                cr.run(now_epoch=first + 60)
            log_path = cr._shell_log_path("every-minute")
            check(_wait_for(lambda: log_path.exists() and "skipped" in log_path.read_text(), 10),
                  "overlapping fire is logged as skipped")
            check(_wait_for(lambda: "exit_code=0" in log_path.read_text()),
                  "first run still completes")
            check(runs.read_text().count("run") == 1, "the overlapping fire did not run the command")
        finally:
            cr.REPO_ROOT = original_repo_root


def test_names_sharing_a_slug_get_separate_locks_and_logs():
    """Distinct configured names must never share a lock or log, even when the
    slug collapses them (punctuation, or a non-Latin name)."""
    import contextlib
    import io
    import json
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        original_repo_root = cr.REPO_ROOT
        _point_runner_at(root)
        try:
            fire = _epoch(2026, 7, 2, 6, 2)
            names = ["inbox triage", "inbox-triage", "\u6536\u4ef6\u7bb1", "\u6574\u7406"]
            cr.CRONS_FILE.write_text(json.dumps([
                {"name": n, "cron": "2 6 * * *", "launchd": True,
                 "shell_command": f"sleep 2; echo ran >> done-{i}.txt"}
                for i, n in enumerate(names)
            ]))
            cr.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            cr.STATE_FILE.write_text(json.dumps({n: fire - 60 for n in names}))
            check(len({cr._shell_lock_path(n) for n in names}) == len(names),
                  "each distinct name has its own lock path")
            check(len({cr._shell_log_path(n) for n in names}) == len(names),
                  "each distinct name has its own log path")
            with contextlib.redirect_stdout(io.StringIO()):
                emitted = cr.run(now_epoch=fire)
            check(sorted(emitted) == sorted(names), "all four entries fire")
            logs = sorted({cr._shell_log_path(n) for n in names})
            check(_wait_for(lambda: all(p.exists() and "exit_code=0" in p.read_text()
                                        for p in logs), 15),
                  "every job finishes and logs its exit")
            check(all((root / f"done-{i}.txt").exists() for i in range(len(names))),
                  "every job's command ran")
            check(not any("skipped" in p.read_text() for p in logs if p.exists()),
                  "no job was skipped by another job's lock")
        finally:
            cr.REPO_ROOT = original_repo_root


def test_held_job_lock_skips_the_fire_in_process():
    """The lock-held branch of _run_shell_job: returns None, logs the skip,
    and never runs the command."""
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        original = (cr.STATE_FILE, cr.REPO_ROOT)
        cr.STATE_FILE = root / "state" / "cron-runner-state.json"
        cr.REPO_ROOT = root
        try:
            lock = cr._shell_lock_path("busy")
            check(cr._shell_job_key("busy") in lock.name, "lock path is keyed by _shell_job_key")
            lock.parent.mkdir(parents=True, exist_ok=True)
            holder = os.open(str(lock), os.O_CREAT | os.O_RDWR, 0o644)
            # flock is per open file description, so a second open in this
            # process contends with the held one exactly as another process would.
            cr.lock_fd(holder)
            try:
                rc = cr._run_shell_job("busy", "echo ran > ran.txt", 5)
            finally:
                cr.unlock_fd(holder)
                os.close(holder)
            check(rc is None, f"held lock returns None (got {rc!r})")
            check(not (root / "ran.txt").exists(), "the command never ran")
            check("skipped: previous run still in progress"
                  in cr._shell_log_path("busy").read_text(), "the skip is logged")
        finally:
            cr.STATE_FILE, cr.REPO_ROOT = original


def test_failed_launch_is_logged_and_not_counted():
    """run() survives a launch failure, does not count the job, and logs it."""
    import contextlib
    import io
    import json
    import unittest.mock as _m
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        original_repo_root = cr.REPO_ROOT
        _point_runner_at(root)
        try:
            fire = _epoch(2026, 7, 2, 6, 2)
            cr.CRONS_FILE.write_text(json.dumps([
                {"name": "unlaunchable", "cron": "2 6 * * *", "launchd": True,
                 "shell_command": "true"},
            ]))
            cr.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            cr.STATE_FILE.write_text(json.dumps({"unlaunchable": fire - 60}))
            err = io.StringIO()
            with _m.patch.object(cr.subprocess, "Popen", side_effect=OSError(24, "too many")), \
                 contextlib.redirect_stderr(err):
                emitted = cr.run(now_epoch=fire)
            check(emitted == [], f"failed launch is not counted (got {emitted})")
            check("launch failed" in err.getvalue(), "failure is reported on stderr")
            check("launch failed" in cr._shell_log_path("unlaunchable").read_text(),
                  "failure is recorded in the job log")
            check(not cr.TASKS_DIR.exists(), "no task is emitted as a fallback")
        finally:
            cr.REPO_ROOT = original_repo_root


def test_dash_leading_name_survives_the_child_argv():
    """A configured name starting with '-' must not be parsed as an option."""
    import contextlib
    import io
    import json
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        original_repo_root = cr.REPO_ROOT
        _point_runner_at(root)
        try:
            fire = _epoch(2026, 7, 2, 6, 2)
            name = "--weird-name"
            cr.CRONS_FILE.write_text(json.dumps([
                {"name": name, "cron": "2 6 * * *", "launchd": True,
                 "shell_command": "echo ran > dash.txt"},
            ]))
            cr.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            cr.STATE_FILE.write_text(json.dumps({name: fire - 60}))
            with contextlib.redirect_stdout(io.StringIO()):
                cr.run(now_epoch=fire)
            log = cr._shell_log_path(name)
            check(_wait_for(lambda: log.exists() and "exit_code=0" in log.read_text(), 15),
                  "dash-leading name runs and logs under its own key")
            check((root / "dash.txt").exists(), "dash-leading name's command ran")
        finally:
            cr.REPO_ROOT = original_repo_root


def test_shell_job_child_enforces_timeout():
    """The detached child applies the per-entry timeout and logs the kill."""
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        original = (cr.STATE_FILE, cr.REPO_ROOT)
        try:
            started = time.monotonic()
            rc = cr._shell_job_main([
                "--name", "hung", "--timeout", "1",
                "--state-file", str(root / "state" / "cron-runner-state.json"),
                "--cwd", str(root), "--", "sleep 30",
            ])
            elapsed = time.monotonic() - started
            check(rc == 124, f"timed-out job exits 124 (got {rc})")
            check(elapsed < 15, f"timeout is enforced ({elapsed:.1f}s)")
            log = cr._shell_log_path("hung").read_text()
            check("exit_code=124" in log and "exceeded 1s" in log,
                  "timeout is recorded in the job log")
            lock = cr._shell_lock_path("hung")
            fd = os.open(str(lock), os.O_RDWR)
            try:
                cr.lock_fd(fd, blocking=False)
                cr.unlock_fd(fd)
                check(True, "job lock is released after the timeout")
            except OSError:
                check(False, "job lock is released after the timeout")
            finally:
                os.close(fd)
        finally:
            cr.STATE_FILE, cr.REPO_ROOT = original


def test_run_acquires_shared_state_lock():
    """run() must take the shared state lock around its read-modify-write, so a
    concurrent Codex reconciler can neither clobber the tick's state write-back
    nor have its just-seeded migration boundary dropped. Proven by holding the
    same lock and observing run() block until it is released."""
    import json
    import threading
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        cr.TASKS_DIR = root / "tasks"
        cr.CRONS_FILE = root / "crons.json"
        cr.STATE_FILE = root / "state" / "cron-runner-state.json"
        cr.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        cr.CRONS_FILE.write_text(json.dumps([
            {"name": "digest", "cron": "2 6 * * *", "prompt": "x", "launchd": True},
        ]))
        now = _epoch(2026, 7, 2, 6, 2)
        _mark_core_alive(root, now)
        completed = threading.Event()

        def tick():
            cr.run(now_epoch=now)
            completed.set()

        # Hold the shared lock; run() must block before it can read/write state.
        with cr._state_lock(cr.STATE_FILE):
            worker = threading.Thread(target=tick)
            worker.start()
            check(not completed.wait(0.3),
                  "run() blocks while the shared state lock is held")
        worker.join(2)
        check(completed.is_set(), "run() completes once the shared lock is released")
        # And the tick still did its job once unblocked.
        files = list(cr.TASKS_DIR.glob("task-cron-*.txt"))
        check(len(files) == 1, "run() emits the due entry after acquiring the lock")


def test_emit_task_stamps_the_hmac_envelope():
    """#3014's writer census lists cron-runner as unstamped. It writes with a
    bare `path.write_text`, so it needs an edge stamp, not the injected seam."""
    import tempfile
    sys.path.insert(0, str(REPO / "src"))
    from task_envelope import verify_text
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        orig_ws, orig_tasks = cr.WORKSPACE, cr.TASKS_DIR
        try:
            cr.WORKSPACE = root
            cr.TASKS_DIR = root / "tasks"
            cr.TASKS_DIR.mkdir(parents=True)
            path = cr.emit_task("probe", {"prompt": "hello"})
            text = path.read_text()
            check(verify_text(text, root)["verdict"] == "verified",
                  "an emitted cron task verifies against the per-host key")
            check(text.splitlines()[0].startswith("id:"),
                  "the stamp is inserted AFTER id:, so task-last readers see a header")
            check("\ntask:" in text and text.rstrip().endswith("hello"),
                  "task: stays last and the body is unchanged")
            # The key must land beside the tasks it signs, not via a second
            # independent workspace resolution.
            check((root / "state" / "auth" / "task-hmac.key").is_file(),
                  "the key is created under the workspace cron-runner writes to")
        finally:
            cr.WORKSPACE, cr.TASKS_DIR = orig_ws, orig_tasks


def test_emit_task_survives_a_raising_stamper():
    """Fail-open is the contract: a stamping error must cost the stamp, never
    the fire. Without the guard this test loses the task entirely."""
    import tempfile
    sys.path.insert(0, str(REPO / "src"))
    import task_envelope
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        orig_ws, orig_tasks = cr.WORKSPACE, cr.TASKS_DIR
        orig_stamp = task_envelope.stamp_text
        def boom(*_a, **_k):
            raise RuntimeError("keychain on fire")
        try:
            task_envelope.stamp_text = boom
            cr.WORKSPACE = root
            cr.TASKS_DIR = root / "tasks"
            cr.TASKS_DIR.mkdir(parents=True)
            path = cr.emit_task("probe", {"prompt": "hello"})
            check(path.is_file(), "the task is still written when stamping raises")
            body = path.read_text()
            check("hello" in body, "the body survives a raising stamper intact")
            check("envelope_hmac:" not in body,
                  "no partial stamp is left behind")
        finally:
            task_envelope.stamp_text = orig_stamp
            cr.WORKSPACE, cr.TASKS_DIR = orig_ws, orig_tasks


def _run_all():
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            print(f"{name}:")
            fn()
    print()
    if _failures:
        print(f"FAILED ({len(_failures)}): " + "; ".join(_failures))
        sys.exit(1)
    print("ALL PASSED")


def test_shell_command_timeout_kills_the_whole_process_tree():
    """An unbounded command would stall the tick that holds the state lock, and
    killing only the shell leaves grandchildren holding the pipes."""
    import tempfile
    import time as _t
    marker = Path(tempfile.mkdtemp()) / "grandchild.pid"
    started = _t.monotonic()
    rc = cr._run_shell_command(
        "probe", f"sleep 120 & echo $! > {marker}; sleep 120", timeout_s=2)
    elapsed = _t.monotonic() - started
    check(rc == 124, "timeout returns 124")
    check(elapsed < 20, "timeout is bounded")
    gpid = int(marker.read_text().strip())
    check(wait_exited(gpid), "grandchild is killed, not just the shell")


def test_shell_command_output_is_bounded():
    """A chatty command must not grow the log without limit."""
    rc = cr._run_shell_command(
        "chatty", "python3 -c \"print('x' * 200000)\"", timeout_s=60)
    log = cr._shell_log_path("chatty").read_text()
    check(rc == 0, "chatty command still succeeds")
    check("[truncated" in log, "output is truncated with a notice")
    check(len(log) < cr.SHELL_OUTPUT_LIMIT * 3, "log stays near the cap")


def test_shell_timeout_override_rejects_unusable_values():
    """A bad per-entry value must fall back to the default, never disable the bound."""
    d = cr.SHELL_COMMAND_TIMEOUT_S
    check(cr._shell_timeout_for({}) == d, "absent -> default")
    check(cr._shell_timeout_for({"shell_timeout_s": 7}) == 7, "valid override honoured")
    check(cr._shell_timeout_for({"shell_timeout_s": 0}) == d, "zero -> default")
    check(cr._shell_timeout_for({"shell_timeout_s": -1}) == d, "negative -> default")
    check(cr._shell_timeout_for({"shell_timeout_s": "60"}) == d, "string -> default")
    check(cr._shell_timeout_for({"shell_timeout_s": True}) == d, "bool -> default")


def test_kill_tree_survives_a_process_that_vanished():
    """getpgid/killpg raise once the process is already reaped; the harness must
    return quietly rather than propagate out of the timeout handler."""
    class _Gone:
        pid = 999999
        def wait(self, timeout=None):
            return 0
    import unittest.mock as _m
    with _m.patch.object(cr.os, "getpgid", side_effect=OSError(3, "no such process")):
        cr._kill_process_tree(_Gone())          # 290-291
    check(True, "vanished process: getpgid OSError is swallowed")
    with _m.patch.object(cr.os, "getpgid", return_value=4242), \
         _m.patch.object(cr.os, "killpg", side_effect=OSError(1, "not permitted")):
        cr._kill_process_tree(_Gone())          # 295-296
    check(True, "killpg OSError is swallowed")


def test_kill_tree_escalates_to_sigkill_when_term_is_ignored():
    """A tree that ignores SIGTERM must still be killed — the loop continues to
    SIGKILL rather than returning after the first signal."""
    import unittest.mock as _m
    sent = []
    class _Stubborn:
        pid = 4242
        def __init__(self):
            self.calls = 0
        def wait(self, timeout=None):
            self.calls += 1
            if self.calls == 1:                 # 300-301: TERM ignored
                raise subprocess.TimeoutExpired("cmd", timeout or 5)
            return 0
    with _m.patch.object(cr.os, "getpgid", return_value=4242), \
         _m.patch.object(cr.os, "killpg", side_effect=lambda g, s: sent.append(s)):
        cr._kill_process_tree(_Stubborn())
    check(sent == [cr.signal.SIGTERM, cr.signal.SIGKILL],
          f"TERM then KILL escalation (sent={sent})")


def test_drain_that_hangs_after_the_kill_still_returns_124():
    """If the post-kill drain also hangs, the runner must not hang with it."""
    import unittest.mock as _m
    class _Hang:
        pid = 4242
        returncode = None
        def communicate(self, timeout=None):
            raise subprocess.TimeoutExpired("cmd", timeout or 1)
    with _m.patch.object(cr.subprocess, "Popen", return_value=_Hang()), \
         _m.patch.object(cr, "_kill_process_tree", lambda p: None):
        rc = cr._run_shell_command("hang", "irrelevant", timeout_s=1)   # 335-336
    check(rc == 124, f"hung drain still returns 124 (got {rc})")


def test_unspawnable_command_is_reported_not_raised():
    """Popen itself can fail (ENOENT/EMFILE); that must become a logged 127."""
    import unittest.mock as _m
    with _m.patch.object(cr.subprocess, "Popen", side_effect=OSError(2, "nope")):
        rc = cr._run_shell_command("bad", "irrelevant", timeout_s=5)    # 341-344
    check(rc == 127, f"unspawnable command returns 127 (got {rc})")
    log = cr._shell_log_path("bad").read_text()
    # Not the class name: OSError(2, ...) promotes to FileNotFoundError, so assert
    # on the message that actually has to reach an operator.
    check("nope" in log, "the spawn failure detail is persisted in the log")


def test_malformed_shell_command_is_skipped_and_not_retried():
    """A non-string or blank shell_command must be skipped loudly AND have its
    state advanced, or the runner retries the same bad entry every tick."""
    import contextlib
    import io
    import json
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        original_repo_root = cr.REPO_ROOT
        cr.TASKS_DIR = root / "tasks"
        cr.CRONS_FILE = root / "crons.json"
        cr.STATE_FILE = root / "state" / "cron-runner-state.json"
        cr.REPO_ROOT = root
        try:
            fire = _epoch(2026, 7, 2, 6, 2)
            cr.CRONS_FILE.write_text(json.dumps([
                {"name": "blank", "cron": "2 6 * * *", "shell_command": "   ",
                 "launchd": True},
                {"name": "nonstring", "cron": "2 6 * * *", "shell_command": 123,
                 "launchd": True},
            ]))
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                cr.run(now_epoch=fire)                       # 466, 470-471
            msg = err.getvalue()
            check("shell_command must be a non-empty string" in msg,
                  "malformed shell_command is reported on stderr")
            check(msg.count("shell_command must be a non-empty string") == 2,
                  "both malformed entries are reported")
            state = json.loads(cr.STATE_FILE.read_text())
            check(state.get("blank") == fire and state.get("nonstring") == fire,
                  "state advanced so the bad entry is not retried every tick")
            check(not list((root / "tasks").glob("*.txt")) if (root / "tasks").is_dir() else True,
                  "no task file emitted for a malformed shell entry")
        finally:
            cr.REPO_ROOT = original_repo_root



# A dense schedule must not expand the whole day under run()'s state lock.
# Pin the call bound, not a duration — elapsed time is host-dependent.
def test_dense_schedule_does_not_expand_the_day():
    import time as _t
    calls = {"mk": 0}
    real = _t.mktime
    cr.time.mktime = lambda *a: (calls.__setitem__("mk", calls["mk"] + 1) or real(*a))
    try:
        now = int(real((2026, 6, 15, 14, 37, 0, 0, 0, -1)))
        assert cr.cron_period_seconds("* * * * *", now) == 60
        # one hour is 60 minutes x <=2 epochs, plus the day/noon probes
        assert calls["mk"] < 200, f"expanded the day: {calls['mk']} mktime calls"
    finally:
        cr.time.mktime = real
    print("OK: dense '* * * * *' stays under the per-hour bound")


test_dense_schedule_does_not_expand_the_day()

if __name__ == "__main__":
    _run_all()
