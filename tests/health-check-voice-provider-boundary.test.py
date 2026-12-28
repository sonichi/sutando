#!/usr/bin/env python3
"""Health-check text never points an agent at provider settings for the wrong failure.

Issue #6368: a voice failure (Gemini Live) was read as the desktop's or the
core's own API failing, and provider settings were changed in response. Two
health-check texts an agent acts on now carry the boundary:

  a) the health task written for a failure set that includes a voice-* line
     says a voice failure is never a reason to change core or desktop provider,
     account, runtime or model settings; a set with no voice line does not
     carry it (control);
  b) the sandbox-delegation warn tells the agent to report the Codex failure's
     reason to the owner, and no longer names ~/.codex/config.toml as where the
     cause lives; the warn itself still fires (control).

Run: python3 tests/health-check-voice-provider-boundary.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import importlib.util
import os
import sys
import tempfile
from pathlib import Path

os.environ["CLAUDE_CONFIG_DIR"] = tempfile.mkdtemp(prefix="ccd-voice-boundary-")

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("hc_voice_boundary", REPO / "src/health-check.py")
hc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hc)

fails: list[str] = []


def expect(cond: bool, label: str, got) -> None:
    if not cond:
        fails.append(f"{label}: {got!r}")


def emitted_body(checks: list[dict]) -> str:
    """The body the production emitter writes for `checks`, or '' when it writes none."""
    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        hc.emit_task_for_failures(checks, state_file=tdp / "state" / "alerted.json",
                                  tasks_dir=tdp / "tasks")
        tasks = sorted((tdp / "tasks").glob("task-health-*.txt"))
        return tasks[0].read_text() if tasks else ""


# a) the health task.
voice = emitted_body([{"name": "voice-transport", "status": "fail",
                       "detail": "Gemini Live voice: Google refused this network's region"}])
expect(bool(voice), "a) a task was written for the voice line", voice)
expect("never a reason to change" in voice and "provider" in voice,
       "a) a voice line carries the provider-settings boundary", voice)
other = emitted_body([{"name": "disk-space", "status": "warn", "detail": "low"}])
expect(bool(other), "a) control: a task was written for a non-voice line", other)
expect("never a reason to change" not in other,
       "a) control: a task with no voice line carries no voice boundary", other)

# b) the sandbox-delegation warn.
with tempfile.TemporaryDirectory() as td:
    tdp = Path(td)
    (tdp / "results").mkdir()
    (tdp / "results" / "task-guest-1.txt").write_text(
        "Sandbox unavailable (codex exit 1) — no reply generated.\n")
    o_ws = hc.WORKSPACE_DIR
    hc.WORKSPACE_DIR = tdp
    try:
        warn = hc.check_sandbox_delegation()
    finally:
        hc.WORKSPACE_DIR = o_ws
expect(warn["status"] == "warn", "b) control: the sentinel still warns", warn)
expect("config.toml" not in warn["detail"], "b) the warn no longer names a provider config file", warn)
expect("report it to the owner" in warn["detail"], "b) the warn says to report it to the owner", warn)

if fails:
    print("FAIL:")
    for line in fails:
        print("  -", line)
    sys.exit(1)
print("PASS: the voice boundary rides the health task; the sandbox warn routes to the owner")
