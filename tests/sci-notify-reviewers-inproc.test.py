#!/usr/bin/env python3
"""In-process cover for notify_reviewers' ledger, actor-map and widen gate.

The sibling suite drives the script as a SUBPROCESS, which exercises the CLI
but is invisible to coverage — the gate saw 5.8% on this file while every
behaviour was tested. These call the functions directly.

Run: python3 tests/sci-notify-reviewers-inproc.test.py   (stdlib only)
"""
import contextlib
import datetime
import importlib.util
import io
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = (Path(__file__).resolve().parent.parent / "skills"
          / "collaboration-intelligence" / "scripts" / "notify_reviewers.py")


def _load():
    spec = importlib.util.spec_from_file_location("_nr_inproc", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # A repo with no CODEOWNERS; the gate's own suite is notify-reviewers-codeowners.
    mod.codeowner_gate = lambda *a, **k: (True, [])
    return mod


def _iso(minutes_ago):
    t = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=minutes_ago)
    return t.isoformat().replace("+00:00", "Z")


class ActorMap(unittest.TestCase):
    """One human can hold several roster keys; the map must fold a whole
    connected component, not one hop."""

    def setUp(self):
        self.mod = _load()

    def test_a_chain_folds_to_one_actor(self):
        # a<->b and c->b: following one hop sends c to `b` and lists a human twice.
        roster = {"a": {"same_actor_as": "b"}, "b": {"same_actor_as": "a"},
                  "c": {"same_actor_as": "b"}}
        m = self.mod._actor_map(roster)
        self.assertEqual(len({m["a"], m["b"], m["c"]}), 1)

    def test_disjoint_pairs_stay_disjoint(self):
        roster = {"a": {"same_actor_as": "b"}, "b": {"same_actor_as": "a"},
                  "x": {"same_actor_as": "y"}, "y": {"same_actor_as": "x"}}
        m = self.mod._actor_map(roster)
        self.assertNotEqual(m["a"], m["x"])

    def test_a_dangling_reference_does_not_crash(self):
        m = self.mod._actor_map({"a": {"same_actor_as": "ghost"}})
        self.assertEqual(m["a"], m["ghost"])

    def test_underscore_keys_and_non_dicts_are_skipped(self):
        m = self.mod._actor_map({"_meta": {"same_actor_as": "a"}, "note": "text",
                                 "a": {}})
        self.assertNotIn("_meta", m)
        self.assertIn("a", m)

    def test_an_unlinked_key_is_its_own_actor(self):
        self.assertEqual(self.mod._actor_map({"solo": {}})["solo"], "solo")


class Ledger(unittest.TestCase):
    def setUp(self):
        self.mod = _load()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _at(self, root):
        return patch.object(self.mod, "ledger_path",
                            return_value=Path(root) / "state" / "review-asks.jsonl")

    def test_ledger_path_hangs_off_the_resolved_workspace(self):
        with patch.dict("sys.modules"):
            p = self.mod.ledger_path()
        self.assertEqual(p.name, "review-asks.jsonl")
        self.assertEqual(p.parent.name, "state")

    def test_an_ask_is_recorded_and_readable(self):
        with self._at(self.tmp.name):
            n = self.mod.record_asks(
                "see https://github.com/o/r/pull/42", "rui")
            self.assertEqual(n, 1)
            rows = [json.loads(x) for x in
                    self.mod.ledger_path().read_text().splitlines() if x.strip()]
        self.assertEqual(rows[0]["reviewer"], "rui")
        self.assertEqual(str(rows[0]["pr"]), "42")

    def test_a_message_naming_no_PR_records_nothing(self):
        with self._at(self.tmp.name):
            self.assertEqual(self.mod.record_asks("no link here", "rui"), 0)

    def test_zero_is_returned_ONLY_when_no_PR_URL_matched(self):
        # main() names this cause in its warning, so a future early `return 0`
        # would make that message assert something false while tests still pass.
        cases = [
            ("https://github.com/o/r/pull/1", 1),
            ("https://github.com/o/r/pull/1 https://github.com/o/r/pull/2", 2),
            # Reaches a dedup branch: the SAME pr twice, so findall > len(refs).
            ("https://github.com/o/r/pull/1 again https://github.com/o/r/pull/1", 1),
            ("self-ask https://github.com/o/r/pull/1 cc @me", 1),
            ("https://github.com/o/r/pull/1/files", 1),
            ("[#1](https://github.com/o/r/pull/1)", 1),
            ("o/r#1", 0),
            ("#1", 0),
            ("https://api.github.com/repos/o/r/pulls/1", 0),
            ("no link here", 0),
            ("", 0),
        ]
        for msg, want in cases:
            with self._at(self.tmp.name):
                got = self.mod.record_asks(msg, "rui")
            matched = self.mod._PR_URL.search(msg) is not None
            self.assertEqual(got, want, msg)
            self.assertEqual(got == 0, not matched, f"0-iff-no-match broken for {msg!r}")

    def test_two_PRs_in_one_message_record_both(self):
        msg = ("https://github.com/o/r/pull/1 and "
               "https://github.com/o/r/pull/2")
        with self._at(self.tmp.name):
            self.assertEqual(self.mod.record_asks(msg, "rui"), 2)


class WidenGate(unittest.TestCase):
    """Refuse re-asking the SAME non-responders; never refuse a genuine widen."""

    def setUp(self):
        self.mod = _load()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ledger = Path(self.tmp.name) / "review-asks.jsonl"
        self.roster = {"rui": {}, "mark": {}, "qingyun": {}}

    def _seed(self, rows):
        self.ledger.write_text("".join(json.dumps(r) + "\n" for r in rows))

    def _ask(self, targets, msg="https://github.com/o/r/pull/7"):
        with patch.object(self.mod, "ledger_path", return_value=self.ledger):
            return self.mod._stale_repeat_ask(msg, targets, self.roster)

    def test_no_PR_in_the_message_never_refuses(self):
        self.assertFalse(self._ask([{"name": "rui"}], "no link")[0])

    def test_an_absent_ledger_never_refuses(self):
        self.assertFalse(self._ask([{"name": "rui"}])[0])

    def test_a_fresh_ask_is_not_stale(self):
        self._seed([{"repo": "o/r", "pr": "7", "reviewer": "rui", "ts": _iso(5)}])
        self.assertFalse(self._ask([{"name": "rui"}])[0])

    def test_an_old_ask_to_the_same_name_refuses(self):
        self._seed([{"repo": "o/r", "pr": "7", "reviewer": "rui", "ts": _iso(90)}])
        refuse, why = self._ask([{"name": "rui"}])
        self.assertTrue(refuse)
        self.assertIn("already asked", why)

    def test_the_refusal_does_not_assert_review_state(self):
        # It reads the ledger only; claiming "none has reviewed" was false while
        # an APPROVED review was in.
        self._seed([{"repo": "o/r", "pr": "7", "reviewer": "rui", "ts": _iso(90)}])
        why = self._ask([{"name": "rui"}])[1]
        self.assertNotIn("none has reviewed", why)
        self.assertIn("review state not", why)

    def test_one_NEW_name_makes_it_a_widen_not_a_repeat(self):
        self._seed([{"repo": "o/r", "pr": "7", "reviewer": "rui", "ts": _iso(90)}])
        self.assertFalse(self._ask([{"name": "rui"}, {"name": "mark"}])[0])

    def test_the_unasked_list_names_who_is_left(self):
        self._seed([{"repo": "o/r", "pr": "7", "reviewer": "rui", "ts": _iso(90)}])
        why = self._ask([{"name": "rui"}])[1]
        self.assertIn("mark", why)
        self.assertIn("qingyun", why)

    def test_a_different_PR_in_the_ledger_is_not_this_PR(self):
        self._seed([{"repo": "o/r", "pr": "999", "reviewer": "rui", "ts": _iso(90)}])
        self.assertFalse(self._ask([{"name": "rui"}])[0])

    def test_a_corrupt_ledger_line_is_skipped_not_fatal(self):
        self.ledger.write_text("not json\n" + json.dumps(
            {"repo": "o/r", "pr": "7", "reviewer": "rui", "ts": _iso(90)}) + "\n")
        self.assertTrue(self._ask([{"name": "rui"}])[0])

    def test_keweichen_is_never_offered_as_the_widen_target(self):
        self.roster["keweichen"] = {}
        self._seed([{"repo": "o/r", "pr": "7", "reviewer": "rui", "ts": _iso(90)}])
        self.assertNotIn("keweichen", self._ask([{"name": "rui"}])[1])

    def test_two_keys_for_one_human_are_offered_once(self):
        self.roster = {"rui": {}, "jsun": {"same_actor_as": "johnm"},
                       "johnm": {"same_actor_as": "jsun"}}
        self._seed([{"repo": "o/r", "pr": "7", "reviewer": "rui", "ts": _iso(90)}])
        why = self._ask([{"name": "rui"}])[1]
        self.assertEqual(sum(w in why for w in ("jsun", "johnm")), 1)


class MainInProcess(unittest.TestCase):
    """main()'s refusal ORDER and exit codes, called directly — the subprocess
    suite proves the same behaviour but is invisible to the coverage gate."""

    GOOD = {"rui": {"human": "@rui:x", "stand": "@sutando-rui:x",
                    "room": "!triage:x", "allowlisted": True},
            "mark": {"human": "@mark:x", "stand": "@mark-stand:x",
                     "room": "!triage:x", "allowlisted": True}}

    def setUp(self):
        self.mod = _load()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _run(self, argv, roster=None, members_ok=True):
        led = Path(self.tmp.name) / "l.jsonl"
        ok = json.dumps({"ok": True, "members": [
            {"user_id": "@sutando-rui:x"}, {"user_id": "@mark-stand:x"}]})
        sent = json.dumps({"ok": True, "event_id": "$e"})

        def fake_run(cmd, *a, **k):
            out = ok if "members" in cmd else sent
            return type("R", (), {"stdout": out, "stderr": "", "returncode": 0})()

        with patch.object(self.mod, "load_roster",
                          return_value=roster if roster is not None else self.GOOD), \
             patch.object(self.mod, "ledger_path", return_value=led), \
             patch.object(self.mod.subprocess, "run", side_effect=fake_run), \
             patch("sys.argv", ["notify_reviewers.py"] + argv):
            return self.mod.main()

    M = ["--message", "re-review https://github.com/o/r/pull/7"]

    def test_unknown_name_exits_2_not_the_count_code(self):
        # The specific cause must survive the >=2 gate: 5 sends the caller to
        # add a reviewer when the real problem is a typo.
        self.assertEqual(self._run(["--reviewers", "ghost", "--send"] + self.M), 2)

    def test_human_only_entry_exits_3(self):
        r = {"kim": {"human": "@kim:x", "room": "!r:x"}}
        self.assertEqual(self._run(["--reviewers", "kim", "--send"] + self.M, r), 3)

    def test_off_allowlist_exits_4(self):
        r = {"mini": {"stand": "@mini:x", "room": "!r:x", "allowlisted": False}}
        self.assertEqual(self._run(["--reviewers", "mini", "--send"] + self.M, r), 4)

    def test_one_reviewer_on_a_real_send_exits_5(self):
        self.assertEqual(self._run(["--reviewers", "rui", "--send"] + self.M), 5)

    def test_plan_mode_is_exempt_from_the_count_gate(self):
        # Nothing is sent, so one reviewer cannot strand a PR.
        self.assertEqual(self._run(["--reviewers", "rui"] + self.M), 0)

    def test_allow_single_permits_a_one_reviewer_send(self):
        self.assertEqual(
            self._run(["--reviewers", "rui", "--send",
                       "--allow-single", "reason"] + self.M), 0)

    def test_two_reviewers_send_cleanly(self):
        self.assertEqual(self._run(["--reviewers", "rui,mark", "--send"] + self.M), 0)

    def test_a_repeat_ask_after_the_window_exits_6(self):
        led = Path(self.tmp.name) / "l.jsonl"
        led.write_text("".join(json.dumps(
            {"repo": "o/r", "pr": "7", "reviewer": n, "ts": _iso(90)}) + "\n"
            for n in ("rui", "mark")))
        self.assertEqual(self._run(["--reviewers", "rui,mark", "--send"] + self.M), 6)

    def test_widen_override_defeats_the_repeat_gate(self):
        led = Path(self.tmp.name) / "l.jsonl"
        led.write_text("".join(json.dumps(
            {"repo": "o/r", "pr": "7", "reviewer": n, "ts": _iso(90)}) + "\n"
            for n in ("rui", "mark")))
        self.assertEqual(
            self._run(["--reviewers", "rui,mark", "--send",
                       "--widen-override", "reason"] + self.M), 0)


class Interactions(unittest.TestCase):
    """An ask carries a fresh interaction id, and one correlation record per PR it names."""

    GOOD = MainInProcess.GOOD

    def setUp(self):
        self.mod = _load()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.led = Path(self.tmp.name) / "review-asks.jsonl"
        self.sent = []

    def _run(self, argv):
        members = json.dumps({"ok": True, "members": [{"user_id": "@sutando-rui:x"}, {"user_id": "@mark-stand:x"}]})

        def fake_run(cmd, *a, **k):
            if len(cmd) > 4 and cmd[2] == "mention":
                self.sent.append(cmd)
            out = members if "members" in cmd else json.dumps({"ok": True, "event_id": "$ev"})
            return type("R", (), {"stdout": out, "stderr": "", "returncode": 0})()
        with patch.object(self.mod, "load_roster", return_value=self.GOOD), \
             patch.object(self.mod, "ledger_path", return_value=self.led), \
             patch.object(self.mod.subprocess, "run", side_effect=fake_run), \
             patch("sys.argv", ["notify_reviewers.py"] + argv):
            return self.mod.main()

    def _records(self):
        log = self.mod._correlation()
        return log.read("interaction", path=self.led.with_name(log.LOG_NAME))

    def test_each_reviewer_gets_its_own_id_cited_in_the_ask_and_recorded(self):
        msg = "review https://github.com/o/r/pull/7 and https://github.com/o/r/pull/9"
        self.assertEqual(self._run(["--reviewers", "rui,mark", "--send", "--task", "task-abc123",
                                    "--pr", "https://github.com/o/r/pull/7",
                                    "--pr", "https://github.com/o/r/pull/9",
                                    "--message", msg]), 0)
        ids = [re.search(r"Interaction-Id: (ix_[0-9a-f]{12})$", cmd[4]).group(1) for cmd in self.sent]
        self.assertEqual(len(set(ids)), 2, "one id per reviewer")
        recs = self._records()
        self.assertEqual(len(recs), 4, "one record per (reviewer, PR)")
        self.assertEqual({(r["interaction_id"], r["object"]) for r in recs},
                         {(i, o) for i in ids for o in ("o/r#7", "o/r#9")})
        r = recs[0]
        self.assertEqual((r["task_id"], r["counterpart_kind"], r["counterpart_scope"], r["room_id"],
                          r["room_kind"], r["channel"], r["event_id"]),
                         ("task-abc123", "agent", "unknown", "!triage:x", "unknown", "room", "$ev"))
        self.assertIn(r["counterpart"], ("@sutando-rui:x", "@mark-stand:x"))
        self.assertNotIn("rui", {k for rec in recs for k in rec}, "ids only, no names as keys")
        rows = [json.loads(x) for x in self.led.read_text().splitlines()]
        self.assertEqual({row["interaction_id"] for row in rows}, set(ids), "the asks ledger carries it too")

    def test_a_task_that_is_not_a_task_id_is_refused_before_anything_is_sent(self):
        for bad in ("@chi:s.space", "!room:s.space", "Chi Wang"):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(self._run(["--reviewers", "rui,mark", "--send", "--task", bad,
                                            "--message", "review https://github.com/o/r/pull/7"]), 7)
            self.assertIn("is not a task id", err.getvalue())
        self.assertEqual(self.sent, [])
        self.assertEqual(self._records(), [])

    def test_an_ask_without_a_task_says_so_and_records_no_task(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), patch.dict(os.environ, {"SUTANDO_TASK_ID": "task-from-env"}):
            self.assertEqual(self._run(["--reviewers", "rui,mark", "--send",
                                        "--message", "review https://github.com/o/r/pull/7"]), 0)
        self.assertIn("no --task", err.getvalue())
        recs = self._records()
        self.assertEqual(len(recs), 2)
        self.assertTrue(all("task_id" not in r for r in recs), "the link is explicit; the env is not read")

    def test_a_notice_carries_no_id_and_records_nothing(self):
        self.assertEqual(self._run(["--reviewers", "rui,mark", "--send", "--kind", "notice",
                                    "--message", "fyi https://github.com/o/r/pull/7"]), 0)
        self.assertTrue(all("Interaction-Id" not in cmd[4] for cmd in self.sent))
        self.assertEqual(self._records(), [])

    def test_plan_mode_shows_the_id_and_records_nothing(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self._run(["--reviewers", "rui,mark", "--message",
                                        "review https://github.com/o/r/pull/7"]), 0)
        self.assertRegex(out.getvalue(), r"Interaction-Id: ix_[0-9a-f]{12}")
        self.assertEqual(self._records(), [])

    def test_without_the_engine_src_the_ask_goes_out_unchanged(self):
        with patch.object(self.mod, "_correlation", return_value=None):
            self.assertEqual(self._run(["--reviewers", "rui,mark", "--send",
                                        "--message", "review https://github.com/o/r/pull/7"]), 0)
            self.assertEqual(self.mod.record_interactions("https://github.com/o/r/pull/7",
                                                          {"stand": "@s:x"}, "ix_0123456789ab", "", ""), 0)
        self.assertTrue(all("Interaction-Id" not in cmd[4] for cmd in self.sent))

    def test_the_import_falls_back_to_none(self):
        with patch.dict(sys.modules, {"correlation_log": None}):
            self.assertIsNone(self.mod._correlation())


class FailurePaths(unittest.TestCase):
    """The error branches. rui's blocker on this PR was that one raising target
    must not drop the rest of the batch, and a lost ledger write must be loud."""

    GOOD = MainInProcess.GOOD

    def setUp(self):
        self.mod = _load()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.led = Path(self.tmp.name) / "l.jsonl"

    def _run(self, argv, send_effect=None, record_effect=None):
        ok = json.dumps({"ok": True, "members": [
            {"user_id": "@sutando-rui:x"}, {"user_id": "@mark-stand:x"}]})
        sent = json.dumps({"ok": True, "event_id": "$e"})
        calls = {"n": 0}

        def fake_run(cmd, *a, **k):
            if "members" in cmd:
                return type("R", (), {"stdout": ok, "stderr": "", "returncode": 0})()
            # Identity and capability probes, like `members` above: not sends,
            # so a proxy whose subject is send attempts must not count them.
            if any("collaborators" in str(x) for x in cmd):
                return type("R", (), {"stdout": "write", "stderr": "", "returncode": 0})()
            if any(str(x).startswith("users/") for x in cmd):
                login = next(str(x)[6:] for x in cmd if str(x).startswith("users/"))
                return type("R", (), {"stdout": login, "stderr": "", "returncode": 0})()
            calls["n"] += 1
            if send_effect and calls["n"] == 1:
                raise send_effect
            return type("R", (), {"stdout": sent, "stderr": "", "returncode": 0})()

        ctx = [patch.object(self.mod, "load_roster", return_value=self.GOOD),
               patch.object(self.mod, "ledger_path", return_value=self.led),
               patch.object(self.mod.subprocess, "run", side_effect=fake_run),
               patch("sys.argv", ["notify_reviewers.py"] + argv)]
        if record_effect:
            ctx.append(patch.object(self.mod, "record_asks", side_effect=record_effect))
        for c in ctx:
            c.start()
        try:
            return self.mod.main(), calls["n"]
        finally:
            for c in reversed(ctx):
                c.stop()

    M = ["--message", "re-review https://github.com/o/r/pull/7"]
    ARGS = ["--reviewers", "rui,mark", "--send"]

    def test_a_timeout_on_one_target_still_sends_the_other(self):
        rc, sends = self._run(self.ARGS + self.M,
                              send_effect=self.mod.subprocess.TimeoutExpired("x", 60))
        self.assertEqual(sends, 2)     # the second target was still attempted
        self.assertEqual(rc, 10)       # and it is not called a failure: it may have arrived

    def _rooms(self, *payloads):
        """room_ops read, one payload after the other (the last stays); None is a room that can't be read."""
        answers = list(payloads)
        return patch.object(self.mod, "_room_ops_json",
                            side_effect=lambda *a: ((answers.pop(0) if len(answers) > 1 else answers[0]), ""))

    @staticmethod
    def _messages(*rows):
        return {"messages": [{"event_id": f"$e{i}", "ts": _iso(ago), "body": body} for i, (ago, body) in enumerate(rows)]}

    def _asked(self):
        return [json.loads(x)["reviewer"] for x in self.led.read_text().splitlines()] if self.led.exists() else []

    def _unsure(self):
        self._run(self.ARGS + self.M, send_effect=self.mod.subprocess.TimeoutExpired("x", 60))
        with patch.object(self.mod, "ledger_path", return_value=self.led):
            return self.mod._maybe_asks()

    def test_an_unsure_ask_is_settled_only_by_a_read_that_reaches_past_it(self):
        (row,) = self._unsure()
        self.assertEqual((row["reviewer"], row["refs"], self._asked()), ("rui", [["o/r", 7]], ["mark"]))
        body = f"x\n\nInteraction-Id: {row['interaction_id']}"
        newer, older = [(-1, "newer")] * 3, (30, "older")
        for name, reads, asked, left in (("only newer messages", [self._messages(*newer)], False, 1), ("unread", [None], False, 1),
                                         ("not there", [self._messages(*newer, older)], False, 0),
                                         ("further back", [self._messages(*newer), self._messages(*newer, (0, body), older)], True, 0)):
            with self.subTest(name), patch.object(self.mod, "ledger_path", return_value=self.led), self._rooms(*reads):
                self.led.unlink(missing_ok=True)
                self.mod._save_maybe([row])
                self.mod.settle_maybe()
                self.assertEqual((self._asked(), len(self.mod._maybe_asks())), (["rui"] * asked, left))
                if asked:
                    self.assertEqual(json.loads(self.led.read_text())["ts"], row["ts"])

    def test_after_a_day_without_a_look_it_is_not_called_absent(self):
        (row,) = self._unsure()
        err = io.StringIO()
        with patch.object(self.mod, "ledger_path", return_value=self.led), self._rooms(None), contextlib.redirect_stderr(err):
            self.mod._save_maybe([{**row, "ts": "2020-01-01T00:00:00Z"}])
            self.mod.settle_maybe()
            self.assertEqual(self.mod._maybe_asks(), [])
        self.assertIn("could not be checked", err.getvalue())
        self.assertNotIn("is not in the room", err.getvalue())

    def test_a_reviewer_with_an_open_ask_is_not_asked_again_about_the_same_pr(self):
        self._unsure()
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self._rooms(None):
            rc, sends = self._run(["--reviewers", "rui", "--allow-single", "x", "--send"] + self.M)
            self.assertEqual((rc, sends), (10, 0), err.getvalue())
            self.assertIn("rui: not asked again: the ask of ", err.getvalue())
            other = ["--message", "review https://github.com/o/r/pull/8"]
            self.assertEqual(self._run(["--reviewers", "rui", "--allow-single", "x", "--send"] + other)[1], 1, "another PR")
            again = ["--reviewers", "rui", "--allow-single", "x", "--send", "--widen-override", "he said nothing came"]
            self.assertEqual(self._run(again + self.M)[1], 1, "asked for on purpose")

    def test_a_row_another_run_settled_meanwhile_is_left_alone(self):
        (row,) = self._unsure()
        self.led.unlink()

        def other_run_first(_row):
            self.mod._save_maybe([])
            return "$e", True
        with patch.object(self.mod, "ledger_path", return_value=self.led), patch.object(self.mod, "_ask_in_room", other_run_first):
            self.mod.settle_maybe()
        self.assertEqual(self._asked(), [])

    def test_a_list_of_unsure_asks_that_cannot_be_used_is_said_and_stops_nothing(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), patch.object(self.mod, "settle_maybe", side_effect=OSError("x")), \
                patch.object(self.mod, "_maybe_asks", side_effect=ImportError("x")), \
                patch.object(self.mod, "record_maybe", side_effect=OSError("disk full")):
            rc, sends = self._run(self.ARGS + self.M, send_effect=self.mod.subprocess.TimeoutExpired("x", 60))
        self.assertEqual((rc, sends), (10, 2))
        self.assertIn("were not looked up (OSError)", err.getvalue())
        self.assertIn("that is not recorded (OSError)", err.getvalue())

    def test_a_row_that_was_recorded_is_gone_even_if_the_next_one_breaks(self):
        (row,) = self._unsure()
        self.led.unlink()
        rows = [row, {**row, "reviewer": "ann", "interaction_id": "ix-2"}]
        found = self._messages(*((0, f"Interaction-Id: {r['interaction_id']}") for r in rows))
        real = self.mod.record_asks

        def breaks(message, reviewer, *a, **k):
            if reviewer == "ann":
                raise OSError("disk full")
            return real(message, reviewer, *a, **k)
        with patch.object(self.mod, "ledger_path", return_value=self.led), self._rooms(found):
            self.mod._save_maybe(rows)
            with patch.object(self.mod, "record_asks", breaks), self.assertRaises(OSError):
                self.mod.settle_maybe()
            self.mod.settle_maybe()
        self.assertEqual(self._asked(), ["rui", "ann"])

    def test_an_OSError_on_one_target_still_sends_the_other(self):
        rc, sends = self._run(self.ARGS + self.M, send_effect=OSError("no exec"))
        self.assertEqual(sends, 2)
        self.assertNotEqual(rc, 0)

    def test_a_lost_ledger_write_is_loud_but_not_fatal_to_the_batch(self):
        # The ask is already delivered when record_asks raises; aborting would
        # neither un-send it nor record it.
        rc, sends = self._run(self.ARGS + self.M, record_effect=OSError("read-only"))
        self.assertEqual(sends, 2)
        self.assertNotEqual(rc, 0)

    def test_a_delivered_ask_that_records_NOTHING_is_loud(self):
        # Ask delivered, ledger empty -- the OSError case reached by a return
        # value. Silent before the fix; measured on ag2space-backend#872.
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc, sends = self._run(self.ARGS + self.M,
                                  record_effect=lambda *a, **k: 0)
        self.assertEqual(sends, 2)
        self.assertIn("nothing recorded", err.getvalue())
        self.assertEqual(rc, 0)                 # a PR-less ask is not a failure

    def test_an_unreadable_ledger_does_not_refuse_the_ask(self):
        with patch.object(self.mod, "ledger_path", return_value=self.led), \
             patch.object(Path, "read_text", side_effect=OSError("boom")):
            refuse, _ = self.mod._stale_repeat_ask(
                "https://github.com/o/r/pull/7", [{"name": "rui"}], {"rui": {}})
        self.assertFalse(refuse)       # fails OPEN: a notifier must not block on its own bug

    def test_an_unparseable_timestamp_does_not_refuse_the_ask(self):
        self.led.write_text(json.dumps(
            {"repo": "o/r", "pr": "7", "reviewer": "rui", "ts": "not-a-date"}) + "\n")
        with patch.object(self.mod, "ledger_path", return_value=self.led):
            refuse, _ = self.mod._stale_repeat_ask(
                "https://github.com/o/r/pull/7", [{"name": "rui"}], {"rui": {}})
        self.assertFalse(refuse)


class ResolveDedupesOneActor(unittest.TestCase):
    """Two roster keys for one person must not satisfy the two-reviewer gate."""

    ROSTER = {
        "alice": {"stand": "@a:x", "room": "!r"},
        "bob": {"stand": "@a:x", "room": "!r"},              # same stand, no link
        "carol": {"stand": "@c:x", "room": "!r"},
        "dave": {"stand": "@d:x", "room": "!r", "same_actor_as": "erin"},
        "erin": {"stand": "@e:x", "room": "!r", "same_actor_as": "dave"},
    }

    def names(self, *keys):
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            targets, _ = _load().resolve(list(keys), self.ROSTER)
        return sorted(t["name"] for t in targets), buf.getvalue()

    def test_two_keys_sharing_a_stand_count_once(self):
        got, err = self.names("alice", "bob", "carol")
        self.assertEqual(got, ["alice", "carol"])
        self.assertIn("DUPLICATE 'bob'", err)

    def test_two_keys_linked_by_same_actor_as_count_once(self):
        # Distinct stands, one human — the link is the only signal.
        got, err = self.names("dave", "erin", "carol")
        self.assertEqual(got, ["carol", "dave"])
        self.assertIn("DUPLICATE 'erin'", err)

    def test_distinct_people_are_not_deduped(self):
        # Control: without this the assertions above pass on a resolve() that
        # simply drops every second name.
        got, err = self.names("alice", "carol")
        self.assertEqual(got, ["alice", "carol"])
        self.assertNotIn("DUPLICATE", err)

    def test_an_mxid_shaped_roster_key_does_not_alias_a_stand(self):
        # A flat keyspace lets a roster key collide with someone else's stand,
        # and a false DUPLICATE drops a real second reviewer with no error.
        roster = {"@shared:x": {"stand": "@a-stand:x", "room": "!r"},
                  "bob": {"stand": "@shared:x", "room": "!r"}}
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            targets, _ = _load().resolve(["@shared:x", "bob"], roster)
        self.assertEqual(sorted(t["name"] for t in targets), ["@shared:x", "bob"])
        self.assertNotIn("DUPLICATE", buf.getvalue())

    def test_the_refusal_names_who_already_covers_the_slot(self):
        # "already addressed" and "unreachable" need different follow-ups.
        _, err = self.names("alice", "bob")
        self.assertIn("same person as 'alice'", err)


class GateCapabilityFiltersBeforeTheCountGate(unittest.TestCase):
    """A read-only approval looks identical in the UI and discharges nothing."""

    ROSTER = {"alice": {"stand": "@a:x", "room": "!r"},
              "bob": {"stand": "@b:x", "room": "!r"}}
    MSG = "see https://github.com/o/r/pull/7"

    def _run(self, caps, argv_extra=()):
        m = _load()
        m.gate_capability = lambda repo, login: caps[login]
        # Stub the identity probe too: a test that needs the network can fail
        # for a reason it is not about.
        m._github_login = lambda name, roster: (name, "stubbed")
        m.load_roster = lambda: self.ROSTER
        m.stand_present_in_room = lambda t: (True, "2 members")
        buf = io.StringIO()
        argv = ["nr", "--reviewers", "alice,bob", "--kind", "ask",
                "--message", self.MSG, *argv_extra]
        with patch.object(sys, "argv", argv), contextlib.redirect_stderr(buf), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = m.main()
        return rc, buf.getvalue()

    def test_a_read_only_reviewer_is_dropped_and_the_count_gate_sees_it(self):
        rc, err = self._run({"alice": (False, "read"), "bob": (True, "write")},
                            ("--send",))
        self.assertIn("CANNOT GATE 'alice'", err)
        self.assertIn("REFUSED: 1 reviewer(s)", err)   # the gate saw the FILTERED list
        self.assertNotEqual(rc, 0)

    def test_two_write_tier_reviewers_are_not_filtered(self):
        # Control: without this the assertions above pass on a filter that
        # drops everyone.
        rc, err = self._run({"alice": (True, "write"), "bob": (True, "write")})
        self.assertNotIn("CANNOT GATE", err)
        self.assertNotIn("REFUSED", err)

    def test_an_undeterminable_capability_prints_but_does_not_refuse(self):
        # Refusing on absent would block every reviewer whose tier we cannot read.
        rc, err = self._run({"alice": (None, "unverified (gh rc=1)"),
                             "bob": (True, "write")})
        self.assertIn("gate capability unverified", err)
        self.assertNotIn("CANNOT GATE", err)


class GateCapabilityProbesAGitHubLogin(unittest.TestCase):
    """A roster key is not always a login; probing one that is not is a no-op."""

    ROSTER = {"stand-only": {"stand": "@s:x", "room": "!r",
                             "same_actor_as": "real-login"},
              "real-login": {"stand": "@r:x", "room": "!r",
                             "same_actor_as": "stand-only"},
              "plain": {"stand": "@p:x", "room": "!r"}}

    def _resolve(self, name, users):
        m = _load()
        m._is_github_user = lambda login: login in users
        return m._github_login(name, self.ROSTER)

    def test_a_stand_only_key_resolves_through_same_actor_as(self):
        login, why = self._resolve("stand-only", {"real-login"})
        self.assertEqual(login, "real-login")
        self.assertIn("same_actor_as", why)

    def test_a_key_that_is_a_login_is_used_directly(self):
        # Control: without this the mapping could rewrite every name.
        login, why = self._resolve("plain", {"plain"})
        self.assertEqual(login, "plain")
        self.assertNotIn("same_actor_as", why)

    def test_an_unresolvable_same_actor_as_is_KEPT_not_swapped_for_the_key(self):
        """Premise inverted deliberately: this used to expect the key back.

        `_is_github_user` cannot distinguish "no such user" from "the probe
        failed", so discarding owner-stated identity on a False routes the gate
        at whatever the key happens to be — a stranger, if the key collides.
        An unresolvable login now reaches `gate_capability`, which reports it
        unverified rather than certifying someone else.
        """
        login, why = self._resolve("stand-only", set())
        self.assertEqual(login, "real-login")
        self.assertIn("same_actor_as", why)

    def test_a_key_with_NO_roster_identity_still_reports_no_login(self):
        # The "no login found" branch is still reachable — it just needs a row
        # that states no identity at all, rather than one that fails to probe.
        login, why = self._resolve("bare-key", set())
        self.assertEqual(login, "bare-key")
        self.assertIn("no login found", why)


class GateCapabilityNamesTheRightReason(unittest.TestCase):
    """`read` is also the endpoint's answer for a non-collaborator."""

    def _cap(self, perm, is_collab):
        # The two calls differ only by URL, so the stub must too — keying both
        # on one return code makes the permission read fail as well.
        def run(cmd, **k):
            membership = not any("permission" in str(x) for x in cmd)
            rc = (0 if is_collab else 1) if membership else 0
            return type("R", (), {"stdout": "" if membership else perm,
                                  "stderr": "", "returncode": rc})()
        m = _load()
        m.subprocess = type("S", (), {"run": staticmethod(run),
                                      "TimeoutExpired": Exception})
        return m.gate_capability("o/r", "who")

    def test_a_non_collaborator_is_not_described_as_read_only(self):
        can, why = self._cap("read", is_collab=False)
        self.assertIs(can, False)
        self.assertEqual(why, "not a collaborator")

    def test_a_real_read_collaborator_keeps_its_permission_word(self):
        # Control: without this the reason collapses to one string for both.
        can, why = self._cap("read", is_collab=True)
        self.assertIs(can, False)
        self.assertEqual(why, "read")

    def test_write_is_unaffected_by_the_membership_probe(self):
        can, why = self._cap("write", is_collab=False)
        self.assertIs(can, True)
        self.assertEqual(why, "write")


class GateCapabilitySkipIsAnnounced(unittest.TestCase):
    """The one case the tool cannot check must not be the one it is silent about."""

    def test_a_message_without_a_pr_url_says_the_check_was_skipped(self):
        m = _load()
        m.load_roster = lambda: {"a": {"stand": "@a:x", "room": "!r"},
                                 "b": {"stand": "@b:x", "room": "!r"}}
        m.stand_present_in_room = lambda t: (True, "2 members")
        buf = io.StringIO()
        argv = ["nr", "--reviewers", "a,b", "--kind", "ask", "--message", "no url"]
        with patch.object(sys, "argv", argv), contextlib.redirect_stderr(buf), \
                contextlib.redirect_stdout(io.StringIO()):
            m.main()
        self.assertIn("gate capability NOT CHECKED", buf.getvalue())



class AskWithoutPrUrlMustNameItsRepo(unittest.TestCase):
    """A patch reviewed before it is a PR still lives in a repo the reviewer may not see."""

    def _run(self, argv_extra, caps=None, message="patch in room context"):
        m = _load()
        seen = []
        m.gate_capability = lambda repo, login: (seen.append(repo),
                                                 (caps or {}).get(login, (True, "write")))[1]
        m._github_login = lambda name, roster: (name, "stubbed")
        m.load_roster = lambda: {"a": {"stand": "@a:x", "room": "!r"},
                                 "b": {"stand": "@b:x", "room": "!r"}}
        m.stand_present_in_room = lambda t: (True, "2 members")
        ok = json.dumps({"ok": True, "event_id": "$e"})
        self.sent = []
        m.subprocess = type("S", (), {"run": staticmethod(lambda *a, **k: (
            self.sent.append(a), type("R", (), {"stdout": ok, "stderr": "",
                                                "returncode": 0})())[1]),
            "TimeoutExpired": Exception})
        m.record_asks = lambda *a, **k: 1
        m.record_interactions = lambda *a, **k: 0
        m._stale_repeat_ask = lambda *a, **k: (False, "")
        buf = io.StringIO()
        argv = ["nr", "--reviewers", "a,b", "--kind", "ask",
                "--message", message, *argv_extra]
        with patch.object(sys, "argv", argv), contextlib.redirect_stderr(buf), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = m.main()
        return rc, buf.getvalue(), seen

    def test_a_send_with_no_url_and_no_repo_is_refused(self):
        rc, err, seen = self._run(["--send"])
        self.assertEqual(rc, 7)
        self.assertIn("pass --repo OWNER/NAME", err)
        self.assertEqual(seen, [])
        self.assertNotIn("gate capability NOT CHECKED", err,
                         "the refusal replaces the warning on this path")

    def test_repo_flag_checks_access_and_drops_a_non_collaborator(self):
        rc, err, seen = self._run(["--send", "--repo", "o/private"],
                                  caps={"a": (False, "not a collaborator")})
        self.assertEqual(seen, ["o/private", "o/private"])
        self.assertIn("CANNOT GATE 'a': not a collaborator on o/private", err)
        self.assertNotEqual(rc, 0)
        self.assertFalse([c for c in self.sent if "@a:x" in str(c)],
                         "the non-collaborator must receive no send")

    def test_a_pr_url_in_the_message_wins_over_the_repo_flag(self):
        rc, err, seen = self._run(["--repo", "o/other"],
                                  message="see https://github.com/o/r/pull/7")
        self.assertEqual(seen, ["o/r", "o/r"])

    def test_no_repo_reason_lets_a_repo_free_ask_through_the_gate(self):
        rc, err, seen = self._run(["--send", "--no-repo", "design question, no code"])
        self.assertNotIn("pass --repo OWNER/NAME", err)
        self.assertEqual(seen, [])
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.sent), 2, "the explicit bypass must still send")

    def test_a_malformed_repo_flag_is_refused_before_any_probe_or_send(self):
        # A leading hyphen never gets here: argparse reads it as an option (rc 2).
        for bad in ("private", "o/private/extra", "o-/private", "o/", "/private"):
            rc, err, seen = self._run(["--send", "--repo", bad])
            self.assertEqual(rc, 7, bad)
            self.assertIn("is not OWNER/NAME", err)
            self.assertEqual(seen, [], bad)
            self.assertEqual(self.sent, [], bad)

    def test_a_repo_flag_whose_probe_cannot_answer_refuses_rather_than_sends(self):
        rc, err, seen = self._run(["--send", "--repo", "o/private"],
                                  caps={"a": (None, "unverified (gh rc=1)")})
        self.assertEqual(rc, 7)
        self.assertIn("REFUSED: the --repo given: gate capability unverified (gh rc=1)", err)
        # --no-repo alongside --repo still probes and refuses; the advice must say so.
        self.assertIn("drop --repo and pass --no-repo", err)
        self.assertEqual(self.sent, [], "an unchecked send is not a checked one")

    def test_a_valid_repo_flag_with_a_confirmed_probe_sends(self):
        rc, err, seen = self._run(["--send", "--repo", "o/private"])
        self.assertEqual(rc, 0, err)
        self.assertEqual(seen, ["o/private", "o/private"])
        self.assertEqual(len(self.sent), 2)

    def test_CONTROL_an_unanswerable_probe_on_a_pr_url_still_only_warns(self):
        rc, err, seen = self._run(["--send"], caps={"a": (None, "unverified (gh rc=1)")},
                                  message="see https://github.com/o/r/pull/7")
        self.assertEqual(rc, 0, err)
        self.assertIn("sending, but this is not a confirmation", err)
        self.assertEqual(len(self.sent), 2)

    def test_plan_mode_only_announces_the_skip(self):
        rc, err, seen = self._run([])
        self.assertIn("gate capability NOT CHECKED", err)
        self.assertNotIn("REFUSED: pass --repo", err)

class ProbeFailureDefaultsAreDeliberate(unittest.TestCase):
    """Every probe here can fail, and the three defaults disagree on purpose.

    Each probe feeds an assertion of a different polarity, and each default is
    the one that declines to assert: never refuse a reviewer, and never claim a
    relationship, on the strength of a probe that did not answer. Read as return
    values alone the trio looks inconsistent, which is why the direction is
    pinned here per probe rather than left to be re-derived.
    """

    @staticmethod
    def _raising(exc):
        return type("S", (), {"run": staticmethod(lambda *a, **k: (_ for _ in ()).throw(exc)),
                              "TimeoutExpired": Exception})

    def test_gate_capability_returns_unverified_when_the_probe_raises(self):
        m = _load()
        m.subprocess = self._raising(OSError("boom"))
        can, why = m.gate_capability("o/r", "who")
        # None, not False: a probe that did not run has not shown anyone unable
        # to approve, and main() prints on None while refusing on False.
        self.assertIsNone(can)
        self.assertIn("OSError", why)

    def test_gate_capability_returns_unverified_when_gh_exits_nonzero(self):
        m = _load()
        m.subprocess = type("S", (), {
            "run": staticmethod(lambda *a, **k: type("R", (), {
                "stdout": "", "stderr": "", "returncode": 4})()),
            "TimeoutExpired": Exception})
        can, why = m.gate_capability("o/r", "who")
        self.assertIsNone(can)
        self.assertIn("rc=4", why)

    def test_is_collaborator_defaults_to_TRUE_so_the_wording_stays_milder(self):
        m = _load()
        m.subprocess = self._raising(OSError("boom"))
        # True keeps the weaker word ("read"); False would assert an absent
        # relationship on no evidence — the bug 63d18d2c fixed, reversed.
        self.assertIs(m._is_collaborator("o/r", "who"), True)

    def test_is_github_user_defaults_to_FALSE_and_that_is_not_a_contradiction(self):
        m = _load()
        m.subprocess = self._raising(OSError("boom"))
        # Opposite literal, same rule: True would assert an unprobed key IS a
        # login. False degrades to "no login found", then to unverified.
        self.assertIs(m._is_github_user("who"), False)

    def test_the_two_defaults_compose_to_send_with_a_caveat_not_to_refuse(self):
        # The property that matters is not either literal but their composition:
        # with every probe failing, a reviewer is still notified.
        m = _load()
        m.subprocess = self._raising(OSError("boom"))
        login, _ = m._github_login("who", {"who": {"stand": "@w:x", "room": "!r"}})
        can, _ = m.gate_capability("o/r", login)
        self.assertIsNot(can, False)


class AliasProbeIsAnnounced(unittest.TestCase):
    """Probing under a different name than the one asked for must be visible."""

    def test_the_substituted_login_is_named_on_stderr(self):
        m = _load()
        m.load_roster = lambda: {
            "stand-only": {"stand": "@s:x", "room": "!r", "same_actor_as": "real-login"},
            "b": {"stand": "@b:x", "room": "!r"}}
        m.stand_present_in_room = lambda t: (True, "2 members")
        m._is_github_user = lambda login: login == "real-login"
        m.gate_capability = lambda repo, login: (True, "write")
        m.send_to_stand = lambda *a, **k: type("R", (), {
            "returncode": 0, "stdout": "ok", "stderr": ""})()
        m.record_asks = lambda *a, **k: 1
        m.record_interactions = lambda *a, **k: 0
        buf = io.StringIO()
        argv = ["nr", "--reviewers", "stand-only,b", "--kind", "ask",
                "--message", "please review https://github.com/o/r/pull/1"]
        with patch.object(sys, "argv", argv), contextlib.redirect_stderr(buf), \
                contextlib.redirect_stdout(io.StringIO()):
            m.main()
        err = buf.getvalue()
        self.assertIn("stand-only: probing GitHub as real-login", err)
        # Control: the reviewer whose key IS the login gets no such line, so the
        # assertion above cannot be satisfied by a message printed for everyone.
        self.assertNotIn("b: probing GitHub as", err)


if __name__ == "__main__":
    unittest.main(verbosity=1)
