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
from _helpers.launch_seat import seat_env  # noqa: E402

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
        env = mock.patch.dict(os.environ, seat_env(self.cfg, self.ws))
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

    def test_a_renewed_sign_in_that_was_lost_on_the_way_reaches_the_owner(self):
        self.save("A", "B", "C")
        told = ls.MAY_NOT_WORK.format(label=label("B"))
        for name, said, then, status, lines in (
                ("another is switched to", signins.HELD, "C", ls.SWITCHED, 1),
                ("none is", signins.HELD, "", ls.NONE, 0), ("it moved", signins.MOVED, "", ls.MOVED, 0),
                ("not confirmed", "The previous sign-in could not be put back.", "", ls.UNCONFIRMED, 0)):
            words = said.format(label="B", who="the core").replace("Nothing changed.", signins.AS_WAS)

            def lost(ws, cdir, k, expect="", **_kw):
                if k == key("B"):
                    return False, words + signins.RENEWAL_LOST.format(label="B")
                return self.switch(ws, cdir, k, expect) if then else (False, signins.HELD.format(label="C", who="the core"))
            with self.subTest(case=name):
                self.sign_in("A")
                ledger, before = self.ws.joinpath(*ls.LEDGER), len(self.lines())
                ledger.unlink(missing_ok=True)
                sent = []
                out = ls.run(self.ws, self.cfg, now=T0, environ=ON, switch=lost, moves=lambda: None,
                             tell=lambda ws, line, now: sent.append(line) or True)
                self.assertEqual((out["status"], len(sent), len(self.lines())), (status, lines, before), out)
                self.assertIn(told, sent[0] if sent else out["note"], "the line, or the note the limit card opens with")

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

    def session_after_a_move(self, to, moved_at, gen=1):
        """The core, not launched again, with two requests finished since its folder moved to `to`."""
        import json as _json
        self.transcript = self.ws / "transcript.jsonl"
        epoch = clh.last_signin_change(self.ws, self.cfg)["epoch"]
        (self.ws / "state" / clh.SIGNIN_USE_FILE).write_text(_json.dumps({
            "launched_at": clh._launch_record(self.ws)["at"], "gen": gen, "to": key(to), "epoch": epoch,
            "requests_ms": 9.0, "grown": 2, "transcript": str(self.transcript)}))
        self.entries = 0

    def turn_ends_on_a_limit(self, began, failed):
        """A turn begun at `began` ends at `failed` on a usage limit, as the CLI writes both entries."""
        import json as _json
        from datetime import datetime, timezone
        stamp = lambda at: datetime.fromtimestamp(at, tz=timezone.utc).isoformat()  # noqa: E731
        self.entries += 2
        prompt, failure = f"e{self.entries - 1}", f"e{self.entries}"
        with open(self.transcript, "a") as fh:
            fh.write(_json.dumps({"type": "user", "uuid": prompt, "parentUuid": None, "timestamp": stamp(began),
                                  "message": {"content": "carry on"}}) + "\n")
            fh.write(_json.dumps({"type": "assistant", "uuid": failure, "parentUuid": prompt, "timestamp": stamp(failed),
                                  "isApiErrorMessage": True, "error": "rate_limit",
                                  "message": {"model": "<synthetic>", "content": []}}) + "\n")

    def test_a_limit_from_a_turn_begun_before_the_move_marks_no_account_and_moves_nothing_however_late(self):
        self.save("A", "B", "C")
        clh.observe_session_switch(self.ws, None, T0 - 7200)
        self.sign_in("B")                              # the folder moves; the core is not launched again
        clh.observe_session_switch(self.ws, None, T0 - 3600)
        self.session_after_a_move("B", T0 - 3600)
        self.turn_ends_on_a_limit(began=T0 - 3700, failed=T0 - 3500)   # the old account's, answered after the move
        self.assertEqual(clh.limit_account(self.ws), key("B"), "two requests finished since: it reads as B's")
        for now in (T0 - 3400, T0, T0 + 86400):        # the same failure, looked at again and again
            out = self.run_limit(now=now, reset_at=now + 3600)
            self.assertEqual((out["status"], self.switches, self.moves), (ls.UNATTRIBUTED, [], []), now)
            self.assertEqual(ls.limited(self.ws, now), {}, "neither account is marked limited")
            self.assertEqual(self.on(), key("B"), "and the folder stays where it is")
            self.assertNotIn(out["status"], cqn.AUTO_HANDLED, "so the monitor's own limit card tells the owner")

    def test_a_limit_from_a_turn_begun_after_the_move_settled_marks_the_folders_account_and_switches(self):
        self.save("A", "B", "C")
        clh.observe_session_switch(self.ws, None, T0 - 7200)
        self.moved_to("A", T0 - 7000)                  # launched in the record's present history
        self.sign_in("B")
        clh.observe_session_switch(self.ws, None, T0 - 3600)
        self.session_after_a_move("B", T0 - 3600)
        settled = T0 - 3600 + clh.MOVE_SETTLE_S
        self.turn_ends_on_a_limit(began=settled - 1, failed=settled + 30)
        self.assertEqual(self.run_limit(reset_at=T0 + 3600)["status"], ls.UNATTRIBUTED, "begun inside the period")
        self.turn_ends_on_a_limit(began=settled + 60, failed=settled + 90)
        out = self.run_limit(reset_at=T0 + 3600)
        self.assertEqual((out["status"], out["from"], self.switches), (ls.SWITCHED, key("B"), [out["to"]]))
        self.assertIn(key("B"), ls.limited(self.ws, T0 + 1), "B's own limit")

    def test_a_limit_with_no_failure_to_tie_it_to_or_first_recorded_after_a_relaunch_is_unattributed(self):
        self.save("A", "B")
        clh.observe_session_switch(self.ws, None, T0 - 60)
        self.sign_in("B")
        self.moved_to("B", T0 - 30)                    # launched again before anything read the change
        clh.observe_session_switch(self.ws, None, T0 - 20)
        self.assertEqual(self.run_limit()["status"], ls.UNATTRIBUTED, "what was read between is not known")
        self.assertEqual((self.switches, ls.limited(self.ws, T0)), ([], {}))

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

    def test_a_fresh_usage_report_does_not_free_an_account_that_was_never_refused_and_shows_used_up(self):
        import quota_record as qr
        self.save("A", "B")
        self.quota("B", weekly=86400, used=100.0)
        _full = ls.quota_resets(self.ws, [key("B")], T0)[1]
        self.assertIn(key("B"), _full)
        week = qr.lanes_from_usage_report({"rate_limits": {"limits": [{
            "kind": "weekly_all", "percent": 36, "resets_at": qr.iso(T0 + 86400)}]}})
        path = qr.quota_path(self.ws)
        qr.write_atomic(path, qr.route(qr.read(path), key("B"), False,
                                       lambda e: qr.record_from_usage_report(e, week, T0, 1800), identity=None))
        self.assertIn(key("B"), ls.quota_resets(self.ws, [key("B")], T0 + 60)[1], "held as on main")

    def _report_on(self, which, percent, at, reset=86400, **block):
        """File a weekly_all report under `which` read `at` seconds after T0; `block` overrides its fields."""
        import quota_record as qr
        row = {"kind": "weekly_all", "percent": percent, "resets_at": None if reset is None else qr.iso(T0 + reset)}
        week = qr.lanes_from_usage_report({"rate_limits": {"limits": [row]}})
        path = qr.quota_path(self.ws)

        def build(seed):
            rec = qr.record_from_usage_report(seed, week, T0 + at, 1800)
            if rec is None:  # the writer itself refused it
                return seed or None
            rec[qr.USAGE_REPORT] = {k: v for k, v in {**rec[qr.USAGE_REPORT], **block}.items() if v is not None}
            return rec
        qr.write_atomic(path, qr.route(qr.read(path), key(which), False, build, identity=None))

    def _used_up_stays(self):
        self.assertIn(key("B"), ls.quota_resets(self.ws, [key("B")], T0 + 60)[1])

    def test_an_unknown_or_different_report_never_clears_a_used_up_account(self):
        self.save("A", "B", "C")
        self.quota("B", weekly=86400, used=100.0)
        self._report_on("B", 36, -120)                              # older than the stored figure
        self._used_up_stays()
        self._report_on("B", 36, 0, reset=2 * 86400)                # another week's end: another account's
        self._used_up_stays()
        self._report_on("B", 36, 0, reset=None)                     # no reset time
        self._used_up_stays()
        self._report_on("B", 36, 0, read_at=None)                   # no read time
        self._used_up_stays()
        self._report_on("B", 36, 0, stale_after_s=None)             # no stale bound
        self._used_up_stays()
        self._report_on("B", 36, 0, read_at="not a time")
        self._used_up_stays()

    def test_a_report_filed_for_another_account_does_not_clear_this_one(self):
        self.save("A", "B", "C")
        self.quota("B", weekly=86400, used=100.0)
        self.quota("C", weekly=86400, used=20.0)
        self._report_on("C", 5, 0)                                  # same reset time, other account
        self._used_up_stays()
        self.assertEqual(ls.quota_resets(self.ws, [key("B"), key("C")], T0 + 60)[1].keys(), {key("B")})

    def report(self, which, percent, at, refused_at=None):
        import quota_record as qr
        week = qr.lanes_from_usage_report({"rate_limits": {"limits": [{
            "kind": "weekly_all", "percent": percent, "resets_at": qr.iso(T0 + 86400)}]}})

        def build(seed):
            rec = qr.record_from_usage_report(seed, week, T0 + at, 1800)
            return qr.record_with_rate_limit(rec, T0 + refused_at) if refused_at is not None else rec
        path = qr.quota_path(self.ws)
        qr.write_atomic(path, qr.route(qr.read(path), key(which), False, build, identity=None))

    def test_an_account_refused_after_its_report_is_not_chosen(self):
        self.save("A", "B", "C")
        self.quota("B", weekly=86400, used=96.0)
        self.report("B", 97, -30, refused_at=-10)
        self.quota("C", weekly=3 * 86400)
        self.assertEqual(self.run_limit()["to"], key("C"))

    def test_a_refused_account_needs_the_same_clear_gap(self):
        self.save("A", "B", "C")
        self.quota("B", weekly=86400, used=96.0, refused_at=-45)
        self.report("B", 99, -30)
        self.quota("C", weekly=3 * 86400)
        self.assertEqual(self.run_limit()["to"], key("C"))

    def test_a_used_up_account_of_unknown_read_time_is_not_cleared_by_a_report(self):
        import quota_record as qr
        self.save("A", "B", "C")
        path = qr.quota_path(self.ws)
        qr.write_atomic(path, qr.route(qr.read(path), key("B"), False, lambda e: {
            "source": "statusline", "utilization_7d": 1.0, "resets_at_7d": qr.iso(T0 + 86400)}, identity=None))
        self.report("B", 60, -30)
        self.quota("C", weekly=3 * 86400)
        self.assertEqual(self.run_limit()["to"], key("C"))

    def _stored_week(self, which, week_used, five_used, reports):
        """`which` holds a stored week and 5-hour figure (no refusal), then a report of `reports` rows."""
        import quota_record as qr
        limits = {"seven_day": {"used_percentage": week_used, "resets_at": T0 + 86400},
                  "five_hour": {"used_percentage": five_used, "resets_at": T0 + 3600}}
        rows = [{"kind": k, "percent": p, "resets_at": qr.iso(T0 + r)} for k, p, r in reports]
        lanes = qr.lanes_from_usage_report({"rate_limits": {"limits": rows}})
        path = qr.quota_path(self.ws)

        def build(seed):
            rec = qr.record_from_statusline(seed, {"rate_limits": limits}, T0 - 60)
            return qr.record_from_usage_report(rec, lanes, T0 - 30, 1800)
        qr.write_atomic(path, qr.route(qr.read(path), key(which), False, build, identity=None))

    def test_a_used_up_five_hour_row_in_a_fresh_report_holds_an_account_whatever_its_week(self):
        self.save("A", "B", "C")
        self._stored_week("B", 100.0, 40.0, [("weekly_all", 36, 86400), ("session", 100, 14400)])
        self.quota("C", weekly=3 * 86400)
        self.assertIn(key("B"), ls.quota_resets(self.ws, [key("B")], T0)[1])
        self.assertEqual(self.run_limit()["to"], key("C"))

    def test_two_limited_accounts_with_no_reset_time_do_not_swap_every_hour(self):
        import quota_record as qr
        self.save("A", "B")
        path = qr.quota_path(self.ws)
        for who in ("A", "B"):
            def build(seed):
                rec = qr.record_from_statusline(seed, {"rate_limits": {"seven_day": {
                    "used_percentage": 96.0, "resets_at": T0 + 86400}}}, T0 - 600, by_reply=True)
                return qr.record_with_rate_limit(rec, T0 - 300)
            qr.write_atomic(path, qr.route(qr.read(path), key(who), False, build, identity=None))
        on, switched = "A", 0
        for step in range(0, 5 * 3600, 11 * 60):
            now = T0 + step
            for who in ("A", "B"):                     # both keep getting reports at or below 95%
                self.report(who, 90, step - 30)
            out = self.run_limit(now=now)
            if out["status"] == ls.SWITCHED:
                switched += 1
                on = "B" if on == "A" else "A"
                self.moved_to(on, now)
        self.assertLessEqual(switched, 1)

    def stands(self, which, week, five, report=None):
        """`which`'s own figures (reset in 5 days and in 2 hours) and a refusal after them, then maybe a report."""
        import quota_record as qr
        limits = {"seven_day": {"used_percentage": week, "resets_at": T0 + 5 * 86400},
                  "five_hour": {"used_percentage": five, "resets_at": T0 + 7200}}
        lanes = None if report is None else qr.lanes_from_usage_report({"rate_limits": {"limits": [
            {"kind": "weekly_all", "percent": report, "resets_at": qr.iso(T0 + 5 * 86400)}]}})

        def build(seed):
            rec = qr.record_with_rate_limit(qr.record_from_statusline(seed, {"rate_limits": limits}, T0 - 600), T0 - 300)
            return rec if lanes is None else qr.record_from_usage_report(rec, lanes, T0 - 30, 1800)
        path = qr.quota_path(self.ws)
        qr.write_atomic(path, qr.route(qr.read(path), key(which), False, build, identity=None))

    def test_an_account_whose_week_is_nearly_used_up_is_held_for_its_week(self):
        self.save("A", "B")
        self.stands("A", 96.0, 50.0)
        self.assertEqual(self.run_limit()["status"], ls.SWITCHED)
        self.assertIn(key("A"), ls.limited(self.ws, T0 + 4 * 86400))

    def test_three_limited_accounts_do_not_go_round(self):
        import quota_record as qr
        for name, figures in (("all with figures of their own", "ABC"), ("two known only by a report", "A")):
            with self.subTest(name):
                self.setUp()
                self.save("A", "B", "C")
                path = qr.quota_path(self.ws)
                for who in "ABC":
                    def build(seed, who=who):
                        rec = qr.record_from_statusline(seed, {"rate_limits": {"seven_day": {
                            "used_percentage": 96.0, "resets_at": T0 + 86400}}}, T0 - 600, by_reply=True) \
                            if who in figures else seed
                        return qr.record_with_rate_limit(rec, T0 - 300)
                    qr.write_atomic(path, qr.route(qr.read(path), key(who), False, build, identity=None))
                switched = 0
                for step in range(0, 5 * 3600, 11 * 60):
                    now = T0 + step
                    for who in "ABC":
                        self.report(who, 90, step - 30)
                    out = self.run_limit(now=now)
                    if out["status"] == ls.SWITCHED:
                        switched += 1
                        self.moved_to(next(w for w in "ABC" if key(w) == out["to"]), now)
                self.assertLessEqual(switched, 2)

    def _report_week(self, which, percent, at):
        """A weekly report for the week `stands` writes (it ends in 5 days), read `at` seconds after T0."""
        import quota_record as qr
        lanes = qr.lanes_from_usage_report({"rate_limits": {"limits": [
            {"kind": "weekly_all", "percent": percent, "resets_at": qr.iso(T0 + 5 * 86400)}]}})
        path = qr.quota_path(self.ws)
        qr.write_atomic(path, qr.route(qr.read(path), key(which), False,
                                       lambda e: qr.record_from_usage_report(e, lanes, T0 + at, 1800), identity=None))

    def test_a_report_read_after_the_limit_shows_the_week_has_room_and_ends_the_long_hold(self):
        self.save("A", "B")
        self.stands("A", 99.0, 50.0)
        self.assertEqual(self.run_limit()["status"], ls.SWITCHED)
        self.assertEqual(ls.limited(self.ws, T0 + 1)[key("A")], T0 + 5 * 86400)
        self._report_week("A", 36, 60)
        self.assertEqual(ls.limited(self.ws, T0 + 120)[key("A")], T0 + 7200, "the rule without the week")
        self.moved_to("B", T0 + 3600)
        out = self.run_limit(now=T0 + 7300)
        self.assertEqual((out["status"], out.get("to")), (ls.SWITCHED, key("A")))

    def test_a_report_read_after_the_limit_still_above_95_keeps_the_week_hold(self):
        self.save("A", "B")
        self.stands("A", 99.0, 50.0)
        self.run_limit()
        self._report_week("A", 97, 60)
        self.assertEqual(ls.limited(self.ws, T0 + 120)[key("A")], T0 + 5 * 86400)

    def _back_to_a(self, at):
        """Whether B's limit `at` seconds after T0 moves the core back to A."""
        self.moved_to("B", T0 + 3600)
        out = self.run_limit(now=T0 + at)
        return (out["status"], out.get("to")) == (ls.SWITCHED, key("A"))

    def test_the_one_report_after_the_limit_still_frees_the_account_when_it_is_old(self):
        self.save("A", "B")
        self.stands("A", 99.0, 50.0)
        self.run_limit()
        self._report_week("A", 36, 60)                              # nobody uses A now, so no other report comes
        self.assertTrue(self._back_to_a(7300))

    def test_a_report_that_frees_the_week_and_shows_a_used_up_five_hour_window(self):
        import quota_record as qr
        for at, free in ((7300, False), (4 * 3600 + 60, True)):
            with self.subTest(at=at):
                self.setUp()
                self.save("A", "B")
                self.stands("A", 99.0, 50.0)                        # its stored 5-hour window ends after two hours
                self.run_limit()
                lanes = qr.lanes_from_usage_report({"rate_limits": {"limits": [
                    {"kind": "weekly_all", "percent": 36, "resets_at": qr.iso(T0 + 5 * 86400)},
                    {"kind": "session", "percent": 100, "resets_at": qr.iso(T0 + 4 * 3600)}]}})
                path = qr.quota_path(self.ws)
                qr.write_atomic(path, qr.route(qr.read(path), key("A"), False,
                                               lambda e: qr.record_from_usage_report(e, lanes, T0 + 60, 1800), identity=None))
                self.assertEqual(self._back_to_a(at), free)

    def _held_until(self, which, at):
        """How long `which` is kept out as the list and the quota record say it, `at` seconds after T0."""
        own = ls.limited(self.ws, T0 + at).get(key(which), 0.0)
        return max(own, ls.quota_resets(self.ws, [key(which)], T0 + at)[1].get(key(which), 0.0))

    def test_one_report_is_judged_the_same_at_every_later_look_by_the_list_and_the_record(self):
        for report_at, freed in ((60, True), (-700, False)):       # after the limit, then before it
            with self.subTest(report_at=report_at):
                self.setUp()
                self.save("A", "B")
                self.stands("A", 99.0, 50.0)
                self._report_week("A", 36, report_at)
                self.run_limit()
                for at in (300, 35 * 60, 6 * 3600, 2 * 86400):
                    want = (lambda u: u <= T0 + 7200) if freed else (lambda u: u == T0 + 5 * 86400)
                    self.assertTrue(want(self._held_until("A", at)), (report_at, at))
                    alone = ls.quota_resets(self.ws, [key("A")], T0 + at)[1].get(key("A"), 0.0)
                    self.assertTrue(want(alone), ("the record alone", report_at, at))

    def test_a_refusal_only_the_record_knows_still_waits_for_the_five_hour_window(self):
        for name, week, five, report in (("refused for its 5-hour window", 60.0, 99.0, 60),
                                         ("refused for its week, which the report frees", 99.0, 50.0, 36)):
            with self.subTest(name):
                self.setUp()
                self.save("A", "B")
                self.stands("B", week, five, report)                # B was refused five minutes ago; the switch's list has nothing on it
                self.assertEqual(ls.quota_resets(self.ws, [key("B")], T0)[1].get(key("B")), T0 + 7200)
                self.assertNotEqual(self.run_limit().get("to"), key("B"))

    def _refused_no_five_hour(self, which, rows):
        """`which` refused five minutes ago with a stored week only (no 5-hour window), then a report of `rows` at +60 s."""
        import quota_record as qr
        limits = {"seven_day": {"used_percentage": 99.0, "resets_at": T0 + 5 * 86400}}
        lanes = qr.lanes_from_usage_report({"rate_limits": {"limits": rows}})

        def build(seed):
            rec = qr.record_with_rate_limit(qr.record_from_statusline(seed, {"rate_limits": limits}, T0 - 600), T0 - 300)
            return qr.record_from_usage_report(rec, lanes, T0 + 60, 1800)
        path = qr.quota_path(self.ws)
        qr.write_atomic(path, qr.route(qr.read(path), key(which), False, build, identity=None))

    def test_a_freed_week_with_no_five_hour_window_known_waits_five_hours_from_the_refusal(self):
        import quota_record as qr
        self.save("A", "B")
        self._refused_no_five_hour("B", [{"kind": "weekly_all", "percent": 36, "resets_at": qr.iso(T0 + 5 * 86400)}])
        self.assertEqual(ls.quota_resets(self.ws, [key("B")], T0 + 120)[1].get(key("B")), T0 - 300 + ls.UNNAMED_HOLD_S)
        self.assertNotEqual(self.run_limit(now=T0 + 120).get("to"), key("B"))

    def _grid_pre(self, which, five):
        """`which`'s stored week (99%, by a reply) and 5-hour reset `five`, then a refusal at L = T0 - 300."""
        import quota_record as qr
        limits = {"seven_day": {"used_percentage": 99.0, "resets_at": T0 + 5 * 86400}}
        if five is not None:
            limits["five_hour"] = {"used_percentage": 50.0, "resets_at": five}
        path = qr.quota_path(self.ws)
        qr.write_atomic(path, qr.route(qr.read(path), key(which), False, lambda seed: qr.record_with_rate_limit(
            qr.record_from_statusline(seed, {"rate_limits": limits}, T0 - 600, by_reply=True), T0 - 300), identity=None))

    def _grid_post(self, which, after, session, lane):
        """Then maybe a status line reading of the 5-hour window `after` = (used, reset) at T0 - 200 (its week
        figure lower, so refused), then a report at T0 + 60 s with the week at 36% and the rows given."""
        import quota_record as qr
        rows = [{"kind": "weekly_all", "percent": 36, "resets_at": qr.iso(T0 + 5 * 86400)}]
        if session is not None:
            rows.append({"kind": "session", **session})
        if lane:
            rows.append({"kind": "weekly_scoped", "percent": 100, "resets_at": qr.iso(T0 + 5 * 86400),
                         "scope": {"model": {"display_name": "Fable"}, "surface": None}})
        lanes = qr.lanes_from_usage_report({"rate_limits": {"limits": rows}})

        def build(seed):
            if after is not None:
                seed = qr.record_from_statusline(seed, {"rate_limits": {
                    "seven_day": {"used_percentage": 60.0, "resets_at": T0 + 5 * 86400},
                    "five_hour": {"used_percentage": after[0], "resets_at": after[1]}}}, T0 - 200, by_reply=True)
            return qr.record_from_usage_report(seed, lanes, T0 + 60, 1800)
        path = qr.quota_path(self.ws)
        qr.write_atomic(path, qr.route(qr.read(path), key(which), False, build, identity=None))

    def _grid_record(self, which, five, session, lane, after=None):
        self._grid_pre(which, five)
        self._grid_post(which, after, session, lane)

    def test_a_five_hour_window_that_had_ended_before_the_refusal_says_nothing_about_it(self):
        import quota_record as qr
        self.save("A", "B")
        self._grid_record("B", T0 - 400, None, False)
        self.assertEqual(ls.quota_resets(self.ws, [key("B")], T0 + 120)[1].get(key("B")), T0 - 300 + ls.UNNAMED_HOLD_S)
        self.assertNotEqual(self.run_limit(now=T0 + 120).get("to"), key("B"))

    def test_a_five_hour_window_that_ended_after_the_refusal_frees_the_account(self):
        self.save("A", "B")
        self._grid_record("B", T0 - 100, None, False)
        self.assertNotIn(key("B"), ls.quota_resets(self.ws, [key("B")], T0 + 120)[1])
        self.assertEqual(self.run_limit(now=T0 + 120).get("to"), key("B"))

    def test_a_models_own_used_up_week_in_the_report_keeps_the_account_out(self):
        import quota_record as qr
        self.save("A", "B")
        self.stands("A", 99.0, 50.0)
        self.run_limit()
        lanes = qr.lanes_from_usage_report({"rate_limits": {"limits": [
            {"kind": "weekly_all", "percent": 61, "resets_at": qr.iso(T0 + 5 * 86400)},
            {"kind": "weekly_scoped", "percent": 100, "resets_at": qr.iso(T0 + 5 * 86400),
             "scope": {"model": {"display_name": "Fable"}, "surface": None}}]}})
        path = qr.quota_path(self.ws)
        qr.write_atomic(path, qr.route(qr.read(path), key("A"), False,
                                       lambda e: qr.record_from_usage_report(e, lanes, T0 + 60, 1800), identity=None))
        for at in (300, 6 * 3600):
            self.assertEqual(self._held_until("A", at), T0 + 5 * 86400, at)

    def test_a_report_read_before_the_limit_does_not_end_the_week_hold_later(self):
        self.save("A", "B")
        self.stands("A", 99.0, 50.0)
        self._report_week("A", 36, -700)                            # older than the stored figure
        self.run_limit()
        self.assertEqual(ls.limited(self.ws, T0 + 120)[key("A")], T0 + 5 * 86400)

    def test_a_named_reset_ahead_holds_to_that_reset(self):
        self.save("A", "B")
        self.run_limit(reset_at=T0 + 3600)
        self.assertEqual(ls.limited(self.ws, T0 + 1)[key("A")], T0 + 3600)

    def test_a_guessed_time_is_worded_as_a_guess_and_a_known_one_is_not(self):
        rows = [{"key": key("B"), "label": "B", "current": False, "dead": False}]
        guess = ls.all_limited_note(rows, {key("B"): T0 + 5 * 3600}, T0, {key("B")})
        known = ls.all_limited_note(rows, {key("B"): T0 + 5 * 3600}, T0)
        self.assertIn("again at about", guess)
        self.assertNotIn("resets", guess)
        self.assertIn("resets", known)

    # The hold after a limit naming no reset is max(F, W, R); the cases are on the pull request.
    # L is the limit's time (T0 here); the expected numbers are written out, not computed from the code.
    L, CAP, A5, WEEK5 = T0, T0 + 5 * 3600, T0 + 7200, T0 + 5 * 86400

    def _stored(self, which, week=96.0, five=None, week_at=T0 - 600, refused=T0 - 300, five_used=50.0):
        """`which`'s stored week (a reply's, reset in 5 days), maybe a 5-hour reset, and a refusal."""
        import quota_record as qr
        limits = {"seven_day": {"used_percentage": week, "resets_at": self.WEEK5}}
        if five is not None:
            limits["five_hour"] = {"used_percentage": five_used, "resets_at": five}

        def build(seed):
            rec = qr.record_from_statusline(seed, {"rate_limits": limits}, week_at, by_reply=True)
            return qr.record_with_rate_limit(rec, refused) if refused is not None else rec
        path = qr.quota_path(self.ws)
        qr.write_atomic(path, qr.route(qr.read(path), key(which), False, build, identity=None))

    def _reading(self, which, week, five=None, at=T0 + 100):
        """A later status line reading on `which` (a reply's)."""
        import quota_record as qr
        limits = {"seven_day": {"used_percentage": week, "resets_at": self.WEEK5}}
        if five is not None:
            limits["five_hour"] = {"used_percentage": five[0], "resets_at": five[1]}
        path = qr.quota_path(self.ws)
        qr.write_atomic(path, qr.route(qr.read(path), key(which), False, lambda e: qr.record_from_statusline(
            e, {"rate_limits": limits}, at, by_reply=True) or e, identity=None))

    def _after(self, which, at, week=None, week_reset=WEEK5, session=None, lane=False):
        """A usage report on `which` read at `at`: week percent (None: no week row), 5-hour row (percent, reset)."""
        import quota_record as qr
        rows = []
        if week is not None:
            rows.append({"kind": "weekly_all", "percent": week, "resets_at": None if week_reset is None else qr.iso(week_reset)})
        if session is not None:
            rows.append({"kind": "session", "percent": session[0], "resets_at": None if session[1] is None else qr.iso(session[1])})
        if lane:
            rows.append({"kind": "weekly_scoped", "percent": 100, "resets_at": qr.iso(self.WEEK5),
                         "scope": {"model": {"display_name": "Fable"}, "surface": None}})
        lanes = qr.lanes_from_usage_report({"rate_limits": {"limits": rows}})
        path = qr.quota_path(self.ws)
        qr.write_atomic(path, qr.route(qr.read(path), key(which), False, lambda e: qr.record_from_usage_report(
            e, lanes, at, 1800) or e, identity=None))

    def _end(self, which="A", at=None):
        """How long the list and the record keep `which` out, `at` (default L + 2 minutes)."""
        at = self.L + 120 if at is None else at
        return max(ls.limited(self.ws, at).get(key(which), 0.0), ls.quota_resets(self.ws, [key(which)], at)[1].get(key(which), 0.0))

    def _limit(self, five=None, week=96.0):
        self.save("A", "B")
        self._stored("A", week=week, five=five)
        self.assertEqual(self.run_limit(now=self.L)["status"], ls.SWITCHED)

    def test_a_week_with_room_ends_at_the_five_hour_reset_a_held_week_at_its_end(self):
        for week, five, want in ((60.0, self.A5, self.A5), (60.0, None, self.CAP), (96.0, self.A5, self.WEEK5),
                                 (96.0, None, self.WEEK5)):
            with self.subTest(week=week, five=five):
                self.setUp()
                self._limit(five=five, week=week)
                self.assertEqual(self._end(), want)

    def test_a_report_after_the_limit_frees_only_the_week_part_and_at_95_exactly(self):
        for pct, want in ((95.0, self.A5), (95.1, self.WEEK5), (90.0, self.A5), (99.0, self.WEEK5)):
            with self.subTest(pct=pct):
                self.setUp()
                self._limit(five=self.A5)
                self._after("A", self.L + 60, week=pct)
                self.assertEqual(self._end(), want)

    def test_a_report_read_before_the_limit_never_frees_the_week_even_when_newer_than_the_stored_one(self):
        self.save("A", "B")
        self._stored("A", week=96.0, five=self.A5, week_at=self.L - 600)
        self._after("A", self.L - 100, week=90.0)
        self.assertEqual(self.run_limit(now=self.L)["status"], ls.SWITCHED)
        self.assertEqual(self._end(), self.WEEK5)
        self._after("A", self.L + 60, week=90.0)
        self.assertEqual(self._end(), self.A5, "one read after the limit does")

    def test_a_week_that_is_held_by_the_freshest_figure_alone_is_held(self):
        self.save("A", "B")
        self._stored("A", week=90.0, five=self.A5, week_at=self.L - 600)      # the stored figure is 90%
        self._after("A", self.L - 100, week=97.0)                               # a newer report says 97%
        self.assertEqual(self.run_limit(now=self.L)["status"], ls.SWITCHED)
        self.assertEqual(self._end(), self.WEEK5)

    def test_a_report_that_cannot_free_the_week_does_not(self):
        cases = {"no reset": dict(week=90.0, week_reset=None), "a model's own week at 100%": dict(week=90.0, lane=True),
                 "no week row": dict(session=(10, self.L + 3600))}
        for name, report in cases.items():
            with self.subTest(name):
                self.setUp()
                self._limit(five=self.A5)
                self._after("A", self.L + 60, **report)
                self.assertEqual(self._end(), self.WEEK5)

    def test_a_report_older_than_a_newer_stored_reading_at_100_does_not_free_the_week(self):
        self._limit(five=self.A5)
        self._after("A", self.L + 60, week=90.0)
        self.assertEqual(self._end(), self.A5)
        self._reading("A", 100, at=self.L + 200)
        self.assertEqual(ls.limited(self.ws, self.L + 300)[key("A")], self.WEEK5)

    def test_the_five_hour_row_sets_the_floor_when_none_was_stored_and_is_counted_from_when_it_was_read(self):
        self._limit(five=None, week=60.0)
        self.assertEqual(self._end(), self.CAP)
        self._after("A", self.L + 60, week=60.0, session=(100, self.L + 3600))
        self.assertEqual(self._end(), self.L + 3600, "F = R: earlier than the guess")
        self.setUp()
        self._limit(five=None, week=60.0)
        self._after("A", self.L + 3600, week=60.0, session=(100, self.L + 8 * 3600))
        self.assertEqual(self._end(at=self.L + 3700), self.L + 6 * 3600, "five hours from when the row was read")
        self.setUp()
        self._limit(five=None, week=60.0)
        self._after("A", self.L + 16200, week=60.0, session=(100, self.L + 8 * 3600))
        self.assertEqual(self._end(at=self.L + 16300), self.L + 8 * 3600, "a new window used up elsewhere, read 4.5 h after")

    def test_a_row_below_100_changes_nothing_and_a_passed_stored_reset_is_as_little_as_none(self):
        self._limit(five=None, week=60.0)
        self._after("A", self.L + 60, week=60.0, session=(40, self.L + 3600))
        self.assertEqual(self._end(), self.CAP)
        self.setUp()
        self.save("A", "B")
        self._stored("A", week=60.0, five=self.L - 400)                          # ended before the limit
        self.assertEqual(self.run_limit(now=self.L)["status"], ls.SWITCHED)
        self.assertEqual(self._end(), self.CAP)
        self._after("A", self.L + 60, week=60.0, session=(100, self.L + 3600))
        self.assertEqual(self._end(), self.L + 3600)

    def test_the_figures_are_kept_with_the_limit_a_later_five_hour_window_does_not_move_the_floor(self):
        self._limit(five=self.L + 3600, week=60.0)
        self._reading("A", 60, five=(10.0, self.L + 6 * 3600), at=self.L + 4200)
        for at in (self.L + 4300, self.L + 7200, self.L + 4 * 3600):
            with self.subTest(at=at):
                self.assertEqual(ls.limited(self.ws, at).get(key("A")), None)

    def test_the_same_limit_reported_again_does_not_move_it_and_a_named_reset_wins_in_both_orders(self):
        self.save("A")                                            # no other account: nothing is switched, the ledger keeps the hold
        self._stored("A", week=60.0, five=None)
        self.run_limit(now=self.L)
        self.run_limit(now=self.L + 3 * 3600)
        self.assertEqual(ls.limited(self.ws, self.L + 3 * 3600)[key("A")], self.CAP)
        self.setUp()
        self.save("A")
        self.run_limit(now=self.L, reset_at=self.L + 3600)
        self.run_limit(now=self.L + 60)                           # unnamed: never replaces a named reset still ahead
        self.assertEqual(ls.limited(self.ws, self.L + 120)[key("A")], self.L + 3600)
        self.setUp()
        self.save("A")
        self.run_limit(now=self.L)
        self.run_limit(now=self.L + 60, reset_at=self.L + 1800)   # named after unnamed: the earlier named reset wins
        self.assertEqual(ls.limited(self.ws, self.L + 120)[key("A")], self.L + 1800)

    def test_a_named_reset_that_has_just_passed_is_treated_as_naming_none(self):
        self.save("A", "B")
        self._stored("A", week=60.0, five=self.A5)
        self.run_limit(now=self.L, reset_at=self.L - 60)
        self.assertEqual(ls.limited(self.ws, self.L + 120)[key("A")], self.A5)

    def test_the_owner_switching_by_hand_to_a_held_account_drops_its_hold(self):
        self._limit(five=self.A5)
        self.assertIn(key("A"), ls.limited(self.ws, self.L + 120))
        ls.release(self.ws, key("A"))
        self.assertNotIn(key("A"), ls.limited(self.ws, self.L + 120))

    def test_a_switch_the_owner_makes_by_hand_to_a_held_account_works_and_drops_its_hold(self):
        self._limit(five=self.A5)                                  # A is held; the core is on B
        self.assertIn(key("A"), ls.limited(self.ws, self.L + 120))
        with mock.patch.object(signins, "_switch", return_value=(True, "Switched.")):
            ok, _words = signins.switch(self.ws, self.cfg, key("A"), key("B"), by=signins.signin_moves.TAP)
        self.assertTrue(ok)
        self.assertNotIn(key("A"), ls.limited(self.ws, self.L + 120))

    def test_the_list_keeps_a_plain_end_beside_the_limit_for_an_older_reader_and_never_reads_it(self):
        self._limit(five=self.A5, week=60.0)
        led = ls._ledger(self.ws)
        self.assertEqual(led["limited"][key("A")], self.A5)
        led["limited"][key("A")] = self.L + 99 * 3600                          # an older reader's value: not used
        ls._keep(self.ws, led, self.L)
        self.assertEqual(ls.limited(self.ws, self.L + 120)[key("A")], self.A5)

    def test_a_guessed_end_is_worded_as_a_guess_on_the_card(self):
        self.save("A", "B")
        led = ls._ledger(self.ws)
        led["limited"][key("B")] = self.L + 5 * 3600
        led["held"][key("B")] = {"L": self.L - 10, "five": None, "week": None, "fresh": None}
        ls._keep(self.ws, led, self.L)
        out = self.run_limit()
        self.assertEqual(out["status"], ls.ALL_LIMITED)
        self.assertIn("again at about", out["note"])

    def test_a_week_held_by_the_list_and_the_record_the_later_end_is_named_on_the_card(self):
        self.save("A", "B")
        led = ls._ledger(self.ws)
        led["limited"][key("B")] = self.L + 5 * 3600
        led["held"][key("B")] = {"L": self.L - 10, "five": None, "week": None, "fresh": None}
        ls._keep(self.ws, led, self.L)
        self._stored("B", week=96.0, five=None, refused=self.L - 10)
        out = self.run_limit()
        self.assertEqual(out["status"], ls.ALL_LIMITED)
        self.assertIn(ls._when(self.WEEK5, self.L), out["note"])

    def test_the_hold_formula_gives_the_same_end_in_the_list_and_in_the_record_over_a_grid(self):
        L, WEEK5, A5 = self.L, self.WEEK5, self.A5
        fives = {"none": None, "passed": L - 400, "ahead": A5, "far ahead": L + 9 * 3600}
        weeks = {"held": 96.0, "room": 60.0, "used up": 100.0}
        reports = {"none": None, "a": dict(week=90.0), "e": dict(week=95.0), "b": dict(week=97.0),
                   "c": dict(week=90.0, week_reset=None), "g": dict(week=90.0, lane=True)}
        rows = {"r0": None, "r1": (40, L + 3600), "r2": (100, L + 3600), "r3": (100, None)}

        def formula(five, week, report, row):                   # written out here, not imported
            R = (L + 3600) if row == "r2" and report is not None else 0
            F = min(five, L + 5 * 3600) if five is not None and five > L else (R or L + 5 * 3600)
            freed = report is not None and report.get("week") is not None and report["week"] <= 95 \
                and report.get("week_reset", WEEK5) is not None and not report.get("lane")
            return max(F, WEEK5 if week > 95 and not freed else 0, R)
        for fname, five in fives.items():
            for wname, week in weeks.items():
                for rname, report in reports.items():
                    for sname, row in rows.items():
                        with self.subTest(five=fname, week=wname, report=rname, row=sname):
                            self.setUp()
                            self.save("A", "B", "C")
                            self._stored("A", week=week, five=five)
                            self.run_limit(now=L)                  # A's own limit: the list
                            self._stored("B", week=week, five=five, refused=L)  # B refused elsewhere, at L: the record only
                            if report is not None:
                                for who in "AB":
                                    self._after(who, L + 60, session=row, **report)
                            want = formula(five, week, report if report is None or report.get("week") is not None else None, sname if row else "r0")
                            got_list = ls.limited(self.ws, L + 120).get(key("A"), 0.0)
                            got_record = ls.quota_resets(self.ws, [key("B")], L + 120)[1].get(key("B"), 0.0)
                            self.assertEqual((got_list, got_record), (want, want))
                            self.assertGreaterEqual(got_list, min(five, L + 5 * 3600) if five and five > L else 0)

    def _simulate(self, names, row, in_record, free, every10):
        """Switches in five simulated hours when every account is really limited and no limit names a reset. A limit
        every 11 minutes on the account in use, its week at 96% read just before it, the refusal in the record (or
        not), a lagging report a minute after it (week 90%, 5-hour row `row`: None or (percent, reset in seconds or
        None)) and, with `every10`, reports every 10 minutes for every account. `free`: the accounts that start with
        no limit; the others start limited (a refusal in the record, when `in_record`)."""
        import quota_record as qr
        path = qr.quota_path(self.ws)
        for who in names[1:]:
            if who not in free and in_record:
                self._stored(who, week=96.0, five=None, week_at=T0 - 60, refused=T0 - 5)
        on, switched = names[0], 0
        for step in range(0, 5 * 3600, 11 * 60):
            now = T0 + step

            def limit(seed):
                rec = qr.record_from_statusline(seed, {"rate_limits": {"seven_day": {
                    "used_percentage": 96.0, "resets_at": self.WEEK5}}}, now - 60, by_reply=True)
                return qr.record_with_rate_limit(rec, now - 5) if in_record else rec
            qr.write_atomic(path, qr.route(qr.read(path), key(on), False, limit, identity=None))
            out = self.run_limit(now=now)
            session = None if row is None else (row[0], None if row[1] is None else now + row[1])
            for who in (names if every10 else [on]):
                self._after(who, now + 60, week=90.0, session=session)
            if out["status"] == ls.SWITCHED:
                switched += 1
                on = next(w for w in names if key(w) == out["to"])
                self.moved_to(on, now)
        return switched

    def test_the_switches_in_five_hours_are_these_numbers_whatever_the_reports_say(self):
        # Main's counts in the same runs: nothing frees or lowers a hold there, so nothing here may switch more.
        rows = {"20%": (20, 3 * 3600), "100% without a reset": (100, None), "absent": None}
        table = (("AB", "B", True, 1), ("AB", "", True, 0), ("ABC", "C", True, 1), ("ABC", "", True, 0),
                 ("AB", "B", False, 1), ("AB", "", False, 1), ("ABC", "BC", False, 2), ("ABC", "", False, 2))
        for names, free, in_record, want in table:
            for rname, row in rows.items():
                for every10 in (False, True):
                    with self.subTest(accounts=names, free=free, in_record=in_record, row=rname, every10=every10):
                        self.setUp()
                        self.save(*names)
                        self.assertEqual(self._simulate(names, row, in_record, set(free), every10), want)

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

    def test_an_account_free_again_after_its_used_up_window_stays_free_at_the_next_report(self):
        self._limit(five=None, week=60.0)
        self._after("A", self.L + 60, week=60.0, session=(100, self.L + 3600))
        self.assertEqual(self._end(), self.L + 3600)
        self._after("A", self.L + 3700, week=60.0, session=(3, self.L + 6 * 3600))
        self.assertEqual(self._end(at=self.L + 3800), 0.0)

    def test_the_time_the_app_is_given_is_the_time_the_switch_goes_by(self):
        import quota_record as qr
        import quota_status as qs
        self.save("A", "B")
        self._stored("B", week=96.0, five=self.A5)
        self._after("B", self.L + 60, week=97.0)
        held = ls.quota_resets(self.ws, [key("B")], self.L + 120)[1][key("B")]
        self.assertEqual(held, self.WEEK5)
        rec = qs.record_for_seat(qr.read(qr.quota_path(self.ws)), key("B"))
        self.assertEqual(qs.project(rec, now=self.L + 120)["resumes_at"], int(held))

    def test_the_app_and_the_switch_agree_over_a_few_refused_records(self):
        import quota_record as qr
        import quota_status as qs
        for week, five, report in ((60.0, self.A5, None), (60.0, None, None), (96.0, self.A5, 97.0), (96.0, None, 90.0)):
            with self.subTest(week=week, five=five, report=report):
                self.setUp()
                self.save("A", "B")
                self._stored("B", week=week, five=five)
                if report is not None:
                    self._after("B", self.L + 60, week=report)
                held = ls.quota_resets(self.ws, [key("B")], self.L + 120)[1].get(key("B"))
                rec = qs.record_for_seat(qr.read(qr.quota_path(self.ws)), key("B"))
                self.assertEqual(qs.project(rec, now=self.L + 120)["resumes_at"], None if held is None else int(held))

    def test_a_refused_week_at_100_is_freed_by_a_report_like_one_at_96(self):
        import quota_record as qr
        import quota_status as qs
        self.save("A", "B")
        self._stored("B", week=100.0, five=self.A5)
        at = self.L + 120
        self.assertEqual(ls.quota_resets(self.ws, [key("B")], at)[1][key("B")], self.WEEK5)
        self._after("B", self.L + 60, week=90.0)
        held = ls.quota_resets(self.ws, [key("B")], at)[1][key("B")]
        self.assertEqual(held, self.A5)
        rec = qs.record_for_seat(qr.read(qr.quota_path(self.ws)), key("B"))
        self.assertEqual(qs.project(rec, now=at)["resumes_at"], int(held))

    def test_a_guess_that_only_the_record_holds_is_worded_as_a_guess(self):
        self.save("A", "B")
        self._stored("B", week=60.0, five=None, refused=self.L - 10)
        out = self.run_limit(now=self.L)
        self.assertEqual(out["status"], ls.ALL_LIMITED)
        self.assertIn("again at about", out["note"])

    def test_a_damaged_record_of_one_account_leaves_the_others_as_they_are(self):
        self.save("A", "B", "C")
        for who in "BC":
            self._stored(who, week=96.0, five=self.A5)
        self._report_on("B", 90, 60, reset=5 * 86400, weekly_scoped=5)
        full = ls.quota_resets(self.ws, [key("B"), key("C")], self.L + 120)[1]
        self.assertEqual(full[key("C")], self.WEEK5)

    def test_limits_that_name_a_reset_already_over_switch_no_more_than_unnamed_ones(self):
        real = self.run_limit
        self.save("A", "B")
        with mock.patch.object(self, "run_limit", lambda now=T0: real(now=now, reset_at=now - 60)):
            self.assertEqual(self._simulate("AB", (20, 3 * 3600), False, {"B"}, True), 1)

    def test_an_unreadable_quota_file_leaves_the_floor_from_the_limit_and_the_switch_still_runs(self):
        import quota_record as qr
        self.save("A", "B")
        self._stored("A", week=96.0, five=self.A5)
        with mock.patch.object(qr, "read", side_effect=OSError("unreadable")):
            out = self.run_limit(now=self.L)
        self.assertEqual(out["status"], ls.SWITCHED)
        self.assertEqual(ls.limited(self.ws, self.L + 120)[key("A")], self.CAP, "five hours: no figure was readable")

    def test_a_hand_switch_succeeds_and_reports_success_when_dropping_the_hold_fails(self):
        self._limit(five=self.A5)                                  # A is held; the core is on B
        with mock.patch.object(signins, "_switch", return_value=(True, "Switched.")), \
                mock.patch.object(ls, "release", side_effect=OSError("ledger unwritable")):
            ok, words = signins.switch(self.ws, self.cfg, key("A"), key("B"), by=signins.signin_moves.TAP)
        self.assertEqual((ok, words), (True, "Switched."))
        self.assertIn(key("A"), ls.limited(self.ws, self.L + 120), "the hold simply ends by itself")

    def test_one_damaged_record_in_quota_resets_leaves_the_other_accounts_holds_as_they_are(self):
        import quota_status as qs
        self.save("A", "B", "C")
        self._stored("B", week=96.0, five=self.A5, refused=self.L - 200)
        self._stored("C", week=96.0, five=self.A5, refused=self.L - 300)
        real = qs.hold_end

        def damaged_for_b(at, *args):                    # B's refusal is the one at L - 200
            if at == self.L - 200:
                raise TypeError("damaged")
            return real(at, *args)
        with mock.patch.object(qs, "hold_end", side_effect=damaged_for_b):
            full = ls.quota_resets(self.ws, [key("B"), key("C")], self.L + 120)[1]
        self.assertEqual(full[key("C")], self.WEEK5, "C as it was")
        self.assertEqual(full[key("B")], self.L - 200 + 18000, "B: the floor from its own refusal")
    def test_a_record_that_makes_the_report_view_raise_ends_as_the_floor_and_the_stored_week(self):
        import quota_status as qs
        L, WK = T0, T0 + 5 * 86400
        figs = {"five": None, "week": {"used_pct": 96.0, "resets_at": WK, "at": L - 600}, "fresh": None}
        with mock.patch.object(qs, "_report_view", side_effect=TypeError("damaged")):
            self.assertEqual(qs.hold_end(L, figs, {"anything": 1}, L + 60, 95.0, 18000.0), (WK, False))
            room = dict(figs, week={"used_pct": 60.0, "resets_at": WK, "at": L - 600})
            self.assertEqual(qs.hold_end(L, room, {"anything": 1}, L + 60, 95.0, 18000.0), (L + 18000, True))

    def test_a_really_damaged_stored_record_leaves_the_other_holds_as_they_are_and_the_switch_still_runs(self):
        import quota_record as qr
        self.save("A", "B", "C", "D")
        self._stored("B", week=96.0, five=self.A5, refused=self.L - 200)
        self._stored("C", week=96.0, five=self.A5, refused=self.L - 300)
        path = qr.quota_path(self.ws)
        data = qr.read(path)
        data["accounts"][key("B")]["resets_at_5h"] = float("nan")     # a window time no one can read
        qr.write_atomic(path, data)
        full = ls.quota_resets(self.ws, [key("B"), key("C"), key("D")], self.L + 120)[1]
        self.assertEqual(full[key("C")], self.WEEK5, "C as it was")
        self.assertEqual(full[key("B")], self.L - 200 + 18000, "B: its floor from the refusal time, which is readable")
        self.assertNotIn(key("D"), full)
        out = self.run_limit(now=self.L)
        self.assertEqual((out["status"], out["to"]), (ls.SWITCHED, key("D")))

    def test_a_really_damaged_record_of_the_account_in_use_still_gets_its_limit_a_floor_and_the_switch_runs(self):
        import quota_record as qr
        self.save("A", "B")
        self._stored("A", week=96.0, five=self.A5)
        path = qr.quota_path(self.ws)
        data = qr.read(path)
        entry = data if data.get("account") == key("A") else data["accounts"][key("A")]
        entry["resets_at_7d"] = float("nan")
        qr.write_atomic(path, data)
        out = self.run_limit(now=self.L)
        self.assertEqual((out["status"], out["to"]), (ls.SWITCHED, key("B")))
        self.assertEqual(ls.limited(self.ws, self.L + 120)[key("A")], self.CAP, "five hours: no figure of it was readable")

    def test_a_five_hour_window_more_used_than_the_week_explains_the_limit_whether_it_read_97_99_or_100(self):
        import quota_record as qr
        import quota_status as qs
        soon = self.L + 1800
        # (week, 5-hour reading, its reset, what holds): the more used window explains the refusal, as main names it.
        cases = ((96.0, 97.0, soon, soon), (96.0, 99.0, soon, soon), (96.0, 100.0, soon, soon),
                 (100.0, 99.0, soon, self.WEEK5),          # a week at 100% still holds
                 (100.0, 100.0, soon, self.WEEK5),
                 (96.0, 95.0, soon, self.WEEK5), (96.0, 96.0, soon, self.WEEK5),     # the week is the more used, or ties
                 (96.0, 99.0, self.L - 400, self.WEEK5))                          # a 5-hour reset already over at the refusal
        for week, five_used, five_reset, want_end in cases:
            with self.subTest(week=week, five=five_used, reset=five_reset - self.L):
                self.setUp()
                self.save("A", "B")
                self._stored("B", week=week, five=five_reset, five_used=five_used)
                at = self.L + 120
                full = ls.quota_resets(self.ws, [key("B")], at)[1].get(key("B"))
                rec = qs.record_for_seat(qr.read(qr.quota_path(self.ws)), key("B"))
                self.assertEqual((full, qs.project(rec, now=at)["resumes_at"]), (want_end, want_end))

    def test_a_limit_that_names_the_five_hour_reset_is_held_to_it_at_97_too(self):
        self.save("A", "B")
        self._stored("A", week=96.0, five=self.L + 1800, five_used=97.0)
        self.run_limit(now=self.L, reset_at=self.L + 1800)
        self.assertEqual(ls.limited(self.ws, self.L + 120)[key("A")], self.L + 1800)

    def test_the_list_holds_an_ordinary_five_hour_limit_to_its_reset_too_with_a_single_account(self):
        self.save("A")
        for five_used in (97.0, 99.0, 100.0):
            self.setUp()
            self.save("A")
            self._stored("A", week=96.0, five=self.L + 1800, five_used=five_used)
            self.run_limit(now=self.L)
            self.assertEqual(ls.limited(self.ws, self.L + 120)[key("A")], self.L + 1800, five_used)

    def test_a_limit_the_week_itself_explains_is_still_held_to_the_weeks_end(self):
        self.save("A", "B")
        self._stored("A", week=96.0, five=self.L + 1800, five_used=60.0)       # the 5-hour window is not used up
        self.assertEqual(self.run_limit(now=self.L)["status"], ls.SWITCHED)
        self.assertEqual(ls.limited(self.ws, self.L + 120)[key("A")], self.WEEK5)

    def test_a_report_read_exactly_at_the_limit_does_not_free_the_week(self):
        self._limit(five=self.A5)
        self._after("A", self.L, week=90.0)
        self.assertEqual(self._end(), self.WEEK5)
        self._after("A", self.L + 1, week=90.0)
        self.assertEqual(self._end(), self.A5)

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
        self.assertEqual(ls.limited(self.ws, T0), {key("A"): T0 + ls.UNNAMED_HOLD_S}, "not copied to the ledger")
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
