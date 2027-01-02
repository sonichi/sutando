"""Which of a process's files it holds open, on Windows: what `lsof -p` answers elsewhere.

Asks the Restart Manager to LIST the programs that have a file open, and nothing else of it.
`windows_file_holders.py <pid>:<start>` reads a JSON list of paths from stdin and prints
`{"files": [["own" | "other" | "none", pid], ...]}`, or `{"error": "..."}`. "own" is that process
or one it started, directly or not. Stdlib only.
"""
import json
import os
import sys

import process_incarnation
import windows_process

_MORE_DATA = 234


def _library():
    import ctypes
    return ctypes.WinDLL("rstrtmgr")


def holders(path, library=None):
    """[(pid, start in microseconds since 1970)] of the programs that have `path` open; OSError when
    Windows does not say."""
    import ctypes
    from ctypes import wintypes

    class Program(ctypes.Structure):  # RM_PROCESS_INFO
        _fields_ = [("pid", ctypes.c_uint32), ("start_low", ctypes.c_uint32), ("start_high", ctypes.c_uint32),
                    ("name", ctypes.c_uint16 * 256), ("service", ctypes.c_uint16 * 64), ("kind", ctypes.c_int32),
                    ("status", ctypes.c_uint32), ("session", ctypes.c_uint32), ("restartable", ctypes.c_int32)]

    def ask(call, *args, more=False):
        code = call(*args)
        if code and not (more and code == _MORE_DATA):
            raise OSError(code, f"{call.__name__} answered {code}")
        return code

    library = library or _library()
    session, key = wintypes.DWORD(), (ctypes.c_uint16 * 33)()
    ask(library.RmStartSession, ctypes.byref(session), 0, key)
    try:
        ask(library.RmRegisterResources, session, 1, (ctypes.c_wchar_p * 1)(path), 0, None, 0, None)
        room = 8
        for _ in range(6):  # the list can grow between two calls
            needed, count, why = wintypes.UINT(), wintypes.UINT(room), wintypes.DWORD()
            found = (Program * room)()
            if not ask(library.RmGetList, session, ctypes.byref(needed), ctypes.byref(count), found,
                       ctypes.byref(why), more=True):
                return [(p.pid, ((p.start_high << 32 | p.start_low) - 116444736000000000) // 10)
                        for p in found[:count.value]]
            room = needed.value + 8
        raise OSError(_MORE_DATA, "the list of programs kept growing")
    finally:
        library.RmEndSession(session)


def family(root, processes):
    """{(pid, start)} of `root` and everything below it. A child is never older than its parent: an
    older one names a parent that is gone and whose number was given out again."""
    below = {}
    for pid, parent, start in processes:
        below.setdefault(parent, []).append((pid, start))
    found = [(pid, start) for pid, _, start in processes if pid == root]
    seen = set(found)
    for pid, start in found:
        for child in below.get(pid, ()):
            if child[1] >= start and child not in seen:
                seen.add(child)
                found.append(child)
    return seen


def classify(incarnation, paths):
    pid = int(incarnation.partition(":")[0])
    # Each file is asked about first: a program that opened one is then in the list read after it.
    asked = [holders(path) for path in paths]
    processes = windows_process.processes()
    if processes is None:
        raise OSError("the process list could not be read")
    if process_incarnation.incarnation(pid) != incarnation:
        raise OSError(f"process {pid} is no longer the one asked about")
    own = family(pid, processes)
    answers = []
    for found in asked:
        mine = [holder for holder in found if holder in own]
        answers.append(["own", mine[0][0]] if mine else ["other", found[0][0]] if found else ["none", 0])
    return answers


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: windows_file_holders.py <pid>:<start>  (a JSON list of paths on stdin)", file=sys.stderr)
        return 2
    try:
        if os.name != "nt":
            raise OSError("only Windows is asked this way")
        answer = {"files": classify(args[0], json.loads(sys.stdin.buffer.read().decode("utf-8")))}
    except (OSError, ValueError, AttributeError) as exc:
        answer = {"error": str(exc)}
    print(json.dumps(answer))
    return 0


if __name__ == "__main__":
    sys.exit(main())
