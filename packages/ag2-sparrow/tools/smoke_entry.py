#!/usr/bin/env python3
"""Smoke-test a built ag2-sparrow entry: with no token it must exit non-zero
naming REMOTE_TASK_TOKEN, and never with a traceback (a missing module). With --help it
prints its usage and exits 0, with a word it does not know 64: neither starts it.

With --confined-codex the command is the confined runner: with no codex on PATH, its
--check must say so and exit 3, which shows the runner itself starts.

Usage: smoke_entry.py [--confined-codex] <command...>   e.g. smoke_entry.py ./ag2-sparrow-linux-x86_64
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile


def minimal_env(home: str) -> dict:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("REMOTE_TASK_", "AG2_", "SUTANDO_", "AGENT_CONNECT_", "PYTHON"))}
    env["HOME"] = home
    env["AGENT_CONNECT_STATE_DIR"] = os.path.join(home, "state")
    return env


def check_fails_without_token(cmd: list, cwd: str) -> str:
    r = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd,
                       env=minimal_env(cwd), timeout=60)
    assert r.returncode != 0, f"{cmd} with no token exited 0:\n{r.stdout}\n{r.stderr}"
    assert "Traceback" not in r.stderr, r.stderr
    assert "REMOTE_TASK_TOKEN" in r.stderr, f"expected the missing-token message:\n{r.stderr}"
    return r.stderr.strip()


def check_words(cmd: list, cwd: str) -> None:
    for word, code in (("--help", 0), ("status", 64)):
        r = subprocess.run([*cmd, word], capture_output=True, text=True, cwd=cwd, env=minimal_env(cwd), timeout=60)
        said = r.stderr if code else r.stdout
        assert r.returncode == code and "Usage: ag2-sparrow" in said, f"{cmd} {word}: exit {r.returncode}:\n{r.stdout}\n{r.stderr}"
        assert "REMOTE_TASK_TOKEN" not in r.stderr and "Traceback" not in r.stderr, r.stderr


def check_runner_starts(cmd: list, cwd: str) -> str:
    env = dict(minimal_env(cwd), PATH="/nonexistent")
    r = subprocess.run(cmd + ["--check"], capture_output=True, text=True, cwd=cwd, env=env, timeout=60)
    assert r.returncode == 3 and "codex is not installed" in r.stderr, f"{cmd}: exit {r.returncode}:\n{r.stderr}"
    return r.stderr.strip()


def main(argv=None) -> int:
    args = list(argv or sys.argv[1:])
    runner = args[:1] == ["--confined-codex"]
    cmd = [os.path.abspath(a) if os.path.exists(a) else a for a in args[runner:]]
    if not cmd:
        sys.exit(__doc__)
    with tempfile.TemporaryDirectory() as d:
        home = os.path.realpath(d)
        msg = check_runner_starts(cmd, home) if runner else check_fails_without_token(cmd, home)
        if not runner:
            check_words(cmd, home)
    print(f"PASS {' '.join(cmd)} {'starts' if runner else 'fails cleanly without a token'}: {msg}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
