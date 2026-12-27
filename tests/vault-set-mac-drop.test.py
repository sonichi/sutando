#!/usr/bin/env python3
"""The menu-bar app's hotkey drop removes a `vault set` before the task file and the notification.

The wiring is read from the source everywhere. The function itself runs only where swiftc does: CI has none.
"""

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import json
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
NOT_CLEANED = "NOT CLEANED"  # what the probes print for the error
NOT_CHECKED = "I couldn't check this for a vault command, so I didn't pass it on. Please drop it again."


BLANKS = [" ", "\t", "\r", "\x0b", "\x0c", "\x1b", "\u0085", "\u00a0", "\u200b", "\u200d", "\u2028", "\u3000", "\ufeff"]


class Wiring(unittest.TestCase):
    def test_every_drop_is_cleaned_once_before_anything_uses_it(self):
        source = (REPO / "src" / "Sutando" / "main.swift").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"(?<!func )(?:withoutVaultCommand|writeTask|cleanVaultSet)\(.*", source),
                         ["cleanVaultSet(text, repoRoot: repoRoot, python: SutandoConfig.resolvePython(repoRoot: repoRoot))",
                          "withoutVaultCommand(content)", "writeTask(tasksDir, timestamp: timestamp, content: asTask(cleaned))"])
        emit = source[source.index("let emitText: "):]
        emit = emit[:emit.index("\n        }\n")]
        self.assertEqual(re.findall(r".*typed.*", emit)[1:], ["            finishDrop(logFile, tasksDir, timestamp, head + typed) { cleaned in"])

    def test_quit_asks_whether_drops_are_waiting(self):
        source = (REPO / "src" / "Sutando" / "main.swift").read_text(encoding="utf-8")
        self.assertIn("func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {\n"
                      "        dropsAreDone(within: 6, log: workspace + \"/logs/context-drop.log\") { sender.reply(toApplicationShouldTerminate: true) }\n", source)

    def test_a_text_is_cleaned_the_same_behind_its_header(self):
        head = "timestamp: now\ntype: text\nwindow: Notes\n---\n"
        for case, text in SHAPES.items():
            self.assertEqual(task_body_guard.clean_vault(head + text), head + task_body_guard.clean_vault(text), case)

    def test_it_calls_the_one_cleaner(self):
        source = CONFIG.read_text(encoding="utf-8")
        self.assertIn('[repoRoot + "/src/task_body_guard.py", "clean-vault"]', source)
        self.assertIn("if proc.isRunning { kill(proc.processIdentifier, SIGKILL) }", source)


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
                        "let patience = CommandLine.arguments.count > 3 ? 1.0 : 5.0\n"
                        "do {\n"
                        "print(try SutandoConfig.cleanVaultSet(text, repoRoot: CommandLine.arguments[1],\n"
                        '                                  python: python.isEmpty ? nil : python, patience: patience), terminator: "")\n'
                        f'}} catch {{ print("{NOT_CLEANED}", terminator: "") }}\n')
        cls.probe = str(Path(cls.box.name) / "probe")
        subprocess.run(["swiftc", str(CONFIG), str(main), "-o", cls.probe], check=True, capture_output=True,
                       env={**os.environ, "CLANG_MODULE_CACHE_PATH": str(Path(cls.box.name) / "modules")})

    def clean(self, text, python=sys.executable, *soon):
        done = subprocess.run([self.probe, str(REPO), python, *soon], input=text.encode(), stdout=subprocess.PIPE, timeout=60)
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
            self.assertEqual(self.clean(line, "/usr/bin/false"), NOT_CLEANED, repr(line))

    def test_what_cannot_be_cleaned_is_an_error(self):
        for python in ("", "/usr/bin/false", "/nowhere/python3"):
            self.assertEqual(self.clean("vault set KEY zqone " + "zq" * 200000, python), NOT_CLEANED, python)

    def test_a_program_that_ignores_the_stop_signal_is_killed_in_time(self):
        with tempfile.TemporaryDirectory(prefix="vault-stubborn-") as tmp:
            stubborn = Path(tmp) / "python"
            stubborn.write_text(f'#!/bin/bash\necho $$ > "{tmp}/pid"\nexec "{sys.executable}" -c '
                                '"import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)"\n')
            stubborn.chmod(0o755)
            began = time.monotonic()
            for text in ("/tmp/vault set KEY zqone", "/tmp/vault set KEY " + "zq" * 200000):  # it reads nothing: the pipe fills
                self.assertEqual(self.clean(text, str(stubborn), "soon"), NOT_CLEANED)
                with self.assertRaises(ProcessLookupError):
                    for _ in range(100):
                        os.kill(int((Path(tmp) / "pid").read_text()), 0)
                        time.sleep(0.05)
            self.assertLess(time.monotonic() - began, 10)

    def test_a_program_that_ended_but_left_a_child_with_its_output_is_not_waited_for(self):
        with tempfile.TemporaryDirectory(prefix="vault-child-") as tmp:
            left = Path(tmp) / "python"
            left.write_text("#!/bin/bash\nsleep 6 &\nexit 0\n")
            left.chmod(0o755)
            began = time.monotonic()
            self.assertEqual(self.clean("vault set KEY zqone", str(left), "soon"), NOT_CLEANED)
            self.assertLess(time.monotonic() - began, 5)

    def test_any_other_text_never_starts_a_program(self):
        self.assertEqual(self.clean("open the vault settings", "/usr/bin/false"), "open the vault settings")


@unittest.skipUnless(swiftc_usable(), SWIFTC_SKIP_REASON)
class EndOfADrop(unittest.TestCase):
    """finishDrop, writeTask and appendLog as they stand in main.swift, in a class without the app around them."""

    HEAD = """import Foundation
class Drops {
    let repoRoot = CommandLine.arguments[1]
    var notices: [String] = []
    func logToFile(_ m: String) {}
    func notify(_ t: String, _ m: String) { notices.append(m) }
"""
    MAIN = """}
let drops = Drops(), box = CommandLine.arguments[2], began = Date()
func seen() -> String {
    let tasks = (try? FileManager.default.contentsOfDirectory(atPath: box + "/tasks"))?.count ?? 0
    return "\\(tasks) \\(FileManager.default.fileExists(atPath: box + "/drop.log")) \\(drops.notices.count)"
}
func drop(_ text: String) {
    drops.finishDrop(box + "/drop.log", box + "/tasks", "now", text) { assert(!Thread.isMainThread); return ("Dropped: \\($0)", $0) }
}
switch CommandLine.arguments[3] {
case "order":
    drop("vault set KEY zqone")
    for n in 0..<20 { drop("plain \\(n)") }
    print("held up", Date().timeIntervalSince(began) < 0.5)
    Thread.sleep(forTimeInterval: 0.7)
    print("before", seen())
    drops.dropQueue.sync {}
    print("after", seen())
case "told":
    drops.file("/tmp/vault set KEY zqone.txt"); drops.file("/tmp/vault set KEY/zqone"); drops.file("/tmp/my notes.txt")
    drops.files(["/tmp/a.txt", "/tmp/vault set KEY zqone"])
    drops.text("see\\nvault set KEY zqone", ""); drops.text("zqplain", "top_window_title: vault set KEY\\n"); drops.text("plain", "top_window_title: Notes\\n")
    drops.dropQueue.sync {}
case "given":
    let given = try! JSONSerialization.jsonObject(with: Data(contentsOf: URL(fileURLWithPath: box + "/given.json"))) as! [String: [[String]]]
    given["files"]!.forEach { drops.files($0) }
    given["urls"]!.forEach { drops.text("plain", drops.formatFrontmostContext((nil, nil, $0[0])), $0[0]) }
    drops.dropQueue.sync {}
default:
    print("nothing waiting", drops.dropsAreDone(within: 9, log: "") { print("never") })
    for _ in 0..<Int(CommandLine.arguments[4])! { drop("vault set KEY zqone") }
    let quit = { print("quit", seen(), String(format: "%.1f", Date().timeIntervalSince(began))); RunLoop.main.perform { Thread.sleep(forTimeInterval: 0.2) } }
    DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) {
        let log = box + "/drop.log"
        print("now", drops.dropsAreDone(within: 6, log: log, orLater: quit), drops.dropsAreDone(within: 6, log: log, orLater: quit))
    }
    RunLoop.main.run(until: Date().addingTimeInterval(9))
}
print(drops.notices.joined(separator: "|"))
"""

    @classmethod
    def setUpClass(cls):
        source = (REPO / "src" / "Sutando" / "main.swift").read_text(encoding="utf-8")
        taken = []
        for start in ("    func appendLog(", "    func withoutVaultCommand(", "    func finishDrop(", "    func writeTask(", "    func dropsAreDone(", "    private func formatFrontmostContext("):
            i = source.index(start)
            taken.append(source[i:source.index("\n    }\n", i) + 7])
        for line in ("    let dropQueue = ", "    let dropsWaiting = ", "    let dropsLock = ", "    var dropsLeft = ", "    var lastRefusal: ", "    var quitAsked = ", "    var lastTaskStamp = "):
            i = source.index(line)
            taken.append(source[i:source.index("\n", i) + 1])
        # The three kinds of drop as dropContext makes them, each as a function of its own.
        def between(start, end):
            i = source.index(start) + len(start)
            return source[i:source.index(end, i)]
        same = "        let (logFile, tasksDir, timestamp) = (CommandLine.arguments[2] + \"/drop.log\", CommandLine.arguments[2] + \"/tasks\", \"now\")\n"
        taken.append("    func file(_ path: String) {\n        let finderFiles = [path], ctxHeader = \"\"\n" + same
                     + between("if finderFiles.count == 1 {\n", "                return\n") + "    }\n")
        taken.append("    func files(_ finderFiles: [String]) {\n        let ctxHeader = \"\"\n" + same
                     + between("else if finderFiles.count > 1 {\n", "                return\n") + "    }\n")
        emit = source.index("        let emitText: ")
        taken.append("    func text(_ typed: String, _ ctxHeader: String, _ url: String? = nil) {\n" + same + source[emit:source.index("\n        }\n", emit)]
                     + '\n        }\n        emitText(typed, nil, nil, url, nil, "test")\n    }\n')
        cls.box = tempfile.TemporaryDirectory(prefix="vault-drop-end-")
        cls.addClassCleanup(cls.box.cleanup)
        box = Path(cls.box.name)
        (box / "main.swift").write_text(cls.HEAD + "".join(taken).replace("private func", "func") + cls.MAIN, encoding="utf-8")
        cls.probe = str(box / "probe")
        subprocess.run(["swiftc", "-Onone", str(CONFIG), str(box / "main.swift"), "-o", cls.probe], check=True,
                       env={**os.environ, "CLANG_MODULE_CACHE_PATH": str(box / "modules")})

    def drops(self, python, *args, given=None):
        """(what it printed, the tasks it wrote, its log) with `python` as the cleaner's Python."""
        with tempfile.TemporaryDirectory(prefix="vault-drops-") as tmp:
            stand_in = Path(tmp) / "python"
            stand_in.write_text(f"#!/bin/bash\n{python}\n")
            stand_in.chmod(0o755)
            (Path(tmp) / "given.json").write_text(json.dumps(given), encoding="utf-8")
            done = subprocess.run([self.probe, str(REPO), tmp, *args], env={**os.environ, "SUTANDO_PY": str(stand_in)},
                                  capture_output=True, text=True, timeout=60)
            self.assertEqual(done.returncode, 0, done.stderr)
            tasks = [p.read_text(encoding="utf-8") for p in sorted((Path(tmp) / "tasks").glob("*"))]
            log = Path(tmp) / "drop.log"
            log = log.read_text(encoding="utf-8") if log.exists() else ""
            self.assertNotIn(MARK, done.stdout + log + "".join(tasks))
            return done.stdout.splitlines(), tasks, log

    def test_the_main_thread_goes_on_and_nothing_is_seen_before_the_text_is_clean(self):
        (held, before, after, notices), tasks, _log = self.drops(f'sleep 1.5\nexec "{sys.executable}" "$@"', "order")
        self.assertEqual([held, before, after], ["held up true", "before 0 false 0", "after 21 true 21"])
        self.assertEqual(notices.split("|")[1:], [f"plain {n}" for n in range(20)], "in the order they were dropped")
        self.assertEqual(len({t.split("\n")[0] for t in tasks}), 21, "each with an id of its own")

    def test_the_person_is_told_when_a_drop_could_not_be_checked(self):
        """A file, several files, a text and a window title that hold the command; the others go through."""
        for python in ("exit 1", "exec sleep 30"):
            (notices,), tasks, log = self.drops(python, "told")
            self.assertEqual(notices.split("|"), [NOT_CHECKED] * 2 + ["File dropped: my notes.txt"] + [NOT_CHECKED] * 3 + ["Dropped: plain"], python)
            self.assertEqual((len(tasks), log.count("not passed on")), (2, 5))

    def test_paths_are_cleaned_before_they_are_encoded(self):
        named = [["/tmp/a.txt", f"/tmp/b vault{blank}set{blank}KEY{blank}zqone.txt", "/tmp/zqc.txt"] for blank in BLANKS]
        odd = ["/tmp/a \"b\" \\ c.txt", "/tmp/日本 e\u0301\t.txt", "/tmp/x: y, z.txt"]
        _out, tasks, _log = self.drops(f'exec "{sys.executable}" "$@"', "given", given={"files": [*named, odd], "urls": []})
        self.assertEqual(len(tasks), len(named) + 1)
        for task in tasks[:-1]:
            paths = json.loads(re.search(r"(?m)^paths: (.*)$", task).group(1))
            self.assertEqual((paths[0], len(paths)), ("/tmp/a.txt", 2))
            self.assertIn("vault set [name] [vault: ", paths[1].replace("KEY", "[name]"))
            self.assertIn(f"\n  - /tmp/a.txt\n  - {paths[1]}", task)
            self.assertEqual(task_body_guard.clean_vault(task), task, "and reads as cleaned everywhere else")
        self.assertEqual(json.loads(re.search(r"(?m)^paths: (.*)$", tasks[-1]).group(1)), odd)

    def test_an_address_that_holds_the_command_is_left_out(self):
        held = ["https://example.org/?q=vault%20set%20KEY%20zqone", "https://example.org/?q=vault+set+KEY+zqone", "https://example.org/?u=%2Fvault%2520set%2520KEY%2520zqone",
                "https://example.org/?q=vault%09set%0AKEY%3Dzqone%ZZ&x=%", "https://example.org/vault%E3%80%80set%C2%A0KEY zqone", "https://example.org/#%76ault%20set%20KEY%20zqone"]
        other = ["https://example.org/a%20b+c?x=%E6%97%A5#y", "https://example.org/vault/settings", "https://example.org/docs/vault-set.html"]
        _out, tasks, _log = self.drops(f'exec "{sys.executable}" "$@"', "given", given={"files": [], "urls": [[u] for u in held + other]})
        shown = [re.findall(r"(?m)^(?:top_)?url: (.*)$", task) for task in tasks]
        self.assertEqual(shown, [["[left out: it names the vault command]"] * 2] * len(held) + [[u] * 2 for u in other])
        self.assertTrue(all(task.endswith("---\nplain") for task in tasks), "the text itself stays")

    def test_what_is_said_of_a_drop_that_was_cleaned(self):
        (notices,), tasks, log = self.drops(f'exec "{sys.executable}" "$@"', "told")
        notices = notices.split("|")
        self.assertEqual(notices[:4] + notices[5:], ["File dropped", "File dropped", "File dropped: my notes.txt", "2 files dropped",
                                                     "Dropped: a text, without what followed a vault command", "Dropped: plain"])
        self.assertTrue(notices[4].startswith("Dropped: see vault set KEY [vault: "), notices[4])
        self.assertEqual((len(tasks), log.count("Dropped: ")), (7, 7))
        self.assertIn("path: /tmp/my notes.txt\n---\n[File selected in Finder: /tmp/my notes.txt]", tasks[2])
        self.assertIn("type: text\ntop_window_title: Notes\n---\nplain", tasks[6])

    def quit(self, python, drops):
        """(what was there when it quit, after how many seconds, the log) when quit is asked, twice, after half a second."""
        out, _tasks, log = self.drops(python, "quit", str(drops))
        self.assertEqual(out[:2], ["nothing waiting true", "now false false"])
        self.assertEqual(sum(x.startswith("quit") for x in out), 1, "asked twice, answered once")
        seen, after = out[2].removeprefix("quit ").rsplit(" ", 1)
        return seen, float(after), log

    def test_quit_waits_for_a_drop_that_is_being_cleaned(self):
        seen, after, log = self.quit(f'sleep 3\nexec "{sys.executable}" "$@"', 1)
        self.assertEqual(seen, "1 true 1")
        self.assertLess(after, 4.9, "and no longer")
        self.assertNotIn("quit:", log)

    def test_quit_leaves_the_notice_standing_for_two_seconds(self):
        seen, after, log = self.quit("exec sleep 30", 1)
        self.assertEqual(seen, "0 true 1")
        self.assertTrue(6.9 <= after < 8.5, after)
        self.assertNotIn("quit:", log)

    def test_quit_has_a_limit_and_says_how_many_drops_were_lost(self):
        seen, after, log = self.quit("exec sleep 30", 3)
        self.assertEqual(seen, "0 true 1")
        self.assertTrue(6.4 <= after < 8.5, after)
        self.assertRegex(log, r"\] not passed on: could not be checked for a vault command\n\[.*\] quit: 2 not passed on, still being checked\n$")


if __name__ == "__main__":
    unittest.main(verbosity=2)
