#!/usr/bin/env python3
"""The handoff's health check is bounded: it runs inside PreCompact, so one that hangs (a lock
held by a stuck process) must not stall compaction.

Source-tied: the System Status block is extracted and run against a stand-in health-check.py,
because running the real script resolves the live workspace and would overwrite session-state.md.
"""
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "src" / "session-handoff.sh"
BASH = shutil.which("bash") or "/bin/bash"


def _snippet() -> str:
    src = SCRIPT.read_text(encoding="utf-8")
    bound = re.search(r'(HANDOFF_HEALTH_CHECK_TIMEOUT_S="\$\{HANDOFF_HEALTH_CHECK_TIMEOUT_S:-90\}"\n.*?esac\n)',
                      src, re.DOTALL)
    block = re.search(r"(  _hc=\$\(perl -e .*?  unset _hc _hc_rc\n)", src, re.DOTALL)
    assert bound and block, "health-check bound not found in session-handoff.sh"
    return bound.group(1) + block.group(1)


class HealthCheckBound(unittest.TestCase):
    def run_with(self, health_check_body: str, timeout_s: str) -> tuple:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "src").mkdir()
            (Path(tmp) / "src" / "health-check.py").write_text(health_check_body)
            harness = f'REPO="{tmp}"\nHANDOFF_HEALTH_CHECK_TIMEOUT_S="{timeout_s}"\n' + _snippet()
            started = time.monotonic()
            r = subprocess.run([BASH, "-c", harness], capture_output=True, text=True, timeout=60)
            return r, time.monotonic() - started

    def test_a_hung_health_check_is_cut_off_and_reported_unknown(self):
        r, took = self.run_with("import time\nprint('  ✓ never printed')\ntime.sleep(600)\n", "1")
        self.assertLess(took, 15, "the handoff waited on the hung health check")
        self.assertIn("health-check timed out after 1s", r.stdout)
        self.assertNotIn("checks ok", r.stdout)

    def test_a_prompt_health_check_is_reported_as_before(self):
        r, _ = self.run_with("print('  ✓ a ok')\nprint('  ⚠ b warn')\n", "30")
        self.assertIn("⚠ b warn", r.stdout)
        self.assertIn("(1 checks ok)", r.stdout)
        self.assertNotIn("timed out", r.stdout)

    def test_a_bound_of_zero_or_garbage_falls_back_instead_of_going_unbounded(self):
        for bad in ("0", "abc", ""):
            r, _ = self.run_with("print('  ✓ a ok')\n", bad)
            self.assertIn("(1 checks ok)", r.stdout, bad)


if __name__ == "__main__":
    unittest.main()
