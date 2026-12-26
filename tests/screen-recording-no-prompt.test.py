#!/usr/bin/env python3
"""Checking Screen Recording must never make macOS ask for it.

A real `screencapture` is itself the request: when the permission is not
granted, macOS shows "... would like to record this computer's screen". The
first proactive pass runs `health-check.py --fix`, whose screen-capture fixer
took a real screenshot as its permission probe, so that prompt appeared over
onboarding unexplained. Every probe now asks the shared, non-prompting
preflight in src/sutando_platform.py instead.

Run: python3 tests/screen-recording-no-prompt.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import importlib.util
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

os.environ["CLAUDE_CONFIG_DIR"] = tempfile.mkdtemp(prefix="ccd-scr-perm-")

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
import sutando_platform as P  # noqa: E402

fails = []


def check(name, got, want):
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'} {name}")
    if not ok:
        print(f"       got {got!r}, want {want!r}")
        fails.append(name)


# 1. The shared check's contract: three words, one per preflight verdict.
_orig = P.screen_capture_permitted
try:
    for verdict, word in ((True, "granted"), (False, "denied"), (None, "unknown")):
        P.screen_capture_permitted = lambda v=verdict: v
        check(f"preflight {verdict!r} reads as {word!r}", P.screen_capture_permission(), word)
finally:
    P.screen_capture_permitted = _orig

# 2. The CLI shell callers use: one of the three words, exit 0; bad usage exits 2.
r = subprocess.run([sys.executable, str(REPO / "src/sutando_platform.py"),
                    "screen-recording-permission"], capture_output=True, text=True, timeout=30)
check("CLI exits 0", r.returncode, 0)
check("CLI prints granted|denied|unknown", r.stdout.strip() in ("granted", "denied", "unknown"), True)
r = subprocess.run([sys.executable, str(REPO / "src/sutando_platform.py")],
                   capture_output=True, text=True, timeout=30)
check("CLI without a command exits 2", r.returncode, 2)

# 3. health-check --fix: no capture when permission is not granted.
spec = importlib.util.spec_from_file_location("hc_scr_perm", REPO / "src/health-check.py")
hc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hc)


class _Recorded:
    def __init__(self):
        self.calls = []

    def run(self, cmd, *a, **k):
        self.calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def popen(self, cmd, *a, **k):
        self.calls.append(("Popen", cmd))
        return None


def _captures(calls):
    return [c for c in calls if "screencapture" in (c if isinstance(c, str) else repr(c))]


def run_fix(permission):
    rec = _Recorded()
    saved = (hc.screen_capture_permission, hc.subprocess.run, hc.subprocess.Popen,
             hc.check_port, hc.time.sleep, hc.WORKSPACE_DIR)
    hc.WORKSPACE_DIR = Path(tempfile.mkdtemp(prefix="ws-scr-perm-"))
    hc.screen_capture_permission = lambda: permission
    hc.subprocess.run, hc.subprocess.Popen = rec.run, rec.popen
    hc.check_port = lambda *a, **k: {"status": "ok"}
    hc.time.sleep = lambda _s: None
    try:
        out = hc.fix_screen_capture()
    finally:
        (hc.screen_capture_permission, hc.subprocess.run, hc.subprocess.Popen,
         hc.check_port, hc.time.sleep, hc.WORKSPACE_DIR) = saved
    return out, rec.calls


out, calls = run_fix("denied")
check("denied: --fix never invokes screencapture", _captures(calls), [])
check("denied: no server is started", [c for c in calls if c[0] == "Popen"], [])
check("denied: reported as not granted", "not granted" in out, True)

# Reciprocal control: a granted permission still restarts, also without a capture.
out, calls = run_fix("granted")
check("granted: --fix never invokes screencapture", _captures(calls), [])
check("granted: the server is started", len([c for c in calls if c[0] == "Popen"]), 1)
check("granted: reported as restarted", out, "restarted on :7845")

out, calls = run_fix("unknown")
check("unknown: --fix never invokes screencapture", _captures(calls), [])
check("unknown: says the permission could not be checked", "could not be checked" in out, True)

# 4. The shell probes ask the shared check and run no capture of their own.
for script in ("src/startup.sh", "src/init.sh"):
    code = [ln for ln in (REPO / script).read_text().splitlines()
            if not ln.lstrip().startswith("#")]
    check(f"{script} runs no screencapture",
          [ln for ln in code if re.search(r"(^|[\s;(|&])screencapture\b", ln)], [])
    check(f"{script} asks sutando_platform.py screen-recording-permission",
          any("sutando_platform.py\" screen-recording-permission" in ln for ln in code), True)

print(("FAILED: " + ", ".join(fails)) if fails else "screen-recording no-prompt: all checks passed")
sys.exit(1 if fails else 0)
