#!/usr/bin/env python3
"""While it is not known which account a session is on, the quota state carries the current reading of
the account its folder is signed in to, marked as the account's: from that account's own record entry,
read after the folder's sign-in changed to it, fresh, with no limit state, name or digest. Nothing
that holds, resumes or switches work reads it, and the block is still not served.

Run: python3 tests/quota-account-reading.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import importlib.util
import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("served_base", HERE / "quota-state-unconfirmed.test.py")
base = importlib.util.module_from_spec(spec)
sys.modules["served_base"] = base
spec.loader.exec_module(base)
ca, clh, qr, qs, rgb = base.ca, base.clh, base.qr, base.qs, base.rgb
SECOND_DIGEST = ca.account_digest(base.SECOND)


class Reading(base.Served):
    def record(self):
        return json.loads((self.ws / "state" / "quota-state.json").read_text())

    def edit_second(self, **fields):
        data = self.record()
        data["accounts"][SECOND_DIGEST].update(fields)
        (self.ws / "state" / "quota-state.json").write_text(json.dumps(data))

    def reading(self, at=None):
        got = qs.unknown(self.ws, now=self.clock + 1 if at is None else at)
        return None if got is None else got.get("account_reading")

    def test_a_genuine_fresh_read_is_shown_as_the_accounts_own(self):
        self.between()
        got = qs.unknown(self.ws, now=self.clock + 1)
        self.assertEqual({k: got[k] for k in ("v", "state", "reason")}, base.STATE)
        reading = got["account_reading"]
        self.assertEqual(reading["scope"], "account")
        self.assertEqual(reading["seven_day"], {"used_pct": 43.0, "resets_at": base.RESETS["second"][1]})
        self.assertEqual(reading["five_hour"], {"used_pct": 5.0, "resets_at": base.RESETS["second"][0]})
        self.assertIsInstance(reading["checked_at"], int)
        self.assertEqual(set(got), {"v", "state", "reason", "account_reading"}, "no basis unless asked")
        with_basis = qs.unknown(self.ws, now=self.clock + 1, with_basis=True)
        self.assertEqual(with_basis.pop("_basis")[0], SECOND_DIGEST)
        self.assertEqual(with_basis, got)
        self.assertEqual(set(reading), {"scope", "checked_at", "five_hour", "seven_day"})

    def test_it_carries_no_limit_state_no_name_and_no_digest(self):
        self.between()
        sent = json.dumps(qs.unknown(self.ws, now=self.clock + 1))
        for held in ("limit_state", "resumes_at", "weekly_scoped", base.EMAIL, "Org", SECOND_DIGEST[:6],
                     ca.account_digest(base.FIRST)[:6], "99", "72"):
            self.assertNotIn(held, sent)

    def test_the_block_is_still_not_served_and_the_session_is_still_unconfirmed(self):
        self.between()
        self.assertIsNone(qs.read(self.ws, now=self.clock, scoped=True))
        self.assertTrue(clh.between_accounts(self.ws))
        self.assertIsNotNone(self.reading())
        self.assertTrue(clh.between_accounts(self.ws), "showing it confirms nothing")

    def test_equal_percentages_on_both_accounts_show_the_folders_accounts_own_numbers(self):
        with mock.patch.dict(base.USED, {"first": (5, 43)}):
            self.between()
            got = self.reading()
            self.assertEqual(got["seven_day"], {"used_pct": 43.0, "resets_at": base.RESETS["second"][1]})
            self.assertNotEqual(got["seven_day"]["resets_at"], base.RESETS["first"][1])

    def test_equal_reset_times_show_the_folders_accounts_own_percentages(self):
        with mock.patch.dict(base.RESETS, {"first": base.RESETS["second"]}):
            self.between()
            got = self.reading()
            self.assertEqual((got["five_hour"]["used_pct"], got["seven_day"]["used_pct"]), (5.0, 43.0))

    def test_the_other_accounts_late_result_is_never_shown(self):
        self.between()
        self.clock += 30
        self.assertFalse(self.line("first"), "its own late reading is withheld while unconfirmed")
        got = self.reading()
        self.assertEqual(got["seven_day"]["used_pct"], 43.0)
        self.assertNotEqual(got["seven_day"]["used_pct"], base.USED["first"][1])

    def test_a_top_level_record_of_the_other_account_is_not_the_folders_reading(self):
        self.between()
        data = self.record()
        data.update(account=__import__("quota_availability").account_label(ca.account_digest(base.FIRST)), utilization_7d=0.99,
                    last_checked=time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(self.clock + 5)))
        (self.ws / "state" / "quota-state.json").write_text(json.dumps(data))
        self.assertEqual(self.reading()["seven_day"]["used_pct"], 43.0)

    def test_a_folder_the_record_does_not_yet_show_changed_gives_no_reading(self):
        self.between()
        self.sign_in(self.folder, base.FIRST)
        self.assertNotIn("account_reading", qs.unknown(self.ws, now=self.clock + 1) or {})

    def test_a_read_dated_ahead_of_now_is_not_shown(self):
        self.between()
        self.assertIsNotNone(self.reading(self.clock + 1))
        self.assertIsNone(self.reading(self.clock - 30), "its own date is after now: not shown")

    def test_a_stale_read_is_not_shown(self):
        self.between()
        self.assertIsNotNone(self.reading(self.clock + 1))
        self.assertIsNone(self.reading(self.clock + qs.ACCOUNT_READING_MAX_AGE_S + 60))

    def test_the_other_accounts_entry_is_never_used_however_fresh(self):
        self.between()
        data = self.record()
        first = ca.account_digest(base.FIRST)
        data["accounts"][first] = {**data["accounts"].get(first, data["accounts"][SECOND_DIGEST]),
                                   "last_checked": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(self.clock + 5)),
                                   "utilization_7d": 0.99}
        (self.ws / "state" / "quota-state.json").write_text(json.dumps(data))
        self.assertEqual(self.reading()["seven_day"]["used_pct"], 43.0)

    def test_a_window_that_has_reset_is_left_out_and_none_left_is_no_reading(self):
        self.between()
        got = qs.account_reading(self.ws, now=self.clock + 1)
        self.assertIn("five_hour", got)
        data = self.record()
        entry = data["accounts"][SECOND_DIGEST]
        entry["headers"] = {k: v for k, v in entry.get("headers", {}).items() if "7d" not in k and "5h" not in k}
        for key in [k for k in entry if k.startswith(("utilization_", "resets_at_"))]:
            entry.pop(key)
        (self.ws / "state" / "quota-state.json").write_text(json.dumps(data))
        self.assertIsNone(qs.account_reading(self.ws, now=self.clock + 1))

    def test_after_a_switch_back_and_forth_it_is_the_present_accounts_own_entry(self):
        self.between()
        self.assertIsNotNone(self.reading())
        self.clock += 60
        self.sign_in(self.folder, base.FIRST)
        self.line("first")
        got = qs.unknown(self.ws, now=self.clock + 1) or {}
        self.assertNotEqual((got.get("account_reading") or {}).get("seven_day", {}).get("used_pct"), 43.0,
                            "back on the first account: never the second's numbers")
        self.clock += 60
        self.sign_in(self.folder, base.SECOND)
        self.line("first")
        got = qs.unknown(self.ws, now=self.clock + 1)
        self.assertEqual(got["account_reading"]["seven_day"]["used_pct"], 43.0, "the account's own entry, still current")

    def test_the_folder_change_is_only_given_while_unconfirmed_and_whole(self):
        self.assertIsNone(clh.folder_change(self.ws), "nothing changed")
        self.between()
        change = clh.folder_change(self.ws)
        self.assertEqual((change["account"], isinstance(change["gen"], int)), (SECOND_DIGEST, True))
        with mock.patch.object(clh, "_switch_seen", return_value={"account": SECOND_DIGEST}):
            self.assertIsNone(clh.folder_change(self.ws), "an entry that is not whole is no change")
        with mock.patch.object(clh, "_signin_use", side_effect=clh.Unread("x")):
            self.assertIsNone(clh.folder_change(self.ws))
        with mock.patch.object(clh, "_signin_use", return_value=("a", None, clh.PENDING)):
            self.assertIsNone(clh.folder_change(self.ws), "no account read from the folder")

    def test_the_account_a_folder_changed_to_with_no_entry_shows_nothing(self):
        self.sign_in(self.folder, {**base.SECOND, "organizationUuid": "cccccccc-0000-0000-0000-000000000003"})
        self.line("first")
        got = qs.unknown(self.ws, now=self.clock + 1)
        self.assertTrue(got is None or "account_reading" not in got)

    def test_the_account_switching_between_the_reading_and_the_sending_drops_it(self):
        self.between()
        basis = qs.unknown(self.ws, now=self.clock + 1, with_basis=True)["_basis"]
        self.assertTrue(qs.reading_basis_current(self.ws, basis, self.clock + 1))
        self.clock += 60
        self.sign_in(self.folder, {**base.SECOND, "organizationUuid": "cccccccc-0000-0000-0000-000000000003"})
        self.line("first")
        self.assertFalse(qs.reading_basis_current(self.ws, basis, self.clock + 1), "another account now")
        self.assertFalse(qs.reading_basis_current(self.ws, None, self.clock + 1))
        self.assertFalse(qs.reading_basis_current(self.ws, "x", self.clock + 1))

    def test_showing_a_reading_writes_nothing_and_takes_no_filing_decision(self):
        self.between()
        before = {p: p.read_bytes() for p in (self.ws / "state").rglob("*") if p.is_file()}
        with mock.patch.object(clh, "filing_decision", side_effect=AssertionError("a display decides no filing")):
            self.assertIsNotNone(qs.unknown(self.ws, now=self.clock + 1, with_basis=True))
            self.assertTrue(qs.reading_basis_current(self.ws, qs.unknown(self.ws, now=self.clock + 1, with_basis=True)["_basis"], self.clock + 1))
        after = {p: p.read_bytes() for p in (self.ws / "state").rglob("*") if p.is_file()}
        self.assertEqual(before, after)

    def test_the_basis_binds_what_the_filing_decision_binds_of_the_change(self):
        self.between()
        basis = qs.unknown(self.ws, now=self.clock + 1, with_basis=True)["_basis"]
        self.assertEqual(len(basis), 6)
        for name, val in (("_epoch", "other-epoch"), ("_lineage", "other-lineage")):
            with self.subTest(name), mock.patch.object(clh, name, return_value=val):
                self.assertFalse(qs.reading_basis_current(self.ws, basis, self.clock + 1))
        with mock.patch.object(clh, "_history_seen", return_value={"id": "another-history"}):
            self.assertFalse(qs.reading_basis_current(self.ws, basis, self.clock + 1))
        self.assertTrue(qs.reading_basis_current(self.ws, basis, self.clock + 1))

    def test_the_same_account_after_another_change_is_another_generation(self):
        self.between()
        basis = qs.unknown(self.ws, now=self.clock + 1, with_basis=True)["_basis"]
        self.clock += 60
        self.sign_in(self.folder, base.FIRST)
        self.line("first")
        self.clock += 60
        self.sign_in(self.folder, base.SECOND)
        self.line("first")
        self.assertEqual(qs.unknown(self.ws, now=self.clock + 1, with_basis=True)["_basis"][0], SECOND_DIGEST)
        self.assertFalse(qs.reading_basis_current(self.ws, basis, self.clock + 1), "its generation is not the one it was read for")

    def test_a_change_during_the_reading_gives_none(self):
        self.between()
        real = qs._folder_basis
        calls = []

        def moved(ws):
            calls.append(1)
            got = real(ws)
            return got if len(calls) == 1 else (got[0], got[1] + 1, got[2])
        with mock.patch.object(qs, "_folder_basis", moved):
            self.assertIsNone(qs.account_reading(self.ws, now=self.clock + 1))

    def test_the_account_number_is_shown_only_in_the_states_where_the_sessions_own_is_not_known(self):
        self.between()
        for state, shown in ((clh.PENDING, True), (clh.LIKELY, True), (clh.HELD, False), (None, False)):
            with self.subTest(state=state), mock.patch.object(clh, "_signin_use", return_value=("x", SECOND_DIGEST, state)):
                self.assertEqual(qs.account_reading(self.ws, now=self.clock + 1) is not None, shown)

    def test_a_state_that_is_not_known_until_the_sessions_own_proof_never_shows_the_other_accounts_number(self):
        self.between()
        first = ca.account_digest(base.FIRST)
        for now_on, want in ((SECOND_DIGEST, 43.0), (first, None)):
            with self.subTest(folder_account=now_on[:4]), mock.patch.object(clh, "_signin_use", return_value=("x", now_on, clh.PENDING)):
                got = qs.account_reading(self.ws, now=self.clock + 1)
                self.assertEqual(None if got is None else got["seven_day"]["used_pct"], want)

    def captured(self):
        """A heartbeat payload captured now: the state with its reading and the basis the reading was taken for."""
        got = qs.unknown(self.ws, now=self.clock + 1, with_basis=True)
        basis = got.pop("_basis")
        return {"capabilities": [], "health": {"quota_state": got}}, basis

    def sent(self, payload, basis, now):
        """What the bridge would send at `now`: the adapter rebuilds the reading from the verified basis."""
        with mock.patch.object(rgb, "_broker_accepts", frozenset([rgb.QUOTA_ACCOUNT_READING_ACCEPT])), \
                mock.patch.object(rgb, "_quota_reading_basis", basis), \
                mock.patch.object(rgb, "_QUOTA_READING_CHECK", lambda b: qs.reading_for_basis(self.ws, b, now)):
            return rgb._without_stale_reading(payload)["health"]["quota_state"]

    def stamp(self, at):
        return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(at))

    def test_a_captured_reading_past_its_max_age_is_replaced_by_the_newer_record_not_sent(self):
        self.between()
        payload, basis = self.captured()
        captured_at = payload["health"]["quota_state"]["account_reading"]["checked_at"]
        later = self.clock + qs.ACCOUNT_READING_MAX_AGE_S + 300
        self.edit_second(last_checked=self.stamp(later - 5), utilization_7d=0.5)
        got = self.sent(payload, basis, later)["account_reading"]
        self.assertGreater(got["checked_at"], captured_at)
        self.assertEqual(got["checked_at"], later - 5)
        self.assertEqual(got["seven_day"]["used_pct"], 50.0, "the new record's number, not the captured 43")
        self.assertLessEqual(later - got["checked_at"], qs.ACCOUNT_READING_MAX_AGE_S)

    def test_the_gateway_adapters_hook_returns_the_rebuilt_reading_and_none_for_a_bad_basis(self):
        spec = importlib.util.spec_from_file_location("gw_adapter_for_reading", HERE.parent / "src" / "remote-gateway-bridge.py")
        adapter = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(adapter)
        self.between()
        payload, basis = self.captured()
        with mock.patch.object(adapter, "WS", self.ws), mock.patch.object(qs.time, "time", lambda: self.clock + 1):
            got = adapter._SUTANDO_QUOTA_READING_CHECK(basis)
            self.assertEqual(got["seven_day"]["used_pct"], 43.0)
            self.assertIsNone(adapter._SUTANDO_QUOTA_READING_CHECK(("other",) + tuple(basis[1:])))
            self.assertIsNone(adapter._SUTANDO_QUOTA_READING_CHECK(None))

    def test_a_basis_that_is_not_a_basis_gives_no_reading(self):
        self.between()
        for bad in (None, 5, "x", (), object()):
            self.assertIsNone(qs.reading_for_basis(self.ws, bad, self.clock + 1))

    def test_a_captured_reading_past_its_max_age_with_no_newer_record_is_dropped(self):
        self.between()
        payload, basis = self.captured()
        state = self.sent(payload, basis, self.clock + qs.ACCOUNT_READING_MAX_AGE_S + 300)
        self.assertEqual(state, base.STATE)

    def test_a_window_that_reset_since_the_capture_is_not_sent(self):
        self.between()
        payload, basis = self.captured()
        self.assertIn("five_hour", payload["health"]["quota_state"]["account_reading"])
        after_reset = base.RESETS["second"][0] + 10
        self.edit_second(last_checked=self.stamp(after_reset - 5))
        got = self.sent(payload, basis, after_reset)["account_reading"]
        self.assertNotIn("five_hour", got)
        self.assertEqual(got["seven_day"]["resets_at"], base.RESETS["second"][1])

    def test_when_every_captured_window_has_reset_the_field_is_left_out(self):
        self.between()
        payload, basis = self.captured()
        after_all = base.RESETS["second"][1] + 10
        self.edit_second(last_checked=self.stamp(after_all - 5))
        self.assertEqual(self.sent(payload, basis, after_all), base.STATE)

    def test_a_basis_that_changed_since_the_capture_leaves_the_field_out_even_with_a_fresh_record(self):
        self.between()
        payload, basis = self.captured()
        self.clock += 60
        self.sign_in(self.folder, base.FIRST)
        self.line("first")
        self.clock += 60
        self.sign_in(self.folder, base.SECOND)
        self.line("first")
        self.edit_second(last_checked=self.stamp(self.clock))
        self.assertEqual(self.sent(payload, basis, self.clock + 1), base.STATE)

    def test_the_sent_reading_is_the_rebuilt_one_whatever_the_captured_one_said(self):
        self.between()
        payload, basis = self.captured()
        payload["health"]["quota_state"]["account_reading"] = {**self.__class__.BRIDGE_CAPTURED}
        got = self.sent(payload, basis, self.clock + 1)["account_reading"]
        self.assertEqual(got["seven_day"]["used_pct"], 43.0)
        self.assertNotEqual(got["checked_at"], self.__class__.BRIDGE_CAPTURED["checked_at"])

    BRIDGE_CAPTURED = {"scope": "account", "checked_at": 1, "seven_day": {"used_pct": 99.0, "resets_at": 2}}

    def test_a_worker_on_the_cores_folder_gets_the_cores_reading_and_a_codex_one_none(self):
        self.between()
        self.worker(self.folder)
        self.assertEqual(qs.unknown(self.ws, worker="w1", now=self.clock + 1)["account_reading"]["seven_day"]["used_pct"], 43.0)
        self.worker(self.folder, runtime="codex")
        self.assertIsNone(qs.unknown(self.ws, worker="w1", now=self.clock + 1))

    def test_an_unreadable_record_shows_no_reading(self):
        self.between()
        (self.ws / "state" / "quota-state.json").write_text("{")
        self.assertIsNone(self.reading())
        with mock.patch.object(clh, "folder_change", side_effect=OSError):
            self.assertIsNone(qs.account_reading(self.ws, now=self.clock))

    def test_no_reader_in_the_repo_uses_it_to_hold_resume_or_switch(self):
        repo = HERE.parent
        users = []
        for root in ("src", "skills", "packages"):
            for path in (repo / root).rglob("*.py"):
                if "test" in path.name or "__pycache__" in path.parts:
                    continue
                if "account_reading" in path.read_text(errors="replace"):
                    users.append(str(path.relative_to(repo)))
        self.assertEqual(sorted(users), ["packages/ag2-sparrow/ag2_sparrow/remote_gateway_bridge.py", "src/quota_status.py"])


class Contract(unittest.TestCase):
    def test_the_example_is_what_the_bridge_sends_and_a_reading_there_is_what_the_reader_makes(self):
        example = json.loads((HERE.parent / "contracts" / "quota_state.v1" / "heartbeat-unconfirmed-with-reading.json").read_text())
        state = example["health"]["quota_state"]
        with mock.patch.object(rgb, "_QUOTA_STATE_READER", lambda: state), mock.patch.object(rgb, "_quota_reading_refused_until", 0.0), \
                mock.patch.object(rgb, "_quota_state_refused_until", 0.0), \
                mock.patch.object(rgb, "_broker_accepts", frozenset([rgb.QUOTA_ACCOUNT_READING_ACCEPT])):
            self.assertEqual(rgb._quota_state(), state)
        self.assertEqual(set(state["account_reading"]), {"scope", "checked_at", "five_hour", "seven_day"})


class Bridge(unittest.TestCase):
    READING = {"scope": "account", "checked_at": 1_795_176_000,
               "seven_day": {"used_pct": 43.0, "resets_at": 1_795_400_000}}

    def served(self, got, accepts=("quota_state.account_reading",)):
        with mock.patch.object(rgb, "_QUOTA_STATE_READER", lambda: got), \
                mock.patch.object(rgb, "_quota_state_refused_until", 0.0), \
                mock.patch.object(rgb, "_quota_reading_refused_until", 0.0), \
                mock.patch.object(rgb, "_broker_accepts", frozenset(accepts)):
            return rgb._quota_state()

    def test_listed_by_the_last_answer_the_reading_is_sent(self):
        self.assertIn("account_reading", self.served({**base.STATE, "account_reading": self.READING}))

    def test_not_listed_the_object_is_exactly_the_three_keys(self):
        for accepts in ((), ("something.else",), ("quota_state",)):
            with self.subTest(accepts=accepts):
                got = self.served({**base.STATE, "account_reading": self.READING}, accepts)
                self.assertEqual(got, base.STATE)
                self.assertEqual(set(got), {"v", "state", "reason"})

    def test_an_answer_without_accepts_means_do_not_send_even_after_one_that_listed_it(self):
        reader = lambda: {**base.STATE, "account_reading": self.READING}  # noqa: E731
        with mock.patch.object(rgb, "_QUOTA_STATE_READER", reader), mock.patch.object(rgb, "_quota_reading_refused_until", 0.0), \
                mock.patch.object(rgb, "_quota_state_refused_until", 0.0), mock.patch.object(rgb, "_broker_accepts", frozenset()):
            self.assertEqual(rgb._quota_state(), base.STATE, "nothing heard yet: a restart")
            rgb._note_broker_accepts({"ok": True, "accepts": ["x", rgb.QUOTA_ACCOUNT_READING_ACCEPT, 5]})
            self.assertIn("account_reading", rgb._quota_state())
            rgb._note_broker_accepts({"ok": True, "accepts": ["x"]})
            self.assertEqual(rgb._quota_state(), base.STATE, "listed before, not in the last answer")
            rgb._note_broker_accepts({"ok": True, "accepts": [rgb.QUOTA_ACCOUNT_READING_ACCEPT]})
            rgb._note_broker_accepts({"ok": True})
            self.assertEqual(rgb._quota_state(), base.STATE, "an older server answers without accepts")
            for odd in (None, "accepts", [], {"accepts": "quota_state.account_reading"}, {"accepts": {"quota_state.account_reading": 1}}):
                rgb._note_broker_accepts(odd)
                self.assertEqual(rgb._quota_state(), base.STATE)

    def test_listed_then_missing_then_listed_again_follows_the_last_answer(self):
        reader = lambda: {**base.STATE, "account_reading": self.READING}  # noqa: E731
        with mock.patch.object(rgb, "_QUOTA_STATE_READER", reader), mock.patch.object(rgb, "_quota_reading_refused_until", 0.0), \
                mock.patch.object(rgb, "_quota_state_refused_until", 0.0), mock.patch.object(rgb, "_broker_accepts", frozenset()):
            seen = []
            for answer in ({"accepts": [rgb.QUOTA_ACCOUNT_READING_ACCEPT]}, {"accepts": ["other"]},
                           {"accepts": [rgb.QUOTA_ACCOUNT_READING_ACCEPT]}, {}, {"accepts": [rgb.QUOTA_ACCOUNT_READING_ACCEPT]}):
                rgb._note_broker_accepts(answer)
                seen.append("account_reading" in rgb._quota_state())
            self.assertEqual(seen, [True, False, True, False, True])

    def test_at_the_moment_of_sending_a_missing_listing_or_a_changed_account_leaves_the_field_out(self):
        payload = {"capabilities": [], "health": {"quota_state": {**base.STATE, "account_reading": self.READING}}}
        accepts = frozenset([rgb.QUOTA_ACCOUNT_READING_ACCEPT])
        cases = ((accepts, lambda b: self.READING, True), (frozenset(), lambda b: self.READING, False), (accepts, lambda b: None, False),
                 (accepts, None, False), (accepts, mock.Mock(side_effect=RuntimeError), False))
        for listed, check, kept in cases:
            with self.subTest(listed=bool(listed), check=check), mock.patch.object(rgb, "_broker_accepts", listed), \
                    mock.patch.object(rgb, "_QUOTA_READING_CHECK", check):
                got = rgb._without_stale_reading(payload)["health"]["quota_state"]
                self.assertEqual("account_reading" in got, kept)
                self.assertEqual({k: got[k] for k in ("v", "state", "reason")}, base.STATE)
        plain = {"health": {"quota_state": base.STATE}}
        self.assertIs(rgb._without_stale_reading(plain), plain)

    def test_the_basis_is_never_sent_and_is_what_the_check_gets(self):
        reader = lambda: {**base.STATE, "account_reading": self.READING, "_basis": ("d", 3, 1.0)}  # noqa: E731
        with mock.patch.object(rgb, "_QUOTA_STATE_READER", reader), mock.patch.object(rgb, "_quota_reading_refused_until", 0.0), \
                mock.patch.object(rgb, "_quota_state_refused_until", 0.0), \
                mock.patch.object(rgb, "_broker_accepts", frozenset([rgb.QUOTA_ACCOUNT_READING_ACCEPT])):
            sent = rgb._quota_state()
            self.assertNotIn("_basis", json.dumps(sent))
            asked = []
            with mock.patch.object(rgb, "_QUOTA_READING_CHECK", lambda b: asked.append(b) or self.READING):
                rgb._without_stale_reading({"health": {"quota_state": sent}})
            self.assertEqual(asked, [("d", 3, 1.0)])

    def test_checked_at_is_never_sent_ahead_of_the_senders_clock(self):
        ahead = {**self.READING, "checked_at": int(time.time()) + 3600}
        got = self.served({**base.STATE, "account_reading": ahead})
        self.assertLessEqual(got["account_reading"]["checked_at"], int(time.time()))

    def test_the_name_is_one_constant(self):
        src = (HERE.parent / "packages" / "ag2-sparrow" / "ag2_sparrow" / "remote_gateway_bridge.py").read_text()
        self.assertEqual(src.count('"quota_state.account_reading"'), 1)

    def test_a_reading_over_the_servers_size_is_dropped_alone(self):
        big = {**self.READING, "seven_day": {"used_pct": 43.0, "resets_at": 1_795_400_000}}
        self.assertIsNotNone(rgb._quota_account_reading(big))
        with mock.patch.object(rgb, "QUOTA_ACCOUNT_READING_MAX_BYTES", 40):
            self.assertIsNone(rgb._quota_account_reading(big))

    def test_a_reading_in_the_contract_shape_is_sent_with_the_state(self):
        got = self.served({**base.STATE, "account_reading": self.READING})
        self.assertEqual(got["account_reading"], self.READING)
        self.assertEqual({k: got[k] for k in ("v", "state", "reason")}, base.STATE)

    def test_a_reading_with_extra_keys_or_a_negative_number_is_not_sent(self):
        for bad in ({**self.READING, "extra": 1}, {**self.READING, "seven_day": {"used_pct": -1, "resets_at": 1}}):
            with self.subTest(bad=bad):
                got = self.served({**base.STATE, "account_reading": bad})
                self.assertEqual(got, base.STATE)

    def test_a_reading_that_is_not_in_that_shape_is_dropped_and_the_state_goes_alone(self):
        for bad in ({**self.READING, "scope": "session"}, {**self.READING, "seven_day": {"used_pct": 143, "resets_at": 1}},
                    {**self.READING, "seven_day": {"used_pct": "43", "resets_at": 1}}, {"scope": "account", "checked_at": 1},
                    {**self.READING, "seven_day": {"used_pct": 4.0, "resets_at": 1, "x": 1}},
                    "x", {**self.READING, "limit_state": "rejected"}):
            with self.subTest(bad=bad):
                got = self.served({**base.STATE, "account_reading": bad})
                if isinstance(bad, dict) and bad.get("limit_state"):
                    self.assertNotIn("limit_state", json.dumps(got))
                else:
                    self.assertEqual(got, base.STATE)

    def test_a_broker_that_refuses_the_reading_gets_the_state_without_it_and_the_reading_is_held_back(self):
        sent = []

        def fake_req(method, path, payload, timeout=10):
            sent.append(json.loads(json.dumps(payload)))
            if "account_reading" in payload["health"]["quota_state"]:
                raise rgb.urllib.error.HTTPError("u", 422, "bad", {}, __import__("io").BytesIO())
            return {"ok": True}
        payload = {"capabilities": ["quota_state.v1"],
                   "health": {"quota_state": {**base.STATE, "account_reading": self.READING}}}
        with mock.patch.object(rgb, "_req", fake_req), mock.patch.object(rgb, "_quota_reading_refused_until", 0.0), \
                mock.patch.object(rgb, "_quota_state_refused_until", 0.0), \
                mock.patch.object(rgb, "_broker_accepts", frozenset(["quota_state.account_reading"])), \
                mock.patch.object(rgb, "_QUOTA_READING_CHECK", lambda basis: self.READING):
            reply, final = rgb._send_heartbeat(payload, None)
            self.assertEqual(final["health"]["quota_state"], base.STATE)
            self.assertEqual(len(sent), 2)
            self.assertGreater(rgb._quota_reading_refused_until, time.time())
            self.assertEqual(rgb._quota_state_refused_until, 0.0, "the state itself is still sent")
            with mock.patch.object(rgb, "_QUOTA_STATE_READER", lambda: {**base.STATE, "account_reading": self.READING}):
                self.assertEqual(rgb._quota_state(), base.STATE)


if __name__ == "__main__":
    unittest.main()
