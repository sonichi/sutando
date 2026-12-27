#!/usr/bin/env python3
"""private-file-access probe contract: silent when nothing was recorded, a warning naming the
file and the failure for a day after, and registered in run_all_checks()."""

from _helpers.hermetic_env import isolate_os_environ

# Before anything reads the environment: no outer credential selector survives.
isolate_os_environ()

import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
from pathlib import Path

MOD = Path(__file__).resolve().parent.parent / "src" / "health-check.py"

fails = []
def check(name, got, want):
    ok = got == want
    print(f"  {'ok  ' if ok else 'FAIL'} {name}: got {got!r}, want {want!r}")
    if not ok: fails.append(name)

spec = importlib.util.spec_from_file_location("hc_private_file_test", MOD)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

with tempfile.TemporaryDirectory() as td:
    ws = Path(td) / "workspace"
    (ws / "state").mkdir(parents=True); (ws / "tasks").mkdir(); (ws / "results").mkdir()
    record = ws / "state" / m.private_file.PROBLEMS_NAME

    # CONTROL: no record, no line.
    check("no record -> None", m.check_private_file_access(record), None)

    os.environ[m.private_file.PROBLEMS_ENV] = str(record)
    with contextlib.redirect_stderr(io.StringIO()):
        for i in range(7):
            m.private_file.report(f"seat{i}/token", "written without the private access list", OSError("x"))
        m.private_file.report("seat0/token", "its access list could not be made private", OSError("y"))
    at = json.loads(record.read_text().splitlines()[-1])["at"]

    r = m.check_private_file_access(record, now=at + 60)
    check("a recorded failure -> warn", (r or {}).get("status"), "warn")
    check("probe name is private-file-access", (r or {}).get("name"), "private-file-access")
    detail = (r or {}).get("detail", "")
    check("it counts files, not lines", detail.startswith("7 file(s) could not be made private"), True)
    check("it shows a file's latest failure",
          "seat0/token: its access list could not be made private (OSError)" in detail, True)
    check("it shows five and counts the rest", detail.endswith("(+2 more)"), True)
    check("a day later -> None", m.check_private_file_access(record, now=at + 25 * 3600), None)

    # Registered, not merely defined, and read from the workspace's own record by default.
    m.WORKSPACE_DIR = ws
    names = [c.get("name") for c in m.run_all_checks()]
    check("private-file-access is wired into run_all_checks()", "private-file-access" in names, True)

print(("FAILED: " + ", ".join(fails)) if fails else "private-file-access: all checks passed")
sys.exit(1 if fails else 0)
