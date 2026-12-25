"""One line for an item that is still open: `wait` before a hand-over, else the keepawake run after OVERDUE_S.
It is said once, sends no card and keeps the item open.

Run: python3 packages/ag2-sparrow/tests/test_hatch_still_open.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ, isolated_child_env  # noqa: E402

isolate_os_environ()
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ag2_sparrow import task_hold  # noqa: E402
from ag2_sparrow.adapters.hatch import cli, keepalive, owner_ask, runtime_text, still_open  # noqa: E402

AGENT, ASKER, ROOM, TID = "@muse.agent:example.org", "@dot.agent:example.org", "!design:example.org", "task-1784700000001"


class StillOpen(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tasks, self.results, self.state = root / "tasks", root / "results", root / "state"
        for d in (self.tasks, self.results, self.state):
            d.mkdir()
        self.cfg = {"AGENT_MXID": AGENT, "RESULT_DIR": str(self.results), "TASK_DIR": str(self.tasks),
                    "STATE_DIR": str(self.state), "GATEWAY_INSTANCE": ""}
        self.enterContext(mock.patch.object(cli, "_installed_config", lambda: self.cfg))
        self.asked = self.enterContext(mock.patch.object(owner_ask, "ensure"))
        self.task()

    def task(self, tid=TID, sender=ASKER, text="Please send the mail", age=0.0, extra=""):
        path = self.tasks / f"{tid}.txt"
        path.write_text(f"id: {tid}\nsource: ag2space\nchannel_id: {ROOM}\nuser_id: {sender}\nsource_message_id: $m\n"
                        f"thread_root: $root\nchannel_kind: room\n{extra}task: {text}\n")
        at = time.time() - age
        os.utime(path, (at, at))

    def wait(self, tid=TID):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            return cli.main(["wait", str(self.results / f"{tid}.txt")]), out.getvalue() + err.getvalue()

    def lines(self):
        return [p.read_text() for p in sorted(self.results.glob("proactive-*.txt"))]

    def sweep(self):
        return still_open.sweep(self.cfg, self.results, self.tasks)

    def body(self, line):
        return f"[channel: {ROOM}]\n[thread: $root]\n{ASKER} {line}\n"

    def test_wait_says_one_line_sends_no_card_and_keeps_the_item_open(self):
        code, said = self.wait()
        self.assertEqual((code, self.lines()), (cli.REPLY_POSTED, [self.body(still_open.WAIT_LINE)]), said)
        self.assertEqual(self.wait()[0], cli.REPLY_POSTED)
        self.assertEqual(len(self.lines()), 1)
        self.asked.assert_not_called()
        self.assertIsNone(task_hold.read(self.results, TID))
        self.assertFalse((self.results / f"{TID}.txt").exists())
        self.assertTrue(cli.answer_now(self.results, self.tasks, TID, "", "done"), "the answer still goes out")

    def test_wait_says_nothing_for_an_item_that_is_held_answered_or_gone(self):
        task_hold.place(self.results, TID)
        self.assertEqual((self.wait()[0], self.lines()), (cli.REPLY_NOT_POSTED, []))
        self.task("task-1784700000002")
        (self.results / "task-1784700000002.txt").write_text("answer")
        self.assertEqual((self.wait("task-1784700000002")[0], self.lines()), (cli.REPLY_NOT_POSTED, []))
        self.assertEqual(self.wait("task-1784700000003")[0], 2)

    def test_an_item_nobody_touched_gets_one_line_after_twenty_minutes(self):
        for age, count in ((still_open.OVERDUE_S - 5, 0), (still_open.OVERDUE_S + 5, 1), (still_open.OVERDUE_S + 900, 1)):
            self.task(age=age)
            self.sweep()
            self.assertEqual(self.lines(), [self.body(still_open.OVERDUE_LINE)] * count)

    def test_it_stays_quiet_where_a_line_would_be_wrong(self):
        late = still_open.OVERDUE_S + 60
        cases = {"held": {}, "answered": {}, "told by wait": {}, "a backlog": {"age": still_open.TOO_OLD_S + 60},
                 "its own message": {"sender": AGENT}, "a platform event": {"extra": "event_type: room.joined\n"},
                 "another agent's own such line": {"text": f"{AGENT} {still_open.OVERDUE_LINE}"},
                 "another agent's wait line": {"text": still_open.WAIT_LINE}}
        for n, (name, more) in enumerate(cases.items()):
            with self.subTest(name):
                for old in (*self.tasks.iterdir(), *self.results.glob("proactive-*")):
                    old.unlink()
                tid = f"task-178470000010{n}"
                self.task(tid, **{"age": late, **more})
                if name == "held":
                    task_hold.place(self.results, tid)
                if name == "answered":
                    (self.results / f"{tid}.txt").write_text("answer")
                if name == "told by wait":
                    self.wait(tid)
                    self.assertEqual(self.sweep(), 0)
                    self.assertEqual(self.lines(), [self.body(still_open.WAIT_LINE)])
                    continue
                self.assertEqual((self.sweep(), self.lines()), (0, []))

    def test_a_line_that_could_not_be_queued_is_tried_again(self):
        self.task(age=still_open.OVERDUE_S + 60)
        with mock.patch.object(cli, "_publish_once", side_effect=OSError("full")), self.assertRaises(OSError):
            self.sweep()
        self.assertEqual((self.sweep(), len(self.lines())), (1, 1))

    def test_the_keepawake_run_does_it_and_a_fault_never_fails_the_run(self):
        self.task(age=still_open.OVERDUE_S + 60)
        keepalive._say_still_open(self.cfg, time.time())
        self.assertEqual(len(self.lines()), 1)
        with mock.patch.object(still_open, "sweep", side_effect=RuntimeError("x")), contextlib.redirect_stderr(io.StringIO()) as err:
            keepalive._say_still_open(self.cfg, time.time())
        self.assertIn("NOTE still open: RuntimeError", err.getvalue())

    def drain(self, posts, refuse=None, before_send=None):
        """One real pass of the drain; `refuse` is raised by the gateway, `before_send` runs once the line is claimed."""
        from ag2_sparrow import remote_gateway_bridge as gb

        def req(method, path, payload=None, timeout=None, **_kw):
            if method == "POST":
                if refuse is not None:
                    raise refuse
                posts.append(payload["body"])
            return {"ok": True, "event_id": "$evt"}
        real, ran = gb._proactive_dispatch_veto, []

        def veto(*a):
            if before_send is not None and not ran:
                ran.append(before_send())
            return real(*a)
        with mock.patch.multiple(gb, RESULTS_DIR=self.results, ARCHIVE_RESULTS_DIR=self.results / "archive", TASKS_DIR=self.tasks,
                                 UNDELIVERABLE_RESULTS_DIR=self.results / "undelivered", PROACTIVE_ROOM="", _req=req,
                                 PROACTIVE_CLAIM_GATE=None, _log=lambda m: None, _STATE=self.state, _proactive_dispatch_veto=veto,
                                 PROACTIVE_DISPATCH_GATE=None), \
                mock.patch.dict(gb._ROUTING, {"owner_dm": "", "loaded": True, "next": time.time() + 3600}), \
                mock.patch.dict(os.environ, {"AGENT_MXID": AGENT}), mock.patch.dict(gb._HOLD_BACKOFF, clear=True):
            gb._post_proactive()

    def answer(self):
        self.assertTrue(cli.answer_now(self.results, self.tasks, TID, "", "done"))

    SAYERS = (("wait", f"{ASKER} {still_open.WAIT_LINE}"), ("the package", f"{ASKER} {still_open.OVERDUE_LINE}"))

    def say(self, who):
        self.wait() if who == "wait" else self.sweep()

    @contextlib.contextmanager
    def fresh(self, *case):
        """An item of its own, old enough for both ways to say the line."""
        with self.subTest(case), tempfile.TemporaryDirectory() as d:
            self.tasks, self.results, self.state = (Path(d) / n for n in ("tasks", "results", "state"))
            for p in (self.tasks, self.results, self.state):
                p.mkdir()
            self.cfg.update(TASK_DIR=str(self.tasks), RESULT_DIR=str(self.results), STATE_DIR=str(self.state))
            self.task(age=still_open.OVERDUE_S + 60)
            yield

    def test_the_line_goes_out_once_however_often_it_is_said(self):
        for who, line in self.SAYERS:
            with self.fresh(who):
                posts: list = []
                for _ in range(3):
                    self.say(who)
                    self.drain(posts)
                    self.wait()
                    self.sweep()
                self.assertEqual(posts, [line])

    def test_an_answer_that_is_ready_before_the_line_is_sent_withdraws_it_for_good(self):
        for who, _line in self.SAYERS:
            with self.fresh(who):
                posts: list = []
                self.say(who)
                self.answer()
                for _ in range(2):
                    self.drain(posts)
                    self.say(who)
                self.assertEqual(posts, [])
                self.assertEqual((self.results / f"{TID}.txt").read_text(), "done", "the answer is untouched")

    def test_an_answer_or_a_hold_between_the_claim_and_the_send_withdraws_it(self):
        for name, meanwhile in (("answer", lambda: (self.results / f"{TID}.txt").write_text("done")),
                                ("hold", lambda: task_hold.place(self.results, TID))):
            for who, _line in self.SAYERS:
                with self.fresh(who, name):
                    posts: list = []
                    self.say(who)
                    self.drain(posts, before_send=meanwhile)
                    self.drain(posts)
                    self.assertEqual(posts, [])

    def test_a_refused_line_is_sent_later_unless_the_answer_came_first(self):
        for answered in (False, True):
            for who, line in self.SAYERS:
                with self.fresh(who, answered):
                    posts: list = []
                    self.say(who)
                    self.drain(posts, refuse=urllib.error.HTTPError("u", 429, "slow down", {}, None))
                    if answered:
                        self.answer()
                    for item in self.results.rglob(".items/*.json"):        # the retry is due now
                        record = json.loads(item.read_text())
                        if record.get("retry"):
                            record["retry"]["next_attempt_at"] = record["retry"]["started_at"]
                            item.write_text(json.dumps(record))
                    self.say(who)
                    self.drain(posts)
                    self.assertEqual(posts, [] if answered else [line])

    def test_a_line_whose_outcome_is_unknown_is_not_said_again(self):
        for who, _line in self.SAYERS:
            with self.fresh(who):
                posts: list = []
                self.say(who)
                self.drain(posts, refuse=TimeoutError("no answer"))
                with mock.patch("time.time", lambda now=time.time() + 60: now):
                    self.say(who)
                    self.assertEqual(self.lines(), [])

    def test_a_crash_before_the_line_is_published_leaves_nothing_that_stops_the_next_try(self):
        code = ("import os, sys\nfrom pathlib import Path\nfrom ag2_sparrow.adapters.hatch import cli, still_open\n"
                "os.link = lambda *a, **k: os._exit(9)\n"
                "still_open.say(Path(sys.argv[1]), sys.argv[2], {'room_id': '!r:x', 'sender': '@a:x'}, 'x')\n")
        for who, line in self.SAYERS:
            with self.fresh(who):
                died = subprocess.run([sys.executable, "-c", code, str(self.results), TID], capture_output=True, text=True, timeout=60,
                                      env=isolated_child_env(PYTHONPATH=os.pathsep.join(sys.path)))
                self.assertEqual((died.returncode, self.lines()), (9, []), died.stderr)
                posts: list = []
                self.say(who)
                self.drain(posts)
                self.assertEqual(posts, [line])

    def test_a_crash_after_the_claim_neither_loses_nor_doubles_it(self):
        for who, line in self.SAYERS:
            with self.fresh(who):
                self.say(who)
                queued = next(self.results.glob("proactive-*.txt"))
                queued.rename(queued.with_name(f"{queued.stem}.sending.99999999"))
                self.wait()
                self.sweep()
                self.assertEqual(self.lines(), [], "the claim is the line")

    def test_the_agent_is_told_to_say_it_before_a_hand_over(self):
        text, _source = runtime_text.wake_context(None, {"<REPLY_COMMAND>": "/bin/x"})
        self.assertGreater(text.index("first run `/bin/x wait <its result_file>` once"), text.index(runtime_text.PRECEDENCE))
        self.assertTrue(runtime_text._commands_ok(runtime_text.OWNER_CARD_RULE))


if __name__ == "__main__":
    unittest.main()
