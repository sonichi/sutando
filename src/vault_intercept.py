from __future__ import annotations
"""Bridge-level vault secret interception.

Detects `vault set KEY VALUE` patterns in incoming messages BEFORE they
are written to task files on disk. Secrets go straight to macOS Keychain
(encrypted at rest) and the task file receives `[STORED-IN-KEYCHAIN]`
as a placeholder.

Secret lifecycle:
  Slack/Discord API → bridge (in-memory, SSL in transit)
  → Keychain (encrypted) — disk never sees plaintext.

Usage (in any bridge's message handler):

    from vault_intercept import intercept_vault_commands

    result = intercept_vault_commands(raw_message)
    # result.text  — sanitized, safe to write to disk (plaintext always gone)
    # result.stored — keys successfully stored to Keychain
    # result.failed — keys that failed to store (still redacted from text)

Supported syntax (all case-insensitive):
    vault set KEY value
    vault set KEY "value with spaces"
    vault set KEY 'value with spaces'
    vault set KEY `value`         (backtick-quoted — backticks stripped)
    vault set KEY `value with spaces`  (backtick-quoted with spaces)

Multiple commands in one message are all intercepted in a single pass. A command in neither accepted
form is refused, and everything after it is removed (vault_set_grammar).

A chat command only creates. A name that exists, or that one of Sutando's own services writes
(vault_reserved), is refused, and the text names the local command that replaces it.

`redact_vault_commands(text)` is the non-storing variant: it scrubs vault-set
patterns from text without touching the Keychain.  Use it for non-owner-tier
messages where we want to prevent accidental secret exposure in task files but
must not write to the owner's Keychain.
"""

import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import threading
from datetime import datetime, timezone
from typing import NamedTuple

import keychain_stdin
import vault_set_grammar as grammar
from vault_reserved import is_reserved
from vault_set_grammar import Command, ToTheEnd, replace_commands
from vault_set_grammar import redact_vault_commands as _grammar_redact_vault_commands

_ACCOUNT = "sutando"

# The manifest is the NON-SECRET index of key NAMES (values live in macOS
# Keychain, per-host, never synced). Canonical location is
# `<workspace>/state/secret-vault/keys.json` — under the workspace contract
# rather than a home dotdir. It indexes the per-host Keychain, so it stays
# PER-HOST and must NOT sync: `state/` is outside the sync carrier set
# (whitelist mode un-ignores only notes/ + hosts/<host>/ + memory/), so this
# path is non-synced by construction. Were it synced, every node would inherit
# key names its local Keychain can't resolve — a lying index.
_LEGACY_MANIFEST_PATH = os.path.expanduser("~/.sutando-secret-vault/keys.json")


def _manifest_path() -> str:
    """Canonical manifest path under the resolved workspace. Falls back to the
    legacy home-dir path if the workspace can't be resolved (preserves behavior
    in import contexts where workspace_default isn't importable)."""
    try:
        from workspace_default import resolve_workspace
        return os.path.join(str(resolve_workspace()), "state", "secret-vault", "keys.json")
    except Exception:
        return _LEGACY_MANIFEST_PATH


def _read_manifest() -> dict:
    """Load the manifest, preferring the canonical path and falling back to the
    legacy home-dir path for existing installs. The fallback makes the first
    write self-migrate: `_register_key` reads via this helper (inheriting any
    legacy keys), then writes the merged set to the canonical path."""
    canonical = _manifest_path()
    candidates = [canonical]
    if _LEGACY_MANIFEST_PATH != canonical:
        candidates.append(_LEGACY_MANIFEST_PATH)
    for path in candidates:
        try:
            with open(path) as f:
                data = json.load(f)
            if path == _LEGACY_MANIFEST_PATH and path != canonical:
                print(
                    "vault: read legacy manifest (~/.sutando-secret-vault/keys.json); "
                    "migrating to <workspace>/state/secret-vault/ on next write.",
                    file=sys.stderr, flush=True,
                )
            return data
        except (FileNotFoundError, json.JSONDecodeError):
            continue
    return {}

# Matches: vault set KEY <value>  where value is:
#   - double-quoted string   "foo bar"
#   - single-quoted string   'foo bar'
#   - backtick-quoted string `foo bar`  (Discord markdown; backticks stripped)
#   - bare token (no spaces) foobar
#
# Loose regex — finds candidate `vault set KEY VALUE` matches anywhere in
# the text (including mid-prose). FP prevention is delegated to detect-secrets
# (see _replacer): a candidate is only acted on if the VALUE is recognized as
# a known secret pattern, OR the KEY isn't a single plain lowercase word
# (see _LOOKS_LIKE_PLAIN_LOWERCASE_WORD below — added for #2074). This trades the regex
# line-anchor approach for pattern-based validation, eliminating both:
#   - FP: "the vault set command works fine" → key="command" (not env-shaped),
#     value="works" (not a secret) → skip, left as prose
#   - FN: "hey vault set APOLLO_KEY sk-..." mid-prose → "sk-..." is OpenAI → store
# Grammar is canonical in vault_set_grammar.py, imported above — not
# redefined here. This file adds the storage half (Keychain, detect-secrets) on top.


class InterceptResult(NamedTuple):
    text: str          # sanitized message text, safe to write to disk
    stored: list[str]  # keys successfully stored to Keychain
    failed: list[str]  # keys that could NOT be stored (secret still redacted)
    unsure: "list[str]" = []  # keys whose value may or may not be in the Keychain


_WRITER = threading.local()

_KEYCHAIN_READ_TIMEOUT_S = 5
# `security` can block on a Keychain unlock prompt; a write gives up after this, lock released.
_KEYCHAIN_WRITE_TIMEOUT_S = 15
# Above update_token's worst legitimate hold: two stores (a write, its read-back, the fingerprint
# key's read), that key made once (a write, its read-back), three reads.
_WRITER_LOCK_WAIT_S = 3 * _KEYCHAIN_WRITE_TIMEOUT_S + 8 * _KEYCHAIN_READ_TIMEOUT_S + 10
KEYCHAIN_TIMEOUT_CODE = "vault_keychain_timeout"
KEYCHAIN_UNREADABLE_CODE = "vault_keychain_unreadable"
NOT_WRITTEN_CODE = "vault_not_written"
OVERTOOK_NOTE = grammar.OVERTOOK_NOTE

# The index fingerprints' key: an item of its own, under an account no vault key can name.
_FINGERPRINT_ACCOUNT = "sutando-vault-index"
_FINGERPRINT_SERVICE = "fingerprint-key"
_FINGERPRINT_KEY_RE = re.compile(r"[0-9a-f]{64}")


class NotWritten(RuntimeError):
    """A Keychain write that could not be started, or that reading back shows did not take effect."""


class StateUnknown(RuntimeError):
    """A Keychain write whose outcome could not be read back, or that left no item where one was listed; the
    index is unchanged."""

    CODE = "vault_keychain_state_unknown"


class IndexNotWritten(RuntimeError):
    """The Keychain took the change, but the names index could not record it."""

    CODE = "vault_index_not_written"


class VaultBusy(RuntimeError):
    """Another vault writer held the writer lock past _WRITER_LOCK_WAIT_S; nothing was written."""

    CODE = "vault_busy"


class LockUnavailable(RuntimeError):
    """The writer lock's file could not be opened; nothing was written."""

    CODE = "vault_lock_unavailable"


class IndexUnreadable(RuntimeError):
    """The names index is there and could not be read; nothing was written."""

    CODE = "vault_index_unreadable"


class VaultChanged(RuntimeError):
    """replace_if: the entry is not, or cannot be shown to be, the save the caller saw; nothing was written."""

    CODE = "vault_changed"


class ValueRefused(RuntimeError):
    """The value cannot be handed to Keychain safely; nothing was written. The reason names no secret."""

    CODE = "vault_value_refused"

    def __init__(self, reason: str):
        super().__init__(f"{self.CODE}: not stored, {reason}")
        self.reason = reason


class NotCreated(RuntimeError):
    """A chat command's name may not be created; nothing was written. `answer` is the grammar's text for it."""

    CODE = "vault_not_created"

    def __init__(self, answer: str):
        super().__init__(f"{self.CODE}: {answer}")
        self.answer = answer


class Saved(NamedTuple):
    save_id: str
    overtook: bool  # another write of this key landed after this one was asked for and before it was made


def writer_lock_path() -> str:
    """The workspace's writer lock, beside the manifest it guards; the only one older versions take."""
    return os.path.join(os.path.dirname(_manifest_path()), "writer.lock")


def user_writer_lock_path() -> str:
    """The Mac user's writer lock: the Keychain is per user, a workspace is not."""
    return os.path.join(os.path.dirname(_LEGACY_MANIFEST_PATH), "writer.lock")


def _take_writer_locks(wait_s) -> "list[int]":
    """Every writer lock, taken in one fixed order (workspace, then user) within one deadline."""
    import time
    wait_s = _WRITER_LOCK_WAIT_S if wait_s is None else wait_s
    deadline = time.monotonic() + wait_s
    fds: "list[int]" = []
    try:
        for path in (writer_lock_path(), user_writer_lock_path()):
            fd = _lock_file(path, fds, deadline, wait_s)
            if fd is not None:
                fds.append(fd)
    except BaseException:
        _release(fds)
        raise
    return fds


def _lock_file(path: str, held: "list[int]", deadline: float, wait_s) -> "int | None":
    """The locked fd of `path`; None when it is a file already held (a second lock would wait on us)."""
    import time
    from file_lock import try_lock_fd
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if any(os.path.sameopenfile(fd, other) for other in held):
            os.close(fd)
            return None
        while not try_lock_fd(fd):
            if time.monotonic() >= deadline:
                raise VaultBusy(f"{VaultBusy.CODE}: another vault writer held the writer lock for "
                                f"{wait_s:g}s; nothing was written")
            time.sleep(0.05)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _release(fds: "list[int]") -> None:
    from file_lock import unlock_fd
    for fd in reversed(fds):
        try:
            unlock_fd(fd)
        finally:
            os.close(fd)


@contextlib.contextmanager
def writer_lock(wait_s=None):
    """The one writer transaction every vault write runs under (set, delete, chat interception, the
    CLI): a cross-process lock per workspace and one per Mac user, re-entrant within a thread, so a
    caller can hold it across a read, a write and a compare. Lock order: a caller holding
    connections.lock may take this; code holding this never takes connections.lock. A lock that cannot
    be opened is LockUnavailable; one still held by another writer after `wait_s` (default
    _WRITER_LOCK_WAIT_S) is VaultBusy. A running `security` write holds the lock too (_keychain_write), so a
    writer that is killed frees it only once that write has ended."""
    if getattr(_WRITER, "depth", 0):
        _WRITER.depth += 1
        try:
            yield
        finally:
            _WRITER.depth -= 1
        return
    try:
        fds = _take_writer_locks(wait_s)
    except OSError as e:
        raise LockUnavailable(f"{LockUnavailable.CODE}: the vault's lock file could not be opened "
                              f"({type(e).__name__}); nothing was written") from None
    _WRITER.depth, _WRITER.fds = 1, tuple(fds)
    try:
        yield
    finally:
        _WRITER.depth, _WRITER.fds = 0, ()
        _release(fds)


def _keychain_write(argv: list, key: str, verb: str, landed, stdin: str = "", account: str = _ACCOUNT,
                    replaces: bool = False) -> None:
    """Run a `security` write, then read the key back whatever it answered: no exit status is taken as
    proof either way. Returns only when `landed(read)`; else NotWritten, or StateUnknown when the
    read-back gives no answer, or finds no item where this write `replaces` a listed one."""
    code = NOT_WRITTEN_CODE
    try:
        # flock belongs to the open file: with a copy in `security`, a killed writer's lock stays until it ends.
        held = {"pass_fds": getattr(_WRITER, "fds", ())} if os.name == "posix" else {}
        done = subprocess.run(argv, input=stdin.encode("utf-8"), capture_output=True, timeout=_KEYCHAIN_WRITE_TIMEOUT_S, **held)
        answer = f"security exited {done.returncode}"
    except subprocess.TimeoutExpired:
        code, answer = KEYCHAIN_TIMEOUT_CODE, f"security gave no answer within {_KEYCHAIN_WRITE_TIMEOUT_S}s"
    except (OSError, ValueError) as e:
        raise NotWritten(f"{code}: could not {verb} '{key}': security could not be run ({type(e).__name__}); "
                         "nothing was written") from None
    try:
        read = _lookup(account, key)
    except RuntimeError:
        raise StateUnknown(f"{StateUnknown.CODE}: could not {verb} '{key}' for certain: {answer} and reading it "
                           "back failed; the manifest is unchanged and the Keychain item may or may not hold "
                           "the write") from None
    if landed(read):
        return
    if read is None and replaces:
        raise StateUnknown(f"{StateUnknown.CODE}: could not {verb} '{key}': {answer} and reading it back finds no "
                           "item of that name, neither the new value nor the one that was listed")
    raise NotWritten(f"{code}: could not {verb} '{key}': {answer} and reading it back shows it did not take effect")


def _entry(key: str) -> "dict | None":
    """The index entry of `key`, {} for one of an unexpected shape, None when there is none; IndexUnreadable
    when the index cannot be read."""
    try:
        manifest = _read_manifest()
    except (OSError, UnicodeDecodeError) as e:
        raise IndexUnreadable(f"{IndexUnreadable.CODE}: the vault's list of names could not be read "
                              f"({type(e).__name__}); nothing was written") from None
    if not isinstance(manifest, dict) or key not in manifest:
        return None
    return manifest[key] if isinstance(manifest[key], dict) else {}


def vault_save_id(key: str) -> "str | None":
    """The id of the save the index holds for `key`: what replace_if is given to replace exactly that
    save. None when there is no entry, or one written by a version that gave none."""
    save_id = (_entry(key) or {}).get("save_id")
    return save_id if isinstance(save_id, str) and save_id else None


def _as_read(value: str) -> str:
    """`value` as a reader gets it back: `security -w` prints what is not printable ASCII as hex, and
    the readers strip."""
    return value.strip() if keychain_stdin.QUOTABLE.fullmatch(value) else value.encode("utf-8").hex()


def _same(read: str, value: str) -> bool:
    """A reader that got `read` got `value`."""
    return read == _as_read(value) or read == value


def _add_line(account: str, key: str, value: str, update: bool = True) -> str:
    try:
        return keychain_stdin.add_line(key, account, value, update=update)
    except keychain_stdin.Refused as e:
        raise ValueRefused(str(e)) from None


def _fingerprint_key(make: bool) -> "str | None":
    """The key of the index's fingerprints, kept in the Keychain beside the secrets it fingerprints. With
    `make`, one that is absent or damaged is made anew. None when there is no usable one; RuntimeError
    when it cannot be read."""
    held = _lookup(_FINGERPRINT_ACCOUNT, _FINGERPRINT_SERVICE)
    if held and _FINGERPRINT_KEY_RE.fullmatch(held):
        return held
    if not make:
        return None
    new = secrets.token_hex(32)
    _keychain_write(["security", "-i"], _FINGERPRINT_SERVICE, "store", lambda read: read == new,
                    stdin=_add_line(_FINGERPRINT_ACCOUNT, _FINGERPRINT_SERVICE, new), account=_FINGERPRINT_ACCOUNT)
    return new


def _fingerprint(fp_key: str, key: str, save_id: str, value: str) -> str:
    """"<which key>.<keyed digest>", bound to one save, so the index neither helps guess a value nor shows two
    are equal, and a fingerprint made with another key is told from a changed value."""
    def keyed(message: str) -> str:
        return hmac.new(bytes.fromhex(fp_key), message.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{keyed('which key')[:12]}.{keyed(json.dumps([key, save_id, _as_read(value)]))}"


def _store_in_keychain(key: str, value: str) -> Saved:
    line = _add_line(_ACCOUNT, key, value)
    asked = _entry(key)
    with writer_lock():
        overtook = _entry(key) != asked
        return Saved(_store_in_keychain_locked(key, value, line), overtook)


def _create_in_keychain(key: str, value: str) -> None:
    """Store `key` only while the Keychain holds no such item: NotCreated when it does, when the name is not
    one the local command can change and delete, or when it is reserved."""
    if not _ENV_KEY_RE.fullmatch(key):
        raise NotCreated(grammar.NOT_A_NAME)
    if is_reserved(key):
        raise NotCreated(grammar.RESERVED)
    line = _add_line(_ACCOUNT, key, value, update=False)
    with writer_lock():
        _refuse_existing(key)
        try:
            _store_in_keychain_locked(key, value, line)
        except NotWritten:
            # A writer outside the lock may have made the item since: the Keychain then refused this one.
            _refuse_existing(key)
            raise


def _refuse_existing(key: str) -> None:
    """NotCreated when the Keychain holds `key`; NotWritten when it cannot say, since nothing was written."""
    try:
        present = vault_key_present(key)
    except RuntimeError as e:
        raise NotWritten(str(e)) from None
    if present:
        raise NotCreated(grammar.EXISTS) from None


def vault_key_present(key: str) -> bool:
    """Whether the Keychain holds an item under `key`, its secret not read; RuntimeError when it cannot say."""
    unread = f"{KEYCHAIN_UNREADABLE_CODE}: no answer on whether '{key}' exists"
    try:
        result = subprocess.run(["security", "find-generic-password", "-a", _ACCOUNT, "-s", key],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=_KEYCHAIN_READ_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired):
        raise RuntimeError(unread) from None
    if result.returncode not in (0, _ERRSEC_ITEM_NOT_FOUND):
        raise RuntimeError(unread)
    return result.returncode == 0


def _store_in_keychain_locked(key: str, value: str, line: str) -> str:
    _keychain_write(["security", "-i"], key, "store", lambda read: read is not None and _same(read, value), stdin=line,
                    replaces=_entry(key) is not None)
    save_id = secrets.token_hex(16)
    try:
        fp_key = _fingerprint_key(make=True)
    except RuntimeError:
        fp_key = None  # the save stands; without a fingerprint replace_if refuses it
    try:
        _register_key(key, save_id, _fingerprint(fp_key, key, save_id, value) if fp_key else None)
    except (OSError, ValueError, TypeError) as e:
        raise IndexNotWritten(f"{IndexNotWritten.CODE}: the Keychain holds the new value of '{key}', but the names "
                              f"index could not be written ({type(e).__name__})") from None
    return save_id




def replace_if(name: str, expected_id: str, new_value: str) -> str:
    """Replace the secret under `name` only while it is still the save `expected_id` names: the index
    entry has that id and the Keychain holds what that save wrote. Returns the new save's id.

    Nothing was written on ValueError, VaultBusy, LockUnavailable, IndexUnreadable, ValueRefused,
    vault_keychain_unreadable, and VaultChanged (also raised when the entry has no id or no fingerprint to
    tell by), nor on NotWritten. StateUnknown means the write may or may not have landed; IndexNotWritten that the
    Keychain DOES hold the new value but its id was not recorded.
    """
    _check_set(name, new_value)
    line = _add_line(_ACCOUNT, name, new_value)
    with writer_lock():
        _require_save(name, expected_id)
        return _store_in_keychain_locked(name, new_value, line)


def _require_save(name: str, expected_id: str) -> None:
    """Under writer_lock: VaultChanged unless `name` is still the save `expected_id` names."""
    def changed(why: str) -> VaultChanged:
        return VaultChanged(f"{VaultChanged.CODE}: '{name}' {why}; nothing was written")
    save_id, fingerprint = vault_save_id(name), (_entry(name) or {}).get("fingerprint")
    if not save_id:
        raise changed("has no recorded save to compare with")
    if save_id != expected_id:
        raise changed("was saved again since")
    try:
        held, fp_key = lookup_vault_key(name), _fingerprint_key(make=False)
    except RuntimeError:
        raise RuntimeError(f"{KEYCHAIN_UNREADABLE_CODE}: the Keychain could not be read to check '{name}'; "
                           "nothing was written") from None
    if held is None:
        raise changed("is no longer in the Keychain")
    now = _fingerprint(fp_key, name, save_id, held) if fp_key else ""
    if not (isinstance(fingerprint, str) and fp_key) or fingerprint.partition(".")[0] != now.partition(".")[0]:
        raise changed("cannot be compared with what its last save wrote, until it is saved once more")
    if not hmac.compare_digest(now.encode(), fingerprint.encode("utf-8", "replace")):
        raise changed("no longer holds what its last save here wrote")


def _register_key(key: str, save_id: "str | None" = None, fingerprint: "str | None" = None) -> None:
    path = _manifest_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # Read via _read_manifest so the first write after the move inherits any
    # legacy keys (self-migration) rather than starting an empty index.
    manifest = _read_manifest()
    manifest[key] = {"stored_at": datetime.now(timezone.utc).isoformat(),
                     "save_id": save_id or secrets.token_hex(16)}
    if fingerprint:
        manifest[key]["fingerprint"] = fingerprint
    # Atomic write — concurrent bridge processes won't corrupt keys.json.
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(manifest, f, indent=2)
    os.replace(tmp, path)


def list_vault_keys() -> list[str]:
    """Return all key names stored in the vault manifest (no values)."""
    return sorted(_read_manifest().keys())



def get_vault_key(key: str) -> str:
    """Retrieve a secret value from Keychain. Raises KeyError if not found —
    or when `security` gives no answer within _KEYCHAIN_READ_TIMEOUT_S.

    `security` can block on a locked keychain's unlock dialog; a reader on the
    startup or health-check path (channel_token.token_from_vault) must not
    hang behind it, so no answer in time reads as "not present".
    """
    try:
        result = subprocess.run(
            ["security", "find-generic-password", "-a", _ACCOUNT, "-s", key, "-w"],
            capture_output=True, timeout=_KEYCHAIN_READ_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        raise KeyError(f"vault: key '{key}' not read — security gave no answer "
                       f"within {_KEYCHAIN_READ_TIMEOUT_S}s") from None
    if result.returncode != 0:
        raise KeyError(f"vault: key '{key}' not found in Keychain")
    return result.stdout.decode().strip()


def lookup_vault_key(key: str) -> str | None:
    """The secret under `key`, or None only when Keychain reports the item absent. A read that
    times out or fails any other way raises RuntimeError: a caller replacing a secret must not
    take an unreadable one for an absent one."""
    return _lookup(_ACCOUNT, key)


def _lookup(account: str, key: str) -> "str | None":
    try:
        result = subprocess.run(
            ["security", "find-generic-password", "-a", account, "-s", key, "-w"],
            capture_output=True, timeout=_KEYCHAIN_READ_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"vault: key '{key}' not read — security gave no answer "
                           f"within {_KEYCHAIN_READ_TIMEOUT_S}s") from None
    except OSError as e:
        raise RuntimeError(f"vault: key '{key}' not read — security could not be run ({type(e).__name__})") from None
    if result.returncode == _ERRSEC_ITEM_NOT_FOUND:
        return None
    if result.returncode != 0:
        raise RuntimeError(f"vault: key '{key}' not read (rc={result.returncode})")
    return result.stdout.decode().strip()


def vault_key_exists(key: str) -> bool:
    """True when Keychain holds an item under `key`. Reads attributes only, never the secret;
    a timeout or any failure reads as absent."""
    try:
        result = subprocess.run(
            ["security", "find-generic-password", "-a", _ACCOUNT, "-s", key],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=_KEYCHAIN_READ_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


# Keys double as env-var names via the `env` verb / get_vault_key consumers, so
# every setter, the chat one too, holds them to env-var-safe naming.
_ENV_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _check_set(key: str, value: str) -> None:
    if not _ENV_KEY_RE.fullmatch(key or ""):
        raise ValueError(f"vault: invalid key name '{key}' (want [A-Za-z_][A-Za-z0-9_]*)")
    if not value:
        raise ValueError("vault: refusing to store an empty value")


def require_fits(key: str, value: str) -> None:
    """ValueRefused when `value` could not be written under `key`: asked before a value is overwritten that a
    caller may have to put back, since one saved by an older version can be longer than what is written now."""
    _add_line(_ACCOUNT, key, value)


def set_vault_key(key: str, value: str) -> Saved:
    """Store a secret in Keychain + manifest — the public, non-chat write path.

    Same storage as the `vault set` chat interception (`security
    add-generic-password -a sutando -s KEY -U`, given on stdin, + manifest
    registration), for callers that already hold the value programmatically (CLI
    `set` verb, desktop Settings' BYO-key entry). It replaces whatever is there;
    the returned `overtook` says another write landed while this one waited.
    Raises ValueError on an invalid key or empty value, else RuntimeError:
    nothing written (VaultBusy, LockUnavailable, IndexUnreadable, ValueRefused, NotWritten), StateUnknown, or
    IndexNotWritten when the Keychain holds the value but the index does not.
    """
    _check_set(key, value)
    return _store_in_keychain(key, value)


def _deregister_key(key: str) -> None:
    # Reverse of _register_key. Absent key is a no-op (no write), so a re-run
    # does not churn the file. Atomic write, same as _register_key.
    manifest = _read_manifest()
    if key not in manifest:
        return
    del manifest[key]
    path = _manifest_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(manifest, f, indent=2)
    os.replace(tmp, path)


_ERRSEC_ITEM_NOT_FOUND = 44  # errSecItemNotFound


def _delete_from_keychain(key: str) -> None:
    with writer_lock():
        _delete_from_keychain_locked(key)


def delete_unlisted_item(service: str) -> None:
    """Delete an item the names index does not list (a setup token), under the writer lock and read back. An
    absent one is success; NotWritten or StateUnknown when it may still be there."""
    with writer_lock():
        _delete_item(service)


def _delete_item(service: str) -> None:
    _keychain_write(["security", "delete-generic-password", "-a", _ACCOUNT, "-s", service],
                    service, "delete", lambda read: read is None)


def _delete_from_keychain_locked(key: str) -> None:
    # The entry goes only once the item reads back as absent; dropping it earlier strands a live secret.
    _delete_item(key)
    try:
        _deregister_key(key)
    except (OSError, ValueError, TypeError) as e:
        raise IndexNotWritten(f"{IndexNotWritten.CODE}: '{key}' is gone from the Keychain, but the names index could not "
                              f"be written ({type(e).__name__}); deleting it again repairs that") from None


def delete_vault_key(key: str) -> None:
    """Remove a secret from Keychain + manifest — the reverse of set_vault_key.

    Idempotent: deleting an absent key, or reconciling a half-state where only
    one of {Keychain item, manifest entry} survives, is SUCCESS, not an error —
    the desktop T2.8 teardown re-runs and must not fail on an already-gone key.
    Raises ValueError on an invalid key name (the same rule set_vault_key
    enforces — not loosened here), and RuntimeError when the Keychain delete
    fails for any reason other than the item already being absent.
    """
    if not _ENV_KEY_RE.fullmatch(key or ""):
        raise ValueError(f"vault: invalid key name '{key}' (want [A-Za-z_][A-Za-z0-9_]*)")
    _delete_from_keychain(key)


def intercept_vault_commands(text: str) -> InterceptResult:
    """Detect vault-set commands in `text`, store secrets, return sanitized text.

    Fail-closed: the plaintext secret is ALWAYS redacted from the returned text,
    even when the Keychain write fails. Failed keys are reported in result.failed
    so the bridge can notify the user without leaking the secret.
    """
    if not text:
        return InterceptResult(text=text, stored=[], failed=[])

    stored: list[str] = []
    failed: list[str] = []
    unsure: list[str] = []

    def _replacer(command: Command) -> str:
        key, value, is_quoted, shown = command.key, command.value, command.quoted, command.shown

        def _refused(answer: str) -> str:
            failed.append(shown)
            return ToTheEnd(f"vault set {shown} {answer}")

        if value is None:
            return _refused(grammar.UNREADABLE)
        def _failed(answer: str) -> str:
            # The form was accepted, so where the value ends is known: what follows stays.
            failed.append(shown)
            return f"vault set {shown} {answer}"

        if value == "":
            # Reject empty value — ambiguous and almost certainly a mistake.
            return _refused(grammar.EMPTY)
        if not _ENV_KEY_RE.fullmatch(key):
            return _refused(grammar.NOT_A_NAME)
        # A value nobody quoted must look like a secret to be stored. One that does not is removed all the
        # same: the scanner may have missed it.
        if not is_quoted:
            try:
                from secret_scanner import DETECT_SECRETS_ACTIVE, install_hint, scan_secrets
            except ImportError:
                DETECT_SECRETS_ACTIVE = False
                # No secret_scanner at all: the refusal must still name a repair for THIS interpreter.
                install_hint = lambda py: (f"run '{py} -m pip install detect-secrets' (add "  # noqa: E731
                                           f"--break-system-packages if PEP 668 blocks it)")
            # Capability gate: the guarded import loads even when degraded,
            # so an ImportError gate would skip this refusal (yixuan, #3103).
            if not DETECT_SECRETS_ACTIVE:
                # detect-secrets (the FP backstop) isn't installed. The vault-set
                # regex is DELIBERATELY loose — it matches `vault set K V` anywhere,
                # including mid-prose — and delegates false-positive rejection to
                # detect-secrets. Without it we can't tell a real secret from prose,
                # so storing unconditionally would store every "vault set X Y" mention
                # as junk AND redact legitimate text. Fail safe: refuse to store and
                # leave a SELF-DOCUMENTING placeholder in the task. The instruction
                # lives in the placeholder itself (co-located with the event) rather
                # than in always-loaded CLAUDE.md — zero permanent context cost, and
                # the agent reading the task sees exactly what to do. Quoted values
                # never reach here (is_quoted branch stores directly). No bridge-side
                # pip-install (env mutation in a message handler) and no separate task:
                # the refusal rides the normal task to core, channel context intact.
                print(
                    f"vault: detect-secrets not installed in {sys.executable} — refused "
                    f"unquoted `vault set {shown}` (can't validate). Quote the value to "
                    f"store immediately; see the task text for the install command.",
                    flush=True,
                )
                # The install hint must name THIS interpreter (sys.executable),
                # not a bare `python3`: the bridges are launched with whichever
                # interpreter had their client library (see the probes in
                # src/startup.sh), which is frequently NOT the `python3` first on
                # PATH. Installing into the wrong one leaves the refusal in place
                # and looks like the fix silently failed.
                #
                # The --break-system-packages fallback is required, not optional
                # noise: on a stock Homebrew/macOS python both `pip install` AND
                # `pip install --user` are refused by PEP 668, so the previous
                # bare `python3 -m pip install detect-secrets` could not succeed
                # on the most common Sutando host. Verified 2026-07-20.
                return _refused(f"{grammar.NO_SCANNER}{install_hint(sys.executable)}. Then tell the owner to send "
                                f"this command again (or quote the value next time). Never echo or ask for the value.]")
            if not scan_secrets(value):
                # A classifier miss is no proof of prose (#2074), so this fails closed.
                return _refused(grammar.UNRECOGNISED)
        try:
            _create_in_keychain(key, value)
            stored.append(key)
            return f"vault set {key} {grammar.STORED}"
        except NotCreated as e:
            return _failed(e.answer)
        except StateUnknown:
            unsure.append(shown)
            print(f"  [vault] not certain whether stored: {shown}", flush=True)
            return f"vault set {shown} {grammar.UNCERTAIN}"
        except IndexNotWritten:
            stored.append(key)
            return f"vault set {key} {grammar.STORED} {grammar.NOT_LISTED}"
        except ValueRefused as e:
            return _failed(f"{grammar.FAILED} {grammar.NOT_TAKEN}{e.reason}]")
        except (NotWritten, VaultBusy, LockUnavailable, IndexUnreadable):
            return _failed(f"{grammar.FAILED} {grammar.NOTHING_WRITTEN}")
        except Exception:  # noqa: BLE001 - whatever failed, the value never goes on
            return _failed(grammar.FAILED)

    def _handled(command: Command) -> str:
        try:
            return _replacer(command)
        except Exception:  # noqa: BLE001 - as above
            failed.append(command.shown)
            return ToTheEnd(f"vault set {command.shown} {grammar.UNREADABLE}")

    return InterceptResult(text=replace_commands(text, _handled), stored=stored, failed=failed, unsure=unsure)


def redact_vault_commands(text: str) -> str:
    """Scrub vault-set patterns from text WITHOUT touching the Keychain.

    Use for non-owner-tier messages: prevents secrets from landing in task files
    while ensuring the Keychain is never written by an untrusted sender. Delegates
    to the canonical vault_set_grammar implementation (single source) rather than reimplementing it here.
    """
    return _grammar_redact_vault_commands(text, placeholder=grammar.NOT_OWNER)
