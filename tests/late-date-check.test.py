#!/usr/bin/env python3
"""skills/late-date-check: one question before a late date goes out, and never a second one.

Covers the rule, the once-only record, and both real callers: src/result_publish.py and the
declared hook run as a command with a tool payload on stdin.

Run: python3 tests/late-date-check.test.py
"""
from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ, isolated_child_env  # noqa: E402

isolate_os_environ()

REPO = Path(__file__).resolve().parents[1]
SKILL = REPO / "skills" / "late-date-check"
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(SKILL / "scripts"))
sys.path.append(str(REPO / "skills" / "agent-room-ops"))

from zoneinfo import ZoneInfo  # noqa: E402

import late_date  # noqa: E402
import late_date_gate as gate  # noqa: E402
import room_ops  # noqa: E402

UTC = dt.timezone.utc
MONDAY = dt.datetime(2026, 3, 2, 17, 0, tzinfo=UTC)
TASK = "id: {tid}\nsource: ag2space\nchannel_id: !r:hs\nchannel_kind: room\naccess_tier: team\ntask: hi\n"
FAR = "You get the draft by January 1, 2099."


class Rule(unittest.TestCase):
    def late(self, text, now=MONDAY):
        return late_date.late(text, now)

    def test_a_date_for_work_is_found(self):
        for text in ("Please look by Wednesday noon.", "**You get the draft by tomorrow 9 AM.**",
                     "The review is due Friday.", "Could you read it by 8 PM today?",
                     "I post it no later than Mar 4, 5 PM."):
            with self.subTest(text=text):
                self.assertEqual(len(self.late(text)), 1)

    def test_a_near_time_a_past_time_and_no_time_are_not(self):
        for text in ("Done by 6:30 PM.", "Please look by 9 AM.", "I start it now.",
                     "Written by Monday Night Press.", "Sorted by date."):
            with self.subTest(text=text):
                self.assertEqual(self.late(text), [])

    def test_two_hours_is_the_edge_and_the_limit_can_be_set(self):
        self.assertEqual(self.late("Done by 7 PM."), [])
        self.assertEqual(len(self.late("Done by 7:01 PM.")), 1)
        self.assertEqual(late_date.late("Done by 7:01 PM.", MONDAY, minutes=180), [])

    def test_a_named_wait_in_the_same_or_next_sentence_is_enough(self):
        for text in ("Done by Friday, since it waits for the store's review.",
                     "Done by Friday. It waits for the store's review.",
                     "Done by Friday, once the release is out.", "No change until Robin answers, by Friday.",
                     "By Friday noon, before the meeting."):
            with self.subTest(text=text):
                self.assertEqual(self.late(text), [])
        self.assertEqual(len(self.late("Done by Friday. Nothing else. It waits for the review.")), 1)
        self.assertEqual(len(self.late("I do it before Monday, by Sunday noon.")), 1)

    def test_history_quotes_code_and_links_are_left_out(self):
        for text in ("It was promised by Friday.", "> by Friday noon", "He wrote \"by Friday noon\".",
                     "`by Friday noon`", "```\nby Friday noon\n```", "https://example.com/by%20Friday"):
            with self.subTest(text=text):
                self.assertEqual(self.late(text), [])

    def test_the_zone_in_the_text_counts(self):
        # 17:00 UTC is 9 AM Pacific: 11 AM PT is two hours ahead, 11 AM UTC is over.
        self.assertEqual(self.late("Done by 11 AM PT."), [])
        self.assertEqual(len(self.late("Done by 11:30 AM PT.")), 1)
        self.assertEqual(self.late("Done by 11:30 AM UTC."), [])

    def test_without_zone_data_the_computers_own_zone_counts(self):
        with mock.patch.dict(sys.modules, {"zoneinfo": None}):
            at = late_date.when("11:30 AM PT", dt.datetime(2026, 12, 31, 9, tzinfo=UTC))
        self.assertEqual((at.hour, at.minute, at.tzinfo), (11, 30, UTC))

    def test_a_january_date_in_december_is_next_year(self):
        at = late_date.when("Jan 5, noon", dt.datetime(2026, 12, 31, 12, tzinfo=UTC))
        self.assertEqual((at.year, at.month, at.day, at.hour), (2027, 1, 5, 12))

    def test_a_written_year_counts_and_else_the_nearest_one(self):
        new_year = dt.datetime(2027, 1, 1, 17, tzinfo=UTC)
        for words, year in (("January 1, 2099", 2099), ("Jan 1 2099", 2099), ("December 28, 2026", 2026),
                            ("December 28", 2026), ("January 1", 2027), ("June 30", 2027)):
            with self.subTest(words=words):
                self.assertEqual(late_date.when(words, new_year).year, year)
        self.assertTrue(self.late(FAR, new_year))
        self.assertFalse(self.late("The draft is due December 28.", new_year))

    def test_no_text_breaks_it(self):
        for text in ("", "by Feb 30, 5 PM", "by " * 5000, "due 99 PM", "\x00by Friday"):
            self.late(text)


FRIDAY = dt.datetime(2027, 1, 1, 15, 57, tzinfo=ZoneInfo("America/Los_Angeles"))
OWNER_ASKED = ("Your card for s.space comes on Monday, after 2 PM PT.", "It follows on Wednesday morning.",
               "It starts Saturday, January 2, 9 AM.", "Not before January 5.", "It goes out after 9 PM tonight.",
               "I'll send it tomorrow.", "It comes on Monday, after the switch, because the release waits.",
               "Reported December 30, it goes out after 9 PM tonight.", "It runs midnight-2 AM.",
               "It was approved and comes on Monday.", "It comes next Friday.", "It comes at 9 AM on Monday.", "It comes Friday at 9 PM.")
OWNER_SILENT = ("It merged on December 30.", "It starts at 4:30 PM PT.", "He wrote \"it comes on Monday\".",
                "`on Monday`", "> on Monday", "It ran December 30, 2 PM-9 PM.", "It ran on December 30 at 9 PM.",
                "Today is Friday, January 1.", "It sat in the sun.", "It is done.", "You may see 5 of them.")


class ForTheOwner(unittest.TestCase):
    """The clock: Friday 2027-01-01 15:57 in Los Angeles."""
    def ahead(self, text, **kw):
        return late_date.ahead(text, FRIDAY, **kw)

    def test_any_time_well_ahead_is_found_whatever_the_verb_or_the_reason(self):
        for text in OWNER_ASKED:
            with self.subTest(text=text):
                self.assertEqual(self.ahead(text), [text])

    def test_past_near_quoted_and_missing_times_are_not(self):
        for text in OWNER_SILENT:
            with self.subTest(text=text):
                self.assertEqual(self.ahead(text), [])

    def test_the_narrow_rule_is_silent_on_these_verbs(self):
        for text in OWNER_ASKED:
            self.assertEqual(late_date.late(text, FRIDAY), [])

    def test_the_times_are_read_right(self):
        for words, want in (("Monday, after 2 PM PT", (4, 14)), ("Wednesday morning", (6, 18)),
                            ("Saturday, January 2, 9 AM", (2, 9)), ("January 5", (5, 18)),
                            ("9 PM tonight", (1, 21)), ("tomorrow", (2, 18)), ("next Friday", (8, 18))):
            with self.subTest(words=words):
                at = late_date.when(words, FRIDAY)
                self.assertEqual((at.day, at.hour), want)

    def test_no_text_breaks_it(self):
        for text in ("", "Feb 30, 5 PM", "Monday " * 3000, "99 PM", "2 PM-" * 3000, "\x00 on Friday"):
            self.ahead(text)


class _Ws(unittest.TestCase):
    ENV = {"LATE_DATE_CHECK": "on"}

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.ws = Path(td.name)
        for d in ("tasks", "results", "state"):
            (self.ws / d).mkdir()
        env = mock.patch.dict(os.environ, self.ENV)
        env.start()
        self.addCleanup(env.stop)

    def ask(self, text, where="a", kind="room", now=1e9):
        return gate.ask(where, text, kind=kind, workspace=self.ws, now=now)

    def outcomes(self):
        log = self.ws / "state" / "late-date-check" / "log-core.jsonl"
        rows = [json.loads(x) for x in log.read_text().splitlines()]
        return [r.get("outcome", r["event"]) for r in rows]


class Once(_Ws):
    def test_the_second_send_passes_whatever_it_says(self):
        for where, change, outcome in (("a", lambda t: t, "unchanged"), ("b", lambda t: "I start it now.", "changed"),
                                       ("c", lambda t: t + " Yes.", "still dated")):
            with self.subTest(outcome=outcome):
                first = f"{FAR} ({where})"
                self.assertIn("January 1, 2099", self.ask(first, where))
                self.assertEqual(self.ask(change(first), where), "")
                self.assertEqual(self.ask(change(first), where), "")  # a resend after another failure
                self.assertEqual(self.outcomes()[-2:], ["asked", outcome])

    def test_sends_at_the_same_moment_are_each_asked_about_once(self):
        from concurrent.futures import ThreadPoolExecutor  # noqa: PLC0415
        texts = [f"{FAR} ({n})" for n in range(24)]
        for wanted in (True, False):
            with ThreadPoolExecutor(8) as pool:
                said = list(pool.map(lambda n: bool(self.ask(texts[n], where=str(n))), range(24)))
            self.assertEqual(said, [wanted] * 24)

    def test_a_lock_that_stays_held_holds_no_message(self):
        from file_lock import locked_file  # noqa: PLC0415
        record = gate._files(self.ws)[0]
        with locked_file(record.with_suffix(".lock")), mock.patch.object(gate, "LOCK_S", 0.1):
            self.assertEqual(self.ask(FAR), "")
        self.assertTrue(self.ask(FAR))

    def test_a_task_is_asked_about_once_and_a_room_again_for_its_next_message(self):
        for kind, again in (("task", False), ("proactive", True), ("room", True)):
            with self.subTest(kind=kind):
                text = f"{FAR} {kind}"
                self.assertTrue(self.ask(text, kind=kind))
                self.assertEqual(self.ask(text, kind=kind), "")
                self.assertEqual(bool(self.ask(f"{kind} two is due January 2, 2099.", kind=kind)), again)

    def test_the_same_text_is_never_asked_about_twice_wherever_and_whenever_it_goes(self):
        self.assertTrue(self.ask(FAR))
        self.assertEqual(self.ask("Something else, no date.", now=1e9 + 5), "")  # another send in between
        for where, kind, later in (("a", "room", 10), ("a", "room", 3600), ("b", "room", 3700),
                                   ("c", "task", 3800), ("d", "proactive", 23 * 3600)):
            with self.subTest(where=where, kind=kind, later=later):
                self.assertEqual(self.ask("  " + FAR + "\n", where, kind, now=1e9 + later), "")
        self.assertTrue(self.ask(FAR, now=1e9 + gate.TEXT_TTL_S + 1))

    def test_a_proactive_result_with_a_new_time_in_its_name_is_not_asked_again(self):
        def check(name, text):
            return gate.check(self.ws / "results" / name, text, self.ws)[0]
        self.assertTrue(check("proactive-1767000001.txt", FAR))
        self.assertEqual(check("proactive-1767000002.txt", FAR), "")
        self.assertTrue(check("proactive-1767000003.txt", "It is due January 2, 2099."))
        self.assertEqual(check("proactive-1767000004.txt", "It is due January 2, 2099, I checked."), "")
        self.assertEqual(self.outcomes()[-1], "still dated")

    def test_an_old_question_is_not_answered_by_a_later_message(self):
        self.assertTrue(self.ask(FAR, now=1e9))
        self.assertTrue(self.ask("It is due January 2, 2099.", now=1e9 + gate.PLACE_TTL_S + 1))

    def test_what_cannot_be_recorded_is_not_asked(self):
        (self.ws / "state" / "late-date-check").write_text("in the way")
        self.assertEqual(self.ask(FAR), "")
        with mock.patch.object(gate, "_save", side_effect=OSError):
            self.assertEqual(self.ask(FAR), "")

    def test_a_damaged_record_is_started_over(self):
        folder = self.ws / "state" / "late-date-check"
        folder.mkdir()
        for text in ("{", "[]", '{"x": 1}', '{"x": {"at": 1e9}}'):
            (folder / "asked-core.json").write_text(text)
            self.assertTrue(self.ask(FAR, where=text))
            self.assertEqual(self.ask(FAR, where=text), "")

    def test_the_report_counts_and_shows_the_sentences(self):
        self.ask(FAR, "a"), self.ask(FAR, "a"), self.ask(FAR + " B.", "b")
        text = gate.report(self.ws, 7, now=1e9 + 60)
        self.assertIn("core: 2 asked (1 not sent again, 1 unchanged)", text)
        self.assertEqual(text.count("[unchanged] You get the draft"), 1)
        self.assertIn("core: 0 asked", gate.report(self.ws, 7, now=1e9 + 30 * 86400))

    def test_the_record_is_for_this_user_only(self):
        self.ask(FAR)
        for f in (self.ws / "state" / "late-date-check").iterdir():
            self.assertEqual(f.stat().st_mode & 0o077, 0, f.name)


class Switch(_Ws):
    ENV = {}

    def test_off_unless_turned_on(self):
        self.assertEqual(json.loads((SKILL / "manifest.json").read_text())["config"]["LATE_DATE_CHECK"], "off")
        self.assertEqual(self.ask(FAR), "")
        self.assertEqual(list((self.ws / "state").iterdir()), [])

    def test_its_hook_is_registered_only_while_it_is_on(self):
        import skill_hooks  # noqa: PLC0415
        for value, found in (("off", False), ("on", True)):
            with mock.patch.dict(os.environ, {"LATE_DATE_CHECK": value}):
                tokens = [row[1] for row in skill_hooks.discover(REPO)]
            self.assertEqual("late-date-hook.sh" in tokens, found)

    def test_it_can_be_limited_to_some_agents(self):
        for only, me, asked in (("one core", "", True), ("one", "", False), ("one,two", "two", True),
                                ("one", "on", False), ("", "any", True)):
            with self.subTest(only=only, me=me), mock.patch.dict(os.environ, {
                    "LATE_DATE_CHECK": "on", "LATE_DATE_CHECK_ONLY": only, "SUTANDO_INSTANCE_ID": me}):
                self.assertEqual(bool(self.ask(FAR, where=only + me)), asked)

    def test_a_bad_limit_falls_back(self):
        with mock.patch.dict(os.environ, {"LATE_DATE_CHECK": "on", "LATE_DATE_MINUTES": "soon"}):
            self.assertTrue(self.ask(FAR))


class WhoReadsIt(_Ws):
    """The wide rule is for what the owner alone reads; `TEXT` is silent under the narrow one."""
    TEXT = "Your card comes on January 1, 2099, after the switch."
    OWNER_DM = "id: {tid}\nsource: ag2space\nchannel_id: !dm:hs\nchannel_kind: dm\naccess_tier: owner\ntask: hi\n"

    def setUp(self):
        super().setUp()
        (self.ws / "state" / "owner-routing.json").write_text(json.dumps({"owner_dm": "!dm:hs", "private": True}))

    def asked(self, name, text=TEXT):
        return gate.check(self.ws / "results" / name, text, self.ws)[0]

    def test_results_of_tasks(self):
        other_room = self.OWNER_DM.replace("!dm:hs", "!r:hs").replace("kind: dm", "kind: room")
        for tid, task, wide in (("task-1", self.OWNER_DM, True), ("task-2", other_room, False),
                                ("task-3", self.OWNER_DM.replace("tier: owner", "tier: team"), False),
                                ("task-4", None, False)):
            with self.subTest(tid=tid):
                if task:
                    (self.ws / "tasks" / f"{tid}.txt").write_text(task.format(tid=tid))
                self.assertEqual(bool(self.asked(f"{tid}.txt", f"{self.TEXT} {tid}")), wide)
        (self.ws / "tasks" / "task-5.txt").write_text(self.OWNER_DM.format(tid="task-5"))
        self.assertEqual(self.asked("task-5.txt", f"[channel: !r:hs]\n{self.TEXT} 5"), "")

    def test_proactive_results(self):
        for name, lead, wide in (("proactive-a.txt", "", True), ("proactive-b.to-ag2space.txt", "", True),
                                 ("proactive-c.txt", "[channel: !r:hs]\n", False),
                                 ("proactive-d.txt", "[channel: !dm:hs]\n", True),
                                 ("proactive-about-task-6--1.txt", "", True),
                                 ("proactive-about-task-6--2.txt", "[channel: !r:hs]\n", False)):
            with self.subTest(name=name):
                self.assertEqual(bool(self.asked(name, f"{lead}{self.TEXT} {name}")), wide)

    def test_room_messages(self):
        for room, wide in (("!r:hs", False), ("!dm:hs", True), (None, False)):
            with self.subTest(room=room):
                payload = {"tool_name": "x__room_action_execute", "tool_input": {
                    "action": "room.message.send", "room_id": room, "arguments": {"body": f"{self.TEXT} {room}"}}}
                self.assertEqual(bool(gate.hook(payload, self.ws)), wide)

    def test_who_reads_it_cannot_be_told_means_not_the_owner(self):
        (self.ws / "tasks" / "task-8.txt").write_text(self.OWNER_DM.format(tid="task-8"))
        with mock.patch("connections.task_home", side_effect=OSError), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.asked("task-8.txt"), "")
            self.assertTrue(self.asked("task-8.txt", FAR), "the narrow rule still runs")

    def test_the_question_asks_in_order_and_the_same_text_then_goes_out(self):
        said = self.asked("proactive-a.txt")
        parts = ("(a) Is it work only an agent", "(b) Does it wait for somebody else", "asked them",
                 "(c) Will it need the owner's yes?", "in parallel with the reviews", "(d)", "send the same text again")
        at = [said.find(p) for p in parts]
        self.assertTrue(-1 not in at and at == sorted(at), said)
        self.assertEqual(self.asked("proactive-a.txt"), "")


class CommandLine(_Ws):
    """`room_ops.py say` and `mention` against a gateway on this computer that only records what it gets."""
    CARD = "Your card for s.space comes on Monday, January 4, after 2 PM PT."
    DM, ROOM, PEER = "!dm:hs", "!r:hs", "@peer:hs"

    def setUp(self):
        super().setUp()
        (self.ws / "state" / "owner-routing.json").write_text(json.dumps({"owner_dm": self.DM, "private": True}))
        posts = self.posts = []

        class Gateway(BaseHTTPRequestHandler):
            def do_POST(self):
                posts.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"event_id": "$e"}')

            def log_message(self, *args):
                pass
        server = HTTPServer(("127.0.0.1", 0), Gateway)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.env = {"GATEWAY_URL": f"http://127.0.0.1:{server.server_port}", "GATEWAY_TOKEN": "t",
                    "SUTANDO_TEST_MODE": "1", "SUTANDO_WORKSPACE": str(self.ws)}
        env = mock.patch.dict(os.environ, self.env)
        env.start()
        self.addCleanup(env.stop)
        self.body = self.ws / "body.md"
        self.body.write_text(self.CARD)

    def run_cli(self, *args):
        """(exit code, its JSON, stderr), with the clock at Friday."""
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("time.time", return_value=FRIDAY.timestamp()), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = room_ops._main(list(args))
        return code, json.loads(out.getvalue()), err.getvalue()

    def say(self, room=DM, *more):
        return self.run_cli("say", room, "--body-file", str(self.body), *more)

    def skill(self, script):
        folder = self.ws / "skills" / "another"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "manifest.json").write_text(json.dumps({"name": "another", "message_gate": "gate.py"}))
        if script is not None:
            (folder / "gate.py").write_text(script)

    def test_say_to_the_owner_is_held_once_then_sent_once(self):
        code, said, _ = self.say()
        self.assertEqual((code, said["ok"], said["state"], self.posts), (4, False, "not_sent", []))
        self.assertIn("(b) Does it wait for somebody else", said["reason"])
        code, said, _ = self.say()
        self.assertEqual((code, said["ok"], [p["body"] for p in self.posts]), (0, True, [self.CARD]))

    def test_the_real_command_exits_4_then_0(self):
        self.body.write_text("Your card comes on January 1, 2099, after 2 PM PT.")
        args = [sys.executable, str(REPO / "skills" / "agent-room-ops" / "room_ops.py"), "say", self.DM,
                "--body-file", str(self.body)]
        env = isolated_child_env(**self.env, **self.ENV)
        done = [subprocess.run(args, capture_output=True, text=True, env=env, timeout=60) for _ in range(2)]
        self.assertEqual([(d.returncode, json.loads(d.stdout)["ok"]) for d in done], [(4, False), (0, True)])
        self.assertEqual(len(self.posts), 1)

    def test_mention_is_held_too(self):
        args = ("mention", self.PEER, self.CARD, self.DM)
        self.assertEqual((self.run_cli(*args)[0], self.posts), (4, []))
        self.assertEqual((self.run_cli(*args)[0], len(self.posts)), (0, 1))

    def test_another_room_and_a_machine_notice_are_sent_at_once(self):
        for n, args in enumerate(((self.ROOM,), (self.DM, "--machine-notice")), 1):
            code, _, err = self.say(*args)
            self.assertEqual((code, len(self.posts), err), (0, n, ""))

    def test_a_question_on_one_path_is_not_asked_on_the_other(self):
        tool = {"tool_name": "x__room_action_execute", "tool_input": {
            "action": "room.message.send", "room_id": self.DM, "arguments": {"body": self.CARD}}}
        self.assertEqual(self.say()[0], 4)
        with mock.patch("time.time", return_value=FRIDAY.timestamp()):
            self.assertEqual(gate.hook(tool, self.ws), "")

    def test_switched_off_it_is_sent_at_once(self):
        with mock.patch.dict(os.environ, {"LATE_DATE_CHECK": "off"}):
            code, _, err = self.say()
        self.assertEqual((code, len(self.posts), err), (0, 1, ""))

    def test_a_missing_or_broken_gate_holds_nothing_and_says_so(self):
        with mock.patch.dict(os.environ, {"LATE_DATE_CHECK": "off"}):
            for n, script in enumerate((None, "def broken(", "raise SystemExit(3)",
                                        "def check_message(*a):\n    raise OSError\n"), 1):
                with self.subTest(script=script):
                    self.skill(script)
                    code, _, err = self.say()
                    self.assertEqual((code, len(self.posts), err.count("\n")), (0, n, 1), err)
                    self.assertIn("message gate of another not run", err)

    def test_gates_that_cannot_be_looked_up_hold_nothing(self):
        with mock.patch("skill_roots.declared_scripts", side_effect=OSError):
            code, _, err = self.say()
        self.assertEqual((code, len(self.posts), err), (0, 1, "message gates not run (OSError)\n"))
        with mock.patch.object(room_ops._gateway, "_core_src_on_path", return_value=False):
            self.assertEqual(room_ops._message_question(self.DM, None, self.CARD), "")

    def test_scripts_that_send_this_way_skip_the_question(self):
        for script in ("collaboration-intelligence/scripts/notify_reviewers.py",
                       "collaboration-intelligence/scripts/pr_opener.py", "image-generation/scripts/room_agent.py"):
            self.assertIn('"--machine-notice"', (REPO / "skills" / script).read_text())


class Callers(_Ws):
    def child(self, args, text):
        env = isolated_child_env(SUTANDO_TEST_MODE="1", SUTANDO_WORKSPACE=str(self.ws), **self.ENV)
        return subprocess.run(args, input=text, capture_output=True, text=True, env=env, timeout=60)

    def test_result_publish_asks_once_then_publishes_the_same_words(self):
        (self.ws / "tasks" / "task-1.txt").write_text(TASK.format(tid="task-1"))
        target = self.ws / "results" / "task-1.txt"
        args = [sys.executable, str(REPO / "src" / "result_publish.py"), str(target)]
        first = self.child(args, FAR + "\ncommitment: none\n")
        self.assertEqual((first.returncode, target.exists()), (4, False), first.stderr)
        self.assertIn("start it now", first.stderr)
        second = self.child(args, FAR + "\ncommitment: none\n")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn(FAR, target.read_text())

    def test_a_silent_result_is_not_asked_about(self):
        for lead in ("[no-send]", "[REPLIED]", "[deduped: task-2]"):
            self.assertEqual(gate.check(self.ws / "results" / "task-3.txt", f"{lead}\n{FAR}", self.ws)[0], "")

    def send(self, **changes):
        call = {"action": "room.message.send", "room_id": "!r:hs", "arguments": {"body": FAR}, **changes}
        return {"hook_event_name": "PreToolUse", "tool_name": "mcp__s-space__room_action_execute_safe",
                "tool_input": call}

    def test_the_declared_hook_turns_a_room_message_back_once(self):
        entry = json.loads((SKILL / "manifest.json").read_text())["hooks"][0]
        hook = ["bash", str(SKILL / entry["command"])]
        first = self.child(hook, json.dumps(self.send()))
        said = json.loads(first.stdout)["hookSpecificOutput"]
        self.assertEqual((said["hookEventName"], said["permissionDecision"]), ("PreToolUse", "deny"))
        self.assertIn("start it now", said["permissionDecisionReason"])
        for payload in (json.dumps(self.send()), "not json room.message.send", "{}"):
            again = self.child(hook, payload)
            self.assertEqual((again.returncode, again.stdout), (0, ""))

    def test_the_hook_looks_at_room_messages_only(self):
        other = self.send()
        other["tool_name"] = "Bash"
        for payload in (other, self.send(action="room.reaction.add"), self.send(arguments=None),
                        self.send(arguments={"body": None}), {"tool_input": "x"}, [], None):
            self.assertEqual(gate.hook(payload, self.ws), "")
        self.assertTrue(gate.hook(self.send(), self.ws))

    def test_another_sender_gets_exit_4_then_0(self):
        args = [sys.executable, str(SKILL / "scripts" / "late_date_gate.py"), "ask", "--where", "!r:hs"]
        self.assertEqual([self.child(args, FAR).returncode for _ in range(2)], [4, 0])

    def main(self, args, text=""):
        """The command in this process: its exit code, what it printed, and what it said on stderr."""
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("workspace_default.resolve_workspace", return_value=self.ws), \
                mock.patch.object(sys, "stdin", io.StringIO(text)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            return gate.main(args), out.getvalue(), err.getvalue()

    def test_each_command_answers_as_its_callers_expect(self):
        code, out, err = self.main(["ask", "--where", "a"], FAR)
        self.assertEqual((code, out), (4, ""))
        self.assertIn("start it now", err)
        self.assertEqual(self.main(["ask", "--where", "a"], FAR), (0, "", ""))
        self.assertIn("core: 1 asked (1 unchanged)", self.main(["report", "--days", "1"])[1])
        other = self.send(arguments={"body": FAR + " And more."})
        code, out, _ = self.main(["hook"], json.dumps(other))
        self.assertEqual((code, json.loads(out)["hookSpecificOutput"]["permissionDecision"]), (0, "deny"))
        for text in (json.dumps(other), "not json"):
            self.assertEqual(self.main(["hook"], text), (0, "", ""))

    def test_markers_that_cannot_be_read_hold_no_result(self):
        with mock.patch.object(gate, "_skipped", side_effect=RuntimeError("no markers")):
            self.assertEqual(gate.check(self.ws / "results" / "task-4.txt", FAR, self.ws), ("", FAR))


if __name__ == "__main__":
    unittest.main()
