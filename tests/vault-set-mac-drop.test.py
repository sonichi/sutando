#!/usr/bin/env python3
"""The menu-bar app's hotkey drop removes a `vault set` before the task file and the notification.

The wiring is read from the source everywhere. The function itself runs only where swiftc does: CI has none.
"""

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
from _helpers.os_probes import SWIFTC_SKIP_REASON, swiftc_usable
from _helpers.vault_shapes import CODE, MARK, SHAPES, lines_the_grammar_finds

import task_body_guard

CONFIG = REPO / "src" / "Sutando" / "SutandoConfig.swift"
WITHHELD = "[vault: this text named the vault command and could not be cleaned, so it was withheld]"


class Wiring(unittest.TestCase):
    def test_the_drop_is_cleaned_before_anything_uses_it(self):
        source = (REPO / "src" / "Sutando" / "main.swift").read_text(encoding="utf-8")
        emit = source[source.index("let emitText: "):]
        emit = emit[:emit.index("\n        }\n")]
        self.assertIn("(typed, app, windowTitle, urlVal, axPath, source) in\n"
                      "            let selected = withoutVaultCommand(typed)\n", emit)
        self.assertEqual(emit.count("typed"), 2, "the raw text is used once, to be cleaned")
        write = source[source.index("func writeTask("):]
        write = write[:write.index("\n    }\n")]
        self.assertIn("content dropped: String) {\n        let content = withoutVaultCommand(dropped)\n", write)
        self.assertEqual(write.count("dropped:") + write.count("(dropped)"), 2)

    def test_it_calls_the_one_cleaner(self):
        source = CONFIG.read_text(encoding="utf-8")
        self.assertIn('[repoRoot + "/src/task_body_guard.py", "clean-vault"]', source)
        self.assertIn(WITHHELD, source)


@unittest.skipUnless(swiftc_usable(), SWIFTC_SKIP_REASON)
class Cleaner(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.box = tempfile.TemporaryDirectory(prefix="vault-swift-")
        cls.addClassCleanup(cls.box.cleanup)
        main = Path(cls.box.name) / "main.swift"
        main.write_text("import Foundation\n"
                        "let text = String(data: FileHandle.standardInput.readDataToEndOfFile(), encoding: .utf8)!\n"
                        "let python = CommandLine.arguments[2]\n"
                        "print(SutandoConfig.cleanVaultSet(text, repoRoot: CommandLine.arguments[1],\n"
                        '                                  python: python.isEmpty ? nil : python), terminator: "")\n')
        cls.probe = str(Path(cls.box.name) / "probe")
        subprocess.run(["swiftc", str(CONFIG), str(main), "-o", cls.probe], check=True, capture_output=True,
                       env={**os.environ, "CLANG_MODULE_CACHE_PATH": str(Path(cls.box.name) / "modules")})

    def clean(self, text, python=sys.executable):
        done = subprocess.run([self.probe, str(REPO), python], input=text.encode(), capture_output=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.decode()

    def test_every_shape_is_cleaned_as_everywhere_else(self):
        for case, text in SHAPES.items():
            text = f"keep this\n{text}\nzqlast"
            out = self.clean(text)
            self.assertEqual(out, task_body_guard.clean_vault(text), case)
            for mark in (MARK, CODE):
                self.assertNotIn(mark, out, case)

    def test_it_looks_at_every_line_the_grammar_finds(self):
        for line in lines_the_grammar_finds(150):
            self.assertEqual(self.clean(line, "/usr/bin/false"), WITHHELD, repr(line))

    def test_what_cannot_be_cleaned_is_withheld(self):
        for python in ("", "/usr/bin/false", "/nowhere/python3"):
            self.assertEqual(self.clean("vault set KEY zqone " + "zq" * 200000, python), WITHHELD, python)

    def test_any_other_text_never_starts_a_program(self):
        self.assertEqual(self.clean("open the vault settings", "/usr/bin/false"), "open the vault settings")


if __name__ == "__main__":
    unittest.main(verbosity=2)
