#!/usr/bin/env python3
"""The owner of who-holds-this-run records: the live core's, and the rule for reading one beside a worker's.

  state/core-holds/<run id>          "core <nonce>": the live core was told to run it
  state/attribution/<run id>         the worker it was given to (written by whoever routes; format unchanged)
  state/attribution-nonces/<run id>  "<nonce> <inode> <mtime_ns>": that grant's nonce, bound to its exact file
  state/attribution/.<run id>.void/  the core's record could not be removed: no proof for this run any more

The core's record is written when its own session watcher announces the task, removed when the run is given
to a worker, and dropped once the task file has left `tasks/`. The contract:

- A hold is (session, run id, nonce), and `holder()` is the one rule for it. Every grant carries a fresh
  random nonce; a repeated announcement or assignment keeps it. A reader that acts later compares all three
  again right before acting: the same session holding the run a second time is a different hold.
- Absence is not proof. No record, an unreadable one, or a grant with no readable nonce is unknown.
- A core record AND a worker record for one run are unknown: neither side is inferred, whichever is newer.
- A transfer removes the old holder's record first, then writes the new one, so a crash or a gap between
  the two reads as nobody, never as the wrong holder. A worker's nonce is written before its record.
- Old proof never comes back. A leftover worker nonce fits only the grant file it was made for. A core
  record that cannot be removed voids the run: it stays unknown through give-back, re-announcement and
  regrant. The void mark is made before the new grant, in the folder that grant itself needs; failing that
  the old record is emptied. Only if all three fail can that record read as valid again.
- One writer at a time makes or ends a worker grant (`worker_writer`). A writer that cannot get the lock in
  time still assigns, without proof. No failure here stops an assignment or an announcement.
- Keyed by local run id (`task-<id>`, `task-<id>~~2`), never the broker's task id: a record left by an
  earlier run says nothing about a later one.

It prevents accidental mix-ups between sessions that share a workspace. It is no protection against one
that edits these files. Stdlib only and run with `-I -S`, so a grant costs one bare interpreter start.

  core_hold.py grant <workspace> <run id>
"""
from __future__ import annotations

import contextlib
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
_LOCK_WAIT_S = 1.0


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


def _nonces(workspace) -> Path:
    return Path(workspace) / "state" / "attribution-nonces"


def worker_nonce_path(workspace, run_id: str) -> Path:
    return _nonces(workspace) / _checked(run_id)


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


def void_path(workspace, run_id: str) -> Path:
    """A directory, so nothing that lists the attribution folder can take it for a task's record."""
    return Path(workspace) / "state" / "attribution" / f".{_checked(run_id)}.void"


def withdraw(workspace, run_id: str) -> bool:
    """Remove the core's record: the run changes hands. False when the run is void instead: its record could
    not be removed, now or earlier. The caller goes on either way."""
    try:
        path, void = hold_path(workspace, run_id), void_path(workspace, run_id)
    except ValueError:
        return True
    # A void run keeps its record: cleaning that up is what removes the mark.
    if os.path.lexists(void):
        return False
    try:
        path.unlink()
    except (FileNotFoundError, NotADirectoryError):
        pass
    except OSError as e:
        _void(path, void, e)
        return False
    return True


def _void(path: Path, void: Path, why: OSError) -> None:
    try:
        void.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(FileExistsError):
            void.mkdir()
        return
    except OSError:
        pass
    if not _empty(path):
        print(f"core_hold: {path.name}: its old record could be neither removed ({why}) nor voided", file=sys.stderr)


def _empty(path: Path) -> bool:
    """Make a record that cannot be removed unreadable as one."""
    try:
        os.close(os.open(path, os.O_WRONLY | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)))
    except OSError:
        return False
    return True


@contextlib.contextmanager
def worker_writer(workspace):
    """The one writer of worker grants and their nonces. Yields False when the lock was not had in time: the
    caller goes on, and leaves the nonces alone."""
    import file_lock  # not importable under -I -S, where only `grant` runs
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(file_lock.locked_file(_nonces(workspace) / ".lock", timeout=_LOCK_WAIT_S))
            alone = True
        except OSError as e:
            print(f"core_hold: worker grants are not locked ({e})", file=sys.stderr)
            alone = False
        yield alone


def new_worker_nonce(workspace, run_id: str, grant_file: Path) -> bool:
    """A fresh nonce for the worker grant about to be made by linking `grant_file`, bound to that very file
    (link() keeps its inode and mtime). Call it as the `worker_writer`. False when it could not be written:
    the grant goes on, and nobody can prove that hold."""
    try:
        path = worker_nonce_path(workspace, run_id)
        # A filesystem's own stamp can be milliseconds coarse, and an inode is reused at once.
        now = time.time_ns()
        os.utime(grant_file, ns=(now, now))
        tmp = path.parent / f".{run_id}.{os.getpid()}.tmp"
        try:
            tmp.write_text(f"{secrets.token_hex(16)} {_identity(os.stat(grant_file))}\n", encoding="utf-8")
            os.replace(tmp, path)
        finally:
            with contextlib.suppress(OSError):
                tmp.unlink()
    except (OSError, ValueError) as e:
        print(f"core_hold: {run_id}: its nonce was not written ({e})", file=sys.stderr)
        return False
    return True


def drop_worker_nonce(workspace, run_id: str) -> None:
    """A worker grant has ended: its nonce goes too, or is emptied when it cannot be removed."""
    try:
        path = worker_nonce_path(workspace, run_id)
        path.unlink(missing_ok=True)
    except ValueError:
        pass
    except OSError:
        _empty(path)


def holder(workspace, run_id: str) -> "Hold | None":
    """Who holds the run, or None for unknown: no record, an unreadable one, no nonce, or both kinds."""
    try:
        core, _ = _read(hold_path(workspace, run_id))
        worker, grant_file = _read(Path(workspace) / "state" / "attribution" / run_id)
        if (core is None) == (worker is None):
            return None
        if core is not None:
            session, _, nonce = core.partition(" ")
            valid = session == CORE
        else:
            session = worker
            nonce, _, made_for = (_read(worker_nonce_path(workspace, run_id))[0] or "").partition(" ")
            valid = session != CORE and bool(_RUN_ID.fullmatch(session)) and made_for == _identity(grant_file)
        try:
            void_path(workspace, run_id).lstat()
            return None
        except FileNotFoundError:
            pass
    except (OSError, ValueError):
        return None
    return Hold(session, run_id, nonce) if valid and _NONCE.fullmatch(nonce) else None


def _identity(st: os.stat_result) -> str:
    return f"{st.st_ino} {st.st_mtime_ns}"


def _read(path: Path) -> "tuple[str | None, os.stat_result | None]":
    """A record's text and the stat of the very file it came from; (None, None) when there is none. Raises
    for anything that is not a readable regular file."""
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise OSError(f"{path.name} is not a regular file")
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip(), os.fstat(fh.fileno())
    except FileNotFoundError:
        return None, None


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
                # The old record is gone, so the mark that voided it has nothing left to guard.
                with contextlib.suppress(FileNotFoundError):
                    void_path(workspace, name).rmdir()
        except (OSError, ValueError):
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
