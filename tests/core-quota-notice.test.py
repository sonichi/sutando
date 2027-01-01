#!/usr/bin/env python3
"""The core's quota notice (src/core_quota_notice.py) and the Claude Code core monitor's use of it.

- One account card per limit episode, kept in state/core-quota-card.json across restarts; a card
  that was not posted is tried again no sooner than RETRY_S; a cleared limit, or a reset time that
  has passed, makes the next limit a new card.
- The card is sent by the injected account card command (`post --owner-dm --lead`), owner DM only.
- The monitor (src/core-input-watch.py limit_reply_step) sends it for the core's usage-limit
  screen, with the reset time from the banner's own line, and clears it once the pane shows the core
  working again; a worker seat and a Codex pane send none.

Run: python3 tests/core-quota-notice.test.py
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

import core_limit_hold as clh  # noqa: E402
import core_quota_notice as cqn  # noqa: E402

_spec = importlib.util.spec_from_file_location("ciw_quota_notice", str(REPO / "src" / "core-input-watch.py"))
M = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(M)

FOOTER = "────────\n❯ \n────────\n  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents"
USAGE_LIMIT = "❯ task-1\n  ⎿  You've hit your usage limit · resets 3pm\n✻ Cooked for 1s\n" + FOOTER
WORKED = "❯ task-9\n● Done: the summary is in the room.\n✻ Worked for 2m 14s · done 4:05 PM\n" + FOOTER
SETTLED = ("blocked-human", "turn-rejected", "You've hit your usage limit · resets 3pm")
RUNNING = ("running", None, None)


class Base(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ws = Path(td.name)
        for d in ("state", "tasks", "results"):
            (self.ws / d).mkdir()
        self.now = [1_000_000.0]
        self.cards, self.posted = [], True

    def send(self, text):
        self.cards.append(text)
        return self.posted

    def notice(self, name="Codex"):
        # An account and a model that can be read: without them a stop has no proof of its end, and stays.
        return cqn.QuotaNotice(self.ws, name, self.send, log=lambda *a: None, now=lambda: self.now[0],
                               signin=lambda: "a" * 16, model=lambda: "opus")

    def record(self):
        return json.loads((self.ws / "state" / "core-quota-card.json").read_text())


class Episode(Base):
    def test_one_card_per_limit_even_across_a_restart(self):
        self.assertEqual(self.notice().hit("3:05 PM"), "quota-card")
        self.now[0] += 3600
        self.assertEqual(self.notice().hit("3:05 PM"), "")
        self.assertEqual(self.cards, ["Codex has reached its usage limit (resets 3:05 PM), so I can't answer "
                                      "until then. Switch to another account to go on now."])

    def test_a_message_waiting_from_a_room_is_told_the_limit_there_once_and_only_one_the_core_would_answer(self):
        import activity_rows
        head = "id: %s\nuser_id: @bob:s.space\nchannel_id: %s\nchannel_kind: %s\nsource_message_id: $e\naccess_tier: %s\n%stask: %s\n"
        tasks = self.ws / "tasks"
        (tasks / "task-room.txt").write_text(head % ("task-room", "!room:s.space", "room", "team", "collaborator: true\n", "hi"))
        (tasks / "task-owner.txt").write_text(head % ("task-owner", "!room:s.space", "room", "owner", "", "hi"))
        # Not told: the owner's DM (the card answers it), a room message the core would not have replied to,
        # and a DM message whose words only look like a room header.
        (tasks / "task-dm.txt").write_text(head % ("task-dm", "!dm:s.space", "dm", "owner", "", "hi"))
        (tasks / "task-team.txt").write_text(head % ("task-team", "!room:s.space", "room", "team", "", "hi"))
        (tasks / "task-forged.txt").write_text(head % ("task-forged", "!dm:s.space", "dm", "owner", "", "hi\nchannel_kind: room"))
        # A mixed queue: the owner's room message a worker holds is that worker's to answer, as the
        # core's own dispatch reads it, and is told nothing by the core's limit.
        (tasks / "task-held.txt").write_text(head % ("task-held", "!room:s.space", "room", "owner", "", "hi"))
        held = self.ws / "deliveries" / "worker-1"
        held.mkdir(parents=True)
        (held / "task-held.txt").write_text("{}")
        from delivery import task_dispatch
        self.assertNotIn("task-held.txt", list(task_dispatch.pending_candidates(
            tasks, self.ws / "results", deliveries_dir=self.ws / "deliveries")), "core dispatch skips it too")
        rows = []
        with mock.patch.object(activity_rows, "append", lambda line, **kw: rows.append((line, kw)) or {}):
            self.assertEqual(self.notice().hit("3:05 PM"), "quota-card")
            self.now[0] += 120
            self.notice().hit("3:05 PM")
        self.assertEqual(sorted(kw["task"]["id"] for _, kw in rows), ["task-owner", "task-room"])
        with mock.patch.object(task_dispatch, "worker_holds", side_effect=task_dispatch.WorkerHoldUnreadable("x")):
            self.assertEqual(cqn.room_tasks(self.ws), {}, "whose it is cannot be told: nobody is told")
        line, kw = next(r for r in rows if r[1]["task"]["id"] == "task-room")
        self.assertEqual(line, "Codex has reached its usage limit (resets 3:05 PM), so I can't answer until then. "
                               "To switch account, message me in our direct message.")
        self.assertEqual((kw["room"], kw["audience"], kw["pid"]), ("!room:s.space", "room", "quota:1000000:task-room:on-hold"))
        self.assertEqual(sorted(self.record()["roomed"]), ["task-owner", "task-room"])
        # A room that cannot be told never stops the card.
        (self.ws / "state" / "core-quota-card.json").unlink()
        with mock.patch.object(activity_rows, "append", side_effect=OSError("ro")):
            self.assertEqual(self.notice().hit("3:05 PM"), "quota-card")
        self.assertNotIn("roomed", self.record())
        with mock.patch("task_queue.pending_files", side_effect=OSError("gone")):
            self.assertEqual(cqn.room_tasks(self.ws), {})
        self.assertFalse(cqn._room_task(tasks / "gone.txt", self.ws))

    def test_the_rooms_words_are_the_local_agents_and_a_limit_with_no_reset_ends_by_itself(self):
        sys.path.insert(0, str(REPO / "packages" / "ag2-sparrow"))
        from ag2_sparrow import quota_notice
        for reset in ("3:05 PM", ""):
            self.assertEqual(cqn.room_words("Codex", reset), quota_notice.room_words("Codex", reset))
        self.assertEqual(cqn.NO_RESET_S, quota_notice.NO_RESET_S)
        at = 1_000_000.0
        self.assertTrue(cqn.in_force({"since": at, "reset_at": at + 60}, at))
        self.assertFalse(cqn.in_force({"since": at, "reset_at": at + 60}, at + 61))
        self.assertTrue(cqn.in_force({"since": at - 10 ** 5, "seen": at}, at + cqn.NO_RESET_S))
        self.assertFalse(cqn.in_force({"since": at}, at + cqn.NO_RESET_S + 1))
        for rec in ({}, [], {"since": at, "why": cqn.SIGNED_OUT}):
            self.assertFalse(cqn.in_force(rec, at))
        self.notice().hit("")
        self.assertEqual(self.record()["seen"], self.now[0])

    def test_no_reset_known_says_so(self):
        self.notice().hit()
        self.assertIn("(it does not say when that resets)", self.cards[0])

    def test_a_card_not_posted_is_tried_again_only_after_the_retry_interval(self):
        self.posted = False
        q = self.notice()
        self.assertEqual(q.hit(), "quota-not-posted")
        self.now[0] += cqn.RETRY_S - 1
        self.assertEqual(q.hit(), "")
        self.now[0] += 2
        self.posted = True
        self.assertEqual(q.hit(), "quota-card")
        self.assertEqual(len(self.cards), 2)
        self.assertTrue(self.record()["told"])

    def test_a_send_that_raises_is_not_posted(self):
        def boom(text):
            raise RuntimeError("no lane")
        q = cqn.QuotaNotice(self.ws, "Codex", boom, log=lambda *a: None, now=lambda: self.now[0])
        self.assertEqual(q.hit(), "quota-not-posted")

    def test_cleared_then_a_new_limit_is_a_new_card(self):
        q = self.notice()
        q.hit()
        self.assertEqual(q.cleared(), "quota-cleared")
        self.assertEqual(q.cleared(), "")
        self.assertEqual(q.hit(), "quota-card")
        self.assertEqual(len(self.cards), 2)

    def test_a_message_that_starts_a_turn_during_the_limit_repeats_nothing(self):
        import activity_rows
        reset, rows, q = self.now[0] + 3000, [], self.notice("Claude Code")
        head = "id: %s\nuser_id: @bob:s.space\nchannel_id: !room:s.space\nchannel_kind: room\nsource_message_id: $e\naccess_tier: owner\ntask: hi\n"
        (self.ws / "tasks" / "task-one.txt").write_text(head % "task-one")
        with mock.patch.object(activity_rows, "append", lambda line, **kw: rows.append(kw["task"]["id"]) or {}):
            self.assertEqual(q.hit("8:30 AM", reset, tasks=["dm-1"]), "quota-card")
            for n in range(3):                  # each room message starts a turn, and the limit refuses it
                self.now[0] += 60
                self.assertEqual(q.cleared(by_screen=True), "quota-cleared")
                self.assertFalse(cqn.in_force(self.record(), self.now[0]), "cleared is not in force")
                self.assertFalse(q.carded())
                self.assertEqual(self.notice("Claude Code").hit("8:30 AM", reset, tasks=["dm-1"]), "", n)
                self.assertTrue(cqn.in_force(self.record(), self.now[0]))
                self.assertTrue(q.carded())
            (self.ws / "tasks" / "task-two.txt").write_text(head % "task-two")
            q.cleared(by_screen=True)
            self.assertEqual(q.hit("8:30 AM", reset, tasks=["dm-1", "dm-2"]), "quota-card-again", "a new message is told")
        self.assertEqual((len(self.cards), rows), (2, ["task-one", "task-two"]))

    def test_the_limit_still_on_screen_right_after_its_reset_is_not_a_new_one(self):
        q, reset = self.notice(), self.now[0] + 600
        q.hit("8:30 AM", reset)
        for off in (599, 600, 602, 3000):
            self.now[0] = 1_000_000.0 + off
            self.assertEqual(q.hit("8:30 AM", reset), "", off)
        q.cleared()                             # a turn was answered: that limit is over
        self.assertEqual(q.hit("1:30 PM", reset + 5 * 3600), "quota-card", "the next window's limit")
        self.assertEqual(len(self.cards), 2)

    def test_the_same_reset_on_another_account_or_runtime_or_after_a_sign_out_is_a_new_card(self):
        on, reset = ["a"], self.now[0] + 3000
        def on_account(name="Claude Code"):
            return cqn.QuotaNotice(self.ws, name, self.send, log=lambda *a: None, now=lambda: self.now[0], signin=lambda: on[0],
                                   model=lambda: "opus")
        q = on_account()
        self.assertEqual(q.hit("8:30 AM", reset), "quota-card")
        q.cleared(by_screen=True)
        on[0] = "b"
        self.assertEqual(q.hit("8:30 AM", reset), "quota-card")
        q.cleared(by_screen=True)
        on[0] = ""                              # an account that cannot be read is taken for the one told
        self.assertEqual(q.hit("8:30 AM", reset), "")
        q.cleared(by_screen=True)
        self.assertEqual(on_account("Codex").hit("8:30 AM", reset), "quota-card")
        self.assertEqual(len(self.cards), 3)
        q = cqn.QuotaNotice(self.ws, "Codex", self.send, log=lambda *a: None, now=lambda: self.now[0],
                            signin=mock.Mock(side_effect=RuntimeError))
        q.cleared(by_screen=True)
        self.assertEqual(q.hit("8:30 AM", reset), "", "a reader that raises stops nothing")
        q.cleared()                             # a turn was answered, but on whose account is not known
        self.assertEqual(q.hit("8:30 AM", reset), "", "a stop of an account never read stays the one told")

    def test_a_reset_time_that_passed_ends_nothing_and_is_not_told_on(self):
        q = self.notice()
        q.hit("4:00 PM", self.now[0] + 600)
        self.now[0] += 300
        self.assertEqual(q.hit(), "")
        self.assertEqual(self.record()["reset"], "4:00 PM", "still ahead: a reading without it forgets nothing")
        self.now[0] += 400
        self.assertEqual(q.hit(), "")
        self.assertEqual(len(self.cards), 1)
        self.assertTrue(cqn.in_force(self.record(), self.now[0]), "still stopped, now with no time known")
        self.assertEqual(q.hit(tasks=["dm-2"]), "quota-card-again")
        self.assertIn("does not say when", self.cards[-1])

    def test_an_estimate_that_moves_is_the_one_told_from_then_on(self):
        q, reset = self.notice(), self.now[0] + 600
        q.hit("4:00 PM", reset)
        q.hit("9:00 PM", reset + 5 * 3600)
        self.assertEqual((self.record()["reset"], self.record()["reset_at"]), ("9:00 PM", reset + 5 * 3600))
        self.assertEqual(q.hit("9:00 PM", reset + 5 * 3600, tasks=["dm-2"]), "quota-card-again")
        self.assertIn("resets 9:00 PM", self.cards[-1])
        self.now[0] = reset + 1                 # past the first estimate, not the one that replaced it
        self.assertTrue(cqn.in_force(self.record(), self.now[0]))


class Words(unittest.TestCase):
    def test_reset_from_text_keeps_only_the_time(self):
        self.assertEqual(cqn.reset_from_text("You've hit your usage limit. Upgrade to Pro or try again at 3:05 PM."),
                         "3:05 PM")
        self.assertEqual(cqn.reset_from_text("try again in 2 days 3 hours or upgrade"), "2 days 3 hours")
        self.assertEqual(cqn.reset_from_text("stream disconnected"), "")

    def test_reset_from_epoch_today_and_another_day(self):
        now = time.mktime((2026, 11, 23, 10, 0, 0, 0, 0, -1))
        self.assertEqual(cqn.reset_from_epoch(time.mktime((2026, 11, 23, 15, 5, 0, 0, 0, -1)), now), "3:05 PM")
        self.assertEqual(cqn.reset_from_epoch(time.mktime((2026, 11, 24, 9, 0, 0, 0, 0, -1)), now), "Nov 24, 9:00 AM")
        self.assertEqual(cqn.reset_from_epoch(None, now), "")


class Sender(Base):
    def test_the_injected_command_posts_to_the_owner_dm_with_the_words_leading(self):
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            return mock.Mock(stdout='{"status": "posted", "event_id": "$e"}\n', returncode=0)
        send = cqn.card_sender(["py", "card.py"], self.ws, log=lambda *a: None, run=run)
        self.assertTrue(send("Codex has reached its usage limit"))
        self.assertEqual(calls, [["py", "card.py", "--workspace", str(self.ws), "post", "--owner-dm", "--retry", "--lead",
                                  "Codex has reached its usage limit"]])

    def test_a_failed_or_hung_command_is_not_posted(self):
        for run in (lambda cmd, **kw: mock.Mock(stdout='{"status": "failed", "why": "no DM"}', returncode=1),
                    lambda cmd, **kw: mock.Mock(stdout="", returncode=1)):
            self.assertFalse(cqn.card_sender(["x"], self.ws, log=lambda *a: None, run=run)("t"))

        def hung(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, 1)
        self.assertFalse(cqn.card_sender(["x"], self.ws, log=lambda *a: None, run=hung)("t"))

    def test_a_close_with_no_answer_is_not_known_and_a_refused_one_is_refused(self):
        def hung(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, 1)
        for want, run in ((None, hung), (None, lambda cmd, **kw: mock.Mock(stdout="", returncode=1)),
                          (None, lambda cmd, **kw: mock.Mock(stdout='{"status": "unknown"}', returncode=3)),
                          (False, lambda cmd, **kw: mock.Mock(stdout='{"status": "failed"}', returncode=1)),
                          (True, lambda cmd, **kw: mock.Mock(stdout='{"status": "posted"}', returncode=0))):
            self.assertIs(cqn.card_sender(["x"], self.ws, log=lambda *a: None, run=run).settle("$e"), want)


class ClaudeCoreMonitor(Base):
    def setUp(self):
        super().setUp()
        for target, name, value in ((clh, "launch_identity", lambda ws, config_dir=None: ("claude-opus-5-5", None)),
                                    (clh, "_spawn_relaunch", lambda *a, **k: None)):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def step(self, settled, pane, runtime="claude", seat=None, quota=None):
        # Ten in the morning today, so the banner's "resets 3pm" is today's 3 PM.
        at = time.mktime(time.localtime()[:3] + (10, 0, 0, 0, 0, -1))
        return M.limit_reply_step(self.ws, settled, settled, pane, runtime, now=at, seat=seat,
                                  retry_cmd=["true"] if seat else None, quota=quota or self.q)

    def test_the_limit_screen_sends_one_card_with_the_banners_reset_then_clears(self):
        self.q = self.notice("Claude Code")
        self.step(SETTLED, USAGE_LIMIT)
        self.step(SETTLED, USAGE_LIMIT)
        self.assertEqual(len(self.cards), 1)
        self.assertTrue(self.cards[0].startswith("Claude Code has reached its usage limit (resets 3:00 PM)"))
        self.step(RUNNING, WORKED)
        self.assertFalse(cqn.in_force(self.record(), 0))
        self.step(SETTLED, USAGE_LIMIT)
        self.assertEqual(len(self.cards), 1, "a turn ran against the same limit: told already")
        self.step(RUNNING, WORKED)
        self.step(("blocked-human", "turn-rejected", "You've hit your usage limit · resets 8pm"),
                  USAGE_LIMIT.replace("3pm", "8pm"))
        self.assertEqual(len(self.cards), 1, "another time given is no proof that it was over")

    def test_a_reset_on_screen_that_moves_or_goes_missing_keeps_the_stop_and_the_recovery_record_names_it(self):
        self.q = self.notice("Claude Code")
        self.step(SETTLED, USAGE_LIMIT)
        stop = cqn.open_stop(self.ws)
        self.assertTrue(stop)
        for worked in (False, True):            # seen again at once, or after one reading of a turn that ran
            for said in (" · resets 8pm", "", " · resets 3pm"):
                if worked:
                    self.step(RUNNING, WORKED)
                line = "You've hit your usage limit" + said
                self.step(("blocked-human", "turn-rejected", line), USAGE_LIMIT.replace(
                    "You've hit your usage limit · resets 3pm", line))
                self.assertEqual((cqn.open_stop(self.ws), len(self.cards)), (stop, 1), (worked, said))

    def test_a_reading_that_shows_nothing_new_is_not_a_recovery(self):
        """Over only on proof from the screen: an empty or unread capture, or the limit's own screen read
        again, leaves the episode as it stands. Nothing else (no clock, no other session's report) ends it."""
        self.q = self.notice("Claude Code")
        self.step(SETTLED, USAGE_LIMIT)
        told = self.record()
        for settled, pane in ((RUNNING, ""), (RUNNING, "   \n"), (RUNNING, None), (("unknown", None, None), ""),
                              (SETTLED, USAGE_LIMIT)):
            self.step(settled, pane)
            now = self.record()
            self.assertEqual((now.get("since"), now.get("stop"), bool(now.get("told"))),
                             (told["since"], told["stop"], True), (settled, pane))
            self.assertTrue(cqn.in_force(now, 0))
        self.step(RUNNING, WORKED)                      # the core is seen working again
        self.assertFalse(cqn.in_force(self.record(), 0))
        back = self.record()["last"]["back"]
        for pane in ("", None, "   \n"):                # and then nothing is read: that confirms nothing
            self.step(RUNNING, pane)
        self.assertEqual((self.record()["last"]["back"], self.record()["last"]["stop"]), (back, told["stop"]))

    def test_around_its_reset_the_limit_on_screen_is_todays_and_told_once(self):
        reset, q = time.mktime(time.localtime()[:3] + (8, 30, 0, 0, 0, -1)), self.notice("Claude Code")
        text = "You've hit your session limit · resets 8:30am"
        for off in (-3600, -1, 0, 2, 600):
            self.now[0] = reset + off
            self.assertEqual(M.limit_reset(text, reset + off), ("8:30 AM", reset), off)
            self.assertEqual(M.quota_step(q, True, text, reset + off), "quota-card" if off == -3600 else "", off)
            self.assertEqual(cqn.in_force(self.record(), reset + off), off < 0)
        self.assertEqual(len(self.cards), 1)

    def test_a_worker_seat_or_a_codex_pane_sends_none(self):
        self.q = self.notice("Claude Code")
        self.step(SETTLED, USAGE_LIMIT, seat="sutando-worker-x")
        self.step(SETTLED, USAGE_LIMIT, runtime="codex")
        self.assertEqual(self.cards, [])

    def test_the_reset_is_read_from_the_banner_line_alone(self):
        words, at = M.limit_reset("resets 9am elsewhere\nYou've hit your usage limit · resets 3pm\n❯ ", 1_000_000.0)
        self.assertIsNotNone(at)
        self.assertEqual(words, cqn.reset_from_epoch(at, 1_000_000.0))
        self.assertEqual(M.limit_reset("You've hit your usage limit\nresets 3pm", 1_000_000.0), ("", None))

    def test_the_launcher_injects_the_account_card_into_the_core_monitor(self):
        text = (REPO / "src" / "agent" / "claude" / "cli" / "start-cli.sh").read_text()
        self.assertIn('--quota-card-script "$REPO/skills/account-switch/scripts/account_card.py"', text)
        self.assertTrue((REPO / "skills" / "account-switch" / "scripts" / "account_card.py").is_file())


class LimitMenuReset(Base):
    def test_the_menus_continue_at_time_is_the_reset_when_the_banner_has_none(self):
        pane = ("You've hit your weekly limit\n  1. Wait here, then continue automatically at Nov 28 at 1pm\n"
                "  2. Switch to usage credits\n")
        words, at = M.limit_reset(pane, 1_000_000.0)
        self.assertIsNotNone(at)
        self.assertEqual(words, cqn.reset_from_epoch(at, 1_000_000.0))
        self.assertIsNotNone(clh.parse_reset("Wait here, then continue automatically at Nov 28 at 1pm", 1_000_000.0))


class UsageCredits(Base):
    """VM 2026-11-24: account-b@example.com hit the plan's weekly limit but had usage credits; the card read as
    "no quota". The card now says how to go on with credits; it never chooses them (they cost money)."""

    PANE = ("You've hit your weekly limit · resets Nov 28 at 1pm (UTC)\n"
            "/rate-limit-options\n"
            "> 1. Stop and wait for limit to reset\n"
            "  2. Wait here, then continue automatically at Nov 28 at 1pm\n"
            "  3. Switch to usage credits\n")

    def test_the_limit_menu_offering_credits_is_seen(self):
        self.assertTrue(cqn.credits_offered(self.PANE))
        self.assertFalse(cqn.credits_offered("You've hit your weekly limit\n  1. Stop and wait for limit to reset\n"))

    def test_the_providers_upgrade_paths_say_overage(self):
        state = self.ws / "state" / "quota-state.json"
        self.assertFalse(cqn.credits_offered("", self.ws), "no record")
        state.write_text(json.dumps({"headers": {"anthropic-ratelimit-unified-upgrade-paths": "overage"}}))
        self.assertTrue(cqn.credits_offered("", self.ws))
        state.write_text(json.dumps({"headers": {"anthropic-ratelimit-unified-upgrade-paths": "plan"}}))
        self.assertFalse(cqn.credits_offered("", self.ws))
        state.write_text("not json")
        self.assertFalse(cqn.credits_offered("", self.ws))

    def test_the_card_says_how_to_use_them_and_only_then(self):
        q = self.notice("Claude Code")
        self.assertEqual(q.hit(*M.limit_reset(self.PANE, self.now[0]), credits=cqn.credits_offered(self.PANE)),
                         "quota-card")
        self.assertIn(cqn.CREDITS_LINE, self.cards[-1])
        self.assertIn("has reached its usage limit", self.cards[-1])
        plain = cqn.words("Codex", "Nov 28, 1:00 PM")
        self.assertNotIn("usage credits", plain)
        self.assertIn(cqn.CREDITS_LINE, cqn.words("Codex", "", credits=True))
        self.assertNotIn("usage credits", cqn.words("Codex", "", why=cqn.SIGNED_OUT, credits=True))


class SignedOut(Base):
    """A signed-out Claude core: the account card (sign-in, no Retry), once, then once per owner message."""

    def send(self, text, signed_out=False):
        self.cards.append((text, signed_out))
        return self.posted

    def owner_task(self, name):
        (self.ws / "tasks" / f"{name}.txt").write_text(f"id: {name}\ntask: hi\naccess_tier: owner\n")

    def test_signed_out_cards_once_then_each_owner_message(self):
        q = self.notice("Claude Code")
        self.assertEqual(M.signed_out_step(q, "blocked-human", "login", "claude"), "quota-card")
        self.assertEqual(M.signed_out_step(q, "blocked-human", "login", "claude"), "")
        self.owner_task("task-hi")
        self.assertEqual(M.signed_out_step(q, "logged-out", None, "claude"), "quota-card-again")
        self.assertEqual(M.signed_out_step(q, "logged-out", None, "claude"), "")
        self.assertEqual(len(self.cards), 2)
        text, signed_out = self.cards[0]
        self.assertTrue(signed_out)
        self.assertTrue(text.startswith("Claude Code is signed out"))
        self.assertTrue(q.carded(cqn.SIGNED_OUT))
        self.assertFalse(q.carded())

    def test_not_signed_out_or_not_claude_sends_none(self):
        q = self.notice("Claude Code")
        self.assertEqual(M.signed_out_step(q, "running", None, "claude"), "")
        self.assertEqual(M.signed_out_step(q, "blocked-human", "usage-limit", "claude"), "")
        self.assertEqual(M.signed_out_step(q, "logged-out", None, "codex"), "")
        self.assertEqual(self.cards, [])

    def test_a_limit_after_signing_out_is_a_new_card(self):
        q = self.notice("Claude Code")
        M.signed_out_step(q, "logged-out", None, "claude")
        q.hit("3 PM")
        self.assertEqual([c[1] for c in self.cards], [True, False])

    def test_the_sender_asks_for_the_signed_out_card(self):
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            return mock.Mock(stdout='{"status": "posted"}\n', returncode=0)
        cqn.card_sender(["py", "card.py"], self.ws, log=lambda *a: None, run=run)("t", signed_out=True)
        self.assertIn("--signed-out", calls[0])
        self.assertNotIn("--retry", calls[0])


CARD_SCRIPT = str(REPO / "skills" / "account-switch" / "scripts" / "account_card.py")


class _RH:
    TMUX_SOCKET = SESSION = None

    def derive(self):
        return {"health": "idle", "signals": {"process": True}}


class PausedNotice(Base):
    """On a Claude Code core a usage-limit pause is told by the account card alone; any other pause,
    or a card that cannot be posted, keeps the paused notice."""

    def setUp(self):
        super().setUp()
        self.out = str(self.ws / "state" / "core-supervisor.json")
        p = mock.patch.object(clh, "launch_identity", lambda ws, config_dir=None: ("claude-opus-5-5", None))
        p.start()
        self.addCleanup(p.stop)

    def tick(self, pane, escalate=False):
        """One real monitor pass (main --once) as the core's own seat, the card's post faked."""
        argv = ["core-input-watch.py", "--socket", "/tmp/x.sock", "--session", "sutando-core", "--out", self.out,
                "--once", "--stable", "1", "--quota-card-script", CARD_SCRIPT]
        if not escalate:
            argv.append("--no-chat-escalation")
        with mock.patch.object(M, "capture_styled", lambda s, sess: pane), \
                mock.patch.object(M, "_load_runtime_health", lambda: _RH()), \
                mock.patch.object(M, "gateway_alive", lambda *a: True), \
                mock.patch.object(M, "_ensure_tmux_on_path", lambda: None), \
                mock.patch.object(M, "session_runtime", lambda *a: "claude"), \
                mock.patch.object(M, "send_keys", lambda *a: False), \
                mock.patch.object(cqn, "card_sender", lambda argv, ws, log=None, run=None: self.send), \
                mock.patch.object(sys, "argv", argv):
            M.main()

    def paused_notices(self):
        return [p for p in (self.ws / "results").glob("*core-limit-hold-*") if "paused" in p.read_text()]

    def limit_cards(self):
        return [r for r in M._hitl_manager(self.out).active() if (r.subject or {}).get("session") == "sutando-core"]

    def test_a_usage_limit_pause_is_the_card_alone(self):
        self.tick(USAGE_LIMIT)
        self.tick(USAGE_LIMIT)
        self.assertEqual(len(self.cards), 1)
        self.assertEqual(self.paused_notices(), [])
        hold = clh.active_hold(self.ws)
        self.assertEqual(hold["notice_surface"], "account-card", "the hold that takes the owner's replies")

    def test_with_chat_escalation_the_monitors_limit_card_is_not_raised_either(self):
        self.tick(USAGE_LIMIT, escalate=True)
        self.tick(USAGE_LIMIT, escalate=True)
        self.assertEqual(len(self.cards), 1)
        self.assertEqual(self.limit_cards(), [])
        self.assertEqual(self.paused_notices(), [])

    def test_a_card_that_cannot_be_posted_falls_back_to_the_paused_notice_once(self):
        self.posted = False
        self.tick(USAGE_LIMIT)
        self.assertEqual(len(self.paused_notices()), 1)
        rec = self.record()
        (self.ws / "state" / "core-quota-card.json").write_text(json.dumps(dict(rec, tried=0)))  # long ago
        self.tick(USAGE_LIMIT)
        self.assertEqual(len(self.cards), 1, "a card after the notice would be a second message")
        self.assertEqual(len(self.paused_notices()), 1)

    def test_with_chat_escalation_a_failed_card_leaves_the_monitors_limit_card(self):
        self.posted = False
        self.tick(USAGE_LIMIT, escalate=True)
        self.assertEqual(len(self.limit_cards()), 1)

    def test_a_rate_limit_pause_keeps_its_paused_notice_and_sends_no_card(self):
        q = self.notice("Claude Code")
        settled = ("blocked-human", "usage-limit", "Rate limited · try again in 5m")
        M.limit_reply_step(self.ws, settled, settled, "Rate limited · try again in 5m\n" + FOOTER, "claude",
                           quota=q)
        self.assertEqual(self.cards, [])
        self.assertEqual(len(self.paused_notices()), 1)

    def test_a_pause_at_launch_keeps_its_paused_notice(self):
        limit = clh.Limit("usage-limit", time.time(), None, "claude-opus-5-5", "cli-transcript")
        clh.decide(self.ws, evidence=(limit,), launch_model="claude-opus-5-5")
        self.assertEqual(len(self.paused_notices()), 1)


class EveryMessage(Base):
    """Owner rule (VM 2026-11-23): while out of quota, every owner message gets the card right away;
    none waits silently behind the limit, and none is carded twice."""

    def test_each_owner_message_during_the_limit_gets_the_card_once(self):
        q = self.notice()
        self.assertEqual(q.hit("3:05 PM", tasks=["t1"]), "quota-card")
        self.assertEqual(q.hit("3:05 PM", tasks=["t1"]), "", "the message the first card answered")
        self.assertEqual(q.hit("3:05 PM", tasks=["t1", "t2"]), "quota-card-again")
        self.assertEqual(q.hit("3:05 PM", tasks=["t1", "t2"]), "")
        self.assertEqual(q.hit("3:05 PM", tasks=["t3"]), "quota-card-again")
        self.assertEqual(len(self.cards), 3)
        self.assertTrue(all("usage limit" in c for c in self.cards))
        q.cleared()
        self.assertEqual(q.hit("", tasks=["t3"]), "quota-card", "a new limit is a new episode")

    def test_a_failed_follow_up_is_tried_again_after_its_backoff_then_not_resent(self):
        q = self.notice()
        self.assertEqual(q.hit("", tasks=["t1"]), "quota-card")
        self.posted = False
        self.assertEqual(q.hit("", tasks=["t1", "t2"]), "quota-not-posted")
        self.posted = True
        self.now[0] += cqn.RETRY_S - 1
        self.assertEqual(q.hit("", tasks=["t1", "t2"]), "", "not before the backoff")
        self.now[0] += 1
        self.assertEqual(q.hit("", tasks=["t1", "t2"]), "quota-card-again")
        self.assertEqual(q.hit("", tasks=["t1", "t2"]), "")
        self.assertEqual(len(self.cards), 3)
        self.assertNotIn("again_failed", self.record())

    def test_a_follow_up_that_keeps_failing_is_tried_again_ever_later_and_sent_once_it_can_be(self):
        q = self.notice()
        q.hit("", tasks=["t1"])
        self.posted = False
        for _ in range(cqn.AGAIN_TRIES + 2):
            self.assertEqual(q.hit("", tasks=["t1", "t2"]), "quota-not-posted")
            self.assertEqual(q.hit("", tasks=["t1", "t2"]), "", "not before its next try")
            self.now[0] += cqn.RETRY_S * 2 ** (cqn.AGAIN_TRIES - 1)
        # The message was never marked told: once a card can be posted, it gets one.
        self.posted = True
        self.assertEqual(q.hit("", tasks=["t1", "t2"]), "quota-card-again")
        self.assertEqual(self.record()["carded"], ["t1", "t2"])

    def test_after_the_paused_notice_told_it_a_later_message_still_gets_the_card(self):
        self.posted = False
        q = self.notice()
        q.hit("", tasks=["t1"])
        q.yield_to_notice()
        self.posted = True
        self.assertEqual(q.hit("", tasks=["t2"]), "quota-card-again")
        self.assertEqual(len(self.cards), 2)
        self.assertEqual(q.hit("", tasks=["t2"]), "", "once per message")

    def test_only_the_owners_waiting_messages_count(self):
        (self.ws / "tasks" / "task-a.txt").write_text("id: task-a\naccess_tier: owner\ntask: hi\n")
        (self.ws / "tasks" / "task-b.txt").write_text("id: task-b\naccess_tier: team\ntask: hi\n")
        (self.ws / "tasks" / "task-c.txt").write_text("id: task-c\ntask: no tier\n")
        self.assertEqual(cqn.owner_waiting(self.ws), ["task-a"])


class RuntimeSwitch(Base):
    """VM 2026-11-23 21:14-21:57 PT: the core switched Codex -> Claude Code while the Codex limit's card
    was on record (told, weekly reset days away), so the Claude Code core's own limit was never carded."""

    def test_another_runtimes_told_limit_does_not_silence_this_ones_first_card(self):
        self.assertEqual(self.notice("Codex").hit("Nov 28, 1:00 PM", 4102444800), "quota-card")
        self.assertEqual(self.notice("Codex").hit("Nov 28, 1:00 PM", 4102444800), "")
        self.assertEqual(self.notice("Claude Code").hit("Nov 28 at 1pm"), "quota-card")
        self.assertEqual(len(self.cards), 2)
        self.assertIn("Claude Code has reached its usage limit", self.cards[1])

    def test_the_monitor_defaults_to_this_checkouts_card_script(self):
        src = (Path(__file__).resolve().parents[1] / "src" / "core-input-watch.py").read_text()
        self.assertIn('"--quota-card-script", default=str(_REPO / "skills" / "account-switch"', src)



class Edges(Base):
    def test_no_reset_moment_reads_as_none(self):
        self.assertEqual((cqn.reset_from_epoch(0), cqn.reset_from_epoch(-5), cqn.reset_from_epoch("x")), ("", "", ""))

    def test_the_health_record_names_the_account_and_never_stops_the_notice(self):
        import core_account_health
        from unittest import mock
        q = cqn.QuotaNotice(self.ws, "Codex", self.send, log=lambda *a: None, now=lambda: self.now[0],
                            runtime="codex", account=lambda: "a@example.com")
        with mock.patch.object(core_account_health, "mark") as mark:
            q.health("quota", 5.0)
        self.assertEqual(mark.call_args.args[1:5], ("quota", "codex", "a@example.com", 5.0))
        logged = []
        q.log = lambda *a: logged.append(a)
        with mock.patch.object(core_account_health, "mark", side_effect=RuntimeError):
            q.health("quota")
        self.assertEqual(logged, [("account health not kept:", "RuntimeError")])

    def test_a_record_that_cannot_be_kept_is_not_posted(self):
        import local_record
        from unittest import mock
        logged = []
        q = self.notice()
        q.log = lambda *a: logged.append(a)
        with mock.patch.object(local_record, "write_whole", side_effect=OSError):
            self.assertEqual(q.hit("3pm"), "quota-not-posted")
        self.assertEqual(self.cards, [])
        self.assertIn(("quota record not kept:", "OSError"), logged)

    def test_a_follow_up_card_that_raises_is_a_failure_tried_again(self):
        q = self.notice()
        self.assertEqual(q.hit("3pm", tasks=["task-1"]), "quota-card")

        def boom(text, signed_out=False):
            raise RuntimeError("down")
        q.send = boom
        self.assertEqual(q.hit("3pm", tasks=["task-2"]), "quota-not-posted")
        self.assertEqual(self.record()["again_failed"]["n"], 1)

    def test_owner_waiting_survives_an_unreadable_queue_and_task(self):
        from unittest import mock
        with mock.patch("task_queue.pending_files", side_effect=OSError):
            self.assertEqual(cqn.owner_waiting(self.ws), [])
        self.assertFalse(cqn.is_owner_task(self.ws / "tasks" / "missing.txt"))


class MonitorSteps(Base):
    def test_after_an_account_switch_the_card_does_not_say_whose_limit_it_is(self):
        from unittest import mock
        text = "You've hit your weekly limit · resets 9pm"
        limit = ("blocked-human", "usage-limit", text)
        for waits in (True, False):
            q = self.notice("The core")
            q.save({})
            with mock.patch.object(M.core_limit_hold, "account_change", return_value={"waits": waits, "quiet": False}) as asked, \
                    mock.patch.object(M.core_limit_hold, "hold_while_wedged", return_value=None):
                M.limit_reply_step(self.ws, limit, limit, text, "claude", now=self.now[0], quota=q)
            self.assertEqual(asked.call_args.args[:2], (self.ws, None), "the core's own")
            said = self.cards[-1]
            self.assertEqual("still stands at a usage limit after the account switch" in said, waits, said)
            self.assertEqual("It may be the previous account's limit" in said, waits)
            self.assertEqual("has reached its usage limit" in said, not waits, "that would name it as this account's")
            self.assertEqual(self.record()["switched"], waits)
        self.assertEqual(len(self.cards), 2, "each limit once")

    def test_no_notice_and_a_raising_one_never_stop_the_monitor(self):
        import contextlib
        import io
        from unittest import mock
        self.assertEqual(M.quota_step(None, True, "x"), "")
        boom = mock.Mock(workspace=self.ws, hit=mock.Mock(side_effect=RuntimeError), cleared=mock.Mock())
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(M.quota_step(boom, True, "You've hit your usage limit"), "quota-failed (RuntimeError)")
            self.assertEqual(M.signed_out_step(boom, "logged-out", None, "claude"),
                             "signed-out-card-failed (RuntimeError)")


class CardsOver(Base):
    """A card that told of a limit or a sign-out waits on the owner until its own message is changed: a
    newer card under it does not take it out of the app's "needs you" bar. So each is settled in place."""

    def setUp(self):
        super().setUp()
        self.settled, self.can_settle, self.items, self.with_item, self.stops, self.sent = [], True, [], False, [], []

        def send(text, signed_out=False, stop="", follow=False, **marks):
            self.cards.append(text)
            self.sent.append((stop, follow))
            event = f"$card{len(self.cards)}"
            if self.posted and (self.with_item or (stop and not follow)):
                return {"event": event, "item": {"id": f"hitl_{len(self.cards):012x}", "kind": "billing"}}
            return event if self.posted else False

        def settle(event, signed_out=False, item=None, stop=""):
            self.settled.append((event, signed_out))
            self.items.append(item)
            self.stops.append(stop)
            return self.can_settle
        send.settle = settle
        self.send = send

    def test_a_limit_whose_close_cannot_be_noted_is_kept_and_closed_on_a_later_pass(self):
        for unreadable in (False, True):
            with self.subTest(unreadable=unreadable):
                self.setUp()
                q = self.notice()
                q.hit()
                broken = (mock.patch.object(Path, "read_text", side_effect=PermissionError) if unreadable
                          else mock.patch("local_record.write_whole", side_effect=OSError("full")))
                rec = q.load()
                with broken:
                    self.assertFalse(q.retire(rec))
                    with mock.patch.object(q, "load", return_value=rec):
                        self.assertEqual(q.cleared(), "")
                self.assertEqual(self.settled, [])
                self.assertTrue(self.record()["since"])
                self.assertEqual(q.cleared(), "quota-cleared")
                self.assertEqual(self.settled, [("$card1", False)])

    def test_a_stop_that_ends_another_waits_until_the_close_of_that_one_is_kept(self):
        """One failed write of what is owed, then a restart: the sign-out a limit shows over is closed, and so is the limit."""
        import local_record
        real = local_record.write_whole
        for worked in (False, True):
            for by_stop in (False, True):
                with self.subTest(worked=worked, by_stop=by_stop):
                    self.setUp()
                    self.send.stops = by_stop
                    q, failed = self.notice(), []
                    self.assertEqual(q.hit(why=cqn.SIGNED_OUT), "quota-card")
                    first = self.record()["stop"]
                    if worked:
                        q.cleared(by_screen=True)       # seen working once: the sign-out is kept as the last one
                    self.now[0] += 100

                    def once(path, value, *a, **kw):
                        if path == q.owed_path and not failed:
                            failed.append(path)
                            raise OSError("full")
                        return real(path, value, *a, **kw)
                    with mock.patch.object(local_record, "write_whole", side_effect=once):
                        self.assertEqual(q.hit(), "quota-not-posted")
                    self.assertEqual((len(failed), len(self.cards), self.settled), (1, 1, []))
                    kept = self.record()
                    self.assertEqual((kept.get("last") or kept)["stop"], first)
                    q = self.notice()                   # the monitor starts again
                    self.assertEqual(q.hit(), "quota-card")
                    self.assertEqual(self.settled, [("$card1", True)])
                    self.assertEqual(q.cleared(), "quota-cleared")
                    self.assertEqual(self.settled, [("$card1", True), ("$card2", False)])
                    self.assertEqual(q._owed(), [])

    def test_a_limit_that_clears_settles_its_card(self):
        q = self.notice()
        self.assertEqual(q.hit(), "quota-card")
        self.assertEqual(self.record()["events"], ["$card1"])
        self.assertEqual(self.settled, [])
        self.assertEqual(q.cleared(by_screen=True), "quota-cleared")
        self.assertEqual(self.settled, [])                          # one reading is not yet proof
        self.now[0] += cqn.CONFIRM_S
        q.cleared(by_screen=True)
        self.assertEqual(self.settled, [("$card1", False)])
        q.cleared(by_screen=True)
        self.assertEqual(self.settled, [("$card1", False)])        # once

    def test_every_card_of_the_episode_is_settled(self):
        q = self.notice()
        q.hit(tasks=["task-1"])
        self.assertEqual(q.hit(tasks=["task-1", "task-2"]), "quota-card-again")
        q.cleared()
        self.assertEqual(self.settled, [("$card1", False), ("$card2", False)])

    def test_a_signed_out_card_is_settled_as_one(self):
        q = self.notice()
        self.assertEqual(q.hit(why=cqn.SIGNED_OUT), "quota-card")
        q.cleared(by_screen=True)
        self.now[0] += cqn.CONFIRM_S
        q.cleared(by_screen=True)
        self.assertEqual(self.settled, [("$card1", True)])

    def test_a_limit_that_returns_is_a_new_pending_card(self):
        q = self.notice()
        q.hit()
        q.cleared()
        self.assertEqual(q.hit(), "quota-card")
        self.assertEqual((len(self.cards), self.record()["events"]), (2, ["$card2"]))
        self.assertEqual(self.settled, [("$card1", False)])        # the new one waits

    def test_working_again_before_the_advertised_reset_closes_the_card_once(self):
        q, reset = self.notice(), self.now[0] + 4 * 3600
        q.hit("3pm", reset)
        q.cleared(by_screen=True)                   # the first live reading of the core working
        self.assertEqual(self.settled, [])
        self.now[0] += cqn.CONFIRM_S - 1
        q.cleared(by_screen=True)
        self.assertEqual(self.settled, [])
        self.now[0] += 1
        q.cleared(by_screen=True)                   # still working a minute on: over, hours before the reset
        self.assertEqual((self.settled, self.record()), ([("$card1", False)], {}))
        for _ in range(3):
            self.now[0] += 3600
            q.cleared(by_screen=True)
        self.assertEqual(self.settled, [("$card1", False)])

    def test_the_clock_passing_the_reset_closes_nothing(self):
        q, reset = self.notice(), self.now[0] + 3600
        q.hit("3pm", reset)
        self.now[0] = reset + 7200                  # long past it, and nothing was seen
        self.notice().settle_owed()
        self.assertEqual((self.settled, self.record()["stop"] != ""), ([], True))
        self.assertEqual(self.notice().hit("3pm", reset), "")       # still the limit on screen: the same stop
        self.assertEqual(self.settled, [])
        q.cleared(by_screen=True)                   # one reading, even past the reset, is one reading
        self.assertEqual(self.settled, [])

    def test_the_same_limit_back_before_it_was_known_over_is_the_same_stop(self):
        for reset in (None, self.now[0] + 3600):
            with self.subTest(reset=reset):
                self.setUp()
                q = self.notice()
                q.hit("3pm" if reset else "", reset)
                stop = self.record()["stop"]
                for _ in range(4):                  # a turn runs into it, again and again
                    q.cleared(by_screen=True)
                    self.now[0] += 20
                    self.assertEqual(q.hit("3pm" if reset else "", reset), "")
                    self.now[0] += 20
                self.assertEqual((self.record()["stop"], len(self.cards), self.settled), (stop, 1, []))
                q.cleared(by_screen=True)
                self.now[0] += cqn.CONFIRM_S
                q.cleared(by_screen=True)
                self.assertEqual(len(self.settled), 1)      # and then it closes, once

    def test_the_same_limit_after_it_was_closed_is_a_new_stop(self):
        q, reset = self.notice(), self.now[0] + 3600
        q.hit("3pm", reset)
        first = self.record()["stop"]
        q.cleared(by_screen=True)
        self.now[0] += cqn.CONFIRM_S
        q.cleared(by_screen=True)
        self.assertEqual(q.hit("3pm", reset), "quota-card")
        self.assertNotEqual(self.record()["stop"], first)

    def test_two_stops_within_one_second_have_two_ids_and_a_restart_keeps_each(self):
        self.now[0] = 1000.1
        self.send.stops = True
        self.assertEqual(self.notice().hit(), "quota-card")
        first = self.record()["stop"]
        self.can_settle = None                      # its close gets no answer, so it stays owed
        self.now[0] = 1000.5
        self.notice().cleared()
        self.now[0] = 1000.9
        self.assertEqual(self.notice().hit(), "quota-card")
        second = self.record()["stop"]
        self.assertNotEqual(second, first)
        self.assertRegex(second, r"\Astop_[0-9a-f]{16}\Z")
        self.can_settle = True
        for _ in range(3):                          # restarted: the late close names the first stop alone
            self.now[0] += cqn.RETRY_S * 4
            self.notice().hit()
        self.assertEqual((set(self.stops), self.record()["stop"], cqn.open_stop(self.ws)), ({first}, second, second))

    def test_two_agents_stopped_in_the_same_second_for_the_same_cause_have_two_ids(self):
        self.now[0] = 1000.1
        self.notice().hit()
        with tempfile.TemporaryDirectory() as other:
            q = cqn.QuotaNotice(Path(other), "Codex", self.send, log=lambda *a: None, now=lambda: self.now[0])
            q.hit()
            self.assertNotEqual(q.load()["stop"], self.record()["stop"])

    def test_a_first_send_that_fails_is_tried_again_under_the_same_id(self):
        self.send.stops = True
        with mock.patch.object(cqn.QuotaNotice, "_send", return_value=False):
            self.assertEqual(self.notice().hit(), "quota-not-posted")
        stop = self.record()["stop"]
        self.now[0] += cqn.RETRY_S
        self.assertEqual(self.notice().hit(), "quota-card")
        self.assertEqual((self.record()["stop"], self.sent), (stop, [(stop, False)]))

    def test_an_estimate_that_moves_or_goes_missing_ends_no_stop(self):
        """Same account, runtime and cause, and no confirmed recovery between: one stop, one card, none closed."""
        for before, worked in ((1001, False), (-100, True), (1001, True), (-100, False)):
            for off in (None, 3600, -3600, 0):
                with self.subTest(before=before, worked=worked, off=off):
                    self.setUp()
                    self.send.stops = True      # as the command that posts the card: a close goes by its stop
                    q, reset = self.notice(), self.now[0] + 1000
                    self.assertEqual(q.hit("3pm", reset), "quota-card")
                    stop = self.record()["stop"]
                    self.now[0] = reset + before
                    if worked:
                        q.cleared(by_screen=True)       # one reading: not yet known to be over
                        self.now[0] += 10
                    for _ in range(3):
                        self.assertEqual(q.hit(*(("", None) if off is None else ("8pm", reset + off))), "")
                        self.now[0] += 20
                    self.assertEqual((cqn.open_stop(self.ws), self.sent, self.settled), (stop, [(stop, False)], []))
                    self.assertFalse((self.ws / "state" / "core-quota-card-owed.json").exists())
                    q.hit("8pm", reset + 7200, tasks=["dm-2"])      # a further card adds no item of its own
                    self.assertEqual(self.sent, [(stop, False), (stop, True)])
                    q.cleared(by_screen=True)
                    self.now[0] += cqn.CONFIRM_S
                    q.cleared(by_screen=True)           # now it is known to be over: closed, once
                    self.assertEqual((self.stops, cqn.open_stop(self.ws)), ([stop], None))
                    self.assertEqual(q.hit("8pm", reset + 7200), "quota-card")
                    self.assertNotIn(self.record()["stop"], (stop, None))

    def test_past_its_reset_another_accounts_limit_is_a_new_stop(self):
        on = ["a"]
        q = cqn.QuotaNotice(self.ws, "Codex", self.send, log=lambda *a: None, now=lambda: self.now[0], signin=lambda: on[0],
                            model=lambda: "gpt-made-up")
        q.hit("3pm", self.now[0] + 600)
        self.now[0] += 700
        self.assertEqual(q.hit(), "")
        q.hit("3pm", self.now[0] + 600)
        self.now[0] += 700
        on[0] = "b"
        self.assertEqual(q.hit(), "quota-card")
        self.assertEqual(self.settled, [], "no reset time shows the first account works")
        q.cleared()
        self.assertEqual(self.settled, [("$card2", False)])

    def test_a_sign_out_leaves_the_limit_told_open_until_the_core_works(self):
        q, reset = self.notice(), self.now[0] + 3600
        q.hit("3pm", reset)
        q.cleared()
        self.assertEqual(q.hit("9pm", reset + 6 * 3600), "quota-card")
        self.assertEqual(self.settled, [("$card1", False)])
        self.now[0] += 120
        self.assertEqual(q.hit(why=cqn.SIGNED_OUT), "quota-card")
        self.assertEqual(self.settled, [("$card1", False)])
        q.cleared()
        self.assertEqual(sorted(self.settled), [("$card1", False), ("$card2", False), ("$card3", True)])

    def test_a_card_that_cannot_be_settled_or_was_never_posted_stops_nothing(self):
        q = self.notice()
        q.hit()
        self.can_settle = False
        self.assertEqual(q.cleared(), "quota-cleared")
        self.posted = False
        q.hit()
        q.yield_to_notice()                         # told by the caller's own notice: there is no card
        q.cleared()
        self.assertEqual(self.settled, [("$card1", False)])

        def broken(event, signed_out=False, item=None, stop=""):
            raise RuntimeError("no room")
        self.posted, self.send.settle = True, broken
        self.now[0] += 120
        q.hit()
        self.assertEqual(q.cleared(), "quota-cleared")

    def test_a_sender_with_no_way_to_settle_is_as_before(self):
        self.send = Base.send.__get__(self)
        q = self.notice()
        self.assertEqual(q.hit(), "quota-card")
        self.assertNotIn("events", self.record())
        self.assertEqual(q.cleared(), "quota-cleared")

    def test_the_injected_command_settles_the_card_by_its_event(self):
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            return mock.Mock(stdout='{"status": "posted", "event_id": "$e", "edited": true}\n', returncode=0)
        send = cqn.card_sender(["py", "card.py"], self.ws, log=lambda *a: None, run=run)
        self.assertEqual(send("words"), "$e")
        self.assertTrue(send.settle("$e"))
        self.assertTrue(send.settle("$e", signed_out=True))
        head = ["py", "card.py", "--workspace", str(self.ws), "settle", "--event", "$e"]
        self.assertEqual(calls[1:], [head, head + ["--signed-out"]])
        failed = cqn.card_sender(["x"], self.ws, log=lambda *a: None,
                                 run=lambda cmd, **kw: mock.Mock(stdout='{"status": "failed"}', returncode=1))
        self.assertFalse(failed.settle("$e"))

    def owed(self):
        path = self.ws / "state" / "core-quota-card-owed.json"
        return json.loads(path.read_text())["owed"] if path.exists() else []

    def test_a_card_that_carries_an_item_is_settled_with_it(self):
        self.with_item = True
        q = self.notice()
        q.hit()
        self.assertEqual(self.record()["items"], {"$card1": {"id": "hitl_000000000001", "kind": "billing"}})
        q.cleared()
        self.assertEqual(self.items, [{"id": "hitl_000000000001", "kind": "billing"}])
        self.assertEqual(self.owed(), [])

    def test_an_item_not_known_to_be_closed_is_asked_again_after_a_restart_until_it_is(self):
        self.with_item = True
        q = self.notice()
        q.hit()
        for answer in (None, False):                    # unread, then refused: its item may still be pending
            self.can_settle = answer
            self.now[0] += 3600
            self.notice().cleared()                     # a new monitor each time: the list is on disk
            self.assertEqual([r["event"] for r in self.owed()], ["$card1"])
        asked = len(self.settled)
        self.notice().cleared()
        self.assertEqual(len(self.settled), asked)      # not before its next time
        self.can_settle = True
        self.now[0] += 3600
        self.assertEqual(self.notice().hit(), "quota-card")     # a new limit's pass asks too
        self.assertEqual((self.settled[-1], self.items[-1]["id"]), (("$card1", False), "hitl_000000000001"))
        self.assertEqual(self.owed(), [])

    def test_a_card_with_no_item_is_asked_a_few_times_when_nothing_is_known_then_dropped(self):
        q = self.notice()
        q.hit()
        self.can_settle = None
        q.cleared()
        for _ in range(cqn.AGAIN_TRIES + 2):
            self.now[0] += 86400
            q.cleared()
        self.assertEqual((len(self.settled), self.owed()), (cqn.AGAIN_TRIES, []))

    def test_a_held_note_of_an_earlier_engine_does_not_stop_a_proven_close_of_the_same_card(self):
        q = self.notice()
        q.hit()
        q._keep_owed([{"event": "$card1", "signed_out": False}])
        q.settle_owed(now=True)
        self.assertEqual(self.settled, [])
        q.cleared()
        self.assertEqual(self.settled, [("$card1", False)])

    def test_cards_that_cannot_be_noted_as_owed_keep_the_episode_open(self):
        q = self.notice()
        q.hit()
        (self.ws / "state" / "core-quota-card-owed.json").mkdir()      # unreadable and unwritable
        self.assertEqual(q.cleared(), "")
        self.assertTrue(self.record().get("since"))
        (self.ws / "state" / "core-quota-card-owed.json").rmdir()
        self.assertEqual(q.cleared(), "quota-cleared")
        self.assertEqual(self.settled, [("$card1", False)])

    def test_the_injected_command_keeps_the_item_and_passes_it_back(self):
        calls, item = [], {"id": "hitl_0123456789ab", "kind": "billing", "runtime": "claude", "guard": "g", "message": "m"}
        answers = [{"status": "posted", "event_id": "$e", "item": item}, {"status": "unknown", "why": "unread"},
                   {"status": "posted", "event_id": "$e", "resolved": item["id"]}, {"status": "posted", "resolved": None},
                   {"status": "posted", "event_id": "$f"}]

        def run(cmd, **kw):
            calls.append(cmd)
            return mock.Mock(stdout=json.dumps(answers[len(calls) - 1]) + "\n", returncode=0)
        send = cqn.card_sender(["py", "card.py"], self.ws, log=lambda *a: None, run=run)
        self.assertEqual(send("words"), {"event": "$e", "item": item})
        self.assertIsNone(send.settle("$e", item=item))
        self.assertIs(send.settle("$e", item=item), True)
        head = ["py", "card.py", "--workspace", str(self.ws), "settle"]
        self.assertEqual(calls[2], head + ["--event", "$e", "--item", json.dumps(item, sort_keys=True)])
        self.assertIs(send.settle("", signed_out=True, stop="stop_1"), True)       # by its stop alone
        self.assertEqual(calls[3], head + ["--stop", "stop_1", "--signed-out"])
        self.assertEqual(send("more", stop="stop_1", follow=True), "$f")
        self.assertEqual(calls[4][-3:], ["--stop", "stop_1", "--follow"])
        self.assertTrue(send.stops)


if __name__ == "__main__":
    unittest.main()
