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

A chat command only creates. A name that exists, or that one of Sutando's own services writes
(vault_reserved), is refused, and the text names the local command that replaces it.

Supported syntax (all case-insensitive):
    vault set KEY value
    vault set KEY "value with spaces"
    vault set KEY 'value with spaces'
    vault set KEY `value`         (backtick-quoted — backticks stripped)
    vault set KEY `value with spaces`  (backtick-quoted with spaces)

Multiple commands in one message are all intercepted in a single pass.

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
from vault_reserved import is_reserved
from vault_set_grammar import VAULT_SET_RE as _VAULT_SET_RE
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
# Grammar is canonical in vault_set_grammar.py, imported above as _VAULT_SET_RE — not
# redefined here. This file adds the storage half (Keychain, detect-secrets) on top.

# #2074: an unquoted value the FP guard doesn't recognize isn't proof of
# prose — it can be a real secret the classifier missed (a 32-char Discord
# client secret, a pa-/al-prefixed API key, ...). Used as a second signal
# alongside scan_secrets(): only treat the match as prose (leave it alone)
# when the key is a single plain lowercase-ASCII word; fail closed (redact +
# report failed) for every other key shape, so ordinary sentences that
# happen to match the loose regex still pass through untouched while any
# deliberately-named key gets the fail-closed treatment.
#
# This is an EXCLUSION test, not an inclusion list: "prose" = the key
# fullmatches `[a-z]+` and nothing else. Anything that isn't a single plain
# lowercase word — digits, underscores, dashes, uppercase letters, or ANY
# other punctuation (periods, slashes, colons, plus signs, @-signs, ...) —
# counts as a deliberate key. Enumerating "deliberate" characters instead
# (as the first version of this fix did) is an allowlist that will always
# miss some real-world key shape; enumerating "prose" is a much smaller,
# closed set (english words are just letters) so the exclusion is exhaustive
# by construction.
#
# PR #2052 review history:
# - qingyun-wu (2026-07-12, round 1): the original version only matched
#   SCREAMING_SNAKE_CASE (`^[A-Z][A-Z0-9_]{1,}$`), so `pr_triage_activity_secret`,
#   `PrTriageActivitySecret`, and `SOME-KEY` all still leaked.
# - qingyun-wu (2026-07-12, round 2): the round-1 fix's own docstring said
#   "deliberate = anything that isn't a single all-lowercase word," but the
#   regex (`[A-Z0-9_-]`, an inclusion list) didn't actually implement that —
#   lowercase keys with OTHER punctuation (`apikey.vault`, `apikey/vault`,
#   `user:id`, `token+name`, `@token`) still slipped through as "prose" and
#   leaked. This version finally matches the documented rule exactly: prose
#   is defined as the narrow case (plain lowercase word), everything else
#   fails closed.
_LOOKS_LIKE_PLAIN_LOWERCASE_WORD = re.compile(r"[a-z]+")


class InterceptResult(NamedTuple):
    text: str          # sanitized message text, safe to write to disk
    stored: list[str]  # keys successfully stored to Keychain
    failed: list[str]  # keys that could NOT be stored (secret still redacted)


_WRITER = threading.local()

_KEYCHAIN_READ_TIMEOUT_S = 5
# `security` can block on a Keychain unlock prompt; a write gives up after this, lock released.
_KEYCHAIN_WRITE_TIMEOUT_S = 15
# Above update_token's worst legitimate hold: two stores (a write, its read-back, the fingerprint
# key's read), that key made once (a write, its read-back), three reads.
_WRITER_LOCK_WAIT_S = 3 * _KEYCHAIN_WRITE_TIMEOUT_S + 8 * _KEYCHAIN_READ_TIMEOUT_S + 10
KEYCHAIN_TIMEOUT_CODE = "vault_keychain_timeout"
KEYCHAIN_STATE_UNKNOWN_CODE = "vault_keychain_state_unknown"
KEYCHAIN_UNREADABLE_CODE = "vault_keychain_unreadable"
INDEX_NOT_WRITTEN_CODE = "vault_index_not_written"
# The local command that replaces a secret, as run from the repo folder.
REPLACE_COMMAND = "python3 skills/secret-vault/secret-vault.py set"
OVERTOOK_NOTE = "another write of this key landed just before; this value replaced it"

# The index fingerprints' key: an item of its own, under an account no vault key can name.
_FINGERPRINT_ACCOUNT = "sutando-vault-index"
_FINGERPRINT_SERVICE = "fingerprint-key"
_FINGERPRINT_KEY_RE = re.compile(r"[0-9a-f]{64}")


class VaultBusy(RuntimeError):
    """Another vault writer held the writer lock past _WRITER_LOCK_WAIT_S; nothing was written."""

    CODE = "vault_busy"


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
    """A chat command's name may not be created; nothing was written. The reason names no secret."""

    def __init__(self, reason: str):
        super().__init__(f"vault_not_created: {reason}")
        self.reason = reason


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
    caller can hold it across a read, a write and a compare. Lock order:
    a caller holding connections.lock may take this; code holding this never takes connections.lock. A lock that cannot be taken is a RuntimeError, so the write
    fails; one still held by another writer after `wait_s` (default _WRITER_LOCK_WAIT_S) is VaultBusy."""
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
        raise RuntimeError(f"vault: writer lock unavailable ({type(e).__name__})") from None
    _WRITER.depth = 1
    try:
        yield
    finally:
        _WRITER.depth = 0
        _release(fds)


def _keychain_write(argv: list, key: str, verb: str, landed, stdin: str = "", account: str = _ACCOUNT):
    """Run a `security` write; on a timeout, read the key back: `landed(read)` True means the write
    took effect (the result is None), False means it did not (vault_keychain_timeout)."""
    try:
        return subprocess.run(argv, input=stdin.encode("utf-8"), capture_output=True,
                              timeout=_KEYCHAIN_WRITE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        pass
    try:
        took = landed(_lookup(account, key))
    except RuntimeError:
        took = None
    if took:
        return None
    if took is None:
        raise RuntimeError(f"{KEYCHAIN_STATE_UNKNOWN_CODE}: could not {verb} '{key}' — security gave no answer "
                           f"within {_KEYCHAIN_WRITE_TIMEOUT_S}s and reading it back failed; the manifest is "
                           "unchanged and the Keychain item may or may not hold the write") from None
    raise RuntimeError(f"{KEYCHAIN_TIMEOUT_CODE}: could not {verb} '{key}' — security gave no answer "
                       f"within {_KEYCHAIN_WRITE_TIMEOUT_S}s and reading it back shows it did not take "
                       "effect; nothing was changed") from None


def _entry(key: str) -> "dict | None":
    """The index entry of `key`, {} for one of an unexpected shape, None when there is none."""
    manifest = _read_manifest()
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


def _add_line(account: str, key: str, value: str) -> str:
    try:
        return keychain_stdin.add_line(key, account, value)
    except keychain_stdin.Refused as e:
        raise ValueRefused(str(e)) from None


def _fingerprint_key(make: bool) -> "str | None":
    """The key of the index's fingerprints, kept in the Keychain beside the secrets it fingerprints and
    made when absent if `make`. None when there is no usable one; RuntimeError when it cannot be read."""
    held = _lookup(_FINGERPRINT_ACCOUNT, _FINGERPRINT_SERVICE)
    if held is None and make:
        new = secrets.token_hex(32)
        result = _keychain_write(["security", "-i"], _FINGERPRINT_SERVICE, "store", lambda read: read == new,
                                 stdin=_add_line(_FINGERPRINT_ACCOUNT, _FINGERPRINT_SERVICE, new),
                                 account=_FINGERPRINT_ACCOUNT)
        held = new if result is None or result.returncode == 0 else None
    return held if held and _FINGERPRINT_KEY_RE.fullmatch(held) else None


def _fingerprint(fp_key: str, key: str, save_id: str, value: str) -> str:
    """Keyed, and bound to one save, so the index neither helps guess a value nor shows two are equal."""
    message = json.dumps([key, save_id, _as_read(value)]).encode("utf-8")
    return hmac.new(bytes.fromhex(fp_key), message, hashlib.sha256).hexdigest()


def _store_in_keychain(key: str, value: str) -> Saved:
    line = _add_line(_ACCOUNT, key, value)
    asked = _entry(key)
    with writer_lock():
        overtook = _entry(key) != asked
        return Saved(_store_in_keychain_locked(key, value, line), overtook)


def _create_in_keychain(key: str, value: str) -> None:
    """Store `key` only while the Keychain holds no such item; NotCreated when it does or it is reserved."""
    line = _add_line(_ACCOUNT, key, value)
    replace = f"replacing it is done with `{REPLACE_COMMAND} {key}`, run in the Sutando folder on the computer"
    if is_reserved(key):
        raise NotCreated(f"{key} is reserved for a secret Sutando itself keeps; {replace}")
    with writer_lock():
        if _item_present(key):
            raise NotCreated(f"{key} already exists and was left as it was; {replace}")
        _store_in_keychain_locked(key, value, line)


def _item_present(key: str) -> bool:
    """Whether the Keychain holds an item under `key`, its secret not read; RuntimeError when it cannot say."""
    try:
        result = subprocess.run(["security", "find-generic-password", "-a", _ACCOUNT, "-s", key],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=_KEYCHAIN_READ_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{KEYCHAIN_UNREADABLE_CODE}: no answer on whether '{key}' exists; nothing was written") from None
    if result.returncode not in (0, _ERRSEC_ITEM_NOT_FOUND):
        raise RuntimeError(f"{KEYCHAIN_UNREADABLE_CODE}: could not tell whether '{key}' exists; nothing was written")
    return result.returncode == 0


def _store_in_keychain_locked(key: str, value: str, line: str) -> str:
    result = _keychain_write(["security", "-i"], key, "store",
                             lambda read: read is not None and _as_read(read) == _as_read(value), stdin=line)
    if result is not None and result.returncode != 0:
        raise RuntimeError(
            f"vault: failed to store '{key}': "
            f"{result.stderr.decode(errors='replace').replace(value, '[value]').strip()}"
        )
    save_id = secrets.token_hex(16)
    try:
        fp_key = _fingerprint_key(make=True)
    except (RuntimeError, OSError):
        fp_key = None  # the save stands; without a fingerprint replace_if refuses it
    try:
        _register_key(key, save_id, _fingerprint(fp_key, key, save_id, value) if fp_key else None)
    except OSError as e:
        raise RuntimeError(f"{INDEX_NOT_WRITTEN_CODE}: the Keychain holds the new value of '{key}', but the "
                           f"index could not be written ({type(e).__name__})") from None
    return save_id


def replace_if(name: str, expected_id: str, new_value: str) -> str:
    """Replace the secret under `name` only while it is still the save `expected_id` names: the index
    entry has that id and the Keychain holds what that save wrote. Returns the new save's id.

    Nothing was written on ValueError, VaultBusy, ValueRefused, vault_keychain_unreadable, and
    VaultChanged (also raised when the entry has no id or no fingerprint to tell by). The store's own
    failures are set_vault_key's, vault_keychain_state_unknown among them. vault_index_not_written
    means the Keychain DOES hold the new value but its id was not recorded.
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
    except (RuntimeError, OSError):
        raise RuntimeError(f"{KEYCHAIN_UNREADABLE_CODE}: the Keychain could not be read to check '{name}'; "
                           "nothing was written") from None
    if not (isinstance(fingerprint, str) and fp_key):
        raise changed("cannot be compared with what its last save wrote")
    if held is None or not hmac.compare_digest(_fingerprint(fp_key, name, save_id, held).encode(),
                                               fingerprint.encode("utf-8", "replace")):
        raise changed("was changed by a writer this index does not know of")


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
# the public setter holds them to env-var-safe naming (the chat-interception
# path has its own, looser matching + FP guards above).
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _check_set(key: str, value: str) -> None:
    if not _ENV_KEY_RE.match(key or ""):
        raise ValueError(f"vault: invalid key name '{key}' (want [A-Za-z_][A-Za-z0-9_]*)")
    if not value:
        raise ValueError("vault: refusing to store an empty value")


def set_vault_key(key: str, value: str) -> Saved:
    """Store a secret in Keychain + manifest — the public, non-chat write path.

    Same storage as the `vault set` chat interception (`security
    add-generic-password -a sutando -s KEY -U`, given on stdin, + manifest
    registration), for callers that already hold the value programmatically (CLI
    `set` verb, desktop Settings' BYO-key entry). It replaces whatever is there;
    the returned `overtook` says another write landed while this one waited.
    Raises ValueError on an invalid key or empty value; RuntimeError when the
    Keychain write fails or the value cannot be handed over (ValueRefused).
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


def _delete_from_keychain_locked(key: str) -> None:
    # rc 44 is errSecItemNotFound — already gone, so the manifest drop proceeds.
    # Any other non-zero may leave the item LIVE; dropping it then strands a secret.
    result = _keychain_write(["security", "delete-generic-password", "-a", _ACCOUNT, "-s", key],
                             key, "delete", lambda read: read is None)
    if result is not None and result.returncode not in (0, _ERRSEC_ITEM_NOT_FOUND):
        raise RuntimeError(
            f"vault: failed to delete '{key}' from Keychain "
            f"(rc={result.returncode}); manifest entry kept so the secret is not stranded"
        )
    _deregister_key(key)


def delete_vault_key(key: str) -> None:
    """Remove a secret from Keychain + manifest — the reverse of set_vault_key.

    Idempotent: deleting an absent key, or reconciling a half-state where only
    one of {Keychain item, manifest entry} survives, is SUCCESS, not an error —
    the desktop T2.8 teardown re-runs and must not fail on an already-gone key.
    Raises ValueError on an invalid key name (the same rule set_vault_key
    enforces — not loosened here), and RuntimeError when the Keychain delete
    fails for any reason other than the item already being absent.
    """
    if not _ENV_KEY_RE.match(key or ""):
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

    def _replacer(m: re.Match) -> str:
        key = m.group(1)
        # Groups 2/3/4/5: double-quoted / single-quoted / backtick / bare token.
        value = next(
            (g for g in (m.group(2), m.group(3), m.group(4), m.group(5)) if g is not None),
            "",
        )
        if not value:
            # Reject empty value — ambiguous and almost certainly a mistake.
            failed.append(key)
            return f"vault set {key} [VAULT-EMPTY-VALUE]"
        # FP guard: validate the VALUE field is actually a known secret pattern
        # via detect-secrets. Genuine prose matches like "the vault set command
        # works fine" (key="command", value="works") are left alone — see the
        # _LOOKS_LIKE_PLAIN_LOWERCASE_WORD check below for why "not a known
        # secret" alone no longer means "assume prose" (#2074). Quoted values bypass the guard
        # entirely (user explicitly delimited the value).
        is_quoted = m.group(2) is not None or m.group(3) is not None or m.group(4) is not None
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
                    f"unquoted `vault set {key}` (can't validate). Quote the value to "
                    f"store immediately; see the task text for the install command.",
                    flush=True,
                )
                failed.append(key)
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
                return (
                    f"vault set {key} [vault: REFUSED — detect-secrets not installed, "
                    f"can't validate an unquoted value. AGENT: {install_hint(sys.executable)}. "
                    f"Then tell the owner to re-send this vault set (or quote the value next "
                    f"time). Never echo or ask for the value.]"
                )
            if not scan_secrets(value):
                if _LOOKS_LIKE_PLAIN_LOWERCASE_WORD.fullmatch(key):
                    # Key is nothing but a plain lowercase word (no digits,
                    # underscores, dashes, uppercase, or other punctuation) —
                    # this is almost certainly prose ("the vault set command
                    # works fine" → key="command"), not a real command. Leave
                    # it alone; redacting it would mangle ordinary sentences.
                    # NOTE: this is a .fullmatch() exclusion test ("is the
                    # WHOLE key just a lowercase word?"), not a .search() for
                    # qualifying characters — the earlier version enumerated
                    # "deliberate" characters (digit/underscore/dash/upper)
                    # and missed lowercase-with-other-punctuation keys like
                    # "apikey.vault" or "user:id", which still leaked.
                    return m.group(0)
                # Key is NOT a plain lowercase word (SCREAMING_SNAKE_CASE,
                # lowercase snake_case, camelCase, PascalCase, dash-separated,
                # or any other punctuation-containing shape) but the value
                # wasn't recognized as a known secret shape. That's a classifier
                # miss, not proof of prose — issue #2074: a real Discord
                # client secret and pa-/al-prefixed API keys both slipped
                # through here as unrecognized-therefore-untouched, leaking
                # plaintext to disk (same root cause #2052 hit for bare
                # UUIDs, fixed by widening recognition — but recognition can
                # never be exhaustive, so THIS branch must fail closed too).
                # Never store an unvalidated value; redact and surface it so
                # the owner can resend quoted (which bypasses the guard
                # entirely) to store it for real.
                failed.append(key)
                return (
                    f"vault set {key} [vault: value not recognized as a secret, so it was "
                    f"NOT STORED **and the text you sent has been discarded** — nothing was "
                    f"kept anywhere, so you will need the value again. Resend it QUOTED: "
                    f"vault set {key} \"value\" — quoting skips this classifier and "
                    f"ATTEMPTS storage; you are stored only if the reply says "
                    f"[STORED-IN-KEYCHAIN].]"
                )
        try:
            _create_in_keychain(key, value)
            stored.append(key)
            return f"vault set {key} [STORED-IN-KEYCHAIN]"
        except NotCreated as e:
            failed.append(key)
            return (f"vault set {key} [VAULT-NOT-STORED] [vault: {e.reason}. AGENT: tell the owner this in one "
                    f"plain sentence with the command; never ask for the value here.]")
        except ValueRefused as e:
            failed.append(key)
            return f"vault set {key} [VAULT-STORE-FAILED] [vault: not stored, {e.reason}]"
        except RuntimeError:
            # Store failed — redact anyway so plaintext never reaches disk.
            failed.append(key)
            return f"vault set {key} [VAULT-STORE-FAILED]"

    sanitized = _VAULT_SET_RE.sub(_replacer, text)
    return InterceptResult(text=sanitized, stored=stored, failed=failed)


def redact_vault_commands(text: str) -> str:
    """Scrub vault-set patterns from text WITHOUT touching the Keychain.

    Use for non-owner-tier messages: prevents secrets from landing in task files
    while ensuring the Keychain is never written by an untrusted sender. Delegates
    to the canonical vault_set_grammar implementation (single source, see the
    module-level note above _VAULT_SET_RE) rather than reimplementing it here.
    """
    return _grammar_redact_vault_commands(text, placeholder="[vault: non-owner tier — ignored]")
