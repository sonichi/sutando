"""Room decisions from temporary Bash stamps and synthetic native owners."""
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ(SUTANDO_TELEMETRY="0")
SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
import outbox
import owner_channel as gate
import util_paths
import watcher_native_pid as native

spec = importlib.util.spec_from_file_location("relay", SRC / "core-supervisor-relay.py")
relay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(relay)

LIVE = outbox.ProcessIdentity(83, outbox.OwnerState.ALIVE, 12345)
GONE = outbox.ProcessIdentity(83, outbox.OwnerState.DEAD)


class NativeWatcher(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "state"
        self.state.mkdir()
        (self.state / "bindings.json").write_text('{"bindings":{"room":"seat"}}', encoding="utf-8")
        self.path = self.state / "watch-tasks-stream-pool+seat.pid"
        self.path.write_bytes(b"41\n")
        self.args = [str(self.path), "41", "83"]
        instance = patch.dict(os.environ, SUTANDO_INSTANCE_ID="seat")
        instance.start()
        self.addCleanup(instance.stop)
        for module in (native, gate):
            windows = patch.object(module, "os", SimpleNamespace(name="nt"))
            windows.start()
            self.addCleanup(windows.stop)
        probe = patch.object(outbox, "process_identity", return_value=LIVE)
        self.probe = probe.start()
        self.addCleanup(probe.stop)

    def publish(self):
        self.assertEqual(native.main(self.args), 0)
        self.probe.assert_called_once_with(83)
        self.probe.reset_mock()

    @unittest.skipIf(os.name == "nt", "exercise the Git Bash branch with a simulated proc file")
    def test_shell_passes_its_own_winpid_without_changing_the_pid_file(self):
        script = r'''
            source "$1/watcher_sentinel.sh"
            cat() { [[ "$1" == "/proc/$$/winpid" ]] && echo 83; }
            writer() {
                [[ "$1" == "$src/watcher_native_pid.py" && "$2" == "$file" &&
                    "$3" == "$$" && "$4" == 83 && "$(<"$file")" == "$$" ]] && echo recorded
            }
            src="$1" file="$2"
            echo "$$" > "$file"
            OSTYPE=linux-gnu sentinel_record_native "$file" writer
            echo boundary
            OSTYPE=msys sentinel_record_native "$file" writer
        '''
        run = subprocess.run(["bash", "--noprofile", "--norc", "-c", script, "_", str(SRC), str(self.path)],
                             check=True, capture_output=True, text=True, timeout=10)
        self.assertEqual(run.stdout, "boundary\nrecorded\n")
        stream = (SRC / "watch-tasks-stream.sh").read_text(encoding="utf-8")
        self.assertIn('echo "$$" > "$PID_FILE" && sentinel_record_native "$PID_FILE" "$SUTANDO_PY_BIN"', stream)

    def test_another_watcher_in_cleanup_or_without_its_stamp_blocks_release(self):
        self.publish()
        self.probe.return_value = GONE
        other = self.state / "watch-tasks-stream-other+seat.pid"
        for suffix in (".claim.123", ".win32"):
            evidence = other.with_name(other.name + suffix)
            evidence.write_bytes(b"42\n")
            self.assertEqual(gate.worker_liveness(self.root, "seat"), gate.UNKNOWN)
            self.assertFalse(gate.may_core_speak(self.root, "room")[0])
            evidence.unlink()
        self.assertEqual(gate.worker_liveness(self.root, "seat"), gate.DEAD)

    def test_legacy_readers_and_both_room_callers(self):
        self.publish()
        self.assertEqual(self.path.read_bytes(), b"41\n")
        self.assertEqual(util_paths.watcher_sentinel_paths(self.state), [self.path])
        argv = ["--workspace", str(self.root), "--channel", "room"]
        activity = self.state / "last-owner-activity.json"
        for observed, expected in (
            (LIVE, gate.ALIVE),
            (outbox.ProcessIdentity(83, outbox.OwnerState.ALIVE, 12346), gate.UNKNOWN),
            (outbox.ProcessIdentity(83, outbox.OwnerState.ALIVE), gate.UNKNOWN),
            (outbox.ProcessIdentity(83, outbox.OwnerState.UNKNOWN), gate.UNKNOWN),
            (GONE, gate.DEAD),
        ):
            with self.subTest(observed=observed):
                self.probe.return_value = observed
                self.assertEqual(gate.worker_liveness(self.root, "seat"), expected)
                self.assertEqual(gate.main(argv), 0 if expected == gate.DEAD else 3)
                self.assertEqual(relay._core_may_speak(activity, "room"), expected == gate.DEAD)
        self.assertEqual({call.args for call in self.probe.call_args_list}, {(83,)})

    def test_only_the_exact_worker_and_every_stamp_must_agree(self):
        self.publish()
        self.probe.return_value = GONE
        (self.state / "watch-tasks-stream-pool+seat2.pid").write_bytes(b"41\n")
        self.assertTrue(gate.may_core_speak(self.root, "room")[0])
        for key in ("seat", "other+seat", "pool~truncated"):
            old = self.state / f"watch-tasks-stream-{key}.pid"
            old.write_bytes(b"42\n")
            self.assertFalse(gate.may_core_speak(self.root, "room")[0])
            old.unlink()
        self.path.unlink()
        self.assertEqual(gate.worker_liveness(self.root, "seat"), gate.UNKNOWN)

    def test_bounded_names_still_distinguish_workers(self):
        self.path.unlink()
        actor = "x" * 70
        for worker, pid in (("seat", 83), ("seat2", 84)):
            path = util_paths.watcher_sentinel_path(self.state, instance=worker, agent=actor)
            self.assertIn("~", path.name)
            path.write_bytes(b"41\n")
            self.probe.return_value = outbox.ProcessIdentity(pid, outbox.OwnerState.ALIVE, 12345)
            with patch.dict(os.environ, SUTANDO_INSTANCE_ID=worker):
                self.assertEqual(native.main([str(path), "41", str(pid)]), 0)
        self.probe.side_effect = lambda pid: GONE if pid == 83 else self.probe.return_value
        self.assertTrue(gate.may_core_speak(self.root, "room")[0])
        self.assertEqual(gate.worker_liveness(self.root, "seat2"), gate.ALIVE)
        claim = path.with_name(path.name + ".claim.41")
        path.rename(claim)
        self.assertEqual(native.main(["--retire", str(path), str(claim)]), 0)
        self.assertFalse(path.with_suffix(".pid.win32").exists())
        self.assertFalse(gate.may_core_speak(self.root, "room")[0])
        claim.unlink()
        self.assertTrue(gate.may_core_speak(self.root, "room")[0])

    def test_release_never_removes_a_replacement_stamp_with_the_same_shell_number(self):
        import file_lock
        line = native._line

        def verify_locked(*args):
            with self.path.with_suffix(".pid.win32.lock").open("r+b") as probe:
                self.assertFalse(file_lock.try_lock_fd(probe.fileno()))
            return line(*args)

        with patch.object(native, "_line", verify_locked):
            self.publish()
            self.assertEqual(gate.worker_liveness(self.root, "seat"), gate.ALIVE)
            self.probe.reset_mock()
        claim = self.path.with_name(self.path.name + ".claim.41")
        self.path.rename(claim)
        self.path.write_bytes(b"41\n")
        self.publish()
        with patch.object(native, "_line", verify_locked):
            self.assertEqual(native.main(["--retire", str(self.path), str(claim)]), 1)
        claim.unlink()
        self.assertEqual(gate.worker_liveness(self.root, "seat"), gate.ALIVE)

    @unittest.skipIf(os.name == "nt", "simulate the Windows release branch in Bash")
    def test_shell_retires_only_its_own_stamp_before_removing_the_claim(self):
        script = r'''
            source "$1/watcher_sentinel.sh"
            retire() {
                [[ "$2" == --retire && "$3" == "$file" && "$(<"$4")" == 41 && ! -e "$file" ]] && echo owned
            }
            file="$2" SUTANDO_PY_BIN=retire
            OSTYPE=msys sentinel_release_if_owner "$file" 42
            OSTYPE=msys sentinel_release_if_owner "$file" 41
        '''
        run = subprocess.run(["bash", "--noprofile", "--norc", "-c", script, "_", str(SRC), str(self.path)],
                             check=True, capture_output=True, text=True, timeout=10)
        self.assertEqual(run.stdout, "owned\n")
        self.assertFalse(self.path.exists())

    def test_a_doubtful_owner_is_never_recorded(self):
        record = self.path.with_suffix(".pid.win32")
        for shell, pid in (("41", "x83"), ("0", "83"), ("42", "83")):
            with self.subTest(shell=shell, pid=pid):
                self.assertEqual(native.main([str(self.path), shell, pid]), 1)
        for owner in (GONE, outbox.ProcessIdentity(83, outbox.OwnerState.ALIVE)):
            self.probe.return_value = owner
            self.assertEqual(native.main(self.args), 1)
        self.probe.return_value = LIVE
        with patch.object(util_paths, "_runtime_identity", return_value=None):
            self.assertEqual(native.main(self.args), 1)
            self.assertEqual(native.worker_state(self.state, "seat"), outbox.OwnerState.UNKNOWN)
        self.assertEqual(native.main(self.args[:2]), 1)
        self.assertFalse(record.exists())
        (self.state / "watch-tasks-stream-pool+seat.txt").write_bytes(b"")   # not a stamp: passed over
        self.probe.reset_mock()
        self.publish()
        self.assertEqual(gate.worker_liveness(self.root, "seat"), gate.ALIVE)

    def test_restamp_during_lookup_blocks_release(self):
        self.publish()

        def replace(pid):
            stamp = self.path.stat()
            os.utime(self.path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 2000000000))
            return GONE

        self.probe.side_effect = replace
        self.assertFalse(gate.may_core_speak(self.root, "room")[0])
        self.probe.assert_called_once_with(83)


if __name__ == "__main__":
    unittest.main()
