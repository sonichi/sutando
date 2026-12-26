#!/usr/bin/env python3
"""vault_intercept.replace_if, the save ids it compares, the per-user writer lock and the stdin hand-over.

`security` is the stand-in program of _helpers/fake_security.py, first on PATH for this process and every
child; HOME and the workspace are temp folders. No real Keychain is opened.
"""

from _helpers.hermetic_env import isolate_os_environ, isolated_child_env

isolate_os_environ()

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

import vault_intercept as vault
from _helpers import fake_security

KEY = "PAGE_KEY"

# A child that says it is about to wait for the lock, then goes on when a line arrives on its stdin.
CHILD = """
import sys
sys.path.insert(0, sys.argv[1])
import vault_intercept as v
real = v._take_writer_locks
def take(wait_s):
    print("at the lock", flush=True)
    sys.stdin.readline()
    return real(wait_s)
v._take_writer_locks = take
if len(sys.argv) > 6:  # die, as by a power cut, once `security` has answered and before the index is written
    import os, signal
    v._register_key = lambda *a: os.kill(os.getpid(), signal.SIGKILL)
verb, key, value, expected = sys.argv[2:6]
try:
    if verb == "replace":
        print("replaced", v.replace_if(key, expected, value), flush=True)
    elif verb == "chat":
        print("chat", v.intercept_vault_commands(f'vault set {key} "{value}"').text, flush=True)
    else:
        print("typed", "overtook" if v.set_vault_key(key, value).overtook else "alone", flush=True)
except v.VaultChanged as e:
    print("refused", e, flush=True)
"""

# A writer of the version before the per-user lock: the workspace's lock only, no id in the index.
OLD_WRITER = """
import json, os, sys, time
sys.path.insert(0, sys.argv[1])
from file_lock import locked_file
index, key, hold, rounds = sys.argv[2], sys.argv[3], float(sys.argv[4]), int(sys.argv[5])
for n in range(rounds):
    with locked_file(os.path.join(os.path.dirname(index), "writer.lock")):
        print("held", flush=True)
        time.sleep(hold)
        data = json.load(open(index)) if os.path.exists(index) else {}
        data[key] = {"stored_at": "2026-01-01T00:00:00+00:00"}
        with open(index + ".tmp", "w") as f:
            json.dump(data, f)
        os.replace(index + ".tmp", index)
"""


@unittest.skipIf(os.name == "nt", "the stand-in is a script on PATH")
class Box(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="vault-replace-")
        self.addCleanup(tmp.cleanup)
        self.box = Path(tmp.name)
        self.store = self.box / "keychain"
        fake_security.install(self.box / "bin", self.store)
        self.env = {"PATH": f"{self.box / 'bin'}{os.pathsep}{os.environ['PATH']}", "HOME": str(self.box / "home"),
                    "SUTANDO_WORKSPACE": str(self.box / "ws-a"), "SUTANDO_TEST_MODE": "1"}
        legacy = str(self.box / "home" / ".sutando-secret-vault" / "keys.json")
        for p in (patch.dict(os.environ, self.env), patch.object(vault, "_LEGACY_MANIFEST_PATH", legacy)):
            p.start()
            self.addCleanup(p.stop)
        self.index = self.box / "ws-a" / "state" / "secret-vault" / "keys.json"
        self.assertEqual(os.path.realpath(vault._manifest_path()), os.path.realpath(self.index))

    def held(self, key=KEY):
        path = fake_security.item(self.store, "sutando", key)
        return path.read_bytes().decode("utf-8") if path.exists() else None

    def fault(self, *names):
        for name in names:
            (self.store / name).write_text("")

    def entry(self, key=KEY):
        return json.loads(self.index.read_text())[key]

    def edit(self, **fields):
        data = json.loads(self.index.read_text())
        data[KEY].update(fields)
        data[KEY] = {k: v for k, v in data[KEY].items() if v is not None}
        self.index.write_text(json.dumps(data))

    def child(self, verb, value, expected="", ws="ws-a", key=KEY, dies=False):
        env = isolated_child_env(**dict(self.env, SUTANDO_WORKSPACE=str(self.box / ws)))
        p = subprocess.Popen([sys.executable, "-c", CHILD, str(REPO / "src"), verb, key, value, expected,
                              *(["dies"] if dies else [])],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)
        self.addCleanup(lambda: (p.kill(), p.wait(), p.stdin.close(), p.stdout.close()))
        self.assertEqual(p.stdout.readline().strip(), "at the lock")
        return p

    def go(self, p):
        p.stdin.write("\n")
        p.stdin.flush()

    def finish(self, p):
        self.go(p)
        return self.answer(p)

    def answer(self, p):
        line = p.stdout.readline().strip()
        p.wait(30)
        return line

    def refused(self, expected, value="new", words=""):
        before, index = self.held(), self.index.read_bytes()
        with self.assertRaises(vault.VaultChanged) as ctx:
            vault.replace_if(KEY, expected, value)
        self.assertTrue(str(ctx.exception).startswith("vault_changed: "), str(ctx.exception))
        self.assertIn(words, str(ctx.exception))
        self.assertEqual((self.held(), self.index.read_bytes()), (before, index), "nothing was written")


class SaveIds(Box):
    def test_each_save_gives_the_entry_a_new_random_id(self):
        first = vault.set_vault_key(KEY, "one").save_id
        self.assertEqual((vault.vault_save_id(KEY), self.entry()["save_id"]), (first, first))
        self.assertRegex(first, r"^[0-9a-f]{32}$")
        self.assertNotEqual(vault.set_vault_key(KEY, "one").save_id, first, "the same value is a new save")
        vault.intercept_vault_commands('vault set FROM_CHAT "two"')
        self.assertNotIn(vault.vault_save_id("FROM_CHAT"), (None, first))

    def test_an_entry_from_before_ids_stays_valid_and_unknown(self):
        vault.set_vault_key(KEY, "one")
        self.edit(save_id=None, fingerprint=None)
        self.assertEqual((vault.vault_save_id(KEY), vault.get_vault_key(KEY)), (None, "one"))
        self.assertIn(KEY, vault.list_vault_keys())
        self.assertIsNone(vault.vault_save_id("NEVER"))
        self.refused("", words="no recorded save")
        vault.set_vault_key("OTHER", "x")
        self.assertIsNone(vault.vault_save_id(KEY), "another key's save gives it none")

    def test_the_index_shows_neither_a_value_nor_that_two_are_equal(self):
        for key in (KEY, "TWIN"):
            vault.set_vault_key(key, "hunter2")
        text = self.index.read_text()
        fp_key = fake_security.item(self.store, "sutando-vault-index", "fingerprint-key").read_text()
        self.assertNotIn("hunter2", text)
        self.assertNotIn(fp_key, text)
        self.assertNotEqual(self.entry()["fingerprint"], self.entry("TWIN")["fingerprint"])
        self.assertEqual(vault.list_vault_keys(), [KEY, "TWIN"], "the fingerprint key is no vault key")


class ReplaceIf(Box):
    def test_the_save_the_caller_saw_is_replaced_and_the_new_id_returned(self):
        first = vault.set_vault_key(KEY, "one").save_id
        second = vault.replace_if(KEY, first, "two")
        self.assertEqual((self.held(), vault.vault_save_id(KEY)), ("two", second))
        self.assertNotEqual(first, second)
        self.refused(first, words="saved again")
        vault.replace_if(KEY, second, "three")
        self.assertEqual(self.held(), "three")

    def test_values_a_reader_gets_back_in_another_form_still_compare(self):
        for value in (" padded ", "line\nbreak", "héllo", 'q"\\ \\" $HOME `x` ;|&\'', "-w", "7061"):
            save_id = vault.set_vault_key(KEY, value).save_id
            self.assertEqual(self.held(), value)
            vault.replace_if(KEY, save_id, "next")
            self.assertEqual(self.held(), "next", repr(value))

    def test_a_keychain_changed_or_emptied_behind_the_index_is_refused(self):
        save_id = vault.set_vault_key(KEY, "one").save_id
        path = fake_security.item(self.store, "sutando", KEY)
        path.write_text("by hand")
        self.refused(save_id, words="no longer holds")
        path.unlink()
        self.refused(save_id)

    def test_a_save_that_cannot_be_compared_is_refused(self):
        save_id = vault.set_vault_key(KEY, "one").save_id
        kept = self.entry()["fingerprint"]
        for fingerprint in (None, 7, "é"):
            self.edit(fingerprint=fingerprint)
            self.refused(save_id)
        self.edit(fingerprint=kept)
        fp_key = fake_security.item(self.store, "sutando-vault-index", "fingerprint-key")
        for text in ("not a key", None):
            fp_key.write_text(text) if text else fp_key.unlink()
            self.refused(save_id, words="cannot be compared")
        self.assertFalse(fp_key.exists(), "a refused replace makes no key")

    def test_a_deleted_or_never_saved_name_is_refused_and_bad_input_too(self):
        save_id = vault.set_vault_key(KEY, "one").save_id
        vault.delete_vault_key(KEY)
        self.refused(save_id, words="no recorded save")
        for name, value in ((KEY, ""), ("no good", "x")):
            with self.assertRaises(ValueError):
                vault.replace_if(name, save_id, value)

    def test_deleted_and_saved_again_with_the_same_value_is_another_save(self):
        save_id = vault.set_vault_key(KEY, "one").save_id
        vault.delete_vault_key(KEY)
        again = vault.set_vault_key(KEY, "one").save_id
        self.refused(save_id, words="saved again")
        vault.replace_if(KEY, again, "two")

    def test_a_save_replaces_a_damaged_fingerprint_key(self):
        fp_key = fake_security.item(self.store, "sutando-vault-index", "fingerprint-key")
        for damaged in ("not a key", "", "ab" * 31):
            vault.set_vault_key(KEY, "one")
            fp_key.write_text(damaged)
            self.refused(vault.vault_save_id(KEY), words="until it is saved once more")
            save_id = vault.set_vault_key(KEY, "one").save_id
            self.assertRegex(fp_key.read_text(), r"^[0-9a-f]{64}$")
            vault.replace_if(KEY, save_id, "two")
            self.assertEqual(self.held(), "two")

    def test_a_lost_fingerprint_key_blames_no_writer(self):
        save_id = vault.set_vault_key(KEY, "one").save_id
        fake_security.item(self.store, "sutando-vault-index", "fingerprint-key").unlink()
        vault.set_vault_key("OTHER", "x")  # makes a new key
        self.refused(save_id, words="cannot be compared with what its last save wrote, until it is saved once more")
        vault.replace_if(KEY, vault.set_vault_key(KEY, "one").save_id, "two")

    def test_another_installs_save_is_seen_through_the_keychain(self):
        save_id = vault.set_vault_key(KEY, "one").save_id
        self.assertEqual(self.finish(self.child("typed", "theirs", ws="ws-b")), "typed alone")
        self.refused(save_id, words="no longer holds")
        self.assertEqual(self.held(), "theirs")

    def test_a_save_stands_when_the_fingerprint_key_cannot_be_read_and_is_then_not_replaceable(self):
        self.fault("hang-find-key")
        with patch.object(vault, "_KEYCHAIN_READ_TIMEOUT_S", 1):
            save_id = vault.set_vault_key(KEY, "one").save_id
        self.assertEqual((self.held(), vault.vault_save_id(KEY)), ("one", save_id))
        self.assertNotIn("fingerprint", self.entry())
        (self.store / "hang-find-key").unlink()
        self.refused(save_id, words="cannot be compared")


class NoAnswer(Box):
    """A store that times out: what replace_if says is what is known."""

    def setUp(self):
        super().setUp()
        self.save_id = vault.set_vault_key(KEY, "one").save_id
        for name in ("_KEYCHAIN_WRITE_TIMEOUT_S", "_KEYCHAIN_READ_TIMEOUT_S"):
            p = patch.object(vault, name, 1.5)
            p.start()
            self.addCleanup(p.stop)

    def fails(self, code):
        index = self.index.read_bytes()
        with self.assertRaises(RuntimeError) as ctx:
            vault.replace_if(KEY, self.save_id, "s3cret-two")
        self.assertTrue(str(ctx.exception).startswith(code + ": "), str(ctx.exception))
        self.assertNotIn("s3cret-two", str(ctx.exception))
        self.assertEqual(self.index.read_bytes(), index)
        self.assertEqual(getattr(vault._WRITER, "depth", 0), 0)

    def test_a_lock_that_stays_busy_writes_nothing(self):
        holder = subprocess.Popen([sys.executable, "-c", OLD_WRITER, str(REPO / "src"), str(self.index), "OLD_KEY", "30", "1"],
                                  stdout=subprocess.PIPE, text=True, env=isolated_child_env(**self.env))
        self.addCleanup(lambda: (holder.kill(), holder.wait(), holder.stdout.close()))
        self.assertEqual(holder.stdout.readline().strip(), "held")
        with patch.object(vault, "_WRITER_LOCK_WAIT_S", 0.3):
            self.fails("vault_busy")
        self.assertEqual(self.held(), "one")

    def test_an_unreadable_keychain_is_no_change_and_nothing_written(self):
        self.fault("hang-find")
        self.fails("vault_keychain_unreadable")
        self.assertEqual(self.held(), "one")

    def test_a_write_that_did_not_land_says_so_and_can_be_retried(self):
        self.fault("hang-add")
        self.fails("vault_keychain_timeout")
        (self.store / "hang-add").unlink()
        vault.replace_if(KEY, self.save_id, "two")

    def test_a_write_that_landed_then_hung_is_a_replacement(self):
        self.fault("hang-add", "commits")
        self.assertEqual(vault.replace_if(KEY, self.save_id, "two"), vault.vault_save_id(KEY))
        self.assertEqual(self.held(), "two")

    def test_no_answer_and_no_read_back_is_unknown_and_the_old_id_then_replaces_nothing(self):
        real = vault._lookup
        reads = []

        def lookup(account, key):
            reads.append(key)
            if len(reads) > 2:  # the two reads of the comparison, then the read-back
                raise RuntimeError("no answer")
            return real(account, key)
        self.fault("hang-add", "commits")
        with patch.object(vault, "_lookup", lookup):
            self.fails("vault_keychain_state_unknown")
        self.assertEqual(self.held(), "s3cret-two", "it had landed")
        self.refused(self.save_id, words="no longer holds")

    def test_a_write_the_store_refused_says_not_written_whatever_the_exit_status(self):
        for faults in (("fail-add",), ("fail-add", "exit-0")):
            self.fault(*faults)
            self.fails("vault_not_written")
            self.assertEqual(self.held(), "one", faults)
            for name in faults:
                (self.store / name).unlink()
        vault.replace_if(KEY, self.save_id, "two")

    def test_an_item_that_is_gone_after_a_replace_is_unknown_and_not_unchanged(self):
        self.fault("lose-add")
        self.fails("vault_keychain_state_unknown")
        self.assertIsNone(self.held())
        with self.assertRaises(vault.StateUnknown) as again:
            vault.set_vault_key(KEY, "two")
        self.assertIn("neither the new value nor the one that was listed", str(again.exception))
        with self.assertRaises(vault.NotWritten) as fresh:
            vault.set_vault_key("NEVER_SAVED", "two")
        for e in (again, fresh):
            self.assertNotIn("nothing was changed", str(e.exception))

    def test_an_index_or_a_lock_that_cannot_be_opened_is_a_plain_answer(self):
        import vault_set_grammar as grammar
        for path, code in ((self.index, "vault_index_unreadable"), (Path(vault.user_writer_lock_path()), "vault_lock_unavailable")):
            mode = path.stat().st_mode
            for broken in (lambda: path.chmod(0), lambda: path.chmod(mode)):
                broken()
                if path.stat().st_mode == mode:
                    continue
                for write in (lambda: vault.set_vault_key(KEY, "two"), lambda: vault.replace_if(KEY, self.save_id, "two")):
                    with self.assertRaises(RuntimeError) as ctx:
                        write()
                    self.assertRegex(str(ctx.exception), rf"^{code}: .*nothing was written$")
                chat = vault.intercept_vault_commands('vault set NEW_KEY "s3cret"')
                self.assertEqual((chat.text, chat.failed), (f"vault set NEW_KEY {grammar.FAILED} {grammar.NOTHING_WRITTEN}", ["NEW_KEY"]))
        self.assertEqual(self.held(), "one")
        self.index.write_bytes(b"\xff\xfe")
        with self.assertRaises(vault.IndexUnreadable):
            vault.set_vault_key(KEY, "two")

    def test_an_error_after_the_write_landed_is_a_replacement(self):
        self.fault("fail-add", "commits")
        self.assertEqual(vault.replace_if(KEY, self.save_id, "two"), vault.vault_save_id(KEY))
        self.assertEqual(self.held(), "two")

    def test_no_read_back_is_unknown_whatever_the_exit_status(self):
        for faults in ((), ("fail-add",), ("fail-add", "commits")):
            self.fault("hang-find-after-add", *faults)
            self.fails("vault_keychain_state_unknown")
            for name in ("hang-find-after-add", "hang-find", *faults):
                (self.store / name).unlink()
            self.save_id = vault.set_vault_key(KEY, "one").save_id

    def test_the_command_at_the_computer_says_the_same(self):
        for faults, code, says in ((("fail-add", "commits"), 0, "stored 'PAGE_KEY'"), (("fail-add", "exit-0"), 1, "vault_not_written"),
                                   (("fail-add",), 1, "vault_not_written"), (("hang-find-after-add",), 1, "vault_keychain_state_unknown")):
            vault.set_vault_key(KEY, "one")
            self.fault(*faults)
            done = subprocess.run([sys.executable, str(REPO / "skills" / "secret-vault" / "secret-vault.py"), "set", KEY],
                                  input="s3cret-two", capture_output=True, text=True, env=isolated_child_env(**self.env))
            for name in {*faults, "hang-find"} & {p.name for p in self.store.iterdir()}:
                (self.store / name).unlink()
            self.assertEqual(done.returncode, code, (faults, done.stderr))
            self.assertIn(says, done.stdout + done.stderr)
            self.assertNotIn("s3cret", done.stdout + done.stderr)

    def test_the_chat_says_a_store_without_an_answer_is_uncertain_not_failed(self):
        import vault_set_grammar as grammar
        self.fault("hang-find-after-add")
        with contextlib.redirect_stdout(io.StringIO()) as printed:
            result = vault.intercept_vault_commands('vault set FROM_CHAT "s3cret-chat"\nAlso call Bob at 3')
        self.assertEqual(result.text, f"vault set FROM_CHAT {grammar.UNCERTAIN}\nAlso call Bob at 3")
        self.assertEqual((result.stored, result.failed, result.unsure), ([], [], ["FROM_CHAT"]))
        self.assertEqual(self.held("FROM_CHAT"), "s3cret-chat")
        self.assertNotIn("s3cret", printed.getvalue())
        self.assertEqual(grammar.redact_vault_commands(result.text), result.text, "cleaned once is clean")

    def test_a_delete_whose_index_cannot_be_written_says_so_and_can_be_repeated(self):
        cli = [sys.executable, str(REPO / "skills" / "secret-vault" / "secret-vault.py"), "delete", KEY]
        blocked = self.index.with_name(self.index.name + ".tmp")
        blocked.mkdir()
        done = subprocess.run(cli, capture_output=True, text=True, env=isolated_child_env(**self.env))
        self.assertEqual((done.returncode, "Traceback" in done.stderr), (1, False), done.stderr)
        self.assertIn("vault_index_not_written", done.stderr)
        self.assertIsNone(self.held())
        blocked.rmdir()
        self.assertEqual(subprocess.run(cli, capture_output=True, env=isolated_child_env(**self.env)).returncode, 0)
        self.assertNotIn(KEY, vault.list_vault_keys())

    def test_a_delete_that_did_not_happen_keeps_the_entry(self):
        with patch.object(vault, "_lookup", return_value="one"), self.assertRaises(vault.NotWritten):
            vault.delete_vault_key(KEY)
        self.assertIn(KEY, vault.list_vault_keys())

    def test_an_index_that_cannot_be_written_says_the_keychain_holds_the_new_value(self):
        with patch.object(vault, "_register_key", side_effect=OSError("disk")):
            self.fails("vault_index_not_written")
        self.assertEqual(self.held(), "s3cret-two")
        self.refused(self.save_id)
        with patch.object(vault, "_register_key", side_effect=OSError("disk")):
            result = vault.intercept_vault_commands('vault set FROM_CHAT "s3cret-chat"')
        self.assertEqual((result.stored, "s3cret-chat" in result.text), (["FROM_CHAT"], False), "the chat path redacts it")
        self.assertIn("not listed", result.text)

    def test_a_security_that_cannot_be_run_writes_nothing(self):
        (self.box / "bin" / "security").unlink()
        with patch.dict(os.environ, {"PATH": str(self.box / "bin")}):
            self.fails("vault_keychain_unreadable")


class TwoProcesses(Box):
    """A typed command and replace_if, or two replace_if, asked for at the same moment in two processes."""

    def pair(self, verb):
        save_id = vault.set_vault_key(KEY, "start").save_id
        return self.child(verb, "typed value"), self.child("replace", "page value", save_id)

    def test_the_typed_command_first_refuses_the_replace(self):
        typed, page = self.pair("typed")
        self.assertEqual(self.finish(typed), "typed alone")
        self.assertRegex(self.finish(page), r"^refused vault_changed: .*nothing was written$")
        self.assertEqual(self.held(), "typed value")

    def test_the_replace_first_is_told_to_the_typed_command_that_replaces_it(self):
        typed, page = self.pair("typed")
        self.assertTrue(self.finish(page).startswith("replaced "))
        self.assertEqual(self.finish(typed), "typed overtook")
        self.assertEqual(self.held(), "typed value")

    def test_a_chat_command_beside_a_replace_never_overwrites_it(self):
        typed, page = self.pair("chat")
        self.assertTrue(self.finish(page).startswith("replaced "))
        self.assertIn("exists already", self.finish(typed))
        self.assertEqual(self.held(), "page value")

    def test_two_chat_commands_creating_one_name_make_exactly_one(self):
        for name in ("NEW_A", "NEW_B", "NEW_C", "NEW_D"):
            both = {value: self.child("chat", value, key=name) for value in ("a", "b")}
            for p in both.values():
                self.go(p)
            stored = [value for value, p in both.items() if "[STORED-IN-KEYCHAIN]" in self.answer(p)]
            self.assertEqual(stored, [self.held(name)])

    def test_released_together_exactly_one_is_told_whichever_comes_first(self):
        for _ in range(6):
            typed, page = self.pair("typed")
            with vault.writer_lock():
                self.go(typed)
                self.go(page)
                time.sleep(0.2)
            told = [self.answer(typed) == "typed overtook", self.answer(page).startswith("refused ")]
            self.assertEqual(sorted(told), [False, True])
            self.assertEqual(self.held(), "typed value")

    def test_two_replaces_of_one_save_make_exactly_one_replacement(self):
        for _ in range(4):
            save_id = vault.set_vault_key(KEY, "start").save_id
            pages = {value: self.child("replace", value, save_id) for value in ("a", "b")}
            for p in pages.values():
                self.go(p)
            won = [value for value, p in pages.items() if self.answer(p).startswith("replaced ")]
            self.assertEqual(won, [self.held()])

    def test_a_write_asked_for_between_the_check_and_the_write_waits_for_the_replacement(self):
        save_id = vault.set_vault_key(KEY, "start").save_id
        typed, check = self.child("typed", "typed value"), vault._require_save

        def checked_then_typed(name, expected):
            check(name, expected)
            self.go(typed)
            time.sleep(0.5)
            self.assertEqual((typed.poll(), self.held()), (None, "start"), "it waits for the lock")
        with patch.object(vault, "_require_save", checked_then_typed):
            vault.replace_if(KEY, save_id, "page value")
        self.assertEqual((self.answer(typed), self.held()), ("typed overtook", "typed value"))

    def test_two_workspaces_replacing_the_same_value_make_exactly_one_replacement(self):
        for _ in range(4):
            save_id = vault.set_vault_key(KEY, "start").save_id
            self.finish(self.child("typed", "start", ws="ws-b"))
            with patch.dict(os.environ, {"SUTANDO_WORKSPACE": str(self.box / "ws-b")}):
                theirs = vault.vault_save_id(KEY)
            pages = {"a": self.child("replace", "a", save_id), "b": self.child("replace", "b", theirs, ws="ws-b")}
            for p in pages.values():
                self.go(p)
            answers = {value: self.answer(p) for value, p in pages.items()}
            self.assertEqual([v for v, a in answers.items() if a.startswith("replaced ")], [self.held()], answers)
            self.assertEqual(sum(a.startswith("refused ") for a in answers.values()), 1, answers)

    def test_a_replace_killed_between_the_write_and_the_index_leaves_the_lock_free_and_nothing_replaceable(self):
        save_id = vault.set_vault_key(KEY, "start").save_id
        self.assertEqual(self.finish(self.child("replace", "page value", save_id, dies=True)), "")
        self.assertEqual((self.held(), vault.vault_save_id(KEY)), ("page value", save_id), "written, not recorded")
        with vault.writer_lock(0):
            pass
        self.refused(save_id, words="no longer holds")
        again = vault.set_vault_key(KEY, "typed value").save_id
        vault.replace_if(KEY, again, "next")
        self.assertEqual(self.held(), "next")

    def test_a_killed_writers_lock_is_held_until_its_write_has_ended(self):
        vault.set_vault_key(KEY, "start")
        self.fault("slow-add")
        first = self.child("typed", "of the killed writer")
        self.go(first)
        while not (self.store / "adding").exists():
            time.sleep(0.02)
        first.kill()
        first.wait()
        with self.assertRaises(vault.VaultBusy):
            with vault.writer_lock(0.3):
                pass
        vault.set_vault_key(KEY, "of the second writer")
        time.sleep(0.5)
        self.assertEqual(self.held(), "of the second writer", "nothing lands after it")

    def test_the_command_line_tool_says_it_too(self):
        save_id = vault.set_vault_key(KEY, "start").save_id
        with vault.writer_lock():
            cli = subprocess.Popen([sys.executable, str(REPO / "skills" / "secret-vault" / "secret-vault.py"), "set", KEY],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                   env=isolated_child_env(**self.env))
            cli.stdin.write("typed value")
            cli.stdin.close()
            time.sleep(2)  # it has read the index and waits for the lock
            vault.replace_if(KEY, save_id, "page value")
        out, err = cli.stdout.read(), cli.stderr.read()
        cli.wait(30)
        cli.stdout.close()
        cli.stderr.close()
        self.assertEqual(out.strip(), f"stored '{KEY}'")
        self.assertIn(vault.OVERTOOK_NOTE, err)


class UserLock(Box):
    def in_workspace(self, name):
        return patch.dict(os.environ, {"SUTANDO_WORKSPACE": str(self.box / name)})

    def old_writer(self, ws, hold, rounds):
        index = self.box / ws / "state" / "secret-vault" / "keys.json"
        index.parent.mkdir(parents=True, exist_ok=True)
        p = subprocess.Popen([sys.executable, "-c", OLD_WRITER, str(REPO / "src"), str(index), "OLD_KEY", str(hold),
                              str(rounds)], stdout=subprocess.PIPE, text=True, env=isolated_child_env(**self.env))
        self.addCleanup(lambda: (p.kill(), p.wait(), p.stdout.close()))
        self.assertEqual(p.stdout.readline().strip(), "held")
        return p

    def test_two_workspaces_of_one_user_share_a_lock(self):
        theirs = self.child("typed", "theirs", ws="ws-b")
        with vault.writer_lock():
            self.go(theirs)
            time.sleep(0.5)
            self.assertIsNone(theirs.poll(), "it waits for this workspace's writer")
            self.assertIsNone(self.held())
        self.assertEqual(self.answer(theirs), "typed alone")

    def test_an_old_version_in_this_workspace_still_excludes_and_is_excluded(self):
        self.old_writer("ws-a", 30, 1)
        with self.assertRaises(vault.VaultBusy):
            with vault.writer_lock(0.2):
                self.fail("taken while an old writer held the workspace's lock")
        with self.in_workspace("ws-b"), vault.writer_lock(0):
            pass  # nor did the failed attempt keep the user's lock

    def test_an_old_save_leaves_an_entry_replace_if_refuses(self):
        vault.set_vault_key("OLD_KEY", "one")
        save_id = vault.vault_save_id("OLD_KEY")
        self.old_writer("ws-a", 0, 1).wait(30)
        with self.assertRaises(vault.VaultChanged):
            vault.replace_if("OLD_KEY", save_id, "two")

    def test_old_and_new_writers_of_two_workspaces_all_finish(self):
        old = [self.old_writer(ws, 0.02, 15) for ws in ("ws-a", "ws-b")]
        new = [self.child("typed", str(n), ws=ws, key=f"NEW_{n}") for n, ws in enumerate(("ws-a", "ws-b") * 3)]
        for p in new:
            self.go(p)
        self.assertEqual([self.answer(p) for p in new], ["typed alone"] * 6)
        for p in old:
            self.assertEqual(p.wait(30), 0)
        for ws, mine in (("ws-a", (0, 2, 4)), ("ws-b", (1, 3, 5))):
            with self.in_workspace(ws):
                self.assertEqual(vault.list_vault_keys(), [f"NEW_{n}" for n in mine] + ["OLD_KEY"], "no entry was lost")

    def test_one_file_for_both_locks_is_taken_once(self):
        home = Path(vault._LEGACY_MANIFEST_PATH).parent
        home.mkdir(parents=True)
        self.index.parent.parent.mkdir(parents=True)
        self.index.parent.symlink_to(home, target_is_directory=True)
        with vault.writer_lock(0):
            pass
        vault.set_vault_key(KEY, "one")


class OnStdin(Box):
    def test_no_value_and_no_fingerprint_key_is_ever_an_argument(self):
        save_id = vault.set_vault_key(KEY, "s3cret-one").save_id
        vault.replace_if(KEY, save_id, "s3cret-two")
        vault.intercept_vault_commands('vault set FROM_CHAT "s3cret-three"')
        log = (self.store / "argv.log").read_text()
        fp_key = fake_security.item(self.store, "sutando-vault-index", "fingerprint-key").read_text()
        self.assertNotIn("s3cret", log)
        self.assertNotIn(fp_key, log)
        self.assertNotIn("add-generic-password", log)
        self.assertEqual((self.held(), self.held("FROM_CHAT")), ("s3cret-two", "s3cret-three"))

    def test_a_value_too_long_for_one_line_is_refused_with_sizes_and_nothing_written(self):
        save_id = vault.set_vault_key(KEY, "one").save_id
        for value in ("x" * 4600, "é" * 1000, "line\n" * 500, '"' * 2500, "\udcff"):
            for attempt in (lambda: vault.set_vault_key(KEY, value), lambda: vault.replace_if(KEY, save_id, value)):
                with self.assertRaises(vault.ValueRefused) as ctx:
                    attempt()
                self.assertTrue(str(ctx.exception).startswith("vault_value_refused: not stored, "))
                self.assertNotIn(value[:4], str(ctx.exception))
        self.assertEqual((self.held(), vault.vault_save_id(KEY)), ("one", save_id))
        vault.set_vault_key(KEY, "x" * 3900)
        self.assertEqual(self.held(), "x" * 3900)

    def test_the_line_holds_exactly_4000_bytes(self):
        from keychain_stdin import LINE_MAX, add_line
        room = LINE_MAX - len(add_line(KEY, "sutando", ""))
        accented = (LINE_MAX - len(add_line(KEY, "sutando", "")) + len('-w ""') - len("-X ")) // 4
        self.assertEqual(LINE_MAX, 4000)
        save_id = vault.set_vault_key(KEY, "one").save_id
        for fits, over in (("x" * room, "x" * (room + 1)), ("x" * (room - 2) + '"', "x" * (room - 1) + '"'),
                           ("\u00e9" * accented, "\u00e9" * (accented + 1))):
            if fits.isascii():
                self.assertEqual(len(add_line(KEY, "sutando", fits).encode()), 4000)
            save_id = vault.replace_if(KEY, save_id, fits)
            self.assertEqual(self.held(), fits)
            for attempt in (lambda: vault.set_vault_key(KEY, over), lambda: vault.replace_if(KEY, save_id, over)):
                with self.assertRaises(vault.ValueRefused):
                    attempt()
            self.assertEqual((self.held(), vault.vault_save_id(KEY)), (fits, save_id))

    def test_a_line_break_or_an_accent_comes_back_as_hex(self):
        for value in ("line\nbreak", "h\u00e9llo"):
            vault.set_vault_key(KEY, value)
            self.assertEqual(vault.get_vault_key(KEY), value.encode("utf-8").hex(), "as docs/connections.md says")

    def test_a_chat_command_refused_for_its_value_is_redacted_and_told_why(self):
        result = vault.intercept_vault_commands(f'vault set {KEY} "{"x" * 4600}"')
        self.assertEqual((result.stored, result.failed), ([], [KEY]))
        self.assertIn("[VAULT-STORE-FAILED]", result.text)
        self.assertIn("too large to write safely (it is 4.6 KB", result.text)
        self.assertNotIn("xxx", result.text)
        self.assertEqual(vault.intercept_vault_commands("vault set K\"Q 'v v'").failed, ["[name]"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
