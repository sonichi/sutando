"""Preconditions for tests that deliberately exercise a REAL OS probe.

A live-`ps` self-probe is the only thing verifying that this repo's parsing
works on the host OS, so it must not be stubbed away. But it must also not
FAIL where `ps` is unavailable — sandboxed reviewers and minimal CI images
have no process visibility, and reporting a defect that is not there costs a
review round trip every time (observed on sonichi/sutando#3328).

Skip, loudly, with a reason. A silent skip is worse than a failure.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SYMLINK_SKIP_REASON = (
    "this account cannot create symlinks (Windows without the privilege or Developer "
    "Mode), so the symlink case cannot be set up"
)
FIFO_SKIP_REASON = "this computer cannot make a FIFO, so the FIFO case cannot be set up"
JUNCTION_SKIP_REASON = "this computer cannot make a junction, so the junction case cannot be set up"
PS_SKIP_REASON = "`ps` is unavailable here, so the live-OS probe cannot run"
SWIFTC_SKIP_REASON = (
    "the Swift probes build macOS-targeted sources, so they run only on macOS "
    "with a real toolchain"
)


def symlink_or_skip(link: Path, target: Path) -> None:
    """Skip only when Windows denies the privilege to create this link."""
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        raise unittest.SkipTest("Windows requires permission to create symlinks") from exc


def swiftc_usable() -> bool:
    """True only where `swiftc` can build this repo's macOS-targeted Swift.

    Two different hosts answer "is swiftc here?" misleadingly, and each cost a
    CI incident:

    * **Linux.** The sources under `src/Sutando/` target macOS. A Linux image
      that ships a Swift toolchain makes a which-only guard run them there for
      the first time, and every test errors in `setUp` with a bare exit status
      (observed 2026-09-22 on ubuntu24 image 20260920.314; the compiler's own
      message is discarded by those harnesses, so the log names no cause).
    * **macOS without the CLT.** `/usr/bin/swiftc` is the Command Line Tools
      stub and exists with no toolchain installed, so invoking it raises the
      install dialog the probes exist to avoid. `xcode-select -p` answers
      without prompting.
    """
    if sys.platform != "darwin":
        return False
    if not shutil.which("swiftc"):
        return False
    try:
        return subprocess.run(
            ["xcode-select", "-p"], capture_output=True, timeout=10
        ).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def symlinks_usable() -> bool:
    """True when this process can create a symlink: always on POSIX, on Windows only with
    the create-symlink privilege. Probed by creating one, never guessed from the platform."""
    with tempfile.TemporaryDirectory() as d:
        try:
            os.symlink(os.path.join(d, "target"), os.path.join(d, "link"))
        except (OSError, NotImplementedError):
            return False
    return True


def fifos_usable() -> bool:
    """True when this process can make a FIFO, found by making one."""
    with tempfile.TemporaryDirectory() as d:
        try:
            os.mkfifo(os.path.join(d, "fifo"))
        except (AttributeError, OSError, NotImplementedError):
            return False
    return True


def make_junction(target, link) -> bool:
    """A Windows folder junction at `link`, which needs no privilege; False where none can be made."""
    try:
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    except (ImportError, AttributeError, OSError):
        return False
    return True


def ps_available() -> bool:
    """True when `ps` runs AND returns a table naming this process.

    Deliberately stronger than "the binary exists": a `ps` that runs but shows
    no processes (some containers) would let a live probe assert on an empty
    table, which passes for the wrong reason.
    """
    try:
        r = subprocess.run(
            ["ps", "-o", "pid=,ppid=", "-p", str(os.getpid())],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0 and str(os.getpid()) in (r.stdout or "")
