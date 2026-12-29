#!/usr/bin/env python3
"""One reading of how hard this computer is working: memory left, the system's own pressure level,
swap in use and load. A value that cannot be read is None and never counts as pressure."""
from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Reading:
    total_mb: int | None = None
    available_mb: int | None = None
    level: int | None = None  # macOS: 1 normal, 2 warning, 4 critical; Linux: the same from PSI
    swap_mb: float | None = None
    load: float | None = None


def _load() -> float | None:
    try:
        return os.getloadavg()[0]
    except (OSError, AttributeError):
        return None


def _darwin() -> Reading:
    names = ["hw.memsize", "kern.memorystatus_level", "kern.memorystatus_vm_pressure_level", "vm.swapusage"]
    try:
        out = subprocess.run(["/usr/sbin/sysctl", *names], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return Reading(load=_load())
    found = dict(line.split(": ", 1) for line in out.splitlines() if ": " in line)

    def number(name: str) -> int | None:
        value = found.get(name, "").strip()
        return int(value) if value.isdigit() else None

    total, percent = number(names[0]), number(names[1])
    total_mb = total // (1 << 20) if total else None
    swap = re.search(r"used = ([\d.]+)([KMG])", found.get(names[3], ""))
    return Reading(
        total_mb=total_mb,
        available_mb=total_mb * percent // 100 if total_mb and percent is not None else None,
        level=number(names[2]),
        swap_mb=float(swap[1]) * {"K": 1 / 1024, "M": 1, "G": 1024}[swap[2]] if swap else None,
        load=_load())


def _linux(proc: Path = Path("/proc")) -> Reading:
    try:
        info = {k: int(v.split()[0]) // 1024 for k, _, v in
                (line.partition(":") for line in (proc / "meminfo").read_text().splitlines()) if v.split()}
    except (OSError, ValueError):
        info = {}
    level = None
    try:
        some = re.search(r"some avg10=([\d.]+)", (proc / "pressure" / "memory").read_text())
        level = None if some is None else 4 if float(some[1]) >= 40 else 2 if float(some[1]) >= 10 else 1
    except OSError:
        pass
    swap = info["SwapTotal"] - info["SwapFree"] if "SwapTotal" in info and "SwapFree" in info else None
    return Reading(info.get("MemTotal"), info.get("MemAvailable"), level, swap, _load())


def read() -> Reading:
    if sys.platform == "darwin":
        return _darwin()
    return _linux() if sys.platform.startswith("linux") else Reading(load=_load())
