#!/usr/bin/env python3
"""acp_host.owner_text looks at each file an owner's answer names once, and at no more than MAX_FILES_NAMED.

Run: python3 tests/acp-owner-text-files.test.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()
REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "packages" / "ag2-sparrow"))
from ag2_sparrow import acp_host  # noqa: E402
from ag2_sparrow.result_markers import parse_markers  # noqa: E402

OUTSIDE = " (not attached: only a file under the working directory is sent)"
TOO_MANY = " (not attached: too many different files in one answer)"


class OwnerText(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.cwd = os.path.realpath(self.td.name)
        for name in ("a.txt", "b.txt"):
            Path(self.cwd, name).write_text(name)
        self.said = []

    def out(self, text):
        return acp_host.owner_text(text, self.cwd, lambda *a: self.said.append(" ".join(map(str, a))))

    def looks(self, text):
        """How many times the disk was asked whether a path is a file."""
        with mock.patch.object(acp_host.os.path, "isfile", wraps=os.path.isfile) as isfile:
            self.out(text)
        return isfile.call_count

    def test_an_ordinary_answer(self):
        a, b = os.path.join(self.cwd, "a.txt"), os.path.join(self.cwd, "b.txt")
        got = self.out("Two files. [file: a.txt] [send: %s]\n[file: a.txt] [file: /etc/hosts] [file: ] `[file: b.txt]`" % b)
        self.assertEqual(got, "Two files. [file: %s] [file: %s]\n[file: %s] [ file: /etc/hosts]%s [ file: ]%s `[file: b.txt]`"
                         % (a, b, a, OUTSIDE, OUTSIDE))
        self.assertEqual(self.said, [])

    def test_the_disk_is_asked_once_for_a_path_named_many_times(self):
        self.assertEqual(self.looks("[file: a.txt]\n" * 5000), self.looks("[file: a.txt]\n"))
        self.assertEqual(self.looks("[file: a.txt] [file: b.txt]\n" * 5000), self.looks("[file: a.txt] [file: b.txt]\n"))

    def test_past_the_limit_a_marker_is_text_and_that_is_logged(self):
        limit = acp_host.MAX_FILES_NAMED
        names = ["f%d.txt" % n for n in range(limit + 3)]
        for name in names:
            Path(self.cwd, name).write_text("x")
        got = self.out("".join("[file: %s]\n" % n for n in names) + "[file: f0.txt] [file: %s]" % names[-1])
        attached = [os.path.basename(a.value) for a in parse_markers(got).actions]
        self.assertEqual(attached, names[:limit] + ["f0.txt"], "one already looked at still goes")
        self.assertEqual(got.count(TOO_MANY), 4)
        self.assertEqual(self.said, ["4 attach markers left as text: an answer names at most %d different files" % limit])
        self.assertLessEqual(self.looks("".join("[file: none%d]\n" % n for n in range(50 * limit))), limit)

    def test_at_the_limit_nothing_is_left_out(self):
        self.out("".join("[file: none%d]\n" % n for n in range(acp_host.MAX_FILES_NAMED)))
        self.assertEqual(self.said, [])


if __name__ == "__main__":
    unittest.main()
