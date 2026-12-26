#!/usr/bin/env python3
"""The saved sign-in tests against a real macOS Keychain, with made-up sign-ins only.

Runs tests/account-signins-worker-folders.test.py and tests/account-signins-one-store.test.py with `security` being macOS's
own, on a temporary keychain made for each test. While it runs that keychain is the user's default, so it starts only on a
GitHub-hosted Mac: on anyone's own computer it would hide their sign-ins from every program.

Run: .github/workflows/real-keychain.yml
"""
from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HOSTED = (sys.platform == "darwin" and os.environ.get("GITHUB_ACTIONS") == "true"
          and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted")
TESTS = Path(__file__).resolve().parents[1]
SECURITY = "/usr/bin/security"
SUITES = ("account-signins-worker-folders", "account-signins-one-store")
LEAST = 100          # tests that must have run: fewer means that a suite was not found
# The tests move HOME to an empty folder, and macOS keeps the default keychain per home folder.
HOME = os.environ.get("HOME", "")
SHIM = '#!/bin/sh\nprintf "%s\\n" "$*" >> "{log}"\nHOME="{home}" exec "{security}" "$@"\n'


def real(*args: str, ok=(0,)) -> str:
    r = subprocess.run([SECURITY, *args], capture_output=True, text=True, timeout=60,
                       env={**os.environ, "HOME": HOME})
    if r.returncode not in ok:
        raise RuntimeError(f"security {args[0]} exited {r.returncode}: {r.stderr.strip()}")
    return r.stdout


def paths(out: str) -> list:
    return re.findall(r'"([^"]+)"', out)


class RealKeychain:
    """What the tests' own Keychain class does with its stand-in, on a real keychain."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(os.path.realpath(tmp.name))
        self.ws, self.app = root / "ws", root / "app"
        self.ws.mkdir()
        self.app.mkdir()
        self.log, self.db = root / "security.log", str(root / "test.keychain-db")
        (root / "bin").mkdir()
        shim = root / "bin" / "security"
        shim.write_text(SHIM.format(log=self.log, security=SECURITY, home=HOME))
        shim.chmod(0o700)
        real("create-keychain", "-p", "made-up", self.db)
        self.addCleanup(real, "delete-keychain", self.db)
        real("set-keychain-settings", self.db)          # no lock after a while
        real("unlock-keychain", "-p", "made-up", self.db)
        real("list-keychains", "-d", "user", "-s", self.db)
        real("default-keychain", "-d", "user", "-s", self.db)
        env = mock.patch.dict(os.environ, {"PATH": f"{root / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}"})
        env.start()
        self.addCleanup(env.stop)
        # Asked as the code under test asks: anything but the temporary keychain ends the test here.
        now = subprocess.run(["security", "default-keychain"], capture_output=True, text=True, timeout=60).stdout
        self.assertEqual([os.path.realpath(p) for p in paths(now)], [self.db])

    def items(self):
        found = []
        for part in real("dump-keychain", self.db).split("keychain: ")[1:]:
            at = {k: re.search(rf'"{k}"<blob>="([^"]*)"', part) for k in ("svce", "acct")}
            if all(at.values()):
                service, account = at["svce"].group(1), at["acct"].group(1)
                secret = real("find-generic-password", "-s", service, "-a", account, "-w", self.db).rstrip("\n")
                found.append({"s": service, "a": account, "p": secret})
        return found

    def freeze(self, service):
        self.skipTest("a real Keychain does not say that it wrote what it did not")

    def drop_item(self, service, account=None):
        for item in self.items():
            if item["s"] == service and account in (None, item["a"]):
                real("delete-generic-password", "-s", service, "-a", item["a"], self.db)

    def put_item(self, service, secret, account="me"):
        self.drop_item(service)
        real("add-generic-password", "-s", service, "-a", account, "-w", secret, self.db)


def load(name: str):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), TESTS / f"{name}.test.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> int:
    if not HOSTED:
        print("Not run: this makes a temporary keychain the default one, so it starts only on a GitHub-hosted Mac.")
        return 2
    sys.path.insert(0, str(TESTS))
    listed, default = paths(real("list-keychains", "-d", "user")), paths(real("default-keychain", "-d", "user", ok=(0, 44)))
    suite, seen = unittest.TestSuite(), set()
    for name in SUITES:
        module = load(name)
        base = getattr(module, "one", module).Keychain
        for method in ("setUp", "items", "freeze", "drop_item", "put_item"):
            setattr(base, method, vars(RealKeychain)[method])
        for test in (t for case in unittest.defaultTestLoader.loadTestsFromModule(module) for t in case):
            if test.id() not in seen:
                seen.add(test.id())
                suite.addTest(test)
    try:
        got = unittest.TextTestRunner(verbosity=2).run(suite)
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
