#!/usr/bin/env python3
"""Vault requests with an id: `current`, `set`, `remove` and `check` of skills/secret-vault/secret-vault.py.

Each step is the command line in a process of its own over the stand-in `security` of _helpers/fake_security.py,
in temp folders with made-up values. No real Keychain is opened.

Run: python3 tests/vault-saves.test.py
"""

from _helpers.hermetic_env import isolate_os_environ, isolated_child_env

isolate_os_environ()

import contextlib
import importlib.util
import io
import json
import os
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("vault_replace_if_tests", REPO / "tests" / "vault-replace-if.test.py")
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
Box, vault, fake_security, KEY = _mod.Box, _mod.vault, _mod.fake_security, _mod.KEY

import keychain_status
import vault_saves
import vault_set_grammar as grammar

CLI = REPO / "skills" / "secret-vault" / "secret-vault.py"
A, B, C = ("request-" + c * 12 for c in "abc")
OLD, NEW, THIRD = "made-up-old", "made-up-new", "made-up-third"

# The command line with one thing changed first: `stop` ends the process as a power cut would, `lock` says it is
# about to wait for the writer lock and goes on when a line arrives.
CHANGED = """
import os, runpy, signal, sys
sys.path.insert(0, sys.argv[1])
import vault_intercept as v, vault_saves as s
how, sys.argv = sys.argv[2], sys.argv[3:]
def stop(*a, **k):
    os.kill(os.getpid(), signal.SIGKILL)
real = v._store_in_keychain_locked if how == "after-index" else v._take_writer_locks
if how == "before-record":
    s.Saves.write = stop
elif how == "before-keychain":
    v._store_in_keychain_locked = stop
elif how == "before-index":
    v._register_key = stop
elif how == "after-index":
    v._store_in_keychain_locked = lambda *a: (real(*a), stop())
elif how == "after-delete":
    v._deregister_key = stop
elif how == "lock":
    def take(wait_s):
        value = sys.stdin
        print("at the lock", flush=True)
        os.read(int(os.environ["GO"]), 1)
        return real(wait_s)
    v._take_writer_locks = take
runpy.run_path(sys.argv[0], run_name="__main__")
"""


class Requests(Box):
    def start(self, *args, value=None, how="", ws="ws-a", go=None):
        env = isolated_child_env(**dict(self.env, SUTANDO_WORKSPACE=str(self.box / ws)))
        argv = [sys.executable, str(CLI), *args]
        if how:
            argv = [sys.executable, "-c", CHANGED, str(REPO / "src"), how, str(CLI), *args]
        if go is not None:
            env["GO"] = str(go)
        p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             env=env, pass_fds=() if go is None else (go,))
        p.stdin.write(value or "")
        p.stdin.close()
        p.stdin = None
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.wait(), p.stdout.close(), p.stderr.close()))
        return p

    def end(self, p):
        out, err = p.communicate(timeout=40)
        for text in (out, err, *(f.read_text() for f in self.index.parent.glob("*.json") if f.is_file())):
            for value in (OLD, NEW, THIRD):
                self.assertNotIn(value, text)
        self.said = err
        return p.returncode, out

    def cli(self, *args, **kw):
        return self.end(self.start(*args, **kw))

    def request(self, verb, save_id, expect, **kw):
        return self.start(verb, KEY, "--save-id", save_id, "--expect", expect, **kw)

    def ask(self, verb, save_id, expect, **kw):
        rc, out = self.end(self.request(verb, save_id, expect, **kw))
        self.assertIn(out.count("\n"), (0, 1))
        return rc, out.strip()

    def now(self):
        rc, out = self.cli("current", KEY)
        self.assertEqual(rc, 0, self.said)
        version, expect = out.split()
        self.assertEqual(version, "1")
        return expect

    def saves(self):
        return json.loads((self.index.parent / "saves.json").read_text())

    def names(self):
        return sorted(json.loads(self.index.read_text())) if self.index.exists() else []

    def by_hand(self, value, account="sutando", key=KEY):
        fake_security.item(self.store, account, key).write_text(value)

    def heal(self, *names):
        for name in names:
            (self.store / name).unlink()


class Commands(Requests):
    def test_the_version_alone_touches_nothing(self):
        self.assertEqual(self.cli("current"), (0, "1\n"))
        self.assertEqual((self.index.parent.exists(), (self.store / "argv.log").exists()), (False, False))

    def test_a_new_name_is_saved_replaced_and_removed(self):
        self.assertEqual(self.now(), "none")
        self.assertEqual(self.ask("set", A, "none", value=OLD + "\n"), (0, "saved"))
        self.assertEqual((self.held(), self.now(), self.entry()["save_id"]), (OLD, A, A))
        self.assertEqual(self.ask("check", A, "none"), (0, "saved"))
        self.assertEqual(self.ask("set", B, A, value=NEW), (0, "saved"))
        self.assertEqual((self.held(), self.now()), (NEW, B))
        self.assertEqual(self.ask("remove", C, B), (0, "absent"))
        self.assertEqual((self.held(), self.names(), self.now()), (None, [], "none"))
        self.assertEqual(self.ask("check", C, B), (0, "absent"))
        self.assertEqual(self.ask("remove", "request-again-0001", B), (0, "absent"), "what was asked for is so")

    def test_only_while_the_name_is_as_seen(self):
        self.ask("set", A, "none", value=OLD)
        self.assertEqual(self.ask("set", B, "none", value=NEW), (10, "newer"))
        self.assertEqual(self.ask("set", B, C, value=NEW), (10, "newer"))
        self.assertEqual(self.ask("remove", B, C), (10, "newer"))
        self.by_hand(THIRD)
        self.assertEqual(self.ask("set", B, A, value=NEW), (10, "newer"))
        self.assertEqual(self.ask("remove", B, A), (10, "newer"))
        self.assertEqual(self.held(), THIRD)
        fake_security.item(self.store, "sutando", KEY).unlink()
        self.assertEqual(self.ask("set", B, A, value=NEW), (10, "absent"))
        self.assertIsNone(self.held())

    def test_wrong_use_writes_nothing(self):
        for args, value in ((("set", KEY, "--save-id", A), NEW), (("set", KEY, "--expect", "none"), NEW),
                            (("set", KEY, "--save-id", "short", "--expect", "none"), NEW),
                            (("set", KEY, "--save-id", A, "--expect", "unmarked"), NEW),
                            (("set", "NOT-A-NAME", "--save-id", A, "--expect", "none"), NEW),
                            (("set", KEY, "--save-id", A, "--expect", "none"), ""),
                            (("set", KEY, "--save-id", A, "--expect", "none"), "x" * 5000),
                            (("remove", KEY), None), (("check", KEY, "--save-id", A, "--save-id", B), None),
                            (("remove", KEY, "--save-id", A, "--expect", ""), None),
                            (("check", KEY, "--save-id", A + "\n", "--expect", "none"), None),
                            (("check",), None), (("current", KEY, "more"), None), (("current", "NOT-A-NAME"), None)):
            with self.subTest(args=args):
                self.assertEqual(self.cli(*args, value=value), (2, ""))
        self.assertIsNone(self.held())

    def test_a_value_that_is_too_long_is_refused_without_its_length(self):
        self.assertEqual(self.ask("set", A, "none", value="x" * 5000), (2, ""))
        self.assertIn("too large", self.said)
        self.assertNotRegex(self.said, r"[0-9]")

    def test_the_file_of_requests_is_for_its_owner_only(self):
        self.ask("set", A, "none", value=OLD)
        self.assertEqual((self.index.parent / "saves.json").stat().st_mode & 0o777, 0o600)

    def test_the_commands_without_options_stay_and_delete_takes_one_name(self):
        self.assertEqual(self.cli("set", KEY, value=OLD), (0, f"stored '{KEY}'\n"))
        for more in (("--expect", C), ("more",)):
            self.assertEqual(self.cli("delete", KEY, *more), (1, ""))
            self.assertIn("nothing was deleted", self.said)
        self.assertEqual(self.cli("set", KEY, "more", value=NEW), (1, ""))
        self.assertEqual(self.held(), OLD)
        self.assertEqual(self.cli("delete", KEY), (0, f"deleted '{KEY}'\n"))

    def test_the_same_request_again(self):
        self.ask("set", A, "none", value=OLD)
        writes = lambda: (self.store / "argv.log").read_text().count('"-i"')
        before = writes()
        self.assertEqual(self.ask("set", A, "none", value=OLD), (0, "saved"))
        self.assertEqual(self.ask("set", A, "none", value=NEW), (2, ""))
        self.assertEqual((writes(), self.held()), (before, OLD))
        self.by_hand(THIRD)
        self.assertEqual(self.ask("set", A, "none", value=OLD), (13, "closed"))
        self.assertEqual(self.held(), THIRD)
        fake_security.item(self.store, "sutando", KEY).unlink()
        self.assertEqual(self.ask("set", A, "none", value=OLD), (13, "closed"))
        self.assertIsNone(self.held())


class Current(Requests):
    """`current` gives an id for what is there and never writes the index."""

    def test_what_the_index_does_not_describe_gets_an_id_and_no_entry_changes(self):
        def unlisted():
            self.by_hand(OLD)
        def listed_by_an_older_version():
            vault.set_vault_key(KEY, OLD)
            self.edit(save_id=None, fingerprint=None)
        def without_a_fingerprint():
            vault.set_vault_key(KEY, OLD)
            self.edit(fingerprint=None)
        def changed_by_hand():
            vault.set_vault_key(KEY, THIRD)
            self.by_hand(OLD)
        def odd_entry():
            vault.set_vault_key(KEY, OLD)
            self.index.write_text(json.dumps({KEY: "odd"}))
        for make in (unlisted, listed_by_an_older_version, without_a_fingerprint, changed_by_hand, odd_entry):
            with self.subTest(make.__name__):
                make()
                before = self.index.read_bytes() if self.index.exists() else None
                expect = self.now()
                self.assertEqual(self.now(), expect, "asked again, the same id")
                self.assertEqual(self.index.read_bytes() if self.index.exists() else None, before)
                request = "request-" + make.__name__[:30]
                self.assertEqual(self.ask("check", C, expect), (0, "unchanged"))
                self.assertEqual(self.ask("set", request, expect, value=NEW), (0, "saved"))
                self.assertEqual((self.held(), self.entry()["save_id"], self.names()), (NEW, request, [KEY]))
                self.cli("delete", KEY)

    def test_it_neither_lists_nor_unlists_a_name(self):
        self.by_hand(OLD)
        self.now()
        self.assertEqual(self.names(), [])
        vault.set_vault_key(KEY, OLD)
        fake_security.item(self.store, "sutando", KEY).unlink()
        self.assertEqual((self.now(), self.names()), ("none", [KEY]))
        self.assertEqual(self.ask("check", A, "none"), (0, "absent"))
        self.assertEqual(self.names(), [], "a check that says absent takes it off")

    def test_a_save_that_landed_is_listed_by_check_not_by_current(self):
        self.request("set", A, "none", value=NEW, how="before-index").wait(40)
        self.assertEqual((self.now(), self.names(), self.held()), (A, [], NEW))
        self.assertEqual((self.ask("check", A, "none"), self.names()), ((0, "saved"), [KEY]))

    def test_an_id_it_gave_does_not_outlive_a_change(self):
        self.by_hand(OLD)
        seen = self.now()
        vault.set_vault_key(KEY, OLD)
        self.assertEqual(self.ask("remove", B, seen), (10, "newer"), "saved again since, though with the same value")
        self.assertEqual(self.held(), OLD)

    def test_a_name_without_an_item_makes_no_fingerprint_key(self):
        self.now()
        self.assertNotIn("add-generic-password", (self.store / "argv.log").read_text())
        self.assertNotIn('"-i"', (self.store / "argv.log").read_text())


class Interrupted(Requests):
    """A save or removal whose process ended at each point, then `check`."""

    def test_a_save_stopped_at_each_point(self):
        for how, held, word in (("before-record", OLD, "unchanged"), ("before-keychain", OLD, "unchanged"),
                                ("before-index", NEW, "saved"), ("after-index", NEW, "saved")):
            with self.subTest(how):
                self.cli("delete", KEY)
                seen = self.now()
                self.ask("set", "request-first-" + how, seen, value=OLD)
                seen = self.now()
                request = "request-second-" + how
                p = self.request("set", request, seen, value=NEW, how=how)
                self.assertEqual(p.wait(40), -signal.SIGKILL)
                self.assertEqual(self.held(), held)
                self.assertEqual(self.ask("check", request, seen), (0, word))
                self.assertEqual(self.entry()["save_id"], request if word == "saved" else "request-first-" + how)
                self.assertEqual(self.saves()["unsettled"], {})

    def test_a_new_name_stopped_before_the_keychain_is_no_stored_key(self):
        self.request("set", A, "none", value=NEW, how="before-keychain").wait(40)
        self.assertEqual(self.cli("list"), (0, "(no keys stored)\n"))
        self.assertEqual(self.ask("check", A, "none"), (0, "absent"))

    def test_the_same_request_goes_on_and_another_value_is_refused(self):
        for how in ("before-keychain", "before-index"):
            with self.subTest(how):
                self.cli("delete", KEY)
                request = "request-again-" + how
                self.request("set", request, "none", value=NEW, how=how).wait(40)
                self.assertEqual(self.ask("set", request, "none", value=THIRD), (2, ""))
                self.assertEqual(self.ask("set", request, "none", value=NEW), (0, "saved"))
                self.assertEqual((self.held(), self.names()), (NEW, [KEY]))

    def test_another_save_settles_it_first(self):
        self.request("set", A, "none", value=NEW, how="before-index").wait(40)
        self.assertEqual(self.ask("set", B, "none", value=THIRD), (10, "newer"))
        self.assertEqual((self.held(), self.now()), (NEW, A))

    def test_something_else_came_in_between(self):
        self.ask("set", A, "none", value=OLD)
        self.request("set", B, A, value=NEW, how="before-keychain").wait(40)
        self.by_hand(THIRD)
        self.assertEqual(self.ask("check", B, A), (0, "newer"))
        for writer in ("this version", "an older version"):
            with self.subTest(writer):
                seen, request = self.now(), "request-mid-" + writer.replace(" ", "-")
                self.request("set", request, seen, value=NEW, how="before-index").wait(40)
                vault.set_vault_key(KEY, THIRD)
                if writer == "an older version":
                    self.edit(save_id=None, fingerprint=None)
                self.assertEqual(self.ask("check", request, seen), (0, "newer"))

    def test_the_same_value_saved_by_another_writer_is_not_this_request(self):
        self.request("set", A, "none", value=NEW, how="before-keychain").wait(40)
        vault.set_vault_key(KEY, NEW)
        self.assertEqual(self.ask("check", A, "none"), (0, "newer"))

    def test_a_removal_stopped_before_the_index(self):
        self.ask("set", A, "none", value=OLD)
        self.request("remove", B, A, how="after-delete").wait(40)
        self.assertEqual((self.held(), self.names()), (None, [KEY]))
        self.assertEqual(self.ask("check", B, A), (0, "absent"))
        self.assertEqual(self.names(), [])

    def test_a_removal_that_never_ran(self):
        self.ask("set", A, "none", value=OLD)
        self.assertEqual(self.ask("check", B, A), (0, "unchanged"))
        self.assertEqual(self.ask("remove", B, A), (13, "closed"))
        self.by_hand(THIRD)
        self.assertEqual(self.ask("check", C, A), (0, "newer"))

    def test_a_save_whose_index_entry_has_no_fingerprint_is_still_known(self):
        """The fingerprint key could not be read just after the write."""
        real = vault._fingerprint_key
        def unread(make):
            if make and vault_saves.Saves().unsettled:
                raise RuntimeError("x")
            return real(make)
        with mock.patch.object(vault, "_fingerprint_key", unread):
            self.assertEqual(vault_saves.save(KEY, A, "none", NEW)[:2], (0, "saved"))
        self.assertNotIn("fingerprint", self.entry())
        self.assertEqual(self.ask("check", A, "none"), (0, "saved"))


class AtOnce(Requests):
    def waiting(self, verb, save_id, expect, value=None):
        r, w = os.pipe()
        p = self.request(verb, save_id, expect, value=value, how="lock", go=r)
        os.close(r)
        self.assertEqual(p.stdout.readline(), "at the lock\n")
        return p, w

    def go(self, w):
        os.write(w, b".")
        os.close(w)

    def together(self, *asked):
        waiting = [self.waiting(*a) for a in asked]
        with vault.writer_lock():
            for _, w in waiting:
                self.go(w)
            time.sleep(0.2)
        return [(p.returncode, out.strip()) for p, out in ((p, self.end(p)[1]) for p, _ in waiting)]

    def test_the_same_request_twice_writes_once(self):
        self.assertEqual(self.together(("set", A, "none", NEW), ("set", A, "none", NEW)), [(0, "saved")] * 2)
        writes = [json.loads(line) for line in (self.store / "argv.log").read_text().splitlines()].count(["-i"])
        self.assertEqual(writes, 2, "the fingerprint key once, the value once")

    def test_two_requests_over_the_same_state(self):
        for _ in range(4):
            seen = self.now()
            got = self.together(("set", os.urandom(16).hex(), seen, OLD), ("set", os.urandom(16).hex(), seen, NEW))
            self.assertEqual(sorted(got), [(0, "saved"), (10, "newer")])
            self.assertEqual(self.held(), [OLD, NEW][got.index((0, "saved"))])

    def test_a_request_still_waiting_when_check_answered_is_refused(self):
        self.ask("set", A, "none", value=OLD)
        for verb, value in (("set", NEW), ("remove", None)):
            with self.subTest(verb):
                request = "request-late-" + verb
                p, w = self.waiting(verb, request, A, value)
                self.assertEqual(self.ask("check", request, A), (0, "unchanged"))
                self.go(w)
                self.assertEqual(self.end(p), (13, "closed\n"))
                self.assertEqual((self.held(), self.now()), (OLD, A))
                self.assertEqual(self.ask("check", request, A), (0, "unchanged"), "asked again, the same answer")

    def test_the_lock_not_free_in_time(self):
        with vault.writer_lock(), mock.patch.object(vault_saves, "LOCK_WAIT_S", 0.1):
            import concurrent.futures as cf
            with cf.ThreadPoolExecutor(1) as pool:
                for act, got in ((lambda: vault_saves.check(KEY, A, "none"), (0, "unknown")),
                                 (lambda: vault_saves.save(KEY, A, "none", NEW), (11, "")),
                                 (lambda: vault_saves.current(KEY), (11, ""))):
                    self.assertEqual(pool.submit(act).result()[:2], got)
        self.assertIsNone(self.held())


class Unread(Requests):
    def test_a_write_still_running_is_unknown_until_it_ends(self):
        self.ask("set", A, "none", value=OLD)
        program, real = self.box / "bin" / "security", self.box / "bin" / "security-real"
        program.rename(real)
        program.write_text(f'#!/bin/bash\n[ "$1" = -i ] || exec "{real}" "$@"\nline=$(cat)\ntouch "{self.box}/writing"\n'
                           f'while [ ! -e "{self.box}/go" ]; do sleep 0.05; done\nprintf "%s\\n" "$line" | "{real}" -i\n')
        program.chmod(0o755)
        p = self.request("set", B, A, value=NEW)
        while not (self.box / "writing").exists():
            time.sleep(0.02)
        p.kill()
        p.wait()
        with mock.patch.object(vault_saves, "LOCK_WAIT_S", 0.3):
            self.assertEqual(vault_saves.check(KEY, B, A)[:2], (0, "unknown"))
            self.assertEqual(vault_saves.save(KEY, C, A, THIRD)[:2], (11, ""))
            self.assertEqual(vault_saves.remove(KEY, C, A)[:2], (11, ""))
            self.assertEqual(vault_saves.current(KEY)[:2], (11, ""))
        self.assertEqual(self.held(), OLD)
        waits = self.request("check", B, A)
        time.sleep(0.5)
        self.assertIsNone(waits.poll(), "it waits for the write to end")
        (self.box / "go").touch()
        self.assertEqual((self.end(waits), self.held()), ((0, "saved\n"), NEW))

    def test_a_lock_file_that_cannot_be_opened(self):
        self.ask("set", A, "none", value=OLD)
        lock = Path(vault.user_writer_lock_path())
        lock.unlink()
        lock.mkdir()
        self.assertEqual(self.ask("check", A, "none"), (0, "unknown"))
        self.assertEqual(self.ask("set", B, A, value=NEW), (11, ""))
        self.assertEqual(self.held(), OLD)

    def test_a_write_that_lost_the_item(self):
        self.ask("set", A, "none", value=OLD)
        self.fault("lose-add")
        self.assertEqual(self.ask("set", B, A, value=NEW), (12, "unknown"))
        self.assertIn("nothing is there after the write", self.said)
        self.assertEqual(self.ask("check", B, A), (0, "absent"))

    def test_a_locked_keychain(self):
        self.ask("set", A, "none", value=OLD)
        with mock.patch.object(vault, "_KEYCHAIN_READ_TIMEOUT_S", 0.3):
            self.fault("hang-find")
            self.assertEqual(vault_saves.check(KEY, A, "none")[:2], (0, "unknown"))
            self.assertEqual(vault_saves.save(KEY, B, A, NEW)[:2], (11, ""))
            self.assertEqual(vault_saves.current(KEY)[:2], (11, ""))
            self.heal("hang-find")
        self.assertEqual(self.ask("check", A, "none"), (0, "saved"))

    def test_a_write_the_keychain_refuses(self):
        self.ask("set", A, "none", value=OLD)
        self.fault("fail-add")
        self.assertEqual(self.ask("set", B, A, value=NEW), (11, ""))
        self.fault("exit-0")
        self.assertEqual(self.ask("set", B, A, value=NEW), (11, ""), "also when `security` calls it done")
        self.heal("fail-add", "exit-0")
        self.assertEqual(self.ask("set", B, A, value=NEW), (0, "saved"), "the same request may be sent again")

    def test_a_write_that_landed_though_security_said_no(self):
        self.ask("set", A, "none", value=OLD)
        self.fault("fail-add", "commits")
        self.assertEqual(self.ask("set", B, A, value=NEW), (0, "saved"))
        self.assertEqual(self.held(), NEW)

    def test_a_removal_the_keychain_refuses(self):
        self.ask("set", A, "none", value=OLD)
        self.fault("fail-delete")
        self.assertEqual(self.ask("remove", B, A), (11, ""))
        self.assertEqual((self.held(), self.names()), (OLD, [KEY]))

    def test_a_write_without_an_answer_goes_by_what_is_there(self):
        self.ask("set", A, "none", value=OLD)
        with mock.patch.object(vault, "_KEYCHAIN_WRITE_TIMEOUT_S", 0.5):
            self.fault("hang-add")
            self.assertEqual(vault_saves.save(KEY, B, A, NEW)[:2], (11, ""))
            self.fault("commits")
            self.assertEqual(vault_saves.save(KEY, C, A, NEW)[:2], (0, "saved"))

    def test_a_write_whose_outcome_cannot_be_read(self):
        self.ask("set", A, "none", value=OLD)
        store = vault._store_in_keychain_locked
        def then(*a, fault=None, value=None):
            store(*a)
            fault and self.fault(fault)
            value and self.by_hand(value)
        with mock.patch.object(vault, "_KEYCHAIN_READ_TIMEOUT_S", 0.3):
            with mock.patch.object(vault, "_store_in_keychain_locked", lambda *a: then(*a, fault="hang-find")):
                self.assertEqual(vault_saves.save(KEY, B, A, NEW)[:2], (12, "unknown"))
            self.heal("hang-find")
        self.assertEqual(self.ask("check", B, A), (0, "saved"))
        with mock.patch.object(vault, "_store_in_keychain_locked", lambda *a: then(*a, value=THIRD)):
            self.assertEqual(vault_saves.save(KEY, C, B, OLD),
                             (12, "unknown", "something else is there after the write"))

    def test_any_error_after_the_write_is_unknown_and_never_not_done(self):
        self.ask("set", A, "none", value=OLD)
        for error in (vault.IndexUnreadable("x"), OSError("x"), RuntimeError("x")):
            for verb, args in (("save", (B, A, NEW)), ("remove", (B, A))):
                with self.subTest(verb, error=type(error).__name__):
                    look, seen = vault_saves.Name.look, []

                    def after(name):
                        seen.append(1)
                        if len(seen) > 1:
                            raise error
                        look(name)
                    with mock.patch.object(vault, "_store_in_keychain_locked"), \
                            mock.patch.object(vault, "_delete_from_keychain_locked"), \
                            mock.patch.object(vault_saves.Name, "look", after):
                        self.assertEqual(getattr(vault_saves, verb)(KEY, *args)[:2], (12, "unknown"))
        self.assertEqual(self.ask("check", A, "none"), (0, "saved"))

    def test_a_removal_goes_by_what_is_there(self):
        self.ask("set", A, "none", value=OLD)
        def fails(key):
            raise RuntimeError("x")
        with mock.patch.object(vault, "_delete_from_keychain_locked", fails):
            self.assertEqual(vault_saves.remove(KEY, B, A)[:2], (11, ""))
        with mock.patch.object(vault, "_delete_from_keychain_locked", lambda key: self.by_hand(THIRD)):
            self.assertEqual(vault_saves.remove(KEY, B, A)[:2], (12, "unknown"))
        self.by_hand(OLD)
        with mock.patch.object(vault, "_KEYCHAIN_READ_TIMEOUT_S", 0.3), \
                mock.patch.object(vault, "_delete_from_keychain_locked", lambda key: self.fault("hang-find")):
            self.assertEqual(vault_saves.remove(KEY, B, A)[:2], (12, "unknown"))

    def test_a_fingerprint_key_made_again(self):
        self.ask("set", A, "none", value=OLD)
        key_item = fake_security.item(self.store, "sutando-vault-index", "fingerprint-key")
        key_item.write_text("0" * 64)
        self.assertEqual(self.ask("check", A, "none"), (0, "unknown"), "never newer")
        self.assertEqual(self.ask("set", B, A, value=NEW), (11, ""))
        seen = self.now()
        self.assertNotEqual(seen, A)
        self.assertEqual(self.ask("set", B, seen, value=NEW), (0, "saved"))
        self.request("set", C, B, value=OLD, how="before-keychain").wait(40)
        for again in ("1" * 64, "not a key"):
            with self.subTest(again):
                key_item.write_text(again)
                self.assertEqual(self.ask("check", C, B), (0, "unknown"))
                self.assertEqual(self.ask("set", "request-other-0001", B, value=NEW), (11, ""))
        key_item.unlink()
        self.fault("fail-add")
        self.assertEqual(self.cli("current", KEY), (11, ""), "no usable key: nothing can be marked")
        self.heal("fail-add")
        seen = self.now()
        self.assertEqual(self.saves()["unsettled"], {})
        self.assertEqual(self.ask("check", C, B), (0, "unknown"), "nobody can tell any more")
        self.assertEqual(self.ask("set", "request-fresh-0001", seen, value=NEW), (0, "saved"))

    def test_a_damaged_file_has_its_own_answer_and_stays(self):
        self.ask("set", A, "none", value=OLD)
        saves = self.index.parent / "saves.json"
        for path, texts in ((self.index, ("{", "[]")),
                            (saves, ("{", "7", '{"marks": 3}', '{"marks": {"K": {"id": "x", "entry": null}}}', '{"closed": {"K": 1}}',
                                     '{"closed": {"K": {"x": 1}}}'))):
            good = path.read_text()
            for text in texts:
                with self.subTest(path.name, text=text):
                    path.write_text(text)
                    self.assertEqual(self.cli("current", KEY), (14, "1 damaged\n"))
                    for verb in ("set", "remove", "check"):
                        self.assertEqual(self.ask(verb, B, A, value=NEW), (14, "damaged"))
                    self.assertEqual((path.read_text(), self.held()), (text, OLD))
            path.write_text(good)
        self.assertEqual(self.ask("check", A, "none"), (0, "saved"))

    def test_files_that_cannot_be_read_or_written(self):
        self.ask("set", A, "none", value=OLD)
        saves = self.index.parent / "saves.json"
        text = saves.read_text()
        saves.unlink()
        saves.mkdir()
        self.assertEqual(self.ask("check", A, "none"), (0, "unknown"))
        saves.rmdir()
        saves.write_text(text)
        blocked = self.index.parent / "saves.json.tmp"
        blocked.mkdir()
        self.assertEqual(self.ask("check", B, A), (0, "unknown"), "an id that cannot be closed gets no definite no")
        self.assertEqual(self.ask("set", B, A, value=NEW), (11, ""), "no record, no write")
        self.assertEqual(self.held(), OLD)
        blocked.rmdir()
        blocked = self.index.parent / "keys.json.tmp"
        blocked.mkdir()
        self.assertEqual(self.ask("set", B, A, value=NEW), (12, "unknown"))
        self.assertEqual(self.ask("check", B, A), (0, "unknown"))
        fake_security.item(self.store, "sutando", KEY).unlink()
        self.assertEqual(self.ask("remove", C, B), (0, "absent"))
        self.assertIn("the index still lists it", self.said)
        blocked.rmdir()

    def test_a_lock_that_cannot_be_had(self):
        with mock.patch.object(vault, "_take_writer_locks", side_effect=OSError("x")):
            self.assertEqual(vault_saves.check(KEY, A, "none")[:2], (0, "unknown"))
            self.assertEqual(vault_saves.save(KEY, A, "none", NEW)[:2], (11, ""))


class LockedKeychain(Requests):
    """`locked`: asked before anything is started, so nothing waits and nothing was tried."""

    def asked(self, *answers):
        """keychain_status.locked with these answers in turn; the last one stays."""
        left = list(answers)
        return mock.patch.object(keychain_status, "locked", lambda: left.pop(0) if len(left) > 1 else left[0])

    def runs(self):
        return (self.store / "argv.log").read_text()

    def test_every_command_says_so_and_starts_nothing(self):
        self.ask("set", A, "none", value=OLD)
        before, kept = self.runs(), self.saves()
        with self.asked(True):
            for act in (lambda: vault_saves.save(KEY, B, A, NEW), lambda: vault_saves.remove(KEY, B, A),
                        lambda: vault_saves.check(KEY, B, A), lambda: vault_saves.current(KEY)):
                self.assertEqual(act(), (15, "locked", "the keychain is locked"))
        self.assertEqual((self.runs(), self.saves(), self.held()), (before, kept, OLD), "nothing asked, noted or closed")
        self.assertEqual(self.ask("set", B, A, value=NEW), (0, "saved"), "the same request may be sent again")

    def test_locked_while_it_waited_for_the_writer_lock(self):
        self.ask("set", A, "none", value=OLD)
        before = self.runs()
        for act in (lambda: vault_saves.save(KEY, B, A, NEW), lambda: vault_saves.check(KEY, B, A)):
            with self.asked(False, True):
                self.assertEqual(act()[:2], (15, "locked"))
        self.assertEqual(self.runs(), before)

    def test_locked_just_before_the_write(self):
        self.ask("set", A, "none", value=OLD)
        for act in (lambda: vault_saves.save(KEY, B, A, NEW), lambda: vault_saves.remove(KEY, C, A)):
            with self.asked(False, False, True):
                self.assertEqual(act()[:2], (15, "locked"))
            self.assertEqual((self.saves()["unsettled"], self.held()), ({}, OLD))
        self.assertEqual(self.ask("check", B, A), (0, "unchanged"))

    def test_locked_just_after_the_write_is_unknown(self):
        self.ask("set", A, "none", value=OLD)
        with self.asked(False, False, False, True):
            self.assertEqual(vault_saves.save(KEY, B, A, NEW)[:2], (12, "unknown"))
            self.assertEqual(vault_saves.check(KEY, B, A)[:2], (15, "locked"))
        self.assertEqual(self.ask("check", B, A), (0, "saved"))

    def test_the_plain_commands_say_nothing_was_written(self):
        vault.set_vault_key(KEY, OLD)
        before, index = self.runs(), self.index.read_bytes()
        with self.asked(True):
            for act in (lambda: vault.set_vault_key(KEY, NEW), lambda: vault.delete_vault_key(KEY)):
                with self.assertRaisesRegex(vault.NotWritten, "^vault_keychain_locked: .*nothing was written$"):
                    act()
            told = vault.intercept_vault_commands(f'vault set {KEY} "{NEW}"')
        self.assertEqual((told.failed, told.stored, told.unsure), ([KEY], [], []))
        self.assertNotIn(NEW, told.text)
        self.assertEqual(told.text, f"vault set {KEY} {grammar.FAILED} {grammar.LOCKED}")
        self.assertIn('"Not saved: your Mac\'s keychain is locked. Unlock it, then send it again."', told.text)
        self.assertEqual((self.runs(), self.index.read_bytes(), self.held()), (before, index, OLD))


    def test_a_second_cleaning_leaves_the_answer_alone(self):
        """A cleaned message goes through more than one place that cleans."""
        with self.asked(True):
            once = vault.intercept_vault_commands(f'before\nvault set {KEY} "{NEW}"\nafter').text
        self.assertEqual(once, f"before\nvault set {KEY} {grammar.FAILED} {grammar.LOCKED}\nafter")
        self.assertEqual(vault.intercept_vault_commands(once), (once, [], [], []))
        self.assertEqual(vault.redact_vault_commands(once), once)
        self.assertIsNone(self.held())

    def test_any_other_write_that_did_not_land_keeps_the_general_line(self):
        general = f"vault set {KEY} {grammar.FAILED} {grammar.NOTHING_WRITTEN}"
        self.fault("fail-add")
        self.assertEqual(vault.intercept_vault_commands(f'vault set {KEY} "{NEW}"').text, general)
        self.heal("fail-add")
        for error in (vault.NotWritten("x"), vault.VaultBusy("x"), vault.LockUnavailable("x"), vault.IndexUnreadable("x")):
            with self.subTest(type(error).__name__), mock.patch.object(vault, "_store_in_keychain", side_effect=error):
                self.assertEqual(vault.intercept_vault_commands(f'vault set {KEY} "{NEW}"').text, general)


class KeychainStatus(unittest.TestCase):
    """keychain_status over a made-up Security.framework."""

    def says(self, copy=0, get=0, bits=0, wait=0.0, ref=1):
        def default(out):
            out._obj.value = ref
            return copy

        def status(ref, out):
            time.sleep(wait)
            out._obj.value = bits
            return get
        library = mock.Mock(SecKeychainCopyDefault=default, SecKeychainGetStatus=status)
        with mock.patch.object(keychain_status.sys, "platform", "darwin"), \
                mock.patch.object(keychain_status.ctypes, "CDLL", return_value=library), \
                mock.patch.object(keychain_status, "_WAIT_S", 0.3):
            return keychain_status.locked()

    def test_only_a_clear_answer_is_a_lock(self):
        self.assertTrue(self.says(bits=2))
        self.assertTrue(self.says(bits=0))
        self.assertFalse(self.says(bits=7))
        self.assertFalse(self.says(copy=-25307))
        self.assertFalse(self.says(get=-25294))
        self.assertFalse(self.says(bits=2, ref=None), "no keychain, though the call says yes")
        self.assertFalse(self.says(bits=2, wait=1.0), "no answer in time")
        with mock.patch.object(keychain_status.sys, "platform", "darwin"), \
                mock.patch.object(keychain_status.ctypes, "CDLL", side_effect=OSError("no such library")):
            self.assertFalse(keychain_status.locked())
        with mock.patch.object(keychain_status.sys, "platform", "linux"):
            self.assertFalse(keychain_status.locked())


class UsedIds(Requests):
    """An id whose save came out as saved stores nothing a second time."""

    def test_a_used_id_does_not_bring_back_a_removed_key(self):
        for how in ("remove", "delete", "by hand"):
            with self.subTest(how):
                request = "request-used-" + how.replace(" ", "-")
                self.assertEqual(self.ask("set", request, "none", value=NEW), (0, "saved"))
                self.assertEqual(self.ask("set", request, "none", value=NEW), (0, "saved"), "nothing in between")
                if how == "remove":
                    self.assertEqual(self.ask("remove", "request-gone-0001", request), (0, "absent"))
                elif how == "delete":
                    self.assertEqual(self.cli("delete", KEY)[0], 0)
                else:
                    fake_security.item(self.store, "sutando", KEY).unlink()
                    self.assertEqual(self.ask("check", request, "none"), (0, "absent"))
                self.assertEqual(self.ask("set", request, "none", value=NEW), (13, "closed"))
                self.assertEqual((self.held(), self.names()), (None, []))
                self.assertEqual(self.ask("check", request, "none"), (0, "absent"))

    def test_a_save_another_call_finished_is_used_too(self):
        self.request("set", A, "none", value=NEW, how="before-index").wait(40)
        self.assertEqual(self.now(), A)
        self.assertEqual(self.ask("remove", B, A), (0, "absent"))
        self.assertEqual(self.ask("set", A, "none", value=NEW), (13, "closed"))
        self.assertIsNone(self.held())

    def test_a_save_that_a_plain_one_wrote_over_does_not_come_back(self):
        """It landed, or it did not: nobody can tell once another save stands in the index."""
        for between in ("current", "check"):
            with self.subTest(between):
                request = "request-over-" + between
                self.request("set", request, "none", value=OLD, how="before-index").wait(40)
                vault.set_vault_key(KEY, NEW)
                seen = self.now()
                if between == "check":
                    self.assertEqual(self.ask("check", request, "none"), (0, "newer"))
                self.assertEqual(self.ask("remove", "request-gone-" + between, seen), (0, "absent"))
                self.assertEqual(self.ask("set", request, "none", value=OLD), (13, "closed"))
                self.assertEqual((self.held(), self.names()), (None, []))

    def test_a_plain_delete_closes_a_request_nobody_settled(self):
        """Stopped at each point, or answered `unknown`: the deleted value does not come back with a second copy."""
        def stopped(how):
            return lambda request: self.request("set", request, "none", value=OLD, how=how).wait(40)

        def unknown(request):
            self.fault("hang-find-after-add")
            with mock.patch.object(vault, "_KEYCHAIN_READ_TIMEOUT_S", 0.5):
                self.assertEqual(vault_saves.save(KEY, request, "none", OLD)[:2], (12, "unknown"))
            self.heal("hang-find-after-add", "hang-find")

        def written_over(request):
            store = vault._store_in_keychain_locked
            with mock.patch.object(vault, "_store_in_keychain_locked", lambda *a: (store(*a), self.edit(save_id="x" * 20),
                                                                                  self.by_hand(THIRD))):
                self.assertEqual(vault_saves.save(KEY, request, "none", OLD)[:2], (12, "unknown"))
        for name, first in (("before-keychain", stopped("before-keychain")), ("before-index", stopped("before-index")),
                            ("after-index", stopped("after-index")), ("unknown", unknown), ("written-over", written_over)):
            with self.subTest(name):
                request = "request-plain-" + name
                first(request)
                self.assertEqual(self.cli("delete", KEY)[0], 0)
                self.assertEqual(self.ask("set", request, "none", value=OLD), (13, "closed"))
                self.assertEqual((self.held(), self.names(), self.saves()["unsettled"]), (None, [], {}))
                self.assertEqual(self.ask("check", request, "none"), (0, "absent"))

    def test_a_plain_delete_that_did_not_happen_closes_nothing(self):
        self.request("set", A, "none", value=OLD, how="before-index").wait(40)
        self.fault("fail-delete")
        self.assertEqual(self.cli("delete", KEY)[0], 1)
        self.heal("fail-delete")
        self.assertEqual(self.ask("check", A, "none"), (0, "saved"))

    def test_a_plain_delete_whose_index_write_fails_closes_it_too(self):
        for how in ("before-keychain", "before-index"):
            with self.subTest(how):
                vault.set_vault_key(KEY, THIRD)
                fake_security.item(self.store, "sutando", KEY).unlink()
                request = "request-index-" + how
                self.request("set", request, "none", value=OLD, how=how).wait(40)
                blocked = self.index.parent / "keys.json.tmp"
                blocked.mkdir()
                self.assertEqual(self.cli("delete", KEY)[0], 1)
                self.assertIn("vault_index_not_written", self.said)
                blocked.rmdir()
                self.assertEqual(self.cli("delete", KEY)[0], 0)
                self.assertEqual(self.ask("set", request, "none", value=OLD), (13, "closed"))
                self.assertEqual((self.held(), self.names()), (None, []))

    def test_a_plain_delete_works_whatever_saves_json_holds(self):
        saves = self.index.parent / "saves.json"
        for text in ("{", '{"unsettled": {"PAGE_KEY": 3}}', 3, None):
            with self.subTest(text):
                vault.set_vault_key(KEY, OLD)
                odd = not isinstance(text, str)         # a record whose fingerprint is no text
                if odd:
                    text = json.dumps({"unsettled": {KEY: {"id": A, "fingerprint": text, "entry": self.entry()}}})
                saves.write_text(text)
                self.assertEqual(self.cli("delete", KEY)[0], 0)
                self.assertIsNone(self.held())
                if odd:
                    self.assertEqual(self.ask("set", A, "none", value=OLD), (13, "closed"))
                else:
                    self.assertEqual(saves.read_text(), text)
            saves.unlink()
        self.request("set", A, "none", value=OLD, how="before-index").wait(40)
        blocked = self.index.parent / "saves.json.tmp"
        blocked.mkdir()
        self.assertEqual(self.cli("delete", KEY)[0], 0)
        self.assertIsNone(self.held())
        blocked.rmdir()

    def test_a_used_id_after_another_save(self):
        self.ask("set", A, "none", value=OLD)
        self.ask("set", B, A, value=NEW)
        self.assertEqual(self.ask("set", A, "none", value=OLD), (13, "closed"))
        self.assertEqual(self.ask("check", A, "none"), (0, "newer"))
        self.assertEqual(self.held(), NEW)

    def test_a_new_fingerprint_key_makes_no_save_look_replaced(self):
        self.ask("set", A, "none", value=OLD)
        fake_security.item(self.store, "sutando-vault-index", "fingerprint-key").write_text("0" * 64)
        self.assertNotEqual(self.now(), A)
        self.assertEqual(self.ask("check", A, "none"), (0, "unknown"), "its value may still stand")
        self.assertEqual(self.held(), OLD)

    def test_a_value_that_was_compared_and_differs_is_newer(self):
        self.ask("set", A, "none", value=OLD)
        self.by_hand(THIRD)
        self.assertNotEqual(self.now(), A)
        self.assertEqual(self.ask("check", A, "none"), (0, "newer"))


class ClosedIds(Requests):
    def closed(self, n, age=0):
        path = self.index.parent / "saves.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        ids = {f"request-many-{i:06d}": [time.time() - age, "answered"] for i in range(n)}
        path.write_text(json.dumps({"unsettled": {}, "marks": {}, "closed": {"OTHER": ids}}))

    def test_a_full_list_refuses_new_requests_and_drops_nothing(self):
        self.closed(vault_saves.CLOSED_FULL)
        self.assertEqual(self.ask("set", A, "none", value=NEW), (11, ""))
        self.assertIn("full", self.said)
        self.assertEqual(self.ask("check", A, "none"), (0, "absent"), "there is room left to close it")
        self.assertEqual(len(self.saves()["closed"]["OTHER"]), vault_saves.CLOSED_FULL)
        self.closed(vault_saves.CLOSED_MAX)
        self.assertEqual(self.ask("check", A, "none"), (0, "unknown"))
        self.by_hand(OLD)
        self.closed(vault_saves.CLOSED_FULL)
        self.assertEqual(self.ask("remove", B, self.now()), (11, ""))

    def test_ids_go_after_a_day_and_not_before(self):
        self.closed(vault_saves.CLOSED_FULL, age=vault_saves.CLOSED_KEEP_S - 600)
        self.assertEqual(self.ask("set", A, "none", value=NEW), (11, ""))
        self.closed(vault_saves.CLOSED_FULL, age=vault_saves.CLOSED_KEEP_S + 1)
        self.assertEqual(self.ask("set", A, "none", value=NEW), (0, "saved"))
        self.assertEqual(set(self.saves()["closed"]), {KEY})


class Openings(Requests):
    """What these requests add to vault_intercept changes nothing for a writer that does not use it."""

    def test_a_save_without_an_id_makes_its_own(self):
        with vault.writer_lock():
            made = vault._store_in_keychain_locked(KEY, OLD, vault._add_line("sutando", KEY, OLD))
            self.assertRegex(made, r"^[0-9a-f]{32}$")
            given = vault._store_in_keychain_locked(KEY, OLD, vault._add_line("sutando", KEY, OLD), A)
        self.assertEqual((given, self.entry()["save_id"]), (A, A))


class Here:
    """The same cases with each plain command run in this process, where its lines can be measured."""

    def cli(self, *args, value=None, **kw):
        if kw:
            return super().cli(*args, value=value, **kw)
        stdin = io.TextIOWrapper(io.BytesIO((value or "").encode()), encoding="utf-8")
        out, err, code = io.StringIO(), io.StringIO(), 0
        with mock.patch.object(sys, "argv", [str(CLI), *args]), mock.patch.object(sys, "stdin", stdin), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                command_line.main()
            except SystemExit as e:
                code = e.code
        self.said = err.getvalue()
        return code, out.getvalue()

    def ask(self, verb, save_id, expect, **kw):
        rc, out = self.cli(verb, KEY, "--save-id", save_id, "--expect", expect, **kw)
        return rc, out.strip()


_cli_spec = importlib.util.spec_from_file_location("secret_vault_cli", CLI)
command_line = importlib.util.module_from_spec(_cli_spec)
_cli_spec.loader.exec_module(command_line)


class CommandsHere(Here, Commands):
    def test_a_value_that_is_no_text(self):
        with mock.patch.object(sys, "argv", [str(CLI), "set", KEY, "--save-id", A, "--expect", "none"]), \
                mock.patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"\xff"), encoding="utf-8")), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ended:
            command_line.main()
        self.assertEqual((ended.exception.code, self.held()), (2, None))


class CurrentHere(Here, Current):
    pass


class InterruptedHere(Here, Interrupted):
    pass


class UnreadHere(Here, Unread):
    pass


class UsedIdsHere(Here, UsedIds):
    pass


class ClosedIdsHere(Here, ClosedIds):
    pass


if __name__ == "__main__":
    unittest.main()
