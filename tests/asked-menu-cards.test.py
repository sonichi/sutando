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
    CARD_ID = ""

    def menu(self, *flags):
        rc, out = self.run_(["post", "--room", model.DM, *flags])
        self.assertEqual((rc, out["status"]), (0, "posted"), out)
        return self.fake.cards()[-1]

    def closings(self):
        return [c for c in self.fake.cards() if c["id"] == self.CARD_ID and c["state"] == "done"]

    def test_a_menu_the_owner_opened_is_unchanged(self):
        card = self.menu()
        self.assertEqual(card["state"], "info")
        self.assertNotIn("expires_at", card)
        self.press()
        self.assertEqual(self.closings(), [])

    def test_an_asked_menu_waits_with_an_end(self):
        before = time.time()
        card = self.menu("--asks")
        self.assertEqual((card["id"], card["state"]), (self.CARD_ID, "pending"))
        self.assertAlmostEqual(card["expires_at"] / 1000, before + asked_menu.ASK_TTL_S, delta=self.SLACK)

    def test_a_press_closes_it_once_under_its_own_id(self):
        self.menu("--asks")
        self.press()
        self.press()
        [closed] = self.closings()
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


class Model(Asked, model.Base):
    CARD_ID, SLACK = model.mc.CARD_ID, 60

    def press(self, event="$card1"):
        self.tap("sonnet", event=event)

    def refusing(self):
        return mock.patch.object(model.mc, "tapped_model", lambda *a: "")


class Runtime(Asked, runtime.Base):
    CARD_ID, SLACK = runtime.rtc.CARD_ID, 10 ** 10  # its clock is a fake

    def press(self, event="$card1"):
        self.tap("Switch the core to Claude Code", event=event)

    def refusing(self):
        return mock.patch.object(runtime.rtc, "NAMES", {})


class Account(Asked, account.Base):
    CARD_ID, SLACK = account.acc.CARD_ID, 60

    def setUp(self):
        super().setUp()
        self.signed_in(account.A)
        self.keep(account.B)

    def press(self, event="$card1"):
        self.tap("Add account", event=event)

    def test_a_busy_answer_leaves_the_menu_waiting(self):
        self.menu("--asks")
        with mock.patch.object(account.acc, "admit", lambda *a, **k: False):
            self.tap("Use bob@work.io")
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

    def test_a_confirmation_card_answers_for_its_menu_only_when_named(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ws, sent = Path(tmp.name), []
        asked_menu.posted(ws, {"id": "a-menu"}, "!r", {"status": "posted", "event_id": "$menu"}, True)
        headers = {"card_click": json.dumps({"card_id": "a-confirm", "action": "Switch"})}
        post = lambda body, card, op: sent.append(card["id"]) or {"status": "posted"}
        self.assertIsNone(asked_menu.pressed(ws, "a-menu", "Account", "!r", headers, post))
        asked_menu.pressed(ws, "a-menu", "Account", "!r", headers, post, also=("a-confirm",))
        self.assertEqual(sent, ["a-menu"])


class FailedWrites(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)
        self.card = {"id": "a-menu"}

    def posted(self, event="$menu"):
        out = {"status": "posted", "event_id": event}
        asked_menu.posted(self.ws, self.card, "!r", out, True)
        return out

    def test_a_record_that_cannot_be_written_is_said(self):
        with mock.patch.object(asked_menu, "write_whole", side_effect=PermissionError):
            self.assertIn("will not be closed (PermissionError)", self.posted()["why"])

    def test_a_record_that_cannot_be_removed_repeats_the_same_send(self):
        self.posted()
        sent = []
        post = lambda body, card, op: sent.append(op) or {"status": "posted"}
        with mock.patch.object(Path, "unlink", side_effect=PermissionError):
            for _ in range(2):
                headers = {"card_click": json.dumps({"card_id": "a-menu", "action": "Opus"})}
                asked_menu.pressed(self.ws, "a-menu", "Model", "!r", headers, post)
        self.assertEqual(len(set(sent)), 1)
        self.assertEqual(len(sent), 2)


if __name__ == "__main__":
    unittest.main()
