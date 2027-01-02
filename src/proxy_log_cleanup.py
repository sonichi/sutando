#!/usr/bin/env python3
"""Clean up old credential-proxy logs, once per file: entries in the form of an earlier version are blanked.

Files: `<workspace>/logs/credential-proxy.log`, its `.1` copy, and `/tmp/credential-proxy.log`.

An entry is blanked where it stands: its bytes become spaces, its line ends stay, and every other byte of the file is
left as it is. Nothing is moved, cut or renamed, so the file keeps its owner and mode, a proxy that has it open goes
on appending to the same file, and no copy of the old content is made. Of each entry the rest is blanked before the
words it is found by, with a sync between, so a run cut off anywhere is finished by the next one.

A file is done once: `<workspace>/state/proxy-log-cleanup.json` keeps which (device, inode and a hash of how
it begins, as a system may give a deleted file's inode to the next one) and how many entries.
Started in the background by `src/launchd/credential-proxy-wrapper.sh`, by `src/startup.sh` where the proxy has no
launchd job, and at a session launch while no proxy runs (skills/quota-tracker/scripts/install-statusline.py).

    python3 src/proxy_log_cleanup.py [--workspace DIR]

Prints one line with the count, and nothing of what the files hold.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import Iterator, List, Optional, Tuple

sys.path[:0] = [] if str(Path(__file__).resolve().parent) in sys.path else [str(Path(__file__).resolve().parent)]

NAME = "credential-proxy.log"
TMP_LOG = Path("/tmp") / NAME
DONE = "proxy-log-cleanup.json"
CHUNK = 4 << 20
OVERLAP = 512
BEGINS = 4096
ENTRY_MAX = 2 << 20     # over the longest command line macOS runs
BATCH = 256

_HEAD = re.compile(rb"Command failed: (?:/[^\s]{1,200}/)?security add-generic-password ")
_NEXT_ENTRY = re.compile(rb"\n(?=\d\d:\d\d:\d\d\.\d{3} \[Proxy\])")
_VALUE = re.compile(rb"(?:^|\s)-w\s+(?=\{)")
_ONE_LINE = re.compile(rb"[^\n]*\s-X [0-9a-fA-F]+[^\n]*")
_STRUCTURE = re.compile(rb'["{}]')
_STRING_END = re.compile(rb'(?:[^"\\]|\\.)*"', re.S)


class Changed(Exception):
    """The file is no longer what was read: another program cut or rewrote it."""


def files(ws: Path) -> List[Path]:
    log = Path(ws) / "logs" / NAME
    return [log, log.with_name(log.name + ".1"), TMP_LOG]


def _done(ws: Path) -> dict:
    from workspace_default import status_path
    try:
        data = json.loads(status_path(DONE, Path(ws)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _mark(fd: int, size: int) -> dict:
    """What tells this file again after it has grown or was renamed."""
    st = os.fstat(fd)
    return {"id": f"{st.st_dev}:{st.st_ino}", "begins": size, "hash": hashlib.sha256(os.pread(fd, size, 0)).hexdigest()[:16]}


def _is_marked(path: Path, entry: object) -> bool:
    if not isinstance(entry, dict) or not isinstance(entry.get("begins"), int):
        return False
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return False
    try:
        return _mark(fd, entry["begins"]).items() <= entry.items()
    finally:
        os.close(fd)


def _wanted(path: Path, done: dict) -> bool:
    """Whether `path` is a file of ours with something in it that was not cleaned yet; a link is not followed."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_size == 0:
        return False
    # Every mark is looked at: a cleaned log that was rotated since is the same file under its new name.
    return not any(_is_marked(path, e) for e in done.values())


def pending(ws: Path) -> bool:
    """Whether any file is left to clean; reads at most how each file begins."""
    done = _done(ws)
    return any(_wanted(p, done) for p in files(ws))


def _object_end(data: bytes, at: int) -> Optional[int]:
    """Where the JSON object that starts at `at` ends, over line breaks too; None when it does not end in `data`."""
    depth = 0
    while True:
        m = _STRUCTURE.search(data, at)
        if m is None:
            return None
        at = m.end()
        if m.group() == b'"':
            m = _STRING_END.match(data, at)
            if m is None:
                return None
            at = m.end()
        else:
            depth += 1 if m.group() == b"{" else -1
            if depth == 0:
                return at


def _length(rest: bytes) -> int:
    """How much of `rest`, the text after an entry's first words, is the command: to the end of the line its value ends
    on; where that can't be told, to the next entry of the log."""
    cut = _NEXT_ENTRY.search(rest)
    rest = rest[:cut.start()] if cut else rest
    line = rest.split(b"\n", 1)[0]
    value = _VALUE.search(rest)
    end = _object_end(rest, value.end()) if value else None
    if end is None and (not line.strip() or _ONE_LINE.fullmatch(line)):
        end = 0
    if end is None:
        return len(rest.rstrip(b"\n"))
    stop = rest.find(b"\n", end)
    return len(rest) if stop < 0 else stop


def _line_start(fd: int, at: int) -> int:
    back = os.pread(fd, min(at, 65536), max(0, at - 65536))
    nl = back.rfind(b"\n")
    return at if nl < 0 and at > 65536 else at - len(back) + nl + 1


def entries(fd: int, size: int) -> Iterator[Tuple[int, int, int]]:
    """(start, end of its first words, end) of each entry in the first `size` bytes, read a chunk at a time."""
    pos = after = 0
    while pos < size:
        buf = os.pread(fd, min(CHUNK + OVERLAP, size - pos), pos)
        if not buf:
            raise Changed
        for m in _HEAD.finditer(buf):
            at, head = pos + m.start(), pos + m.end()
            if at < after:
                continue
            after = head + _length(os.pread(fd, min(ENTRY_MAX, size - head), head))
            yield _line_start(fd, at), head, after
        pos += CHUNK


def _blank(fd: int, start: int, end: int) -> None:
    """Bytes [start, end) as spaces, line ends kept, in one write; Changed when the file no longer reaches that far."""
    was = os.pread(fd, end - start, start)
    if len(was) != end - start or os.fstat(fd).st_size < end:
        raise Changed
    if os.pwrite(fd, re.sub(rb"[^\n]", b" ", was), start) != end - start:
        raise OSError("short write")


def _finish(fd: int, batch: list) -> None:
    for _start, head, end in batch:
        _blank(fd, head, end)
    os.fsync(fd)
    for start, head, _end in batch:
        _blank(fd, start, head)


def clean(path: Path) -> Tuple[dict, int]:
    """(the file's mark, how many entries were blanked). Raises OSError or Changed when it is not finished."""
    fd = os.open(path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
    try:
        st, count, batch = os.fstat(fd), 0, []
        for entry in entries(fd, st.st_size):
            batch.append(entry)
            count += 1
            if len(batch) == BATCH:
                _finish(fd, batch)
                batch = []
        _finish(fd, batch)
        os.fsync(fd)
        return _mark(fd, min(st.st_size, BEGINS)), count
    finally:
        os.close(fd)


def run(ws: Path) -> Optional[int]:
    """Clean every file that is left; how many entries, None when there was no file to clean (or another run has it)."""
    from file_lock import try_lock_fd
    from local_record import write_whole
    from workspace_default import status_path
    if not pending(ws):
        return None
    marker = status_path(DONE, Path(ws))
    marker.parent.mkdir(parents=True, exist_ok=True)
    lock = os.open(str(marker.with_suffix(".lock")), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if not try_lock_fd(lock):
            return None
        total = None
        for path in files(ws):
            done = _done(ws)
            if not _wanted(path, done):
                continue
            try:
                mark, count = clean(path)
            except (OSError, Changed) as e:
                print(f"proxy-log-cleanup: {path.name} left for the next start ({type(e).__name__})", flush=True)
                continue
            write_whole(marker, {**done, str(path): {**mark, "entries": count}})
            total = (total or 0) + count
        return total
    finally:
        os.close(lock)


def _low_priority() -> None:
    try:
        os.nice(19)
        if sys.platform == "darwin":
            os.setpriority(4, 0, 0x1000)    # PRIO_DARWIN_PROCESS, PRIO_DARWIN_BG: disk reads wait for others too
    except OSError:
        pass


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workspace", default="")
    a = ap.parse_args(argv)
    from workspace_default import resolve_workspace
    ws = Path(a.workspace) if a.workspace else resolve_workspace()
    _low_priority()
    count = run(ws)
    if count is not None:
        print(f"proxy-log-cleanup: old proxy logs cleaned up, {count} {'entry' if count == 1 else 'entries'}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
