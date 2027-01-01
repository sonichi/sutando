#!/usr/bin/env python3
"""src/host_bash.py names the shell a native process spawns: `bash` everywhere but Windows,
where the bare name can start the WSL launcher, so Git for Windows bash goes by path."""
import ntpath
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
from host_bash import bash_exe  # noqa: E402

ENV = {"ProgramFiles": r"C:\Program Files", "ProgramFiles(x86)": r"C:\Program Files (x86)",
       "LOCALAPPDATA": r"C:\Users\u\AppData\Local"}
SYSTEM = ntpath.join(ENV["ProgramFiles"], r"Git\bin\bash.exe")
X86 = ntpath.join(ENV["ProgramFiles(x86)"], r"Git\bin\bash.exe")
USER = ntpath.join(ENV["LOCALAPPDATA"], r"Programs\Git\bin\bash.exe")


def windows(env, present=()):
    # ntpath spellings on any host: the candidates are compared, never opened.
    return ntpath.normpath(bash_exe(env, "win32", lambda p: ntpath.normpath(p) in present))


class BashExe(unittest.TestCase):
    def test_posix_is_the_bare_name_whatever_the_environment(self):
        for platform in ("linux", "darwin"):
            self.assertEqual(bash_exe({"SUTANDO_BASH": "/x/bash", **ENV}, platform), "bash")

    def test_windows_prefers_the_override(self):
        self.assertEqual(windows({**ENV, "SUTANDO_BASH": r"D:\git\bin\bash.exe"}, {SYSTEM}), r"D:\git\bin\bash.exe")

    def test_windows_takes_the_first_install_present_in_order(self):
        self.assertEqual(windows(ENV, {SYSTEM, X86, USER}), SYSTEM)
        self.assertEqual(windows(ENV, {X86, USER}), X86)
        self.assertEqual(windows(ENV, {USER}), USER)

    def test_windows_never_answers_with_a_bare_name(self):
        self.assertEqual(windows(ENV), SYSTEM)
        self.assertTrue(ntpath.isabs(windows({})))

    def test_this_host(self):
        got = bash_exe()
        if sys.platform == "win32":
            self.assertTrue(ntpath.isabs(got), got)
        else:
            self.assertEqual(got, "bash")


if __name__ == "__main__":
    unittest.main()
