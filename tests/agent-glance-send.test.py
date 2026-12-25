#!/usr/bin/env python3
"""agent-glance over terminal-view's connection: which agents' events go out, and where an answer may land.
Real panes on a throwaway tmux server, real glance records, and the relay replaced in memory.

Run: python3 tests/agent-glance-send.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import asyncio
import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("terminal_view_tests", REPO / "tests" / "terminal-view.test.py")
base = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(base)
tv, Relay, TMUX, A = base.tv, base.Relay, base.TMUX, base.A
import glances  # noqa: E402 - on the path the worker sets

sys.path.insert(0, str(REPO / "skills" / "agent-glance" / "scripts"))
import glance  # noqa: E402
import glance_state as gs  # noqa: E402

BASH = {"command": "npm run db:migrate", "description": "Apply pending migrations"}


class Eligibility(unittest.IsolatedAsyncioTestCase):
    """Exercise the real publisher and record with a controlled terminal inventory."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.session = tv.TerminalSession(str(self.root / "s"), "one").pinned("$1", "100", "42", "50")
        self.terminals = tv.Terminals([(self.session, "One")])
        self.logged = []
        self.held = glances.Glances(self.terminals, self.logged.append, self.root)
        self.addCleanup(self.held.close)
        self.path = gs.record_path(self.root, "one")

        def ask(rec):
            rec.update({"claude": [2, 1, 354], "pid": os.getpid(), "pane": [self.session.socket, "%1"]})
            return gs.ask(rec, {"tool_name": "Bash", "tool_input": BASH}, time.time(), waiter=os.getpid())["id"]

        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.dict(os.environ, {"AGENT_GLANCE_ENABLED": "1", "AGENT_GLANCE_ANSWERS": "1"}))
        self.question = gs.update(self.path, ask, session="one", now=time.time())
        self.live = self.stack.enter_context(mock.patch.object(base.listing, "live", return_value={"one": self.session}))
        self.stack.enter_context(mock.patch.object(glances, "panes", return_value=[(self.session, "%1", "tty", True)]))
        self.programs = self.stack.enter_context(mock.patch.object(
            glances, "_programs", return_value={os.getpid(): ("tty", "claude")}))
        event = gs.event
        self.read = self.stack.enter_context(mock.patch.object(
            gs, "event", side_effect=lambda rec: event(rec, read=lambda pane: "private")))
        for period in ("EVERY_S", "OFF_S"):
            self.stack.enter_context(mock.patch.object(glances, period, 0))

    async def publish(self, *observations):
        relay = Relay()
        with mock.patch.object(self.held, "events", side_effect=[*observations, asyncio.CancelledError()]):
            with self.assertRaises(asyncio.CancelledError):
                await self.held.tell(relay)
        return [frame["event"] for frame in relay.frames]

    async def test_refresh_failure_withdraws_content_and_controls_once_and_republishes_on_recovery(self):
        shown = self.held.events()
        for failure in (None, RuntimeError("private")):
            with self.subTest(failure=type(failure).__name__):
                events = await self.publish(shown, failure, failure, shown)
                self.assertEqual([e["state"] for e in events], ["needs_you", "offline", "needs_you"])
                first, cleared, restored = events
                self.assertEqual(first, restored)
                self.assertTrue(first["question"]["answerable"])
                self.assertEqual(cleared["agent"], first["agent"])
                self.assertEqual(cleared["why"], "unavailable")
                self.assertEqual([cleared[k] for k in ("lines", "headline", "question", "waiting", "answer")],
                                 [[], None, None, 0, None])
                self.assertNotIn("private", str(self.logged))
                self.assertEqual(await self.publish(failure), [], "a reconnect may not replay a previous connection")

    async def start(self, relay):
        task = asyncio.create_task(self.held.tell(relay))

        async def stop():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        self.addAsyncCleanup(stop)
        return stop

    async def tap(self, relay, question=None):
        before = len(relay.frames)
        await self.held.reply(relay, {"request": "tap", "question": question or self.question, "picks": [["deny"]]})
        return next((f["result"] for f in relay.frames[before:] if f["type"] == "glance_result"), None)

    async def test_timeout_retracts_once_does_not_queue_or_resurrect_a_late_result(self):
        relay = Relay()
        gate, started = threading.Event(), threading.Event()
        real = self.held.events
        captured = real()
        calls = []

        def poll():
            calls.append(1)
            if len(calls) == 2:
                started.set()
                gate.wait(2)
                return captured
            return captured if len(calls) == 1 else {}

        with mock.patch.object(self.held, "events", side_effect=poll), \
                mock.patch.object(glances, "REFRESH_S", 0.04, create=True), mock.patch.object(glances, "EVERY_S", 0.01):
            stop = await self.start(relay)
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 0.8))
                await asyncio.sleep(0.14)
                self.assertEqual([f["event"]["state"] for f in relay.frames], ["needs_you", "offline"])
                self.assertEqual(relay.frames[-1]["event"]["why"], "unavailable")
                self.assertEqual(self.held._was, {})
                self.assertEqual(len(calls), 2)
                with mock.patch.object(glance, "answer", return_value="sent") as give:
                    self.assertEqual(await self.tap(relay), "gone")
                    give.assert_not_called()
            finally:
                gate.set()
            await asyncio.sleep(0.08)
            self.assertGreater(len(calls), 2)
            self.assertEqual(len([f for f in relay.frames if f["type"] == "glance"]), 2)
            self.assertEqual(self.held._was, {})
            await stop()

    async def test_a_question_must_have_been_sent_on_this_connection(self):
        first, second = Relay(), Relay()
        with mock.patch.object(glance, "answer", return_value="sent") as give:
            self.assertEqual(await self.tap(first), "gone")
            stop = await self.start(first)
            await asyncio.wait_for(first.until(lambda: any(f["type"] == "glance" for f in first.frames)), 1)
            self.assertEqual(await self.tap(second), "gone")
            self.assertEqual(await self.tap(first), "sent")
            await stop()
            self.assertEqual(await self.tap(first), "gone")
            self.assertEqual(await self.tap(second), "gone")
            self.assertEqual(give.call_count, 1)
            await self.start(second)
            await asyncio.wait_for(second.until(lambda: any(f["type"] == "glance" for f in second.frames)), 1)
            self.assertEqual(await self.tap(first), "gone")
            self.assertEqual(await self.tap(second), "sent")
            self.assertEqual(give.call_count, 2)

    async def test_unseen_question_on_a_visible_agent_is_refused(self):
        relay = Relay()
        await self.start(relay)
        await asyncio.wait_for(relay.until(lambda: relay.frames), 1)
        other = gs.update(self.path, lambda rec: gs.ask(
            rec, {"tool_name": "Bash", "tool_input": BASH}, time.time(), waiter=os.getpid())["id"])
        with mock.patch.object(glance, "answer", return_value="sent") as give:
            self.assertEqual(await self.tap(relay, other), "gone")
            give.assert_not_called()

    async def test_preflight_exception_refuses_but_handoff_exception_is_indeterminate(self):
        relay = Relay()
        with mock.patch.object(glances, "EVERY_S", 10):
            await self.start(relay)
            await asyncio.wait_for(relay.until(lambda: relay.frames), 1)
            with mock.patch.object(self.held, "_seats", side_effect=OSError("private")), \
                    mock.patch.object(glance, "answer") as give:
                self.assertEqual(await self.tap(relay), "terminal")
                give.assert_not_called()
            with mock.patch.object(glance, "answer", side_effect=RuntimeError("private")):
                self.assertIsNone(await self.tap(relay))
            self.assertNotIn("private", str(self.logged))

    async def test_disconnect_during_dialog_check_prevents_handoff(self):
        relay = Relay()
        stop = await self.start(relay)
        await asyncio.wait_for(relay.until(lambda: relay.frames), 1)
        entered, release = threading.Event(), threading.Event()

        def checking(pane):
            entered.set()
            release.wait(2)
            return False

        with mock.patch.object(glance.answer, "__kwdefaults__", {**glance.answer.__kwdefaults__, "gone": checking}), \
                mock.patch.object(gs, "answer", return_value="applied") as commit:
            tapping = asyncio.create_task(self.tap(relay))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 1))
                await stop()
            finally:
                release.set()
            self.assertEqual(await tapping, "gone")
            commit.assert_not_called()

    async def test_eligibility_is_checked_after_waiting_for_output(self):
        relay = Relay()

        async def revoke(ws):
            self.live.return_value = {}

        with mock.patch.object(glances, "_quiet", revoke), \
                mock.patch.object(asyncio, "sleep", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await self.held.tell(relay)
        self.assertEqual(relay.frames, [])

    def test_a_removal_during_capture_fails_even_if_the_old_pane_still_exists(self):
        self.assertTrue(self.held.events())
        read = self.read.side_effect

        def remove(record):
            self.live.return_value = {}
            return read(record)
        self.read.side_effect = remove
        self.assertIsNone(self.held.events())
        self.assertEqual(self.held.answer(self.question, [["allow"]], time.monotonic()), "gone")

    def test_a_different_process_on_the_same_pane_after_capture_is_not_the_same_agent(self):
        self.programs.side_effect = [{os.getpid(): ("tty", "claude")}, {os.getpid() + 1: ("tty", "codex")}]
        self.assertIsNone(self.held.events())

    def test_unreadable_pool_does_not_authorize_an_old_question(self):
        workers = base.listing.worker_terminals
        worker = workers.WorkerTerminal("w", "Worker", self.session.socket, self.session.name)
        main = self.session.sibling("main")
        self.held._terminals = tv.Terminals([(main, "Main")], tv.Pool(self.root, ("main",), False, self.logged.append))
        with mock.patch.object(workers, "read", return_value=workers.Reading([worker])) as inventory:
            self.assertTrue(self.held.events())
            inventory.return_value = workers.Reading([worker], "unreadable")
            self.assertIsNone(self.held.events())
            with mock.patch.object(glance, "answer") as give:
                self.assertEqual(self.held.answer(self.question, [["allow"]], time.monotonic()), "terminal")
                give.assert_not_called()



class SparrowActivity(unittest.TestCase):
    def setUp(self):
        import glance_activity as activity
        self.activity = activity
        self.sample = activity.Activity().sample
        self.session = tv.TerminalSession("/tmp/test-socket", "one").pinned("$1", "100", "42", "50")
        self.worker = glances.Seat("t-worker", self.session, "%1", None, "codex", 81)
        self.binding = {"one": {"id": "thread-id", "pid": 81, "cwd": "/project"}}
        self.rows = [{"agent": "codex", "id": "thread-id", "registration": "observed",
                      "activity": {"source": "codex_app_server", "state": "blocked", "kind": "permission"}}]
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.env = self.stack.enter_context(mock.patch.dict(os.environ, {
            "AGENT_GLANCE_ENABLED": "1", "TERMINAL_VIEW_SPARROW": json.dumps(self.binding)}))
        self.inventory = self.stack.enter_context(mock.patch.object(activity, "_inventory", return_value=self.rows))

    def test_only_the_pinned_session_can_supply_status_and_it_cannot_supply_answers(self):
        held = glances.Glances(tv.Terminals([(self.session, "One")]), self.fail, Path("/missing"))
        self.addCleanup(held.close)
        self.rows[0]["activity"].update(question={"id": "untrusted"}, headline="private")
        self.rows.insert(0, {**self.rows[0], "id": "other", "activity": {"state": "idle"}})
        with mock.patch.object(held, "_seats", return_value=([self.worker], [])), mock.patch.object(gs, "capture", return_value=""):
            for kind in ("permission", "question"):
                self.rows[1]["activity"]["kind"] = kind
                event = next(iter(held.events().values()))["event"]
                self.assertEqual((event["state"], event["why"], event["waiting"]), ("needs_you", kind, 0))
                self.assertFalse(any(event[k] for k in ("answer", "question", "headline")))
                self.assertNotIn("thread-id", str(event))
                self.assertNotIn("untrusted", str(event))
            self.rows[1]["activity"].update(state="idle", kind=None)
            self.assertEqual(next(iter(held.events().values()))["event"]["state"], "ready")
            self.inventory.return_value = []
            self.assertIsNone(next(iter(held.events().values()))["event"]["state"])

    def test_exact_engine_live_registration_and_unique_id_required(self):
        row = self.rows[0]
        for more in ({"agent": "claude"}, {"id": "thread"}, {"registration": "ended"},
                     {"activity": {**row["activity"], "source": "claude_registration"}},
                     {"activity": {**row["activity"], "kind": "other"}}, {"activity": None}):
            self.inventory.return_value = [{**row, **more}]
            self.assertEqual(self.sample([self.worker]), {})
        self.inventory.return_value = self.rows * 2
        self.assertEqual(self.sample([self.worker]), {})

    def test_no_probe_without_a_matching_live_process_or_over_a_hook(self):
        for seat in (self.worker._replace(pid=82), self.worker._replace(record={"agent": "a", "pid": 81})):
            self.assertEqual(self.sample([seat]), {})
        for setting in ("{}", "[]", "bad"):
            self.env["TERMINAL_VIEW_SPARROW"] = setting
            self.assertEqual(self.sample([self.worker]), {})
        self.inventory.assert_not_called()

    def test_one_sample_per_project_stable_since_and_no_stale_state(self):
        second = self.worker._replace(session=self.session.sibling("two"), pid=92, kind="claude-code")
        self.binding["two"] = {"pid": 92, "id": "session-id", "cwd": "/project"}
        self.env["TERMINAL_VIEW_SPARROW"] = json.dumps(self.binding)
        self.rows.append({"agent": "claude", "id": "session-id", "registration": "registered",
                          "activity": {"source": "claude_registration", "state": "working", "kind": None}})
        seats = [self.worker, second]
        with mock.patch.object(time, "time", return_value=20):
            first = self.sample(seats)
        self.inventory.assert_called_once_with("/project")
        self.assertEqual(first[second.source]["state"], "working")
        self.assertEqual(self.sample(seats), first)
        self.inventory.return_value = []
        self.assertEqual(self.sample(seats), {})
        self.inventory.return_value = self.rows
        self.assertGreater(self.sample(seats)[second.source]["since"], 20)

    def test_removing_a_binding_during_read_discards_the_result(self):
        def remove(_cwd):
            self.env["TERMINAL_VIEW_SPARROW"] = "{}"
            return self.rows
        self.inventory.side_effect = remove
        self.assertEqual(self.sample([self.worker]), {})

    def test_cli_is_bounded_and_only_reads_the_inventory(self):
        self.stack.close()
        with mock.patch.object(shutil, "which", return_value="/bin/sparrow"), \
                mock.patch.object(subprocess, "run") as run:
            run.return_value.stdout = b'{"enabled":false}'
            self.assertEqual(self.activity._inventory("/wrong-project"), [])
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0], ["/bin/sparrow", "discovery", "status"])
            run.side_effect = [mock.Mock(stdout=b'{"enabled":true}'),
                               mock.Mock(stdout=json.dumps({"sessions": self.rows}).encode())]
            self.assertEqual(self.activity._inventory("/project"), self.rows)
            self.assertEqual(run.call_args.args[0], ["/bin/sparrow", "--agent", "glance", "list_agents"])
            self.assertEqual(run.call_args.kwargs["cwd"], "/project")
            self.assertLessEqual(run.call_args.kwargs["timeout"], 2)
            run.side_effect = subprocess.TimeoutExpired([], 1)
            self.assertEqual(self.activity._inventory("/project"), [])


@unittest.skipUnless(base.HAVE_TMUX, "tmux is not installed")
class Sending(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.dir = tempfile.mkdtemp(prefix="gl-", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.sock, self.root = os.path.join(self.dir, "s"), Path(self.dir, "records")
        self.addCleanup(self.tmux, "kill-server")
        env = mock.patch.dict(os.environ, {"AGENT_GLANCE_ENABLED": "1", "AGENT_GLANCE_ANSWERS": "1"})
        env.start()
        self.addCleanup(env.stop)
        for where, name, value in ((tv, "LIST_S", 0.1), (glances, "EVERY_S", 0.1), (glances, "OFF_S", 0.1),
                                   (gs, "dialog_gone", lambda *a, **k: False), (glance.answer, "__kwdefaults__",
                                    {**glance.answer.__kwdefaults__, "gone": lambda pane: False})):
            patch = mock.patch.object(where, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.sessions = {n: tv.TerminalSession(self.sock, n, tmux=TMUX) for n in ("one", "two", "secret")}
        for name, session in self.sessions.items():
            self.assertEqual(session.start(["sh", "-c", f"echo screen-{name}; exec cat"], cols=90, rows=20), "started")
        self.logged = []

    def tmux(self, *args):
        return subprocess.run([TMUX, "-S", self.sock, *args], capture_output=True, text=True).stdout.strip()

    def agent(self, name, *payloads, **more):
        """A Claude Code running in that session, as its hooks have reported it; its record's path."""
        path, now = gs.record_path(self.root, f"session-{name}-{len(more)}"), time.time()
        pane, pid = self.tmux("display-message", "-p", "-t", f"={name}:", "#{pane_id} #{pane_pid}").split()

        def change(rec):
            rec.update({"claude": [2, 1, 354], "pid": int(pid), "pane": [self.sock, pane], **more})
            for p in payloads:
                gs.apply(rec, p, now)
        gs.update(path, change, session=f"session-{name}-{len(more)}", now=now)
        return path

    def ask(self, path, given=BASH, call="t1"):
        """The question a waiting hook opens; this process stands in for the hook."""
        def change(rec):
            gs.apply(rec, {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": given,
                           "tool_use_id": call}, time.time())
            return gs.ask(rec, {"tool_name": "Bash", "tool_input": given}, time.time(), waiter=os.getpid())["id"]
        return gs.update(path, change)

    def done(self, path, call="t1"):
        gs.update(path, lambda r: gs.apply(r, {"hook_event_name": "PostToolUse", "tool_use_id": call}, time.time()))

    def given(self, path):
        return [(q["given"] or {}).get("picks") for q in gs.load(path)["questions"]]

    async def connect(self, *names, listed=True, terminals=None):
        terminals = terminals or tv.Terminals([(self.sessions[n], n.title() if listed else None) for n in names])
        self.held = glances.Glances(terminals, self.logged.append, self.root)
        self.addCleanup(self.held.close)
        return await self.again(terminals)

    async def again(self, terminals):
        relay = Relay()
        serving = asyncio.create_task(tv.answer(relay, terminals, self.held))

        async def stop():
            serving.cancel()
            await asyncio.gather(serving, return_exceptions=True)
        self.addAsyncCleanup(stop)
        self.hang_up = stop
        return relay

    def events(self, relay):
        return [f for f in relay.frames if f["type"] == "glance"]

    async def until(self, relay, state, count=1):
        await relay.until(lambda: len([f for f in self.events(relay) if f["event"]["state"] == state]) >= count)
        return [f for f in self.events(relay) if f["event"]["state"] == state][-1]

    async def said(self, relay, question, picks=(("allow",),), request="r1"):
        relay.asked.put_nowait(json.dumps({"type": "glance_answer", "request": request, "question": question,
                                           "picks": picks}))
        found = lambda: [f["result"] for f in relay.frames if f["type"] == "glance_result" and f["request"] == request]
        await relay.until(found)
        return found()[-1]

    async def test_the_listed_agents_are_sent_under_their_lists_ids_and_the_others_are_not(self):
        self.agent("one", {"hook_event_name": "UserPromptSubmit", "prompt": "Fix the login"})
        self.agent("two")
        self.agent("secret", {"hook_event_name": "UserPromptSubmit", "prompt": "hidden words"})
        relay = await self.connect("one", "two")
        await self.until(relay, "working")
        await self.until(relay, "ready")
        await relay.until(lambda: any(f["type"] == "terminals" for f in relay.frames))
        ids = {t["name"]: t["id"] for f in relay.frames if f["type"] == "terminals" for t in f["list"]}
        got = {f["terminal"]: f["event"] for f in self.events(relay)}
        self.assertEqual(set(got), set(ids.values()))
        self.assertEqual((got[ids["One"]]["headline"]["text"], got[ids["One"]]["lines"]), ("Fix the login", ["screen-one"]))
        everything = json.dumps(relay.frames)
        for private in ("hidden", "secret", "session-", self.sock, self.dir, '"%', "npm"):
            self.assertNotIn(private, everything)

    async def test_an_event_is_sent_when_it_changes_and_all_again_on_a_new_connection(self):
        path = self.agent("one")
        relay = await self.connect("one")
        first = await self.until(relay, "ready")
        await asyncio.sleep(0.5)
        self.assertEqual(len(self.events(relay)), 1, "nothing changed")
        gs.update(path, lambda r: gs.apply(r, {"hook_event_name": "UserPromptSubmit", "prompt": "go"}, time.time()))
        await self.until(relay, "working")
        self.tmux("send-keys", "-t", "=one:", "-l", "new-line")
        await relay.until(lambda: "new-line" in self.events(relay)[-1]["event"]["lines"][-1])
        await self.hang_up()
        relay = await self.again(self.held._terminals)
        again = await self.until(relay, "working")
        self.assertEqual((again["terminal"], again["event"]["agent"]), (first["terminal"], first["event"]["agent"]))

    async def test_no_agent_is_sent_more_than_once_a_second(self):
        self.tmux("respawn-pane", "-k", "-t", "=one:", "while :; do date; sleep 0.05; done")
        self.agent("one")
        with mock.patch.object(glances, "EVERY_S", 1.0):
            relay = await self.connect("one")
            await self.until(relay, "ready")
            before, began = len(self.events(relay)), time.monotonic()
            await asyncio.sleep(2.5)
            self.assertLessEqual(len(self.events(relay)) - before, time.monotonic() - began)
            self.assertGreater(len(self.events(relay)), before)

    async def test_an_answer_reaches_the_question_it_names_once(self):
        path = self.agent("one")
        question = self.ask(path)
        relay = await self.connect("one")
        event = (await self.until(relay, "needs_you"))["event"]
        self.assertEqual((event["question"]["id"], event["question"]["detail"], event["question"]["answerable"]),
                         (question, BASH["command"], True))
        self.assertEqual(await self.said(relay, question, [["nonsense"]], "bad"), "invalid")

        async def agent_takes_it():
            while self.given(path) == [None]:
                await asyncio.sleep(0.02)
            gs.update(path, lambda r: gs.take(r, question))
            self.done(path)
        taking = asyncio.create_task(agent_takes_it())
        self.assertEqual(await self.said(relay, question), "applied")
        await taking
        after = self.ask(path, call="t2")           # the very same command, asked again
        self.assertEqual(await self.said(relay, question, [["deny"]], "late"), "gone")
        self.assertEqual(await self.said(relay, question, [["allow"]], "twice"), "applied")
        self.assertEqual((self.given(path), gs.load(path)["questions"][0]["id"]), ([None], after))

    async def test_an_answer_for_an_agent_that_is_not_in_the_list_is_gone(self):
        path = self.agent("secret")
        question = self.ask(path)
        self.agent("one")
        relay = await self.connect("one")
        await self.until(relay, "ready")
        self.assertEqual(await self.said(relay, question), "gone")
        for n, odd in enumerate((None, 7, ["q"], {"id": question}, "")):
            self.assertEqual(await self.said(relay, odd, request=f"odd{n}"), "gone")
        self.assertEqual(self.given(path), [None])

    async def test_with_answers_off_nothing_is_ever_given(self):
        path = self.agent("one")
        question = self.ask(path)
        relay = await self.connect("one")
        await self.until(relay, "needs_you")
        with mock.patch.dict(os.environ, {"AGENT_GLANCE_ANSWERS": "0"}):
            self.assertEqual(await self.said(relay, question), "terminal")
        self.assertEqual(self.given(path), [None])

    async def test_an_answer_that_waited_too_long_is_not_given(self):
        path = self.agent("one")
        question = self.ask(path)
        await self.connect("one")
        self.assertEqual(self.held.answer(question, [["allow"]], time.monotonic() - 6), "terminal")
        with mock.patch.object(glances, "panes", return_value=None):
            self.assertEqual(self.held.answer(question, [["allow"]], time.monotonic()), "terminal", "not seen whose it is")
        self.assertEqual(self.given(path), [None])

    async def test_too_many_answers_at_once_are_refused_and_an_unusable_request_is_ignored(self):
        relay = await self.connect("one")
        with mock.patch.object(glances, "ANSWERING", 0):
            self.assertEqual(await self.said(relay, "q-1"), "terminal")
        for request in (None, 7, "", "x" * 65):
            relay.asked.put_nowait(json.dumps({"type": "glance_answer", "request": request, "question": "q", "picks": []}))
        self.assertEqual(await self.said(relay, "q-1", request="after"), "gone")
        self.assertEqual(len([f for f in relay.frames if f["type"] == "glance_result"]), 2)

    async def test_a_failing_answer_is_logged_by_type_only(self):
        relay = await self.connect("one")
        with mock.patch.object(self.held, "answer", side_effect=RuntimeError("a-secret")):
            relay.asked.put_nowait('{"type":"glance_answer","request":"r","question":"q","picks":[]}')
            for _ in range(100):
                if self.logged:
                    break
                await asyncio.sleep(0.02)
        self.assertEqual(self.logged, ["one: an answer failed (RuntimeError)"])

    async def test_a_terminal_that_leaves_the_list_is_told_to_have_ended_without_its_content(self):
        path = self.agent("one", {"hook_event_name": "UserPromptSubmit", "prompt": "Fix the login"})
        self.ask(path)
        relay = await self.connect("one", "two")
        shown = await self.until(relay, "needs_you")
        self.sessions["one"].stop()
        end = await self.until(relay, "offline")
        self.assertEqual((end["terminal"], end["event"]["agent"]), (shown["terminal"], shown["event"]["agent"]))
        self.assertGreaterEqual(end["event"]["seq"], shown["event"]["seq"])
        self.assertEqual([end["event"][k] for k in ("why", "headline", "lines", "question", "waiting", "answer")],
                         ["ended", None, [], None, 0, None])

    async def test_a_program_that_ended_keeps_its_last_words_and_the_next_one_takes_its_place(self):
        self.tmux("respawn-pane", "-k", "-t", "=one:", "sh -c 'exec cat'; exec sh")
        await asyncio.sleep(0.3)
        shell = self.tmux("display-message", "-p", "-t", "=one:", "#{pane_pid}")
        child = subprocess.run(["pgrep", "-P", shell], capture_output=True, text=True).stdout.split()[0]
        self.agent("one", {"hook_event_name": "UserPromptSubmit", "prompt": "Fix the login"}, pid=int(child))
        relay = await self.connect("one")
        first = await self.until(relay, "working")
        os.kill(int(child), 9)
        end = await self.until(relay, "offline")
        self.assertEqual((end["event"]["headline"]["text"], end["event"]["lines"]), ("Fix the login", []))
        self.agent("one")
        new = await self.until(relay, "ready")
        await asyncio.sleep(0.4)
        self.assertEqual(new["terminal"], first["terminal"])
        self.assertEqual(self.events(relay)[-1], new, "the old one does not end the new one's place")

    async def test_a_record_is_matched_by_its_process_not_by_a_pane_number_alone(self):
        self.agent("secret", {"hook_event_name": "UserPromptSubmit", "prompt": "hidden words"})
        pane = self.tmux("display-message", "-p", "-t", "=one:", "#{pane_id}")
        path = gs.record_path(self.root, "session-secret-0")
        for more in ({"pane": [self.sock, pane]}, {"pane": [self.sock, pane], "pid": 2 ** 22 + 1}, {"pane": None},
                     {"pane": [self.sock + "2", pane]}):
            gs.update(path, lambda r: r.update(more))
            await self.connect("one")
            self.assertEqual(self.held.events(), {}, more)
        # The right process with another server's address would have that server's pane of this number read.
        self.agent("one", pane=[self.sock + "2", pane])
        await self.connect("one")
        self.assertEqual(self.held.events(), {})

    async def test_a_pane_that_moves_while_it_is_read_is_not_sent(self):
        self.agent("one")
        await self.connect("one", "two")
        await self.hang_up()
        real = gs.event

        def moved(rec):
            self.tmux("swap-pane", "-s", "=one:", "-t", "=secret:")
            return real(rec)
        with mock.patch.object(gs, "event", moved):
            self.assertIsNone(self.held.events())

    async def test_an_agent_without_hooks_shows_only_its_lines(self):
        pid = int(self.tmux("display-message", "-p", "-t", "=one:", "#{pane_pid}"))
        real = glances._programs
        for name, kind in (("claude", "claude-code"), ("codex", "codex"), ("vim", None)):
            with mock.patch.object(glances, "_programs", lambda ttys: {**real(ttys), pid: (real(ttys)[pid][0], name)}):
                await self.connect("one")
                got = list(self.held.events().values())
            if kind is None:
                self.assertEqual(got, [])
                continue
            event = got[0]["event"]
            self.assertEqual([event[k] for k in ("kind", "state", "why", "headline", "lines", "question")],
                             [kind, None, "no_hooks", None, ["screen-one"], None])
            self.assertRegex(event["agent"], r"^a-[0-9a-f]{16}$")

    async def test_a_lone_terminal_without_a_list_names_none(self):
        self.agent("one")
        relay = await self.connect("one", listed=False)
        self.assertNotIn("terminal", await self.until(relay, "ready"))

    async def test_a_followed_worker_with_its_own_agent_sends_nothing_until_it_is_let_in(self):
        ws = Path(self.dir, "ws", "state")
        (ws / "workers" / "w").mkdir(parents=True)
        self.tmux("rename-session", "-t", "=secret", "worker-w")
        (ws / "roster.json").write_text(json.dumps({"workers": {"w": {"state": "live", "label": "Own"}}}))
        (ws / "workers" / "w" / "incarnations.json").write_text(json.dumps({"incarnations": [
            {"ended_at": None, "tmux": {"socket": self.sock, "session_name": "worker-w"}}]}))
        (ws / "connections.json").write_text(json.dumps({"schema_version": 1, "connections": [
            {"server": "relay.example", "instance": "w", "gateway_url": "https://relay.example/relay", "token_ref": "r",
             "primary": False, "verified": True, "server_source": "gateway", "added_by": "owner",
             "added_at": "2026-01-01T00:00:00Z", "agent_mxid": "@w:relay.example", "worker": "w"}]}))
        self.agent("worker-w", {"hook_event_name": "UserPromptSubmit", "prompt": "hidden words"})
        question = self.ask(gs.record_path(self.root, "session-worker-w-0"))
        for every, count in ((False, 0), (True, 1)):
            pool = tv.Pool(ws.parent, ("one",), every, lambda text: None)
            await self.connect(terminals=tv.Terminals([(self.sessions["one"], "Main")], pool))
            self.assertEqual(len(self.held.events()), count)
            if not every:
                self.assertEqual(self.held.answer(question, [["allow"]], time.monotonic()), "gone")

    async def test_off_sends_nothing_and_turning_it_off_clears_what_was_shown(self):
        self.agent("one", {"hook_event_name": "UserPromptSubmit", "prompt": "Fix the login"})
        with mock.patch.dict(os.environ, {"AGENT_GLANCE_ENABLED": "0"}):
            relay = await self.connect("one")
            await asyncio.sleep(0.4)
            self.assertEqual(self.events(relay), [])
            self.assertEqual(await self.said(relay, "q-1"), "terminal")
        await self.until(relay, "working")
        with mock.patch.dict(os.environ, {"AGENT_GLANCE_ENABLED": "0"}):
            self.assertIsNone((await self.until(relay, "offline"))["event"]["headline"])
            with mock.patch.object(glances, "SKILL", Path(self.dir)):
                self.assertEqual(self.held.events(), {}, "nor without the skill")

    async def test_a_slow_glance_holds_up_neither_output_nor_keys(self):
        self.agent("one")
        with mock.patch.object(tv, "typing_allowed", lambda: True), \
                mock.patch.object(glances.Glances, "events", lambda held: time.sleep(3) or {}), \
                mock.patch.object(glances.Glances, "answer", lambda held, *a: time.sleep(3) or "gone"):
            relay = await self.connect("one")
            for n in range(40):
                relay.asked.put_nowait(json.dumps({"type": "glance_answer", "request": f"r{n}", "question": "q", "picks": []}))
            relay.ask("open")
            await relay.until(lambda: b"screen-one" in relay.output.get(A, b""))
            relay.asked.put_nowait(json.dumps({"type": "typing", "view": A, "do": "take"}))
            relay.asked.put_nowait(json.dumps({"type": "typing", "view": A, "do": "text", "v": "typed"}))
            began = time.monotonic()
            await relay.until(lambda: b"typed" in relay.output[A])
            self.assertLess(time.monotonic() - began, 2)
            results = [f["result"] for f in relay.frames if f["type"] == "glance_result"]
            self.assertEqual(results, ["terminal"] * (40 - glances.ANSWERING), "the rest are still being looked at")

    async def test_events_let_waiting_output_leave_first(self):
        left = [5000, 5000, 0]
        ws = mock.Mock()
        ws.transport.get_write_buffer_size.side_effect = lambda: left.pop(0)
        await glances._quiet(ws)
        self.assertEqual(left, [])


if __name__ == "__main__":
    sys.exit(unittest.main())
