#!/usr/bin/env python3
"""Clean up old credential-proxy logs, once per file: entries in the form of an earlier version are blanked.

Files: `<workspace>/logs/credential-proxy.log`, its `.1` copy, and `/tmp/credential-proxy.log`.

An entry is blanked where it stands: its bytes become spaces, its line ends stay, and every other byte of the file is
left as it is. Nothing is moved, cut or renamed, so the file keeps its owner and mode, a proxy that has it open goes
on appending to the same file, and no copy of the old content is made. An entry is blanked from its end towards the
words it is found by, with a sync between, so a run cut off anywhere is finished by the next one.

A file is done once, and later only what was added since is looked at: `<workspace>/state/proxy-log-cleanup.json` keeps which (device, inode and a hash of how
it begins, as a system may give a deleted file's inode to the next one), how far, and how many entries. The log in `/tmp`
is left out of a run under another home folder than this person's own, as a test has.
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
# Lines of spaces, as a run that was cut off leaves the later lines of an entry.
_BLANKED = re.compile(rb"(?:\n *(?=\n|\Z))*\n +(?=\n|\Z)(?:\n *(?=\n|\Z))*")
_VALUE = re.compile(rb"(?:^|\s)-w\s+(?=\{)")
_ONE_LINE = re.compile(rb"[^\n]*\s-X [0-9a-fA-F]+[^\n]*")
_STRUCTURE = re.compile(rb'["{}]')
_STRING_END = re.compile(rb'(?:[^"\\]|\\.)*"', re.S)


class Changed(Exception):
    """The file is no longer what was read: another program cut or rewrote it."""


def _own_home() -> bool:
    import pwd
    try:
        return os.path.realpath(Path.home()) == os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir)
    except (KeyError, RuntimeError):
        return False


def files(ws: Path) -> List[Path]:
    log = Path(ws) / "logs" / NAME
    return [log, log.with_name(log.name + ".1"), *([TMP_LOG] if _own_home() else [])]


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


def _known(path: Path, size: int, done: dict) -> dict:
    """The record of `path`'s own content, {} when it has none. Every one is looked at: a cleaned log that was
    rotated since is the same file under its new name."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return {}
    try:
        for entry in done.values():
            if isinstance(entry, dict) and all(isinstance(entry.get(k), int) for k in ("begins", "length", "entries")) \
                    and entry["length"] <= size and _mark(fd, entry["begins"]).items() <= entry.items():
                return entry
    finally:
        os.close(fd)
    return {}


def _left(path: Path, done: dict) -> Optional[dict]:
    """The record of what was done of `path` ({} for nothing) while it is a file of ours with something not looked at
    yet, else None; a link is not followed."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_size == 0:
        return None
    known = _known(path, st.st_size, done)
    return known if known.get("length") != st.st_size else None


def pending(ws: Path) -> bool:
    """Whether any file is left to clean; reads at most how each file begins."""
    done = _done(ws)
    return any(_left(p, done) is not None for p in files(ws))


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
    if end is None:
        cut = _BLANKED.search(rest)
        if cut and line.strip():
            return cut.end()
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


def entries(fd: int, size: int, pos: int = 0) -> Iterator[Tuple[int, int, int, int]]:
    """(start of its line, its first words' start and end, its end) of each entry from `pos` to `size`, read a chunk at
    a time."""
    after = 0
    while pos < size:
        buf = os.pread(fd, min(CHUNK + OVERLAP, size - pos), pos)
        if not buf:
            raise Changed
        for m in _HEAD.finditer(buf):
            at, head = pos + m.start(), pos + m.end()
            if at < after:
                continue
            after = head + _length(os.pread(fd, min(ENTRY_MAX, size - head), head))
            yield _line_start(fd, at), at, head, after
        pos += CHUNK


def _blank(fd: int, start: int, end: int) -> None:
    """Bytes [start, end) as spaces, line ends kept, in one write; Changed when the file no longer reaches that far."""
    was = os.pread(fd, end - start, start)
    if len(was) != end - start or os.fstat(fd).st_size < end:
        raise Changed
    if os.pwrite(fd, re.sub(rb"[^\n]", b" ", was), start) != end - start:
        raise OSError("short write")


def _finish(fd: int, batch: list) -> None:
    """The later lines of each entry, then the rest of its first, then its first words."""
    steps: Tuple[list, list, list] = ([], [], [])
    for start, at, head, end in batch:
        line = os.pread(fd, end - head, head).find(b"\n")
        first = end if line < 0 else head + line
        steps[0].extend([(at, head, first, end)] if first < end else [])
        steps[1].append((at, head, head, first))
        steps[2].append((at, head, start, head))
    for step in filter(None, steps):
        for at, head, since, until in step:
            # The log may have been emptied and filled again since it was read.
            if not _HEAD.fullmatch(os.pread(fd, head - at, at)):
                raise Changed
            _blank(fd, since, until)
        os.fsync(fd)


def clean(path: Path, since: int = 0) -> Tuple[dict, int]:
    """(the file's record from `since` on, how many entries were blanked). Raises OSError or Changed when it is not finished."""
    fd = os.open(path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
    try:
        st, count, batch = os.fstat(fd), 0, []
        for entry in entries(fd, st.st_size, max(0, since - OVERLAP)):
            batch.append(entry)
            count += 1
            if len(batch) == BATCH:
                _finish(fd, batch)
                batch = []
        _finish(fd, batch)
        return {**_mark(fd, min(st.st_size, BEGINS)), "length": st.st_size}, count
    finally:
        os.close(fd)


def run(ws: Path) -> Optional[int]:
    """Clean what is left; how many entries, None when no file was new and none of them had any (or another run has it)."""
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
            known = _left(path, done)
            if known is None:
                continue
            try:
                mark, count = clean(path, known.get("length", 0))
                write_whole(marker, {**done, str(path): {**mark, "entries": known.get("entries", 0) + count}})
            except (OSError, Changed) as e:
                print(f"proxy-log-cleanup: {path.name} left for the next start ({type(e).__name__})", flush=True)
                continue
            if count or not known:      # a line for nothing found in what was added would itself be added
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
