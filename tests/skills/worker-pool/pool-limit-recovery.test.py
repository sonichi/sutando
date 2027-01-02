"""Usage-limit reset parsing and bounded recovery decisions, without a live pane."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ, isolated_child_env

isolate_os_environ()

import argparse
import contextlib
import io
import json
import os
import subprocess
import shutil
import time
import shlex
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

REPO = Path(__file__).resolve().parents[3]
from _helpers.claude_pane import OnTmux  # noqa: E402
sys.path.insert(0, str(REPO / "skills/worker-pool/scripts"))
import pool_supervise as sup  # noqa: E402

ps = sup.ps
NOW = datetime(2026, 11, 5, 12, tzinfo=timezone.utc).timestamp()


class LimitRecovery(unittest.TestCase):
    def observation(self, reset, work=True):
        text = f"  ⎿  You've hit your weekly limit{reset}\n❯ \n"
        self.assertEqual(sup.classify_pane_text(text), ps.PANE_LIMIT)
        return ps.Observation(ps.STALE, True, watcher_beat=ps.ABSENT, watcher_held=False,
                              work_outstanding=work, pane=ps.PANE_LIMIT,
                              limit_reset_at=sup.pl.reset_at(text, NOW))

    def tick(self, state, obs, now):
        state, decisions = ps.evaluate(state, {"worker": obs}, now, expected_period_s=100000)
        return state, decisions["worker"]

    def test_reset_parser_fallbacks_and_calendar_dates(self):
        self.assertIsNone(sup.pl.reset_at("resets 2pm (Invalid/Timezone)", NOW))
        self.assertIsNone(sup.pl.reset_at("resets someday", NOW))
        self.assertEqual(sup.pl.reset_at("resets tomorrow 2pm (UTC)", NOW), NOW + 26 * 3600)
        self.assertEqual(sup.pl.reset_at("resets 2026-11-05 14:00 (UTC)", NOW), NOW + 7200)

    def test_time_only_reset_uses_next_occurrence(self):
        la = ZoneInfo("America/Los_Angeles")
        now = datetime(2026, 11, 5, 23, tzinfo=la).timestamp()
        for words, day, hour, minute in (("3am", 6, 3, 0), ("3:30am", 6, 3, 30),
                                         ("03:00", 6, 3, 0), ("10pm", 6, 22, 0),
                                         ("11pm", 6, 23, 0), ("11:30pm", 5, 23, 30),
                                         ("today 10pm", 5, 22, 0), ("tomorrow 3am", 6, 3, 0)):
            with self.subTest(words=words):
                self.assertEqual(sup.pl.reset_at(f"resets {words} (America/Los_Angeles)", now),
                                 datetime(2026, 11, day, hour, minute, tzinfo=la).timestamp())
        local_now = datetime(2026, 11, 5, 23).timestamp()
        self.assertEqual(sup.pl.reset_at("resets 3am", local_now),
                         datetime(2026, 11, 6, 3).timestamp())

    def test_time_only_evening_limit_waits_and_retries_after_midnight(self):
        la = ZoneInfo("America/Los_Angeles")
        start = datetime(2026, 11, 5, 23, tzinfo=la).timestamp()
        due = datetime(2026, 11, 6, 3, tzinfo=la).timestamp()
        text = "You've hit your limit · resets 3am (America/Los_Angeles)"
        state, actions = ps.SupervisionState(), []
        for now in range(int(start), int(due + 1), 300):
            reset = sup.pl.reset(text, now)
            obs = ps.Observation(ps.STALE, True, watcher_beat=ps.ABSENT, watcher_held=False,
                                 work_outstanding=True, pane=ps.PANE_LIMIT,
                                 limit_reset_at=reset.at, limit_banner=reset.banner)
            state, action = self.tick(state, obs, now)
            if action != ps.NOTHING:
                actions.append((now, action))
            self.assertEqual(state.workers["worker"].limit_reset_at, due)
        self.assertEqual(actions, [(due, ps.RETRY_LIMIT)])
        self.assertEqual(state.workers["worker"].limit_attempts, 1)

    def test_comma_dated_reset_keeps_its_deadline(self):
        self.assertEqual(sup.pl.reset_at("resets Nov 6, 3am (UTC)", NOW), NOW + 15 * 3600)
        self.assertEqual(sup.pl.reset_at("resets Nov 5, 11:30am (UTC)", NOW), NOW - 1800)

    def test_a_date_with_its_year(self):
        now, want = (datetime(2026, 12, 31, 14, tzinfo=timezone.utc).timestamp(),
                     datetime(2027, 1, 5, 13, tzinfo=timezone.utc).timestamp())
        for words in ("Jan 5, 2027 at 1pm", "Jan 5, 2027, 1pm", "Jan 5, 2027 1:00pm", "Jan 5 at 1pm"):
            with self.subTest(words):
                self.assertEqual(sup.pl.reset_at(f"You've hit your Fable limit · resets {words} (UTC)", now), want)
        self.assertEqual(sup.pl.reset_at("resets Jan 5, 2028 at 1pm (UTC)", now), want + 365 * 86400)
        for wrong in ("Jan 35, 2027 at 1pm", "Foo 5, 2027 at 1pm", "Feb 29, 2027 at 1pm", "Jan 5, 2027 at 13pm"):
            with self.subTest(wrong):
                self.assertIsNone(sup.pl.reset_at(f"resets {wrong} (UTC)", now))

    def test_future_reset_waits_even_without_a_watcher(self):
        obs = self.observation(" · resets Nov 5 at 2pm (UTC)")
        state, action = self.tick(ps.SupervisionState(), obs, NOW)
        self.assertEqual(action, ps.NOTHING)
        state, action = self.tick(state, obs, NOW + 3600)
        self.assertEqual(action, ps.NOTHING)
        state, action = self.tick(state, obs, NOW + 7200)
        self.assertEqual(action, ps.RETRY_LIMIT)

    def test_past_reset_recovers_once_then_backs_off_and_stops(self):
        obs = self.observation(" · resets Nov 5 at 11am (UTC)")
        state, action = self.tick(ps.SupervisionState(), obs, NOW)
        self.assertEqual(action, ps.RETRY_LIMIT)
        state, action = self.tick(state, obs, NOW + 1)
        self.assertEqual(action, ps.NOTHING)
        for delay in (900, 1800, 3600):
            due = state.workers["worker"].limit_next_at
            before = state.last_sample_at
            self.assertEqual(due - (NOW if before == NOW + 1 else before), delay)
            state, action = self.tick(state, obs, due)
            self.assertEqual(action, ps.RETRY_LIMIT)
        state, action = self.tick(state, obs, state.workers["worker"].limit_next_at)
        self.assertEqual(action, ps.ESCALATE)
        state, action = self.tick(state, obs, state.last_sample_at + 10000)
        self.assertEqual(action, ps.NOTHING)

    def test_unknown_reset_waits_and_idle_queue_does_nothing(self):
        obs = self.observation("")
        state, action = self.tick(ps.SupervisionState(), obs, NOW)
        self.assertEqual(action, ps.NOTHING)
        state, action = self.tick(state, obs, NOW + 900)
        self.assertEqual(action, ps.RETRY_LIMIT)
        _, action = self.tick(ps.SupervisionState(), self.observation(" · resets 11am (UTC)", False), NOW)
        self.assertEqual(action, ps.NOTHING)

    def test_state_survives_restart_and_pause(self):
        obs = self.observation(" · resets 11am (UTC)")
        state, _ = self.tick(ps.SupervisionState(), obs, NOW)
        with tempfile.TemporaryDirectory() as directory:
            sup.save_state(directory, state)
            self.assertEqual(sup.load_state(directory), state)
        paused = ps.Observation(ps.STALE, True, paused=True, pane=ps.PANE_LIMIT,
                                work_outstanding=True, limit_reset_at=NOW - 1)
        _, action = self.tick(state, paused, NOW + 900)
        self.assertEqual(action, ps.NOTHING)

    def working(self):
        return ps.Observation(ps.STALE, True, watcher_beat=ps.ABSENT, watcher_held=False,
                              work_outstanding=True, pane=ps.PANE_WORKING, pane_id="spin")

    def test_transient_working_between_refusals_keeps_backoff_and_cap(self):
        limit = self.observation(" · resets Nov 5 at 11am (UTC)")
        state, retries, escalations = ps.SupervisionState(), 0, 0
        for step in range(20):
            state, action = self.tick(state, limit if step % 2 == 0 else self.working(), NOW + 15 * step)
            retries += action == ps.RETRY_LIMIT
        self.assertEqual(retries, 1)
        self.assertEqual(state.workers["worker"].limit_attempts, 1)
        now = NOW + 300
        for _ in range(800):
            now += 15
            state, action = self.tick(state, limit, now)
            retries += action == ps.RETRY_LIMIT
            escalations += action == ps.ESCALATE
            now += 15
            state, _ = self.tick(state, self.working(), now)
        self.assertEqual((retries, escalations), (ps.LIMIT_MAX_ATTEMPTS, 1))

    def test_only_a_finished_turn_ends_the_limit_episode(self):
        state, _ = self.tick(ps.SupervisionState(), self.observation(" · resets Nov 5 at 11am (UTC)"), NOW)
        idle = ps.Observation(ps.LIVE, True, watcher_beat=ps.LIVE, work_outstanding=True, pane=ps.PANE_IDLE)
        state, _ = self.tick(state, idle, NOW + 15)
        ev = state.workers["worker"]
        self.assertEqual((ev.limit_next_at, ev.limit_attempts, ev.limit_reset_at), (None, 0, None))

    def test_yearless_reset_rolls_into_the_next_year(self):
        eve = datetime(2026, 12, 31, 12, tzinfo=timezone.utc).timestamp()
        self.assertEqual(sup.pl.reset_at("resets Jan 1 at 2pm (UTC)", eve),
                         datetime(2027, 1, 1, 14, tzinfo=timezone.utc).timestamp())
        new_year = datetime(2027, 1, 1, 9, tzinfo=timezone.utc).timestamp()
        self.assertEqual(sup.pl.reset_at("resets Dec 31 at 11pm (UTC)", new_year),
                         datetime(2026, 12, 31, 23, tzinfo=timezone.utc).timestamp())
        self.assertEqual(sup.pl.reset_at("resets Nov 5 at 11am (UTC)", NOW), NOW - 3600)
        autumn = datetime(2028, 9, 1, tzinfo=timezone.utc).timestamp()
        self.assertIsNone(sup.pl.reset_at("resets Feb 29 at 2pm (UTC)", autumn))

    def test_unchanged_relative_banner_keeps_its_first_deadline_across_midnight(self):
        text = "  ⎿  You've hit your weekly limit · resets tomorrow 2pm (UTC)\n❯ \n"
        def runner(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, text, "")
        first = datetime(2026, 11, 5, 23, tzinfo=timezone.utc).timestamp()
        due = datetime(2026, 11, 6, 14, tzinfo=timezone.utc).timestamp()
        state = ps.SupervisionState()
        with patch.object(sup, "_open_tmux", return_value=("fixture.sock", "fixture")):
            for now in (first, first + 3600, first + 7200, due):
                kind, frame, reset = sup.observe_pane("/nonexistent", "worker", runner=runner, now=now)
                obs = ps.Observation(ps.STALE, True, watcher_beat=ps.ABSENT, watcher_held=False,
                                     work_outstanding=True, pane=kind, pane_id=frame,
                                     limit_reset_at=reset.at, limit_banner=reset.banner)
                before = state.workers.get("worker")
                state, action = self.tick(state, obs, now)
                if now < due:
                    self.assertEqual((action, state.workers["worker"].limit_next_at), (ps.NOTHING, due))
        self.assertEqual(before.limit_next_at, due)
        self.assertEqual(action, ps.RETRY_LIMIT)

    def test_rearm_routes_then_uses_guarded_line_sender(self):
        import pool_remedy as remedy
        import pool_ask
        with tempfile.TemporaryDirectory() as directory:
            ws = Path(directory)
            wid = sup.wi.new_worker_id()
            sup.wi.create_worker(ws, runtime="claude", cwd=str(ws), host="fixture",
                session_id="11111111-1111-4111-8111-111111111111", worker_id=wid)
            sup.pr.register_worker(ws, wid, "fixture-worker")
            pool_ask.ask(ws, wid, "Outstanding fixture work")
            calls = []
            def runner(argv, **kwargs):
                calls.append(argv)
                if argv[0] == "tmux":
                    return subprocess.CompletedProcess(argv, 0, "You've hit your weekly limit\n❯ \n", "")
                self.assertEqual(argv[:2], ["bash", str(REPO / "scripts/tmux-send-line.sh")])
                self.assertIn("--refuse-if-pending", argv)
                self.assertIn("--socket", argv)
                return subprocess.CompletedProcess(argv, 0, "sent", "")
            with patch.object(remedy.sup, "_open_tmux", return_value=("fixture.sock", "fixture-worker")):
                result = remedy.apply(ws, REPO, {wid: remedy.ps.RETRY_LIMIT}, runner=runner)
            delivered = result["rearms"][wid]
            self.assertEqual(delivered["outcome"], "rearm-sent")
            self.assertEqual(len(calls), 2)
            self.assertTrue(sup.pd.find(ws, wid, delivered["task_id"]))
            payload = sup.pd.read_payload(ws, delivered["task_id"])
            self.assertIn("Re-arm your session-role task watcher", payload)
            for frame in ("You've hit your weekly limit\n❯ owner draft\n", "❯ \n", ""):
                def changed(argv, **kwargs):
                    self.assertEqual(argv[0], "tmux", "changed panes must never send")
                    return subprocess.CompletedProcess(argv, 0, frame, "")
                with patch.object(remedy.sup, "_open_tmux", return_value=("fixture.sock", "fixture-worker")):
                    refused = remedy.retry_limit(ws, REPO, wid, runner=changed)
                self.assertEqual(refused["outcome"], "pane-changed-or-pending")
            with patch.object(remedy.sup, "_open_tmux", return_value=(None, "fixture-worker")):
                self.assertEqual(remedy.retry_limit(ws, REPO, wid)["outcome"], "unsupported-or-no-session")
            with patch.object(remedy.sup, "_open_tmux", return_value=("fixture.sock", "fixture-worker")):
                with patch.object(remedy.subprocess, "run", side_effect=OSError("capture failed")):
                    self.assertEqual(remedy.retry_limit(ws, REPO, wid)["outcome"], "capture-failed")
                ask = remedy._sibling("pool_ask")
                with patch.object(ask, "ask", side_effect=ValueError("routing failed")):
                    self.assertEqual(remedy.retry_limit(ws, REPO, wid, runner=runner)["outcome"], "delivery-failed")
                with patch.object(remedy.sup, "is_paused", side_effect=[False, True]):
                    self.assertEqual(remedy.retry_limit(ws, REPO, wid, runner=runner)["outcome"], "rearm-queued")
                def failed_sender(argv, **kwargs):
                    if argv[0] == "tmux":
                        return runner(argv, **kwargs)
                    raise subprocess.TimeoutExpired(argv, 60)
                self.assertEqual(remedy.retry_limit(ws, REPO, wid, runner=failed_sender)["outcome"], "wake-failed")
            sup.set_paused(ws, wid, True)
            self.assertEqual(remedy.retry_limit(ws, REPO, wid)["outcome"], "no-work-or-paused")

    @unittest.skipUnless(shutil.which("tmux"), "tmux required")
    def test_real_guarded_sender_wakes_an_isolated_limit_pane(self):
        import pool_remedy as remedy
        import pool_ask
        with tempfile.TemporaryDirectory() as directory:
            ws = Path(directory)
            socket = str(ws / "tmux.sock")
            received = ws / "received.txt"
            script = ws / "fixture.py"
            script.write_text("from pathlib import Path\n"
                              "rule = '─' * 60\n"
                              "print(\"❯ check the inbox\\n  ⎿  You've hit your weekly limit · resets 9pm\\n\")\n"
                              "print(rule + '\\n\\n' + rule + '\\n  ⏵⏵ bypass permissions on', end='\\x1b[2A\\r', flush=True)\n"
                              f"Path({str(received)!r}).write_text(input('❯ '))\n"
                              "import time; time.sleep(30)\n")
            cmd = ["tmux", "-S", socket]
            subprocess.run(cmd + ["-f", "/dev/null", "new-session", "-d", "-s", "fixture", "-x", "200", "-y", "20",
                f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}"], check=True)
            try:
                for _ in range(100):
                    frame = subprocess.run(cmd + ["capture-pane", "-p", "-t", "fixture"],
                                           capture_output=True, text=True).stdout
                    if "❯" in frame:
                        break
                    time.sleep(0.05)
                self.assertIn("❯", frame)
                wid = sup.wi.new_worker_id()
                sup.wi.create_worker(ws, runtime="claude", cwd=str(ws), host="fixture",
                    session_id="11111111-1111-4111-8111-111111111111", worker_id=wid)
                sup.pr.register_worker(ws, wid, "fixture-worker")
                pool_ask.ask(ws, wid, "Outstanding fixture work")
                with patch.object(remedy.sup, "_open_tmux", return_value=(socket, "fixture")):
                    result = remedy.retry_limit(ws, REPO, wid)
                self.assertEqual(result["outcome"], "rearm-sent", result)
                for _ in range(100):
                    if received.exists():
                        break
                    time.sleep(0.05)
                self.assertIn(result["task_id"], received.read_text())
                self.assertTrue(sup.pd.find(ws, wid, result["task_id"]))
            finally:
                subprocess.run(cmd + ["kill-server"], capture_output=True)

    def test_recovery_probe_keeps_the_folder_with_the_room_handoff_on(self):
        import os
        import pool_remedy as remedy
        ask = remedy._sibling("pool_ask")
        ph = ask._sibling("pool_handoff")
        with tempfile.TemporaryDirectory() as directory:
            ws = Path(directory)
            wid = sup.wi.new_worker_id()
            sup.wi.create_worker(ws, runtime="claude", cwd=str(ws), host="fixture",
                session_id="11111111-1111-4111-8111-111111111111", worker_id=wid)
            sup.pr.register_worker(ws, wid, "fixture-worker")
            ask.ask(ws, wid, "Outstanding fixture work")
            rows = [{"instance": "core", "server": "srv", "agent_mxid": "@core:srv"},
                    {"instance": "w", "server": "srv", "agent_mxid": "@w:srv", "worker": wid}]
            room_calls = []

            def room(argv):
                room_calls.append(argv)
                return subprocess.CompletedProcess(argv, 0, '{"ok": true, "event_id": "$e", "posted": true}', "")

            def runner(argv, **kwargs):
                if argv[0] == "tmux":
                    return subprocess.CompletedProcess(argv, 0, "You've hit your weekly limit\n❯ \n", "")
                return subprocess.CompletedProcess(argv, 0, "sent", "")
            env = {ph.FLAG: "1", ph.ROOM: "!r:srv", ph.ROOM_CLI: "/fixture/room_cli.py"}
            with patch.dict(os.environ, env), patch.object(ph, "_rows", lambda ws: rows), \
                    patch.object(ph, "_default_runner", room), \
                    patch.object(remedy.sup, "_open_tmux", return_value=("fixture.sock", "fixture-worker")):
                self.assertIsNotNone(ph.route_for(ws, wid, sender=sup.pr.CORE, core=sup.pr.CORE),
                                     "control: an ordinary ask to this worker would go to the room")
                result = remedy.retry_limit(ws, REPO, wid, runner=runner)
            self.assertEqual(result["outcome"], "rearm-sent", result)
            self.assertEqual(room_calls, [], "the probe never posts a room hand-off")
            self.assertTrue(sup.pd.find(ws, wid, result["task_id"]), "the probe's payload is routed")

    @unittest.skipUnless(shutil.which("tmux"), "tmux required")
    def test_sender_refuses_a_pane_that_turned_busy_after_routing(self):
        import pool_remedy as remedy
        import pool_ask
        frames = {"working": "✳ Moonwalking… (15s · esc to interrupt)",
                  "dialog": None}
        for name, above in frames.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                ws = Path(directory)
                socket = str(ws / "tmux.sock")
                received = ws / "received.txt"
                script = ws / "fixture.py"
                if above is None:
                    body = ("import sys\nsys.stdout.write('❯ \\n Do you want to make this edit?\\n'"
                            "' Enter to confirm · Esc to cancel\\n')\nsys.stdout.flush()\n"
                            f"from pathlib import Path\nPath({str(received)!r}).write_text(sys.stdin.readline())\n")
                else:
                    body = (f"print({above!r})\nfrom pathlib import Path\n"
                            f"Path({str(received)!r}).write_text(input('❯ '))\n")
                script.write_text(body + "import time; time.sleep(30)\n")
                cmd = ["tmux", "-S", socket]
                subprocess.run(cmd + ["-f", "/dev/null", "new-session", "-d", "-s", "fixture",
                    f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}"], check=True)
                try:
                    for _ in range(100):
                        frame = subprocess.run(cmd + ["capture-pane", "-p", "-t", "fixture"],
                                               capture_output=True, text=True).stdout
                        if "❯" in frame:
                            break
                        time.sleep(0.05)
                    self.assertNotEqual(sup.classify_pane_text(frame), ps.PANE_LIMIT)
                    wid = sup.wi.new_worker_id()
                    sup.wi.create_worker(ws, runtime="claude", cwd=str(ws), host="fixture",
                        session_id="11111111-1111-4111-8111-111111111111", worker_id=wid)
                    sup.pr.register_worker(ws, wid, "fixture-worker")
                    pool_ask.ask(ws, wid, "Outstanding fixture work")
                    def stale_capture(argv, **kwargs):
                        if argv[0] == "tmux":
                            return subprocess.CompletedProcess(argv, 0, "You've hit your weekly limit\n❯ \n", "")
                        return subprocess.run(argv, **kwargs)
                    with patch.object(remedy.sup, "_open_tmux", return_value=(socket, "fixture")):
                        result = remedy.retry_limit(ws, REPO, wid, runner=stale_capture)
                    self.assertEqual((result["outcome"], result["send_code"]), ("wake-refused", 8), result)
                    time.sleep(0.3)
                    self.assertFalse(received.exists() and received.read_text().strip())
                finally:
                    subprocess.run(cmd + ["kill-server"], capture_output=True)


@unittest.skipUnless(shutil.which("tmux"), "tmux required")
class RecoveryLine(OnTmux):
    """The line that wakes a worker at its limit, on a real tmux with the shared sender, in a narrow pane as well."""

    def own_folders(self, ws, wid):
        """The record of a worker that was switched to folders of its own."""
        import connections as C
        C.record_path(ws).parent.mkdir(parents=True, exist_ok=True)
        rows = [{"server": "srv.example", "instance": i, "gateway_url": "https://chat.srv.example",
                 "token_ref": f"AG2_REMOTE_TOKEN_{i.upper()}", "primary": not w, "added_by": "owner", "verified": True,
                 "added_at": "2026-11-16T00:00:00Z", "server_source": "gateway", "agent_mxid": f"@{i}:srv.example",
                 **({"worker": w, "dirs": "own"} if w else {})} for i, w in (("core", ""), ("w", wid))]
        C.record_path(ws).write_text(json.dumps({"schema_version": 1, "connections": rows}))
        self.assertIsNotNone(C.worker_dirs(wid, ws))

    def started(self, env):
        """The session's own environment, as its launcher sets it."""
        for name, value in env.items():
            subprocess.run(["tmux", "-S", self.sock, "set-environment", "-t", self.SEAT, name, value], check=True)

    def worker(self):
        """(workspace, id) of a worker at its limit that owes work, on the shared folders."""
        import pool_ask
        import spawn_worker as spawn
        self.pane(limit=True)
        ws, wid = self.dir / "ws", sup.wi.new_worker_id()
        sup.wi.create_worker(ws, runtime="claude", cwd=str(ws), host="fixture",
                             session_id="11111111-1111-4111-8111-111111111111", worker_id=wid)
        sup.pr.register_worker(ws, wid, "fixture-worker")
        self.started(spawn.inbox_env(ws, wid))
        pool_ask.ask(ws, wid, "Outstanding fixture work", allow_handoff=False)
        return ws, wid

    def pressed(self):
        """A worker whose restart card was pressed: sets ws, wid, card, and the stand-in restart with its answers."""
        import detached_action as da
        import pool_remedy as remedy
        from hitl.schema import ActionReply
        self.wc, self.da, self.remedy = remedy.wc, da, remedy
        self.ws, self.wid = self.worker()
        self.own_folders(self.ws, self.wid)
        for p in (patch.object(remedy.sup, "_open_tmux", return_value=(self.sock, self.SEAT)),
                  patch.object(remedy.sup, "work_outstanding", return_value=True)):
            p.start()
            self.addCleanup(p.stop)
        for _ in range(2):
            out = remedy.apply(self.ws, REPO, {self.wid: ps.RETRY_LIMIT})["rearms"][self.wid]
            self.assertEqual((out["outcome"], out["card"]), ("restart-needed", "carded"))
        self.cards, self.asked, self.answer = self.wc.manager_for(self.ws), [], {"result": "dispatched"}
        self.card, = self.cards.active()
        self.assertEqual((self.drive(), self.asked), ({}, []), "not without a press")
        self.press = lambda: self.cards.apply_action(ActionReply(
            hitl_id=self.card.id, expected_revision=self.card.revision, action_id=self.wc.RESTART_ACTION, guard=self.card.guard))
        self.press()

    def drive(self):
        def dispatch(_ws, _repo, worker, key, at_rest):
            self.assertTrue(at_rest)
            self.assertEqual(self.da.status(self.ws, key).state, self.da.RUNNING, "on record before it is started")
            self.asked.append(key)
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer
        return self.wc.drive_restarts(self.ws, REPO, dispatch=dispatch)

    def said(self):
        """What the pressed card says at its end."""
        return self.cards.get(self.card.id).wire_outcome()

    def test_a_press_restarts_the_worker_once_and_the_card_ends_when_the_restart_has_reported(self):
        import spawn_worker as spawn
        self.pressed()
        self.assertIn("started before it got its own folders", self.card.message)
        self.assertEqual([a.label for a in self.card.actions][0], "Restart this worker")
        self.assertEqual(self.wc.resolve_cleared(self.ws, {self.wid}), [], "its pane says nothing about it")
        with patch.object(self.wc, "session_inbox", return_value=None):
            self.assertEqual((self.drive(), self.asked), ({self.card.id: "waiting"}, []), "tmux does not answer")
        for _ in range(3):
            self.assertEqual((self.drive(), len(self.asked)), ({self.card.id: "started"}, 1))
        self.da.report(self.ws, self.asked[0], self.da.DONE)
        with patch.object(self.wc.manager_for(self.ws).store.__class__, "save", side_effect=OSError("disk full")):
            self.assertEqual(self.drive(), {self.card.id: "error: OSError"})
        self.assertEqual((self.drive(), len(self.asked)), ({self.card.id: "restarted"}, 1), "closing it failed once: still one start")
        self.assertEqual((self.said(), self.drive()), ({"state": "done"}, {}))
        # A new card, and the worker is restarted some other way before the press is seen.
        self.remedy.apply(self.ws, REPO, {self.wid: ps.RETRY_LIMIT})
        self.card, = self.cards.active()
        self.press()
        self.started(spawn.inbox_env(self.ws, self.wid))
        self.assertEqual((self.drive(), len(self.asked)), ({self.card.id: "not-needed"}, 1))

    def test_a_press_waits_while_the_worker_is_in_a_turn_or_has_background_work(self):
        self.pressed()
        foot = "\n❯ \n⏵⏵ bypass permissions on (shift+tab to cycle)"
        limit = "  ⎿  You've hit your session limit · resets 12:10pm"
        for name, screen, goes in (("turn", "✻ Thinking… (12s · esc to interrupt)" + foot, False),
                                   ("turn under the old banner", f"{limit}\n✻ Thinking… (12s · esc to interrupt)" + foot, False),
                                   ("background", "Done." + foot + " · 2 shells", False), ("question", " Do you want to proceed?\n ❯ 1. Yes\n   2. No\n Esc to cancel", False),
                                   ("unread", "", False), ("idle", "Done." + foot, True), ("limit", limit + foot, True)):
            with self.subTest(name), patch.object(self.wc, "capture", return_value=screen):
                self.assertIs(self.wc.not_at_rest(self.ws, self.wid) is None, goes)
                if not goes:
                    self.assertEqual((self.drive(), self.asked), ({self.card.id: "waiting"}, []))
        self.assertEqual(self.drive(), {self.card.id: "started"}, "the real pane stands at its limit")
        with patch.object(self.wc, "session_inbox", return_value=None):
            self.assertIn("tmux", self.wc.not_at_rest(self.ws, self.wid))
        for screen, goes in (("◦ Working (2m • esc to interrupt)\n› \n", False), ("\x1b[1m›\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m\n⏵⏵ bypass permissions on\n", True)):
            with self.subTest(codex=screen), patch.object(self.wc, "worker_runtime", return_value="codex"), \
                    patch.object(self.wc, "capture", return_value=screen):
                self.assertIs(self.wc.not_at_rest(self.ws, self.wid) is None, goes)

    def test_a_press_that_waits_long_says_on_the_card_for_what_until_it_starts(self):
        self.pressed()
        self.assertIn("or has background work, once that has ended", self.card.message)
        now, foot = time.time(), "Done.\n❯ \n⏵⏵ bypass permissions on (shift+tab to cycle)"
        text = lambda: self.cards.get(self.card.id).message
        def sweep(after, screen):
            with patch.object(self.wc.time, "time", return_value=now + after), patch.object(self.wc, "capture", return_value=screen):
                self.assertEqual(self.drive(), {self.card.id: "waiting"})
        sweep(0, foot + " · 2 shells")
        sweep(1500, foot + " · 2 shells")
        self.assertEqual(text(), self.card.message, "not before half an hour")
        at = self.cards.get(self.card.id).revision
        sweep(1860, foot + " · 2 shells")
        self.assertIn("It still waits for its background work (2 shells).", text())
        sweep(2160, foot + " · 2 shells")
        self.assertEqual(self.cards.get(self.card.id).revision, at + 1, "shown once, not anew at each sweep")
        sweep(2460, "✻ Thinking… (12s · esc to interrupt)\n" + foot)
        self.assertIn("It still waits for the end of its turn.", text())
        self.assertNotIn("2 shells", text())
        self.assertEqual((self.drive(), text()), ({self.card.id: "started"}, self.card.message))

    def test_only_failed_tries_in_a_row_count(self):
        import pool_manage as manage
        self.pressed()
        self.answer = manage.Refused("no readable roster")
        for _ in range(2):
            self.assertEqual(self.drive(), {self.card.id: "error: Refused"})
        with patch.object(self.wc, "capture", return_value="✻ Thinking… (12s · esc to interrupt)\n❯ \n⏵⏵ bypass permissions on"):
            for _ in range(10):
                self.assertEqual(self.drive(), {self.card.id: "waiting"})
        self.assertEqual(self.drive(), {self.card.id: "error: Refused"})
        self.assertEqual(self.cards.get(self.card.id).status, "in_progress")

    def test_the_restart_itself_looks_again_before_it_ends_the_session(self):
        import pool_manage as manage
        self.pressed()
        key = "pool-restart:x"
        for screen, reached in (("✻ Thinking… (12s · esc to interrupt)\n❯ \n⏵⏵ bypass permissions on", False), (None, True)):
            self.da.begin(self.ws, key)
            shown = patch.object(self.wc, "capture", return_value=screen) if screen else contextlib.nullcontext()
            with shown, patch.dict(os.environ, {"SUTANDO_DETACHED_KEY": key}), \
                    patch.object(manage.sup, "run_socket", return_value=self.sock), \
                    patch.object(manage.sw, "session_state", return_value="exists"), \
                    patch.object(manage, "take_down_held", return_value={"down": True, "sessions": {}}) as down, \
                    patch.object(manage.rem, "restart", return_value={"result": "restarted", "detail": ""}):
                out = manage.retry(self.ws, REPO, self.wid, at_rest=True)
            self.assertEqual((down.called, out["result"]), (reached, "restarted" if reached else "skipped"))
            end = self.da.status(self.ws, key)
            self.assertEqual((end.state, end.reason), (self.da.DONE, None) if reached else (self.da.FAILED, self.wc.NOT_NOW))
        # A turn that began in between: the sweep asks again, and the owner is told nothing yet.
        self.drive()
        self.da.report(self.ws, self.asked[0], self.da.FAILED, reason=self.wc.NOT_NOW)
        self.assertEqual((self.drive(), len(self.asked)), ({self.card.id: "started"}, 2))
        # Stopped in between: nothing is touched, the pause stays, and the next sweep says so.
        self.remedy.sup.set_paused(self.ws, self.wid, True)
        with patch.dict(os.environ, {"SUTANDO_DETACHED_KEY": self.asked[0]}), patch.object(manage, "take_down_held") as down:
            manage.retry(self.ws, REPO, self.wid, at_rest=True)
        self.assertEqual((down.called, self.remedy.sup.is_paused(self.ws, self.wid)), (False, True))
        self.assertEqual(self.drive(), {self.card.id: "failed"})
        self.assertIn("stopped or retired", self.said()["text"])

    def test_a_worker_paused_between_the_press_and_the_sweep_is_left_alone_and_the_owner_reads_why(self):
        self.pressed()
        self.remedy.sup.set_paused(self.ws, self.wid, True)
        self.assertEqual((self.drive(), self.asked), ({self.card.id: "failed"}, []))
        self.assertEqual(self.said()["state"], "failed")
        self.assertIn("stopped or retired before the restart began. Once you enable it", self.said()["text"])
        self.assertEqual(self.cards.active(), [], "no new card: enabling it starts it afresh")

    def test_a_restart_that_fails_or_never_answers_is_told_and_a_new_card_asks_again(self):
        ends = {"refused at once": "the worker is stopped", "failed later": "I could not restart it: the seat did not start",
                "never answered": "nothing came back"}
        for name, why in ends.items():
            with self.subTest(name):
                self.pressed()
                if name == "refused at once":
                    self.answer = {"result": "failed", "why": why}
                else:
                    self.assertEqual(self.drive(), {self.card.id: "started"})
                    key, = self.asked
                    if name == "failed later":
                        self.da.report(self.ws, key, self.da.FAILED, reason=why)
                    else:                       # as after a crash between the note and the start
                        self.da.begin(self.ws, key, now=time.time() - self.da.DEADLINE_S - 1)
                self.assertEqual((self.drive(), len(self.asked)), ({self.card.id: "failed"}, 1))
                self.assertIn(why, self.said()["text"])
                again, = self.cards.active()
                self.assertNotEqual((again.id, again.status), (self.card.id, "in_progress"))
                self.assertEqual((self.drive(), len(self.asked)), ({}, 1), "nothing without a new press")

    def test_an_unreadable_list_of_workers_stops_only_this_card_and_is_told_in_the_end(self):
        import pool_manage as manage
        for where in ("at the look", "at the start"):
            with self.subTest(where):
                self.pressed()
                self.answer = manage.Refused("no readable roster; no workers to manage")
                unread = patch.object(self.remedy.sup.pr, "load_roster", return_value=None) if where == "at the look" else contextlib.nullcontext()
                with unread:
                    for _ in range(self.wc.RESTART_TRIES - 1):
                        self.assertTrue(self.drive()[self.card.id].startswith("error: "))
                        self.assertEqual(self.cards.get(self.card.id).status, "in_progress")
                    self.assertEqual(self.drive(), {self.card.id: "failed"})
                self.assertRegex(self.said()["text"], "list of workers can't be read|no readable roster")

    def test_the_rest_of_every_sweep_runs_while_the_list_of_workers_cannot_be_read_at_the_start(self):
        import pool_manage as manage
        self.pressed()
        for _ in range(2):
            out = io.StringIO()
            with patch.object(manage, "_worker", side_effect=manage.Refused("no readable roster")), \
                    patch.object(self.remedy, "ensure_supervisors", return_value={}), \
                    patch.object(self.remedy, "ensure_input_watches", return_value={}), \
                    patch.object(self.remedy, "account_move_step", return_value={"result": "ran"}), \
                    contextlib.redirect_stdout(out):
                self.remedy._sweep(argparse.Namespace(workspace=self.ws, repo=REPO, resume=False, recipient=None, dry_run=False))
            told = json.loads(out.getvalue())
            self.assertEqual((told["restarts"], told["account_move"]), ({self.card.id: "error: Refused"}, {"result": "ran"}))

    def test_the_start_hands_over_its_key_and_that_it_must_be_at_rest(self):
        import pool_manage as manage
        ws, wid = self.worker()
        started = []
        with patch.dict(os.environ, {"SUTANDO_RECOVERY_GATE": "an old claim"}):
            out = manage.dispatch_retry(ws, REPO, wid, key="k1", at_rest=True, popen=lambda argv, **kw: started.append((argv, kw)))
        (argv, kw), = started
        self.assertNotIn("SUTANDO_RECOVERY_GATE", kw["env"], "another restart's claim would end this one")
        self.assertEqual((out["result"], kw["env"]["SUTANDO_DETACHED_KEY"], kw["env"]["PATH"]), ("dispatched", "k1", os.environ["PATH"]))
        with patch.object(manage, "retry", return_value={"result": "restarted"}) as retry, patch("time.sleep"), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(manage.main(argv[2:]), 0)
        self.assertIs(retry.call_args.kwargs["at_rest"], True)

    def test_the_card_goes_once_the_session_has_the_right_inbox_again(self):
        import connections as C
        import pool_remedy as remedy
        import spawn_worker as spawn
        for way in ("restarted", "switched back"):
            with self.subTest(way):
                ws, wid = self.worker()
                self.own_folders(ws, wid)
                with patch.object(remedy.sup, "_open_tmux", return_value=(self.sock, self.SEAT)), \
                        patch.object(remedy.sup, "work_outstanding", return_value=True):
                    remedy.apply(ws, REPO, {wid: ps.RETRY_LIMIT})
                    card, = remedy.wc.manager_for(ws).active()
                    record = C.record_path(ws).read_text()
                    C.record_path(ws).write_text("{broken")
                    self.assertEqual(remedy.wc.resolve_cleared(ws, {wid}), [], "a record that can't be read says nothing")
                    C.record_path(ws).write_text(record if way == "restarted" else record.replace(', "dirs": "own"', ""))
                    if way == "restarted":
                        self.started(spawn.inbox_env(ws, wid))
                    self.assertEqual(remedy.wc.resolve_cleared(ws, set()), [card.id])

    def test_a_healthy_worker_whose_record_could_not_be_read_for_a_moment_is_woken(self):
        import connections as C
        import pool_ask
        import pool_remedy as remedy
        import spawn_worker as spawn
        ws, wid = self.worker()
        self.own_folders(ws, wid)
        self.started(spawn.inbox_env(ws, wid))
        real, blind = C._read_record, [True]
        written = pool_ask.ask

        def ask(*a, **k):
            blind.clear()
            return written(*a, **k)

        def read(path):
            if blind:
                raise OSError("busy")
            return real(path)
        with patch.object(remedy.sup, "_open_tmux", return_value=(self.sock, self.SEAT)), \
                patch.object(remedy.sup, "work_outstanding", return_value=True), \
                patch.object(C, "_read_record", read), patch.object(pool_ask, "ask", ask):
            result = remedy.retry_limit(ws, REPO, wid)
        self.assertEqual((result["outcome"], self.got()), ("rearm-sent", f"TASK_FILE: $SUTANDO_TASKS_DIR/{result['task_id']}.txt\n"))

    def test_a_worker_switched_while_its_task_is_written_gets_no_line(self):
        import spawn_worker as spawn
        import pool_remedy as remedy
        import pool_ask
        self.pane(limit=True)
        ws = self.dir / "ws"
        wid = sup.wi.new_worker_id()
        sup.wi.create_worker(ws, runtime="claude", cwd=str(ws), host="fixture",
                             session_id="11111111-1111-4111-8111-111111111111", worker_id=wid)
        sup.pr.register_worker(ws, wid, "fixture-worker")
        self.started(spawn.inbox_env(ws, wid))
        real = pool_ask.ask

        def switched(*a, **k):
            self.own_folders(ws, wid)
            return real(*a, **k)
        with patch.object(remedy.sup, "_open_tmux", return_value=(self.sock, self.SEAT)), \
                patch.object(remedy.sup, "work_outstanding", return_value=True), patch.object(pool_ask, "ask", switched):
            result = remedy.retry_limit(ws, REPO, wid)
        self.assertEqual((result["outcome"], self.box(), self.got("enters")), ("restart-needed", "", ""), result)

    def test_a_worker_switched_to_its_own_folders_without_a_restart_gets_no_line(self):
        import connections as C
        import spawn_worker as spawn
        import pool_remedy as remedy
        import pool_ask
        for started, why, outcome in ((True, "started before the worker got its own folders", "restart-needed"),
                                      (False, "did not say which inbox", "inbox-unread")):
            with self.subTest(why):
                self.pane(limit=True)
                ws = self.dir / "ws"
                wid = sup.wi.new_worker_id()
                sup.wi.create_worker(ws, runtime="claude", cwd=str(ws), host="fixture",
                                     session_id="11111111-1111-4111-8111-111111111111", worker_id=wid)
                sup.pr.register_worker(ws, wid, "fixture-worker")
                if started:
                    self.started(spawn.inbox_env(ws, wid))
                self.own_folders(ws, wid)
                pool_ask.ask(ws, wid, "Outstanding fixture work", allow_handoff=False)
                with patch.object(remedy.sup, "_open_tmux", return_value=(self.sock, self.SEAT)), \
                        patch.object(remedy.sup, "work_outstanding", return_value=True):
                    waiting = lambda: sorted(p.name for d in (ws / "tasks", C.worker_dirs(wid, ws)[0]) for p in Path(d).glob("task-*.txt"))
                    before = waiting()
                    results = [remedy.retry_limit(ws, REPO, wid) for _ in range(3)]
                result = results[-1]
                self.assertEqual(waiting(), before, "no recovery task piles up")
                self.assertEqual({r["outcome"] for r in results}, {outcome}, results)
                self.assertIn(why, result["why"])
                self.assertEqual((self.box(), self.got("enters")), ("", ""))

    def test_it_is_sent_in_a_narrow_pane_and_names_the_task_the_worker_opens(self):
        import os
        import spawn_worker as spawn
        import pool_remedy as remedy
        import pool_ask
        for columns in (100, 80):
            for own in (False, True):
                with self.subTest(columns=columns, own_folders=own):
                    self.pane(limit=True, wraps=True, columns=columns)
                    ws = self.dir / "ws"
                    wid = sup.wi.new_worker_id()
                    sup.wi.create_worker(ws, runtime="claude", cwd=str(ws), host="fixture",
                                         session_id="11111111-1111-4111-8111-111111111111", worker_id=wid)
                    sup.pr.register_worker(ws, wid, "fixture-worker")
                    if own:
                        self.own_folders(ws, wid)
                    self.started(spawn.inbox_env(ws, wid))
                    pool_ask.ask(ws, wid, "Outstanding fixture work", allow_handoff=False)
                    with patch.object(remedy.sup, "_open_tmux", return_value=(self.sock, self.SEAT)), \
                            patch.object(remedy.sup, "work_outstanding", return_value=True):
                        result = remedy.retry_limit(ws, REPO, wid)
                    self.assertEqual(result["outcome"], "rearm-sent", self.screen())
                    line = self.got().strip()
                    # As the worker's own shell reads it, with the environment its launcher gives the session.
                    env = isolated_child_env(**spawn.inbox_env(ws, wid))
                    opened = subprocess.run(["bash", "-c", f'cat "{line.removeprefix("TASK_FILE: ")}"'], env=env,
                                            capture_output=True, text=True)
                    self.assertIn(f"id: {result['task_id']}\n", opened.stdout, line + opened.stderr)
                    self.assertIn("Re-arm your session-role task watcher", opened.stdout)


if __name__ == "__main__":
    unittest.main()
