#!/usr/bin/env python3
"""Exercise the handoff's System Status block without writing to a real workspace."""
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from _helpers.hermetic_env import hermetic_env, isolate_os_environ
from _helpers.process_group import has_exited

isolate_os_environ()

SCRIPT = Path(__file__).resolve().parents[1] / "src" / "session-handoff.sh"
BASH = shutil.which("bash") or "/bin/bash"

LOCK_HOLDER = """
import fcntl, os, signal, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
path = Path("check.lock")
with path.open("w") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    print(os.getpid(), file=lock, flush=True)
    deadline = time.monotonic() + 10
    while path.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
"""


def _snippets():
    src = SCRIPT.read_text(encoding="utf-8")
    bound = re.search(r'^(HANDOFF_HEALTH_CHECK_TIMEOUT_S=.*?esac\n)', src, re.MULTILINE | re.DOTALL)
    block = re.search(r'^  _hc=\$\(.*?(?=  unset _hc _hc_rc\n)', src, re.MULTILINE | re.DOTALL)
    assert bound and block, "health-check bound not found in session-handoff.sh"
    return bound.group(), block.group()


class HealthCheckBound(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "src").mkdir()
        self.bound, self.block = _snippets()

    def shell(self, script, timeout_s):
        env = hermetic_env(home=self.root, REPO=self.root, HANDOFF_HEALTH_CHECK_TIMEOUT_S=timeout_s)
        return subprocess.run([BASH, "-c", script], env=env, cwd=self.root, start_new_session=True,
                              capture_output=True, text=True, check=True, timeout=16).stdout

    def run_with(self, body, timeout_s, shorten_default=False):
        (self.root / "src" / "health-check.py").write_text(body, encoding="utf-8")
        # Shorten only a correctly selected 90-second fallback for the real timeout exercise.
        adjust = ('if [ "$HANDOFF_HEALTH_CHECK_TIMEOUT_S" = 90 ]; then HANDOFF_HEALTH_CHECK_TIMEOUT_S=1; fi\n'
                  if shorten_default else "")
        script = self.bound + adjust + self.block + 'echo "handoff continued with $_hc_rc"\n'
        started = time.monotonic()
        out = self.shell(script, timeout_s)
        return out, time.monotonic() - started

    def assert_timed_out(self, out, took):
        self.assertLess(took, 7, "a surviving check or pipe blocked the handoff")
        self.assertIn("health-check timed out after 1s", out)
        self.assertIn("status UNKNOWN, not healthy", out)
        self.assertIn("handoff continued with 124", out)
        self.assertNotIn("checks ok", out)
        self.assertNotIn("partial", out)

    def test_all_zero_override_still_arms_a_timer(self):
        body = "import time\nprint('  ⚠ partial', flush=True)\ntime.sleep(10)\n"
        self.assert_timed_out(*self.run_with(body, "00", shorten_default=True))

    def test_check_and_lock_holder_exit_even_if_output_is_redirected(self):
        import fcntl

        (self.root / "child.py").write_text(LOCK_HOLDER)
        for mode in ("inherited", "redirected", "new-session", "parent-exits"):
            with self.subTest(mode=mode):
                lock = self.root / "check.lock"
                lock.unlink(missing_ok=True)
                body = f"""
import os, subprocess, sys
from pathlib import Path
Path("parent.pid").write_text(str(os.getpid()))
print("  ✓ partial", flush=True)
child = subprocess.Popen([sys.executable, "child.py"], start_new_session={mode == "new-session"},
                         stdout={"subprocess.DEVNULL" if mode in ("redirected", "new-session") else "None"})
if {mode != "parent-exits"}:
    child.wait()
"""
                self.assert_timed_out(*self.run_with(body, "1"))
                self.assertTrue(has_exited(int((self.root / "parent.pid").read_text())))
                pid = int(lock.read_text())
                deadline = time.monotonic() + 1
                while not has_exited(pid) and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(has_exited(pid), f"lock holder {pid} survived")
                with lock.open("r+") as probe:
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_prompt_checks_preserve_warnings_counts_and_exit_status(self):
        for code in (0, 1):
            body = f"print('  ✓ a ok')\nprint('  ⚠ b warn')\nraise SystemExit({code})\n"
            out, _ = self.run_with(body, "30")
            self.assertIn("⚠ b warn", out)
            self.assertIn("(1 checks ok)", out)
            self.assertIn(f"handoff continued with {code}", out)
            self.assertNotIn("timed out", out)

    def test_effective_timeout_is_a_bounded_positive_decimal(self):
        script = self.bound + 'echo "$HANDOFF_HEALTH_CHECK_TIMEOUT_S"\n'
        for bad in ("", "0", "00", "000", "-1", "abc", "2.5", "01", "301", "9" * 100):
            with self.subTest(bad=bad):
                self.assertEqual(self.shell(script, bad), "90\n")
        for good in ("1", "30", "99", "100", "299", "300"):
            self.assertEqual(self.shell(script, good), good + "\n")


if __name__ == "__main__":
    unittest.main()
