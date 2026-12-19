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

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skills" / "account-switch" / "scripts" / "account_card.py"
_spec = importlib.util.spec_from_file_location("account_card_seal_python", SCRIPT)
card = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(card)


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
        # This test's own Python: the answer is whatever card_seal finds here, and never an error.
        self.assertIn(card.seal_python({}, sys.executable), (None,))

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
