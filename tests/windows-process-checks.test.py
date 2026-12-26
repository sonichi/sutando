"""Exercise process decisions with synthetic owners. No signal is sent."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ(SUTANDO_TELEMETRY="0")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import agent_turn
import connections
import holder_lock
import outbox
import owner_channel
import pane_typist
import services_status


class ProcessChecks(unittest.TestCase):
    def test_decisions(self):
        for state, expected in ((outbox.OwnerState.ALIVE, True),
                                (outbox.OwnerState.DEAD, False),
                                (outbox.OwnerState.UNKNOWN, None)):
            seen = outbox.ProcessIdentity(41, state)
            with self.subTest(state=state), patch.object(os, "name", "nt"), \
                    patch.object(os, "kill", side_effect=AssertionError), \
                    patch.object(outbox, "process_identity", return_value=seen):
                self.assertIs(holder_lock._pid_alive(41), expected)
                with patch.object(holder_lock, "start_time", side_effect=AssertionError):
                    self.assertIs(holder_lock.verify_lineage(41, "old"), False if expected is False else None)
                self.assertIs(connections._writer_gone({"pid": 41}), None if expected is None else not expected)
                self.assertIs(connections._no_longer_our_child(41), expected is False)
                self.assertIs(services_status._real_pid_alive(41), expected)

    @unittest.skipIf(os.name == "nt", "these modules load only on a Unix host")
    def test_the_lifecycle_and_the_package_decide_the_same_way(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packages" / "ag2-sparrow"))
        import task_lifecycle
        from ag2_sparrow import outbox as packaged, task_io
        from ag2_sparrow.adapters.hatch import cli
        for name, value in (("ALIVE", True), ("DEAD", False), ("UNKNOWN", None)):
            with self.subTest(state=name), patch.object(os, "name", "nt"), \
                    patch.object(os, "kill", side_effect=AssertionError), \
                    patch.object(outbox, "process_identity",
                                 return_value=outbox.ProcessIdentity(41, outbox.OwnerState[name])), \
                    patch.object(packaged, "process_identity",
                                 return_value=packaged.ProcessIdentity(41, packaged.OwnerState[name])):
                self.assertIs(task_lifecycle._dead_or_unobserved(41), False if value is False else None)
                self.assertIs(task_io.pid_alive(41), value is not False)
                self.assertIs(cli._pid_answers(41), value)

    def test_connection_and_promotion_need_a_recent_poll_when_the_writer_is_unknown(self):
        row = {"instance": "demo"}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "state" / connections.sidecar_name("demo")
            path.parent.mkdir()
            fake = Mock(wraps=os)
            fake.name, fake.kill.side_effect = "nt", AssertionError
            with patch.object(connections, "os", fake), patch.object(connections, "bridge_pid", return_value=41), \
                    patch.object(connections, "_exited", return_value=False), patch.object(outbox, "pid_alive") as probe, \
                    patch.object(connections.time, "time", return_value=1000):
                for alive, poll, state, connected, holder in (
                    (True, 1, "connected", True, 41), (False, 999, "disconnected", False, 0),
                    (None, 820, "connected", True, 41), (None, 819, "pending", None, None),
                    (None, None, "pending", None, None), (None, 1100, "pending", None, None),
                    (None, "999", "pending", None, None),
                ):
                    with self.subTest(alive=alive, poll=poll):
                        probe.return_value = alive
                        path.write_text(json.dumps(dict(pid=41, connected=True, last_ok_ts=poll)), encoding="utf-8")
                        shown = connections.status_for(row, root)
                        self.assertEqual(shown["state"], state)
                        self.assertIs(shown["status"]["connected"], connected)
                        self.assertEqual(shown["status"]["last_ok_ts"], poll)
                        self.assertEqual(connections._connected_bridge(row, root), holder)
                        if connected:
                            connections._await_connected("demo", 41, root, 0)
                        else:
                            with self.assertRaises(connections.NewPrimaryNotConnected):
                                connections._await_connected("demo", 41, root, 0)

                probe.return_value = None
                path.write_text('{"pid":41,"connected":true,"last_ok_ts":1}', encoding="utf-8")
                self.assertEqual(connections.status_for(dict(row, disabled=True), root)["state"], "parked")
                fake.name = "posix"
                fake.kill.side_effect = PermissionError
                self.assertEqual(connections.status_for(row, root)["state"], "connected")
                self.assertEqual(connections._connected_bridge(row, root), 41)
                fake.name, fake.kill.side_effect = "nt", AssertionError
                path.write_text('{"pid":41,"proc_start":"old","connected":true,"last_ok_ts":999}', encoding="utf-8")
                with patch.object(connections.workspace_lock, "proc_start", return_value="new"):
                    self.assertEqual(connections.status_for(row, root)["state"], "disconnected")
                    self.assertEqual(connections._connected_bridge(row, root), 0)
                path.write_text('{"pid":42,"connected":true,"last_ok_ts":999}', encoding="utf-8")
                self.assertEqual(connections._connected_bridge(row, root), 0)

    def test_no_lease_for_shell_pids(self):
        with patch.object(os, "name", "nt"), patch.object(pane_typist.pane_keys, "line_lock_path", side_effect=AssertionError):
            self.assertFalse(pane_typist.Typist(Mock()).take())

    def test_journal_reclaims_only_confirmed_death(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lock = root / (agent_turn.ROOM_ACTIONS_NAME + ".lock")
            fake = Mock(wraps=os)
            fake.name = "nt"
            fake.O_WRONLY, fake.O_CREAT, fake.O_EXCL = os.O_WRONLY, os.O_CREAT, os.O_EXCL
            fake.kill.side_effect = AssertionError
            for state in outbox.OwnerState:
                lock.write_text("41 old 1", encoding="utf-8")
                seen = outbox.ProcessIdentity(41, state)
                with patch.object(agent_turn, "os", fake), patch.object(outbox, "process_identity", return_value=seen):
                    held = agent_turn._take_journal_lock(root, wait_s=0)
                    if state == outbox.OwnerState.DEAD:
                        self.assertIsNotNone(held)
                        self.assertEqual(lock.read_text(), held[1])
                        self.assertNotEqual(held[1], "41 old 1")
                        agent_turn._release_journal_lock(held)
                        self.assertFalse(lock.exists())
                    else:
                        self.assertIsNone(held)
                        self.assertEqual(lock.read_text(), "41 old 1")

    def test_a_journal_lock_without_a_pid_is_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / (agent_turn.ROOM_ACTIONS_NAME + ".lock")
            for body in ("", "41", "x old 1"):
                lock.write_text(body, encoding="utf-8")
                with self.subTest(body=body), patch.object(agent_turn, "_pid_alive", side_effect=AssertionError):
                    self.assertFalse(agent_turn._reclaim_windows_lock(lock))
                    self.assertEqual(lock.read_text(encoding="utf-8"), body)

    def test_a_lock_being_removed_is_waited_for_on_windows_only(self):
        for name, refusals, wait_s in (("nt", 2, 5), ("nt", 10 ** 6, 0), ("posix", 1, 5)):
            with self.subTest(name=name, refusals=refusals), tempfile.TemporaryDirectory() as tmp:
                fake = Mock(wraps=os)
                fake.name = name
                fake.O_WRONLY, fake.O_CREAT, fake.O_EXCL = os.O_WRONLY, os.O_CREAT, os.O_EXCL
                left = [refusals]

                def opened(*args):
                    left[0] -= 1
                    if left[0] >= 0:
                        raise PermissionError
                    return os.open(*args)

                fake.open.side_effect = opened
                with patch.object(agent_turn, "os", fake):
                    if name == "posix":
                        with self.assertRaises(PermissionError):
                            agent_turn._take_journal_lock(Path(tmp), wait_s=wait_s)
                        continue
                    held = agent_turn._take_journal_lock(Path(tmp), wait_s=wait_s)
                    self.assertEqual(held is not None, wait_s > 0)
                    agent_turn._release_journal_lock(held)

    def test_repeated_successful_reclaims_cannot_extend_the_deadline(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake, clock = Mock(wraps=os), Mock()
            fake.name = "nt"
            fake.O_WRONLY, fake.O_CREAT, fake.O_EXCL = os.O_WRONLY, os.O_CREAT, os.O_EXCL
            fake.open.side_effect = [FileExistsError] * 12  # Bound a regression even when it never reads the clock.
            clock.time.return_value = clock.monotonic.return_value = 0

            def advance(seconds):
                clock.monotonic.return_value += seconds

            clock.sleep.side_effect = advance
            with patch.object(agent_turn, "os", fake), patch.object(agent_turn, "time", clock), \
                    patch.object(agent_turn, "_reclaim_windows_lock", return_value=True):
                self.assertIsNone(agent_turn._take_journal_lock(Path(tmp), wait_s=0))
                self.assertEqual(fake.open.call_count, 2)
                self.assertIsNone(agent_turn._take_journal_lock(Path(tmp), wait_s=0.03))
                self.assertAlmostEqual(clock.monotonic(), 0.03)

    def test_busy_dead_journal_times_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lock = root / (agent_turn.ROOM_ACTIONS_NAME + ".lock")
            lock.write_text("41 old 1", encoding="utf-8")
            fake = Mock(wraps=os)
            fake.name = "nt"
            fake.O_WRONLY, fake.O_CREAT, fake.O_EXCL = os.O_WRONLY, os.O_CREAT, os.O_EXCL
            fake.kill.side_effect = ProcessLookupError
            seen = outbox.ProcessIdentity(41, outbox.OwnerState.DEAD)
            with patch.object(agent_turn, "os", fake), patch.object(outbox, "process_identity", return_value=seen), \
                    patch.object(Path, "unlink", side_effect=PermissionError) as remove:
                self.assertIsNone(agent_turn._take_journal_lock(root, wait_s=0))
                remove.assert_called_once()
            self.assertEqual(lock.read_text(), "41 old 1")

    def test_release_after_a_short_read_or_a_timeout(self):
        unlink = Path.unlink
        for permanent in (False, True):
            with self.subTest(permanent=permanent), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                lock = root / (agent_turn.ROOM_ACTIONS_NAME + ".lock")
                attempts = []

                def refuse(path):
                    if path == lock:
                        attempts.append(path)
                        if permanent or len(attempts) == 1:
                            raise PermissionError
                    unlink(path)

                fake = Mock(wraps=os)
                fake.name = "nt"
                fake.O_WRONLY, fake.O_CREAT, fake.O_EXCL = os.O_WRONLY, os.O_CREAT, os.O_EXCL
                fake.kill.side_effect = AssertionError
                with patch.object(agent_turn, "os", fake), patch.object(agent_turn, "JOURNAL_LOCK_WAIT_S", 0.1):
                    with patch.object(Path, "unlink", refuse):
                        self.assertTrue(agent_turn.close_turn(root, "turn"))
                    self.assertTrue(agent_turn.is_closed(root, "turn"))
                    self.assertGreaterEqual(len(attempts), 2)
                    self.assertEqual(lock.exists(), permanent)
                    held = agent_turn._take_journal_lock(root, wait_s=0)
                    self.assertIsNotNone(held)
                    agent_turn._release_journal_lock(held)
                    self.assertFalse(lock.exists())

    def test_unobserved_pidfile(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "worker.pid"
            path.write_text("41", encoding="utf-8")
            fake = Mock(wraps=os)
            fake.name = "nt"
            fake.kill.side_effect = PermissionError
            seen = outbox.ProcessIdentity(41, outbox.OwnerState.UNKNOWN)
            with patch.object(services_status, "os", fake), patch.object(outbox, "process_identity", return_value=seen):
                row = services_status.probe_pidfile(path, services_status._real_pid_alive)
                self.assertEqual(row[0], "unknown")

    def test_owner_decision(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state"
            state.mkdir()
            (state / "bindings.json").write_text('{"bindings":{"channel":"worker"}}', encoding="utf-8")
            sentinel = owner_channel.WATCHER_SENTINEL_STEM + "-worker-"
            fake = Mock(wraps=os)
            fake.name = "nt"
            fake.kill.side_effect = ProcessLookupError
            for body in ("41", "", "41 extra"):
                (state / (sentinel + "a.pid")).write_text(body, encoding="utf-8")
                with patch.object(owner_channel, "os", fake), patch.object(services_status, "os", fake):
                    self.assertEqual(owner_channel.worker_liveness(root, "worker"), owner_channel.UNKNOWN)
                    self.assertFalse(owner_channel.may_core_speak(root, "channel")[0])
                    self.assertEqual(services_status.probe_watcher_sentinels(state, services_status._real_pid_alive)[0], "unknown")


if __name__ == "__main__":
    unittest.main()
