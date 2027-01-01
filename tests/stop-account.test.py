#!/usr/bin/env python3
"""Whose stop it is: the id of the account and the model that stopped, on the card and in the heartbeat's
record (src/stop_account.py, core_quota_notice, core_recovery_state). All accounts here are made up."""
import base64
import importlib.util
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
import core_quota_notice as cqn
import core_recovery_state as crs
import stop_account as sa

_spec = importlib.util.spec_from_file_location("core_input_watch", REPO / "src" / "core-input-watch.py")
M = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(M)

A, B = "a" * 16, "b" * 16
NOW = 1_763_730_000.0
SHAPE = re.compile(r"sacc_[0-9a-f]{12}")


class Base(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ws, self.t, self.on, self.sent = Path(td.name), NOW, A, []
        self.model, self.stops, self.closed, self.settles = "opus", [], [], True

        def send(text, signed_out=False, stop="", follow=False, stop_account="", stop_model=""):
            self.sent.append((stop_account, stop_model))
            self.stops.append(stop)
            return {"event": f"$card{len(self.sent)}", "item": {"id": stop}}
        send.stops = True
        send.settle = lambda event, signed_out=False, item=None, stop="": self.closed.append(stop) or True
        self.send = send

    def notice(self, **over):
        return cqn.QuotaNotice(self.ws, "Claude Code", self.send, log=lambda *a: None, now=lambda: self.t,
                               **{"signin": lambda: self.on, "model": lambda: self.model, **over})

    def record(self, account=None, runtime="claude"):
        with patch.object(crs.core_limit_hold, "launch_identity", return_value=("opus", account or self.on)):
            return crs.gather(self.ws, {"state": "idle-ready"}, now=self.t, runtime=runtime)


class TheId(Base):
    def test_it_is_stable_here_differs_by_account_and_runtime_and_says_nothing_of_the_account(self):
        first = sa.label(self.ws, "claude", A)
        self.assertRegex(first, SHAPE)
        self.assertEqual(sa.label(self.ws, "claude", A), first)
        self.assertEqual(len({first, sa.label(self.ws, "claude", B), sa.label(self.ws, "codex", A)}), 3)
        self.assertNotIn(A[:6], first)
        key = self.ws / "state" / "recovery" / sa.KEY
        self.assertEqual((len(key.read_bytes()), key.stat().st_mode & 0o777), (32, 0o600))
        self.assertNotEqual(key.read_bytes(), sa.runtime_models._secret(self.ws), "a key of its own")

    def test_another_agent_gives_the_same_account_another_id(self):
        with tempfile.TemporaryDirectory() as other:
            self.assertNotEqual(sa.label(other, "claude", A), sa.label(self.ws, "claude", A))

    def test_no_account_or_no_secret_is_no_id(self):
        self.assertEqual((sa.label(self.ws, "claude", ""), sa.label(self.ws, "claude", None)), ("", ""))
        with patch.object(sa.runtime_models, "host_key", side_effect=PermissionError):
            self.assertEqual(sa.label(self.ws, "claude", A), "")

    def test_a_codex_login_is_told_by_its_account_never_its_tokens(self):
        def login(account, email, token="t1"):
            part = base64.urlsafe_b64encode(json.dumps({"email": email}).encode()).decode().rstrip("=")
            path = self.ws / "auth.json"
            path.write_text(json.dumps({"tokens": {"account_id": account, "id_token": f"h.{part}.s", "access_token": token}}))
            return sa.codex_digest(path)
        one = login("acc-1", "one@example.com")
        self.assertRegex(one, r"^[0-9a-f]{16}$")
        self.assertEqual(login("acc-1", "one@example.com", "t2"), one, "a renewed token is the same account")
        self.assertNotEqual(login("acc-2", "one@example.com"), one)
        (self.ws / "auth.json").write_text(json.dumps({"OPENAI_API_KEY": "made-up", "tokens": None}))
        self.assertEqual((sa.codex_digest(self.ws / "auth.json"), sa.codex_digest(self.ws / "none.json")), ("", ""))
        with patch.dict(os.environ, {"CODEX_HOME": str(self.ws)}):
            self.assertEqual(sa.codex_login(), str(self.ws / "auth.json"))


class OnTheStop(Base):
    def test_the_card_and_the_record_name_the_same_account_and_model(self):
        self.notice().hit("3pm", NOW + 7200, model="Fable")
        told = sa.label(self.ws, "claude", A)
        self.assertEqual(self.sent, [(told, "fable")])
        rec = self.record()
        self.assertEqual((rec["stop_account"], rec["stop_model"], rec["account_now"]), (told, "fable", told))

    def test_it_stays_through_a_restart_a_further_card_and_a_switch(self):
        self.notice().hit("3pm", NOW + 7200, model="Fable")
        self.t += 600
        self.notice().hit("3pm", NOW + 7200, tasks=["task-2"])
        self.on = B
        self.assertEqual(len(set(self.sent)), 1, "a further card of the stop says the same")
        self.assertEqual(len(self.sent), 2)
        rec = self.record()
        self.assertEqual((rec["stop_account"], rec["account_now"]),
                         (sa.label(self.ws, "claude", A), sa.label(self.ws, "claude", B)))

    def test_a_limit_on_every_model_names_none(self):
        self.notice().hit("3pm", NOW + 7200)
        self.assertEqual(self.sent, [(sa.label(self.ws, "claude", A), "")])
        self.assertNotIn("stop_model", self.record())

    def test_a_sign_out_names_no_model(self):
        self.notice().hit(why=cqn.SIGNED_OUT, model="Fable")
        self.assertEqual(self.sent, [(sa.label(self.ws, "claude", A), "")])

    def test_an_account_that_cannot_be_read_is_left_out(self):
        self.on = ""
        self.notice().hit("3pm", NOW + 7200, model="Fable")
        self.assertEqual(self.sent, [("", "fable")])
        with patch.object(crs.core_limit_hold, "launch_identity", side_effect=OSError):
            rec = crs.gather(self.ws, {"state": "idle-ready"}, now=self.t, runtime="claude")
        self.assertEqual([k for k in ("stop_account", "account_now") if k in rec], [])
        self.assertIn("stop_id", rec)

    def test_just_after_a_switch_nobody_is_named(self):
        self.notice().hit("3pm", NOW + 7200, switched=True)
        self.assertEqual(self.sent, [("", "")])
        self.assertNotIn("on", self.notice().load())

    def test_a_codex_core_names_its_own_account(self):
        self.notice(kind="codex").hit("3pm", NOW + 7200)
        with patch.object(sa, "codex_digest", return_value=B):
            rec = self.record(runtime="codex")
        self.assertEqual((rec["stop_account"], rec["account_now"]),
                         (sa.label(self.ws, "codex", A), sa.label(self.ws, "codex", B)))


class Stops(Base):
    def stopped(self, reset=NOW + 7200, **how):
        self.assertEqual(self.notice().hit("3pm" if reset else "", reset, **how), "quota-card")
        return self.stops[-1]

    def works(self, by_screen=True):
        """The core is seen working for longer than a confirmation takes."""
        for _ in range(3):
            self.notice().cleared(by_screen=by_screen)
            self.t += cqn.CONFIRM_S
        return self.closed

    def open(self):
        rec = self.record()
        return [rec.get("stop_id"), *(r["stop_id"] for r in rec.get("other_stops") or [])]


class WhatCloses(Stops):
    """A recovery closes the stop of the account and the model that work again, and no other."""

    def test_the_same_account_after_a_restart_closes_it_once_confirmed(self):
        first = self.stopped(model="")
        self.assertEqual(self.notice().cleared(by_screen=True), "quota-cleared")
        self.assertEqual((self.closed, self.open()), ([], [first]))
        self.t += cqn.CONFIRM_S
        self.notice().cleared(by_screen=True)
        self.assertEqual((self.closed, self.notice().load()), ([first], {}))

    def test_another_account_working_never_closes_it_and_its_own_does(self):
        for by_screen in (True, False):
            with self.subTest(by_screen=by_screen):
                first = self.stopped(model="")
                self.on = B
                self.assertEqual(self.notice().cleared(by_screen=by_screen), "quota-cleared", "the core does work")
                self.assertNotIn(first, self.works(by_screen))
                self.assertEqual(self.open(), [first])
                self.on = A
                self.assertEqual(self.works(by_screen).count(first), 1)
                self.assertEqual(self.notice().load(), {})
                self.t = NOW

    def test_its_reset_time_closes_nothing_whoever_works(self):
        for on, model, own in ((B, "opus", ""), (A, "opus", "Fable"), ("", "opus", ""), (A, "", "Fable")):
            for by_screen in (True, False):
                with self.subTest(on=on, model=model, own=own, by_screen=by_screen):
                    self.setUp()
                    first = self.stopped(model=own)
                    self.on, self.model = on, model
                    for self.t in (NOW + 7199, NOW + 7200, NOW + 90 * 86400):
                        self.assertEqual((self.works(by_screen), self.open()), ([], [first]))
                    self.on, self.model = A, "fable"
                    self.assertEqual((self.works(by_screen), self.open()), ([first], [None]))

    def test_still_limited_past_its_reset_time_it_is_the_same_stop(self):
        first = self.stopped(model="")
        self.t = NOW + 7201
        self.assertEqual(self.notice().hit("", None, model=""), "")
        self.on = B
        second = self.stopped(reset=NOW + 14400, model="")
        self.assertEqual((self.open(), self.closed), ([second, first], []))
        self.on = A
        self.assertEqual(self.notice().hit("", None, model=""), "")
        self.assertEqual((self.open(), self.stops, self.closed), ([first, second], [first, second], []))

    def test_working_again_before_its_reset_time_closes_it(self):
        first = self.stopped(model="Fable")
        self.model, self.t = "fable", NOW + 60
        self.assertEqual((self.works(), self.open()), ([first], [None]))

    def test_without_a_known_reset_time_it_stays_open(self):
        first = self.stopped(reset=None, model="")
        self.on, self.t = B, NOW + 30 * 86400
        self.assertEqual((self.works(), self.open()), ([], [first]))

    def test_another_model_working_never_closes_a_models_own_limit(self):
        first = self.stopped(model="Fable")
        self.assertEqual((self.works(), self.open()), ([], [first]))
        for unknown in ("", "default", None):
            self.model = unknown
            self.assertEqual(self.works(), [], unknown)
        self.model = "claude-fable-5-2[1m]"
        self.assertEqual(self.works(), [first])

    def test_a_limit_on_every_model_closes_on_whatever_model_works(self):
        first = self.stopped(model="")
        self.model = "haiku"
        self.assertEqual(self.works(), [first])

    def test_an_account_that_cannot_be_read_now_proves_nothing(self):
        first = self.stopped(model="")
        self.on = ""
        self.assertEqual((self.works(), self.open()), ([], [first]))
        self.on = A
        self.assertEqual(self.works(), [first])

    def test_another_runtime_working_closes_nothing(self):
        first = self.stopped(model="")
        codex = cqn.QuotaNotice(self.ws, "Codex", self.send, log=lambda *a: None, now=lambda: self.t,
                                signin=lambda: A, model=lambda: "opus")
        codex.cleared()
        self.assertEqual((self.closed, self.open()), ([], [first]))
        self.assertEqual(codex.hit(), "quota-card")
        self.assertEqual((self.closed, self.open()), ([], [self.stops[1], first]))
        self.notice().cleared()
        self.assertEqual((self.closed, self.open()), ([first], [self.stops[1]]))

    def test_the_account_read_between_two_readings_decides_the_second(self):
        first = self.stopped(model="")
        self.notice().cleared(by_screen=True)
        self.t += cqn.CONFIRM_S
        self.on = B
        self.notice().cleared(by_screen=True)
        self.assertEqual((self.closed, self.open()), ([], [first]))
        self.on = A
        self.notice().cleared(by_screen=True)
        self.assertEqual(self.closed, [], "seen once again on its account: not confirmed yet")
        self.assertEqual(self.works(), [first])

    def test_a_sign_out_closes_on_its_own_accounts_sign_in_alone(self):
        for own in ("works", "limit"):
            with self.subTest(own=own):
                self.setUp()
                first = self.stopped(reset=None, why=cqn.SIGNED_OUT)
                self.on = B
                self.assertEqual((self.works(), self.open()), ([], [first]))
                second = self.stopped(model="")
                self.assertEqual((self.open(), self.closed), ([second, first], []), "a limit of the other account")
                self.on = A
                if own == "works":
                    self.assertEqual((self.works(), self.open()), ([first], [second]))
                else:
                    third = self.stopped(model="")
                    self.assertEqual((self.open(), self.closed), ([third, second], [first]), "a limit needs a sign-in")

    def test_two_accounts_signed_out_are_two_stops(self):
        first = self.stopped(reset=None, why=cqn.SIGNED_OUT)
        self.on = B
        second = self.stopped(reset=None, why=cqn.SIGNED_OUT)
        self.on = A
        self.assertEqual(self.notice().hit(why=cqn.SIGNED_OUT), "", "signed out again: the same stop")
        self.assertEqual((self.open(), self.stops), ([first, second], [first, second]))
        self.on = B
        self.assertEqual((self.works(), self.open()), ([second], [first]))

    def test_a_sign_out_is_never_taken_for_another_stop_kept_open(self):
        for kept, on in ((cqn.SIGNED_OUT, ""), ("quota", A)):
            with self.subTest(kept=kept, on=on):
                self.setUp()
                first = self.stopped(reset=None, why=kept)
                self.on = B
                self.works()
                self.on = on
                second = self.stopped(reset=None, why=cqn.SIGNED_OUT)
                self.assertEqual((self.open(), self.closed), ([second, first], []))

    def test_two_accounts_stopped_are_two_stops_and_each_closes_by_itself(self):
        first = self.stopped(model="")
        self.on, self.t = B, self.t + 60
        second = self.stopped(model="")
        self.assertEqual((self.open(), self.closed), ([second, first], []))
        rec = self.record()
        self.assertEqual(rec["other_stops"], [{"stop_id": first, "stop_account": sa.label(self.ws, "claude", A)}])
        self.assertEqual((self.works(), self.open()), ([second], [first]))
        self.on = A
        self.assertEqual(self.works(), [second, first])

    def test_back_at_the_first_accounts_limit_it_is_the_same_stop_with_no_second_card(self):
        first = self.stopped(model="")
        self.on = B
        second = self.stopped(model="")
        self.on = A
        self.assertEqual(self.notice().hit("3pm", NOW + 7200, model=""), "")
        self.assertEqual((self.open(), self.stops, self.closed), ([first, second], [first, second], []))

    def test_one_models_limit_and_the_accounts_are_two_stops_an_unknown_one_is_the_one_told(self):
        first = self.stopped(model="Fable")
        self.assertEqual(self.notice().hit("3pm", NOW + 7200), "", "not known which: the one told")
        second = self.stopped(model="")
        self.assertEqual(self.open(), [second, first])
        self.assertEqual((self.works(), self.open()), ([second], [first]), "opus works: the account's limit is over")

    def test_just_after_a_switch_the_limit_is_taken_for_the_one_told(self):
        first = self.stopped(model="")
        self.on = B
        self.assertEqual(self.notice().hit("3pm", NOW + 7200, switched=True), "")
        self.notice().cleared(by_screen=True)
        self.assertEqual(self.notice().hit("3pm", NOW + 7200, switched=True), "")
        self.assertEqual((self.open(), self.stops), ([first], [first]))

    def test_a_sign_out_or_another_runtime_leaves_a_known_accounts_limit_open(self):
        first = self.stopped(model="")
        self.assertEqual(self.notice().hit(why=cqn.SIGNED_OUT), "quota-card")
        self.assertEqual((self.open(), self.closed), ([self.stops[1], first], []))
        self.on = B
        self.assertEqual((self.works(), self.open()), ([], [self.stops[1], first]))
        self.on = A
        self.assertEqual((sorted(self.works()), self.open()), (sorted(self.stops), [None]))

    def test_a_stop_the_heartbeat_has_no_room_for_stays_open_and_is_counted(self):
        for n, on in enumerate("abcdefg", 1):
            self.on = on * 16
            self.stopped(model="")
            self.assertEqual(self.record().get("other_stops_cut"), n - 5 if n > 5 else None)
        self.assertEqual((self.open(), self.closed), (self.stops[:1:-1], []))
        self.assertEqual([r["stop"] for r in self.notice().load()["others"]], self.stops[5::-1])
        self.on = A
        self.assertEqual(self.works(), self.stops[:1], "one that was cut closes on its own recovery")
        self.assertEqual((self.open(), self.record()["other_stops_cut"]), (self.stops[:1:-1], 1))
        self.on = "g" * 16
        self.works()
        self.assertEqual(self.open(), self.stops[5:0:-1])
        self.assertNotIn("other_stops_cut", self.record(), "all are named again")

    def test_a_close_that_cannot_be_noted_is_kept_and_asked_again(self):
        first = self.stopped(model="")
        self.on = B
        self.works()
        self.on = A
        with patch.object(cqn.QuotaNotice, "_keep_owed", return_value=False):
            self.assertEqual((self.works(), self.open()), ([], [first]))
        self.assertEqual(self.works(), [first])


class Recovered(Stops):
    """`recovered_stops` in the heartbeat: the stops proven over, as the monitor writes them and the bridge reads them."""

    def beat(self):
        """The recovery block the next heartbeat carries."""
        with patch.object(crs.core_limit_hold, "launch_identity", return_value=("opus", self.on)):
            crs.publish(self.ws, crs.gather(self.ws, {"state": "idle-ready"}, now=self.t, runtime="claude"), self.t)
        got = crs.read(self.ws, max_age_s=None)
        open_now = [got.get("stop_id"), *(r["stop_id"] for r in got.get("other_stops") or [])]
        self.assertFalse(set(open_now) & set(got.get("recovered_stops") or []), "never in both")
        return got

    def over(self):
        return self.beat().get("recovered_stops")

    def test_a_recovery_is_listed_once_confirmed_and_repeated_for_a_day_across_restarts(self):
        for how in ({"model": ""}, {"model": "Fable"}, {"why": cqn.SIGNED_OUT, "reset": None}):
            with self.subTest(how=how):
                self.setUp()
                first = self.stopped(**how)
                self.model = "fable"
                self.notice().cleared(by_screen=True)
                self.assertIsNone(self.over(), "seen working once")
                self.t += cqn.CONFIRM_S
                self.notice().cleared(by_screen=True)
                since = self.t
                for self.t in (since, since + 3600, since + cqn.RECOVERED_S - 1):
                    self.notice().cleared(by_screen=True)       # a new notice each time: nothing is kept in memory
                    self.assertEqual(self.over(), [first])
                self.assertNotIn("stop_id", self.beat())
                self.t = since + cqn.RECOVERED_S
                self.assertIsNone(self.over())

    def test_a_turn_answered_proves_it_at_once_and_an_own_limit_proves_a_sign_in(self):
        first = self.stopped(model="")
        self.notice().cleared()
        self.assertEqual(self.over(), [first])
        second = self.stopped(reset=None, why=cqn.SIGNED_OUT)
        self.stopped(model="")
        self.assertEqual(self.over(), [second, first])

    def test_a_limit_that_names_no_model_is_over_on_the_model_it_was_met_on(self):
        """Every Codex limit, and a Claude "usage limit": closed and listed together, or neither."""
        for name, ran, other in (("Claude Code", "claude-opus-5-6[1m]", "sonnet"), ("Codex", "gpt-made-up-5", "gpt-made-up-mini"),
                                 ("Codex", "default", "gpt-made-up-5")):
            for by_screen in (True, False):
                with self.subTest(name=name, ran=ran, by_screen=by_screen):
                    self.setUp()
                    q = lambda: cqn.QuotaNotice(self.ws, name, self.send, log=lambda *a: None, now=lambda: self.t,  # noqa: E731
                                                signin=lambda: self.on, model=lambda: self.model, kind="codex" if name == "Codex" else "claude")
                    self.notice, self.model = q, ran
                    first = self.stopped(**({} if name == "Codex" else {"model": None}))
                    self.assertNotIn("stop_model", self.beat(), "nobody said the limit is that model's own")
                    for self.on, self.model in ((A, other), (B, ran), (A, ""), ("", ran)):
                        self.assertEqual((self.works(by_screen), self.beat()["stop_id"], self.over()), ([], first, None))
                    self.on, self.model = A, ran
                    self.assertEqual((self.works(by_screen), self.over()), ([first], [first]))
                    self.assertNotIn("stop_id", self.beat())

    def told(self):
        """(every open stop's id and the model it names, the stops listed as recovered), as the heartbeat reads them."""
        got = cqn.open_marks(self.ws, self.t)
        rows = [got] if got.get("stop_id") else []
        return ([(r["stop_id"], r.get("stop_model")) for r in rows + got.get("other_stops", [])], got.get("recovered_stops", []))

    def works_on(self, model, by_screen=True):
        self.model = model
        self.works(by_screen)

    def test_a_named_models_limit_after_one_that_named_none_stays_open_when_the_first_is_over(self):
        """One account. On Opus a limit names no model; two minutes on, Sonnet's own limit is met: Opus working again
        is no word about Sonnet, whether or not the first limit named its model."""
        for first in (None, "opus"):
            for by_screen in (True, False):
                with self.subTest(first=first, by_screen=by_screen):
                    self.setUp()
                    self.assertEqual(self.notice().hit("3pm", NOW + 7200, model=first), "quota-card")
                    opus = self.stops[-1]
                    self.t += 120
                    self.model = "sonnet"
                    self.assertEqual(self.notice().hit("3pm", NOW + 7200, tasks=["second"], model="sonnet"), "quota-card")
                    sonnet = self.stops[-1]
                    self.assertNotEqual(sonnet, opus, "a stop of its own")
                    self.assertEqual(self.notice().hit("3pm", NOW + 7200, tasks=["second"], model="sonnet"), "", "told once")
                    self.works_on("opus", by_screen)
                    self.assertEqual((self.told(), self.closed), (([(sonnet, "sonnet")], [opus]), [opus]))
                    self.works_on("sonnet", by_screen)
                    self.assertEqual((self.told(), self.closed), (([], [sonnet, opus]), [opus, sonnet]))

    def test_the_other_way_round_sonnet_working_leaves_the_first_limit_open(self):
        self.notice().hit("3pm", NOW + 7200)
        opus = self.stops[-1]
        self.t, self.model = self.t + 120, "sonnet"
        self.notice().hit("3pm", NOW + 7200, model="sonnet")
        self.works_on("sonnet")
        self.assertEqual(self.told(), ([(opus, None)], [self.stops[-1]]))

    def test_it_holds_when_the_first_limit_had_been_seen_over_once(self):
        """The first is kept as not yet known to be over (`last`) when the second model's limit comes."""
        self.notice().hit("3pm", NOW + 7200)
        opus = self.stops[-1]
        self.notice().cleared(by_screen=True)
        self.t, self.model = self.t + 30, "sonnet"
        self.notice().hit("3pm", NOW + 7200, model="sonnet")
        sonnet = self.stops[-1]
        self.assertNotEqual(sonnet, opus)
        self.works_on("opus")
        self.assertEqual(self.told(), ([(sonnet, "sonnet")], [opus]))

    def test_the_same_limit_named_later_or_no_longer_is_one_stop(self):
        """Opus's limit, read with and without its name on Opus, or as the whole account's: no second card."""
        for names in ((None, "opus", None), ("opus", None, "opus"), (None, "", None), ("", None, "")):
            with self.subTest(names=names):
                self.setUp()
                for name in names:
                    self.notice().hit("3pm", NOW + 7200, model=name)
                    self.t += 20
                self.assertEqual(len(self.sent), 1)
                self.works_on("opus")
                self.assertEqual(self.told(), ([], [self.stops[0]]))

    def test_a_first_limit_whose_model_was_not_read_is_never_closed_by_the_second_ones_recovery(self):
        self.model = ""
        self.notice().hit("3pm", NOW + 7200)
        first = self.stops[-1]
        self.t, self.model = self.t + 120, "sonnet"
        self.notice().hit("3pm", NOW + 7200, model="sonnet")
        for model in ("opus", "sonnet"):
            self.works_on(model)
            self.assertIn(first, [stop for stop, _ in self.told()[0]], model)

    def test_a_limit_that_names_no_model_met_on_a_second_one_keeps_the_one_stop_until_both_work(self):
        """Opus's limit, then one on Sonnet that names no model: it may be the same or Sonnet's own. One card, and
        neither model working alone says it is over, in either order."""
        for first in (None, "opus"):
            for by_screen in (True, False):
                for order in (("opus", "sonnet"), ("sonnet", "opus")):
                    with self.subTest(first=first, by_screen=by_screen, order=order):
                        self.setUp()
                        self.notice().hit("3pm", NOW + 7200, model=first)
                        stop = self.stops[-1]
                        self.t, self.model = self.t + 120, "sonnet"
                        self.assertEqual(self.notice().hit("3pm", NOW + 7200), "", "no second card")
                        self.works_on(order[0], by_screen)
                        self.assertEqual((self.told(), self.closed), (([(stop, first)], []), []), "named as its card is")
                        self.works_on(order[1], by_screen)
                        self.assertEqual((self.told(), self.closed), (([], [stop]), [stop]))

    def met(self, *limits):
        """Each (model in use, the model its limit names), two minutes apart; the stop of each card."""
        for self.model, named in limits:
            self.notice().hit("3pm", NOW + 7200, model=named)
            self.t += 120
        return list(self.stops)

    def test_every_model_it_was_met_on_must_have_worked(self):
        [stop] = self.met(("opus", "opus"), ("sonnet", None), ("fable", None))
        for model in ("sonnet", "opus"):
            self.works_on(model)
            self.assertEqual(self.told(), ([(stop, "opus")], []), model)
        self.works_on("fable")
        self.assertEqual(self.told(), ([], [stop]))

    def test_two_screen_readings_on_two_models_confirm_neither(self):
        [stop] = self.met(("opus", None), ("sonnet", None))
        for self.model, wait in (("opus", cqn.CONFIRM_S + 1), ("sonnet", 1), ("sonnet", 1)):
            self.notice().cleared(by_screen=True)
            self.t += wait
        self.works_on("opus")
        self.assertEqual(self.told(), ([(stop, None)], []), "sonnet was read twice within two seconds: not yet proof")
        self.works_on("sonnet")
        self.assertEqual(self.told(), ([], [stop]))

    def test_a_limit_without_a_name_on_a_model_whose_own_stop_is_open_is_that_ones(self):
        sonnet, opus = self.met(("sonnet", "sonnet"), ("opus", "opus"), ("sonnet", None))
        self.works_on("opus")
        self.assertEqual(self.told(), ([(sonnet, "sonnet")], [opus]))

    def test_another_accounts_stop_on_that_model_does_not_stand_in_for_it(self):
        self.on = B
        self.met(("sonnet", "sonnet"))
        self.on = A
        other, first = self.met(("opus", "opus"), ("sonnet", None))
        self.works_on("opus")
        self.assertEqual(sorted(self.told()[0]), sorted([(first, "opus"), (other, "sonnet")]))
        self.works_on("sonnet")
        self.assertEqual(self.told(), ([(other, "sonnet")], [first]))

    def test_a_stop_whose_card_was_never_sent_is_not_kept_for_another_model(self):
        for by_screen in (True, False):
            with self.subTest(by_screen=by_screen):
                self.setUp()
                self.notice().save({"since": NOW, "stop": "stop_1", "on": A, "ran": "opus", "name": "Claude Code",
                                    "why": "quota", "told": True, "via": "notice"})
                self.works_on("sonnet", by_screen)
                self.assertEqual(self.notice().load(), {})

    def test_met_again_on_a_model_that_cannot_be_read_it_is_the_one_told(self):
        [stop] = self.met(("opus", "opus"), ("", None))
        self.works_on("opus")
        self.assertEqual(self.told(), ([], [stop]))

    def doubts(self):
        """What the newest stop's record holds as unproven: (model, why)."""
        rec = self.notice().load()
        return [tuple(r[:2]) for r in (rec if rec.get("since") else rec.get("last") or (rec.get("others") or [{}])[0]).get("doubts", [])]

    def test_a_first_limit_without_a_model_gets_none_from_a_later_reading_which_is_kept_as_evidence(self):
        """The same limit may be read again as Sonnet's, named or not: nobody can show it is the first one's model."""
        for named in (None, "sonnet"):
            with self.subTest(named=named):
                self.setUp()
                [stop] = self.met(("", None), ("sonnet", named), ("sonnet", named))
                self.assertEqual(self.doubts(), [("sonnet", cqn.FIRST_UNKNOWN)], "kept once")
                for model in ("opus", "sonnet"):
                    self.works_on(model)
                    self.assertEqual((self.told(), self.closed), (([(stop, None)], []), []), model)
                self.assertEqual(self.doubts(), [("sonnet", cqn.FIRST_UNKNOWN)], "still there for whoever looks into it")

    def test_an_account_not_read_is_no_part_of_the_accounts_limit_and_is_kept_as_evidence(self):
        for first, switched in (("", False), ("opus", False), ("", True)):
            with self.subTest(first=first, switched=switched):
                self.setUp()
                self.met(("opus", first))
                self.model, self.on = "sonnet", A if switched else ""
                self.notice().hit("3pm", NOW + 7200, switched=switched)
                self.assertEqual((self.doubts(), len(self.sent)), ([("sonnet", cqn.NO_ACCOUNT)], 1))
                self.on = B
                for model in ("opus", "sonnet"):
                    self.works_on(model)
                self.assertEqual(self.told(), ([(self.stops[0], first or None)], []), "another account's work is no proof")
                self.assertEqual(self.doubts(), [("sonnet", cqn.NO_ACCOUNT)])

    def test_the_whole_accounts_limit_covers_its_own_account_and_no_stop_told_apart(self):
        sonnet, whole = self.met(("sonnet", "sonnet"), ("opus", ""), ("sonnet", None))
        self.assertEqual(self.doubts(), [], "the same account, read: covered")
        self.on = B
        other = self.met(("sonnet", None))[-1]
        self.on = A
        self.works_on("opus")
        self.assertEqual(self.told(), ([(other, None), (sonnet, "sonnet")], [whole]))

    def test_text_that_may_be_left_over_is_kept_as_such_until_a_turn_is_refused_or_that_model_works(self):
        [stop] = self.met(("opus", "opus"), ("sonnet", None))
        self.assertEqual(self.doubts(), [("sonnet", cqn.FROM_SCREEN)])
        self.works_on("opus")
        self.assertEqual((self.told(), self.doubts()), (([(stop, "opus")], []), [("sonnet", cqn.FROM_SCREEN)]), "kept open")
        self.setUp()
        [stop] = self.met(("opus", "opus"), ("sonnet", None))
        self.notice().hit("3pm", NOW + 7200, fresh=True)
        self.assertEqual(self.doubts(), [], "a turn was refused on Sonnet")
        self.works_on("sonnet")
        self.assertEqual(self.told(), ([(stop, "opus")], []))
        self.setUp()
        self.met(("opus", "opus"), ("sonnet", None))
        self.works_on("sonnet")
        self.assertEqual(self.doubts(), [], "Sonnet works: nothing of it is in doubt")

    def test_a_turn_refused_on_a_second_model_is_no_doubt_and_an_unread_model_is_one(self):
        self.met(("opus", "opus"))
        self.model = "sonnet"
        self.notice().hit("3pm", NOW + 7200, fresh=True)
        self.assertEqual((self.doubts(), self.notice().load()["unsure"]), ([], ["sonnet"]))
        self.model = ""
        self.notice().hit("3pm", NOW + 7200, fresh=True)
        self.assertEqual(self.doubts(), [("", cqn.NO_MODEL)])
        self.on, self.model = "", "sonnet"
        self.notice().hit("3pm", NOW + 7200, fresh=True)
        self.assertEqual(self.doubts(), [("", cqn.NO_MODEL), ("sonnet", cqn.NO_ACCOUNT)], "fresh says nothing of whose it is")

    def test_a_reading_that_is_covered_leaves_no_doubt(self):
        for limits in ([("opus", None), ("sonnet", "")],                              # the whole account's, read later
                       [("sonnet", "sonnet"), ("opus", "opus"), ("sonnet", None)]):   # Sonnet has a stop of its own
            with self.subTest(limits=limits):
                self.setUp()
                self.met(*limits)
                self.assertEqual(self.doubts(), [])

    def test_a_refused_turn_of_an_account_not_read_settles_no_doubt(self):
        self.met(("opus", "opus"), ("sonnet", None))
        self.on = ""
        self.notice().hit("3pm", NOW + 7200, fresh=True)
        self.assertEqual(self.doubts(), [("sonnet", cqn.FROM_SCREEN), ("sonnet", cqn.NO_ACCOUNT)])

    def test_what_is_in_doubt_is_logged_once_without_the_account_and_stays_out_of_the_heartbeat(self):
        said = []
        q = self.notice()
        q.log = lambda *a: said.append(" ".join(map(str, a)))
        q.hit("3pm", NOW + 7200, model="opus")
        self.on = ""
        for self.model in ("sonnet", "sonnet"):
            q.hit("3pm", NOW + 7200)
        self.assertEqual(said, [f"limit reading not proven to be stop {self.stops[0]}: {cqn.NO_ACCOUNT} (model sonnet)"])
        self.assertNotIn("doubts", json.dumps(self.record(account=A)))
        for n in range(cqn.DOUBTS_KEEP + 5):
            self.model = f"made-up-{n}"
            q.hit("3pm", NOW + 7200)
        self.assertEqual(len(self.doubts()), cqn.DOUBTS_KEEP)

    def test_the_whole_accounts_limit_is_over_on_any_model_also_when_met_again_without_a_name(self):
        self.notice().hit("3pm", NOW + 7200, model="")
        self.t, self.model = self.t + 120, "sonnet"
        self.notice().hit("3pm", NOW + 7200)
        self.works_on("opus")
        self.assertEqual(self.told(), ([], [self.stops[0]]))
        self.met(("opus", ""), ("sonnet", None))
        for self.model in ("opus", "sonnet"):
            self.notice().cleared(by_screen=True)
            self.t += cqn.CONFIRM_S + 1
        self.assertEqual(self.told()[0], [], "two readings on whatever models")

    def test_a_limit_met_on_a_model_that_cannot_be_read_stays_open_and_is_never_listed(self):
        self.model = None
        first = self.stopped(model=None)
        self.model = "opus"
        self.assertEqual((self.works(), self.works(False), self.beat()["stop_id"], self.over()), ([], [], first, None))

    def test_a_stop_of_an_account_not_read_stays_open_after_any_recovery_and_is_never_listed(self):
        for how in ({"model": ""}, {"model": "Fable"}, {"model": None}, {"why": cqn.SIGNED_OUT, "reset": None}, {"switched": True}):
            with self.subTest(how=how):
                self.setUp()
                self.on = "" if "switched" not in how else A
                first = self.stopped(**how)
                self.model = "fable"
                for self.on in (A, B, ""):
                    self.assertEqual((self.works(), self.works(False)), ([], []))
                    self.assertEqual((self.beat()["stop_id"], self.over()), (first, None))

    def test_an_unproven_stop_stays_named_through_another_recovery_a_restart_and_a_day(self):
        """A reader may take the open list for complete when `other_stops_cut` is absent: so it must be."""
        self.on = ""
        first = self.stopped(model="")
        self.on = B
        self.assertEqual((self.works(), self.open()), ([], [first]), "another account works")
        self.on = A
        second = self.stopped(model="")
        self.assertEqual(self.open(), [second, first], "a known account's limit is never taken for it")
        self.assertEqual((self.works(), self.over()), ([second], [second]), "the other account's recovery")
        for self.t in (self.t, self.t + cqn.RECOVERED_S + 1, self.t + 30 * 86400):
            self.works()                    # every reading is a notice made anew, as after a restart
            got = self.beat()
            self.assertEqual((got["stop_id"], got.get("other_stops"), got.get("other_stops_cut")), (first, None, None))
        third = self.stopped(model="")
        self.assertEqual((self.open(), self.closed), ([third, first], [second]))
        self.on = ""
        self.assertEqual(self.notice().hit("3pm", self.t + 60, model=""), "", "an unread account's limit is the one told")

    def test_an_old_record_without_the_fields_is_read_and_has_no_proof(self):
        q = self.notice()
        q.hit("3pm", NOW + 7200, model="Fable")
        old = {k: v for k, v in q.load().items() if k not in ("v", "on", "of", *cqn.STOP_MARKS)}
        q.save(old)
        self.assertEqual([k for k in cqn.STOP_MARKS if k in self.record()], [])
        q.hit("3pm", NOW + 7200, tasks=["task-2"])
        self.assertEqual(self.sent[-1], ("", ""), "nothing is made up for it")
        for self.on in (B, A, ""):
            self.assertEqual((self.works(), self.works(False), self.open(), self.over()), ([], [], [self.stops[0]], None))

    def test_a_stop_whose_card_got_no_answer_stays_open_until_its_own_account_works(self):
        for how in ({"model": ""}, {"model": None}, {"why": cqn.SIGNED_OUT}):
            for by_notice in (False, True):         # the monitor's own notice told it once the card did not go
                with self.subTest(how=how, by_notice=by_notice):
                    self.setUp()
                    with patch.object(cqn.QuotaNotice, "_send", return_value=False):
                        self.assertEqual(self.notice().hit(**how), "quota-not-posted")
                    if by_notice:
                        self.notice().yield_to_notice()
                    first = self.open()[0]
                    self.on = B
                    self.assertEqual((self.works(), self.works(False), self.open(), self.over()), ([], [], [first], None))
                    second = self.stopped(model="")
                    self.assertEqual(self.open(), [second, first], "another account's limit is its own stop")
                    self.assertEqual(self.works(), [second])
                    self.on = A
                    self.assertEqual((self.works(), self.open(), self.over()), ([second, first], [None], [first, second]))

    def test_another_accounts_limit_right_after_a_card_without_an_answer_is_its_own_stop(self):
        with patch.object(cqn.QuotaNotice, "_send", return_value=False):
            self.notice().hit("3pm", self.t + 7200, model="")
        first, self.on, self.t = self.open()[0], B, self.t + cqn.RETRY_S
        second = self.stopped(model="")
        self.assertNotEqual(second, first)
        self.assertEqual((self.open(), self.works(), self.open()), ([second, first], [second], [first]))

    def test_a_card_that_got_no_answer_is_sent_again_under_its_own_stop_when_its_account_stops_again(self):
        with patch.object(cqn.QuotaNotice, "_send", return_value=False):
            self.notice().hit("3pm", self.t + 7200, model="")
        first, self.on = self.open()[0], B
        self.works()
        self.on, self.t = A, self.t + cqn.RETRY_S
        self.assertEqual((self.stopped(model=""), self.open()), (first, [first]))

    def older(self, **how):
        """A stop as an earlier engine left it: its account and what the limit said, not the model it was met on."""
        first = self.stopped(**how)
        q = self.notice()
        q.save({k: v for k, v in q.load().items() if k not in ("v", "ran")})
        return first

    def test_a_stop_made_by_older_code_closes_on_the_account_and_scope_it_names(self):
        for how, works in (({"model": ""}, ("sonnet",)), ({"model": "Opus"}, ("opus",)), ({"why": cqn.SIGNED_OUT, "reset": None}, ("sonnet",)),
                           ({"model": None}, ())):
            for by_screen in (True, False):
                with self.subTest(how=how, by_screen=by_screen):
                    self.setUp()
                    first = self.older(**how)
                    for self.on, self.model in ((B, "opus"), *([(A, "sonnet")] if "sonnet" not in works else []),
                                                *([(A, "opus")] if not works else [])):
                        self.assertEqual((self.works(by_screen), self.open(), self.over()), ([], [first], None))
                    for self.model in works:
                        self.on = A
                        self.assertEqual((self.works(by_screen), self.open(), self.over()), ([first], [None], [first]))

    def owe(self, *rows):
        """Closing edits an earlier engine noted and could not send."""
        self.notice()._keep_owed([{"tries": 1, "next": self.t + 60, **r} for r in rows])

    def test_a_close_an_earlier_engine_noted_without_proof_is_held_and_its_stop_is_open_again(self):
        for signed_out in (False, True):
            with self.subTest(signed_out=signed_out):
                self.setUp()
                stop = "stop_00112233445566aa"
                self.owe({"stop": stop, "event": "$old", "signed_out": signed_out, "item": {"id": "hitl_1"}},
                         {"event": "$older", "signed_out": signed_out, "sent": self.t - 60})     # of the card ledger alone
                self.t += 600
                self.notice().settle_owed()
                self.notice().settle_owed(now=True)
                for self.on in (B, A, ""):
                    self.assertEqual((self.works(), self.works(False)), ([], []))
                    got = self.beat()
                    self.assertEqual((got["stop_id"], got["original_event_id"], got.get("recovered_stops")), (stop, "$old", None))
                self.assertEqual([r["why"] for r in self.notice().load()["others"]], [cqn.SIGNED_OUT if signed_out else "quota"])
                self.on = A
                self.assertEqual(self.notice().hit("3pm", self.t + 60, model=""), "quota-card", "a known account's stop is its own")
                self.assertEqual(self.open(), [self.stops[-1], stop])
                self.assertEqual(self.works(), [self.stops[-1]])
                self.assertEqual([r["event"] for r in self.notice()._owed()], ["$older"], "kept, never sent")

    def test_a_close_an_earlier_engine_noted_on_proof_is_asked_until_done(self):
        stop = "stop_00112233445566aa"
        self.owe({"stop": stop, "event": "$old", "signed_out": False})
        self.notice()._note_recovered(stop)
        with patch.object(self.send, "settle", return_value=None):
            self.t += 600
            self.notice().cleared()
        self.t += cqn.RECOVERED_S + 1           # no longer listed: that it was proven is kept with it
        self.notice().settle_owed()
        self.assertEqual((self.closed, self.open(), self.notice()._owed()), ([stop], [None], []))

    def test_an_unproven_close_waits_while_its_proof_or_the_record_cannot_be_used(self):
        stop = "stop_00112233445566aa"
        self.owe({"stop": stop, "event": "$old", "signed_out": False})
        self.t += 600
        with patch.object(cqn, "recovered_stops", side_effect=OSError):
            self.notice().cleared()
        with patch.object(cqn.QuotaNotice, "save", return_value=False):
            self.notice().cleared()
        self.assertEqual((self.closed, [r["stop"] for r in self.notice()._owed()]), ([], [stop]))
        self.notice().cleared()
        with patch.object(cqn.QuotaNotice, "_keep_owed", return_value=False):
            self.notice().cleared()
        self.owe({"stop": stop, "event": "$old", "signed_out": False})     # the note outlived the record's write
        self.notice().cleared()
        self.assertEqual((self.closed, self.open(), self.notice()._owed()), ([], [stop], []), "open once")

    def test_held_closes_never_push_out_a_proven_one(self):
        first = self.stopped(model="")
        with patch.object(self.send, "settle", return_value=None):
            self.works()
        q = self.notice()
        q._keep_owed([*q._owed(), *({"event": f"$old{n}", "signed_out": False} for n in range(cqn.OWED_KEEP))])
        self.t += 3600
        self.notice().settle_owed()
        self.assertEqual(self.closed, [first])

    def test_another_account_or_model_working_lists_nothing(self):
        self.stopped(model="Fable")
        self.works()
        self.on = B
        self.works()
        self.assertIsNone(self.over())

    def test_a_stop_kept_open_beside_others_is_listed_when_its_own_account_works(self):
        first = self.stopped(model="")
        self.on = B
        second = self.stopped(model="")
        self.on = A
        self.works()
        self.assertEqual((self.beat()["stop_id"], self.over()), (second, [first]))

    def test_the_same_account_stopped_again_is_a_new_stop_and_the_old_one_stays_listed(self):
        first = self.stopped(model="")
        self.works()
        second = self.stopped(model="")
        self.assertNotEqual(first, second)
        self.assertEqual((self.beat()["stop_id"], self.over()), (second, [first]))

    def test_an_open_stop_the_heartbeat_cannot_name_is_not_listed_either(self):
        for on in "abcdef":
            self.on = on * 16
            self.stopped(model="")
        self.assertTrue(self.notice()._note_recovered(self.stops[0]))
        self.assertEqual((self.over(), self.beat()["other_stops_cut"]), (None, 1))

    def test_the_newest_stay_when_there_are_too_many(self):
        for _ in range(cqn.RECOVERED_KEEP + 2):
            self.stopped(model="")
            self.notice().cleared()
            self.t += 60
        self.assertEqual((cqn.RECOVERED_KEEP, crs.MAX_RECOVERED_STOPS), (20, 20))
        self.assertEqual(self.over(), self.stops[:-21:-1])

    def test_a_recovery_that_cannot_be_kept_leaves_the_stop_open_until_it_can(self):
        first = self.stopped(model="")
        import local_record
        real = local_record.write_whole

        def full(path, value):
            if path.name == cqn.RECOVERED_FILE[-1]:
                raise OSError("full")
            return real(path, value)
        with patch.object(local_record, "write_whole", side_effect=full):
            self.assertEqual(self.works(), [])
        self.assertEqual((self.beat()["stop_id"], self.over()), (first, None))
        self.assertEqual((self.works(), self.over()), ([first], [first]))

    def test_a_list_or_a_notice_that_cannot_be_read_claims_nothing_new(self):
        first = self.stopped(model="")
        self.notice().cleared()
        second = self.stopped(model="")
        self.beat()
        self.ws.joinpath(*cqn.FILE).write_text("{")
        self.assertEqual((self.beat()["stop_id"], self.over()), (second, [first]), "as last reported")
        self.ws.joinpath(*cqn.FILE).unlink()
        self.assertEqual(self.over(), [first])
        for bad in ("{", "[]", "{}", '{"recovered": 3}', '{"recovered": [["stop_0123456789abcdef"], 4, [5, 6], ["x", "y"]]}'):
            self.ws.joinpath(*cqn.RECOVERED_FILE).write_text(bad)
            self.assertIsNone(self.over(), bad)
        with patch.object(cqn, "recovered_stops", side_effect=PermissionError):
            self.assertIsNone(self.over())


class WhoSaysIt(Base):
    """What each caller of the notice tells it of the account and the model."""

    def test_the_monitor_names_the_model_a_limit_names_and_no_other(self):
        for said, of in (("You've reached your Fable limit. Run /model", "fable"),
                         ("You've hit your weekly limit · resets 3pm", ""), ("You've hit your usage limit", None)):
            with self.subTest(said=said):
                q = self.notice()
                q.save({})
                self.assertEqual(M.quota_step(q, True, said, self.t), "quota-card")
                self.assertEqual(q.load().get("of"), of)

    def test_the_held_loop_names_the_account_and_the_holds_model(self):
        import core_held_inbox
        hold = {"kind": "usage-limit", "reset_at": NOW + 7200, "model": "fable"}
        for every, of in ((False, "fable"), (True, ""), (None, None)):
            with self.subTest(every=every):
                loop = core_held_inbox.HeldInbox(self.ws, REPO, now=lambda: self.t, launch=lambda ws: 0, log=lambda *a: None)
                loop.quota.send, loop.quota.now = self.send, lambda: self.t
                loop.quota.save({})
                with patch.object(core_held_inbox.HeldInbox, "binding", return_value=dict(hold, all_models=every)), \
                        patch.object(M.core_limit_hold, "handle_owner_actions"), \
                        patch.object(M.core_limit_hold, "account_fingerprint", return_value=A):
                    self.assertEqual(loop.step(), "held")
                self.assertEqual((loop.quota.load().get("of"), loop.quota.load().get("on")), (of, A))


class TheRecord(Base):
    def test_a_value_of_another_shape_is_dropped_and_nothing_of_a_stop_stands_without_its_id(self):
        good = {"v": 1, "state": "idle", "stop_id": "stop_0123456789abcdef", "stop_account": "sacc_7d20c4e91b5f",
                "stop_model": "fable", "account_now": "sacc_e1839a60d4c7"}
        self.assertEqual(crs.coerce(good), good)
        for key, bad in (("stop_account", "acct_3f9a2b"), ("stop_account", "someone@example.com"),
                         ("stop_model", "default"), ("account_now", "sacc_7D20C4E91B5F")):
            self.assertNotIn(key, crs.coerce({**good, key: bad}), bad)
        self.assertEqual(crs.coerce({k: v for k, v in good.items() if k != "stop_id"}),
                         {"v": 1, "state": "idle", "account_now": "sacc_e1839a60d4c7"})

    def test_the_recovered_stops_keep_their_shape_and_stand_alone(self):
        one, two = "stop_0123456789abcdef", "stop_fedcba9876543210"
        rec = {"v": 1, "state": "idle", "recovered_stops": [one, two]}
        self.assertEqual(crs.coerce(rec), rec)
        self.assertEqual(crs.coerce({**rec, "recovered_stops": [one, one, "x", 3, two + "0"]})["recovered_stops"], [one])
        self.assertEqual(crs.coerce({**rec, "stop_id": one})["recovered_stops"], [two])
        self.assertNotIn("recovered_stops", crs.coerce({**rec, "stop_id": one, "other_stops": [{"stop_id": two}]}))
        for bad in ([], "x", None, {"a": 1}):
            self.assertNotIn("recovered_stops", crs.coerce({**rec, "recovered_stops": bad}), bad)

    def test_the_fullest_record_still_fits_what_a_reader_takes(self):
        ids = [f"stop_{i:016x}" for i in range(40)]
        row = {"stop_account": "sacc_7d20c4e91b5f", "stop_model": "sonnet"}
        rec = {"v": 1, "incident": "inc_fda5776a", "stop_id": ids[0], **row, "original_event_id": "$" + "a" * 254,
               "other_stops": [{"stop_id": i, **row} for i in ids[1:9]], "recovered_stops": ids[9:], "account_now": "sacc_7d20c4e91b5f",
               "state": "paused_limit", "since": 2 ** 53, "reset_at": 2 ** 53, "runtime": "claude", "model": "default",
               "account": "acct_0a1b2c", "waiting_tasks": 2 ** 53, "restarts_10m": 2 ** 53, "actions": ["refresh_options"] * 8,
               "switch_models": ["o4b876be2aaa6"] * 6, "model_labels": ["x" * 80] * 8, "switch_runtimes": ["codex"], "menu": ["y" * 80] * 8}
        crs.publish(self.ws, rec, self.t)
        got = crs.read(self.ws, max_age_s=None)
        self.assertEqual((len(got["recovered_stops"]), len(got["other_stops"])), (20, 4))

    def test_the_other_stops_keep_their_shape_and_their_bound(self):
        one = {"stop_id": "stop_0123456789abcdef", "stop_account": "sacc_7d20c4e91b5f", "stop_model": "fable"}
        rec = {"v": 1, "state": "idle", "stop_id": "stop_fedcba9876543210"}
        self.assertEqual(crs.coerce({**rec, "other_stops": [dict(one, more="x"), {"stop_id": "bad"}, "x"]})["other_stops"], [one])
        self.assertEqual(crs.coerce({**rec, "other_stops": [dict(one, stop_account="acct_3f9a2b")]})["other_stops"],
                         [{"stop_id": one["stop_id"], "stop_model": "fable"}])
        full = crs.coerce({**rec, "other_stops": [one] * 9})
        self.assertEqual((len(full["other_stops"]), full["other_stops_cut"]), (crs.MAX_OTHER_STOPS, 9 - crs.MAX_OTHER_STOPS))
        self.assertEqual(crs.coerce(full), full)
        self.assertEqual(crs.coerce({**rec, "other_stops": [one, {"stop_id": "bad"}], "other_stops_cut": 2})["other_stops_cut"], 3)
        for bad in (0, -1, True, "2", "", None):
            self.assertNotIn("other_stops_cut", crs.coerce({**rec, "other_stops": [one], "other_stops_cut": bad}), bad)
        for bad in ([], "x", None, [{}]):
            self.assertNotIn("other_stops", crs.coerce({**rec, "other_stops": bad}), bad)
        self.assertNotIn("other_stops", crs.coerce({"v": 1, "state": "idle", "other_stops": [one]}))

    def test_a_notice_that_cannot_be_read_keeps_what_was_last_said_of_the_stop(self):
        self.notice().hit("3pm", NOW + 7200, model="Fable")
        rec = self.record()
        crs.publish(self.ws, rec, self.t)
        (self.ws / "state" / "core-quota-card.json").write_text("{")
        self.assertEqual({k: self.record().get(k) for k in crs.STOP_FIELDS}, {k: rec.get(k) for k in crs.STOP_FIELDS})


if __name__ == "__main__":
    unittest.main()
