#!/usr/bin/env python3
"""A worker that stands still reaches the owner as ONE card: who, why, until when, what I would do.

Each test runs whole sweeps (`pool_remedy._sweep`) over a scratch pool: tmux, the clock and the spawner are
stand-ins, the ladder, its saved state and the card store are the real ones. Pinned here: one card for each
cause, no second card on later sweeps or beside the seat monitor's own card, closing by itself once the
worker runs again, and no card for a worker that is idle, paused, or only looks as if it asked something.

Run: python3 tests/pool-stuck-cards.test.py
"""
import argparse
import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "worker-pool" / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(REPO / "src"))
import pool_remedy as rem  # noqa: E402
from hitl.manager import ON_SHARED_CARD  # noqa: E402

sup, ps, wi, wc, sc = rem.sup, rem.ps, rem.wi, rem.wc, rem.sc
from hitl.cards import manager_for  # noqa: E402
from hitl.schema import ActionReply  # noqa: E402

_spec = importlib.util.spec_from_file_location("ciw_stuck", REPO / "src" / "core-input-watch.py")
ciw = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ciw)

WID = "7c54b230a8d94ea9b86f52d70134ac68"
NAME = wi.tmux_session_name(WID)
SOCK = "/tmp/pool-stuck-cards.sock"
T0 = 1_800_000_000.0
FOOTER = "⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents"
IDLE = f"❯ \n{FOOTER}\n"
GATE = "  Do you want to proceed?\n  ❯ 1. Yes\n    2. No\n  Esc to cancel\n"
LIMIT = f"  ⎿  You've hit your session limit · resets 12:10pm\n❯ \n{FOOTER}\n"
SIGNED_OUT = f"❯ /startup\n  ⎿  Login expired · Please run /login\n\n❯ \n{FOOTER}\n"
FROZEN = f"✻ Thinking… (12s · esc to interrupt)\n❯ \n{FOOTER}\n"
# A finished turn that quotes a dialog, and a completion list: both once read as a question.
QUOTES_A_DIALOG = f"⏺ The dialog says: Do you want to proceed? 1. Yes 2. No\n\n✻ Worked for 12s\n\n───\n❯ \n───\n{FOOTER}\n"


class Done:
    def __init__(self, rc=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


class Pool:
    def __init__(self, runtime="claude"):
        self.ws = Path(tempfile.mkdtemp(prefix="pool-stuck-"))
        (self.ws / "state").mkdir()
        self.rows = {WID: {"state": "live", "label": "ana", "runtime": runtime}}
        self.write_roster()
        wi.record_session(self.ws, WID, "s1", runtime="claude", relation=wi.RELATION_NEW)
        wi.start_incarnation(self.ws, WID, "s1", tmux_socket=SOCK, tmux_session=NAME)
        self.now, self.pane, self.alive, self.owes = T0, IDLE, True, True
        self.watcher, self.held, self.spawns, self.spawn_ok = ps.LIVE, True, 0, False

    def write_roster(self):
        (self.ws / "state" / "roster.json").write_text(json.dumps({"workers": self.rows}))

    def run(self, argv, **_kw):
        if "capture-pane" in argv:
            return Done(0, self.pane)
        if "has-session" in argv:
            if self.alive is None:
                return Done(1, "", "error connecting to the server")
            return Done(0) if self.alive else Done(1, "", "can't find session")
        raise AssertionError(f"not expected from a sweep here: {argv}")

    def recover(self, _ws, _repo, worker_id, **_kw):
        self.spawns += 1
        if self.spawn_ok:
            self.alive = True
            return {"worker_id": worker_id, "outcome": rem.RECOVERED}
        return {"worker_id": worker_id, "outcome": rem.FAILED, "why": "no"}

    def sweep(self, times=1, recipient=None):
        out = None
        for _ in range(times):
            args = argparse.Namespace(workspace=str(self.ws), repo=str(REPO), recipient=recipient, resume=False, dry_run=False)
            real_tick = sup.tick
            beat = lambda path, _now: (self.watcher if "watchers" in str(path) else  # noqa: E731
                                       ps.LIVE if self.alive else ps.STALE)
            buf = io.StringIO()
            with mock.patch.object(sup, "tick", lambda ws, _n, **k: real_tick(ws, self.now, runner=self.run, **k)), \
                    mock.patch.object(sup.pb, "classify", beat), \
                    mock.patch.object(sup, "session_watcher_holds", lambda *a, **k: self.held), \
                    mock.patch.object(sup, "work_outstanding", lambda *a: self.owes), \
                    mock.patch.object(wc, "live_owed_tasks", lambda *a: ["task-1"] if self.owes else []), \
                    mock.patch.object(wc.subprocess, "run", self.run), \
                    mock.patch.object(wc.qa, "seat_env_base_url", lambda *a: mock.Mock(observed=False)), \
                    mock.patch.object(rem, "recover", self.recover), \
                    mock.patch.object(rem, "retry_limit", lambda _w, _r, w, **k: {"worker_id": w, "outcome": "rearm-sent"}), \
                    mock.patch.object(rem, "ensure_supervisor", lambda _w, _r, w, **k: {"worker_id": w, "outcome": "held"}), \
                    mock.patch.object(rem, "ensure_input_watches", lambda *a, **k: {}), \
                    mock.patch.object(rem, "account_move_step", lambda *a: {}), \
                    contextlib.redirect_stdout(buf):
                rem._sweep(args, self.run)
            out = json.loads(buf.getvalue())
            self.now += 300.0
        return out

    def cards(self):
        """What the owner sees: a worker's record shown on a shared card is not a card of its own."""
        return [r for r in manager_for(self.ws).active() if not (r.subject or {}).get(ON_SHARED_CARD)]

    def card(self, test):
        cards = self.cards()
        test.assertEqual(len(cards), 1, [c.title for c in cards])
        return cards[0]

    def press(self, req, action):
        manager_for(self.ws).apply_action(ActionReply(hitl_id=req.id, expected_revision=req.revision,
                                                      action_id=action, guard=req.guard))

    def seat_monitor_cards(self, kind, pane, state="blocked-human"):
        return ciw.escalate(manager_for(self.ws), state, f"awaiting user: {kind}", kind, pane, NAME, seat="worker ana",
                            runtime="claude", workspace=self.ws)


class OneCardPerCause(unittest.TestCase):
    """Who, why, until when and a recommendation on each; one card however many sweeps follow."""

    def stands(self, pool, sweeps, *words):
        pool.sweep(sweeps)
        req = pool.card(self)
        self.assertIn("ana", req.title)
        for word in ("can't continue until", *words):
            self.assertIn(word, req.message)
        self.assertTrue(req.message.startswith("I recommend "), req.message)
        self.assertTrue(req.actions)
        pool.sweep(6)
        self.assertEqual(pool.card(self).id, req.id, "no second card while one is open")
        return req

    def test_a_prompt_waits_on_the_screen(self):
        p = Pool()
        p.pane = GATE
        p.sweep(3)
        req = p.card(self)
        self.assertIn("ana", req.title)
        self.assertTrue(req.message.startswith("I recommend opening ana's terminal and answering there."), req.message)
        p.sweep(6)
        self.assertEqual(p.card(self).id, req.id)
        p.pane = IDLE
        p.owes = False
        p.sweep()
        self.assertEqual(p.cards(), [], "closes once the prompt is gone")

    def test_signed_out(self):
        p = Pool()
        p.pane, p.owes = SIGNED_OUT, False
        self.stands(p, 1, "signing in again", "/login")
        p.pane = IDLE
        p.sweep()
        self.assertEqual(p.cards(), [])

    def test_no_progress_while_it_holds_a_task(self):
        p = Pool()
        p.pane = FROZEN
        self.stands(p, 4, "sending Escape")
        p.pane = FROZEN.replace("12s", "47s")
        p.sweep()
        self.assertEqual(p.cards(), [])

    def test_a_task_that_never_reaches_it(self):
        p = Pool()
        self.stands(p, 5, "why its task does not reach it")
        p.owes = False
        p.sweep()
        self.assertEqual(p.cards(), [])

    def test_the_usage_limit_after_its_last_automatic_try(self):
        p = Pool()
        p.pane = LIMIT
        with mock.patch.object(sup.pl, "reset", lambda _t, now: sup.pl.Reset(T0 - 60, "12:10pm")):
            p.sweep(60)
            req = p.card(self)
            self.assertIn("ana can't continue until ", req.message)
            self.assertTrue(req.message.startswith("I recommend "), req.message)
            p.sweep(3)
            self.assertEqual(p.card(self).id, req.id)
            p.pane, p.owes = IDLE, False
            p.sweep()
        self.assertEqual(p.cards(), [])

    def test_a_limit_that_has_not_reset_says_when(self):
        p = Pool()
        p.pane = LIMIT
        with mock.patch.object(wc.subprocess, "run", p.run):
            wc.raise_card(p.ws, WID, ps.CARD_HUMAN, runner=p.run)
        self.assertRegex(p.card(self).message, r"ana can't continue until .*12:10 PM\.")

    def test_the_session_ended_and_did_not_come_back(self):
        p = Pool()
        p.alive = False
        p.sweep(2)
        self.assertEqual((p.spawns, p.cards()), (1, []), "the automatic restart comes before the owner")
        req = self.stands(p, 1, "restarting ana", "Tasks are waiting", "its conversation")
        self.assertEqual([a.label for a in req.actions], ["Restart ana"])
        self.assertEqual(p.spawns, 1, "nothing restarts without the press")
        p.alive = True
        p.sweep()
        self.assertEqual(p.cards(), [], "closes however the worker came back")

    def test_its_task_pickup_is_lost(self):
        p = Pool()
        p.watcher, p.held = ps.STALE, False
        self.stands(p, 4, "new tasks no longer reach it", "/startup --worker")
        p.watcher = ps.LIVE
        p.owes = False
        p.sweep()
        self.assertEqual(p.cards(), [])

    def test_no_internal_names_on_the_new_cards(self):
        for set_up in (lambda p: setattr(p, "alive", False), lambda p: (setattr(p, "watcher", ps.STALE), setattr(p, "held", False))):
            p = Pool()
            set_up(p)
            p.sweep(4)
            req = p.card(self)
            shown = req.title + req.message + "".join(a.label for a in req.actions) + req.device["name"]
            for hidden in (WID, NAME, SOCK):
                self.assertNotIn(hidden, shown)


class NoDuplicate(unittest.TestCase):
    def test_the_seat_monitors_card_for_the_prompt_is_the_one(self):
        p = Pool()
        p.pane = GATE
        mine = p.seat_monitor_cards("selection", GATE)
        p.sweep(8)
        self.assertEqual([r.id for r in manager_for(p.ws).store.all()], [mine.id], "none raised, not one raised and closed")

    def test_the_seat_monitors_sign_in_card_is_the_one(self):
        p = Pool()
        p.pane = SIGNED_OUT
        p.seat_monitor_cards("login", "Login expired · Please run /login", "logged-out")
        mine = p.card(self)
        p.sweep(4)
        self.assertEqual(p.card(self).id, mine.id)

    def test_the_seat_monitors_limit_card_is_the_one(self):
        p = Pool()
        p.pane = LIMIT
        mine = p.seat_monitor_cards("session-limit", LIMIT)
        mine = p.card(self)
        with mock.patch.object(sup.pl, "reset", lambda _t, now: sup.pl.Reset(T0 - 60, "12:10pm")):
            p.sweep(60)
        self.assertEqual(p.card(self).id, mine.id)

    def test_a_seat_monitor_that_comes_later_replaces_the_pools_card(self):
        p = Pool()
        p.pane = GATE
        p.sweep(3)
        old = p.card(self)
        mine = p.seat_monitor_cards("selection", GATE)
        p.sweep()
        self.assertEqual(p.card(self).id, mine.id)
        self.assertEqual(manager_for(p.ws).get(old.id).status, "cancelled")

    def test_another_seats_card_hides_nothing(self):
        p = Pool()
        p.pane = GATE
        other = ciw.escalate(manager_for(p.ws), "blocked-human", "d", "selection", GATE, "sutando-worker-other", seat="worker b")
        p.sweep(3)
        self.assertEqual(len({r.id for r in p.cards()} - {other.id}), 1)

    def test_a_question_of_the_ended_session_closes_with_it(self):
        p = Pool()
        asked = p.seat_monitor_cards("selection", GATE)
        p.alive = False
        p.sweep(3)
        self.assertEqual(p.card(self).subject["wedge"], ps.CARD_ENDED)
        self.assertEqual(manager_for(p.ws).get(asked.id).status, "cancelled")

    def test_a_sign_out_or_limit_of_the_ended_session_leaves_its_shared_card(self):
        for kind, pane, state in (("login", "Login expired · Please run /login", "logged-out"),
                                  ("session-limit", LIMIT, "blocked-human")):
            with self.subTest(kind=kind):
                p = Pool()
                p.seat_monitor_cards(kind, pane, state)
                shared = p.card(self)
                p.alive = False
                p.sweep(3)
                self.assertEqual(p.card(self).subject["wedge"], ps.CARD_ENDED)
                self.assertEqual(manager_for(p.ws).get(shared.id).status, "cancelled")


class TheRestartButton(unittest.TestCase):
    def setUp(self):
        self.p = Pool()
        self.p.alive = False
        self.p.sweep(3)
        self.req = self.p.card(self)
        self.p.press(self.req, wc.RESTART_ACTION)

    def test_a_press_restarts_once_and_closes_the_card(self):
        self.p.spawn_ok = True
        self.p.sweep()
        self.assertEqual((self.p.spawns, self.p.cards()), (2, []))
        self.p.owes = False
        self.p.sweep(4)
        self.assertEqual((self.p.spawns, self.p.cards()), (2, []))

    def test_a_press_that_does_not_help_says_so_on_one_new_card(self):
        self.p.sweep()
        new = self.p.card(self)
        self.assertNotEqual(new.id, self.req.id)
        self.assertIn("the restart you asked for did not bring it back", new.message)
        self.p.sweep(3)
        self.assertEqual((self.p.spawns, self.p.card(self).id), (2, new.id), "one press, one restart")

    def test_a_restart_with_no_answer_is_tried_again_and_keeps_the_card(self):
        with mock.patch.object(self.p, "recover", lambda *a, **k: {"worker_id": WID, "outcome": rem.INDETERMINATE}):
            self.p.sweep(2)
        self.assertEqual(self.p.card(self).id, self.req.id)
        self.p.spawn_ok = True
        self.p.sweep()
        self.assertEqual(self.p.cards(), [])


class NoCard(unittest.TestCase):
    def test_a_session_that_ended_while_nobody_waits_for_it(self):
        p = Pool()
        p.owes, p.alive = False, False
        p.sweep(8)
        self.assertEqual((p.cards(), p.spawns), ([], 1))
        p.owes = True                       # now a task waits for it
        p.sweep()
        req = p.card(self)
        p.owes = False                      # taken back: nothing is blocked, and nothing went on either
        p.sweep()
        self.assertEqual((p.cards(), manager_for(p.ws).get(req.id).status), ([], "cancelled"))

    def test_an_idle_worker(self):
        p = Pool()
        p.owes = False
        p.sweep(12)
        self.assertEqual(p.cards(), [])

    def test_an_idle_worker_that_lost_its_task_pickup(self):
        p = Pool()
        p.owes, p.watcher, p.held = False, ps.STALE, False
        p.sweep(12)
        self.assertEqual(p.cards(), [])
        p.owes = True                       # now somebody waits
        p.sweep()
        self.assertEqual(p.card(self).subject["wedge"], ps.CARD_WATCHER)

    def test_a_paused_worker_and_its_open_card(self):
        p = Pool()
        p.alive = False
        p.sweep(3)
        self.assertEqual(len(p.cards()), 1)
        sup.set_paused(p.ws, WID, True)
        p.sweep(4)
        self.assertEqual(p.cards(), [])

    def test_a_working_worker(self):
        p = Pool()
        for i in range(12):
            p.pane = FROZEN.replace("12s", f"{i + 1}s")
            p.sweep()
        self.assertEqual(p.cards(), [])

    def test_a_screen_that_only_quotes_a_dialog(self):
        p = Pool()
        p.pane, p.owes = QUOTES_A_DIALOG, False
        p.sweep(6)
        self.assertEqual(p.cards(), [])

    def test_the_misfire_a_guessed_prompt_on_an_idle_seat(self):
        """The notice that once reached the owner while the worker was fine: the screen was only guessed at."""
        for kind, prompt in (("unknown", "Esc to cancel"), ("selection", "Select · Esc to cancel")):
            self.assertTrue(ciw.idle_seat_guess("worker ana", "blocked-human", kind, prompt, lambda: False))
            for owes in (True, None):       # work waits, or it can't be told: the owner is asked as before
                self.assertFalse(ciw.idle_seat_guess("worker ana", "blocked-human", kind, prompt, lambda: owes))
            self.assertFalse(ciw.idle_seat_guess(None, "blocked-human", kind, prompt, lambda: False), "the core's own seat")
        named = ("permission", "Do you want to proceed?\n❯ 1. Yes\n  2. No\nEsc to cancel")
        self.assertFalse(ciw.idle_seat_guess("worker ana", "blocked-human", *named, lambda: False), "a real prompt")
        self.assertFalse(ciw.idle_seat_guess("worker ana", "logged-out", "unknown", "", lambda: False))

    def test_the_misfire_through_the_monitor_itself(self):
        """One pass of the real monitor over a guessed prompt: no card when the seat owes nothing, one when it does."""
        pane = "  Something nobody has seen before\n  Esc to cancel\n"
        for owes, cards in (("false", 0), ("true", 1)):
            ws = Path(tempfile.mkdtemp(prefix="pool-stuck-monitor-"))
            (ws / "state").mkdir()
            argv = ["core-input-watch.py", f"--socket={SOCK}", f"--session={NAME}", "--seat=worker ana", "--once", "--stable=1",
                    f"--out={ws / 'state' / 'w.json'}", "--quota-card-script=",
                    f"--owes-work-cmd={sys.executable} -c 'print(\"{owes}\")'"]
            health = mock.Mock(derive=lambda: {"health": "working", "signals": {"process": True}})
            with mock.patch.object(sys, "argv", argv), mock.patch.object(ciw, "capture_styled", lambda *a: pane), \
                    mock.patch.object(ciw, "_load_runtime_health", lambda: health), \
                    mock.patch.object(ciw, "session_runtime", lambda *a: "claude"), \
                    mock.patch.object(ciw, "gateway_alive", lambda *a: True), \
                    mock.patch.object(ciw, "hook_verdict", lambda *a: None), \
                    mock.patch.object(ciw, "capture_history", lambda *a, **k: pane), \
                    mock.patch.object(ciw, "send_keys", lambda *a: self.fail("typed into the pane")), \
                    mock.patch.dict(os.environ, {"SUTANDO_TMUX_SOCKET": SOCK}):
                ciw.main()
            self.assertEqual(len(manager_for(ws).active()), cards, owes)


    def test_an_answer_already_given_is_still_carried_out(self):
        """The owner pressed the card while work waited; the work is gone since: the press is not dropped."""
        p = Pool()
        req = p.seat_monitor_cards("selection", GATE)
        self.assertFalse(ciw._pressed(manager_for(p.ws), NAME))
        p.press(req, next(a.id for a in req.actions if a.kind != "open_terminal"))
        self.assertTrue(ciw._pressed(manager_for(p.ws), NAME))
        self.assertFalse(ciw._pressed(manager_for(p.ws), "another-session"))


class NoAnswerDecidesNothing(unittest.TestCase):
    def test_a_silent_tmux_keeps_the_card_and_raises_none(self):
        p = Pool()
        p.alive = None
        p.sweep(8)
        self.assertEqual(p.cards(), [])
        p.alive = False
        p.sweep(3)
        req = p.card(self)
        p.alive = None
        p.sweep(3)
        self.assertEqual(p.card(self).id, req.id)

    def test_an_unreadable_roster_closes_nothing_and_a_retired_worker_does(self):
        p = Pool()
        p.alive = False
        p.sweep(3)
        req = p.card(self)
        (p.ws / "state" / "roster.json").write_text("{")
        p.sweep()
        self.assertEqual(p.card(self).id, req.id)
        p.rows[WID]["state"] = "retired"
        p.write_roster()
        p.sweep()
        self.assertEqual(p.cards(), [])

    def test_a_card_that_could_not_be_written_is_written_by_the_next_sweep(self):
        p = Pool()
        p.alive = False
        with mock.patch.object(sc, "_request", side_effect=OSError("disk full")):
            out = p.sweep(3)
        self.assertIn("disk full", out["stuck_cards"]["errors"][WID])
        p.sweep()
        self.assertEqual(p.card(self).subject["wedge"], ps.CARD_ENDED)

    def test_one_workers_check_leaves_the_others_card_alone(self):
        p = Pool()
        p.alive = False
        p.sweep(3)
        req = p.card(self)
        other = "b" * 32
        p.rows[other] = {"state": "live", "label": "b"}
        p.write_roster()
        p.sweep(recipient=other)
        self.assertEqual(p.card(self).id, req.id)


if __name__ == "__main__":
    unittest.main()
