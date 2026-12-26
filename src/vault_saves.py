"""Vault saves and removals that carry a request id, and what became of one whose answer was lost.

`current`, `save`, `remove` and `check` each answer (exit code, word, reason): the word is for the caller, the
reason for a log; neither holds a value. The command line over them is skills/secret-vault/secret-vault.py.

`expect` is the id `current` gave, or NONE. Two things are kept in `saves.json` beside the index, never in it:

- unsettled requests: before a Keychain write, on disk first: the request's id, the new value's fingerprint and
  the index entry that stood. The next call for that name settles what an interrupted one left.
- marks: the id and fingerprint a name goes by, for as long as its index entry stays the one the mark was made
  over. `current` marks what the index does not describe, an item it does not list included. It never writes the
  index, so asking about a name neither lists nor unlists it.

A request is closed once `check` answered it with a definite no, or once its save came out as saved: it can no
longer be carried out, also not by a process that is still waiting for the lock. Closed ids are kept for CLOSED_KEEP_S and none is dropped earlier.

A `security` write holds the writer lock for as long as it runs, so whoever gets the lock reads what stays.
"""
from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import time
from typing import NamedTuple

import keychain_status
import vault_intercept as vault
from keychain_stdin import Refused, add_line

CONTRACT = "1"
NONE = "none"
SAVED, UNCHANGED, ABSENT, NEWER = "saved", "unchanged", "absent", "newer"
UNKNOWN, CLOSED, DAMAGED, LOCKED = "unknown", "closed", "damaged", "locked"
OK, MISUSE, MOVED, NOT_DONE, UNSURE, IS_CLOSED, IS_DAMAGED, IS_LOCKED = 0, 2, 10, 11, 12, 13, 14, 15

ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{15,63}")
LOCK_WAIT_S = 45
CLOSED_KEEP_S = 86400
# At the first count new requests are refused; `check` may still close ids up to the second.
CLOSED_FULL, CLOSED_MAX = 2000, 2500
# Why an id is closed: a definite no, a save that came out as saved, or an outcome nobody can tell any more.
ANSWERED, USED, LOST = "answered", "used", "lost"


class Answer(NamedTuple):
    code: int
    word: str = ""
    reason: str = ""


class Undecided(Exception):
    """What is there cannot be read or compared now."""


class Locked(Undecided):
    """The keychain is locked: nothing was read and nothing tried."""

    def __init__(self):
        super().__init__("the keychain is locked")


class Damaged(Exception):
    """The index or saves.json is not what this module or the index's writer writes; it is left as it is."""


def _saves_path() -> str:
    return os.path.join(os.path.dirname(vault._manifest_path()), "saves.json")


def _read_json(path: str) -> "dict | None":
    """The object in `path`, None when there is no file."""
    name = os.path.basename(path)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise Undecided(f"{name} cannot be read ({type(e).__name__})") from None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise Damaged(f"{name} is damaged")
    return data


def _entry(key: str) -> "dict | None":
    """vault's own entry, but never of a damaged index: that one reads as empty there."""
    for path in (vault._manifest_path(), vault._LEGACY_MANIFEST_PATH):
        if _read_json(path) is not None:
            break
    return vault._entry(key)


class Saves:
    """saves.json: `unsettled` {name: {id, fingerprint, entry}}, `marks` (the same shape) and `closed`
    {name: {id: [when, ANSWERED, USED or LOST]}}. Used under the writer lock only."""

    def __init__(self):
        self.path = _saves_path()
        data = _read_json(self.path) or {}
        self.unsettled, self.marks, closed = (data.get(k, {}) for k in ("unsettled", "marks", "closed"))
        try:
            for record in (*self.unsettled.values(), *self.marks.values()):
                if not {"id", "fingerprint", "entry"} <= set(record):
                    raise KeyError
            now = time.time()
            kept = {name: {i: [when, why] for i, (when, why) in ids.items() if now - when < CLOSED_KEEP_S}
                    for name, ids in closed.items()}
        except (AttributeError, TypeError, ValueError, KeyError):
            raise Damaged("saves.json is damaged") from None
        self.closed = {name: ids for name, ids in kept.items() if ids}

    def write(self) -> None:
        """Whole, and on disk before this returns: a Keychain write must never outlive its record."""
        folder, tmp = os.path.dirname(self.path), self.path + ".tmp"
        try:
            os.makedirs(folder, exist_ok=True)
            with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
                json.dump({"unsettled": self.unsettled, "marks": self.marks, "closed": self.closed}, f, indent=1)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            fd = os.open(folder, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError as e:
            raise Undecided(f"saves.json could not be written ({type(e).__name__})") from None

    def full(self, at: int) -> bool:
        return sum(len(ids) for ids in self.closed.values()) >= at

    def why_closed(self, key: str, save_id: str) -> "str | None":
        return self.closed.get(key, {}).get(save_id, [0, None])[1]

    def close(self, key: str, save_id: str, why: str) -> None:
        known = self.why_closed(key, save_id)
        if known and why != LOST:
            return
        if not known and self.full(CLOSED_MAX):
            raise Undecided("the list of closed requests is full")
        self.closed.setdefault(key, {})[save_id] = [time.time(), why]


def _same(a, b) -> bool:
    return isinstance(a, str) and isinstance(b, str) and hmac.compare_digest(a.encode(), b.encode())


def _same_key(a: str, b: str) -> bool:
    """Whether two of vault's fingerprints were made with one key: the part before the dot names it."""
    return a.partition(".")[0] == b.partition(".")[0]


class Name:
    """One name as the Keychain, the index and saves.json hold it, read under the writer lock."""

    def __init__(self, key: str):
        self.key = key
        self.saves = Saves()
        self.look()

    def look(self) -> None:
        self.entry = _entry(self.key)
        if keychain_status.locked():
            raise Locked
        try:
            self.value, self.fp_key = vault.lookup_vault_key(self.key), vault._fingerprint_key(make=False)
        except RuntimeError:
            raise Undecided("the Keychain could not be read") from None

    def need_fp_key(self) -> None:
        """A fingerprint key, made when the Keychain has none."""
        if not self.fp_key:
            try:
                self.fp_key = vault._fingerprint_key(make=True)
            except RuntimeError:
                pass
        if not self.fp_key:
            raise Undecided("there is no fingerprint key")

    def fingerprint(self, save_id: str, value: str) -> str:
        return vault._fingerprint(self.fp_key, self.key, save_id, value)

    @property
    def mark(self) -> dict:
        """What the name goes by: its mark while the index entry is the one it was made over, else that entry."""
        mark = self.saves.marks.get(self.key)
        if mark and mark["entry"] == self.entry:
            return mark
        save_id = (self.entry or {}).get("save_id")
        return {"id": save_id if isinstance(save_id, str) and ID_RE.fullmatch(save_id) else "",
                "fingerprint": (self.entry or {}).get("fingerprint")}

    @property
    def id(self) -> str:
        return self.mark["id"]

    def set_mark(self, save_id: str, fingerprint: str) -> None:
        self.saves.marks[self.key] = {"id": save_id, "fingerprint": fingerprint, "entry": self.entry}

    def holds_its_save(self) -> bool:
        """Whether the Keychain holds what the name goes by; Undecided when that cannot be compared."""
        mark = self.mark
        if self.value is None:
            return False
        if not self.fp_key or not mark["id"] or not isinstance(mark["fingerprint"], str):
            raise Undecided("there is no fingerprint to compare with")
        now = self.fingerprint(mark["id"], self.value)
        if not _same_key(now, mark["fingerprint"]):
            raise Undecided("the fingerprint key was made again")
        return _same(now, mark["fingerprint"])

    def settle(self, give_up: bool = False) -> None:
        """Finish or drop what an interrupted save left. With the fingerprint key it was recorded with gone, nothing
        can ever tell: Undecided, or with `give_up` its id is closed as lost and the record dropped."""
        record = self.saves.unsettled.get(self.key)
        if record is None:
            return
        save_id, new = record["id"], record["fingerprint"]
        landed = (self.entry or {}).get("save_id") == save_id
        if landed:
            pass
        elif self.entry == record["entry"]:
            if not self.fp_key or not _same_key(self.fingerprint(save_id, ""), new):
                if not give_up:
                    raise Undecided("the fingerprint key was made again")
                self.saves.close(self.key, save_id, LOST)
            else:
                landed = self.value is not None and _same(self.fingerprint(save_id, self.value), new)
        if landed:
            self.set_mark(save_id, new)
            self.saves.close(self.key, save_id, USED)
        elif self.entry != record["entry"]:     # another save or a removal came since, whether this one landed or not
            self.saves.close(self.key, save_id, ANSWERED)
        del self.saves.unsettled[self.key]
        self.saves.write()

    def moved(self, expect: str) -> "Answer | None":
        """The refusal when the name is no longer as `expect` says; None when it is."""
        if self.value is None:
            return None if expect == NONE else Answer(MOVED, ABSENT, "nothing is there any more")
        if expect == NONE or self.id != expect or not self.holds_its_save():
            return Answer(MOVED, NEWER, "something else is there now")
        return None

    def list_save(self) -> None:
        """The index names the save that stands, when the one that made it did not get that far."""
        mark = self.mark
        if (self.entry or {}).get("save_id") == mark["id"]:
            return
        try:
            vault._register_key(self.key, mark["id"], mark["fingerprint"])
        except OSError as e:
            raise Undecided(f"the index could not be written ({type(e).__name__})") from None
        self.entry = _entry(self.key)
        self.set_mark(mark["id"], mark["fingerprint"])
        self.saves.write()

    def unlist(self) -> Answer:
        """Nothing is there: the name leaves the index too."""
        try:
            vault._deregister_key(self.key)
        except OSError as e:
            return Answer(OK, ABSENT, f"the index still lists it ({type(e).__name__})")
        self.entry = None
        if self.saves.marks.pop(self.key, None):
            self.saves.write()
        return Answer(OK, ABSENT)


def _misuse(key: str, *ids: str) -> "Answer | None":
    if not vault._ENV_KEY_RE.fullmatch(key or ""):
        return Answer(MISUSE, "", "not a key name")
    if not all(ID_RE.fullmatch(i or "") for i in ids):
        return Answer(MISUSE, "", "not an id")
    return None


def _request(key: str, save_id: str, expect: str) -> "Answer | None":
    return _misuse(key, save_id, *([] if expect == NONE else [expect]))


def _reason(e: Exception) -> str:
    return str(e) if isinstance(e, (Undecided, Damaged)) else f"the vault cannot be used now ({type(e).__name__})"


def _locked(refused: Answer, act) -> Answer:
    """`act()` under the writer lock; `refused`, with the reason, when the lock is not free in time or nothing can
    be told."""
    try:
        if keychain_status.locked():        # before waiting for the lock, and again in Name.look and at the write
            raise Locked
        with vault.writer_lock(LOCK_WAIT_S):
            return act()
    except Damaged as e:
        return Answer(IS_DAMAGED, DAMAGED, str(e))
    except Locked as e:
        return Answer(IS_LOCKED, LOCKED, str(e))
    except Undecided as e:
        return refused._replace(reason=str(e))
    except vault.VaultBusy:
        return refused._replace(reason="the writer lock is not free")
    except (RuntimeError, OSError) as e:
        return refused._replace(reason=_reason(e))


def current(key: str) -> Answer:
    """What the name holds now, as an id to pass as `expect`."""
    if (bad := _misuse(key)) is not None:
        return bad

    def act() -> Answer:
        name = Name(key)
        name.settle(give_up=True)
        if name.value is None:
            return Answer(OK, NONE)
        name.need_fp_key()
        try:
            described = name.holds_its_save()
        except Undecided:
            described = False
            if name.id:                 # its value may still stand: `check` must not call it replaced
                name.saves.close(key, name.id, LOST)
        if not described:
            save_id = secrets.token_hex(16)
            name.set_mark(save_id, name.fingerprint(save_id, name.value))
            name.saves.write()
        return Answer(OK, name.id)
    return _locked(Answer(NOT_DONE), act)


def _refused(name: Name, save_id: str, expect: str) -> "Answer | None":
    """Why the request may not go on, for a save and a removal alike."""
    if (moved := name.moved(expect)) is not None:
        return moved
    if name.saves.full(CLOSED_FULL):
        return Answer(NOT_DONE, "", "the list of closed requests is full; it empties within a day")
    return None


CLOSED_ALREADY = Answer(IS_CLOSED, CLOSED, "this request was already answered")


def save(key: str, save_id: str, expect: str, value: str) -> Answer:
    if (bad := _request(key, save_id, expect)) is not None:
        return bad
    if not value:
        return Answer(MISUSE, "", "an empty value")
    try:
        line = add_line(key, vault._ACCOUNT, value)
    except Refused as e:
        return Answer(MISUSE, "", str(e).split(" (", 1)[0])       # without the sizes: no command here tells a length
    other_value = Answer(MISUSE, "", "this id was used with another value")

    def act() -> Answer:
        if Saves().why_closed(key, save_id) in (ANSWERED, LOST):
            return CLOSED_ALREADY
        name = Name(key)
        name.need_fp_key()
        new = name.fingerprint(save_id, value)
        record = name.saves.unsettled.get(key)
        if record and record["id"] == save_id and _same_key(record["fingerprint"], new) and not _same(
                record["fingerprint"], new):
            return other_value
        name.settle()
        if name.id == save_id:
            if name.value is None or not name.holds_its_save():
                return CLOSED_ALREADY   # saved, and removed or changed since
            if not _same(name.mark["fingerprint"], new):
                return other_value
            name.list_save()
            return Answer(OK, SAVED)
        if name.saves.why_closed(key, save_id):
            return CLOSED_ALREADY       # it was saved once, and the name goes by something else now
        if (refused := _refused(name, save_id, expect)) is not None:
            return refused
        name.saves.unsettled[key] = {"id": save_id, "fingerprint": new, "entry": name.entry}
        name.saves.write()
        why = ""
        try:
            vault._store_in_keychain_locked(key, value, line, save_id)
        except vault.KeychainLocked:
            del name.saves.unsettled[key]
            name.saves.write()
            raise Locked from None
        except (RuntimeError, OSError) as e:
            why = f" ({str(e).split(':', 1)[0]})"
        try:                            # by what is there now, not by what the write said
            name.look()
            name.settle()
            if name.id == save_id and name.holds_its_save():
                name.list_save()
                return Answer(OK, SAVED)
            if name.moved(expect) is None:
                return Answer(NOT_DONE, "", "the Keychain did not take it" + why)
            name.saves.close(key, save_id, ANSWERED)
            name.saves.write()
        except (Undecided, Damaged, RuntimeError, OSError) as e:
            return Answer(UNSURE, UNKNOWN, _reason(e))
        return Answer(UNSURE, UNKNOWN, f"{'nothing' if name.value is None else 'something else'} is there after the write")
    return _locked(Answer(NOT_DONE), act)


def remove(key: str, save_id: str, expect: str) -> Answer:
    if (bad := _request(key, save_id, expect)) is not None:
        return bad

    def act() -> Answer:
        if Saves().why_closed(key, save_id):
            return CLOSED_ALREADY
        name = Name(key)
        name.settle()
        if name.value is None:
            return name.unlist()
        if (refused := _refused(name, save_id, expect)) is not None:
            return refused
        try:
            vault._delete_from_keychain_locked(key)
        except vault.KeychainLocked:
            raise Locked from None
        except (RuntimeError, OSError):
            pass                        # what is there now says how it came out
        try:
            name.look()
            if name.value is None:
                return name.unlist()
            if name.moved(expect) is None:
                return Answer(NOT_DONE, "", "the Keychain did not remove it")
        except (Undecided, Damaged, RuntimeError, OSError) as e:
            return Answer(UNSURE, UNKNOWN, _reason(e))
        return Answer(UNSURE, UNKNOWN, "something else is there after the removal")
    return _locked(Answer(NOT_DONE), act)


def open_request(key: str) -> str:
    """For a plain delete, before it, under the writer lock: the id of a request for `key` nobody settled yet, settled
    now if it can be; '' when there is none. Nothing here stops the delete."""
    try:
        record = Saves().unsettled.get(key)
        if record is None:
            return ""
    except (Undecided, Damaged):
        return ""
    try:
        Name(key).settle()
    except (Undecided, Damaged, RuntimeError, OSError):
        pass                            # it stays open until the delete has happened
    return record["id"]


def close_request(key: str, save_id: str) -> None:
    """After that delete: whether the request landed or not, a second copy of it must not store the value again."""
    if not save_id:
        return
    try:
        saves = Saves()
        saves.close(key, save_id, ANSWERED)
        if (saves.unsettled.get(key) or {}).get("id") == save_id:
            del saves.unsettled[key]
        saves.write()
    except (Undecided, Damaged):
        pass                            # the value is gone all the same


def check(key: str, save_id: str, expect: str) -> Answer:
    if (bad := _request(key, save_id, expect)) is not None:
        return bad

    def act() -> Answer:
        if Saves().why_closed(key, save_id) == LOST:
            raise Undecided("what became of it could not be told when the name was used again")
        name = Name(key)
        name.settle()
        if name.value is None:
            word = name.unlist().word
        elif name.id == save_id and name.holds_its_save():
            name.list_save()
            return Answer(OK, SAVED)
        else:
            word = UNCHANGED if name.moved(expect) is None else NEWER
        name.saves.close(key, save_id, ANSWERED)
        name.saves.write()
        return Answer(OK, word)
    return _locked(Answer(OK, UNKNOWN), act)
