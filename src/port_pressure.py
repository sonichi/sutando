#!/usr/bin/env python3
"""Ephemeral-port pressure probe (macOS). Stdlib only, so one file can run on a host with no checkout:
`python3 - < port_pressure.py` prints one JSON line {name, status, detail, sustained}; exit 0 always.
"""
import json
import re
import subprocess
import sys
import time
from typing import Optional

PORT_USE_WARN_FRACTION = 0.5
PORT_RECHECK_S = 3.0
NETSTAT_BUDGET_S = 10.0


def _sysctl_int(key: str) -> "int | None":
    """Integer value of `sysctl -n <key>`; None when it fails or does not parse."""
    try:
        out = subprocess.run(["sysctl", "-n", key], capture_output=True, text=True, timeout=5).stdout
        return int(out.strip())
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _boottime_epoch() -> "int | None":
    """Boot time (epoch s) parsed from `sysctl -n kern.boottime`; None when unparsable."""
    try:
        out = subprocess.run(["sysctl", "-n", "kern.boottime"], capture_output=True,
                             text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"\bsec\s*=\s*(\d+)", out)
    return int(m.group(1)) if m else None


def _netstat_tcp(timeout: float) -> "str | None":
    """`netstat -an -p tcp` output; None on failure. Raises TimeoutExpired (child killed) on timeout."""
    try:
        r = subprocess.run(["netstat", "-an", "-p", "tcp"], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def ephemeral_socket_counts(text: str, first: int, last: int) -> "tuple[int, int] | None":
    """(distinct in-range LOCAL ports, in-range TIME_WAIT sockets); None when no data line parses.

    Local address is `ip.port` (v4, v6, `*.443`): the port is the last dot-separated field.
    """
    parsed = waiting = 0
    ports = set()
    for line in text.splitlines():
        f = line.split()
        if len(f) < 6 or not f[0].startswith("tcp"):
            continue
        port = f[3].rsplit(".", 1)[-1]
        if not port.isdigit():
            continue
        parsed += 1
        if first <= int(port) <= last:
            ports.add(int(port))
            waiting += f[-1] == "TIME_WAIT"
    return (len(ports), waiting) if parsed else None


def check_ephemeral_port_pressure(platform: Optional[str] = None, sysctl=None, netstat=None, boottime=None,
                                  sleep=None, now: Optional[float] = None, timeout: float = NETSTAT_BUDGET_S,
                                  monotonic=None) -> dict:
    """WARN on estimated sustained ephemeral-port pressure: distinct local ports in use above half the range.

    pcbcount (an upper bound on in-range sockets) only pre-filters and words the timeout text; netstat
    is slow on a host with many sockets, so one shared deadline bounds both reads and the sleep.
    The range is inclusive; hifirst/hilast serve only explicit high binds. Uptime is context only.
    """
    name = "ephemeral-port-pressure"
    if (sys.platform if platform is None else platform) != "darwin":
        return {"name": name, "status": "ok", "detail": "not macOS — skipped"}
    read = sysctl or _sysctl_int
    first, last = read("net.inet.ip.portrange.first"), read("net.inet.ip.portrange.last")
    pcb = read("net.inet.tcp.pcbcount")
    broken = {"name": name, "status": "warn", "detail": "sysctl/netstat unreadable — port pressure probe did not run"}
    if first is None or last is None or pcb is None or last < first:
        return broken
    size = last - first + 1
    limit = size * PORT_USE_WARN_FRACTION
    if pcb <= limit:
        return {"name": name, "status": "ok", "detail": f"{pcb} TCP sockets, at most {int(limit)} allowed"}
    get = netstat or _netstat_tcp
    clock = monotonic or time.monotonic
    start = clock()

    def unavailable(why):
        return {"name": name, "status": "warn",
                "detail": (f"measurement unavailable: {why}; net.inet.tcp.pcbcount is {pcb} (above the half-range "
                           f"threshold of {int(limit)}), which counts all TCP sockets, so this does not show "
                           "ephemeral-port pressure; check connections manually")}

    def measure(budget):
        try:
            text = get(budget)
        except subprocess.TimeoutExpired:
            return "timeout"
        return None if not text else ephemeral_socket_counts(text, first, last)

    one = measure(timeout)
    if one == "timeout":
        return unavailable(f"netstat did not finish within {timeout:g} s")
    if one is None:
        return unavailable("netstat failed or gave no usable output")
    if one[0] <= limit:
        return {"name": name, "status": "ok", "detail": f"{one[0]} distinct local ports in use, limit {int(limit)}"}
    boot = (boottime or _boottime_epoch)()
    up = "" if boot is None else f", up {((time.time() if now is None else now) - boot) / 86400:.0f} days"

    def pressure(counts):
        return {"name": name, "status": "warn", "sustained": True,
                "detail": (f"estimated sustained local ephemeral-port pressure: {counts[0]} distinct local ports in "
                           f"use of {size} ({100 * counts[0] // size}%), {counts[1]} sockets in TIME_WAIT{up}. "
                           "Possible causes: stuck TIME_WAIT (a long-uptime bug on some macOS builds), a leaking "
                           "client, a connection storm; risks EADDRNOTAVAIL and failed downloads. "
                           "Find/stop the source or reboot at a convenient time")}

    def unconfirmed(counts, why):
        return {"name": name, "status": "warn",
                "detail": (f"high but not confirmed sustained: {counts[0]} distinct local ports in use of {size} "
                           f"({100 * counts[0] // size}%), {counts[1]} sockets in TIME_WAIT{up}; the second read "
                           f"{why}; re-check shortly")}

    if clock() - start > timeout / 2:
        return unconfirmed(one, "was skipped (the first netstat was slow)")
    (sleep or time.sleep)(PORT_RECHECK_S)
    left = timeout - (clock() - start)
    if left <= 0:
        return unconfirmed(one, "was skipped (time budget spent)")
    two = measure(left)
    if two == "timeout":
        return unconfirmed(one, f"did not complete within the {timeout:g} s budget")
    if two is None:
        return unconfirmed(one, "failed or gave no usable output")
    if two[0] < one[0]:
        return {"name": name, "status": "ok", "detail": f"{one[0]} distinct local ports in use and draining ({two[0]})"}
    return pressure(two)


def stops_precheck(result: dict) -> bool:
    """True only for the full sustained-pressure warning (the one that advises a reboot)."""
    return result.get("status") == "warn" and result.get("sustained") is True


if __name__ == "__main__":
    _r = check_ephemeral_port_pressure()
    print(json.dumps({"name": _r["name"], "status": _r["status"], "detail": _r["detail"],
                      "sustained": stops_precheck(_r)}))
