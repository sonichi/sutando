#!/usr/bin/env python3
"""A model, runtime or account menu posted with --asks waits (pending, with an end) and is closed under
its own id once the owner presses on it (src/asked_menu.py). A menu the owner opened is unchanged.

Run: python3 tests/asked-menu-cards.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent


def load(name: str):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_") + "_base", HERE / f"{name}.test.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


model, runtime, account = load("model-card"), load("runtime-card"), load("account-card")
import asked_menu  # noqa: E402


class Asked:
    """Shared checks; each subclass names its card's id and how its owner presses."""
    CARD_ID = BUTTON = ""
    STALE = model.ac.FORGED

    def menu(self, *flags):
        rc, out = self.run_(["post", "--room", model.DM, *flags])
        self.assertEqual((rc, out["status"]), (0, "posted"), out)
        return self.fake.cards()[-1]

    def press(self, event="$card1", **kw):
        """The owner's press on the card posted as `event`; its click names that card's id, as a client does."""
        sent = [c for c in self.fake.calls if c[0] == "room.message.send"]
        ids = {f"$card{self.fake.calls.index(c) + 1}": c[1]["extra_content"][model.ac.CARD_KEY]["id"] for c in sent}
        return self.tap(self.BUTTON, event=event, card_id=ids[event], **kw)

    def closings(self):
        return [c for c in self.fake.cards() if asked_menu.menu_id(c["id"]) == self.CARD_ID and c["state"] == "done"]

    def test_a_menu_the_owner_opened_is_unchanged(self):
        card = self.menu()
        self.assertEqual(card["state"], "info")
        self.assertNotIn("expires_at", card)
        self.press()
        self.assertEqual(self.closings(), [])

    def test_an_asked_menu_waits_with_an_end(self):
        before = time.time()
        card = self.menu("--asks")
        self.assertEqual((asked_menu.menu_id(card["id"]), card["state"]), (self.CARD_ID, "pending"))
        self.assertNotEqual(card["id"], self.CARD_ID)
        self.assertAlmostEqual(card["expires_at"] / 1000, before + asked_menu.ASK_TTL_S, delta=self.SLACK)

    def test_a_press_closes_it_once_under_its_own_id(self):
        asked = self.menu("--asks")
        self.press()
        self.press()
        [closed] = self.closings()
        self.assertEqual(closed["id"], asked["id"])
        self.assertNotIn("buttons", closed)

    def test_a_press_on_a_menu_the_owner_opened_since_closes_the_waiting_one(self):
        self.menu("--asks")
        self.menu("--reply-to", "$again")
        self.press(event="$card2")
        self.assertEqual(len(self.closings()), 1)

    def test_closing_leaves_a_menu_the_owner_opened_since_live(self):
        import issued_cards
        self.menu("--asks")
        self.menu("--reply-to", "$again")
        self.press(event="$card2")
        self.assertEqual(len(self.closings()), 1)
        self.assertIsNotNone(issued_cards.live(self.ws, "$card2"))

    def test_a_refused_press_closes_nothing_and_the_menu_keeps_waiting(self):
        self.menu("--asks")
        with self.refusing():
            self.press()
        self.assertEqual(self.closings(), [])
        self.press()
        self.assertEqual(len(self.closings()), 1)


    # ── after its day, and beside another menu of the same kind ──────────────────

    HOUR = 3600

    def at(self, hours):
        """Set the clock to `hours` after the first call."""
        if not hasattr(self, "zero"):
            self.zero = time.time()
            self.clock_now = lambda: self.zero + self.hours * self.HOUR
            self.hours = 0
            patches = [mock.patch("time.time", lambda: self.clock_now())]
            for command in (self.MODULE.cmd_post, self.MODULE.cmd_reply):
                patches.append(mock.patch.dict(command.__kwdefaults__, {"now": lambda: self.clock_now()}))
            for patch in patches:
                patch.start()
                self.addCleanup(patch.stop)
        self.hours = hours
        if hasattr(self, "clock"):
            self.clock.t = self.clock_now()

    def ask(self, hours, *flags):
        """Post a menu at that hour: (its event, its card)."""
        self.at(hours)
        card = self.menu(*flags)
        return f"$card{len(self.fake.calls)}", card

    def press_on(self, hours, menu):
        """Press the same button on `menu`, arriving at that hour: (the answer, the cards it sent)."""
        self.at(hours)
        event, _ = menu
        before = len(self.fake.cards())
        acted = self.acted()
        answer = self.press(event=event)[1]
        closed = [c["id"] for c in self.fake.cards()[before:]
                  if c["state"] == "done" and asked_menu.menu_id(c["id"]) == self.CARD_ID]
        return answer, closed, self.acted() - acted

    def test_a_press_after_the_menu_ended_does_nothing(self):
        menu = self.ask(0, "--asks")
        answer, closed, acted = self.press_on(25, menu)
        self.assertEqual((closed, acted), ([], 0), answer)
        self.assertEqual(answer.get("say"), model.ac.UNMATCHED_CLICK)

    def test_a_press_just_before_the_end_acts(self):
        menu = self.ask(0, "--asks")
        _, closed, acted = self.press_on(23.9, menu)
        self.assertEqual((closed, acted), ([menu[1]["id"]], 1))

    def test_a_late_press_neither_acts_through_the_next_ask_nor_answers_it(self):
        old, new = self.ask(0, "--asks"), self.ask(30, "--asks")
        answer, closed, acted = self.press_on(31, old)
        self.assertEqual((closed, acted), ([], 0), answer)
        _, closed, acted = self.press_on(32, new)
        self.assertEqual((closed, acted), ([new[1]["id"]], 1))

    def test_a_late_press_leaves_a_menu_the_owner_opened_alone(self):
        import issued_cards
        old, mine = self.ask(0, "--asks"), self.ask(30)
        answer, closed, acted = self.press_on(31, old)
        self.assertEqual((closed, acted), ([], 0), answer)
        self.assertIsNotNone(issued_cards.live(self.ws, mine[0]))
        _, closed, acted = self.press_on(32, mine)
        self.assertEqual((closed, acted), ([], 1))      # the ask that ended needs no answer any more

    def test_a_close_that_comes_late_is_not_the_next_asks(self):
        """The next ask goes out while the close of the first is on its way: it still waits, and its own
        press closes it."""
        old, later = self.ask(0, "--asks"), []
        send = self.fake.execute

        def slow(action, arguments, **kw):
            card = (arguments.get("extra_content") or {}).get(model.ac.CARD_KEY) or {}
            if card.get("state") == "done" and card["id"].startswith(self.CARD_ID) and not later:
                later.append(None)
                later[0] = self.ask(1, "--asks")
            return send(action, arguments, **kw)
        with mock.patch.object(self.fake, "execute", slow):
            _, closed, _ = self.press_on(0.5, old)
        new = later[0]
        self.assertNotEqual(old[1]["id"], new[1]["id"])
        self.assertEqual(closed, [old[1]["id"]])
        _, closed, _ = self.press_on(2, new)
        self.assertEqual(closed, [new[1]["id"]])

    def test_a_close_does_not_carry_the_id_of_a_menu_the_owner_opened(self):
        old, mine = self.ask(0, "--asks"), self.ask(1)
        _, closed, acted = self.press_on(2, mine)
        self.assertEqual((closed, acted), ([old[1]["id"]], 1))
        self.assertNotIn(mine[1]["id"], closed)

    def test_a_press_answers_that_menu_and_the_ones_asked_before_it(self):
        first, second, third = (self.ask(hour, "--asks") for hour in (0, 1, 2))
        _, closed, _ = self.press_on(3, second)
        self.assertEqual(closed, [first[1]["id"], second[1]["id"]])
        _, closed, _ = self.press_on(4, second)
        self.assertEqual(closed, [])
        _, closed, _ = self.press_on(5, third)
        self.assertEqual(closed, [third[1]["id"]])

    def test_a_press_on_an_earlier_menu_of_the_owners_does_not_answer_an_ask_posted_since(self):
        mine, ask = self.ask(0), self.ask(1, "--asks")
        self.assertEqual(self.press_on(2, mine)[1:], ([], 1))
        self.assertEqual(self.press_on(5, ask)[1:], ([ask[1]["id"]], 1))

    def test_a_repeat_of_the_same_send_keeps_the_first_end(self):
        import issued_cards
        self.fake.replay = True
        event, card = self.ask(0, "--asks", "--reply-to", "$question")
        self.at(20)
        again = self.menu("--asks", "--reply-to", "$question")
        self.assertEqual((again["id"], again["expires_at"]), (card["id"], card["expires_at"]))
        self.assertEqual(self.press_on(25, (event, card))[1:], ([], 0))
        sent = len(self.fake.calls)
        rc, out = self.run_(["post", "--room", model.DM, "--asks", "--reply-to", "$question"])
        self.assertEqual((rc, out["status"], out["why"]), (1, "failed", asked_menu.ENDED))
        self.assertEqual(len(self.fake.calls), sent)
        self.assertIsNone(issued_cards.live(self.ws, event))

    def sending(self, until, *flags):
        """Post a menu whose send takes until that hour: (its event, its card, what was said, its record)."""
        import issued_cards
        send = self.fake.execute

        def slow(*a, **kw):
            self.at(until)
            return send(*a, **kw)
        with mock.patch.object(self.fake, "execute", slow):
            _, out = self.run_(["post", "--room", model.DM, "--asks", *flags])
        return out["event_id"], self.fake.cards()[-1], out, issued_cards.live(self.ws, out["event_id"])

    def test_a_slow_send_does_not_move_the_end(self):
        self.at(0)
        event, card, _, kept = self.sending(1)
        self.assertEqual(kept["expires_at"], card["expires_at"] / 1000)
        self.assertEqual(self.press_on(24.5, (event, card))[1:], ([], 0))

    def test_a_send_that_returns_after_the_end_has_no_buttons(self):
        self.at(0)
        event, card, out, kept = self.sending(25)
        self.assertEqual((out["status"], out.get("why"), kept), ("posted", asked_menu.ENDED, None))
        self.assertEqual(self.press_on(25.1, (event, card))[1:], ([], 0))

    def test_a_repeat_that_returns_after_the_end_does_not_revive_it(self):
        self.fake.replay = True
        event, card = self.ask(0, "--asks", "--reply-to", "$question")
        self.at(23.9)
        again, _, out, kept = self.sending(24.1, "--reply-to", "$question")
        self.assertEqual((again, out.get("why"), kept), (event, asked_menu.ENDED, None))
        self.assertEqual(self.press_on(24.2, (event, card))[1:], ([], 0))

    def test_two_asks_in_one_millisecond_keep_their_order(self):
        self.at(0)
        self.zero = int(self.zero) + 0.0001
        first, second = (self.ask(0, "--asks", "--reply-to", to) for to in ("$one", "$two"))
        self.assertEqual(first[1]["expires_at"], second[1]["expires_at"])
        self.assertEqual(self.press_on(1, first)[1:], ([first[1]["id"]], 1))
        self.assertEqual(self.press_on(4, second)[1:], ([second[1]["id"]], 1))

    def test_the_wait_for_the_ledger_counts_too(self):
        import file_lock
        import issued_cards
        self.at(0)
        card, lock = self.menu("--asks"), file_lock.locked_file

        def waited(*a, **kw):
            self.at(25)
            return lock(*a, **kw)
        with mock.patch.object(file_lock, "locked_file", waited):
            self.assertFalse(issued_cards.record(self.ws, "$late", card, room=model.DM,
                                                 ends_at=card["expires_at"] / 1000))
        self.assertIsNone(issued_cards.live(self.ws, "$late", now=0))

    def test_an_older_ask_stops_acting_when_a_newer_answer_closes_it(self):
        old, new = self.ask(0, "--asks"), self.ask(1, "--asks")
        self.assertEqual(self.press_on(2, new)[1:], ([old[1]["id"], new[1]["id"]], 1))
        answer, closed, acted = self.press_on(3, old)
        self.assertEqual((closed, acted, answer["status"]), ([], 0, self.STALE), answer)
        self.assertEqual(self.press_on(4, new)[1:], ([], 1))    # the one answered still gives its answer

    def test_only_an_asked_menu_acts_for_a_shorter_time(self):
        import issued_cards
        asked, opened = self.ask(0, "--asks"), self.ask(1)
        self.at(25)
        self.assertEqual([issued_cards.live(self.ws, menu[0]) is not None for menu in (asked, opened)], [False, True])


class Model(Asked, model.Base):
    CARD_ID, SLACK, MODULE = model.mc.CARD_ID, 60, model.mc

    BUTTON = "sonnet"

    def acted(self):
        return len(self.launch.calls)

    def refusing(self):
        return mock.patch.object(model.mc, "tapped_model", lambda *a: "")


class Runtime(Asked, runtime.Base):
    CARD_ID, SLACK, MODULE = runtime.rtc.CARD_ID, 60, runtime.rtc

    BUTTON = "Switch the core to Claude Code"

    def setUp(self):
        super().setUp()
        self.clock.t = time.time()

    def acted(self):
        return len(self.launch.calls)

    def refusing(self):
        return mock.patch.object(runtime.rtc, "NAMES", {})


class Account(Asked, account.Base):
    CARD_ID, SLACK, MODULE = account.acc.CARD_ID, 60, account.acc

    def setUp(self):
        super().setUp()
        self.signed_in(account.A)
        self.keep(account.B)

    BUTTON, STALE = "Add account", "say"    # a stale account card is answered with the current one

    def acted(self):
        return len([c for c in self.fake.cards() if c["id"] == account.acc.NOTE_ID])

    def test_a_busy_answer_leaves_the_menu_waiting(self):
        self.menu("--asks")
        with mock.patch.object(account.acc, "admit", lambda *a, **k: False):
            self.tap("Use bob@work.io", card_id=self.fake.cards()[0]["id"])
        self.assertIn(account.acc.BUSY, self.outputs[-1])
        self.assertEqual(self.closings(), [])

    def refusing(self):
        return mock.patch.object(account.acc, "_act",
                                 lambda *a, **k: account.acc._emit({"status": "refused", "say": "no"}, 2))


class WorkersOwnAccountCard(unittest.TestCase):
    def test_it_takes_the_same_state_and_end(self):
        with mock.patch.object(account.acc, "worker_shares", lambda ws: False):
            _, asked = account.acc.worker_card(Path("."), {}, [], until=5000)
            _, opened = account.acc.worker_card(Path("."), {}, [])
        self.assertEqual((asked["state"], asked["expires_at"], opened["state"]), ("pending", 5000, "info"))
        self.assertNotIn("expires_at", opened)


class AccountConfirmation(account.SelfRunBase):
    """A switch that asks "Switch?" first: the confirmation answers the menu it came from."""
    USE = "Use alice@example.com · Acme"

    def ask(self, *flags):
        rc, out = self.run_(["post", "--room", account.DM, *flags])
        self.assertEqual((rc, out["status"]), (0, "posted"), out)
        return out["event_id"], self.fake.cards()[-1]["id"]

    def confirmed(self, menu):
        """Pick the other account on `menu` and confirm: the ids closed by that."""
        before = len(self.fake.cards())
        with mock.patch.object(account.acc, "consent", lambda ws, cdir, key: ("This is why I ask.", {"left": "x", "pairs": []})), \
                mock.patch.object(account.acc.signins, "switch", lambda *a, **k: (True, "Switched.")):
            rc, out = self.tap(self.USE, event=menu[0], card_id=menu[1], confirm=False,
                               source_message_id=f"$pick{before}")
            self.assertEqual(out["status"], "asked", out)
            self.assertEqual(self.closed(before), [])
            self.tap(account.acc.SWITCH_WORDS, event=out["event_id"], card_id=account.acc.CORE_CONFIRM_ID,
                     source_message_id=f"$confirm{before}")
        return self.closed(before)

    def closed(self, since):
        return [c["id"] for c in self.fake.cards()[since:]
                if c["state"] == "done" and asked_menu.menu_id(c["id"]) == account.acc.CARD_ID]

    def setUp(self):
        super().setUp()
        self.both_saved()

    def test_it_answers_the_menu_it_came_from_and_never_one_asked_since(self):
        first, second = self.ask("--asks"), self.ask("--asks", "--reply-to", "$later")
        self.assertEqual(self.confirmed(first), [first[1]])
        self.assertEqual(self.confirmed(second), [second[1]])

    def test_one_asked_again_still_answers_the_first_menu(self):
        event = "$menu"
        for _ in range(2):
            headers = {"channel_id": account.DM, "reply_to_event": event, "user_id": account.OWNER}
            with mock.patch.object(account.acc, "consent", lambda ws, cdir, key: ("Why.", {})):
                event = account.acc.ask_confirm(self.ws, headers, "0" * 16, "Alice", time.time(), core=account.CORE,
                                                execute=self.fake.execute)["event_id"]
            self.assertEqual(account.acc.menu_behind(self.ws, event), "$menu")

    def test_one_from_a_later_menu_answers_the_earlier_ask(self):
        first, mine = self.ask("--asks"), self.ask("--reply-to", "$later")
        self.assertEqual(self.confirmed(mine), [first[1]])


class WhoseMenuItIs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)

    def own(self, card_id, op="op"):
        return asked_menu.own(self.ws, {"id": card_id}, op, True, time.time())[0]["id"]

    def test_a_press_on_a_workers_asked_menu_is_the_workers(self):
        def tap(card_id):
            return account.acc.workers_tap({"card_click": json.dumps({"card_id": card_id, "action": "Use"})}, None)
        self.assertTrue(tap(self.own(account.acc.WORKER_CARD_ID)))
        self.assertFalse(tap(self.own(account.acc.CARD_ID)))

    def test_a_press_leaves_the_same_menu_waiting_in_another_room(self):
        for room in ("!one", "!two"):
            asked_menu.posted(self.ws, {"id": f"a-menu.{room[1:]}", "expires_at": 5000}, room,
                              {"status": "posted", "event_id": "$menu"}, asked_menu.Ask(1, 5))
        sent = []
        asked_menu.pressed(self.ws, "a-menu", "Model", "!one", ("$menu", 1),
                           lambda body, card, op: sent.append(card["id"]) or {"status": "posted"}, 1)
        self.assertEqual(sent, ["a-menu.one"])

    def test_a_press_on_another_kind_of_card_answers_no_menu(self):
        import issued_cards
        card = model.ac.build("another", "pending", title="t", body="b",
                              buttons=[model.ac.button("Go", "reply", reply="Go")])[1]
        issued_cards.record(self.ws, "$other", card, room="!r")
        self.assertIsNone(asked_menu.answering(self.ws, "a-menu", "$other"))
        self.assertIsNotNone(asked_menu.answering(self.ws, "another", "$other"))

    def test_a_ledger_that_cannot_be_written_leaves_the_refusal_to_the_send(self):
        with mock.patch.object(asked_menu.issued_cards, "intend", side_effect=PermissionError):
            _, ask = asked_menu.own(self.ws, {"id": "a-menu"}, "op", True, 1000.0)
        self.assertEqual(ask, (1000.0, 1000.0 + asked_menu.ASK_TTL_S))


class WhatAnswersTheAsk(unittest.TestCase):
    def closed_by(self, **answer):
        closed = []
        with contextlib.redirect_stdout(io.StringIO()) as out:
            got = asked_menu.if_answered(lambda: print(json.dumps(answer)) or 7, lambda: closed.append(1))
        self.assertEqual((got, json.loads(out.getvalue())), (7, answer))
        return bool(closed)

    def test_only_an_answer_closes(self):
        for status in ("started", "done", "say"):
            self.assertTrue(self.closed_by(status=status), status)
        for status in ("refused", "failed", "asked", account.ac.FORGED):
            self.assertFalse(self.closed_by(status=status), status)
        self.assertFalse(self.closed_by(status="say", waits=True))

    def test_a_close_that_raises_does_not_fail_the_press(self):
        def close():
            raise RuntimeError("no")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(asked_menu.if_answered(lambda: print('{"status": "started"}') or 0, close), 0)
        self.assertIn("RuntimeError", err.getvalue())


class FailedWrites(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)
        self.card = {"id": "a-menu.1", "expires_at": 5000}

    def posted(self, event="$menu"):
        out = {"status": "posted", "event_id": event}
        asked_menu.posted(self.ws, self.card, "!r", out, asked_menu.Ask(1, 5))
        return out

    def test_a_record_that_cannot_be_written_is_said(self):
        with mock.patch.object(asked_menu, "write_whole", side_effect=PermissionError):
            self.assertIn("will not be closed (PermissionError)", self.posted()["why"])

    def test_a_send_that_failed_is_tried_again_and_an_unreadable_record_is_passed_over(self):
        self.posted()
        [record] = self.ws.joinpath(*asked_menu.MENUS).iterdir()
        record.with_name(record.name.replace("a-menu.1", "a-menu.0")).write_text("{")
        sent, answers = [], iter(["failed", "posted"])
        post = lambda body, card, op: sent.append(op) or {"status": next(answers)}
        for _ in range(3):
            asked_menu.pressed(self.ws, "a-menu", "Model", "!r", ("$menu", 1), post, 1)
        self.assertEqual((len(sent), len(set(sent))), (2, 1))

    def test_a_record_that_cannot_be_removed_repeats_the_same_send(self):
        self.posted()
        sent = []
        post = lambda body, card, op: sent.append(op) or {"status": "posted"}
        with mock.patch.object(Path, "unlink", side_effect=PermissionError):
            for _ in range(2):
                asked_menu.pressed(self.ws, "a-menu", "Model", "!r", ("$menu", 1), post, 1)
        self.assertEqual(len(set(sent)), 1)
        self.assertEqual(len(sent), 2)


if __name__ == "__main__":
    unittest.main()
