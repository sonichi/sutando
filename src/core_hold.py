#!/usr/bin/env python3
"""The owner of who-holds-this-run records: the live core's, and the rule for reading one beside a worker's.

  state/core-holds/<run id>          "core <nonce>": the live core was told to run it
  state/attribution/<run id>         the worker it was given to (written by whoever routes; format unchanged)
  state/attribution-nonces/<run id>  that grant's nonce, written here on the router's behalf

The core's record is written when its own session watcher announces the task, removed when the run is given
to a worker, and dropped once the task file has left `tasks/`. The contract:

- A hold is (session, run id, nonce), and `holder()` is the one rule for it. Every grant carries a fresh
  random nonce; a repeated announcement or assignment keeps it. A reader that acts later compares all three
  again right before acting: the same session holding the run a second time is a different hold.
- Absence is not proof. No record, an unreadable one, or a grant with no readable nonce is unknown.
- A core record AND a worker record for one run are unknown: neither side is inferred, whichever is newer.
- A transfer removes the old holder's record first, then writes the new one, so a crash or a gap between
  the two reads as nobody, never as the wrong holder. A worker's nonce is written before its record.
- Keyed by local run id (`task-<id>`, `task-<id>~~2`), never the broker's task id: a record left by an
  earlier run says nothing about a later one.

It prevents accidental mix-ups between sessions that share a workspace. It is no protection against one
that edits these files. Stdlib only and run with `-I -S`, so a grant costs one bare interpreter start.

  core_hold.py grant <workspace> <run id>
"""
from __future__ import annotations

import os
import re
import secrets
import stat
import sys
import time
from pathlib import Path
from typing import NamedTuple

CORE = "core"
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._~-]{0,199}")
_NONCE = re.compile(r"[0-9a-f]{32}")
_STALE_TMP_S = 60.0


class Hold(NamedTuple):
    session: str
    run_id: str
    nonce: str


def _dir(workspace) -> Path:
    return Path(workspace) / "state" / "core-holds"


def _checked(run_id: str) -> str:
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        raise ValueError(f"not a run id: {run_id!r}")
    return run_id


def hold_path(workspace, run_id: str) -> Path:
    return _dir(workspace) / _checked(run_id)


def worker_nonce_path(workspace, run_id: str) -> Path:
    return Path(workspace) / "state" / "attribution-nonces" / _checked(run_id)


def grant(workspace, run_id: str) -> bool:
    """Record that the live core holds `run_id`. True when this call wrote it, False when it stood already."""
    path = hold_path(workspace, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    _drop_finished(workspace, keep=run_id)
    # Content first, then the name: a reader never sees an empty record, and link() never replaces one.
    tmp = path.parent / f".{run_id}.{os.getpid()}.tmp"
    try:
        tmp.write_text(f"{CORE} {secrets.token_hex(16)}\n", encoding="utf-8")
        try:
            os.link(tmp, path)
        except FileExistsError:
            return False
        return True
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def withdraw(workspace, run_id: str) -> bool:
    """Remove the core's record: the run is about to be given to someone else. False when it could not be
    removed; the caller goes on, since a record beside the new holder's reads as unknown."""
    try:
        hold_path(workspace, run_id).unlink()
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        return False
    return True


def new_worker_nonce(workspace, run_id: str) -> bool:
    """A fresh nonce for a worker grant about to be made. False when it could not be written: the grant goes
    on without one, and nobody can prove that hold. An earlier grant's nonce is never left in its place."""
    try:
        path = worker_nonce_path(workspace, run_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
        tmp = path.parent / f".{run_id}.{os.getpid()}.tmp"
        try:
            tmp.write_text(secrets.token_hex(16) + "\n", encoding="utf-8")
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    except (OSError, ValueError) as e:
        print(f"core_hold: {run_id}: its nonce was not written ({e})", file=sys.stderr)
        return False
    return True


def drop_worker_nonce(workspace, run_id: str) -> None:
    """After a worker grant is gone: its nonce goes too. One left behind proves nothing without the grant."""
    try:
        worker_nonce_path(workspace, run_id).unlink(missing_ok=True)
    except (OSError, ValueError):
        pass


def holder(workspace, run_id: str) -> "Hold | None":
    """Who holds the run, or None for unknown: no record, an unreadable one, no nonce, or both kinds."""
    try:
        core = _read(hold_path(workspace, run_id))
        worker = _read(Path(workspace) / "state" / "attribution" / run_id)
        if (core is None) == (worker is None):
            return None
        if core is not None:
            session, _, nonce = core.partition(" ")
            valid = session == CORE
        else:
            session, nonce = worker, _read(worker_nonce_path(workspace, run_id)) or ""
            valid = session != CORE and bool(_RUN_ID.fullmatch(session))
    except (OSError, ValueError):
        return None
    return Hold(session, run_id, nonce) if valid and _NONCE.fullmatch(nonce) else None


def _read(path: Path) -> "str | None":
    """The record's text, None when there is none; raises for anything that is not a readable regular file."""
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise OSError(f"{path.name} is not a regular file")
        return path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None


def _drop_finished(workspace, keep: str) -> None:
    """Forget runs whose task file has left `tasks/`: every bridge archives it there once it is settled."""
    try:
        live = os.listdir(Path(workspace) / "tasks")
        held = os.listdir(_dir(workspace))
    except OSError:
        return
    for name in held:
        path = _dir(workspace) / name
        try:
            if name.startswith("."):
                if time.time() - path.lstat().st_mtime > _STALE_TMP_S:
                    path.unlink()
            elif name != keep and not any(f.startswith(name + ".") for f in live):
                path.unlink()
        except OSError:
            continue


def main(argv: "list[str]") -> int:
    if len(argv) != 3 or argv[0] != "grant":
        print(__doc__, file=sys.stderr)
        return 2
    try:
        grant(argv[1], argv[2])
    except (OSError, ValueError) as e:
        print(f"core_hold: {argv[2]}: not recorded ({e})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
