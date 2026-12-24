"""The accounts the desktop app saved on this computer for one local agent, as its own account menu lists them.

The app keeps them under `<app data>/accounts/<store>/<16 hex of the agent id>/` (agent_account.rs `Scope::subdir`):
Claude Code's as an `index.json` of key -> label, Codex's as one `<key>.json` per account. Antigravity's are one
list for the whole computer, `<app data>/accounts/agy-signin.json` (agy keeps one Google sign-in per Mac). Only
labels are read here (an address); nothing else in those files is looked at, kept or logged. Stdlib only.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sys
from pathlib import Path

from . import account_switch
from .bounded_file_read import read_regular

KEY_RE = re.compile(r"[0-9a-f]{16}")
CODEX_STORE = ("accounts", "codex-local")
CODEX_FILE_MAX = 256 << 10
AGY_SEEN = ("accounts", "agy-signin.json")
AGY_FILE_MAX = 64 << 10


def saved_key(text: str) -> str:
    """The desktop's store key of an agent id or an account's address: 16 hex of its SHA-256."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def agent_slug(agent: str) -> str:
    """The desktop's folder name for `agent` under `<app data>/sparrow/agents` (sparrow_local.rs agent_slug)."""
    readable = "".join(c if (c.isascii() and c.isalnum()) or c in "._-" else "_" for c in agent.lstrip("@"))[:40]
    return "%s-%s" % (readable, hashlib.sha256(agent.encode("utf-8")).hexdigest()[:12])


def email_only(text: str) -> str:
    """A saved label without its " (plan)" (the desktop's email_only)."""
    t = text.strip()
    i = t.rfind(" (")
    return t[:i].rstrip() if i >= 0 and t.endswith(")") and not any(c in t[i + 2:-1] for c in "()") else t


def address(label) -> str:
    """A saved label as a whole address, '' for anything else (a masked copy, a non-string)."""
    email = email_only(label) if isinstance(label, str) else ""
    if not email or "…" in email or "...@" in email or account_switch.shown(email) != email:
        return ""
    return email


def app_data_dirs(agent: str, login_dir: str, leaf: str, home=None, environ=None) -> list:
    """Where the desktop app keeps its data, most likely first: the one the agent's login dir sits in, when
    the app made that dir (`<app data>/sparrow/agents/<slug>/<leaf>`), then the app's folders for this user
    as Tauri lays them out (macOS: `space.ag2.desktop`, then the older `space.ag2.app`)."""
    env = os.environ if environ is None else environ
    home = Path(home) if home is not None else Path.home()
    found = []
    if agent and login_dir:
        p = Path(login_dir)
        if p.name == leaf and p.parent.name == agent_slug(agent) and p.parent.parent.name == "agents" \
                and p.parent.parent.parent.name == "sparrow":
            found.append(p.parents[3])
    if sys.platform == "darwin":
        base = home / "Library" / "Application Support"
        found += [base / "space.ag2.desktop", base / "space.ag2.app"]
    elif sys.platform.startswith("win"):
        if env.get("APPDATA"):
            found.append(Path(env["APPDATA"]) / "space.ag2.app")
    else:
        found.append(Path(env.get("XDG_DATA_HOME") or home / ".local" / "share") / "space.ag2.app")
    return list(dict.fromkeys(found))


READY_MARKER = ".space.ag2.desktop.ready"
COPIED_FROM = ".copied-from-space.ag2.app"
MOVE_LOCK = ".space.ag2.desktop.lock"
_HELD: dict = {}


class DataDirUnsettled(Exception):
    """The desktop holds its data-folder move lock, so which folder it uses cannot be told yet."""


def active_app_data_dir(home=None, environ=None, platform=None):
    """The one data folder the desktop app uses for this user, by its own rule (engine/app-support.sh
    `ag2_app_support_dir`): on macOS `space.ag2.desktop` once the app moved there (its ready marker, or
    the copy's own record) or on a new install, else `space.ag2.app`; elsewhere `space.ag2.app`.
    None when there is none to name. The rule alone: `settled_app_data_dir` also checks no move is under way."""
    env = os.environ if environ is None else environ
    home = Path(home) if home is not None else Path.home()
    plat = sys.platform if platform is None else platform
    if plat == "darwin":
        base = home / "Library" / "Application Support"
        new, old = base / "space.ag2.desktop", base / "space.ag2.app"
        return new if (base / READY_MARKER).exists() or (new / COPIED_FROM).is_file() or not old.is_dir() else old
    if plat.startswith("win"):
        return Path(env["APPDATA"]) / "space.ag2.app" if env.get("APPDATA") else None
    return Path(env.get("XDG_DATA_HOME") or home / ".local" / "share") / "space.ag2.app"


@contextlib.contextmanager
def move_lock(home=None, platform=None):
    """Holds the desktop's data-folder move lock without waiting: `<Application Support>/.space.ag2.desktop.lock`,
    flock(LOCK_EX), as data_dir_migrate.rs `lock` takes it for the whole move. Raises DataDirUnsettled when
    another process holds it or the file cannot be opened. Nothing is held off macOS or with no such folder.
    Re-entrant in one process; the fd is close-on-exec."""
    plat = sys.platform if platform is None else platform
    base = (Path(home) if home is not None else Path.home()) / "Library" / "Application Support"
    path = str(base / MOVE_LOCK)
    if plat != "darwin" or not base.is_dir() or path in _HELD:
        _HELD[path] = _HELD.get(path, 0) + 1
        try:
            yield
        finally:
            _HELD[path] -= 1
            if not _HELD[path]:
                del _HELD[path]
        return
    import fcntl
    try:
        fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_APPEND | getattr(os, "O_CLOEXEC", 0), 0o600)
    except OSError as e:
        raise DataDirUnsettled(f"the desktop's move lock {path} could not be opened") from e
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            raise DataDirUnsettled(f"the desktop holds {path}") from e
        _HELD[path] = 1
        try:
            yield
        finally:
            del _HELD[path]
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def settled_app_data_dir(home=None, environ=None, platform=None):
    """`active_app_data_dir`, once the move lock shows no move under way; raises DataDirUnsettled otherwise."""
    with move_lock(home, platform):
        return active_app_data_dir(home, environ, platform)


def codex_saved(agent: str, codex_home: str, dirs=None) -> dict:
    """{key: address} of the Codex accounts the desktop saved for `agent`, from the first app data dir that
    has its folder; {} for none. Each file's label is all that is taken from it."""
    if not agent:
        return {}
    for d in (app_data_dirs(agent, codex_home, "codex-home") if dirs is None else dirs):
        folder = Path(d).joinpath(*CODEX_STORE) / saved_key(agent)
        try:
            names = sorted(os.listdir(str(folder)))
        except OSError:
            continue
        out = {}
        for name in names:
            key = name[:-5] if name.endswith(".json") else ""
            if not KEY_RE.fullmatch(key):
                continue
            text, _ = read_regular(str(folder / name), CODEX_FILE_MAX, follow=False)
            try:
                data = json.loads(text) if text else None
            except ValueError:
                data = None
            email = address(data.get("label")) if isinstance(data, dict) else ""
            if email:
                out[key] = email
        return out
    return {}


def every_saved(dirs=None) -> list:
    """Every address the desktop saved on this computer, for whichever agent: Claude Code's, Codex's and agy's."""
    out = []
    for d in (app_data_dirs("", "", "") if dirs is None else dirs):
        for path in sorted(Path(d).glob("accounts/claude-local/*/index.json")) + sorted(Path(d).glob("accounts/codex-local/*/*.json")):
            text, _ = read_regular(str(path), CODEX_FILE_MAX, follow=False)
            try:
                data = json.loads(text) if text else None
            except ValueError:
                continue
            if isinstance(data, dict):
                out += data.values() if path.name == "index.json" else [data.get("label")]
        out += agy_saved([d]).values()
    return [found for found in map(address, out) if found]


def _agy_seen(dirs=None):
    """The desktop's list of the Google accounts agy signed in with here, as read; None when no app has one."""
    for d in (app_data_dirs("", "", "") if dirs is None else dirs):
        text, _ = read_regular(str(Path(d).joinpath(*AGY_SEEN)), AGY_FILE_MAX, follow=False)
        try:
            data = json.loads(text) if text else None
        except ValueError:
            data = None
        if isinstance(data, dict):
            return data
    return None


def agy_saved(dirs=None) -> dict:
    """{key: address} of the Google accounts the desktop remembers agy signed in with on this computer (the
    key is the desktop's: 16 hex of the lowercased address); {} for none."""
    seen = (_agy_seen(dirs) or {}).get("emails")
    found = [address(e) for e in seen] if isinstance(seen, list) else []
    return {saved_key(e.lower()): e for e in found if e}


AGY_CHANGE_LOCK = "agy-change.lock"     # beside the app's list: held while agy's one sign-in is being changed


def agy_change_lock(dirs=None, holder: str = ""):
    """Take the lock every writer of this Mac user's one agy sign-in holds while it changes it: each
    Antigravity connector, and the desktop app. An open file descriptor (close it to let go; it is let go if
    the process dies), or None when someone else holds it. OSError when no app folder has a list to lock beside.

    `holder` (the agent's id) is written into the file. The app lets through only the one request the holder
    names there while it holds the lock (`agy_change_delegate`), a step of its own change; a name alone lets
    nothing through, and everyone else is refused."""
    import fcntl
    for d in (app_data_dirs("", "", "") if dirs is None else dirs):
        folder = Path(d).joinpath(*AGY_SEEN).parent
        if not folder.is_dir():
            continue
        fd = os.open(str(folder / AGY_CHANGE_LOCK), os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return None
        except OSError:
            os.close(fd)
            raise
        try:
            os.ftruncate(fd, 0)
            os.pwrite(fd, json.dumps({"agent": str(holder or "")}).encode("utf-8"), 0)
        except OSError:
            os.close(fd)
            raise
        return fd
    raise FileNotFoundError("no app folder to lock in")


def agy_change_delegate(fd, holder: str, nonce: str = "") -> None:
    """Name, in the held lock, the one request of the holder's that the app may carry out now (its nonce);
    with no nonce, none. The permission is the lock holder's and lasts for that request: a request left from
    an earlier hold of the lock, or written by anyone else, does not match."""
    body = {"agent": str(holder or "")}
    if nonce:
        body["nonce"] = str(nonce)
    os.ftruncate(fd, 0)
    os.pwrite(fd, json.dumps(body).encode("utf-8"), 0)


def agy_change_unlock(fd) -> None:
    """Let the lock go. The holder's name is cleared first, while the lock is still held, so nobody who takes
    it next is read as this agent and no late request of this agent's is let through on a stale name."""
    try:
        os.ftruncate(fd, 0)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def agy_switch_marker(dirs=None) -> str:
    """A marker that moves each time the desktop switches agy's sign-in (the list's `active_at`); '' for none."""
    at = (_agy_seen(dirs) or {}).get("active_at")
    return "%r" % at if isinstance(at, (int, float)) and not isinstance(at, bool) else ""
