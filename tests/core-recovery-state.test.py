#!/usr/bin/env python3
"""The core's recovery record (src/core_recovery_state.py): every failure state derived from the
records that already exist, the one atomic writer of state/core-recovery.json, the monitor tick
that calls it, and the literal contract fixtures under contracts/core_recovery.v1/.

Run: python3 tests/core-recovery-state.test.py
"""
import importlib.util
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src"
sys.path[:0] = [str(SRC), str(REPO / "packages" / "ag2-sparrow")]
os.environ["SUTANDO_TEST_MODE"] = "1"

import cli_wedge
import core_recovery_state as crs
from ag2_sparrow import health_command
from hitl.replies import REPLY_FIELD
from hitl.schema import ActionReply

FIXTURES = REPO / "contracts" / "core_recovery.v1"
NOW = 1763730120.0
# Row tokens of the list core-recovery-actions records (fixed host key and read time).
OFFERED = ["o4b876be2aaa6", "o5029163bc176", "o4a94f8c4f90b"]
OFFERED_LABELS = ["Sonnet 5 (1M context)", "Fable 5.1", "Haiku 4.5"]
HOLD = {"status": "held", "kind": "usage-limit", "model": "opus", "reset_at": 1763737200,
        "until": 1763737260, "started_at": 1763730000, "account": "3f9a2b0c1d2e4f56"}


def fixture(name):
    return json.loads((FIXTURES / name).read_text())


def derive(sup=None, hold=None, status=None, quota=None, wedge=None, **kw):
    return crs.derive(sup, hold, status, quota, wedge, now=kw.pop("now", NOW), **kw)


RULE = "─" * 60
ACCOUNT_PANE = "\n".join((RULE, "  This session belongs to another account", "",
                          "  Started as    another account", "  Logged in as  user@example.com", "",
                          "  ❯ Exit Claude Code", "    Change login", "    Copy to user@example.com and continue", "",
                          "  Enter to confirm · Esc to exit"))
IDLE_PANE = f"✻ Worked for 3s\n{RULE}\n❯ \n{RULE}\n  ⏵⏵ bypass permissions on (shift+tab to cycle)\n"


class States(unittest.TestCase):
    """One row per state the spec's failure table names."""

    def test_running_and_idle(self):
        self.assertEqual(derive({"state": "running"})["state"], "running")
        self.assertEqual(derive({"state": "idle-ready"})["state"], "idle")
        self.assertEqual(derive({"state": "running"})["actions"], [])

    def test_a_usage_limit_on_the_pane_is_paused(self):
        rec = derive({"state": "blocked-human", "kind": "usage-limit",
                      "prompt": "You've hit your usage limit · resets 3pm"}, runtime="claude",
                     runtimes_available=("claude", "codex"), models_offered=OFFERED, model_labels=OFFERED_LABELS)
        self.assertEqual(rec["state"], "paused_limit")
        self.assertEqual(rec["actions"], ["retry_now", "switch_model", "switch_runtime", "refresh_options", "restart_core"])
        self.assertEqual((rec["switch_models"], rec["model_labels"]), (OFFERED, OFFERED_LABELS))
        self.assertEqual(rec["switch_runtimes"], ["codex"])

    def test_a_turn_refused_for_a_limit_is_paused(self):
        rec = derive({"state": "blocked-human", "kind": "turn-rejected",
                      "prompt": "You've hit your session limit"})
        self.assertEqual(rec["state"], "paused_limit")

    def test_a_held_relaunch_is_paused_with_its_reset_time(self):
        rec = derive({"state": "crashed"}, HOLD, restarts_10m=9)
        self.assertEqual((rec["state"], rec["reset_at"], rec["since"]), ("paused_limit", 1763737200, 1763730000))

    def test_an_expired_hold_is_not_a_pause(self):
        self.assertEqual(derive({"state": "crashed"}, dict(HOLD, until=NOW - 1))["state"], "starting")

    def test_a_credit_refusal_on_the_pane_is_out_of_credits(self):
        rec = derive({"state": "blocked-human", "kind": "usage-limit",
                      "prompt": "You're out of usage credits. Add more to keep going"})
        self.assertEqual(rec["state"], "out_of_credits")

    def test_a_credit_refusal_in_the_proxy_record_is_out_of_credits(self):
        quota = {"recent_rejections": [{"status": 429, "ts": "2025-11-21T13:00:00Z",
                                        "snippet": "Your credit balance is too low to access the API"}]}
        now = 1763730000.0 + 60  # 2025-11-21T13:01:00Z
        self.assertEqual(derive({"state": "crashed"}, dict(HOLD, until=now + 600), quota=quota, now=now)["state"],
                         "out_of_credits")
        stale = now + crs.QUOTA_EVIDENCE_WINDOW_S + 60
        self.assertEqual(derive({"state": "crashed"}, dict(HOLD, until=stale + 600), quota=quota, now=stale)["state"],
                         "paused_limit", "an old refusal says nothing about this one")

    def test_a_credit_banner_the_wedge_read_is_out_of_credits(self):
        wedge = cli_wedge.frame_abnormal("Out of credits — add credits to continue")
        self.assertIsNotNone(wedge)
        self.assertEqual(derive({"state": "running"}, wedge=wedge)["state"], "running",
                         "a running core is running, whatever text its transcript holds")
        self.assertEqual(derive({"state": "hung"}, wedge=wedge)["state"], "out_of_credits")

    def test_signed_out(self):
        self.assertEqual(derive({"state": "logged-out"})["state"], "signed_out")
        rec = derive({"state": "blocked-human", "kind": "login", "prompt": "Select login method"})
        self.assertEqual((rec["state"], rec["actions"]), ("signed_out", ["restart_core"]))

    def test_an_unrecognised_prompt_is_blocked(self):
        rec = derive({"state": "blocked-human", "kind": "selection", "prompt": "❯ 1. Allow\n  2. Deny"})
        self.assertEqual((rec["state"], rec["actions"]), ("blocked_prompt", ["escape_prompt", "restart_core"]))

    def test_a_gate_the_monitor_answers_itself_is_not_a_block(self):
        self.assertEqual(derive({"state": "blocked-known", "kind": "press-enter"})["state"], "idle")

    def test_one_crash_is_starting_and_a_loop_is_a_crash_loop(self):
        self.assertEqual(derive({"state": "crashed"}, restarts_10m=1)["state"], "starting")
        self.assertEqual(derive({"state": "crashed"}, restarts_10m=crs.CRASH_LOOP_RESTARTS - 1)["state"], "starting")
        rec = derive({"state": "crashed"}, restarts_10m=crs.CRASH_LOOP_RESTARTS)
        self.assertEqual((rec["state"], rec["actions"]), ("crash_loop", ["restart_core"]))

    def test_a_spent_recovery_budget_is_a_crash_loop(self):
        status = {"services": {"credential-proxy": {"terminal": {"state": "failed", "reason": "crash-loop"}}}}
        self.assertEqual(derive({"state": "crashed"}, status=status, restarts_10m=0)["state"], "crash_loop")
        self.assertEqual(derive({"state": "running"}, status=status)["state"], "running")

    def test_what_cannot_be_read_is_unknown(self):
        for sup in (None, {}, {"state": "hung"}, {"state": "unobserved"},
                    {"state": "a-state-from-the-future"}, ["not", "a", "dict"]):
            self.assertEqual(derive(sup)["state"], "unknown", sup)

    def test_a_down_gateway_is_disconnected_not_unknown(self):
        # Restarting the core cannot fix the network path, so no action is offered (#6978).
        rec = derive({"state": "gateway-down"})
        self.assertEqual((rec["state"], rec["actions"]), ("disconnected", []))

    def test_every_state_is_reachable(self):
        seen = {derive({"state": "running"})["state"], derive({"state": "idle-ready"})["state"],
                derive({"state": "crashed"}, HOLD)["state"],
                derive({"state": "blocked-human", "kind": "usage-limit", "prompt": "out of credits"})["state"],
                derive({"state": "logged-out"})["state"], derive({"state": "blocked-human", "kind": "x"})["state"],
                derive({"state": "crashed"}, restarts_10m=9)["state"], derive({"state": "crashed"})["state"],
                derive({"state": "gateway-down"})["state"], derive(None)["state"]}
        self.assertEqual(seen, set(crs.STATES))


CODEX_LIMIT = "You've hit your usage limit. Upgrade to Pro, or try again in 2 hours."
CODEX_IDLE = "\n\u203a Ask Codex to do anything\n\n  gpt-5-codex high \u00b7 100% left \u00b7 ~/x\n"


class Codex(unittest.TestCase):
    """Parity: the same states from a Codex core, with only the actions its host side can carry out."""

    def test_a_codex_limit_leaves_the_idle_prompt_and_is_still_a_pause(self):
        rec = derive({"state": "idle-ready"}, wedge=cli_wedge.frame_abnormal(CODEX_LIMIT), runtime="codex",
                     runtimes_available=("claude", "codex"))
        self.assertEqual((rec["state"], rec["actions"], rec["switch_runtimes"]),
                         ("paused_limit", ["switch_runtime", "refresh_options", "restart_core"], ["claude"]))
        self.assertEqual(derive({"state": "idle-ready"}, wedge=cli_wedge.frame_abnormal(CODEX_LIMIT),
                                runtime="claude")["state"], "idle",
                         "a Claude refusal is the monitor's to read; its idle prompt stands")

    def test_a_codex_core_reads_no_claude_record(self):
        rec = derive({"state": "crashed"}, HOLD, runtime="codex", model="opus")
        self.assertEqual(rec["state"], "starting", "the Claude relaunch hold does not hold a Codex core")
        for key in ("model", "account", "reset_at"):
            self.assertNotIn(key, rec)

    def test_the_same_states_read_from_a_codex_core(self):
        for sup, want in (({"state": "running"}, "running"), ({"state": "idle-ready"}, "idle"),
                          ({"state": "logged-out"}, "signed_out"),
                          ({"state": "blocked-human", "kind": "selection"}, "blocked_prompt"),
                          ({"state": "hung"}, "unknown")):
            self.assertEqual(derive(sup, runtime="codex")["state"], want, sup)
        self.assertEqual(derive({"state": "crashed"}, runtime="codex", restarts_10m=5)["state"], "crash_loop")
        self.assertEqual(derive({"state": "blocked-human", "kind": "selection"}, runtime="codex")["actions"],
                         ["escape_prompt", "refresh_options", "restart_core"])

    def test_a_banner_above_the_last_codex_answer_is_outrun(self):
        pane = CODEX_LIMIT + "\n\n\u2022 Done: the PR is open.\n" + CODEX_IDLE
        self.assertIsNone(cli_wedge.frame_abnormal(crs.codex_tail(pane)))
        self.assertIsNotNone(cli_wedge.frame_abnormal(crs.codex_tail("\u2022 Earlier answer\n" + CODEX_LIMIT + CODEX_IDLE)))

    def test_gather_falls_back_to_the_launchers_runtime_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "state").mkdir()
            (ws / "state" / "core-runtime.json").write_text(json.dumps({"runtime": "codex"}))
            with mock.patch.object(crs, "runtimes_on_host", lambda: ("codex",)):
                rec = crs.gather(ws, {"state": "idle-ready"}, now=NOW, runtime=None,
                                 pane="\u2022 Earlier answer\n" + CODEX_LIMIT + CODEX_IDLE)
            self.assertEqual((rec["runtime"], rec["state"], rec["actions"]), ("codex", "paused_limit", ["refresh_options", "restart_core"]))

    def test_an_unknown_runtime_offers_only_the_neutral_actions(self):
        rec = derive({"state": "blocked-human", "kind": "usage-limit", "prompt": "hit your usage limit"},
                     runtime="agy", runtimes_available=("claude", "codex"))
        self.assertEqual((rec["actions"], "runtime" in rec), (["restart_core"], False))


class Fields(unittest.TestCase):
    def test_an_unknown_input_is_left_out_not_defaulted(self):
        rec = derive({"state": "blocked-human", "kind": "usage-limit", "prompt": "hit your usage limit"},
                     runtime="claude")
        for key in ("reset_at", "model", "account", "waiting_tasks", "restarts_10m", "switch_runtimes"):
            self.assertNotIn(key, rec)
        self.assertNotIn("switch_models", rec, "no runtime model list read: no model switch offered")
        self.assertNotIn("switch_model", rec["actions"])
        self.assertNotIn("switch_runtime", rec["actions"], "no other runtime on this host, no switch offered")

    def test_the_switch_list_is_the_offered_rows_and_only_where_a_switch_applies(self):
        self.assertEqual(derive({"state": "crashed"}, HOLD, runtime="claude", models_offered=["o4a94f8c4f90b"],
                                model_labels=["Haiku 4.5"])["model_labels"], ["Haiku 4.5"])
        self.assertNotIn("switch_models", derive({"state": "logged-out"}, runtime="claude", models_offered=["o4a94f8c4f90b"]))

    def test_the_record_carries_the_menu_the_pane_shows_minus_purchases(self):
        menu = (REPO / "tests" / "fixtures" / "core_recovery" / "seat-rate-limit-options.txt").read_text()
        rec = derive({"state": "blocked-human", "kind": "selection", "prompt": menu}, runtime="claude")
        self.assertEqual(rec["menu"], ["Stop and wait for limit to reset",
                                       "Wait here, then continue automatically at Nov 15 at 6am"])
        self.assertNotIn("menu", derive({"state": "running", "prompt": menu}, runtime="claude"))

    def test_a_permission_prompt_puts_no_menu_text_in_the_record(self):
        prompt = ("  Do you want to proceed?\n  ❯ 1. Yes\n    2. Yes, and don't ask again for cat commands in "
                  "/Users/someone/private-project\n    3. No, and tell Claude what to do differently\n"
                  "  Esc to cancel")
        rec = derive({"state": "blocked-human", "kind": "selection", "prompt": prompt}, runtime="claude")
        self.assertEqual(rec["state"], "blocked_prompt")
        self.assertNotIn("menu", rec)
        self.assertNotIn("/Users/someone", json.dumps(rec))

    def test_a_crash_loop_that_flaps_through_running_or_idle_stays_one_incident(self):
        prev, seen = None, []
        for i, (sup, count) in enumerate((("crashed", 4), ("running", 4), ("crashed", 5), ("idle", 5),
                                          ("crashed", 6))):
            rec = derive({"state": sup}, now=NOW + 60 * i, prev=prev, restarts_10m=count, crash_since=NOW - 300)
            prev = rec
            if rec["state"] == "crash_loop":
                seen.append(rec["incident"])
        self.assertEqual(len(seen), 3)
        self.assertEqual(len(set(seen)), 1, "a flap between crashes is not a new incident (a new card)")

    def test_a_crash_loops_start_is_the_first_launch_of_its_unbroken_run(self):
        log = Path(tempfile.mkdtemp()) / "state" / "session-starts.log"
        log.parent.mkdir(parents=True)
        starts = [NOW - 5000, NOW - 1500, NOW - 1000, NOW - 500, NOW - 30]  # 5000->1500 is a gap
        log.write_text("".join(json.dumps({"host": "me", "session_started_at": t}) + "\n" for t in starts))
        self.assertEqual(crs.crash_loop_start(log.parent.parent, NOW, hosts=frozenset({"me"})), int(NOW - 1500))
        self.assertIsNone(crs.crash_loop_start(log.parent.parent / "nowhere", NOW, hosts=frozenset({"me"})))

    def test_since_and_incident_stand_while_the_state_does(self):
        first = derive({"state": "blocked-human", "kind": "selection"}, now=NOW)
        later = derive({"state": "blocked-human", "kind": "selection"}, now=NOW + 300, prev=first)
        self.assertEqual((later["since"], later["incident"]), (first["since"], first["incident"]))
        moved = derive({"state": "running"}, now=NOW + 400, prev=later)
        self.assertEqual(moved["since"], int(NOW + 400))
        self.assertNotEqual(moved["incident"], first["incident"])

    def test_a_pause_is_one_incident_across_monitor_restarts(self):
        a = derive({"state": "crashed"}, HOLD, now=NOW)
        b = derive({"state": "blocked-human", "kind": "usage-limit", "prompt": "hit your usage limit"},
                   HOLD, now=NOW + 900)
        self.assertEqual(a["incident"], b["incident"])

    def test_no_pane_text_or_account_identity_leaves_in_the_record(self):
        secret = "sk-ant-api03-SECRET /Users/someone/private.txt hit your usage limit"
        hold = dict(HOLD, account="3f9a2b0c1d2e4f56", reason="core paused: usage limit on opus")
        body = json.dumps(derive({"state": "blocked-human", "kind": "usage-limit", "prompt": secret,
                                  "detail": secret}, hold, runtime="claude", model="opus"))
        for leak in ("SECRET", "/Users", "private", "3f9a2b0c1d2e4f56", "core paused"):
            self.assertNotIn(leak, body)

    def test_coerce_keeps_every_field_inside_its_bounds(self):
        rec = crs.coerce({"v": 1, "state": "paused_limit", "incident": "i" * 500, "since": -5,
                          "reset_at": True, "model": "x" * 99, "waiting_tasks": 3.0,
                          "actions": ["retry_now", "rm -rf /", "restart_core"] + ["retry_now"] * 20,
                          "switch_models": ["o4b876be2aaa6", "Sonnet; rm", "haiku", "o4a94f8c4f90b"], "prompt": "pane text",
                          "menu": ["Wait", "Add funds to continue", "x" * 200, "bad\x07"]})
        self.assertNotIn("incident", rec, "an incident of any other shape is dropped, not cut")
        self.assertNotIn("model", rec)
        self.assertNotIn("since", rec)
        self.assertNotIn("reset_at", rec)
        self.assertNotIn("prompt", rec)
        self.assertEqual(rec["waiting_tasks"], 3)
        self.assertEqual(rec["actions"][:2], ["retry_now", "restart_core"])
        self.assertEqual(len(rec["actions"]), crs.MAX_ACTIONS)
        self.assertEqual(rec["switch_models"], ["o4b876be2aaa6", "o4a94f8c4f90b"])
        self.assertEqual(rec["menu"], ["Wait", "x" * 80], "no purchase, bounded, printable")
        for bad in (None, [], {"v": 2, "state": "running"}, {"v": 1, "state": "offline"}):
            self.assertIsNone(crs.coerce(bad), bad)


    def test_identifiers_keep_their_documented_shape_on_read_and_write(self):
        good = {"v": 1, "state": "running", "incident": "inc_0123abcd", "model": "sonnet", "account": "acct_3f9a2b"}
        self.assertEqual(crs.coerce(good), good)
        for key, bad in (("incident", "inc_0123abcd\n"), ("incident", "INC_0123ABCD"), ("incident", "inc_x"),
                         ("model", "sonnet; rm"), ("model", "claude-opus-4-5"), ("model", "Sonnet"),
                         ("account", "acct_3f9a2b0c"), ("account", "me@example.com"), ("account", 7)):
            with self.subTest(key=key, bad=bad):
                self.assertNotIn(key, crs.coerce(dict(good, **{key: bad})))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state" / crs.RECORD_FILE
            path.parent.mkdir()
            path.write_text(json.dumps(dict(good, incident="inc_forged!!", account="someone@example.com")))
            self.assertEqual(crs.read(Path(tmp)), {"v": 1, "state": "running", "model": "sonnet"})

    def test_non_finite_and_out_of_range_numbers_are_dropped(self):
        for bad in (float("nan"), float("inf"), float("-inf"), -1, 2 ** 60, True):
            with self.subTest(bad=bad):
                rec = crs.coerce({"v": 1, "state": "running", "since": bad, "reset_at": bad,
                                  "waiting_tasks": bad, "restarts_10m": bad})
                self.assertEqual(rec, {"v": 1, "state": "running"})
        hold = dict(HOLD, started_at=float("nan"), reset_at=float("inf"))
        rec = derive({"state": "crashed"}, hold)
        self.assertEqual(rec["since"], int(NOW))
        self.assertNotIn("reset_at", rec)
        json.dumps(rec, allow_nan=False)

    def test_an_old_incident_is_never_reused(self):
        prev = {"v": 1, "state": "blocked_prompt", "since": int(NOW) - 30, "incident": "inc_00000000"}
        rec = derive({"state": "blocked-human", "kind": "selection"}, prev=prev)
        self.assertEqual(rec["since"], prev["since"], "the same incident keeps its start")
        self.assertNotEqual(rec["incident"], "inc_00000000", "the stored incident string was carried")
        self.assertEqual(rec["incident"], derive({"state": "blocked-human", "kind": "selection"},
                                                 prev=dict(prev, incident="inc_11111111"))["incident"])
        ahead = dict(prev, since=int(NOW) + 3600)
        self.assertEqual(derive({"state": "blocked-human", "kind": "selection"}, prev=ahead)["since"], int(NOW))

    def test_a_record_the_monitor_stopped_refreshing_starts_a_new_incident(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            now = time.time()
            old = derive({"state": "blocked-human", "kind": "selection"}, now=now - 7200)
            crs.publish(ws, old, now=now)
            stale = now - crs.MAX_AGE_S - 10
            os.utime(ws / "state" / crs.RECORD_FILE, (stale, stale))
            rec = crs.gather(ws, {"state": "blocked-human", "kind": "selection"}, now=now)
            self.assertEqual(rec["since"], int(now))
            self.assertNotEqual(rec["incident"], old["incident"])


class Edges(unittest.TestCase):
    def test_a_model_key_of_another_shape_is_refused(self):
        self.assertIsNone(crs.parse_action_id("switch_model:Opus", "claude"))
        self.assertIsNone(crs.parse_action_id("switch_model:o4a94f8c4f90b", "codex"))

    def test_a_non_string_label_is_dropped(self):
        self.assertEqual(crs.coerce({"v": 1, "state": "running", "menu": [3, None, "Wait"]})["menu"], ["Wait"])

    def test_a_credit_refusal_sent_with_another_account_is_not_this_records(self):
        rej = {"status": 429, "ts": "2025-11-21T13:00:00Z", "account": "acct_aaaaaa",
               "snippet": "Your credit balance is too low to access the API"}
        now = 1763730000.0 + 60
        self.assertTrue(crs._quota_says_credits({"account": "acct_aaaaaa", "recent_rejections": [rej]}, now))
        self.assertFalse(crs._quota_says_credits({"account": "acct_bbbbbb", "recent_rejections": [rej]}, now))

    def test_only_a_record_of_the_cores_own_account_drives_the_state(self):
        """A credit refusal in the proxy's record turns a pause into out_of_credits only when the
        record is labeled with the running core's account; with that account unknown, as before."""
        digest = HOLD["account"]
        mine, other = f"acct_{digest[:6]}", "acct_bbbbbb"
        rej = {"status": 429, "ts": "2025-11-21T13:01:00Z",
               "snippet": "Your credit balance is too low to access the API"}
        cases = [(mine, ("opus", digest), "out_of_credits"), (other, ("opus", digest), "paused_limit"),
                 (None, ("opus", digest), "paused_limit"), (None, ("opus", None), "out_of_credits"),
                 (mine, ("opus", None), "paused_limit")]
        for label, identity, want in cases:
            with tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.object(crs.core_limit_hold, "launch_identity", return_value=identity):
                ws = Path(tmp)
                (ws / "state").mkdir()
                (ws / "state" / "core-limit-hold.json").write_text(json.dumps(HOLD))
                quota = {"recent_rejections": [dict(rej, account=label) if label else rej]}
                if label:
                    quota["account"] = label
                (ws / "state" / "quota-state.json").write_text(json.dumps(quota))
                rec = crs.gather(ws, {"state": "crashed"}, now=NOW, runtime="claude")
                self.assertEqual(rec["state"], want, (label, identity))

    def test_a_junk_proxy_rejection_is_skipped(self):
        self.assertFalse(crs._quota_says_credits({"recent_rejections": ["junk", 3]}, NOW))

    def test_an_unreadable_identity_or_host_label_is_an_unknown(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(crs.core_limit_hold, "launch_identity", side_effect=OSError("no config")):
            self.assertNotIn("model", crs.gather(Path(tmp), {"state": "running"}, now=NOW, runtime="claude"))
        with mock.patch.object(crs, "_HOST_LABELS", None), \
                mock.patch.dict(sys.modules, {"util_paths": None}):
            self.assertTrue(crs._host_labels())

    def test_an_unreadable_session_log_is_no_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "state" / "session-starts.log"
            log.mkdir(parents=True)  # a directory where the log should be: unreadable
            self.assertIsNone(crs.restarts_in_window(Path(tmp), NOW, hosts=frozenset({"me"})))

    def test_show_prints_the_record_it_would_write(self):
        import io
        from contextlib import redirect_stdout
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(crs, "resolve_workspace", lambda: Path(tmp)):
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(crs.main(["show"]), 0)
            self.assertEqual(json.loads(buf.getvalue())["v"], 1)


class Writer(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)
        self.path = self.ws / "state" / "core-recovery.json"

    def test_publish_writes_the_record_and_read_returns_it(self):
        rec = derive({"state": "crashed"}, HOLD)
        self.assertTrue(crs.publish(self.ws, rec, now=time.time()))
        self.assertEqual(crs.read(self.ws), rec)
        self.assertEqual(json.loads(self.path.read_text()), rec)

    def test_an_unchanged_record_is_rewritten_only_when_due_a_refresh(self):
        rec = derive({"state": "running"})
        now = time.time()
        self.assertTrue(crs.publish(self.ws, rec, now=now))
        self.assertFalse(crs.publish(self.ws, rec, now=now + 1), "nothing changed, nothing written")
        self.assertTrue(crs.publish(self.ws, dict(rec, state="idle"), now=now + 2), "a change is written at once")
        self.assertTrue(crs.publish(self.ws, dict(rec, state="idle"), now=now + crs.REFRESH_S + 5),
                        "an unchanged record is re-stamped so its age says the monitor is alive")

    def test_publish_refuses_a_record_outside_the_contract(self):
        with self.assertRaises(ValueError):
            crs.publish(self.ws, {"state": "running"})
        self.assertFalse(self.path.exists())

    def test_a_reader_never_sees_a_torn_record(self):
        recs = [derive({"state": s}) for s in ("running", "idle-ready", "logged-out", "crashed")]
        stop = threading.Event()
        bad = []

        def reader():
            while not stop.is_set():
                try:
                    raw = self.path.read_text()
                except FileNotFoundError:
                    continue
                try:
                    if crs.coerce(json.loads(raw)) is None:
                        bad.append(raw)
                except ValueError:
                    bad.append(raw)
        t = threading.Thread(target=reader)
        t.start()
        try:
            for i in range(400):
                crs.publish(self.ws, recs[i % len(recs)], now=time.time())
        finally:
            stop.set()
            t.join()
        self.assertEqual(bad, [])

    def test_read_refuses_an_absent_oversized_malformed_or_stale_record(self):
        self.assertIsNone(crs.read(self.ws))
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({"v": 1, "state": "running", "pad": "x" * crs.MAX_BYTES}))
        self.assertIsNone(crs.read(self.ws))
        self.path.write_text("{not json")
        self.assertIsNone(crs.read(self.ws))
        self.path.write_text(json.dumps({"v": 1, "state": "running"}))
        self.assertEqual(crs.read(self.ws), {"v": 1, "state": "running"})
        old = time.time() - crs.MAX_AGE_S - 10
        os.utime(self.path, (old, old))
        self.assertIsNone(crs.read(self.ws), "a monitor that stopped writing vouches for nothing")
        self.assertIsNotNone(crs.read(self.ws, max_age_s=None))

    def test_restarts_count_this_hosts_launches_in_the_window(self):
        log = self.ws / "state" / "session-starts.log"
        log.parent.mkdir(parents=True)
        lines = [{"host": "me", "session_started_at": NOW - 30}, {"host": "me", "session_started_at": NOW - 300},
                 {"host": "me", "session_started_at": NOW - 900}, {"host": "other", "session_started_at": NOW - 10},
                 {"session_started_at": NOW - 5}, "torn {", {"host": "me", "session_started_at": "x"}]
        log.write_text("\n".join(json.dumps(x) if isinstance(x, dict) else x for x in lines) + "\n")
        self.assertEqual(crs.restarts_in_window(self.ws, NOW, hosts=frozenset({"me"})), 2)
        self.assertEqual(crs.restarts_in_window(self.ws / "nowhere", NOW, hosts=frozenset({"me"})), 0)

    def test_update_never_raises_into_the_monitor(self):
        with mock.patch.object(crs, "gather", side_effect=RuntimeError("boom")), \
                mock.patch("sys.stderr"):
            self.assertFalse(crs.update(self.ws, {"state": "running"}))
        self.assertFalse(self.path.exists())

    def test_update_gathers_the_hold_the_queue_and_the_launches(self):
        state = self.ws / "state"
        state.mkdir()
        (state / "core-limit-hold.json").write_text(json.dumps(dict(HOLD, until=time.time() + 3600)))
        (self.ws / "tasks").mkdir()
        for i in range(2):
            (self.ws / "tasks" / f"task-{i}.txt").write_text("task: x\n")
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.ws / "cfg")}):
            self.assertTrue(crs.update(self.ws, {"state": "crashed"}, runtime="claude"))
        rec = crs.read(self.ws)
        self.assertEqual((rec["state"], rec["waiting_tasks"], rec["restarts_10m"], rec["runtime"]),
                         ("paused_limit", 2, 0, "claude"))
        self.assertEqual(rec["account"], "acct_3f9a2b")


class Monitor(unittest.TestCase):
    """The monitor tick is the caller: the core's monitor writes the record, a worker seat's does not."""

    def _tick(self, *extra, pane="Please log in to continue\n", health="needs_login", ws=None):
        spec = importlib.util.spec_from_file_location("ciw_recovery", SRC / "core-input-watch.py")
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        ws = ws or Path(tempfile.mkdtemp())
        out = ws / "state" / "core-supervisor.json"

        class _RH:
            TMUX_SOCKET = SESSION = None

            def derive(self):
                return {"health": health}
        argv = ["core-input-watch.py", "--socket", "/tmp/x.sock", "--out", str(out), "--once",
                "--no-chat-escalation", "--login-confirm-s", "0", *extra]
        with mock.patch.object(m, "capture_styled", lambda *a: pane), \
                mock.patch.object(m, "_load_runtime_health", lambda: _RH()), \
                mock.patch.object(m, "gateway_alive", lambda *a: True), \
                mock.patch.object(m, "session_runtime", lambda *a: "claude"), \
                mock.patch.object(m, "_ensure_tmux_on_path", lambda: None), \
                mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(ws / "cfg")}), \
                mock.patch.object(sys, "argv", argv):
            m.main()
        return ws

    def test_the_core_monitor_tick_writes_the_record(self):
        ws = self._tick()
        rec = crs.read(ws)
        self.assertIsNotNone(rec, "the tick published state/core-recovery.json")
        sup = json.loads((ws / "state" / "core-supervisor.json").read_text())
        self.assertEqual((sup["state"], rec["state"], rec["runtime"]), ("logged-out", "signed_out", "claude"))

    def test_the_account_question_is_named_and_the_name_goes_when_the_screen_does(self):
        ws = self._tick("--no-auto-answer", "--stable", "1", pane=ACCOUNT_PANE, health="working")
        rec = crs.read(ws)
        self.assertEqual((rec["state"], rec.get("reason")), ("blocked_prompt", "session-account"))
        self._tick("--no-auto-answer", "--stable", "1", pane=IDLE_PANE, health="idle", ws=ws)
        rec = crs.read(ws)
        self.assertEqual(rec["state"], "idle")
        self.assertNotIn("reason", rec)

    def test_a_worker_seats_monitor_writes_none(self):
        ws = self._tick("--seat", "worker-1")
        self.assertTrue((ws / "state" / "core-supervisor.json").exists())
        self.assertFalse((ws / "state" / "core-recovery.json").exists())


class AccountQuestion(unittest.TestCase):
    """The account question is named in `reason`; `state` keeps a value every server accepts."""

    SUP = {"state": "blocked-human", "kind": "session-account", "prompt": ACCOUNT_PANE}

    def test_it_is_a_blocked_prompt_with_its_own_reason(self):
        rec = derive(self.SUP, runtime="claude")
        self.assertEqual((rec["state"], rec.get("reason")), ("blocked_prompt", "session-account"))
        self.assertNotIn("escape_prompt", rec["actions"])

    def test_another_prompt_has_no_reason(self):
        self.assertNotIn("reason", derive({"state": "blocked-human", "kind": "permission"}))

    def test_the_reason_is_never_carried_from_the_last_record(self):
        prev = derive(self.SUP)
        for sup in ({"state": "running"}, {"state": "idle-ready"}, {"state": "crashed"},
                    {"state": "blocked-human", "kind": "permission"}):
            with self.subTest(sup=sup):
                self.assertNotIn("reason", derive(sup, prev=prev, now=NOW + 5))

    def test_a_pause_in_force_keeps_its_state_and_still_names_the_question(self):
        rec = derive(self.SUP, HOLD, runtime="claude")
        self.assertEqual((rec["state"], rec.get("reason")), ("paused_limit", "session-account"))

    def test_a_codex_core_is_never_given_it(self):
        self.assertNotIn("reason", derive(self.SUP, runtime="codex"))

    def test_the_record_keeps_only_a_known_reason(self):
        base = {"v": 1, "state": "blocked_prompt"}
        self.assertEqual(crs.coerce(dict(base, reason="session-account")).get("reason"), "session-account")
        for bad in ("Logged in as someone@example.com", "other", 3, None, ["session-account"]):
            self.assertNotIn("reason", crs.coerce(dict(base, reason=bad)), repr(bad))

    def test_a_reason_stays_only_with_a_state_and_runtime_that_can_show_the_screen(self):
        held = ("blocked_prompt", "paused_limit", "out_of_credits")
        for state in crs.STATES:
            for runtime in (None, "claude", "codex"):
                with self.subTest(state=state, runtime=runtime):
                    rec = {"v": 1, "state": state, "reason": "session-account"}
                    got = crs.coerce(dict(rec, runtime=runtime) if runtime else rec)
                    self.assertEqual(got["state"], state, "the record itself is kept")
                    self.assertEqual("reason" in got, state in held and runtime != "codex")

    def test_the_writer_and_the_reader_both_strip_a_reason_that_disagrees(self):
        good = {"v": 1, "state": "blocked_prompt", "reason": "session-account", "runtime": "claude"}
        for bad in (dict(good, runtime="codex"), dict(good, state="running")):
            with self.subTest(bad=bad), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "state" / crs.RECORD_FILE
                crs.publish(Path(tmp), bad)
                self.assertNotIn("reason", json.loads(path.read_text()))
                path.write_text(json.dumps(bad))
                self.assertNotIn("reason", crs.read(Path(tmp)))


class OpenStop(unittest.TestCase):
    """`stop_id`: the notice's own id for the stop whose card is open, driven through the real notice."""

    def setUp(self):
        import core_quota_notice as cqn
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws, self.t, self.cqn = Path(tmp.name), NOW, cqn
        self.posts = True

        def send(text, signed_out=False, stop="", follow=False, **marks):
            return {"event": "$card", "item": {"id": stop}} if self.posts else False
        send.stops = True
        send.settle = lambda event, signed_out=False, item=None, stop="": True
        self.notice = cqn.QuotaNotice(self.ws, "Claude", send, log=lambda *a: None, now=lambda: self.t,
                                      signin=lambda: "a" * 16, model=lambda: "opus")
        self.file = self.ws / "state" / "core-quota-card.json"

    def tick(self, state="idle-ready"):
        """One monitor tick; the id the record carries."""
        crs.update(self.ws, {"state": state}, runtime="claude", now=self.t)
        return (crs.read(self.ws, max_age_s=None) or {}).get("stop_id")

    def test_the_id_stands_from_the_card_to_the_confirmed_recovery(self):
        self.assertIsNone(self.tick(), "no stop, no id")
        self.posts = False
        self.assertEqual(self.notice.hit("3pm", NOW + 7200), "quota-not-posted")
        sent = self.tick()
        self.assertTrue(sent, "its card may be there: the answer alone can be lost")
        self.posts, self.t = True, self.t + self.cqn.RETRY_S + 1
        self.assertEqual(self.notice.hit("3pm", NOW + 7200), "quota-card")
        minted = self.notice.load()["stop"]
        self.assertEqual((self.tick(), sent), (minted, minted))
        self.notice.cleared(by_screen=True)
        for state in ("idle-ready", "running"):
            self.assertEqual(self.tick(state), minted, "the core reads healthy, recovery is not confirmed")
        self.t += self.cqn.CONFIRM_S
        self.notice.cleared(by_screen=True)
        self.assertEqual(self.notice.load(), {})
        self.assertIsNone(self.tick(), "confirmed: the id goes")

    def test_a_later_stop_carries_its_own_id(self):
        self.notice.hit("3pm", NOW + 7200)
        first = self.tick()
        self.notice.cleared()
        self.t += 120
        self.notice.hit("3pm", NOW + 7200)
        second = self.tick()
        self.assertTrue(first and second)
        self.assertNotEqual(first, second)

    def test_a_stop_told_by_another_notice_has_an_id_only_when_its_card_was_sent(self):
        self.posts = False
        self.notice.hit("3pm", NOW + 7200)
        self.notice.yield_to_notice()
        self.assertEqual(self.tick(), self.notice.load()["stop"], "sent, no answer: the card may be there")
        self.notice.save({k: v for k, v in self.notice.load().items() if k != "tried"})
        self.assertIsNone(self.tick())

    def test_an_unreadable_notice_keeps_the_last_id(self):
        self.notice.hit("3pm", NOW + 7200)
        minted = self.tick()
        for text in ("{torn", "[]"):
            self.file.write_text(text)
            self.t += crs.MAX_AGE_S + 60
            self.assertEqual(self.tick(), minted, text)

    def test_an_unreadable_notice_with_no_id_to_keep_writes_no_record(self):
        self.file.parent.mkdir(parents=True)
        self.file.write_text("{torn")
        with mock.patch("sys.stderr"):
            self.assertFalse(crs.update(self.ws, {"state": "running"}, runtime="claude", now=self.t))
        self.assertIsNone(crs.read(self.ws, max_age_s=None))

    def test_the_first_cards_event_stands_beside_the_id_and_goes_with_it(self):
        def event():
            self.tick()
            return (crs.read(self.ws, max_age_s=None) or {}).get("original_event_id")
        self.assertIsNone(event())
        self.notice.hit("3pm", NOW + 7200)
        self.assertEqual(event(), "$card")
        self.notice.hit("3pm", NOW + 7200, tasks=["typed"])     # a further card is not the original
        self.assertEqual(event(), "$card")
        self.notice.cleared(by_screen=True)
        self.assertEqual(event(), "$card", "recovery is not confirmed")
        whole = self.file.read_text()
        self.file.write_text("{torn")
        self.assertEqual(event(), "$card", "unreadable: the last pair is kept")
        self.file.write_text(whole)
        self.t += self.cqn.CONFIRM_S
        self.notice.cleared(by_screen=True)
        self.tick()
        self.assertEqual([k for k in crs.read(self.ws, max_age_s=None) if k in ("stop_id", "original_event_id")], [])

    def test_an_event_that_is_not_known_is_left_out(self):
        self.notice.hit("3pm", NOW + 7200)
        rec = self.notice.load()
        rec.pop("events")
        self.notice.save(rec)
        self.assertEqual(self.tick(), rec["stop"])
        self.assertNotIn("original_event_id", crs.read(self.ws, max_age_s=None))
        for bad in ("card", "$", "$a b", "$a\n", 7):
            self.assertNotIn("original_event_id", crs.coerce(
                {"v": 1, "state": "idle", "stop_id": rec["stop"], "original_event_id": bad}), repr(bad))
        self.assertNotIn("original_event_id", crs.coerce({"v": 1, "state": "idle", "original_event_id": "$card"}))

    def test_an_id_of_another_shape_is_dropped(self):
        for bad in ("stop_", "stop_0123456789ABCDEF", "stop_0123456789abcdef\n", 7):
            self.assertNotIn("stop_id", crs.coerce({"v": 1, "state": "idle", "stop_id": bad}), repr(bad))


class Contract(unittest.TestCase):
    """contracts/core_recovery.v1/ is copied byte-identical into the backend and clients."""

    def test_the_writer_produces_the_heartbeat_fixtures_recovery_block(self):
        want = fixture("heartbeat.json")["health"]["recovery"]
        got = derive({"state": "crashed"}, HOLD, runtime="claude", model="opus", waiting_tasks=2, restarts_10m=0,
                     runtimes_available=("claude", "codex"), models_offered=OFFERED, model_labels=OFFERED_LABELS)
        self.assertEqual(got, want)
        with tempfile.TemporaryDirectory() as tmp:
            crs.publish(Path(tmp), got, now=time.time())
            self.assertEqual(json.loads((Path(tmp) / "state" / crs.RECORD_FILE).read_text()), want)

    def test_the_writer_produces_the_codex_fixtures_recovery_block(self):
        want = fixture("heartbeat.codex.json")["health"]["recovery"]
        got = derive({"state": "idle-ready"}, HOLD, wedge=cli_wedge.frame_abnormal(CODEX_LIMIT), runtime="codex",
                     model="opus", waiting_tasks=2, restarts_10m=0, runtimes_available=("claude", "codex"))
        self.assertEqual(got, want)

    def test_the_writer_produces_the_account_question_fixtures_recovery_block(self):
        want = fixture("heartbeat.session_account.json")["health"]["recovery"]
        got = derive(AccountQuestion.SUP, runtime="claude", model="opus", waiting_tasks=1, restarts_10m=0)
        self.assertEqual(got, want)

    def test_the_writer_produces_the_open_stop_fixtures_recovery_block(self):
        """The core reads idle again while the stop's card is still open: the id stays in the record."""
        want = fixture("heartbeat.stop_open.json")["health"]["recovery"]
        got = derive({"state": "idle-ready"}, runtime="claude", model="opus", waiting_tasks=0, restarts_10m=0,
                     stop={"stop_id": "stop_0123456789abcdef", "stop_account": "sacc_7d20c4e91b5f", "stop_model": "fable",
                           "original_event_id": "$c2FtcGxlLWNhcmQtZXZlbnQtaWQtbWFkZS11cC0wMDE",
                           "other_stops": [{"stop_id": "stop_fedcba9876543210", "stop_account": "sacc_e1839a60d4c7"}],
                           "recovered_stops": ["stop_00112233445566aa"]},
                     account_now="sacc_e1839a60d4c7")
        self.assertEqual(got, want)

    def test_the_heartbeat_fixtures_name_the_capability_and_fit_the_bounds(self):
        for name in ("heartbeat.json", "heartbeat.codex.json", "heartbeat.session_account.json",
                     "heartbeat.stop_open.json"):
            body = fixture(name)
            self.assertIn(crs.CAPABILITY, body["capabilities"])
            row, why = health_command.validate(body["health"])
            self.assertEqual((row and {**row, "recovery": body["health"]["recovery"]}, why), (body["health"], None),
                             f"{name}: the broker refuses a heartbeat without the whole health row")
            self.assertEqual(crs.coerce(body["health"]["recovery"]), body["health"]["recovery"])
            self.assertLessEqual(len(json.dumps(body["health"]["recovery"])), crs.MAX_BYTES)

    def test_the_action_fixture_is_a_click_the_hitl_wire_parses_and_the_allowlist_admits(self):
        body = fixture("action.json")
        reply = ActionReply.from_wire(body[REPLY_FIELD])
        self.assertEqual(crs.parse_action_id(reply.action_id), ("switch_model", "o4b876be2aaa6"))
        for ok in ("retry_now", "restart_core", "escape_prompt", "refresh_options", "switch_model:o4a94f8c4f90b",
                   "switch_runtime:codex"):
            self.assertIsNotNone(crs.parse_action_id(ok), ok)
        for bad in ("switch_model:", "switch_model:sonnet; rm", "switch_model:Opus", "switch_model:haiku", "switch_model:sonnet-5-1m-context",
                    "switch_model:o4a94f8c4f90b\n", "switch_runtime:agy",
                    "restart", "", None, 3):
            self.assertIsNone(crs.parse_action_id(bad), bad)

    def test_the_allowlist_admits_only_what_the_runtime_carries_out(self):
        self.assertEqual(crs.parse_action_id("switch_runtime:codex", "claude"), ("switch_runtime", "codex"))
        self.assertIsNone(crs.parse_action_id("switch_runtime:claude", "claude"), "not a switch to itself")
        for bad in ("switch_model:sonnet", "retry_now"):
            self.assertIsNone(crs.parse_action_id(bad, "codex"), bad)
        self.assertEqual(crs.parse_action_id("switch_runtime:claude", "codex"), ("switch_runtime", "claude"))
        self.assertIsNone(crs.parse_action_id("retry_now", "agy"), "an unknown runtime gets the neutral set")
        self.assertEqual(crs.parse_action_id("restart_core", "agy"), ("restart_core", None))

    def test_no_fixture_carries_a_secret_or_an_account_identity(self):
        """Security (5): the wire carries an opaque account id at most; no token, path or address."""
        import re
        for path in sorted(FIXTURES.glob("*.json")):
            strings = []

            def walk(node):
                if isinstance(node, dict):
                    for k, v in node.items():
                        strings.append(k)
                        walk(v)
                elif isinstance(node, list):
                    for v in node:
                        walk(v)
                elif isinstance(node, str):
                    strings.append(node)
            walk(json.loads(path.read_text()))
            for text in strings:
                self.assertIsNone(re.search(r"@|\bsk-|token|secret|password|/Users/|/home/|https?://", text, re.I),
                                  f"{path.name}: {text!r}")
            rec = json.loads(path.read_text()).get("health", {}).get("recovery")
            if rec and "account" in rec:
                self.assertRegex(rec["account"], r"^acct_[0-9a-f]{6}$")

    def test_a_click_id_is_matched_whole_and_its_argument_comes_from_a_host_list(self):
        """Security (2): no free text survives the allowlist; every argument is one of the host's own."""
        for bad in ("retry_now\n", "retry_now ", " retry_now", "retry_now;id", "switch_model:sonnet\nrm",
                    "switch_model:SONNET", "switch_runtime:codex/../x", "switch_account:me@example.com",
                    "switch_account:acct_3f9a2b; rm -rf ~"):
            self.assertIsNone(crs.parse_action_id(bad, "claude", ("acct_3f9a2b",)), repr(bad))
        self.assertIsNone(crs.parse_action_id("switch_account:acct_3f9a2b"), "no stored list, no account switch")
        self.assertEqual(crs.parse_action_id("switch_account:acct_3f9a2b", "claude", ("acct_3f9a2b",)),
                         ("switch_account", "acct_3f9a2b"))
        self.assertIsNone(crs.parse_action_id("switch_account:acct_3f9a2b", "codex", ("acct_3f9a2b",)))
        self.assertEqual(crs.STEP_UP_ACTIONS, frozenset({"switch_account"}))

    def test_a_step_up_action_is_never_offered_in_the_record(self):
        rec = crs.coerce({"v": 1, "state": "paused_limit", "actions": ["switch_account", "retry_now"]})
        self.assertEqual(rec["actions"], ["retry_now"])

    def test_the_receipt_fixture_uses_the_shared_vocabulary(self):
        for name in ("receipt.tap.json", "receipt.pending.json"):  # the shapes written today
            with self.subTest(fixture=name):
                today = fixture(name)
                self.assertIn(today["outcome"], crs.RECEIPT_OUTCOMES)
                self.assertIsNotNone(crs.parse_action_id(today["action_id"]))
                self.assertIn(today["recovery"]["state"], crs.STATES)
                self.assertIsInstance(today["tap_revision"], int)
        body = fixture("receipt.json")
        self.assertIn(body["outcome"], crs.RECEIPT_OUTCOMES)
        self.assertIsNotNone(crs.parse_action_id(body["action_id"]))
        self.assertIn(body["recovery"]["state"], crs.STATES)
        self.assertEqual(body["incident"], fixture("heartbeat.json")["health"]["recovery"]["incident"])
        self.assertEqual(body["hitl_id"], fixture("action.json")[REPLY_FIELD]["hitl_id"])


if __name__ == "__main__":
    unittest.main()
