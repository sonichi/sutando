"""Check packaged process probes without signalling a process."""
import os
import sys
import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ(SUTANDO_TELEMETRY="0")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class Decisions(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "package requires a Unix host")
    def test_outcomes(self):
        from ag2_sparrow import holder_lock, outbox, task_io, task_lifecycle
        from ag2_sparrow.adapters.hatch import cli
        for state, value in ((outbox.OwnerState.ALIVE, True),
                             (outbox.OwnerState.DEAD, False),
                             (outbox.OwnerState.UNKNOWN, None)):
            with self.subTest(state=state), patch.object(os, "name", "nt"), \
                    patch.object(os, "kill", side_effect=AssertionError), \
                    patch.object(outbox, "process_identity", return_value=outbox.ProcessIdentity(71, state)):
                self.assertIs(task_io.pid_alive(71), value is not False)
                self.assertIs(cli._pid_answers(71), value)
                self.assertIs(holder_lock._pid_alive(71), value)
                with patch.object(cli, "_proc_stat", return_value=b"71 (x) Z"):
                    self.assertIs(cli.process_gone(71), value is False)
                self.assertIs(task_lifecycle._dead_or_unobserved(71), False if value is False else None)


    @unittest.skipIf(os.name == "nt", "package requires a Unix host")
    def test_malformed_writer_stays_unobserved(self):
        from ag2_sparrow import task_lifecycle, outbox
        with tempfile.TemporaryDirectory() as tmp:
            store = task_lifecycle.Lifecycle(tmp)
            with patch.object(os, "name", "nt"), patch.object(os, "kill", side_effect=ProcessLookupError), \
                    patch.object(outbox, "_windows_api", side_effect=AssertionError):
                for pid in (True, 42.9, "42", None):
                    self.assertTrue(store._prepared_elsewhere({"writer": {"pid": pid}}, task_lifecycle.CLOUD, None))


if __name__ == "__main__":
    unittest.main()
