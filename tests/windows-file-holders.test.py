#!/usr/bin/env python3
"""src/windows_file_holders.py: which programs have a file open on Windows, asked and never closed."""
import contextlib
import ctypes
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
import windows_file_holders as wfh  # noqa: E402

EPOCH = 116444736000000000
CORE = "10:Thu Oct 8 02:00:00 2026"


class Library:
    """The four listing calls and no other: any further one is an AttributeError."""

    def __init__(self, programs, fail="", grows=0):
        self.programs, self.fail, self.grows, self.calls = programs, fail, grows, []

    def _answer(self, name, code=0):
        self.calls.append(name)
        return 5 if name == self.fail else code

    def __getattr__(self, name):
        if name not in ("RmStartSession", "RmRegisterResources", "RmGetList", "RmEndSession"):
            raise AttributeError(name)

        def call(*args):
            if name == "RmRegisterResources":
                self.path = args[2][0]
            if name == "RmGetList":
                needed, count, rows = args[1]._obj, args[2]._obj, args[3]
                self.size = ctypes.sizeof(rows) // len(rows)
                needed.value = len(self.programs)
                if self.grows or len(self.programs) > count.value:
                    self.grows -= bool(self.grows)
                    return self._answer(name, 234)
                count.value = len(self.programs)
                for row, (pid, start) in zip(rows, self.programs):
                    row.pid, row.start_low, row.start_high = pid, (start * 10 + EPOCH) & 0xFFFFFFFF, (start * 10 + EPOCH) >> 32
            return self._answer(name)
        call.__name__ = name
        return call


class Holders(unittest.TestCase):
    def test_it_lists_who_has_the_file_open_and_ends_its_question(self):
        library = Library([(10, 1_700_000_000_123_456), (11, 1_700_000_001_000_000)])
        self.assertEqual(wfh.holders("C:\\h\\a.jsonl", library), library.programs)
        self.assertEqual(library.path, "C:\\h\\a.jsonl")
        self.assertEqual(library.size, 668, "RM_PROCESS_INFO as Windows lays it out")
        self.assertEqual(library.calls, ["RmStartSession", "RmRegisterResources", "RmGetList", "RmEndSession"])
        self.assertEqual(wfh.holders("C:\\h\\a.jsonl", Library([])), [])

    def test_a_longer_list_is_asked_for_again(self):
        many = [(pid, 1_700_000_000_000_000 + pid) for pid in range(1, 30)]
        self.assertEqual(wfh.holders("C:\\a", Library(many)), many)
        with self.assertRaises(OSError):
            wfh.holders("C:\\a", Library(many, grows=99))

    def test_a_refused_call_is_an_error_and_the_question_still_ends(self):
        for name in ("RmStartSession", "RmRegisterResources", "RmGetList"):
            library = Library([], fail=name)
            with self.subTest(name), self.assertRaisesRegex(OSError, name):
                wfh.holders("C:\\a", library)
            self.assertEqual("RmEndSession" in library.calls, name != "RmStartSession")

    def test_no_source_file_names_the_calls_that_end_or_start_programs(self):
        ending = re.compile("Rm(Shut" + "down|Re" + "start)")
        named = [str(path) for top in ("src", "skills", "scripts", "packages") for path in (REPO / top).rglob("*")
                 if path.suffix in (".py", ".mjs", ".js", ".ts", ".ps1", ".sh") and "node_modules" not in path.parts
                 and path.is_file() and ending.search(path.read_text(encoding="utf-8", errors="replace"))]
        self.assertEqual(named, [])


class Classify(unittest.TestCase):
    # pid, parent, start: the core 10 runs 11, which runs 12. 13 names 10 as its parent but is older.
    PROCESSES = [(0, 0, 0), (4, 0, 1), (10, 4, 100), (11, 10, 110), (12, 11, 120), (13, 10, 50), (20, 4, 90)]

    def classify(self, holders, processes=PROCESSES, now=CORE):
        with mock.patch.object(wfh, "holders", side_effect=holders), \
                mock.patch.object(wfh.windows_process, "processes", return_value=processes), \
                mock.patch.object(wfh.process_incarnation, "incarnation", return_value=now):
            return wfh.classify(CORE, [str(n) for n in range(len(holders))])

    def test_a_file_is_the_seats_when_its_process_or_one_below_it_has_it_open(self):
        self.assertEqual(self.classify([[(10, 100)], [(12, 120)], [(20, 90), (11, 110)], [(20, 90)], []]),
                         [["own", 10], ["own", 12], ["own", 11], ["other", 20], ["none", 0]])

    def test_a_number_given_out_again_is_not_the_same_process(self):
        self.assertEqual(self.classify([[(13, 50)], [(12, 999)]]), [["other", 13], ["other", 12]])

    def test_a_process_whose_way_up_to_the_core_has_ended_is_not_the_cores(self):
        gone = [row for row in self.PROCESSES if row[0] != 11]
        self.assertEqual(self.classify([[(12, 120)], [(10, 100)]], gone), [["other", 12], ["own", 10]])
        # 11 is a newer program's number by now: that one is the core's, 12 is not.
        again = gone + [(11, 10, 130)]
        self.assertEqual(self.classify([[(12, 120)], [(11, 130)]], again), [["other", 12], ["own", 11]])

    def test_a_loop_in_the_list_ends(self):
        self.assertEqual(wfh.family(0, [(0, 0, 0), (4, 0, 1)]), {(0, 0), (4, 1)})

    def test_without_the_list_or_the_process_there_is_no_answer(self):
        for changed in ({"processes": None}, {"now": ""}, {"now": "10:Thu Oct 8 02:00:09 2026"}):
            with self.subTest(changed), self.assertRaises(OSError):
                self.classify([[(10, 100)]], **changed)


class Command(unittest.TestCase):
    def run_main(self, *args, text="[]", **patches):
        out = io.StringIO()
        stdin = SimpleNamespace(buffer=io.BytesIO(text.encode("utf-8")))
        with mock.patch.object(wfh.sys, "stdin", stdin), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(wfh, "os", SimpleNamespace(name=patches.pop("name", "nt"))), \
                mock.patch.object(wfh, "classify", **(patches or {"return_value": []})) as classify:
            code = wfh.main(list(args))
        return code, out.getvalue() and json.loads(out.getvalue()), classify

    def test_it_reads_the_paths_as_utf8_and_always_answers_in_json(self):
        code, said, classify = self.run_main(CORE, text='["C:/h/é.jsonl"]', return_value=[["own", 10]])
        self.assertEqual((code, said), (0, {"files": [["own", 10]]}))
        classify.assert_called_once_with(CORE, ["C:/h/é.jsonl"])
        self.assertEqual(self.run_main(CORE, side_effect=OSError("RmGetList answered 5"))[:2],
                         (0, {"error": "RmGetList answered 5"}))
        self.assertIn("error", self.run_main(CORE, text="not json")[1])
        self.assertIn("error", self.run_main(CORE, name="posix")[1])
        self.assertEqual(self.run_main()[:2], (2, ""))


@unittest.skipUnless(sys.platform == "win32", "asks the real Restart Manager")
class OnWindows(unittest.TestCase):
    OPEN = "import sys; f = open(sys.argv[1], 'a'); print('open', flush=True); sys.stdin.read()"

    def child(self, *command):
        found = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(found.communicate)
        self.assertEqual(found.stdout.readline().strip(), "open")
        return found

    def test_it_tells_apart_which_of_two_programs_has_which_file_open(self):
        with tempfile.TemporaryDirectory() as top:
            mine, theirs, nobodys = (str(Path(top, name)) for name in ("mine é.jsonl", "theirs.jsonl", "nobodys.jsonl"))
            Path(nobodys).write_text("")
            # The first holds its file through a program it started, as Codex from npm does.
            through = f"import subprocess, sys; sys.exit(subprocess.call([sys.executable, '-c', {self.OPEN!r}, sys.argv[1]]))"
            first = self.child(sys.executable, "-c", through, mine)
            second = self.child(sys.executable, "-c", self.OPEN, theirs)
            core = wfh.process_incarnation.incarnation(first.pid)
            run = subprocess.run([sys.executable, str(REPO / "src" / "windows_file_holders.py"), core],
                                 input=json.dumps([mine, theirs, nobodys]).encode("utf-8"), capture_output=True, timeout=60)
            said = json.loads(run.stdout)
            self.assertEqual([holder for holder, _ in said.get("files", [])], ["own", "other", "none"], said)
            self.assertEqual(wfh.holders(theirs)[0][1], wfh.windows_process.creation_usec(wfh.holders(theirs)[0][0])[1])
            for program in (first, second):
                self.assertIsNone(program.poll(), "asking ended a program")
                program.stdin.close()
                program.wait(30)


if __name__ == "__main__":
    unittest.main()
