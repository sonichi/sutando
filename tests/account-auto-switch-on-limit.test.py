#!/usr/bin/env python3
"""A usage limit moves the core's shared sign-in to the next saved account by itself, once.

- The policy (skills/account-switch/scripts/limit_switch.py `run`) against a temporary workspace and
  Claude folder: made-up accounts, the saved-sign-in index written by the skill's own writer, and a
  fake of the card's switch (no Keychain, no token service). core_limit_hold is the real one.
- The card's `auto-switch` command (account_card.py), with that switch faked: it starts the pool's own
  worker move, and reads a tap's own refusals.
- The core's monitor (src/core-input-watch.py, one real tick at a time): one switch, one "continue",
  one line to the owner and no card; with nothing to switch to, or the setting off, today's card.

Run: python3 tests/account-auto-switch-on-limit.test.py
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "account-switch" / "scripts"
for _p in (str(REPO / "src"), str(SCRIPTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import claude_signins as signins  # noqa: E402
import core_limit_hold as clh  # noqa: E402

import core_quota_notice as cqn  # noqa: E402
import limit_switch as ls  # noqa: E402

from delivery import pane_gate  # noqa: E402

_spec = importlib.util.spec_from_file_location("ciw_account_auto_switch", str(REPO / "src" / "core-input-watch.py"))
M = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(M)

T0 = 1_800_000_000.0
ON = {ls.SETTING: "on", ls.GAP: "10"}
SEAT = "sutando-worker-0a1b2c3d"
SESSION = "sutando-core"
RULE = "─" * 40 + "\n"
FOOTER = "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents\n"
DONE = "● Sent a cross-session message.\n✻ Worked for 27s · done 6:54 PM\n"
BANNER = ("❯ task-9\n  ⎿  You've hit your usage limit · resets 3pm\n✻ Cooked for 1s\n"
          f"{RULE}❯ \n{RULE}  ⚠ Usage limit reached · Continuing automatically at 8:40pm · esc to cancel\n{FOOTER}")
IDLE = f"{DONE}{RULE}❯ \n{RULE}{FOOTER}"
# A Fable refusal and the limit menu opened under it: the menu itself names no model.
FABLE_MENU = ("❯ task-1\n  ⎿  You've reached your Fable limit. Run /usage-credits to continue or switch models with "
              "/model.\n✻ Cooked for 0s\n❯ /rate-limit-options\n  What do you want to do?\n"
              "  ❯ 1. Stop and wait for limit to reset\n    2. Wait here, then continue automatically at Nov 15 at 6am\n"
              "    3. Add funds to continue with usage credits\n  Enter to confirm · Esc to cancel\n")


def account(which: str) -> dict:
    return {"accountUuid": f"uuid-{which}", "emailAddress": f"{which.lower()}@example.test",
            "organizationUuid": f"org-{which}", "organizationName": f"Org {which}"}


def key(which: str) -> str:
    return signins.account_digest(account(which))


def label(which: str) -> str:
    return signins.label_of(account(which))


class Base(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ws = Path(td.name) / "ws"
        for d in ("state", "tasks", "results"):
            (self.ws / d).mkdir(parents=True)
        self.cfg = Path(td.name) / "claude"
        self.cfg.mkdir()
        env = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.cfg)})
        env.start()
        self.addCleanup(env.stop)
        self.expected, self.moving, self.refused, self.broken, self.switches, self.moves, self.slow = [], {}, set(), set(), [], [], 0.0
        self.sign_in("A")
        clh.record_launch_account(self.ws, key("A"))

    def sign_in(self, which):
        (self.cfg / ".claude.json").write_text(json.dumps({"oauthAccount": account(which)}))

    def save(self, *which, at=None):
        """Saved sign-ins, each used a second before the one listed before it unless `at` says when."""
        index = dict(signins._index(self.ws))
        for i, w in enumerate(which):
            index[key(w)] = {"label": label(w), "account": account(w), "fps": [],
                             "at": int((at or {}).get(w, T0 - 1000 - i))}
        signins._write_index(self.ws, index)

    def switch(self, ws, cdir, k, expect="", by=None):
        self.expected.append(expect)
        self.by = [*getattr(self, "by", []), by]
        """The card's switch, faked: a refused sign-in is marked as the real one marks it."""
        self.switches.append(k)
        time.sleep(self.slow)
        if k in self.refused:
            signins._mark_dead(ws, k)
            return False, signins.EXPIRED.format(label="it")
        if k in self.moving:
            self.sign_in(self.moving[k])
            return False, signins.MOVED.format(label="it")
        if k in self.broken:
            return False, "The previous sign-in could not be put back; ask me for the account card to check."
        (Path(cdir) / ".claude.json").write_text(json.dumps({"oauthAccount": signins._index(ws)[k]["account"]}))
        return True, "Switched."

    def run_limit(self, now=T0, seat=None, env=ON, reset_at=None, refusal=lambda: ""):
        return ls.run(self.ws, self.cfg, seat=seat, reset_at=reset_at, now=now, environ=env, refusal=refusal,
                      switch=self.switch, moves=lambda: self.moves.append(1))

    def moved_to(self, which, now=T0):
        """The core's session is on `which` now (it was launched again there)."""
        clh.record_launch_account(self.ws, key(which), now)

    def lines(self):
        return [p.read_text() for p in sorted((self.ws / "results").glob("proactive-account-auto-switch-*.txt"))]

    def on(self):
        return signins.current_key(self.cfg)


class Policy(Base):
    def test_a_limit_with_another_account_saved_switches_once_and_tells_the_owner_one_line(self):
        self.save("A", "B")
        out = self.run_limit(reset_at=T0 + 3600)
        self.assertEqual((out["status"], out["to"]), (ls.SWITCHED, key("B")))
        self.assertEqual((self.switches, self.on(), self.moves), ([key("B")], key("B"), [1]))
        self.assertEqual(self.expected, [key("A")], "the try names the account that hit its limit")
        when = cqn.reset_from_epoch(T0 + 3600, T0)
        self.assertEqual(self.lines(), [f"[dm-only]\n{label('A')} hit its usage limit (resets {when}), "
                                        f"so I switched to {label('B')}.\n"])

    def test_the_line_says_when_a_worker_keeps_the_core_from_going_back(self):
        self.save("A", "B")
        beside = self.cfg.with_name(self.cfg.name + "-workers")
        for wid, which in (("1" * 32, "A"), ("2" * 32, "B")):
            (beside / wid).mkdir(parents=True)
            (beside / wid / ".claude.json").write_text(json.dumps({"oauthAccount": account(which)}))
        named = lambda accounts, folder: (signins.current_key(folder), True)  # noqa: E731 - no Keychain here
        with mock.patch.object(signins, "_key_known", named):
            self.assertEqual(self.run_limit()["status"], ls.SWITCHED)
        self.assertTrue(self.lines()[0].endswith(
            f"so I switched to {label('B')}. Worker 11111111 is still on {label('A')}, so I can't go back to it until "
            "that worker leaves it.\n"), self.lines())

    def test_the_line_says_when_the_way_back_is_not_known(self):
        self.save("A", "B")
        beside = self.cfg.with_name(self.cfg.name + "-workers") / ("1" * 32)
        beside.mkdir(parents=True)
        with mock.patch.object(signins, "_key_known", lambda accounts, folder: ("", False)):
            self.assertEqual(self.run_limit()["status"], ls.SWITCHED)
        self.assertTrue(self.lines()[0].endswith(
            f"so I switched to {label('B')}. {signins.STAYS_UNREAD.format(label=label('A'))}\n"), self.lines())

    def test_the_line_says_when_the_sign_in_left_was_not_saved(self):
        said = signins.LEFT_UNSAVED.format(label=label("A"))
        words = f"Switched to {label('B')}. {said} Sessions follow on their next request."
        self.assertEqual(signins.said_left_unsaved(words), said)
        self.assertEqual(signins.said_left_unsaved("Switched. Sessions follow on their next request."), "")
        self.assertTrue(ls.owner_line("A", "", "B", [], said).endswith(f"so I switched to B. {said}"))

    def test_a_saved_sign_in_the_token_service_refuses_is_skipped_and_named(self):
        self.save("A", "B", "C")           # B used most recently, so it is tried first
        self.refused = {key("B")}
        out = self.run_limit()
        self.assertEqual((out["status"], out["to"], out["refused"]), (ls.SWITCHED, key("C"), 1))
        self.assertEqual(self.switches, [key("B"), key("C")])
        self.assertTrue(self.lines()[0].endswith(
            f"so I switched to {label('C')}. {label('B')}'s saved sign-in no longer works; sign in again to use it.\n"))

    def test_an_account_known_to_need_a_new_sign_in_is_never_tried(self):
        self.save("A", "B", "C")
        signins._mark_dead(self.ws, key("B"))
        self.assertEqual(self.run_limit()["to"], key("C"))
        self.assertEqual(self.switches, [key("C")])
        self.assertNotIn("no longer works", self.lines()[0], "the card already says so for that one")

    def test_a_switch_that_cannot_confirm_nothing_changed_tries_no_other_account(self):
        self.save("A", "B", "C")
        self.broken = {key("B")}
        self.assertEqual(self.run_limit()["status"], ls.UNCONFIRMED)
        self.assertEqual((self.switches, self.lines(), self.moves), ([key("B")], [], []))
        self.assertEqual(self.run_limit(now=T0 + 5)["status"], ls.RECENT, "the try stays on the ledger")
        for ok, words, same in ((None, "Already using it", True), (False, signins.MOVED.format(label="B"), True),
                                (False, signins.UNCHECKED.format(label="B", why="x"), True),
                                (False, "Couldn't switch: the sign-in could not be written.", False), (True, "", False)):
            self.assertEqual(signins.left_unchanged(ok, words), same)

    def test_a_keychain_that_does_not_answer_is_not_asked_for_every_account(self):
        self.save("A", "B", "C")
        tried = []

        def locked(ws, cdir, k, expect="", **_kw):
            tried.append(k)
            return False, f"Couldn't switch to it: its saved sign-in could not be read. Nothing changed. {signins.MAY_BE_LOCKED}"
        with mock.patch.object(self, "switch", locked):
            self.assertEqual(self.run_limit()["status"], ls.NONE)
        self.assertEqual((len(tried), self.on(), self.lines()), (1, key("A"), []))
        self.assertEqual(self.run_limit(now=T0 + 5)["status"], ls.SWITCHED, "unlocked: the next limit tries again")

    def test_a_sign_in_that_changes_under_the_switch_tries_no_other_account(self):
        self.save("A", "B", "C", "D")
        self.moving = {key("B"): "D"}             # the owner signs in to D while B is checked
        self.assertEqual(self.run_limit()["status"], ls.MOVED)
        self.assertEqual((self.switches, self.on(), self.lines(), self.moves), ([key("B")], key("D"), [], []))
        self.moving = {key("B"): "A"}             # the answer alone stops it, wherever the folder is now
        self.sign_in("A")
        self.assertEqual(self.run_limit(now=T0 + 1)["status"], ls.MOVED)
        self.assertEqual(self.switches, [key("B"), key("B")])
        self.moving, self.refused = {}, {key("B")}

        def refused_while_moving(ws, cdir, k, expect=""):
            self.sign_in("D")
            return self.switch(ws, cdir, k, expect)
        out = ls.run(self.ws, self.cfg, now=T0 + 2, environ=ON, switch=refused_while_moving)
        self.assertEqual((out["status"], self.switches[2:]), (ls.MOVED, [key("B")]), "C is not tried on D's folder")

    def test_the_cards_switch_leaves_a_folder_that_left_the_expected_account_under_its_own_lock(self):
        self.save("A", "B", "D")
        real, touched = signins.switch, []

        def late(ws, cdir, k, expect=""):
            self.sign_in("D")                      # the owner's own switch lands before the lock is taken
            with mock.patch.object(signins, "_switch", lambda *a: touched.append(a) or (True, "Switched.")):
                return real(ws, cdir, k, expect)
        out = ls.run(self.ws, self.cfg, now=T0, environ=ON, switch=late, moves=lambda: self.moves.append(1))
        self.assertEqual((out["status"], touched, self.on(), self.lines(), self.moves), (ls.MOVED, [], key("D"), [], []))

    def test_a_switch_cut_off_part_way_is_not_made_again_inside_the_gap(self):
        self.save("A", "B")
        with self.assertRaises(RuntimeError):
            ls.run(self.ws, self.cfg, now=T0, environ=ON, switch=mock.Mock(side_effect=RuntimeError("cut off")))
        self.assertEqual(self.run_limit(now=T0 + 5)["status"], ls.RECENT)
        self.assertEqual(self.switches, [])

    def test_nothing_usable_switches_nothing_and_says_nothing(self):
        self.save("A")
        self.assertEqual(self.run_limit(), {"status": ls.NONE})
        self.save("B")
        self.refused = {key("B")}
        self.assertEqual(self.run_limit(now=T0 + 1)["status"], ls.NONE)
        self.assertEqual((self.on(), self.lines(), self.moves), (key("A"), [], []))
        self.refused = set()
        signins._write_index(self.ws, {k: {**v, "dead": False} for k, v in signins._index(self.ws).items()})
        self.assertEqual(self.run_limit(now=T0 + 2)["status"], ls.SWITCHED, "a try that changed nothing spends no gap")

    def test_every_other_account_at_its_limit_names_the_earliest_reset(self):
        self.save("A", "B", "C")
        ls._keep(self.ws, {"limited": {key("B"): T0 + 7200, key("C"): T0 + 1800}, "last": {}}, T0)
        out = self.run_limit()
        self.assertEqual(out["status"], ls.ALL_LIMITED)
        self.assertEqual(out["note"], f"The other saved accounts are at their usage limit too; the earliest, "
                                      f"{label('C')}, resets {cqn.reset_from_epoch(T0 + 1800, T0)}.")
        self.assertEqual((self.switches, self.lines()), ([], []))

    def test_the_setting_off_does_nothing(self):
        self.save("A", "B")
        for off in ("off", "0", "false", "no", "OFF"):
            self.assertEqual(self.run_limit(env={ls.SETTING: off}), {"status": ls.OFF})
        self.assertEqual((self.switches, ls.limited(self.ws, T0)), ([], {}))

    def test_the_setting_is_on_by_default_and_declared_in_the_manifest(self):
        cfg = json.loads(ls.MANIFEST.read_text())["config"]
        self.assertEqual((cfg[ls.SETTING], cfg[ls.GAP], cfg[ls.ORDER]), ("on", "10", ""))
        self.assertEqual(ls.settings({}), {"on": True, "gap_s": 600.0, "order": []})
        self.assertEqual(ls.settings({ls.GAP: "not a number"})["gap_s"], 600.0)

    def test_a_second_limit_inside_the_gap_switches_nothing_and_after_it_does(self):
        self.save("A", "B", "C")
        self.run_limit()
        self.moved_to("B")
        self.assertEqual(self.run_limit(now=T0 + 300)["status"], ls.RECENT)
        self.assertEqual((self.switches, self.on()), ([key("B")], key("B")))
        self.assertIn(key("B"), ls.limited(self.ws, T0 + 300))
        self.assertEqual(self.run_limit(now=T0 + 601)["to"], key("C"))

    def test_the_account_that_hit_its_limit_is_not_picked_before_its_reset(self):
        self.save("A", "B")
        self.run_limit(reset_at=T0 + 5 * 3600)
        self.moved_to("B")
        out = self.run_limit(now=T0 + 3600, reset_at=T0 + 6 * 3600)
        self.assertEqual(out["status"], ls.ALL_LIMITED)
        self.assertIn(label("A"), out["note"])
        self.assertEqual((self.switches, self.on()), ([key("B")], key("B")))

    def test_a_reset_of_the_first_account_switches_nothing_back(self):
        self.save("A", "B")
        self.run_limit(reset_at=T0 + 3600)
        self.moved_to("B")
        self.assertEqual(ls.limited(self.ws, T0 + 3601), {}, "A's limit is over")
        self.assertEqual((self.switches, self.on()), ([key("B")], key("B")), "and the folder stays on B")
        self.assertEqual(self.run_limit(now=T0 + 7200)["to"], key("A"), "only B's own limit moves it again")

    def test_a_limit_shown_by_a_session_not_yet_on_the_folders_account_is_the_one_already_left(self):
        self.save("A", "B", "C")
        self.run_limit()
        out = self.run_limit(now=T0 + 3600)        # the core still shows A's limit an hour later
        self.assertEqual((out["status"], out["from"], out["to"]), (ls.ALREADY, key("A"), key("B")))
        self.assertEqual((self.switches, len(self.lines())), ([key("B")], 1))
        self.assertNotIn(key("B"), ls.limited(self.ws, T0 + 3600), "B is not blamed for A's limit")

    def test_two_sessions_reporting_one_limit_make_exactly_one_switch(self):
        self.save("A", "B", "C")
        clh.record_launch_account(self.ws, key("A"), seat=SEAT, config_dir=str(self.cfg))
        self.slow, out = 0.2, {}
        threads = [threading.Thread(target=lambda s=s: out.__setitem__(s, self.run_limit(seat=s)))
                   for s in (None, SEAT)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(o["status"] for o in out.values()), [ls.ALREADY, ls.SWITCHED])
        self.assertEqual((self.switches, len(self.lines()), self.moves), ([key("B")], 1, [1]))

    def test_a_worker_on_a_folder_of_its_own_switches_nothing(self):
        self.save("A", "B")
        own = self.cfg.parent / "own"
        own.mkdir()
        clh.record_launch_account(self.ws, key("A"), seat=SEAT, config_dir=str(own))
        self.assertEqual(self.run_limit(seat=SEAT)["status"], ls.UNSUPPORTED)
        self.assertEqual(self.switches, [])

    def test_a_session_whose_account_is_not_on_record_switches_nothing(self):
        self.save("A", "B")
        (self.ws / "state" / clh.LAUNCH_ACCOUNT_FILE).unlink()
        self.assertEqual(self.run_limit(), {"status": ls.UNREAD})

    def test_a_switch_from_the_card_under_way_stops_the_automatic_one(self):
        self.save("A", "B")
        self.assertEqual(self.run_limit(refusal=lambda: ls.SWITCH_BUSY)["status"], ls.BUSY)
        self.assertEqual(self.run_limit(refusal=lambda: "api-key")["status"], ls.UNSUPPORTED)
        self.assertEqual(self.switches, [])

    def test_an_open_continue_from_an_earlier_switch_stops_it_until_it_closes(self):
        self.save("A", "B", "C")
        clh.observe_session_switch(self.ws, None, T0 - 60)
        self.sign_in("B")                              # the owner's own switch, a minute ago
        clh.observe_session_switch(self.ws, None, T0 - 45)   # on record before the core was launched again
        self.moved_to("B", T0 - 30)
        claim = clh.claim_account_continue(self.ws, T0 - 20, stopped_line=True)
        self.assertTrue(claim)
        clh.settle_account_continue(self.ws, claim, "unknown", T0 - 20)
        out = self.run_limit()
        self.assertEqual((out["status"], out["why"], self.switches), (ls.BUSY, "continue-open", []))
        self.assertEqual(clh.confirm_account_continue(self.ws, True, T0 + 1), "resumed")
        self.assertEqual(self.run_limit(now=T0 + 2)["status"], ls.SWITCHED)

    def session_after_a_move(self, to, gen=1):
        """The core, not launched again, confirmed on `to` since its folder moved there."""
        import json as _json
        epoch = clh.last_signin_change(self.ws, self.cfg)["epoch"]
        (self.ws / "state" / clh.SIGNIN_USE_FILE).write_text(_json.dumps({
            "launched_at": clh._launch_record(self.ws)["at"], "gen": gen, "to": key(to), "epoch": epoch,
            "requests_ms": 9.0, "grown": 2, "confirmed": T0 - 600}))

    def test_a_limit_after_the_folder_moved_under_the_session_marks_no_account_and_moves_nothing_however_late(self):
        self.save("A", "B", "C")
        clh.observe_session_switch(self.ws, None, T0 - 7200)
        self.sign_in("B")                              # the folder moves; the core is not launched again
        clh.observe_session_switch(self.ws, None, T0 - 3600)
        self.session_after_a_move("B")
        self.assertEqual(clh.limit_account(self.ws), key("B"), "confirmed on B: the limit reads as B's")
        for now in (T0 - 3400, T0, T0 + 3601, T0 + 86400):   # the same failure, or a new one: it names no request
            out = self.run_limit(now=now, reset_at=now + 3600)
            self.assertEqual((out["status"], self.switches, self.moves), (ls.UNATTRIBUTED, [], []), now)
            self.assertEqual(ls.limited(self.ws, now), {}, "neither account is marked limited")
            self.assertEqual(self.on(), key("B"), "and the folder stays where it is")
            self.assertNotIn(out["status"], cqn.AUTO_HANDLED, "so the monitor's own limit card tells the owner")

    def test_once_the_session_is_launched_again_its_limit_marks_the_folders_account_and_switches(self):
        self.save("A", "B", "C")
        clh.observe_session_switch(self.ws, None, T0 - 7200)
        self.sign_in("B")
        clh.observe_session_switch(self.ws, None, T0 - 3600)
        self.session_after_a_move("B")
        self.assertEqual(self.run_limit(reset_at=T0 + 3600)["status"], ls.UNATTRIBUTED)
        self.moved_to("B", T0 - 60)                    # launched again, on B
        out = self.run_limit(reset_at=T0 + 3600)
        self.assertEqual((out["status"], out["from"], self.switches), (ls.SWITCHED, key("B"), [out["to"]]))
        self.assertIn(key("B"), ls.limited(self.ws, T0 + 1), "B's own limit")

    def test_a_switch_record_corrupted_after_an_away_and_back_cannot_repair_itself_into_no_change(self):
        """The folder went A, B, A under the core. The record is corrupted, a monitor's reading rewrites it,
        and a late failure of B arrives."""
        self.save("A", "B", "C")
        clh.observe_session_switch(self.ws, None, T0 - 7200)
        self.sign_in("B")
        clh.observe_session_switch(self.ws, None, T0 - 3600)
        self.sign_in("A")
        clh.observe_session_switch(self.ws, None, T0 - 1800)
        record = self.ws / "state" / clh.SWITCH_FILE
        for broken in ("{not json", "[]", "null"):
            record.write_text(broken)
            clh.observe_session_switch(self.ws, None, T0 - 60)  # the monitor's repair
            out = self.run_limit(reset_at=T0 + 3600)
            self.assertEqual((out["status"], self.switches, self.moves), (ls.UNATTRIBUTED, [], []), broken)
            self.assertEqual(ls.limited(self.ws, T0), {}, "neither account is marked limited")
            self.assertEqual(self.on(), key("A"))
            self.assertFalse(clh.limit_attributable(self.ws))

    def test_a_limit_first_recorded_after_a_relaunch_is_unattributed(self):
        self.save("A", "B")
        clh.observe_session_switch(self.ws, None, T0 - 60)
        self.sign_in("B")
        self.moved_to("B", T0 - 30)                    # launched again before anything read the change
        clh.observe_session_switch(self.ws, None, T0 - 20)
        self.assertEqual(self.run_limit()["status"], ls.UNATTRIBUTED, "what was read between is not known")
        self.assertEqual((self.switches, ls.limited(self.ws, T0)), ([], {}))

    def test_the_order_is_most_recently_used_unless_the_owner_set_one(self):
        self.save("A", "B", "C", "D", at={"B": T0 - 300, "C": T0 - 100, "D": T0 - 200})
        rows = signins.saved(self.ws, self.cfg, key("A"))
        tried = lambda order: [r["label"] for r in ls.candidates(rows, {}, signins.used_at(self.ws), order)]  # noqa: E731
        self.assertEqual(tried([]), [label("C"), label("D"), label("B")])
        self.assertEqual(tried(["d@example.test", "b@"]), [label("D"), label("B"), label("C")])
        self.assertEqual(self.run_limit(env={**ON, ls.ORDER: "B@example.test"})["to"], key("B"))


class NearestReset(Base):
    """Among the accounts a switch may try, the one whose usage window resets soonest goes first, read
    from the entry the quota record keeps per login (written here by its own writer)."""

    def quota(self, which, weekly=None, session=None, used=10.0, refused_at=None):
        """`which`'s entry: its weekly and 5-hour resets (seconds after T0), and a refusal seen at `refused_at`."""
        import quota_record as qr
        limits = {name: {"used_percentage": used, "resets_at": T0 + at}
                  for name, at in (("seven_day", weekly), ("five_hour", session)) if at is not None}

        def build(seed):
            rec = qr.record_from_statusline(seed, {"rate_limits": limits}, T0 - 60)
            return qr.record_with_rate_limit(rec, T0 + refused_at) if refused_at is not None else rec
        path = qr.quota_path(self.ws)
        qr.write_atomic(path, qr.route(qr.read(path), key(which), False, build, identity=None))

    def tried(self, env=ON, now=T0):
        cfg = ls.settings(env)
        rows = signins.saved(self.ws, self.cfg, key("A"))
        resets, full = ls.quota_resets(self.ws, [r["key"] for r in rows if not r["current"]], now)
        return [r["label"] for r in ls.candidates(rows, full, signins.used_at(self.ws), cfg["order"], resets)]

    def test_the_account_whose_weekly_window_resets_soonest_is_tried_first(self):
        self.save("A", "B", "C", "D")              # by last use alone: B, C, D
        self.quota("B", weekly=5 * 86400)
        self.quota("C", weekly=3 * 86400)
        self.quota("D", weekly=86400)
        self.assertEqual(self.tried(), [label("D"), label("C"), label("B")])
        self.assertEqual(self.run_limit()["to"], key("D"))

    def _switches_in_five_hours(self, names, row):
        """Every account really limited, none naming a reset: each limit comes with the account's week at 96% read
        just before it, and a lagging report a minute after it (week 90%, 5-hour row `row`: None, or (percent, reset
        seconds after the limit or None)). One limit event every 11 minutes, on the account in use."""
        import quota_record as qr
        path = qr.quota_path(self.ws)
        on, switched = names[0], 0
        for step in range(0, 5 * 3600, 11 * 60):
            now = T0 + step

            def limit(seed):
                rec = qr.record_from_statusline(seed, {"rate_limits": {"seven_day": {
                    "used_percentage": 96.0, "resets_at": T0 + 86400}}}, now - 60, by_reply=True)
                return qr.record_with_rate_limit(rec, now - 5)
            qr.write_atomic(path, qr.route(qr.read(path), key(on), False, limit, identity=None))
            out = self.run_limit(now=now)
            rows = [{"kind": "weekly_all", "percent": 90, "resets_at": qr.iso(T0 + 86400)}]
            if row is not None:
                rows.append({"kind": "session", "percent": row[0],
                             "resets_at": None if row[1] is None else qr.iso(now + row[1])})
            lanes = qr.lanes_from_usage_report({"rate_limits": {"limits": rows}})
            qr.write_atomic(path, qr.route(qr.read(path), key(on), False, lambda e: qr.record_from_usage_report(
                e, lanes, now + 60, 1800) or e, identity=None))
            if out["status"] == ls.SWITCHED:
                switched += 1
                on = next(w for w in names if key(w) == out["to"])
                self.moved_to(on, now)
        return switched

    def test_the_number_of_switches_with_lagging_reports_is_main_s_in_every_case(self):
        # main's counts, measured by running this same simulation on origin/main at 820ccaaf: stored refusals hold
        # both accounts and reports free nothing there, so the deciding side must give the same numbers here
        for names, want in (("AB", 1), ("ABC", 2)):
            for rname, row in (("20%", (20, 3 * 3600)), ("100%, no reset", (100, None)), ("absent", None)):
                with self.subTest(accounts=names, row=rname):
                    self.setUp()
                    self.save(*names)
                    self.assertEqual(self._switches_in_five_hours(list(names), row), want)

    def test_the_account_choice_reads_what_main_reads_for_records_with_and_without_reports(self):
        import quota_record as qr
        T = T0

        def line(w, five=None):
            limits = {"seven_day": {"used_percentage": w, "resets_at": T + 86400}}
            if five is not None:
                limits["five_hour"] = {"used_percentage": five, "resets_at": T + 7200}
            return {"rate_limits": limits}

        def rep(rows):
            return qr.lanes_from_usage_report({"rate_limits": {"limits": rows}})

        def wk(p):
            return {"kind": "weekly_all", "percent": p, "resets_at": qr.iso(T + 86400)}

        def ses(p, r):
            return {"kind": "session", "percent": p, "resets_at": qr.iso(r)}

        def stored(w, five=None, at=T - 600):
            return qr.record_from_statusline({}, line(w, five), at, by_reply=True)
        refused = qr.record_with_rate_limit(stored(96), T - 300)
        cases = {
            "none": {}, "stored96": stored(96, 40), "stored100": stored(100, 40),
            "stored99_report36": qr.record_from_usage_report(stored(99, 40), rep([wk(36)]), T - 30, 1800),
            "stored100_report36": qr.record_from_usage_report(stored(100, 40), rep([wk(36)]), T - 30, 1800),
            "refused_report90_row20": qr.record_from_usage_report(refused, rep([wk(90), ses(20, T + 3 * 3600)]), T - 200, 1800),
            "refused_report90_row100": qr.record_from_usage_report(refused, rep([wk(90), ses(100, T + 4 * 3600)]), T - 200, 1800),
            "report_only_100row": qr.record_from_usage_report(qr.record_from_statusline({}, line(50, 10), T - 600),
                                                              rep([wk(50), ses(100, T + 3600)]), T - 100, 1800),
            "stale_report": qr.record_from_usage_report(stored(99, 40, T - 9000), rep([wk(36)]), T - 8000, 1800)}
        main = {"none": [{}, {}], "stored96": [{"A": T + 86400}, {}], "stored100": [{"A": T + 86400}, {"A": T + 86400}],
                "stored99_report36": [{"A": T + 86400}, {}], "stored100_report36": [{"A": T + 86400}, {"A": T + 86400}],
                "refused_report90_row20": [{"A": T + 86400}, {"A": T + 86400}],
                "refused_report90_row100": [{"A": T + 86400}, {"A": T + 86400}],
                "report_only_100row": [{"A": T + 86400}, {}], "stale_report": [{"A": T + 86400}, {}]}   # measured on origin/main at 820ccaaf
        for name, rec in cases.items():
            with self.subTest(name):
                self.setUp()
                self.save("A", "B")
                if rec:
                    path = qr.quota_path(self.ws)
                    qr.write_atomic(path, qr.route(qr.read(path), key("A"), False, lambda e: rec, identity=None))
                soonest, full = ls.quota_resets(self.ws, [key("A")], T)
                got = [{"A": v for v in d.values()} for d in (soonest, full)]
                self.assertEqual(got, main[name])

    def test_the_account_choice_cannot_see_the_shown_week(self):
        import quota_record as qr
        import quota_status as qs
        self.save("A", "B")
        rec = qr.record_from_statusline({}, {"rate_limits": {"seven_day": {
            "used_percentage": 100, "resets_at": T0 + 86400}}}, T0 - 600, by_reply=True)
        path = qr.quota_path(self.ws)
        qr.write_atomic(path, qr.route(qr.read(path), key("A"), False, lambda e: rec, identity=None))
        fake = ({"used_pct": 1.0, "resets_at": int(T0 + 60)}, T0)
        with mock.patch.object(qs, "shown_week", return_value=fake):
            soonest, full = ls.quota_resets(self.ws, [key("A")], T0)
        self.assertEqual((soonest, full), ({key("A"): T0 + 86400}, {key("A"): T0 + 86400}))

    def test_the_weekly_reset_decides_before_the_five_hour_one(self):
        self.save("A", "B", "C")
        self.quota("B", weekly=4 * 86400, session=600)
        self.quota("C", weekly=2 * 86400, session=3 * 3600)
        self.assertEqual(self.tried(), [label("C"), label("B")])
        self.quota("B", session=7200)              # no weekly window on record: its 5-hour one stands in
        self.assertEqual(self.tried(), [label("B"), label("C")])

    def test_an_account_with_no_known_reset_comes_after_those_with_one_in_todays_order(self):
        self.save("A", "B", "C", "D")
        self.quota("D", weekly=6 * 86400)
        self.assertEqual(self.tried(), [label("D"), label("B"), label("C")])

    def test_a_reset_that_has_passed_does_not_count(self):
        self.save("A", "B", "C")
        self.quota("C", weekly=3600, session=600)
        self.assertEqual(self.tried(), [label("C"), label("B")])
        self.assertEqual(self.tried(now=T0 + 3601), [label("B"), label("C")], "past both: today's order")
        self.quota("B", weekly=-60, session=1800)  # its weekly reset passed, its 5-hour one is ahead
        self.assertEqual(self.tried(), [label("B"), label("C")])

    def test_the_owners_order_still_comes_first_and_last_use_breaks_a_tie(self):
        self.save("A", "B", "C", "D")
        self.quota("C", weekly=86400)
        self.quota("D", weekly=86400)
        self.quota("B", weekly=9 * 86400)
        self.assertEqual(self.tried(), [label("C"), label("D"), label("B")], "C and D tie: C was used last")
        self.assertEqual(self.tried({**ON, ls.ORDER: "b@example.test"}), [label("B"), label("C"), label("D")])

    def test_an_account_the_record_shows_refused_or_used_up_is_not_tried_before_its_reset(self):
        self.save("A", "B", "C", "D")
        self.quota("B", weekly=86400, used=100.0)
        self.quota("C", weekly=2 * 86400, session=3600, refused_at=-30)
        self.assertEqual(self.tried(), [label("D")])
        self.assertEqual(self.run_limit()["to"], key("D"))
        self.assertEqual(ls.limited(self.ws, T0), {key("A"): T0 + ls.UNKNOWN_RESET_S}, "not copied to the ledger")
        self.assertIn(label("B"), self.tried(now=T0 + 86401), "B's window reset")

    def test_every_other_account_used_up_names_the_earliest_reset(self):
        self.save("A", "B")
        self.quota("B", weekly=86400, used=100.0)
        out = self.run_limit()
        self.assertEqual(out["status"], ls.ALL_LIMITED)
        self.assertIn(f"the earliest, {label('B')}, resets {cqn.reset_from_epoch(T0 + 86400, T0)}", out["note"])
        self.assertEqual(self.switches, [])

    def test_a_record_still_at_the_workspace_root_is_read_as_the_account_card_reads_it(self):
        import quota_record as qr
        self.save("A", "B", "C")
        self.quota("C", weekly=3600)
        qr.quota_path(self.ws).rename(self.ws / qr.QUOTA_FILE)
        self.assertEqual(self.tried(), [label("C"), label("B")])

    def test_a_record_that_cannot_be_read_keeps_todays_order(self):
        import quota_record as qr
        self.save("A", "B", "C")
        qr.quota_path(self.ws).write_text("{not json")
        self.assertEqual(self.tried(), [label("B"), label("C")])
        qr.quota_path(self.ws).write_text(json.dumps({"accounts": {key("C"): "x", key("B"): {"headers": 3}}}))
        self.assertEqual(self.tried(), [label("B"), label("C")])
        self.quota("C", weekly=3600)
        import quota_status
        with mock.patch.object(quota_status, "project", side_effect=RuntimeError("reader broke")):
            self.assertEqual(self.tried(), [label("B"), label("C")])
        self.assertEqual(self.tried(), [label("C"), label("B")])


class Command(Base):
    """account_card.py's `auto-switch`: the tap's own switch and worker move, and its refusals."""

    def setUp(self):
        super().setUp()
        import account_card
        import skill_config
        self.card = account_card
        self.started = []
        for target, name, value in ((account_card, "claude_core_dir", lambda: self.cfg),
                                    (account_card, "runtime", lambda: "claude"),
                                    (account_card, "_emit", lambda payload, code=0: self.out.append(payload) or code),
                                    (signins, "switch", self.switch),
                                    (skill_config, "dotenv_value", lambda *a, **k: "")):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.out = []

    def popen(self, argv, **kw):
        self.started.append(argv)
        return mock.Mock(pid=4242)

    def test_the_command_switches_through_the_cards_switch_and_starts_the_pools_worker_move(self):
        self.save("A", "B")
        with mock.patch.dict(os.environ, ON):
            code = self.card.main(["--workspace", str(self.ws), "auto-switch", "--reset", "5:50 PM"],
                                  popen=self.popen, clock=lambda: T0)
        self.assertEqual((code, self.out[0]["status"], self.switches), (0, ls.SWITCHED, [key("B")]))
        self.assertEqual(self.by, ["auto"], "an automatic switch is recorded as one")
        self.assertEqual(len(self.started), 1)
        self.assertEqual(self.started[0][1:], [str(self.card.MOVE_SCRIPT), "--workspace", str(self.ws), "--repo",
                                              str(REPO), "follow"])
        self.assertIn("(resets 5:50 PM)", self.lines()[0])

    def test_a_tap_that_would_not_switch_in_place_is_the_automatic_switchs_refusal_too(self):
        self.assertEqual(self.card.tap_refusal(self.ws, self.cfg, T0), "")
        with signins._locked(self.ws):
            self.assertEqual(self.card.tap_refusal(self.ws, self.cfg, T0), ls.SWITCH_BUSY)
        self.assertEqual(self.card.tap_refusal(self.ws, None, T0), "not-self-run")
        (self.cfg / signins.CREDENTIALS_FILE).write_text("")
        self.assertEqual(self.card.tap_refusal(self.ws, self.cfg, T0), "restarts")


class Episode(unittest.TestCase):
    """core_quota_notice.AutoSwitch: one ask per limit episode, and how long its card waits."""

    def auto(self, answers):
        self.asked = []

        def ask(reset="", reset_at=None):
            self.asked.append((reset, reset_at))
            return answers.pop(0)
        return cqn.AutoSwitch(ask, log=lambda *a: None)

    def test_a_switch_holds_the_card_for_the_settle_time_only_and_is_asked_once(self):
        a = self.auto([{"status": "switched"}])
        self.assertEqual(a.step("3pm", T0 + 9, now=T0), (True, ""))
        self.assertEqual(a.step(now=T0 + cqn.AUTO_SETTLE_S - 1), (True, ""))
        self.assertEqual(a.step(now=T0 + cqn.AUTO_SETTLE_S), (False, ""), "still at its limit: the card follows")
        self.assertEqual(self.asked, [("3pm", T0 + 9)])

    def test_a_refusal_holds_nothing_and_its_note_leads_the_card(self):
        for status in ("off", "none", "recent", "unsupported", "unread", "all-limited", ""):
            a = self.auto([{"status": status, "note": "N"}])
            self.assertEqual(a.step(now=T0), (False, "N"))
            self.assertEqual(a.step(now=T0 + 60), (False, "N"))
            self.assertEqual(len(self.asked), 1)

    def test_busy_is_asked_again_after_a_wait_and_carded_once_the_settle_time_is_up(self):
        a = self.auto([{"status": "busy"}, {"status": "busy"}, {"status": "switched"}])
        self.assertEqual(a.step(now=T0)[0], True)
        self.assertEqual(a.step(now=T0 + cqn.AUTO_RETRY_S - 1)[0], True)
        self.assertEqual(len(self.asked), 1)
        a.step(now=T0 + cqn.AUTO_RETRY_S)
        self.assertEqual(a.step(now=T0 + 2 * cqn.AUTO_RETRY_S)[0], True)
        self.assertEqual(len(self.asked), 3)
        b = self.auto([{"status": "busy"}])
        b.step(now=T0)
        self.assertEqual(b.step(now=T0 + cqn.AUTO_SETTLE_S)[0], False)

    def test_an_ask_that_fails_is_a_refusal_and_a_cleared_episode_asks_again(self):
        a = cqn.AutoSwitch(lambda *x: 1 / 0, log=lambda *x: None)
        self.assertEqual(a.step(now=T0), (False, ""))
        b = self.auto([{"status": "switched"}, {"status": "none"}])
        b.step(now=T0)
        b.clear()
        self.assertEqual(b.step(now=T0 + 1), (False, ""))

    def test_the_injected_command_is_asked_with_the_seat_and_the_reset(self):
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)
            return mock.Mock(stdout='{"status": "switched"}\n', returncode=0)
        ask = cqn.auto_asker(["py", "card.py"], "/ws", SEAT, log=lambda *a: None, run=run)
        self.assertEqual(ask("3:00 PM", 12.0), {"status": "switched"})
        self.assertEqual(calls, [["py", "card.py", "--workspace", "/ws", "auto-switch", "--seat", SEAT,
                                  "--reset", "3:00 PM", "--reset-at", "12.0"]])
        hung = cqn.auto_asker(["x"], "/ws", log=lambda *a: None,
                              run=mock.Mock(side_effect=subprocess.TimeoutExpired("x", 1)))
        self.assertEqual(hung(), {})


class _RH:
    TMUX_SOCKET = SESSION = None

    def derive(self):
        return {"health": "idle", "signals": {"process": True}}


class Monitor(Base):
    """The core's own monitor, one real tick at a time; only the pane, the key sender, the card sender
    and the account command (run in process on the fakes above) are stood in for."""

    def setUp(self):
        super().setUp()
        self.out = str(self.ws / "state" / "core-supervisor.json")
        self.typed, self.cards, self.asks, self.env = [], [], [], ON
        real = subprocess.Popen
        p = mock.patch("subprocess.Popen", side_effect=lambda cmd, **kw: None if "relaunch" in cmd else real(cmd, **kw))
        p.start()
        self.addCleanup(p.stop)
        import limit_auto_switch
        import runtime_models
        self.offer = []
        for target, name, value in ((limit_auto_switch, "setting_on", lambda run=None: False),
                                    (runtime_models, "entries", lambda *a: [{"key": "fable", "model": "Fable 1"}] + self.offer)):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def deliver(self, line, session, runtime, **kw):
        stopped = pane_gate.limit_holds(self.pane, pane_gate.CLAUDE) or pane_gate.stopped_by_sign_in(self.pane, pane_gate.CLAUDE)
        code = 0 if stopped else 8
        if code == 0:
            self.typed.append(line)
        return pane_gate.Outcome(pane_gate.EXIT_STATUS.get(code, "failed"), code, "")

    def asker(self, argv, workspace, seat="", log=print, run=None):
        def ask(reset="", reset_at=None):
            self.asks.append(reset)
            return ls.run(self.ws, self.cfg, seat=seat or None, reset_at=reset_at, reset=reset, environ=self.env,
                          switch=self.switch, moves=lambda: self.moves.append(1))
        return ask

    def sender(self, argv, workspace, log=print, run=None):
        def send(text, signed_out=False):
            self.cards.append(text)
            return True
        return send

    def tick(self, pane, extra=("--no-chat-escalation",)):
        self.pane = pane
        argv = ["core-input-watch.py", "--socket", "/tmp/x.sock", "--session", SESSION, "--out", self.out,
                "--once", "--stable", "1", *extra]
        with mock.patch.object(M, "capture_styled", lambda s, sess: pane), \
                mock.patch.object(M, "_load_runtime_health", lambda: _RH()), \
                mock.patch.object(M, "gateway_alive", lambda *a: True), \
                mock.patch.object(M, "_ensure_tmux_on_path", lambda: None), \
                mock.patch.object(M, "session_runtime", lambda *a: "claude"), \
                mock.patch.object(M, "send_keys", lambda *a: False), \
                mock.patch.object(M, "_pg_deliver", side_effect=self.deliver), \
                mock.patch.object(M.core_quota_notice, "auto_asker", self.asker), \
                mock.patch.object(M.core_quota_notice, "card_sender", self.sender), \
                mock.patch.object(sys, "argv", argv):
            M.main()

    def test_a_limit_is_one_switch_one_continue_one_line_and_no_card(self):
        self.save("A", "B", "C")
        for _ in range(4):
            self.tick(BANNER)
        self.assertEqual((self.switches, self.on()), ([key("B")], key("B")))
        self.assertEqual(self.typed, ["continue"])
        self.assertEqual(len(self.lines()), 1)
        self.assertIn(f"so I switched to {label('B')}.", self.lines()[0])
        self.assertEqual((self.cards, self.moves), ([], [1]))
        self.assertIsNone(clh.active_hold(self.ws), "nothing is paused for a limit that was switched away from")

    def test_with_chat_escalation_the_monitors_own_limit_card_is_not_raised_either(self):
        self.save("A", "B")
        for _ in range(3):
            self.tick(BANNER, extra=())
        cards = [r for r in M._hitl_manager(self.out).active() if (r.subject or {}).get("session") == SESSION]
        self.assertEqual((cards, self.cards, self.switches), ([], [], [key("B")]))

    def test_a_models_own_limit_switches_no_account_while_another_model_can_go_on(self):
        self.save("A", "B")
        self.offer = [{"arg": "claude-opus-4-6", "label": "Opus 4.6", "model": "Opus 4.6"}]
        self.tick(FABLE_MENU)
        self.tick(FABLE_MENU)
        self.assertEqual((self.asks, self.switches, self.on(), self.lines()), ([], [], key("A"), []))
        self.assertEqual(len(self.cards), 1)
        self.assertIn("Only Fable is at its limit, so I did not switch accounts", self.cards[0])

    def test_a_models_own_limit_with_no_other_model_still_switches_the_account(self):
        self.save("A", "B")
        self.tick(FABLE_MENU)
        self.assertEqual((self.switches, self.on()), ([key("B")], key("B")))

    def test_an_account_wide_limit_still_switches_the_account_with_other_models_offered(self):
        self.save("A", "B")
        self.offer = [{"arg": "claude-opus-4-6", "label": "Opus 4.6", "model": "Opus 4.6"}]
        self.tick(BANNER)
        self.assertEqual((self.switches, self.on()), ([key("B")], key("B")))

    def test_a_worker_at_a_models_own_limit_asks_for_no_account_switch(self):
        settled = ("blocked-human", "usage-limit", "You've reached your Fable limit · resets 3am")
        asked = []
        auto = cqn.AutoSwitch(lambda *a: asked.append(a) or {"status": "switched"}, log=lambda *a: None)
        self.offer = [{"arg": "claude-opus-4-6", "label": "Opus 4.6", "model": "Opus 4.6"}]
        M.limit_reply_step(self.ws, settled, settled, BANNER, "claude", now=time.time(), seat=SEAT,
                           label="worker One", retry_cmd=["true"], auto=auto)
        self.assertEqual(asked, [])

    def test_the_episode_ends_once_the_pane_works_again(self):
        auto = cqn.AutoSwitch(lambda *a: {"status": "switched"}, log=lambda *a: None)
        settled = ("blocked-human", "usage-limit", BANNER)
        M.limit_reply_step(self.ws, settled, settled, BANNER, "claude", auto=auto)
        self.assertTrue(auto.held())
        M.limit_reply_step(self.ws, ("idle-ready", None, None), ("idle-ready", None, None), IDLE, "claude", auto=auto)
        self.assertEqual((auto.memo, auto.held()), ({}, False))

    def test_with_no_other_account_the_card_is_todays_word_for_word(self):
        self.save("A")
        self.tick(BANNER)
        self.tick(BANNER)
        self.env = {ls.SETTING: "off"}
        (self.ws / "state" / "core-quota-card.json").unlink()
        self.tick(BANNER)
        self.assertEqual(len(self.cards), 2)
        self.assertEqual(self.cards[0], self.cards[1], "nothing usable reads exactly as the setting off does")
        self.assertRegex(self.cards[0], r"^Claude Code has reached its usage limit \(resets [^)]+\), so I can't "
                                        r"answer until then\. Switch to another account to go on now\.$")
        self.assertEqual((self.switches, self.typed, self.lines()), ([], [], []))

    def test_the_setting_off_sends_the_card_and_switches_nothing(self):
        self.save("A", "B")
        self.env = {ls.SETTING: "off"}
        self.tick(BANNER)
        self.assertEqual((len(self.cards), self.switches, self.on(), self.lines()), (1, [], key("A"), []))

    def test_every_account_limited_sends_the_card_with_the_earliest_reset(self):
        self.save("A", "B")
        ls._keep(self.ws, {"limited": {key("B"): time.time() + 7200}, "last": {}}, time.time())
        self.tick(BANNER)
        self.assertEqual((len(self.cards), self.switches), (1, []))
        self.assertIn(f"The other saved accounts are at their usage limit too; the earliest, {label('B')}, resets ",
                      self.cards[0])

    def test_a_pane_that_shows_no_limit_asks_for_nothing(self):
        self.save("A", "B")
        self.tick(IDLE)
        self.assertEqual((self.asks, self.switches), ([], []))

    def test_a_passive_monitor_asks_for_nothing(self):
        self.save("A", "B")
        self.tick(BANNER, extra=("--no-chat-escalation", "--no-auto-answer"))
        self.assertEqual((self.asks, self.switches), ([], []))

    def test_a_card_held_for_a_switch_follows_once_the_settle_time_is_up(self):
        settled = ("blocked-human", "usage-limit", BANNER)
        auto = cqn.AutoSwitch(lambda *a: {"status": "switched"}, log=lambda *a: None)
        quota = cqn.QuotaNotice(self.ws, "Claude Code", self.sender(None, None), log=lambda *a: None, runtime="claude")
        step = lambda at: M.limit_reply_step(self.ws, settled, settled, BANNER, "claude", now=at, quota=quota, auto=auto)  # noqa: E731
        now = time.time()
        step(now)
        step(now + cqn.AUTO_SETTLE_S - 1)
        self.assertEqual((self.cards, clh.active_hold(self.ws, now)), ([], None))
        step(now + cqn.AUTO_SETTLE_S)
        self.assertEqual(len(self.cards), 1)

    def test_a_worker_seat_reports_its_limit_and_is_not_paused_while_the_switch_settles(self):
        settled = ("blocked-human", "usage-limit", BANNER)
        asked = []
        auto = cqn.AutoSwitch(lambda *a: asked.append(a) or {"status": "already"}, log=lambda *a: None)
        now = time.time()
        M.limit_reply_step(self.ws, settled, settled, BANNER, "claude", now=now, seat=SEAT, label="worker One",
                           retry_cmd=["true"], auto=auto)
        self.assertEqual((len(asked), clh.active_hold(self.ws, now, SEAT)), (1, None))
        M.limit_reply_step(self.ws, settled, settled, BANNER, "claude", now=now + cqn.AUTO_SETTLE_S, seat=SEAT,
                           label="worker One", retry_cmd=["true"], auto=auto)
        self.assertIsNotNone(clh.active_hold(self.ws, now + cqn.AUTO_SETTLE_S, SEAT), "then paused as before")


if __name__ == "__main__":
    unittest.main()
