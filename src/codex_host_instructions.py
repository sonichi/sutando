"""Give a Codex core the instructions its desktop host ships beside the checkout.

The AG2 Space desktop puts the checkout at `<app-support>/engine/<checkout>` and its own
instructions (first contact, the Getting started page) in `<app-support>/engine/AGENTS.md`.
Claude Code reads every CLAUDE.md above its working directory, so a Claude core sees the
host's copy. Codex reads AGENTS.md only from its project root down, so a Codex core never
sees the host file. Codex does read `$CODEX_HOME/AGENTS.md` for every session, so this
links the host file there.

It only ever writes into the app-private Codex home the launcher made: every existing
component of CODEX_HOME must be a real directory (no symlink anywhere, no `..`), each is
opened without following links, and the walk stops before entering or creating anything
that is, or would become, the owner's `~/.codex`, judged both by its lexical path and by
directory identity. Nothing already at
`$CODEX_HOME/AGENTS.md` is removed or replaced, except, on Windows, the unchanged hard link to
an older host file that this module made itself.
"""
import argparse
import codecs
import errno
import hashlib
import os
import secrets
import stat
import sys
import unicodedata
from pathlib import Path


def host_instructions(repo):
    """The host's AGENTS.md beside a desktop-hosted checkout, or None."""
    parent = Path(repo).resolve().parent
    if parent.name != "engine":
        return None
    path = parent / "AGENTS.md"
    return path if path.is_file() else None


_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)


def _parts(codex_home):
    """The components of an absolute, `..`-free CODEX_HOME; ValueError otherwise."""
    raw = os.path.expanduser(os.fspath(codex_home))
    if sys.platform == "win32":
        raw = _win_spelling(raw)
    if not os.path.isabs(raw):
        raise ValueError(f"{raw}: not an absolute path")
    parts = [p for p in raw.split(os.sep) if p not in ("", ".")]
    if ".." in parts:
        raise ValueError(f"{raw}: contains '..'")
    return parts


_OWNER_LINK_HOPS = 32


def _key(part):
    """A path component as a case- and normalization-insensitive filesystem (APFS) compares it."""
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", part).casefold())


def _owner_spellings(home):
    """Every path `~/.codex` names, created or not: `$HOME/.codex`, `realpath($HOME)/.codex`,
    and each target its symlink chain names, read textually; ValueError past 32 links, as
    Darwin's MAXSYMLINKS."""
    if sys.platform == "win32":
        return _win_owner_spellings(home)
    found = []
    for base in (os.fspath(home), os.path.realpath(home)):
        path = os.path.normpath(os.path.join(base, ".codex"))
        for _ in range(_OWNER_LINK_HOPS + 1):
            found += [path, os.path.realpath(path)]
            if not os.path.islink(path):
                break
            path = os.path.normpath(os.path.join(os.path.dirname(path), os.readlink(path)))
        else:
            raise ValueError("~/.codex: too many symlinks to follow")
    return found


def _lexically_owner(parts, home):
    """True when `parts`, compared by `_key`, are any spelling of `~/.codex`, below it or above it,
    or the spellings cannot be read. The walk follows no link, so the path it opens is this one."""
    folded = [_key(p) for p in parts]
    try:
        spellings = _owner_spellings(home)
    except (ValueError, OSError):
        return True
    for spelled in spellings:
        owner = [_key(p) for p in spelled.split(os.sep) if p not in ("", ".")]
        # Above too: any entry later made below `parts` could become the owner's home.
        if folded[:len(owner)] == owner or owner[:len(folded)] == folded:
            return True
    return False


def _owner_anchor(home):
    """The identity of `~/.codex`, or of its nearest existing ancestor plus the missing parts.

    Raises OSError when an identity cannot be read; callers treat that as the owner's home.
    """
    path, missing = Path(home) / ".codex", []
    while True:
        try:
            st = os.stat(path)
            return (st.st_dev, st.st_ino), missing
        except FileNotFoundError:
            if path == path.parent:
                raise
            missing.insert(0, path.name)
            path = path.parent


def _at_owner(fd, anchor, missing, rest):
    """True when the directory open at `fd`, with `rest` still below it, is or would be ~/.codex."""
    try:
        st = os.fstat(fd)
    except OSError:
        return True
    if (st.st_dev, st.st_ino) != anchor:
        return False
    return [_key(p) for p in rest[:len(missing)]] == [_key(p) for p in missing]


def _owner_moved(home, anchor, missing):
    """True when ~/.codex's identity is no longer the one checked against, or cannot be read."""
    try:
        return _owner_anchor(home) != (anchor, missing)
    except OSError:
        return True


def _walk(parts, home, anchor, missing, create):
    """Descend from `/` one real directory at a time; returns (status, fd or None).

    status is "open", "owner-home", "invalid-home" (a symlink or non-directory component)
    or, without `create`, "absent" at the first missing component.
    """
    if sys.platform == "win32":
        return _win_walk(parts, home, anchor, missing, create)
    fd = os.open(os.sep, _DIR_FLAGS)
    try:
        for i in range(len(parts) + 1):
            if _at_owner(fd, anchor, missing, parts[i:]):
                return "owner-home", None
            if i == len(parts):
                opened, fd = fd, None
                return "open", opened
            try:
                child = os.open(parts[i], _DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    return "absent", None
                if _owner_moved(home, anchor, missing):
                    return "owner-home", None
                try:
                    os.mkdir(parts[i], dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(parts[i], _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            return "invalid-home", None
        raise
    finally:
        if fd is not None:
            os.close(fd)


# Windows has no dir_fd, O_NOFOLLOW or O_DIRECTORY. The `win` functions below give the same walk
# there: each directory is opened by handle, never through a link, and is pinned while open.
WIN_NOFOLLOW = 1 << 28
WIN_DIRECTORY = 1 << 29
_WIN_DIR_FLAGS = WIN_NOFOLLOW | WIN_DIRECTORY
_WIN_PRIVILEGE_NOT_HELD = 1314
_WIN_KERNEL32 = None


def _win_kernel32():
    """kernel32 with the calls used here declared; loaded on first use, on Windows only."""
    global _WIN_KERNEL32
    if _WIN_KERNEL32 is None:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                    wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID,
                                                     wintypes.DWORD]
        k32.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD,
                                                  wintypes.DWORD]
        k32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
        _WIN_KERNEL32 = k32
    return _WIN_KERNEL32


def win_path(fd):
    """Windows: the path of the directory open at `fd`, read from its handle.

    It names no link and Win32 does not rewrite it, so a name joined to it is looked up in that
    very directory: the stand-in for a name relative to `dir_fd`.
    """
    import ctypes
    import msvcrt
    buf = ctypes.create_unicode_buffer(32768)
    size = _win_kernel32().GetFinalPathNameByHandleW(msvcrt.get_osfhandle(fd), buf, len(buf), 0)
    if not size or size >= len(buf):
        raise ctypes.WinError(ctypes.get_last_error())
    return buf.value


def win_open(name, flags, mode=0o666, *, dir_fd=None):
    """Windows stand-in for `os.open(name, flags, mode, dir_fd=dir_fd)`; returns a descriptor.

    WIN_NOFOLLOW opens the name itself and refuses any reparse point (a symlink, a junction or
    another kind) with ELOOP, where O_NOFOLLOW refuses a symlink. WIN_DIRECTORY refuses a
    non-directory with ENOTDIR. A directory is opened without delete sharing: while its
    descriptor is open, NTFS refuses to rename or remove it or any directory above it, so
    win_path keeps naming it. That pin stands in for a descriptor-relative open, which Windows
    lacks; a filesystem that does not pin would not give the same guarantee.
    """
    path = os.fspath(name) if dir_fd is None else os.path.join(win_path(dir_fd), name)
    nofollow, directory = flags & WIN_NOFOLLOW, flags & WIN_DIRECTORY
    flags &= ~_WIN_DIR_FLAGS
    if not (nofollow or directory):
        return os.open(path, flags | os.O_BINARY | os.O_NOINHERIT, mode)
    import ctypes
    import msvcrt
    from ctypes import wintypes
    k32 = _win_kernel32()
    if directory:
        access = 0x0001 | 0x0080 | 0x00100000  # FILE_LIST_DIRECTORY, FILE_READ_ATTRIBUTES, SYNCHRONIZE
    elif flags & os.O_RDWR:
        access = 0x80000000 | 0x40000000  # GENERIC_READ, GENERIC_WRITE
    else:
        access = 0x40000000 if flags & os.O_WRONLY else 0x80000000
    if flags & os.O_CREAT:
        disposition = 1 if flags & os.O_EXCL else 4  # CREATE_NEW, OPEN_ALWAYS
    else:
        disposition = 3  # OPEN_EXISTING
    # FILE_FLAG_OPEN_REPARSE_POINT; FILE_FLAG_BACKUP_SEMANTICS, which opening a directory needs.
    attributes = (0x00200000 if nofollow else 0) | (0x02000000 if directory else 0)
    # Share read and write, never delete: that is what pins an open directory.
    handle = k32.CreateFileW(path, access, 0x1 | 0x2, None, disposition, attributes, None)
    if handle in (None, wintypes.HANDLE(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        info = (wintypes.DWORD * 2)()  # FILE_ATTRIBUTE_TAG_INFO: attributes, reparse tag
        if not k32.GetFileInformationByHandleEx(handle, 9, info, ctypes.sizeof(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        if nofollow and info[0] & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise OSError(errno.ELOOP, "is a symlink, junction or other reparse point", path)
        if directory and not info[0] & stat.FILE_ATTRIBUTE_DIRECTORY:
            raise OSError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), path)
        readonly = 0 if flags & (os.O_WRONLY | os.O_RDWR) else os.O_RDONLY
        return msvcrt.open_osfhandle(handle, readonly | os.O_BINARY | os.O_NOINHERIT)
    except BaseException:
        k32.CloseHandle(handle)
        raise


def _win_plain_component(part):
    """Windows: True when Win32 opens `part` as spelled. It drops a trailing dot or space and
    reads `:` as a stream, so `.codex.` would reach `.codex` past the lexical guard."""
    return not (part.endswith((".", " ")) or os.sep in part
                or any(c in '<>:"|?*' or ord(c) < 32 for c in part))


def _win_spelling(raw):
    """Windows: `raw` with one separator; ValueError unless it is a drive-letter path Win32
    opens as spelled. UNC and device paths are refused: they spell a directory in other ways."""
    raw = raw.replace("/", os.sep)
    drive, rest = os.path.splitdrive(raw)
    if len(drive) != 2 or drive[1] != ":" or not rest.startswith(os.sep):
        raise ValueError(f"{raw}: not an absolute drive-letter path")
    for part in rest.split(os.sep):
        if part not in ("", ".", "..") and not _win_plain_component(part):
            raise ValueError(f"{raw}: {part!r} is not a name Windows opens as spelled")
    return raw


def _win_is_link(path):
    """Windows: True for a symlink or a junction; os.path.islink misses the junction."""
    try:
        tag = os.lstat(path).st_reparse_tag
    except OSError:
        return False
    return tag in (stat.IO_REPARSE_TAG_SYMLINK, stat.IO_REPARSE_TAG_MOUNT_POINT)


def _win_link_text(path):
    """Windows: os.readlink without the device prefix it puts on an absolute target."""
    return _win_undevice(os.readlink(path))


def _win_undevice(target):
    """Windows: `target` without its `\\\\?\\` prefix."""
    device, unc = "\\\\?\\", "\\\\?\\UNC\\"
    if target.startswith(unc):
        return "\\\\" + target[len(unc):]
    return target[len(device):] if target.startswith(device) else target


def _win_owner_spellings(home):
    """_owner_spellings for Windows, where `~/.codex` may also be a junction."""
    found = []
    for base in (os.fspath(home), os.path.realpath(home)):
        path = os.path.normpath(os.path.join(base, ".codex"))
        for _ in range(_OWNER_LINK_HOPS + 1):
            found += [path, os.path.realpath(path)]
            if not _win_is_link(path):
                break
            path = os.path.normpath(os.path.join(os.path.dirname(path), _win_link_text(path)))
        else:
            raise ValueError("~/.codex: too many symlinks to follow")
    return found


def _win_names_owner(fd, rest, home):
    """Windows: _lexically_owner for `rest` below the directory open at `fd`, by its full path: a
    short name (`LONGNA~1`) in the given one hides a folder of the owner's."""
    return _lexically_owner([p for p in _win_undevice(win_path(fd)).split(os.sep) if p] + rest, home)


def _win_walk(parts, home, anchor, missing, create):
    """_walk for Windows: the same descent, from the drive root `parts[0]`, through win_open."""
    fd = win_open(parts[0] + os.sep, _WIN_DIR_FLAGS)
    try:
        # A `subst` drive is a folder of another one: judge that path. A network drive is refused like a
        # UNC path, since a share can lead back into a folder of this PC.
        top = _win_undevice(win_path(fd))
        if top.startswith(os.sep * 2):
            return "invalid-home", None
        if _lexically_owner([p for p in top.split(os.sep) if p] + parts[1:], home):
            return "owner-home", None
        for i in range(1, len(parts) + 1):
            if _at_owner(fd, anchor, missing, parts[i:]):
                return "owner-home", None
            if i == len(parts):
                if _win_names_owner(fd, [], home):
                    return "owner-home", None
                opened, fd = fd, None
                return "open", opened
            try:
                child = win_open(parts[i], _WIN_DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                if _win_names_owner(fd, parts[i:], home):
                    return "owner-home", None
                if not create:
                    return "absent", None
                if _owner_moved(home, anchor, missing):
                    return "owner-home", None
                try:
                    os.mkdir(os.path.join(win_path(fd), parts[i]))
                except FileExistsError:
                    pass
                child = win_open(parts[i], _WIN_DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            return "invalid-home", None
        raise
    finally:
        if fd is not None:
            os.close(fd)


def _win_linked(target, source):
    """Windows: what is at `target`: "absent", "already-set", "dangling" or "foreign".

    "already-set" is a symlink naming `source`, or `source` itself under this second name (the
    hard link _win_link makes). A separate file with the same bytes is "foreign".
    """
    if not os.path.lexists(target):
        return "absent"
    if os.path.islink(target):
        try:
            text = _win_link_text(target)
        except OSError:
            return "foreign"
        if os.path.normcase(text) == os.path.normcase(os.fspath(source)):
            return "already-set"
        return "foreign" if os.path.exists(target) else "dangling"
    try:
        return "already-set" if os.path.samefile(target, source) else "foreign"
    except OSError:
        return "foreign"


_WIN_RECORD = "AGENTS.md.host-link"


class _WinChanged(Exception):
    """AGENTS.md stopped being the file that _win_link made."""


def _win_identity(name, fd=None):
    """Windows: the file ID of `name` and the hash of its text, as the line _win_remember keeps."""
    with os.fdopen(win_open(name, os.O_RDONLY | WIN_NOFOLLOW, dir_fd=fd), "rb") as file:
        return f"{os.fstat(file.fileno()).st_ino} {hashlib.sha256(file.read()).hexdigest()}\n".encode()


def _win_in_place(path, make):
    """Windows: put what `make(temp)` creates in place of `path`, which stays if a step fails."""
    temp = f"{path}.{secrets.token_hex(8)}.tmp"
    make(temp)
    try:
        os.replace(temp, path)
    finally:
        try:
            os.unlink(temp)
        except OSError:
            pass


def _win_remember(fd, source):
    """Windows: note which host file AGENTS.md is now. Best effort: without the note, a later
    host file is not linked ("foreign"), and the next start writes the note again."""
    def write(temp):
        with open(temp, "xb") as file:
            file.write(found)
    try:
        found = _win_identity("AGENTS.md", fd)
        # Another file may have been saved over the link since it was looked at.
        if found == _win_identity(source):
            _win_in_place(os.path.join(win_path(fd), _WIN_RECORD), write)
    except OSError:
        pass


def _win_still_ours(fd):
    """Windows: True when AGENTS.md is the very file noted at the last start, with the same text.
    The text counts because an edit in place keeps the file ID."""
    try:
        with os.fdopen(win_open(_WIN_RECORD, os.O_RDONLY | WIN_NOFOLLOW, dir_fd=fd), "rb") as file:
            noted = file.read()
        return noted == _win_identity("AGENTS.md", fd)
    except OSError:
        return False


def _win_relink(fd, source, target):
    """Windows: put a hard link to `source` in place of the older one at `target`."""
    def link(temp):
        os.link(source, temp)
        # Looked at again right before the replacement: a person may have saved meanwhile.
        if not _win_still_ours(fd):
            os.unlink(temp)
            raise _WinChanged
    try:
        # Windows neither replaces nor deletes a read-only file: a link to one would stay as a leftover.
        for path in (target, source):
            if not os.stat(path).st_mode & stat.S_IWRITE:
                raise PermissionError(errno.EACCES, "read-only", path)
        _win_in_place(target, link)
    except _WinChanged:
        return "foreign"
    except OSError:
        if _win_linked(target, source) != "already-set":
            raise
        return "already-set"
    return "linked"


def _win_link(fd, source, home, anchor, missing):
    """The end of ensure_linked for Windows; closes `fd`.

    A symlink needs a privilege most Windows accounts lack. Without it the host file is hard
    linked: Codex reads the same file and a rerun still answers "already-set". It needs both
    paths on one volume. Unlike a symlink, a hard link keeps the old file once the host's
    AGENTS.md is replaced by rename, so each run notes which file it linked: the next one links
    the new file if AGENTS.md is still the noted one, unchanged, and answers "foreign" if not.
    """
    try:
        if _active_override(fd):
            return "overridden"
        target = os.path.join(win_path(fd), "AGENTS.md")
        found = _win_linked(target, source)
        relink = found == "foreign" and _win_still_ours(fd)
        if found == "already-set" and not os.path.islink(target) and not _owner_moved(home, anchor, missing):
            _win_remember(fd, source)
        if found != "absent" and not relink:
            return found
        if _owner_moved(home, anchor, missing):
            return "owner-home"
        if relink:
            outcome = _win_relink(fd, source, target)
            _win_remember(fd, source)
            return outcome
        try:
            try:
                os.symlink(source, target)
            except OSError as exc:
                if getattr(exc, "winerror", None) != _WIN_PRIVILEGE_NOT_HELD:
                    raise
                os.link(source, target)
                _win_remember(fd, source)
        except FileExistsError:
            return "already-set" if _win_linked(target, source) == "already-set" else "foreign"
        return "linked"
    finally:
        os.close(fd)


def is_owner_codex_home(codex_home, home):
    """True when `codex_home` is, or would be created as, `~/.codex` or a path in it, or
    cannot be told apart from one (not absolute, `..`, a symlink, an unreadable identity)."""
    try:
        parts = _parts(codex_home)
        if _lexically_owner(parts, home):
            return True
        anchor, missing = _owner_anchor(home)
        status, fd = _walk(parts, home, anchor, missing, create=False)
    except (ValueError, OSError):
        return True
    if fd is not None:
        os.close(fd)
    return status in ("owner-home", "invalid-home")


# Rust's char::is_whitespace (Unicode White_Space), which Codex uses to call a file blank.
_WHITE_SPACE = frozenset(map(chr, [*range(0x09, 0x0E), 0x20, 0x85, 0xA0, 0x1680,
                                   *range(0x2000, 0x200B), 0x2028, 0x2029, 0x202F, 0x205F,
                                   0x3000]))


def _active_override(fd):
    """Codex honours AGENTS.override.md only as a regular file it reads whole whose text is not
    blank; bytes that are not UTF-8 count as content. A read error anywhere means no override."""
    try:
        if sys.platform == "win32":
            # Windows has no O_NONBLOCK and no FIFO; the open follows links, as Codex's read does.
            probe = win_open("AGENTS.override.md", os.O_RDONLY, dir_fd=fd)
        else:
            probe = os.open("AGENTS.override.md", os.O_RDONLY | os.O_NONBLOCK, dir_fd=fd)
    except OSError:
        return False
    decoder = codecs.getincrementaldecoder("utf-8")()
    content = False
    try:
        if not stat.S_ISREG(os.fstat(probe).st_mode):
            return False
        while True:
            chunk = os.read(probe, 65536)
            if not content:
                try:
                    text = decoder.decode(chunk, final=not chunk)
                except UnicodeDecodeError:
                    content = True
                else:
                    content = any(c not in _WHITE_SPACE for c in text)
            if not chunk:
                return content
    except OSError:
        return False
    finally:
        os.close(probe)


def check(codex_home, repo, home):
    """What ensure_linked would refuse, without creating or writing anything.

    Returns "no-host", "invalid-home", "owner-home" or "ok".
    """
    if host_instructions(repo) is None:
        return "no-host"
    try:
        parts = _parts(codex_home)
    except ValueError:
        return "invalid-home"
    if _lexically_owner(parts, home):
        return "owner-home"
    try:
        anchor, missing = _owner_anchor(home)
    except OSError:
        return "owner-home"
    status, fd = _walk(parts, home, anchor, missing, create=False)
    if fd is not None:
        os.close(fd)
    return status if status in ("owner-home", "invalid-home") else "ok"


def create_home(codex_home, home):
    """Create `codex_home` through the same no-follow walk as ensure_linked.

    Returns "ok", "invalid-home" or "owner-home"; nothing is followed, so a component swapped
    for a symlink since check() is refused instead of creating a directory elsewhere.
    """
    try:
        parts = _parts(codex_home)
    except ValueError:
        return "invalid-home"
    if _lexically_owner(parts, home):
        return "owner-home"
    try:
        anchor, missing = _owner_anchor(home)
    except OSError:
        return "owner-home"
    status, fd = _walk(parts, home, anchor, missing, create=True)
    if fd is not None:
        os.close(fd)
    return "ok" if status == "open" else status


def open_home(codex_home, home):
    """Open an existing `codex_home` through the no-follow walk; the caller closes the fd.

    Raises ValueError for an owner or invalid home and FileNotFoundError when it is absent.
    """
    parts = _parts(codex_home)
    if _lexically_owner(parts, home):
        raise ValueError(f"{codex_home}: is, or leads into, the owner's Codex home")
    try:
        anchor, missing = _owner_anchor(home)
    except OSError as exc:
        raise ValueError(f"{codex_home}: owner home unreadable ({exc})") from exc
    status, fd = _walk(parts, home, anchor, missing, create=False)
    if status == "open":
        return fd
    if status == "absent":
        raise FileNotFoundError(codex_home)
    raise ValueError(f"{codex_home}: {status}")


def ensure_child_dir(codex_home, name, home):
    """Create, if absent, the directory `name` directly in an existing `codex_home`.

    Returns "ok", or "invalid-child" when `name` is a symlink or not a directory; nothing is
    followed. Raises like open_home, ValueError for a `name` that is not one component, and
    ValueError when the child is, or would be, the owner's `~/.codex`.
    """
    if not name or name in (".", "..") or "/" in name or "\0" in name:
        raise ValueError(f"{name!r}: not a single path component")
    if sys.platform == "win32" and not _win_plain_component(name):
        raise ValueError(f"{name!r}: not a single path component Windows opens as spelled")
    owned = ValueError(f"{codex_home}/{name}: is, or leads into, the owner's Codex home")
    if _lexically_owner(_parts(codex_home) + [name], home):
        raise owned
    fd = open_home(codex_home, home)
    try:
        try:
            anchor, missing = _owner_anchor(home)
        except OSError as exc:
            raise ValueError(f"{codex_home}: owner home unreadable ({exc})") from exc
        if _at_owner(fd, anchor, missing, [name]):
            raise owned
        try:
            if sys.platform == "win32":
                os.mkdir(os.path.join(win_path(fd), name))
            else:
                os.mkdir(name, 0o755, dir_fd=fd)
        except FileExistsError:
            pass
        try:
            if sys.platform == "win32":
                child = win_open(name, _WIN_DIR_FLAGS, dir_fd=fd)
            else:
                child = os.open(name, _DIR_FLAGS, dir_fd=fd)
        except OSError:
            return "invalid-child"
        try:
            if _at_owner(child, anchor, missing, []):
                raise owned
        finally:
            os.close(child)
        return "ok"
    finally:
        os.close(fd)


def ensure_linked(codex_home, repo, home):
    """Returns "no-host", "invalid-home", "owner-home", "overridden", "foreign", "dangling",
    "already-set" or "linked".

    Only a missing target is linked; on Windows also one that is still the unchanged hard link
    made for an older host file. Nothing else at the target is removed or replaced.
    """
    source = host_instructions(repo)
    if source is None:
        return "no-host"
    try:
        parts = _parts(codex_home)
    except ValueError:
        return "invalid-home"
    if _lexically_owner(parts, home):
        return "owner-home"
    try:
        anchor, missing = _owner_anchor(home)
    except OSError:
        return "owner-home"
    status, fd = _walk(parts, home, anchor, missing, create=True)
    if fd is None:
        return status
    if sys.platform == "win32":
        return _win_link(fd, source, home, anchor, missing)
    try:
        if _active_override(fd):
            return "overridden"
        try:
            mode = os.stat("AGENTS.md", dir_fd=fd, follow_symlinks=False).st_mode
        except FileNotFoundError:
            mode = None
        if mode is not None:
            if not stat.S_ISLNK(mode):
                return "foreign"
            if Path(os.readlink("AGENTS.md", dir_fd=fd)) == source:
                return "already-set"
            try:
                os.stat("AGENTS.md", dir_fd=fd)
            except OSError:
                return "dangling"
            return "foreign"
        if _owner_moved(home, anchor, missing):
            return "owner-home"
        try:
            os.symlink(source, "AGENTS.md", dir_fd=fd)
        except FileExistsError:
            try:
                same = Path(os.readlink("AGENTS.md", dir_fd=fd)) == source
            except OSError:
                same = False
            return "already-set" if same else "foreign"
        return "linked"
    finally:
        os.close(fd)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true",
                        help="only say whether the home would be refused; create nothing")
    parser.add_argument("codex_home", type=Path)
    parser.add_argument("repo", type=Path)
    args = parser.parse_args(argv)
    action = check if args.check else ensure_linked
    if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
        # Windows text mode writes CRLF; the launcher's shell compares this word as printed.
        sys.stdout.reconfigure(newline="\n")
    try:
        print(action(args.codex_home, args.repo, Path.home()))
    except OSError as exc:
        print(f"codex host instructions: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
