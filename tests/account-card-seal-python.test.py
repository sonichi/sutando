#!/usr/bin/env python3
"""Add account… on a self-run Claude core seals the sign-in code even when the core's `python3` has no
`cryptography` (a fresh desktop install: the engine's own Python, or Homebrew's ahead of it on PATH).

- `seal_python` (account_card.py): which interpreter the card script runs again with, when this one cannot
  seal: SUTANDO_PY, else the Python bundled beside the engine; never itself, never twice.
- The script itself, run with no site-packages: it re-runs under SUTANDO_PY with the same arguments.

Run: python3 tests/account-card-seal-python.test.py
"""
from __future__ import annotations

import importlib.util
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skills" / "account-switch" / "scripts" / "account_card.py"
_spec = importlib.util.spec_from_file_location("account_card_seal_python", SCRIPT)
card = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(card)
from ag2_sparrow import card_seal  # noqa: E402  (account_card put the package on the path)


def _runnable(folder: Path, name: str, body: str) -> str:
    path = folder / name
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


class SealPython(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.engine_py = _runnable(self.tmp, "python3", "#!/bin/sh\nexit 0\n")

    def test_an_interpreter_that_can_seal_stays(self):
        self.assertIsNone(card.seal_python({"SUTANDO_PY": self.engine_py}, "/usr/bin/python3", lambda: True))

    def test_one_that_cannot_runs_again_with_the_engines(self):
        self.assertEqual(card.seal_python({"SUTANDO_PY": self.engine_py}, "/opt/homebrew/bin/python3", lambda: False),
                         self.engine_py)

    def test_never_itself_never_twice_never_one_that_cannot_run(self):
        self.assertIsNone(card.seal_python({"SUTANDO_PY": self.engine_py}, self.engine_py, lambda: False))
        self.assertIsNone(card.seal_python({"SUTANDO_PY": self.engine_py, card.SEAL_REEXEC_ENV: "1"},
                                           "/opt/homebrew/bin/python3", lambda: False))
        plain = self.tmp / "not-runnable"
        plain.write_text("")
        self.assertIsNone(card.seal_python({"SUTANDO_PY": str(plain)}, "/opt/homebrew/bin/python3", lambda: False))
        self.assertIsNone(card.seal_python({}, "/opt/homebrew/bin/python3", lambda: False))

    def test_the_default_check_asks_card_seal(self):
        env = {"SUTANDO_PY": self.engine_py}
        with mock.patch.object(card_seal, "_bundled_crypto", side_effect=ImportError("none")):
            self.assertEqual(card.seal_python(env, "/opt/homebrew/bin/python3"), self.engine_py)
        with mock.patch.object(card_seal, "_bundled_crypto", return_value=None):
            self.assertIsNone(card.seal_python(env, "/opt/homebrew/bin/python3"))


class BundledFolder(unittest.TestCase):
    """card_seal._bundled_crypto: installed first, else the app's folder last on the path, and a folder that does
    not load in this Python leaves the path and the modules as they were."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.path = list(sys.path)
        self.addCleanup(lambda: sys.path.__setitem__(slice(None), self.path))

    def folder(self, name: str) -> str:
        d = self.tmp / name
        (d / "cryptography").mkdir(parents=True)
        return str(d)

    def test_installed_is_used_and_nothing_is_added(self):
        card_seal._bundled_crypto(load=lambda: None, dirs=[self.folder("app")])
        self.assertEqual(sys.path, self.path)

    def test_the_first_folder_that_loads_is_put_last(self):
        bad, good = self.folder("other-python"), self.folder("app")
        missing = str(self.tmp / "absent")

        def load():
            if good not in sys.path:
                sys.modules["cryptography.half_loaded_by_test"] = object()
                raise ImportError("not here")

        card_seal._bundled_crypto(load=load, dirs=[missing, bad, good])
        self.assertEqual(sys.path[-1], good)
        self.assertNotIn(bad, sys.path)
        self.assertNotIn(missing, sys.path)
        sys.modules.pop("cryptography.half_loaded_by_test", None)

    def test_none_loads_the_error_is_raised_and_only_what_it_loaded_goes(self):
        sys.modules["cryptography.kept_by_test"] = kept = object()
        self.addCleanup(lambda: sys.modules.pop("cryptography.kept_by_test", None))

        folder = self.folder("a")

        def load():
            if folder in sys.path:
                sys.modules["cryptography.half_loaded_by_test"] = object()
            raise ImportError("wrong build")

        with self.assertRaisesRegex(ImportError, "wrong build"):
            card_seal._bundled_crypto(load=load, dirs=[folder])
        self.assertEqual(sys.path, self.path)
        self.assertNotIn("cryptography.half_loaded_by_test", sys.modules)
        self.assertIs(sys.modules["cryptography.kept_by_test"], kept)

    def test_a_folder_already_on_the_path_is_not_added_twice(self):
        d = self.folder("app")
        sys.path.append(d)
        with self.assertRaises(ImportError):
            card_seal._bundled_crypto(load=self.fail_load, dirs=[d])
        self.assertEqual(sys.path.count(d), 1)

    @staticmethod
    def fail_load():
        raise ImportError("no")

    def test_without_cryptography_a_key_is_made_and_opened_with_the_folder(self):
        import cryptography
        shipped = os.path.dirname(os.path.dirname(cryptography.__file__))
        code = ("import os, sys, tempfile\nsys.path.insert(0, %r)\nfrom ag2_sparrow import card_seal as cs\n"
                "try:\n    import cryptography\n    print('had it')\nexcept ImportError:\n    print('none')\n"
                "cs._bundled_crypto_dirs = lambda: [%r]\nd = tempfile.mkdtemp()\n"
                "k = cs.new_key(os.path.join(d, 'seal'))\nv = cs.seal(k['key'], 'code', cs.binding('c', 'a'))\n"
                "print(cs.open_value(os.path.join(d, 'seal'), v, cs.binding('c', 'a')))\nprint(sys.path[-1] == %r)\n"
                ) % (str(ROOT / "packages" / "ag2-sparrow"), shipped, shipped)
        done = subprocess.run([sys.executable, "-S", "-I", "-c", code], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.split(), ["none", "code", "True"])

    def test_the_folders_looked_at_skip_an_empty_prefix(self):
        with mock.patch.object(card_seal.sys, "prefix", ""), \
                mock.patch.object(card_seal.sys, "base_prefix", "/app/engine/runtime/python"), \
                mock.patch.object(card_seal.sys, "executable", "/app/engine/runtime/python/bin/python3"):
            self.assertEqual(card_seal._bundled_crypto_dirs(), ["/app/engine/runtime/sparrow-crypto"])
        with mock.patch.object(card_seal.sys, "prefix", "/agents/venv"), \
                mock.patch.object(card_seal.sys, "base_prefix", "/app/engine/runtime/python"), \
                mock.patch.object(card_seal.sys, "executable", "/agents/venv/bin/python3"):
            self.assertEqual(card_seal._bundled_crypto_dirs()[:2],
                             ["/agents/sparrow-crypto", "/app/engine/runtime/sparrow-crypto"])

    def test_the_script_without_cryptography_reruns_under_sutando_py_with_its_arguments(self):
        out = self.tmp / "argv"
        engine = _runnable(self.tmp, "engine-python3",
                           f"#!/bin/sh\necho \"$@\" > {out}\necho \"${card.SEAL_REEXEC_ENV}\" >> {out}\n")
        env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
        env.update({"SUTANDO_PY": engine})
        env.pop(card.SEAL_REEXEC_ENV, None)
        # No site-packages and no app folder found: this Python cannot seal, as Homebrew's on a fresh install.
        code = ("import runpy, sys\nsys.path.insert(0, %r)\nfrom ag2_sparrow import card_seal\n"
                "card_seal._bundled_crypto_dirs = lambda: []\nsys.argv = [%r, 'status']\n"
                "runpy.run_path(%r, run_name='__main__')\n") % (str(ROOT / "packages" / "ag2-sparrow"), str(SCRIPT), str(SCRIPT))
        done = subprocess.run([sys.executable, "-S", "-c", code], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        argv, flag = out.read_text().splitlines()
        self.assertEqual(argv, f"{SCRIPT} status")
        self.assertEqual(flag, "1")


if __name__ == "__main__":
    unittest.main()
