#!/usr/bin/env python3
"""The menu-bar app's hotkey drop removes a `vault set` before the task file and the notification.

The wiring is read from the source everywhere. The function itself runs only where swiftc does: CI has none.
"""

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import os
import re
import subprocess
import sys
import tempfile
import time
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
                      "            finishDrop(logFile, tasksDir, timestamp) { [self] in\n"
                      "                let selected = withoutVaultCommand(typed)\n", emit)
        self.assertEqual(emit.count("typed"), 2, "the raw text is used once, to be cleaned")
        write = source[source.index("func writeTask("):]
        write = write[:write.index("\n    }\n")]
        self.assertIn("content dropped: String) {\n        let content = withoutVaultCommand(dropped)\n", write)
        self.assertEqual(write.count("dropped:") + write.count("(dropped)"), 2)

    def test_a_file_is_named_only_as_cleaned(self):
        source = (REPO / "src" / "Sutando" / "main.swift").read_text(encoding="utf-8")
        one = source[source.index("if finderFiles.count == 1 {"):source.index("} else if finderFiles.count > 1 {")]
        self.assertIn("SutandoConfig.droppedFile(finderFiles[0], clean: withoutVaultCommand)", one)
        self.assertEqual(one.count("finderFile"), 2, "the raw path is used once, to be cleaned")

    def test_every_drop_ends_beside_the_main_thread(self):
        source = (REPO / "src" / "Sutando" / "main.swift").read_text(encoding="utf-8")
        for call in ("writeTask(tasksDir", "withoutVaultCommand("):
            for at in (m.start() for m in re.finditer(re.escape(call), source)):
                before = source[:at]
                if before.endswith("func "):
                    continue
                self.assertTrue(before.rfind("finishDrop(") > before.rfind("\n    @objc func ") or "func writeTask(" in before[-120:],
                                source[at - 200:at + 60])
        self.assertEqual(source.count("cleanVaultSet("), 1)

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
                        "if CommandLine.arguments.count > 3 {\n"
                        "    let file = SutandoConfig.droppedFile(text) { SutandoConfig.cleanVaultSet($0, repoRoot: CommandLine.arguments[1], python: python, patience: 1) }\n"
                        '    print(file.path, file.notice, separator: "\\n", terminator: "")\n'
                        "    exit(0)\n"
                        "}\n"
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

    def file(self, path, python=sys.executable):
        done = subprocess.run([self.probe, str(REPO), python, "file"], input=path.encode(), capture_output=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.decode().rsplit("\n", 1)

    def test_a_file_whose_name_holds_the_command_is_not_named(self):
        for path in ("/tmp/vault set KEY zqone.txt", "/tmp/vault set KEY/zqone", "/tmp/vault set KEY zqone/notes.txt"):
            for python in (sys.executable, "/usr/bin/false"):
                shown, notice = self.file(path, python)
                self.assertIn("[vault: ", shown)
                self.assertNotIn(MARK, shown + notice)
                self.assertEqual(notice, "File dropped")
        self.assertEqual(self.file("/tmp/my notes.txt", "/usr/bin/false"), ["/tmp/my notes.txt", "File dropped: my notes.txt"])

    def test_a_program_that_ignores_the_stop_signal_is_killed_in_time(self):
        with tempfile.TemporaryDirectory(prefix="vault-stubborn-") as tmp:
            stubborn = Path(tmp) / "python"
            stubborn.write_text(f'#!/bin/bash\necho $$ > "{tmp}/pid"\nexec "{sys.executable}" -c '
                                '"import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)"\n')
            stubborn.chmod(0o755)
            began = time.monotonic()
            for text in ("/tmp/vault set KEY zqone", "/tmp/vault set KEY " + "zq" * 200000):  # it reads nothing: the pipe fills
                self.assertEqual(self.file(text, str(stubborn)), [WITHHELD, "File dropped"])
                with self.assertRaises(ProcessLookupError):
                    for _ in range(100):
                        os.kill(int((Path(tmp) / "pid").read_text()), 0)
                        time.sleep(0.05)
            self.assertLess(time.monotonic() - began, 10)

    def test_any_other_text_never_starts_a_program(self):
        self.assertEqual(self.clean("open the vault settings", "/usr/bin/false"), "open the vault settings")


@unittest.skipUnless(swiftc_usable(), SWIFTC_SKIP_REASON)
class EndOfADrop(unittest.TestCase):
    """finishDrop, writeTask and appendLog as they stand in main.swift, in a class without the app around them."""

    def test_the_main_thread_goes_on_and_nothing_is_seen_before_the_text_is_clean(self):
        source = (REPO / "src" / "Sutando" / "main.swift").read_text(encoding="utf-8")
        taken = []
        for start in ("    func appendLog(", "    func withoutVaultCommand(", "    func finishDrop(", "    func writeTask("):
            i = source.index(start)
            taken.append(source[i:source.index("\n    }\n", i) + 7])
        for line in ("    let dropQueue = ", "    var lastTaskStamp = "):
            i = source.index(line)
            taken.append(source[i:source.index("\n", i) + 1])
        with tempfile.TemporaryDirectory(prefix="vault-drop-end-") as tmp:
            box = Path(tmp)
            (box / "main.swift").write_text("import Foundation\nclass Drops {\n    let repoRoot = CommandLine.arguments[1]\n    var notices: [String] = []\n"
                                            "    func logToFile(_ m: String) {}\n    func notify(_ t: String, _ m: String) { notices.append(m) }\n"
                                            + "".join(taken) + """}
let drops = Drops(), box = CommandLine.arguments[2]
func seen() -> String {
    let tasks = (try? FileManager.default.contentsOfDirectory(atPath: box + "/tasks"))?.count ?? 0
    return "\\(tasks) \\(FileManager.default.fileExists(atPath: box + "/drop.log")) \\(drops.notices.count)"
}
func drop(_ text: String) {
    drops.finishDrop(box + "/drop.log", box + "/tasks", "now") {
        assert(!Thread.isMainThread)
        let clean = drops.withoutVaultCommand(text)
        return ("Dropped: \\(clean)", "type: text\\n---\\n\\(clean)", clean)
    }
}
let began = Date()
drop("vault set KEY zqone")
for n in 0..<20 { drop("plain \\(n)") }
print("held up", Date().timeIntervalSince(began) < 0.5)
Thread.sleep(forTimeInterval: 0.7)
print("before", seen())
drops.dropQueue.sync {}
print("after", seen())
print(drops.notices.joined(separator: "|"))
""", encoding="utf-8")
            slow = box / "python"
            slow.write_text(f'#!/bin/bash\nsleep 1.5\nexec "{sys.executable}" "$@"\n')
            slow.chmod(0o755)
            subprocess.run(["swiftc", "-Onone", str(CONFIG), str(box / "main.swift"), "-o", str(box / "probe")], check=True,
                           env={**os.environ, "CLANG_MODULE_CACHE_PATH": str(box / "modules")})
            done = subprocess.run([str(box / "probe"), str(REPO), tmp], env={**os.environ, "SUTANDO_PY": str(slow)},
                                  capture_output=True, text=True, timeout=60)
            self.assertEqual(done.returncode, 0, done.stderr)
            held, before, after, notices = done.stdout.splitlines()
            self.assertEqual([held, before, after], ["held up true", "before 0 false 0", "after 21 true 21"])
            self.assertEqual(notices.split("|")[1:], [f"plain {n}" for n in range(20)], "in the order they were dropped")
            tasks = [p.read_text(encoding="utf-8") for p in (box / "tasks").iterdir()]
            self.assertEqual(len({t.split("\n")[0] for t in tasks}), 21, "each with an id of its own")
            self.assertNotIn(MARK, "".join(tasks) + notices + (box / "drop.log").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
