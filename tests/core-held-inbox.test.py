#!/usr/bin/env python3
"""The core's inbox while a limit hold keeps the core from launching (src/core_held_inbox.py).

- While held: each new task is offered to the switch-card intercept once; a usage-limit hold sends
  the account card for the owner's waiting messages (core_quota_notice); nothing is launched.
- Once the hold is lifted the core is launched through start-cli, at most once a minute; a launch
  refused again (75) keeps watching, a launch that starts the core ends the loop.
- start-cli.sh starts the loop on its exit-75 refusal.

Run: python3 tests/core-held-inbox.test.py
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()
REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
import core_held_inbox as chi  # noqa: E402
import core_limit_hold as clh  # noqa: E402


class FakeQuota:
    def __init__(self):
        self.hits = []

    def hit(self, reset="", reset_at=None, tasks=(), credits=False):
        self.hits.append(list(tasks))
        return "quota-card"


class HeldInbox(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.ws = Path(self.td.name)
        (self.ws / "tasks").mkdir()
        (self.ws / "results").mkdir()
        (self.ws / "state").mkdir()
        self.t = time.time()
        self.launches = []
        self.intercepted = []
        self.quota = FakeQuota()
        self.rc = 0

    def tearDown(self):
        self.td.cleanup()

    def hold(self, **kw):
        rec = {"status": "held", "kind": "usage-limit", "started_at": self.t - 60, "until": self.t + 3600,
               "reset_at": self.t + 7200, "reason": "usage limit on haiku", "notice": "n.txt"}
        rec.update(kw)
        (self.ws / "state" / "core-limit-hold.json").write_text(json.dumps(rec))

    def task(self, name, tier="owner"):
        (self.ws / "tasks" / f"{name}.txt").write_text(
            f"id: {name}\ntimestamp: 2099-01-01T00:00:00Z\ntask: hi\naccess_tier: {tier}\n")

    def inbox(self):
        def launch(repo):
            self.launches.append(repo)
            return self.rc
        return chi.HeldInbox(self.ws, REPO, now=lambda: self.t, launch=launch, quota=self.quota,
                             intercept=lambda p: self.intercepted.append(p.name), log=lambda *a: None)

    def test_held_offers_each_task_once_and_cards_the_owner(self):
        self.hold()
        self.task("task-a")
        box = self.inbox()
        self.assertEqual(box.step(), "held")
        self.assertEqual(box.step(), "held")
        self.assertEqual(self.intercepted, ["task-a.txt"])
        self.assertEqual(self.quota.hits[0], ["task-a"])
        self.assertEqual(self.launches, [])

    def test_a_task_whose_card_line_was_not_written_is_offered_again(self):
        # Review on #6877: HELD is not done; the next tick asks again, until it is answered.
        import switch_card_intercept as sci
        self.assertEqual(chi.HELD, sci.HELD)
        self.hold()
        self.task("task-a")
        verdicts = [sci.HELD, sci.ANSWERED]
        box = chi.HeldInbox(self.ws, REPO, now=lambda: self.t, launch=lambda repo: 0, quota=self.quota,
                            intercept=lambda p: self.intercepted.append(p.name) or verdicts.pop(0), log=lambda *a: None)
        for _ in range(3):
            self.assertEqual(box.step(), "held")
        self.assertEqual(self.intercepted, ["task-a.txt", "task-a.txt"])

    def test_a_rate_limit_hold_sends_no_account_card(self):
        self.hold(kind="rate-limit")
        self.task("task-a")
        self.inbox().step()
        self.assertEqual(self.quota.hits, [])

    def test_lifted_launches_once_a_minute_until_up(self):
        self.hold(until=self.t - 1, reset_at=None)
        box = self.inbox()
        self.rc = chi.HOLD_EXIT
        self.assertEqual(box.step(), "held")
        self.assertEqual(box.step(), "waiting")
        self.assertEqual(len(self.launches), 1)
        self.t += chi.LAUNCH_EVERY_S + 1
        self.rc = 0
        self.assertEqual(box.step(), "launched")
        self.assertEqual(len(self.launches), 2)

    def test_no_hold_at_all_launches(self):
        self.assertIsNone(clh.read_hold(self.ws))
        self.assertEqual(self.inbox().step(), "launched")


class SameGateAsTheLauncher(HeldInbox):
    def test_a_hold_on_another_model_family_launches_like_the_launcher_does(self):
        from unittest import mock
        self.hold(model="claude-haiku-4-5")
        self.task("task-a")
        with mock.patch.object(clh, "launch_identity", lambda ws, config_dir=None: ("claude-opus-5-5", None)):
            self.assertIsNone(clh.binding_hold(self.ws, self.t), "the launcher would start the core")
            self.assertEqual(self.inbox().step(), "launched")
        self.assertEqual((self.intercepted, self.quota.hits), ([], []), "no limit card for another model")
        self.assertEqual(len(self.launches), 1)

    def test_a_hold_on_the_same_family_still_holds(self):
        from unittest import mock
        self.hold(model="claude-haiku-4-5")
        self.task("task-a")
        with mock.patch.object(clh, "launch_identity", lambda ws, config_dir=None: ("claude-haiku-4-5", None)):
            self.assertEqual(self.inbox().step(), "held")
        self.assertEqual(self.launches, [])


class Edges(HeldInbox):
    def test_launch_core_returns_start_clis_code_and_one_when_it_cannot_run(self):
        import subprocess
        from unittest import mock
        with mock.patch.object(chi.subprocess, "run", return_value=subprocess.CompletedProcess([], 75)) as run:
            self.assertEqual(chi.launch_core(REPO), 75)
        argv = run.call_args.args[0]
        self.assertEqual(argv[-1], str(REPO / "src" / "agent" / "start-cli.sh"))
        with mock.patch.object(chi.subprocess, "run", side_effect=OSError("no bash")), \
                mock.patch.object(chi, "_log") as log:
            self.assertEqual(chi.launch_core(REPO), 1)
        log.assert_called_once()

    def test_the_defaults_wire_the_quota_card_and_the_switch_intercept(self):
        from unittest import mock
        box = chi.HeldInbox(self.ws, REPO, launch=lambda r: 0, log=lambda *a: None)
        self.assertEqual(box.quota.runtime, "claude")
        with mock.patch("switch_card_intercept.intercept", return_value="no") as intercept:
            box.intercept(self.ws / "tasks" / "task-a.txt")
        self.assertEqual(intercept.call_args.args[1:3], (self.ws, self.ws / "results"))

    def test_an_unreadable_queue_and_a_failing_intercept_keep_the_tick_going(self):
        from unittest import mock
        self.hold()
        self.task("task-a")
        logged = []
        box = chi.HeldInbox(self.ws, REPO, now=lambda: self.t, launch=lambda r: 0, quota=self.quota,
                            intercept=lambda p: 1 / 0, log=logged.append)
        self.assertEqual(box.step(), "held")
        self.assertIn("task-a.txt: switch card failed (ZeroDivisionError)", logged)
        with mock.patch("task_queue.pending_files", side_effect=OSError):
            self.assertEqual(box.pending(), [])

    def test_a_failed_launch_is_logged_and_kept_watching(self):
        self.rc = 2
        self.assertEqual(self.inbox().step(), "failed")

    def test_main_runs_one_tick_under_the_lock_and_a_second_loop_stands_down(self):
        from unittest import mock
        with mock.patch.object(chi.HeldInbox, "step", return_value="held") as step, \
                mock.patch.object(chi, "_log"):
            self.assertEqual(chi.main(["--workspace", str(self.ws), "--once"]), 0)
            step.assert_called_once()
            held = chi._lock(self.ws)
            try:
                self.assertEqual(chi.main(["--workspace", str(self.ws), "--once"]), 0)
                step.assert_called_once()
            finally:
                held.close()

    def test_main_outlives_a_bad_tick_and_ends_once_the_core_is_up(self):
        from unittest import mock
        ticks = iter([RuntimeError("bad tick"), "launched"])

        def step(_self):
            got = next(ticks)
            if isinstance(got, Exception):
                raise got
            return got
        with mock.patch.object(chi.HeldInbox, "step", step), mock.patch.object(chi, "_log") as log, \
                mock.patch.object(chi.time, "sleep") as sleep, \
                mock.patch("workspace_default.resolve_workspace", return_value=str(self.ws)):
            self.assertEqual(chi.main([]), 0)
        sleep.assert_called_once()
        self.assertTrue(any("tick failed:" in c.args for c in log.call_args_list))

    def test_watching_says_whether_a_loop_holds_the_inbox(self):
        self.assertFalse(chi.watching(self.ws))
        held = chi._lock(self.ws)
        try:
            self.assertTrue(chi.watching(self.ws))
        finally:
            held.close()
        self.assertFalse(chi.watching(self.ws))
        self.assertIsNotNone(chi._lock(self.ws), "a probe leaves the lock free for the next loop")


class HandOver(HeldInbox):
    """An owner's runtime switch holds the inbox's launch while it lifts the hold and restarts the core,
    then hands it back: the loops end when its core came up, and serve the hold again when not."""

    def request(self):
        return self.ws.joinpath(*chi.STAND_DOWN)

    def test_while_the_launch_is_held_elsewhere_a_lifted_hold_is_not_launched_from_here(self):
        box, reserved = self.inbox(), chi.reserve_launch(self.ws)
        self.assertEqual((box.step(), self.launches), ("reserved", []))
        reserved.close()
        self.assertEqual((box.step(), self.launches), ("launched", [REPO]))
        free = chi.reserve_launch(self.ws)
        self.assertIsNotNone(free, "a loop holds the launch only while it launches")
        free.close()

    def test_a_held_loop_goes_on_serving_while_the_launch_is_held_elsewhere(self):
        self.hold()
        self.task("task-a")
        reserved = chi.reserve_launch(self.ws)
        self.addCleanup(reserved.close)
        self.assertEqual(self.inbox().step(), "held")
        self.assertEqual(self.intercepted, ["task-a.txt"])

    def test_reserving_waits_for_a_loop_mid_launch_and_gives_up_in_time(self):
        launching = chi._lock(self.ws, chi.LAUNCH)
        clock, slept = [self.t], []

        def sleep(s):
            slept.append(s)
            clock[0] += s
        self.assertIsNone(chi.reserve_launch(self.ws, 5, sleep=sleep, clock=lambda: clock[0]))
        self.assertEqual(sum(slept), 5)
        launching.close()
        got = chi.reserve_launch(self.ws, 5, sleep=lambda s: self.fail("free: no wait"), clock=lambda: clock[0])
        self.assertIsNotNone(got)
        got.close()

    def test_a_request_is_for_loops_made_before_it_only(self):
        self.hold(status="cleared")
        made_before = self.inbox()
        chi.stand_down(self.ws, clock=lambda: self.t + 5)
        self.t += 10
        self.assertEqual((self.inbox().step(), self.launches), ("launched", [REPO]))
        self.assertTrue(self.request().exists(), "a later loop leaves it for the one it was meant for")
        self.assertEqual(made_before.step(), "stood-down")

    def test_a_loop_running_when_asked_ends_at_its_next_tick_without_acting(self):
        self.hold(status="cleared")
        self.task("task-a")
        box, held = self.inbox(), chi._lock(self.ws)
        self.addCleanup(held.close)
        chi.stand_down(self.ws, clock=lambda: self.t)
        self.assertEqual(box.step(), "stood-down")
        self.assertEqual((self.intercepted, self.quota.hits, self.launches), ([], [], []))
        self.assertFalse(self.request().exists())

    def test_a_hold_binding_again_before_the_loop_reads_the_request_keeps_it_serving(self):
        # A newer hold's own watcher exits on this loop's lock, so this loop must not leave it.
        box, held = self.inbox(), chi._lock(self.ws)
        self.addCleanup(held.close)
        chi.stand_down(self.ws, clock=lambda: self.t)
        self.hold(started_at=self.t + 1)
        self.assertEqual(box.step(), "held")
        self.assertFalse(self.request().exists(), "taken: the core it was asked for is not the one held now")
        self.hold(status="cleared")
        self.assertEqual((box.step(), self.launches), ("launched", [REPO]))

    def test_a_loop_asked_while_it_waited_for_the_launch_stands_down_without_launching(self):
        box, real = self.inbox(), chi.reserve_launch

        def reserve_launch(ws, wait_s=0.0, **kw):
            self.request().write_text(json.dumps({"at": self.t}))   # asked as the launch is handed back
            return real(ws, wait_s, **kw)
        from unittest import mock
        with mock.patch.object(chi, "reserve_launch", reserve_launch):
            self.assertEqual(box.step(), "stood-down")
        self.assertEqual(self.launches, [])

    def test_a_hold_set_while_the_loop_waited_for_the_launch_keeps_it_serving(self):
        # The request and a fresh refusal's hold can both land between the loop's first read
        # and its launch; that hold's own watcher exits on this loop's lock.
        box, real = self.inbox(), chi.reserve_launch

        def reserve_launch(ws, wait_s=0.0, **kw):
            self.request().write_text(json.dumps({"at": self.t}))
            self.hold(started_at=self.t + 1)
            return real(ws, wait_s, **kw)
        from unittest import mock
        with mock.patch.object(chi, "reserve_launch", reserve_launch):
            self.assertEqual(box.step(), "held")
        self.assertEqual(self.launches, [])
        self.assertFalse(self.request().exists())
        self.assertEqual(box.step(), "held")

    def test_a_request_landing_after_a_stale_read_of_the_hold_still_ends_the_loop(self):
        # The switch can clear the hold and ask the loop to end between the loop's read of the hold and
        # its taking the request; the request is judged by a fresh read, never that stale one.
        self.hold()
        box, real, reads = self.inbox(), chi.HeldInbox.binding, []

        def binding(inbox, at=None):
            found = real(inbox, at)
            if not reads:
                self.hold(status="cleared")
                self.request().write_text(json.dumps({"at": self.t}))
            reads.append(found)
            return found
        from unittest import mock
        states = []
        with mock.patch.object(chi.HeldInbox, "binding", binding):
            while len(states) < 3 and states[-1:] not in (["stood-down"], ["launched"]):
                states.append(box.step())
        self.assertEqual((states[-1], self.launches), ("stood-down", []), states)

    def test_a_loop_claiming_the_inbox_while_a_switch_probes_it_is_still_current(self):
        # The probe holds CURRENT for an instant; a loop claiming then must not come up without it.
        probe, slept = chi._lock(self.ws, chi.CURRENT), []

        def sleep(s):
            slept.append(s)
            probe.close()
        got = chi.claim_inbox(self.ws, sleep=sleep)
        self.addCleanup(got.close)
        self.assertIsNotNone(got.current)
        self.assertEqual(len(slept), 1)
        self.assertFalse(chi.older_loop_watching(self.ws))

    def test_a_loop_holding_only_the_inbox_lock_is_an_older_one(self):
        older = chi._lock(self.ws)
        self.addCleanup(older.close)
        self.assertTrue(chi.older_loop_watching(self.ws))
        older.close()
        current = chi.claim_inbox(self.ws)
        self.addCleanup(current.close)
        self.assertFalse(chi.older_loop_watching(self.ws))

    def test_a_request_from_before_the_loop_started_is_not_for_it(self):
        self.hold()
        self.request().write_text(json.dumps({"at": self.t - 10}))
        self.assertEqual(self.inbox().step(), "held")
        self.assertTrue(self.request().exists())

    def test_a_hold_set_as_the_loop_stands_down_is_served_by_it(self):
        # A fresh refusal's own watcher exits while this loop still holds the lock, so the loop
        # reads the hold again once it has let the lock go.
        from unittest import mock
        steps, probes = [], []

        def step(box):
            steps.append(box)
            if len(steps) == 1:
                self.hold()
                probes.append(chi._lock(self.ws))
            else:
                self.hold(status="cleared")
            return "stood-down"
        with mock.patch.object(chi.HeldInbox, "step", step), mock.patch.object(chi, "_log"), \
                mock.patch.object(chi.time, "sleep"):
            self.assertEqual(chi.main(["--workspace", str(self.ws), "--repo", str(REPO)]), 0)
        self.assertEqual((len(steps), probes), (2, [None]), "served the hold its own watcher could not")
        self.assertFalse(chi.watching(self.ws))

    def test_a_request_posted_as_the_loop_claims_the_inbox_is_for_it(self):
        # The loop's start is dated before its claim, so a request made in between reads as newer.
        from unittest import mock
        self.hold(status="cleared")
        real, launched = chi.claim_inbox, []

        def claim_inbox(ws, **kw):
            got = real(ws, **kw)
            self.request().write_text(json.dumps({"at": time.time()}))
            return got
        with mock.patch.object(chi, "claim_inbox", claim_inbox), mock.patch.object(chi, "_log"), \
                mock.patch.object(chi, "launch_core", lambda repo: launched.append(repo) or 0), \
                mock.patch.object(chi.time, "sleep"):
            self.assertEqual(chi.main(["--workspace", str(self.ws), "--repo", str(REPO)]), 0)
        self.assertEqual(launched, [])
        self.assertFalse(self.request().exists())

    def test_main_ends_when_the_loop_stands_down(self):
        from unittest import mock
        # No hold binds; read without the launch seat's subprocess, whose wait polls the patched sleep.
        with mock.patch.object(chi.HeldInbox, "step", return_value="stood-down"), mock.patch.object(chi, "_log"), \
                mock.patch.object(chi.HeldInbox, "binding", return_value=None), \
                mock.patch.object(chi.time, "sleep") as sleep:
            self.assertEqual(chi.main(["--workspace", str(self.ws)]), 0)
        sleep.assert_not_called()


class Launcher(unittest.TestCase):
    def test_start_cli_starts_it_on_a_held_refusal(self):
        src = (REPO / "src" / "agent" / "claude" / "cli" / "start-cli.sh").read_text()
        at = src.index("src/core_held_inbox.py\" --repo")
        block = src[src.rindex('if [ "$_hold_rc" = 75 ]', 0, at):src.index("exit 75", at)]
        self.assertIn("nohup", block)


if __name__ == "__main__":
    unittest.main()
