"""Room Actions as this session's own agent, through an installed room-ops command run as a child.

The caller names the capability skills and the command module, and this module names no skill.
Running the command as a child process keeps every credential out of the caller's process.

- `locate(roots, names, module)`: the first `<root>/<name>/<module>` that exists, roots then names.
- `run(...)` / `call(cli, ...)`: one `action <verb> <room> <action>` call; the command's own JSON object
  ({ok, state, result | code, reason}), or {ok: False, state: "unavailable", reason} when it could
  not be run or printed nothing readable.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Callable, Iterable, Optional

DEFAULT_TIMEOUT_SEC = 60.0


def locate(roots: Iterable[Path], names: Iterable[str], module: str) -> Optional[Path]:
    names = tuple(names)
    for base in roots:
        for name in names:
            p = Path(base) / name / module
            if p.is_file():
                return p
    return None


def run(roots: Iterable[Path], names: Iterable[str], module: str, verb: str, room: str, action: str,
        arguments: Optional[dict] = None, *, extra: Iterable[str] = (), runner: Callable = subprocess.run,
        timeout: float = DEFAULT_TIMEOUT_SEC) -> dict:
    names = tuple(names)
    return call(locate(roots, names, module), names, verb, room, action, arguments,
                extra=extra, runner=runner, timeout=timeout)


def call(cli: Optional[Path], names: Iterable[str], verb: str, room: str, action: str,
         arguments: Optional[dict] = None, *, extra: Iterable[str] = (), runner: Callable = subprocess.run,
         timeout: float = DEFAULT_TIMEOUT_SEC) -> dict:
    """`run` with the command already located; `names` only label a missing one."""
    names = tuple(names)
    if cli is None:
        return {"ok": False, "state": "unavailable",
                "reason": f"no room Action capability installed ({' or '.join(names)})"}
    argv = [sys.executable, str(cli), "action", verb, room, action]
    if arguments is not None:
        argv += ["--args", json.dumps(arguments)]
    argv += list(extra)
    try:
        done = runner(argv, capture_output=True, text=True, timeout=timeout)
        out = json.loads(done.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        return {"ok": False, "state": "unavailable", "reason": f"{verb} {action}: {type(e).__name__}"}
    if not isinstance(out, dict):
        return {"ok": False, "state": "unavailable", "reason": f"{verb} {action}: not a JSON object"}
    return out
