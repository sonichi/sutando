"""Hold a file lock for a shell that cannot hand its own open file to this interpreter (Windows).
Args: <lock file> <seconds to wait>. Prints "held", keeps it until stdin closes; exits 75 if never free."""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from file_lock import try_lock_fd  # noqa: E402

BUSY = 75


def hold(path: str, wait_s: float, stdin=None, stdout=None, clock=time.monotonic, sleep=time.sleep) -> int:
    stdin = sys.stdin.buffer if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    give_up = clock() + wait_s
    with open(path, "ab") as stream:
        while not try_lock_fd(stream):  # any other failure is raised, so it never reads as "held elsewhere"
            if clock() >= give_up:
                return BUSY
            sleep(0.05)
        stdout.write("held\n")
        stdout.flush()
        stdin.read()
    return 0


if __name__ == "__main__":
    sys.exit(hold(sys.argv[1], float(sys.argv[2])))
