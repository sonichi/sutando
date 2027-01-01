#!/usr/bin/env python3
"""windows_fswatch.py -- the native half of the Windows `fswatch` in host-posix-tools.sh.

One small long-lived process that prints, on stdout, one line per entry that appeared or changed
directly inside a watched directory: `<prefix>/<name>`, LF-ended, UTF-8, nothing else. That is
the contract of `fswatch --event Created --event Renamed --event Updated <dir>...` as the task
watcher reads it, so the caller cannot tell this from the polling loop it replaces.

    python -I -S windows_fswatch.py --watch <pid,pid> [--latency 0.1] [--sweep 2] <spec>...

<spec> is `<windows directory>|<prefix to print>`: the caller names the spelling its own
comparisons use (an MSYS physical path), which this process could not derive.
--watch names Windows pids. When any of them ends, nobody reads these lines and this process
ends at once (it holds a handle to each, so a recycled pid cannot keep it alive). It also ends
when stdout closes. It never outlives the watcher that started it.

Changes come from ReadDirectoryChangesW (ctypes, standard library only; a PowerShell
FileSystemWatcher did the same job in a 90-120 MB process, this one idles in a tenth of that).
Two guards keep the polling loop's guarantees:
  * a short settle (--latency) before a batch is printed, so a file is not announced in the
    instant it is created and still empty;
  * a signature sweep (mtime + size per entry, every --sweep seconds) that prints whatever
    changed without a notification: a full buffer, or a file that landed between the first
    listing and the first read.
Exit 0: a watched pid ended or stdout closed. Exit 3: it could not start watching (not Windows,
a directory or pid that cannot be opened); the caller polls instead. Exit 1: a watch failed later.
"""
import os
import sys
import time

FILE_LIST_DIRECTORY = 0x0001
SHARE_ALL = 0x1 | 0x2 | 0x4
OPEN_EXISTING = 3
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
# file name | directory name | size | last write | creation
NOTIFY_FILTER = 0x1 | 0x2 | 0x8 | 0x10 | 0x40
ACTIONS_REPORTED = (1, 3, 5)          # added, modified, renamed-to
SYNCHRONIZE = 0x00100000
ERROR_NOTIFY_ENUM_DIR = 1022          # the buffer overflowed: changes were dropped
BUFFER_BYTES = 65536
OVERFLOW = object()


def fail_start(why):
    sys.stderr.write("windows-fswatch: cannot start: %s\n" % why)
    sys.stderr.flush()
    os._exit(3)


def parse_args(argv):
    watch, latency, sweep, specs = "", 0.1, 2.0, []
    it = iter(argv)
    for arg in it:
        if arg == "--watch":
            watch = next(it, "")
        elif arg == "--latency":
            latency = float(next(it, "0.1"))
        elif arg == "--sweep":
            sweep = float(next(it, "2"))
        else:
            specs.append(arg)
    roots = []
    for spec in specs:
        cut = spec.rfind("|")
        if cut < 1:
            fail_start("bad spec %r" % spec)
        roots.append({"dir": spec[:cut], "prefix": spec[cut + 1:], "seen": {}})
    pids = [int(p) for p in watch.split(",") if p.strip().isdigit()]
    return pids, max(0.0, latency), max(0.2, sweep), roots


def signature(path):
    """(mtime ns, size) of an entry, a directory's size read as 0; None when it is gone."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, 0 if os.path.isdir(path) else st.st_size)


def listing(directory):
    try:
        with os.scandir(directory) as entries:
            return [e.name for e in entries]
    except OSError:
        return []


def main(argv):
    if sys.platform != "win32":
        fail_start("not a native Windows interpreter (%s)" % sys.platform)
    import ctypes
    import queue
    import threading
    from ctypes import wintypes

    pids, latency, sweep, roots = parse_args(argv)
    if not roots:
        fail_start("no directory to watch")
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    k32.ReadDirectoryChangesW.restype = wintypes.BOOL
    k32.ReadDirectoryChangesW.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD, wintypes.BOOL,
                                          wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
                                          wintypes.LPVOID]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.WaitForMultipleObjects.restype = wintypes.DWORD
    k32.WaitForMultipleObjects.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE), wintypes.BOOL,
                                           wintypes.DWORD]
    invalid = wintypes.HANDLE(-1).value

    out = sys.stdout.buffer

    def emit(root, name):
        try:
            out.write(("%s/%s\n" % (root["prefix"], name)).encode("utf-8"))
            out.flush()
        except (OSError, ValueError):
            os._exit(0)                # stdout closed: the reader is gone

    def publish(root, name, force):
        """Print `name` when it exists and (unless forced) differs from what was last printed."""
        sig = signature(os.path.join(root["dir"], name))
        if sig is None:
            root["seen"].pop(name, None)
            return
        if not force and root["seen"].get(name) == sig:
            return
        root["seen"][name] = sig
        emit(root, name)

    def sweep_all():
        for root in roots:
            names = listing(root["dir"])
            present = set(names)
            for gone in [n for n in root["seen"] if n not in present]:
                del root["seen"][gone]
            for name in names:
                publish(root, name, False)

    # The watched pids first: a handle to each, so their end is a wake-up, not a poll.
    owners = []
    for pid in pids:
        handle = k32.OpenProcess(SYNCHRONIZE, False, pid)
        if not handle:
            fail_start("cannot open watched pid %d (error %d)" % (pid, ctypes.get_last_error()))
        owners.append(handle)

    handles = []
    for root in roots:
        if not os.path.isdir(root["dir"]):
            fail_start("not a directory: %s" % root["dir"])
        handle = k32.CreateFileW(root["dir"], FILE_LIST_DIRECTORY, SHARE_ALL, None, OPEN_EXISTING,
                                 FILE_FLAG_BACKUP_SEMANTICS, None)
        if not handle or handle == invalid:
            fail_start("cannot open %s (error %d)" % (root["dir"], ctypes.get_last_error()))
        handles.append(handle)
        # What is already there is not news.
        for name in listing(root["dir"]):
            sig = signature(os.path.join(root["dir"], name))
            if sig is not None:
                root["seen"][name] = sig

    if owners:
        def owner_gone():
            array = (wintypes.HANDLE * len(owners))(*owners)
            k32.WaitForMultipleObjects(len(owners), array, False, 0xFFFFFFFF)
            os._exit(0)                # a watched process ended (or the wait itself failed)
        threading.Thread(target=owner_gone, daemon=True).start()

    events = queue.Queue()
    # A reader that dies must not leave a process that looks alive and hears nothing.
    threading.excepthook = lambda args: os._exit(1)

    def reader(index, handle):
        buf = ctypes.create_string_buffer(BUFFER_BYTES)
        got = wintypes.DWORD(0)
        while True:
            ok = k32.ReadDirectoryChangesW(handle, buf, BUFFER_BYTES, False, NOTIFY_FILTER,
                                           ctypes.byref(got), None, None)
            if not ok:
                if ctypes.get_last_error() == ERROR_NOTIFY_ENUM_DIR:
                    events.put(OVERFLOW)
                    continue
                sys.stderr.write("windows-fswatch: watch on %s failed (error %d)\n"
                                 % (roots[index]["dir"], ctypes.get_last_error()))
                sys.stderr.flush()
                os._exit(1)
            if got.value == 0:
                events.put(OVERFLOW)
                continue
            data = buf.raw[:got.value]
            offset = 0
            while True:
                nxt = int.from_bytes(data[offset:offset + 4], "little")
                action = int.from_bytes(data[offset + 4:offset + 8], "little")
                length = int.from_bytes(data[offset + 8:offset + 12], "little")
                name = data[offset + 12:offset + 12 + length].decode("utf-16-le", "replace")
                if action in ACTIONS_REPORTED and name:
                    events.put((index, name))
                if not nxt:
                    break
                offset += nxt

    for index, handle in enumerate(handles):
        threading.Thread(target=reader, args=(index, handle), daemon=True).start()

    # The first sweep comes early: it covers what landed between the listing and the first read.
    next_sweep = time.monotonic() + min(0.5, sweep)
    while True:
        try:
            first = events.get(timeout=max(0.05, min(1.0, next_sweep - time.monotonic())))
        except queue.Empty:
            first = None
        if first is not None:
            if latency:
                time.sleep(latency)
            batch, overflow = [], False
            item = first
            while True:
                if item is OVERFLOW:
                    overflow = True
                elif item not in batch:
                    batch.append(item)
                try:
                    item = events.get_nowait()
                except queue.Empty:
                    break
            # A notified entry is printed even when its signature is the one last seen: the
            # notification itself says it was written (a same-size rewrite inside one clock tick).
            for index, name in batch:
                publish(roots[index], name, True)
            if overflow:
                next_sweep = 0.0
        if time.monotonic() >= next_sweep:
            sweep_all()
            next_sweep = time.monotonic() + sweep


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except KeyboardInterrupt:
        os._exit(0)
