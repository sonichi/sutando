"""`<pid>:<start time>` of a running process: the identity the Codex notifier, observer and
recovery compare, so a reused pid is never mistaken for the core they saw.

The start time is `ps -o lstart=` in UTC and the C locale with single spaces
("Tue Aug 5 10:00:00 2026"). Windows has no such ps for a native pid; there the same text is
built from the process creation time. Prints nothing and exits 1 when the pid is not running.
"""
import os
import subprocess
import sys
import time

_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def lstart_text(epoch):
    """The C-locale `lstart` text for a Unix time, in UTC, with single spaces."""
    t = time.gmtime(int(epoch))
    return "%s %s %d %02d:%02d:%02d %d" % (
        _DAYS[t.tm_wday], _MONTHS[t.tm_mon - 1], t.tm_mday, t.tm_hour, t.tm_min, t.tm_sec, t.tm_year)


def _windows_start(pid):
    from outbox import OwnerState, process_identity
    found = process_identity(int(pid))
    alive = found.state == OwnerState.ALIVE and found.start_usec is not None
    return lstart_text(found.start_usec // 1_000_000) if alive else ""


def _posix_start(pid):
    result = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True,
                            timeout=5, env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
    return " ".join(result.stdout.split()) if result.returncode == 0 else ""


def incarnation(pid, platform=None):
    """`<pid>:<start time>`, or "" when no such process runs."""
    pid = str(pid)
    if not pid.isdigit():
        return ""
    start = _windows_start(pid) if (platform or sys.platform) == "win32" else _posix_start(pid)
    return f"{pid}:{start}" if start else ""


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: process_incarnation.py <pid>", file=sys.stderr)
        return 2
    try:
        found = incarnation(args[0])
    except (OSError, subprocess.SubprocessError):
        found = ""
    if not found:
        return 1
    print(found)
    return 0


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    sys.exit(main())
