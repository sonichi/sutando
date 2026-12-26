#!/usr/bin/env python3
"""The vault's tests against a real macOS Keychain, with made-up values only.

Runs tests/vault-replace-if.test.py, tests/vault-saves.test.py and update_token's cases of tests/connections.test.py
with the stand-in's place taken by macOS's own `security`, on a temporary keychain made for each test, then the cases
only a real Keychain can answer (`RealOnly`). The faults the tests ask for (a hang, a refusal, a slow write) are made
around the real command.

It starts only on a GitHub-hosted Mac, since the temporary keychain is the user's default while it runs. The `security`
the code under test finds asks before every command which keychain is the default, and does nothing unless it is the
temporary one.

Run: .github/workflows/real-keychain-vault.yml
"""
from __future__ import annotations

import importlib.util
import json
import os
import plistlib
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
TESTS = HERE.parent


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


machine = load("real_keychain_run", HERE / "run.py")       # first: it keeps the machine's own HOME
SECURITY, real, paths = machine.SECURITY, machine.real, machine.paths
HOSTED = machine.HOSTED and machine.HOME == "/Users/runner"
LEAST = 90           # tests that must have run: fewer means that a suite was not found
PASSWORD = "made-up"

# `security` for the code under test. Faults are files in BOX, named as fake_security.py names them.
SHIM = """#!{python} -IS
import json, os, subprocess, sys, time
SECURITY, BOX, DB = {security!r}, {box!r}, {db!r}
env = dict(os.environ, HOME={home!r})
args, fault = sys.argv[1:], set(os.listdir(BOX))
now = subprocess.run([SECURITY, "default-keychain"], stdin=subprocess.DEVNULL, capture_output=True, text=True, env=env).stdout
if os.path.realpath(now.strip().strip('"')) != DB:
    sys.stderr.write("refused: the default keychain is not the temporary one\\n")
    sys.exit(99)
with open(os.path.join(BOX, "argv.log"), "a") as log:
    log.write(json.dumps(args) + "\\n")
def command(words, **kw):
    return subprocess.run([SECURITY, *words], env=env, close_fds=False, **kw).returncode
def note(name):
    open(os.path.join(BOX, name), "w").close()
verb = "add" if args == ["-i"] else args[0].split("-")[0]
if verb == "add":
    if "slow-add" in fault:
        os.unlink(os.path.join(BOX, "slow-add"))
        note("adding")
        time.sleep(3)
    if "lose-add" in fault:
        import shlex
        words = shlex.split(sys.stdin.read())
        command(["delete-generic-password", "-a", words[words.index("-a") + 1], "-s", words[words.index("-s") + 1]],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        sys.exit(0)
    if "lock-before-add" in fault:
        command(["lock-keychain", DB])
        note("locked")
    if "hang-find-after-add" in fault:
        note("hang-find")
    if fault & {{"hang-add", "fail-add", "lock-after-add"}}:
        code = 0
        if "commits" in fault or "lock-after-add" in fault:
            code = command(args)
        if "lock-after-add" in fault:
            command(["lock-keychain", DB])
            sys.exit(code)
        if "hang-add" in fault:
            time.sleep(60)
        sys.exit(0 if "exit-0" in fault else 1)
if verb == "find" and "lock-after-look" in fault and "fingerprint-key" in args:
    code = command(args)
    command(["lock-keychain", DB])
    sys.exit(code)
if verb == "find" and "hang-find" in fault or ("hang-find-key" in fault and "fingerprint-key" in args):
    time.sleep(60)
if verb == "delete":
    if "hang-delete" in fault:
        time.sleep(60)
    if "fail-delete" in fault:
        sys.exit(1)
os.execve(SECURITY, [SECURITY, *args], env)
"""


# What Security.framework says of the default keychain, in a process of its own: status bits 1 unlocked, 2 readable,
# 4 writable; the time it took; the kind of session it was asked in; then what `security` really does there.
STATUS = """
import ctypes, json, subprocess, sys, time
out, tries = sys.argv[1], json.loads(sys.argv[2])
sec = ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")
def asked():
    started, ref, status = time.monotonic(), ctypes.c_void_p(), ctypes.c_uint32()
    found = sec.SecKeychainCopyDefault(ctypes.byref(ref))
    said = sec.SecKeychainGetStatus(ref, ctypes.byref(status)) if found == 0 else None
    return {"codes": [found, said], "status": status.value, "seconds": round(time.monotonic() - started, 4)}
session = subprocess.run(["/bin/launchctl", "managername"], capture_output=True, text=True).stdout.strip()
told = {"session": session, **asked()}
for name, argv, stdin in tries:
    started = time.monotonic()
    try:
        r = subprocess.run(["/usr/bin/security", *argv], input=stdin, capture_output=True, text=True, timeout=8)
        end = f"exit {r.returncode}"
    except subprocess.TimeoutExpired:
        end = "waited"
    told[name] = [end, round(time.monotonic() - started, 2)]
if tries:
    told["status afterwards"] = asked()["status"]
open(out + ".part", "w").write(json.dumps(told))
import os
os.rename(out + ".part", out)
"""
MACHINE_ENV = {**os.environ, "HOME": machine.HOME}


def status(folder: Path, screen: bool, *tries) -> dict:
    """STATUS run here, or as a job of the user's background session, which has no window server."""
    label = f"net.sutando.test.{time.monotonic_ns()}"
    out, job, domain = folder / f"{label}.json", folder / f"{label}.plist", f"user/{os.getuid()}"
    argv = [sys.executable, "-c", STATUS, str(out), json.dumps(tries)]
    if screen:
        subprocess.run(argv, timeout=60, env=MACHINE_ENV)
        return json.loads(out.read_text())
    job.write_bytes(plistlib.dumps({"Label": label, "ProgramArguments": argv, "RunAtLoad": True,
                                    "LimitLoadToSessionType": "Background",
                                    "EnvironmentVariables": {"HOME": machine.HOME}}))
    subprocess.run(["/bin/launchctl", "bootstrap", domain, str(job)], capture_output=True, timeout=30)
    try:
        for _ in range(500):
            if out.exists():
                return json.loads(out.read_text())
            time.sleep(0.1)
        raise RuntimeError("the job of the background session gave no answer")
    finally:
        subprocess.run(["/bin/launchctl", "bootout", f"{domain}/{label}"], capture_output=True, timeout=30)


class Current:
    db = ""


def install(bindir, store) -> None:
    """fake_security.install, with a real keychain of its own for the test."""
    if not HOSTED:
        raise RuntimeError("only on a GitHub-hosted Mac")
    Path(bindir).mkdir(parents=True, exist_ok=True)
    Path(store).mkdir(parents=True, exist_ok=True)
    Current.db = os.path.realpath(Path(store).parent / "test.keychain-db")
    real("create-keychain", "-p", PASSWORD, Current.db)
    real("set-keychain-settings", Current.db)              # no lock after a while
    unlock()
    real("list-keychains", "-d", "user", "-s", Current.db)
    real("default-keychain", "-d", "user", "-s", Current.db)
    if [os.path.realpath(p) for p in paths(real("default-keychain"))] != [Current.db]:
        raise RuntimeError("the temporary keychain did not become the default one")
    shim = Path(bindir) / "security"
    shim.write_text(SHIM.format(python=sys.executable, security=SECURITY, box=str(store), db=Current.db, home=machine.HOME))
    shim.chmod(0o755)


def unlock() -> None:
    real("unlock-keychain", "-p", PASSWORD, Current.db)


class Item:
    """fake_security.item: one item of the temporary keychain, read and written past the code under test."""

    def __init__(self, store, account: str, service: str):
        self.at = ("-a", account, "-s", service)

    def exists(self) -> bool:
        r = subprocess.run([SECURITY, "find-generic-password", *self.at, Current.db], capture_output=True, timeout=60,
                           env={**os.environ, "HOME": machine.HOME})
        if r.returncode not in (0, 44):
            raise RuntimeError(f"security exited {r.returncode}")
        return r.returncode == 0

    def read_bytes(self) -> bytes:
        """What the item holds: `-g` marks a value it prints as hex, which `-w` does not."""
        r = subprocess.run([SECURITY, "find-generic-password", "-g", *self.at, Current.db], capture_output=True, text=True,
                           timeout=60, env={**os.environ, "HOME": machine.HOME})
        said = next(line for line in r.stderr.splitlines() if line.startswith("password: "))[len("password: "):]
        return bytes.fromhex(said.split()[0][2:]) if said.startswith("0x") else said[1:-1].encode()

    def read_text(self) -> str:
        return self.read_bytes().decode("utf-8")

    def write_text(self, value: str) -> None:
        real("add-generic-password", "-U", *self.at, "-w", value, Current.db)

    def unlink(self) -> None:
        real("delete-generic-password", *self.at, Current.db)


def drop_keychain(db: str) -> None:
    real("delete-keychain", db)


class RealItems:
    """The dict of connections.test.py's Keychain double, over the temporary keychain."""

    def __getitem__(self, service: str) -> str:
        return Item(None, "sutando", service).read_text()

    def __setitem__(self, service: str, value: str) -> None:
        Item(None, "sutando", service).write_text(value)


class RealDouble:
    """What the update_token cases set on their Keychain double."""

    def __init__(self):
        self.items = RealItems()

    @property
    def fail_find(self) -> bool:
        return False

    @fail_find.setter
    def fail_find(self, on: bool) -> None:
        real("lock-keychain", Current.db)


def suites():
    """(the vault's two test modules, update_token's cases, RealOnly), each over the real keychain."""
    sys.path.insert(0, str(TESTS))
    saves = load("vault_saves_tests", TESTS / "vault-saves.test.py")
    replace = load("vault_replace_if_tests_alone", TESTS / "vault-replace-if.test.py")
    connections = load("connections_tests", TESTS / "connections.test.py")
    from _helpers import fake_security
    fake_security.install, fake_security.item = install, Item
    for box in (saves.Box, replace.Box):
        def set_up(self, before=box.setUp):
            before(self)
            self.addCleanup(drop_keychain, Current.db)
        box.setUp = set_up

    class UpdateTokenOnARealKeychain(connections.VaultPartialWrite):
        def setUp(self):
            connections.Base.setUp(self)
            self.add()
            self.add(connections.TOKEN_B, fetch=connections.agents("@s:beta-fixture.net"))
            import vault_intercept
            self.vi, self.spawned = vault_intercept, []
            tmp = tempfile.TemporaryDirectory()         # not self.tmp: that one goes before the keychain does
            self.addCleanup(tmp.cleanup)
            box = Path(os.path.realpath(tmp.name))
            install(box / "bin", box / "store")
            self.addCleanup(drop_keychain, Current.db)
            self.keychain = RealDouble()
            for name, value in self.vault.store.items():
                self.keychain.items[name] = value
            manifest = self.ws / "vault-keys.json"
            self.patches = [mock.patch.dict(os.environ, {"PATH": f"{box / 'bin'}{os.pathsep}{os.environ['PATH']}"}),
                            mock.patch.object(vault_intercept, "_manifest_path", lambda: str(manifest))]
            for p in self.patches:
                p.start()
            self.vault = connections.C._VaultIntercept()
            self.bridge = connections.bridge_lease.start(self.ws, "beta-fixture-net")
            self.children.append(self.bridge)

        def test_a_restore_that_fails_says_the_read_back_found_the_new_code(self):
            self.skipTest("a real Keychain cannot be told to refuse the second write only")

    A, B, C, KEY = saves.A, saves.B, saves.C, saves.KEY
    OLD, NEW, vault, vault_saves = saves.OLD, saves.NEW, saves.vault, saves.vault_saves
    import keychain_stdin

    class RealOnly(saves.Requests):
        def raw(self):
            return Item(None, "sutando", KEY).read_text()

        def test_values_come_back_as_they_were(self):
            """Only a real `security -i` and `-w` show what the quoting and the hex are worth."""
            seen = "none"
            for n, value in enumerate(("plain", 'quotes " and \' and `', "back\\slash \\\\ two", "$HOME $(date) %s !", "-w -U -a x",
                                       "a  double  space", "ends in a backslash\\", "café", "日本語 \U0001f511",
                                       "two\nlines", "tab\tand\rreturn", "0x6162", "6162", "#; & | > <")):
                with self.subTest(value=value):
                    request = f"request-value-{n:04d}"
                    self.assertEqual(self.ask("set", request, seen, value=value + "\n"), (0, "saved"))
                    self.assertEqual(self.raw(), value)
                    self.assertEqual(self.ask("check", request, seen), (0, "saved"))
                    rc, out = self.cli("get", KEY)
                    self.assertEqual((rc, out), (0, vault._as_read(value) + "\n"))
                    self.assertEqual(self.ask("set", B, A, value=NEW), (10, "newer"))
                    seen = request
            self.assertEqual(self.ask("remove", C, seen), (0, "absent"))
            self.assertIsNone(self.held())

        def test_values_near_the_line_limit(self):
            room = keychain_stdin.LINE_MAX - len(keychain_stdin.add_line(KEY, "sutando", "").encode())
            seen = "none"
            for n, (kind, fits, over) in enumerate((
                    ("letters", "x" * room, "x" * (room + 1)),
                    ("quotes", '"' * (room // 2), '"' * (room // 2 + 1)),
                    ("hex", "\n" * ((room + 1) // 2 - 1), "\n" * (room // 2 + 2)))):
                with self.subTest(kind):
                    request = f"request-limit-{n:04d}"
                    self.assertEqual(self.ask("set", request, seen, value=fits + "\n"), (0, "saved"))
                    self.assertEqual(self.raw(), fits)
                    seen = request
                    self.assertEqual(self.ask("set", B, seen, value=over + "\n"), (2, ""))
                    self.assertEqual(self.raw(), fits)

        def test_a_locked_keychain(self):
            self.ask("set", A, "none", value=OLD)
            real("lock-keychain", Current.db)
            started = time.monotonic()
            self.assertEqual(self.ask("check", A, "none"), (0, "unknown"))
            self.assertEqual(self.ask("set", B, A, value=NEW), (11, ""))
            self.assertEqual(self.ask("remove", B, A), (11, ""))
            self.assertEqual(self.cli("current", KEY), (11, ""))
            self.assertEqual(self.cli("get", KEY)[0], 1)
            print(f"[five commands on a locked keychain: {time.monotonic() - started:.1f} s]", flush=True)
            unlock()
            self.assertEqual(self.raw(), OLD)
            self.assertEqual(self.ask("check", A, "none"), (0, "saved"))
            self.assertEqual(self.ask("set", B, A, value=NEW), (0, "saved"))

        def test_a_plain_save_on_a_locked_keychain_never_says_stored(self):
            self.ask("set", A, "none", value=OLD)
            real("lock-keychain", Current.db)
            rc, out = self.cli("set", KEY, value=NEW)
            self.assertEqual((rc, out), (1, ""))
            print(f"[a plain save on a locked keychain said: {self.said.strip()}]", flush=True)
            unlock()
            print(f"[and the {'old' if self.raw() == OLD else 'new'} value is there]", flush=True)
            self.assertIn(self.raw(), (OLD, NEW))
            if self.raw() == NEW:
                self.assertIn("vault_keychain_state_unknown", self.said)

        def test_locked_just_after_the_write(self):
            """The value is there and nobody can read it back: unknown, and `check` tells once it can."""
            self.ask("set", A, "none", value=OLD)
            self.fault("lock-after-add")
            self.assertEqual(self.ask("set", B, A, value=NEW), (12, "unknown"))
            self.assertEqual(self.ask("check", B, A), (0, "unknown"))
            self.heal("lock-after-add")
            unlock()
            self.assertEqual(self.raw(), NEW)
            self.assertEqual(self.ask("check", B, A), (0, "saved"))

        def test_whether_it_is_locked_can_be_asked_without_waiting(self):
            """SecKeychainGetStatus tells at once and asks nobody."""
            for locked in (False, True, False):
                real("lock-keychain", Current.db) if locked else unlock()
                said = status(self.box, True)
                print(f"[locked={locked}: {json.dumps(said)}]", flush=True)
                with self.subTest(locked=locked):
                    self.assertEqual((said["codes"], bool(said["status"] & 1)), ([0, 0], not locked))
                    self.assertLess(said["seconds"], 1)

        def test_a_session_without_a_screen_has_a_lock_of_its_own(self):
            """Unlocked for the person at the screen is not unlocked there; the status says so, and `security` agrees."""
            self.ask("set", A, "none", value=OLD)
            find = ["find", ["find-generic-password", "-a", "sutando", "-s", KEY, "-w"], ""]
            add = ["add", ["-i"], keychain_stdin.add_line("PROBE", "sutando", NEW)]
            told = status(self.box, False, find, add)
            print(f"[no screen, unlocked at the screen: {json.dumps(told)}]", flush=True)
            opened = status(self.box, False, ["unlock", ["unlock-keychain", "-p", PASSWORD, Current.db], ""], find, add)
            print(f"[no screen, then unlocked there too: {json.dumps(opened)}]", flush=True)
            at_the_screen = status(self.box, True, find)
            print(f"[at the screen afterwards: {json.dumps(at_the_screen)}]", flush=True)
            for said in (told, at_the_screen):
                self.assertEqual(said["codes"], [0, 0])
                self.assertLess(said["seconds"], 1)
                self.assertEqual(bool(said["status"] & 1), said["find"][0] == "exit 0", "the status is what `security` meets")
            self.assertEqual(self.raw(), OLD)

        def test_what_show_keychain_info_does(self):
            """Told, not judged: on a locked keychain it may ask the person."""
            for locked in (False, True):
                real("lock-keychain", Current.db) if locked else unlock()
                started = time.monotonic()
                try:
                    r = subprocess.run([SECURITY, "show-keychain-info", Current.db], capture_output=True, text=True,
                                       timeout=8, env=MACHINE_ENV)
                    said = f"exit {r.returncode}, {r.stderr.strip().replace(Current.db, 'KEYCHAIN')!r}"
                except subprocess.TimeoutExpired:
                    said = "no answer, stopped"
                print(f"[show-keychain-info, locked={locked}: {said}, {time.monotonic() - started:.2f} s]", flush=True)
            unlock()

        def agents(self) -> str:
            """The programs that could still be waiting for an answer."""
            r = subprocess.run(["/bin/ps", "-axo", "comm"], capture_output=True, text=True)
            return ", ".join(sorted({os.path.basename(c) for c in r.stdout.splitlines()
                                     if os.path.basename(c) in ("security", "SecurityAgent")})) or "none"

        def test_a_save_stopped_at_a_locked_keychain_does_not_go_through_after_the_unlock(self):
            seen = "none"
            print(f"[before: running: {self.agents()}]", flush=True)
            for n in range(1):
                old, new, first, second = f"made-up-old {n}", f"made-up-new {n}", f"request-first-{n:04d}", f"request-late-{n:04d}"
                self.assertEqual(self.ask("set", first, seen, value=old), (0, "saved"))
                line = keychain_stdin.add_line(KEY, "sutando", new)
                real("lock-keychain", Current.db)
                started = time.monotonic()
                with self.assertRaises(subprocess.TimeoutExpired):      # as the vault stops it, but the lock came first
                    subprocess.run([SECURITY, "-i"], input=line.encode(), capture_output=True, timeout=15, env=MACHINE_ENV)
                print(f"[round {n}: stopped after {time.monotonic() - started:.1f} s; still running: {self.agents()}]", flush=True)
                self.assertEqual(self.ask("check", second, first), (0, "unknown"))
                unlock()
                there = []
                for wait in (0, 3, 12):
                    time.sleep(wait)
                    there.append("old" if self.raw() == old else "new")
                print(f"[round {n}: after the unlock, at once, 3 s and 15 s later: {there}]", flush=True)
                self.assertEqual(there, ["old"] * 3)
                self.assertEqual(self.ask("check", second, first), (0, "unchanged"))
                seen = first

        def test_a_save_locked_between_the_look_and_the_write(self):
            """The whole way through the vault: the keychain locks just before `security` writes."""
            self.ask("set", A, "none", value=OLD)
            self.fault("lock-before-add")
            started = time.monotonic()
            self.assertEqual(self.ask("set", B, A, value=NEW), (12, "unknown"))
            print(f"[a save that met the lock answered after {time.monotonic() - started:.1f} s]", flush=True)
            self.assertEqual(self.ask("check", B, A), (0, "unknown"))
            self.heal("lock-before-add")
            unlock()
            time.sleep(5)
            self.assertEqual(self.raw(), OLD)
            self.assertEqual(self.ask("check", B, A), (0, "unchanged"))

        def test_a_save_whose_engine_is_gone_waits_for_the_question_not_for_the_unlock(self):
            """Nobody stops this `security`. The first run of this file showed that it does not go on when the keychain
            is unlocked elsewhere: it waits until its question is answered or it ends, and the vault waits with it."""
            self.ask("set", A, "none", value=OLD)
            self.fault("lock-before-add")
            p = self.request("set", B, A, value=NEW)
            while not (self.store / "locked").exists():
                time.sleep(0.05)
            time.sleep(1)
            p.kill()
            p.wait()
            self.heal("lock-before-add")
            unlock()
            with mock.patch.object(vault_saves, "LOCK_WAIT_S", 10):
                self.assertEqual(vault_saves.check(KEY, B, A), (0, "unknown", "the writer lock is not free"))
            left = subprocess.run(["/usr/bin/pgrep", "-x", "security"], capture_output=True, text=True).stdout.split()
            print(f"[engine gone, unlocked elsewhere 10 s ago: {len(left)} `security` still waiting; "
                  f"the {'old' if self.raw() == OLD else 'new'} value is there]", flush=True)
            for pid in left:
                os.kill(int(pid), 15)
            word = self.ask("check", B, A)[1]
            print(f"[that `security` ended: check says {word}]", flush=True)
            self.assertEqual((word, self.raw()), ("unchanged", OLD))

        def test_the_items_have_the_names_the_code_says(self):
            self.ask("set", A, "none", value=OLD)
            self.assertTrue(Item(None, "sutando", KEY).exists())
            self.assertTrue(Item(None, "sutando-vault-index", "fingerprint-key").exists())
            self.assertEqual(real("dump-keychain", Current.db).count('"svce"<blob>='), 2)

        def test_nothing_is_done_when_another_keychain_is_the_default(self):
            """The guard of this file itself."""
            self.ask("set", A, "none", value=OLD)
            other = str(Path(Current.db).with_name("other.keychain-db"))
            real("create-keychain", "-p", PASSWORD, other)
            self.addCleanup(drop_keychain, other)
            real("default-keychain", "-d", "user", "-s", other)
            self.assertEqual(self.ask("set", B, A, value=NEW), (11, ""))
            self.assertEqual(self.cli("set", KEY, value=NEW)[0], 1)
            self.assertEqual(real("dump-keychain", other).count('"svce"<blob>='), 0)
            real("default-keychain", "-d", "user", "-s", Current.db)
            self.assertEqual(self.raw(), OLD)

    class LockedKeychain(saves.Requests):
        """The answer `locked`. The other cases run in an empty home folder, where macOS knows no default keychain and
        the code cannot tell; these run in the machine's own, as a person's engine does."""

        def setUp(self):
            super().setUp()
            self.env["HOME"] = machine.HOME
            p = mock.patch.dict(os.environ, {"HOME": machine.HOME})
            p.start()
            self.addCleanup(p.stop)

        def test_nothing_is_tried_on_a_locked_keychain(self):
            self.assertEqual(self.ask("set", A, "none", value=OLD), (0, "saved"))
            real("lock-keychain", Current.db)
            log = (self.store / "argv.log").read_text()
            started = time.monotonic()
            for verb, value in (("set", NEW), ("remove", None), ("check", None)):
                self.assertEqual(self.ask(verb, B, A, value=value), (15, "locked"))
            self.assertEqual(self.cli("current", KEY), (15, "1 locked\n"))
            took = time.monotonic() - started
            for args, value in ((("set", KEY), NEW), (("delete", KEY), None)):
                self.assertEqual(self.cli(*args, value=value), (1, ""))
                self.assertIn("vault_keychain_locked", self.said)
            print(f"[locked: four requests answered in {took:.1f} s; still running: {RealOnly.agents(self)}]", flush=True)
            self.assertEqual((self.store / "argv.log").read_text(), log, "`security` was never started")
            unlock()
            self.assertEqual(self.held(), OLD)
            self.assertEqual(self.ask("check", A, "none"), (0, "saved"))
            self.assertEqual(self.ask("set", B, A, value=NEW), (0, "saved"), "the same request may be sent again")

        def test_locked_between_the_look_and_the_write(self):
            self.ask("set", A, "none", value=OLD)
            self.fault("lock-after-look")
            self.assertEqual(self.ask("set", B, A, value=NEW), (15, "locked"))
            self.heal("lock-after-look")
            unlock()
            self.assertEqual((self.held(), self.saves()["unsettled"]), (OLD, {}))
            self.assertEqual(self.ask("check", B, A), (0, "unchanged"))

        def test_locked_just_after_the_write_stays_unknown_until_the_unlock(self):
            self.ask("set", A, "none", value=OLD)
            self.fault("lock-after-add")
            self.assertEqual(self.ask("set", B, A, value=NEW), (12, "unknown"))
            self.heal("lock-after-add")
            self.assertEqual(self.ask("check", B, A), (15, "locked"))
            unlock()
            self.assertEqual(self.ask("check", B, A), (0, "saved"))

    loader = unittest.defaultTestLoader
    found = [t for module in (replace, saves) for case in loader.loadTestsFromModule(module) for t in case
             if not type(t).__name__.endswith("Here")]          # the same cases again, in one process
    for case in (UpdateTokenOnARealKeychain, RealOnly, LockedKeychain):
        own = [n for n in loader.getTestCaseNames(case)
               if case is UpdateTokenOnARealKeychain or n in vars(case)]
        found += [case(n) for n in own]
    return found


def main() -> int:
    if not HOSTED:
        print("Not run: this makes a temporary keychain the default one, so it starts only on a GitHub-hosted Mac.")
        return 2
    listed, default = paths(real("list-keychains", "-d", "user")), paths(real("default-keychain", "-d", "user", ok=(0, 44)))
    suite, seen = unittest.TestSuite(), set()
    for test in suites():
        if test.id().split(".", 1)[1] not in seen:
            seen.add(test.id().split(".", 1)[1])
            suite.addTest(test)
    try:
        got = unittest.TextTestRunner(verbosity=2, durations=None).run(suite) if sys.version_info >= (3, 12) else \
            unittest.TextTestRunner(verbosity=2).run(suite)
    finally:
        try:
            if default:
                real("default-keychain", "-d", "user", "-s", default[0])
        finally:
            real("list-keychains", "-d", "user", "-s", *listed)
    if got.testsRun < LEAST:
        print(f"Only {got.testsRun} tests ran; at least {LEAST} were expected.")
        return 1
    return 0 if got.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
