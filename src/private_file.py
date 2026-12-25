"""Write a file only its owner may open, atomically, and keep an existing one that way.

`replace_text` is the one temp-file-and-replace writer for a private file. On macOS and Linux it is
the mode on the temp file, as before. On Windows a mode means nothing, and a new file takes the
access list its folder hands down, so the temp file is created with a protected list (this user,
SYSTEM, Administrators) and carries it through the replace. If that temp file
cannot be created, nothing is written: the file already there keeps its bytes and its list, `report`
records the failure without contents, and the caller gets NotPrivate (an OSError). `repair` gives
the list to a file written before, when it is a regular file this user owns whose every name lies
in the app's data folder, judged by the identity of the folders above each name. That judgement
and the change are not one step: a name added, or a folder moved, after the last check is not seen.
Stdlib only; vendored byte-identical into the ag2-sparrow package by tools/sync_from_src.py.
"""
from __future__ import annotations

import contextlib
import glob
import json
import os
import secrets
import struct
import sys
import tempfile
import time
from typing import Any, Callable, NamedTuple, Optional, Sequence

SYSTEM, ADMINISTRATORS, OWNER_RIGHTS = "S-1-5-18", "S-1-5-32-544", "S-1-3-4"
ACCESS_ALLOWED, ACCESS_DENIED, INHERIT_ONLY = 0, 1, 0x08
PROBLEMS_ENV = "SUTANDO_PRIVATE_FILE_PROBLEMS"
PROBLEMS_NAME = "private-file-problems.jsonl"
PROBLEMS_KEPT = 50
APP_DATA_ENV = "SUTANDO_APP_SUPPORT"
CREATE_TRIES = 8
FACTS_UNREADABLE = "its owner and access list could not be read"
# Every folder the app keeps a credential file in, under its data folder: where a second name
# of one can be. Kept the same as the list of files the app repairs when it starts.
SIGN_IN_FOLDERS = (
    "channels/*", "workspace/.claude-sutando/channels/*", "workspace/agents/*.bridge/channels/ag2space",
    "workspace", "workspace/state", "workspace/state/auth", "workspace/state/metering",
    "workspace/agent-instances/*", "workspace/.codex-sutando", "workspace/.claude-sutando",
    "onboarding", "cloud-ssh", "connect-delivery", "accounts/codex", "accounts/codex-local/*",
    "sparrow/agents/*", "sparrow/agents/*/codex-home", "sparrow/agents/*/claude-config")
NO_ROOT = "the app's data folder is not known"
UNLISTED = "Windows would not list its names here, and not all were found in the app's sign-in folders"


class Facts(NamedTuple):
    """What Windows says of an open file. `aces` None is a file with no access list; each
    entry is (sid, mask, kind, flags)."""
    regular: bool
    links: int
    owner: str
    me: str
    aces: Optional[Sequence[tuple]]


class NotPrivate(OSError):
    """A private file could not be created with the protected list, so nothing was written."""


class NamesUnlisted(OSError):
    """Windows refused to list a file's names (error 50); `names_in` can still ask for them."""


class Repair(NamedTuple):
    """What `repair` did: the accounts that lost access, or why the file was left alone."""
    removed: tuple = ()
    skipped: str = ""


def private_sddl(me: str) -> str:
    """The protected list: `me` owns the file; `me`, SYSTEM and Administrators have full
    control; nothing is inherited."""
    return f"O:{me}D:P(A;;FA;;;{me})(A;;FA;;;SY)(A;;FA;;;BA)"


def others_with_access(facts: Facts) -> tuple:
    """The accounts, other than this user, SYSTEM and Administrators, the list lets in."""
    if facts.aces is None:
        return ("Everyone (the file has no access list)",)
    trusted = {facts.me.upper(), SYSTEM, ADMINISTRATORS, OWNER_RIGHTS}
    found = []
    for sid, mask, kind, flags in facts.aces:
        if kind == ACCESS_DENIED or flags & INHERIT_ONLY:
            continue
        name = sid.upper() if kind == ACCESS_ALLOWED else f"an entry of type {kind}"
        if (kind != ACCESS_ALLOWED or (mask and name not in trusted)) and name not in found:
            found.append(name)
    return tuple(found)


def why_not_repaired(facts: Facts) -> str:
    """Why a file with these facts is not this module's to change, '' when it is."""
    if not facts.regular:
        return "not a regular file"
    if facts.links < 1:
        return "it has no name"
    if not facts.owner or not facts.me or facts.owner.upper() != facts.me.upper():
        return "not owned by this user"
    return ""


def why_names_not_ours(links: int, names: Optional[Sequence[tuple]], roots: Sequence) -> str:
    """Why a file with `links` names is not this module's to change, '' when it is. `names` is
    one (path, the identity of each folder above it) per name found: all `links` of them, each
    with one of `roots`, folder identities, above it."""
    if names is None or len(names) != links or len({path for path, _ in names}) != links:
        return "not all of its names could be listed"
    if not roots:
        return NO_ROOT
    if not all(set(above) & set(roots) for _, above in names):
        return "it has a name outside the app's data folder"
    return ""


def _app_roots() -> list:
    return [(os.environ.get(APP_DATA_ENV) or "").strip()]


def sign_in_folders(path: Any, roots: Sequence) -> list:
    """The folders another name of the sign-in file `path` can be in: its own, then each one
    the app keeps sign-in files in under `roots`, found by listing, so one per local agent."""
    found = [os.path.dirname(os.fspath(path))]
    for root in filter(None, roots):
        for pattern in SIGN_IN_FOLDERS:
            found += sorted(glob.glob(os.path.join(glob.escape(os.fspath(root)), *pattern.split("/"))))
    return list(dict.fromkeys(found))


def parse_links(raw: bytes) -> list:
    """(parent folder's 64-bit id as 8 bytes, name) per entry of a FILE_LINKS_INFORMATION."""
    count, at, found = struct.unpack_from("<I", raw, 4)[0], 8, []
    for _ in range(count):
        step, parent, length = struct.unpack_from("<I4x8sI", raw, at)
        name = raw[at + 20:at + 20 + 2 * length]
        if len(name) != 2 * length or not length:
            raise ValueError("a name runs past the answer")
        found.append((parent, name.decode("utf-16-le")))
        if not step:
            break
        at += step
    if len(found) != count:
        raise ValueError("fewer names than counted")
    return found


def _why_names_block(layer: Any, handle: int, facts: Facts, roots: Optional[Sequence], path: str = "") -> str:
    names, folders, unlisted = None, [], False
    roots = _app_roots() if roots is None else roots
    with contextlib.suppress(Exception):
        try:
            found = list(layer.names(handle, facts.links))
        except NamesUnlisted:
            unlisted = True
            found = list(layer.names_in(handle, sign_in_folders(path, roots)))
        # A name added or removed while listing shows as changed facts on the same handle.
        if layer.facts(handle) == facts:
            names = found
    if names is not None or unlisted:
        for root in filter(None, roots):
            with contextlib.suppress(Exception):
                folders.append(layer.folder(os.fspath(root)))
    why = why_names_not_ours(facts.links, names, folders)
    if why and unlisted:
        return UNLISTED if folders else NO_ROOT
    return why


def _is_windows() -> bool:
    return os.name == "nt"


def _problems_path() -> str:
    named = os.environ.get(PROBLEMS_ENV)
    if named:
        return named
    try:
        from workspace_default import resolve_workspace  # absent from the package: stderr only
    except ImportError:
        return ""
    with contextlib.suppress(Exception):
        return os.path.join(str(resolve_workspace()), "state", PROBLEMS_NAME)
    return ""


def report(path: Any, what: str, error: Optional[BaseException] = None) -> None:
    """Say on stderr, and in the record health-check reads, that `path` is not private. The
    line names the file and the failure, never anything the file holds; a repeat of a file's
    last line replaces it. Never raises."""
    why = f"{what} ({type(error).__name__})" if error is not None else what
    with contextlib.suppress(Exception):
        print(f"private_file: {path}: {why}", file=sys.stderr)
    with contextlib.suppress(Exception):
        record = _problems_path()
        if not record:
            return
        kept = []
        with contextlib.suppress(OSError):
            with open(record, encoding="utf-8") as fh:
                kept = fh.read().splitlines()
        new = {"at": int(time.time()), "path": str(path), "problem": why}
        for i in range(len(kept) - 1, -1, -1):
            with contextlib.suppress(ValueError, AttributeError):
                if json.loads(kept[i]).get("path") == new["path"]:
                    if json.loads(kept[i]).get("problem") == why:
                        del kept[i]
                    break
        kept = kept[-(PROBLEMS_KEPT - 1):] + [json.dumps(new)]
        os.makedirs(os.path.dirname(record), exist_ok=True)
        with open(record, "w", encoding="utf-8") as fh:
            fh.write("\n".join(kept) + "\n")


def recent_problems(record: Any, *, since: float) -> list:
    """The records `report` wrote at or after `since`, oldest first; [] when there are none."""
    found = []
    with contextlib.suppress(OSError, ValueError):
        with open(record, encoding="utf-8") as fh:
            for line in fh.read().splitlines():
                with contextlib.suppress(ValueError):
                    row = json.loads(line)
                    if isinstance(row, dict) and float(row.get("at") or 0) >= since:
                        found.append(row)
    return found


def open_temp(path: Any, mode: int = 0o600, *, suffix: str = "", win: Any = None) -> "tuple[int, str]":
    """(fd, name) of a new temp file beside `path`, for a writer that does its own replace: on
    Windows, for a `mode` that lets nobody else in, one born with the protected list, or
    NotPrivate with nothing created; otherwise mkstemp's."""
    path = os.fspath(path)
    folder, prefix = os.path.dirname(path) or ".", f".{os.path.basename(path)}."
    if not mode & 0o077 and _is_windows():
        try:
            layer = win or _windows()
            for _ in range(CREATE_TRIES):
                name = os.path.join(folder, f"{prefix}{secrets.token_hex(8)}{suffix}")
                with contextlib.suppress(FileExistsError):
                    return layer.create_private(name), name
            raise FileExistsError("no free temp name")
        except Exception as e:  # noqa: BLE001 - any failure to set the list: nothing is written
            report(path, "not written: a private file could not be created", e)
            raise NotPrivate(f"{path}: a private file could not be created ({type(e).__name__})") from e
    return tempfile.mkstemp(dir=folder, prefix=prefix, suffix=suffix)


def replace_text(path: Any, text: str, mode: int = 0o600, *, fsync: bool = False,
                 suffix: str = "", win: Any = None) -> None:
    """`text` at `path` through a temp file and os.replace, so no reader sees a torn file. The
    temp file carries `mode` before a byte is written; a `mode` that lets nobody else in is,
    on Windows, the protected list, and NotPrivate leaves `path` as it was when that fails."""
    path = os.fspath(path)
    fd, tmp = open_temp(path, mode, suffix=suffix, win=win)
    try:
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, mode)
            else:
                os.chmod(tmp, mode)
            fh = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            os.close(fd)
            raise
        with fh:
            fh.write(text)
            if fsync:
                fh.flush()
                os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def why_not_private(fd: int, *, win: Any = None) -> str:
    """Why the open file `fd` is not this user's alone on Windows, '' when it is: asked of the
    open file, so the answer is about the bytes then read. Off Windows it is '' and the caller's own mode check stands."""
    if not _is_windows():
        return ""
    try:
        layer = win or _windows()
        facts = layer.facts(layer.handle_of(fd))
        others = others_with_access(facts)
    except Exception as e:  # noqa: BLE001 - facts that cannot be read are no proof
        return f"{FACTS_UNREADABLE} ({type(e).__name__})"
    return why_not_repaired(facts) or (f"open to {', '.join(others)}" if others else "")


def repair(path: Any, *, win: Any = None, log: Optional[Callable[[str], None]] = None,
           roots: Optional[Sequence] = None) -> Repair:
    """Give an existing file the protected list, when it is a regular file this user owns and
    another account has access. It is changed only when every name it has is found and lies
    under one of `roots`: by default the app's data folder alone, named by APP_DATA_ENV when
    the call is made, and with none never. The list belongs to the file, so one change covers
    every name. Says which accounts lost access. Does nothing off Windows, to a folder or a link, or to a file that is already
    private; a file left alone while another account has access is reported, with the rule."""
    if not _is_windows():
        return Repair()
    path = os.fspath(path)
    try:
        layer = win or _windows()
        opened = layer.open_existing(path)
        if opened is None:
            return Repair(skipped="absent")
        with opened as handle:
            facts = layer.facts(handle)
            skipped = why_not_repaired(facts)
            removed = others_with_access(facts) if facts.regular else ()
            if not skipped and removed:
                skipped = _why_names_block(layer, handle, facts, roots, path)
            if skipped:
                if removed:
                    report(path, f"open to another account and left alone: {skipped}")
                return Repair(skipped=skipped)
            if not removed:
                return Repair()
            layer.set_private(handle, facts.me)
    except Exception as e:  # noqa: BLE001 - a repair never stops a start
        report(path, "its access list could not be made private", e)
        return Repair(skipped=f"failed ({type(e).__name__})")
    line = f"private_file: {path}: access removed for {', '.join(removed)}"
    with contextlib.suppress(Exception):
        (log or (lambda s: print(s, file=sys.stderr)))(line)
    return Repair(removed=removed)


# --- Windows' own calls: nothing below runs on another platform ------------------------------------

_WRITE, _READ_CONTROL, _WRITE_DAC = 0x40000000, 0x00020000, 0x00040000
_SHARE_ALL, _OPEN_EXISTING, _CREATE_NEW = 0x7, 3, 1
_OPEN_REPARSE_POINT, _NORMAL = 0x00200000, 0x80
_REPARSE_POINT, _DIRECTORY, _DISK = 0x400, 0x10, 1
_FILE_OBJECT, _OWNER, _DACL, _PROTECTED_DACL = 1, 0x1, 0x4, 0x80000000
_NOT_FOUND = (2, 3)
_READ_ATTRIBUTES, _BACKUP_SEMANTICS, _GUID_PATH, _ID_INFO = 0x80, 0x02000000, 0x1, 18
_NO_MORE_NAMES, _MORE_DATA, _LONGEST_PATH, _VOLUME = 38, 234, 32768, "\\\\?\\Volume{"
_NOT_SUPPORTED, _HARD_LINKS, _BUFFER_OVERFLOW = 50, 46, 0x80000005


class _Handle:
    def __init__(self, close: Callable[[int], Any], value: int):
        self._close, self.value = close, value

    def __enter__(self) -> int:
        return self.value

    def __exit__(self, *exc) -> None:
        self._close(self.value)


class _Windows:  # pragma: no cover - Windows only; the Windows runtime workflow runs it
    """The Win32 calls, behind the seven methods the rest of the module uses."""

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes
        self.c, self.w = ctypes, wintypes
        k32 = self.k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        adv = self.adv = ctypes.WinDLL("advapi32", use_last_error=True)
        out, handle, dword = ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD
        for dll, name, restype, argtypes in (
            (k32, "CreateFileW", handle, [wintypes.LPCWSTR, dword, dword, ctypes.c_void_p, dword,
                                          dword, handle]),
            (k32, "CloseHandle", wintypes.BOOL, [handle]),
            (k32, "GetFileInformationByHandle", wintypes.BOOL, [handle, ctypes.c_void_p]),
            (k32, "GetFileType", dword, [handle]),
            (k32, "GetFileInformationByHandleEx", wintypes.BOOL, [handle, ctypes.c_int,
                                                                  ctypes.c_void_p, dword]),
            (k32, "GetFinalPathNameByHandleW", dword, [handle, wintypes.LPWSTR, dword, dword]),
            (k32, "FindFirstFileNameW", handle, [wintypes.LPCWSTR, dword, ctypes.POINTER(dword),
                                                 wintypes.LPWSTR]),
            (k32, "FindNextFileNameW", wintypes.BOOL, [handle, ctypes.POINTER(dword), wintypes.LPWSTR]),
            (k32, "FindClose", wintypes.BOOL, [handle]),
            (k32, "GetCurrentProcess", handle, []),
            (k32, "LocalFree", ctypes.c_void_p, [ctypes.c_void_p]),
            (adv, "GetSecurityInfo", dword, [handle, ctypes.c_int, dword, out, out, out, out, out]),
            (adv, "SetSecurityInfo", dword, [handle, ctypes.c_int, dword, ctypes.c_void_p,
                                             ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]),
            (adv, "GetSecurityDescriptorDacl", wintypes.BOOL, [
                ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL), out, ctypes.POINTER(wintypes.BOOL)]),
            (adv, "GetAclInformation", wintypes.BOOL, [ctypes.c_void_p, ctypes.c_void_p, dword,
                                                       ctypes.c_int]),
            (adv, "GetAce", wintypes.BOOL, [ctypes.c_void_p, dword, out]),
            (adv, "ConvertSidToStringSidW", wintypes.BOOL, [ctypes.c_void_p, out]),
            (adv, "OpenProcessToken", wintypes.BOOL, [handle, dword, ctypes.POINTER(handle)]),
            (adv, "GetTokenInformation", wintypes.BOOL, [handle, ctypes.c_int, ctypes.c_void_p,
                                                         dword, ctypes.POINTER(dword)]),
            (adv, "ConvertStringSecurityDescriptorToSecurityDescriptorW", wintypes.BOOL,
             [wintypes.LPCWSTR, dword, out, ctypes.c_void_p]),
        ):
            fn = getattr(dll, name)
            fn.restype, fn.argtypes = restype, argtypes
        self._invalid = handle(-1).value

    def _failed(self, what: str) -> OSError:
        return OSError(f"{what} (Windows error {self.c.get_last_error()})")

    def _sid(self, sid: Optional[int]) -> str:
        text = self.c.c_void_p()
        if not sid or not self.adv.ConvertSidToStringSidW(sid, self.c.byref(text)) or not text.value:
            raise self._failed("an account could not be named")
        try:
            return self.c.wstring_at(text.value)
        finally:
            self.k32.LocalFree(text)

    def me(self) -> str:
        """The account this process runs as, as a SID string."""
        c, token, size = self.c, self.w.HANDLE(), self.w.DWORD(0)
        if not self.adv.OpenProcessToken(self.k32.GetCurrentProcess(), 0x0008, c.byref(token)):
            raise self._failed("this process's token could not be opened")
        try:
            self.adv.GetTokenInformation(token, 1, None, 0, c.byref(size))
            held = c.create_string_buffer(size.value or 1)
            if not self.adv.GetTokenInformation(token, 1, held, size, c.byref(size)):
                raise self._failed("this process's token names no user")
            # TOKEN_USER starts with the pointer to the user's SID.
            return self._sid(c.cast(held, c.POINTER(c.c_void_p))[0])
        finally:
            self.k32.CloseHandle(token)

    def _descriptor(self, me: str) -> Any:
        held = self.c.c_void_p()
        if not self.adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                private_sddl(me), 1, self.c.byref(held), None) or not held.value:
            raise self._failed("the private access list could not be built")
        return held

    def create_private(self, name: str) -> int:
        """A file descriptor on a new file `name`, created with the protected list."""
        c = self.c

        class Attributes(c.Structure):
            _fields_ = [("length", self.w.DWORD), ("descriptor", c.c_void_p), ("inherit", self.w.BOOL)]

        descriptor = self._descriptor(self.me())
        try:
            attributes = Attributes(c.sizeof(Attributes), descriptor, False)
            handle = self.k32.CreateFileW(name, _WRITE, 0, c.byref(attributes), _CREATE_NEW, _NORMAL, None)
            if handle in (None, self._invalid):
                if c.get_last_error() == 80:
                    raise FileExistsError(name)
                raise self._failed("the file could not be created")
        finally:
            self.k32.LocalFree(descriptor)
        return self._as_descriptor(handle, name)

    def _as_descriptor(self, handle: int, name: str) -> int:
        """A file descriptor on `handle`, the new file `name`. When none can be made the handle
        is closed and that file, still empty, is removed."""
        import msvcrt
        try:
            return msvcrt.open_osfhandle(handle, os.O_WRONLY)
        except BaseException:
            self.k32.CloseHandle(handle)
            with contextlib.suppress(OSError):
                os.unlink(name)
            raise

    def open_existing(self, path: str) -> Optional[_Handle]:
        """A handle on `path` itself, never on what a link points at; None when it is absent."""
        handle = self.k32.CreateFileW(path, _READ_CONTROL | _WRITE_DAC, _SHARE_ALL, None,
                                      _OPEN_EXISTING, _OPEN_REPARSE_POINT, None)
        if handle in (None, self._invalid):
            if self.c.get_last_error() in _NOT_FOUND:
                return None
            raise self._failed("the file could not be opened")
        return _Handle(self.k32.CloseHandle, handle)

    def handle_of(self, fd: int) -> int:
        """The Windows handle behind a file descriptor Python opened."""
        import msvcrt
        return msvcrt.get_osfhandle(fd)

    def facts(self, handle: int) -> Facts:
        c, adv = self.c, self.adv
        # BY_HANDLE_FILE_INFORMATION is 13 DWORDs: the attributes first, the link count eleventh.
        info = (self.w.DWORD * 13)()
        if not self.k32.GetFileInformationByHandle(handle, info):
            raise self._failed("the file's attributes could not be read")
        regular = self.k32.GetFileType(handle) == _DISK and not info[0] & (_REPARSE_POINT | _DIRECTORY)
        owner, dacl, descriptor = c.c_void_p(), c.c_void_p(), c.c_void_p()
        if adv.GetSecurityInfo(handle, _FILE_OBJECT, _OWNER | _DACL, c.byref(owner), None,
                               c.byref(dacl), None, c.byref(descriptor)) != 0:
            raise self._failed("the file's owner and access list could not be read")
        try:
            aces = None
            if dacl.value:
                aces = []
                size = (self.w.DWORD * 3)()
                if not adv.GetAclInformation(dacl, size, c.sizeof(size), 2):
                    raise self._failed("the file's access list could not be read")
                for index in range(size[0]):
                    ace = c.c_void_p()
                    if not adv.GetAce(dacl, index, c.byref(ace)) or not ace.value:
                        raise self._failed("an entry of the access list could not be read")
                    # ACE_HEADER is type, flags, size; allow and deny entries then hold a mask and the SID.
                    kind, flags = c.string_at(ace.value, 2)
                    mask = c.c_uint32.from_address(ace.value + 4).value
                    sid = self._sid(ace.value + 8) if kind in (ACCESS_ALLOWED, ACCESS_DENIED) else ""
                    aces.append((sid, mask, kind, flags))
            return Facts(regular, info[10], self._sid(owner.value), self.me(), aces)
        finally:
            self.k32.LocalFree(descriptor)

    def _open(self, path: str, flags: int) -> _Handle:
        handle = self.k32.CreateFileW(path, _READ_ATTRIBUTES, _SHARE_ALL, None, _OPEN_EXISTING, flags, None)
        if handle in (None, self._invalid):
            raise self._failed("a name could not be opened")
        return _Handle(self.k32.CloseHandle, handle)

    def _final(self, handle: int) -> str:
        """The open object's path with links and short names resolved, on its volume's GUID."""
        held = self.c.create_unicode_buffer(_LONGEST_PATH)
        size = self.k32.GetFinalPathNameByHandleW(handle, held, _LONGEST_PATH, _GUID_PATH)
        if not 0 < size < _LONGEST_PATH or not held.value.startswith(_VOLUME) or "}\\" not in held.value:
            raise self._failed("a path could not be resolved")
        return held.value

    def _identity(self, handle: int) -> bytes:
        # FILE_ID_INFO: the volume's 64-bit serial, then the file's 128-bit id.
        held = self.c.create_string_buffer(24)
        if not self.k32.GetFileInformationByHandleEx(handle, _ID_INFO, held, 24):
            raise self._failed("the file's identity could not be read")
        return held.raw

    def _folder(self, handle: int) -> bytes:
        info = (self.w.DWORD * 13)()
        if not self.k32.GetFileInformationByHandle(handle, info) or info[0] & (_DIRECTORY | _REPARSE_POINT) != _DIRECTORY:
            raise self._failed("not a folder")
        return self._identity(handle)

    def folder(self, path: str) -> bytes:
        """The identity of the folder `path`, through any link; never a whole volume."""
        if not os.path.isabs(path):
            raise OSError("not an absolute path")
        with self._open(path, _BACKUP_SEMANTICS) as handle:
            if not self._final(handle).partition("}\\")[2].strip("\\"):
                raise OSError("a whole volume is not a folder to trust")
            return self._folder(handle)

    def _above(self, final: str) -> tuple:
        """The identity of each folder above the final path `final`, below its volume's top."""
        volume, _, rest = final.partition("}\\")
        folders, found = rest.split("\\")[:-1], []
        for depth in range(len(folders), 0, -1):
            path = volume + "}\\" + "\\".join(folders[:depth])
            with self._open(path, _BACKUP_SEMANTICS | _OPEN_REPARSE_POINT) as handle:
                found.append(self._folder(handle))
        return tuple(found)

    def names(self, handle: int, links: int) -> list:
        """(final path, the identity of each folder above it) for every name of the open file.
        More than one: Windows lists them, and each is opened and proved to be this same file."""
        c, k32 = self.c, self.k32
        own, mine = self._final(handle), self._identity(handle)
        if links == 1:
            return [(own, self._above(own))]
        volume = own[:own.index("}") + 1]
        held, size = c.create_unicode_buffer(_LONGEST_PATH), self.w.DWORD(_LONGEST_PATH)
        search = k32.FindFirstFileNameW(own, 0, c.byref(size), held)
        if search in (None, self._invalid) and c.get_last_error() == _MORE_DATA:
            held = c.create_unicode_buffer(size.value)
            search = k32.FindFirstFileNameW(own, 0, c.byref(size), held)
        if search in (None, self._invalid):
            if c.get_last_error() == _NOT_SUPPORTED:
                raise NamesUnlisted("the file's names are not listed here (Windows error 50)")
            raise self._failed("the file's names could not be listed")
        try:
            listed = [held.value]
            while True:
                size.value = len(held)
                more = k32.FindNextFileNameW(search, c.byref(size), held)
                if not more and c.get_last_error() == _MORE_DATA:
                    held = c.create_unicode_buffer(size.value)
                    more = k32.FindNextFileNameW(search, c.byref(size), held)
                if not more:
                    # Only the end of the list is a full list; any other stop is a failure.
                    if c.get_last_error() != _NO_MORE_NAMES:
                        raise self._failed("the file's names could not be listed")
                    break
                listed.append(held.value)
        finally:
            k32.FindClose(search)
        found = []
        for name in listed:
            above, _, last = name.rpartition("\\")
            if not name.startswith("\\") or not last:
                raise OSError("a listed name is not a path on the volume")
            with self._open(f"{volume}{above}\\", _BACKUP_SEMANTICS) as parent:
                final = self._final(parent).rstrip("\\") + "\\" + last
            with self._open(final, _OPEN_REPARSE_POINT) as named:
                if self._identity(named) != mine:
                    raise OSError("a listed name is another file")
            found.append((final, self._above(final)))
        return found

    def _links(self, handle: int) -> list:
        """parse_links of the open file's own answer (FileHardLinkInformation)."""
        c = self.c
        ask = c.WinDLL("ntdll").NtQueryInformationFile
        ask.restype, ask.argtypes = c.c_long, [self.w.HANDLE, c.c_void_p, c.c_void_p, self.w.ULONG, c.c_int]
        size = 4096
        for _ in range(2):
            held, block = c.create_string_buffer(size), (c.c_void_p * 2)()
            status = ask(handle, block, held, size, _HARD_LINKS) & 0xFFFFFFFF
            needed = struct.unpack_from("<I", held.raw)[0]
            if status != _BUFFER_OVERFLOW or needed <= size:
                break
            size = needed
        if status:
            raise OSError(f"the file's names could not be asked (status {status:#x})")
        return parse_links(held.raw)

    def names_in(self, handle: int, folders: Sequence) -> list:
        """names(), where Windows will not list them. Each name's folder id comes from the open
        file and must be one of `folders`, opened by path without following a link; the name is
        then opened there and proved to be this same file."""
        mine, known = self._identity(handle), {}
        for folder in folders:
            with contextlib.suppress(OSError):
                with self._open(folder, _BACKUP_SEMANTICS | _OPEN_REPARSE_POINT) as held:
                    known.setdefault(self._folder(held), self._final(held))
        found = []
        for parent, last in self._links(handle):
            # FILE_ID_INFO is the volume serial then a 128-bit id; a 64-bit id is its low half.
            inside = known.get(mine[:8] + parent + bytes(8))
            if inside is None:
                raise OSError("a name's folder is not one of the known folders")
            final = inside.rstrip("\\") + "\\" + last
            with self._open(final, _OPEN_REPARSE_POINT) as named:
                if self._identity(named) != mine:
                    raise OSError("a listed name is another file")
            found.append((final, self._above(final)))
        return found

    def set_private(self, handle: int, me: str) -> None:
        """Replace the open file's access list with the protected one."""
        c = self.c
        descriptor = self._descriptor(me)
        try:
            present, defaulted, dacl = self.w.BOOL(), self.w.BOOL(), c.c_void_p()
            if not self.adv.GetSecurityDescriptorDacl(descriptor, c.byref(present), c.byref(dacl),
                                                      c.byref(defaulted)) or not present or not dacl.value:
                raise self._failed("the private access list could not be read back")
            if self.adv.SetSecurityInfo(handle, _FILE_OBJECT, _DACL | _PROTECTED_DACL, None, None,
                                        dacl, None) != 0:
                raise self._failed("the access list could not be set")
        finally:
            self.k32.LocalFree(descriptor)


_LAYER: Optional[_Windows] = None


def _windows() -> _Windows:  # pragma: no cover - Windows only
    global _LAYER
    if _LAYER is None:
        _LAYER = _Windows()
    return _LAYER
