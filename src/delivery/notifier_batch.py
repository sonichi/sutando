#!/usr/bin/env python3
"""Several of the Codex notifier's read-only questions answered in ONE interpreter start.

    notifier_batch.py <kind> <args...> [--next <kind> <args...>]...

Each group is one command line the notifier otherwise runs as its own process, handed unchanged
to that command's own entry point in this process:

    dispatch     src/delivery/task_dispatch.py <args>     (has-result, head-abandoned, ...)
    pickup       src/delivery/codex_pickup.py <args>      (ready, ...)
    incarnation  src/process_incarnation.py <pid>

One line is printed per group, in order: `<exit status>|<what the command printed>` (its last
line break removed; a command prints at most one line). Nothing is decided here: the notifier
reads each status exactly as it reads the separate command's. A command that raises reports
status 1, as an uncaught exception does for a process.

On Windows src/agent/codex/cli/task-notifier.sh calls this, because a process start costs up to half a
second there; everywhere else it runs the separate commands.
Only commands that answer a question are batched. `inflight-live` also drops a marker an earlier
core left, exactly as it does on its own; nothing else here writes, and nothing reads stdin.
"""
from __future__ import annotations

import contextlib
import io
import sys
import traceback
from pathlib import Path

SRC = Path(__file__).resolve().parents[1]
SEPARATOR = "--next"
# The commands of each kind that only answer. Anything else is refused, not run.
READ_ONLY = {
    "dispatch": {"has-result", "head-abandoned", "inflight-live", "worker-holds", "priority-tier",
                 "announced-entry"},
    "pickup": {"ready"},
    "incarnation": None,
}


def split_groups(argv: list) -> list:
    groups, current = [], []
    for arg in argv:
        if arg == SEPARATOR:
            groups.append(current)
            current = []
        else:
            current.append(arg)
    groups.append(current)
    return groups


def _entry(kind: str):
    if str(SRC) not in sys.path:
        sys.path.insert(0, str(SRC))
    if kind == "dispatch":
        from delivery import task_dispatch
        return task_dispatch._main
    if kind == "incarnation":
        import process_incarnation
        return process_incarnation.main
    if kind == "pickup":
        from delivery import codex_pickup

        def run(args):
            saved = sys.argv
            sys.argv = [str(SRC / "delivery" / "codex_pickup.py"), *args]
            try:
                return codex_pickup.main()
            finally:
                sys.argv = saved
        return run
    return None


def run_group(group: list) -> "tuple[int, str]":
    """(exit status, printed text) of one command, run through its own entry point."""
    if not group or group[0] not in READ_ONLY:
        return 2, ""
    kind, args = group[0], group[1:]
    allowed = READ_ONLY[kind]
    if allowed is not None and (not args or args[0] not in allowed):
        return 2, ""
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            status = _entry(kind)(list(args))
    except SystemExit as exc:
        status = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    except Exception:  # noqa: BLE001 - what an uncaught exception is for a process: status 1
        traceback.print_exc()
        status = 1
    return int(status or 0), out.getvalue().rstrip("\r\n")


def main(argv: "list | None" = None) -> int:
    groups = split_groups(list(sys.argv[1:] if argv is None else argv))
    lines = []
    for group in groups:
        status, printed = run_group(group)
        if "\n" in printed or "\r" in printed:
            return 3                     # more than one line: not something this format carries
        lines.append(f"{status}|{printed}")
    sys.stdout.write("".join(line + "\n" for line in lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
