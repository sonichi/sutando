#!/usr/bin/env python3
"""parse_markers' time grows with the length of a result body, not with its square, however many markers it
holds and whether or not they are closed (src/result_markers.py and the package's copy).

Run: python3 tests/result-markers-growth.test.py
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()
REPO = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO / "src"), str(REPO / "packages" / "ag2-sparrow")]
import result_markers  # noqa: E402
from ag2_sparrow import result_markers as packaged  # noqa: E402

# (start, repeated, end, letters): each took the square of its length, or could.
BODIES = (
    ("", "[file: /a]\n", "", 40000), ("", "[file: ", "", 10000), ("[file:", " ", "", 3000), ("[file:", " ", "]`", 3000),
    ("", "[file:", "]`", 10000), ("", "`a` [file: /a] ", "", 20000), ("", "```\n[file: /a]\n", "", 40000),
    ("", "[channel: 1]\n", "", 40000), ("", "[thread: $a]\n", "", 40000), ("", "[thread]\n", "", 40000),
    ("", "[reply: 12345678901234567]\n", "", 40000), ("[channel:", " ", "", 3000), ("[thread:", " ", "", 3000),
    ("[deduped:", " ", "", 3000), ("**[core:", " ", "", 3000), ("", "[dm-only] x\n", "", 60000), ("", "`a` ", "", 40000),
    ("", "\n", "", 40000), ("", "[", "", 40000),
)


def took(parse, text) -> float:
    best = 9.0
    for _ in range(3):
        start = time.perf_counter()
        parse(text)
        best = min(best, time.perf_counter() - start)
    return best


class Growth(unittest.TestCase):
    module = result_markers

    def test_four_times_the_text_takes_about_four_times_as_long(self):
        runs = lambda n: "".join("`" * k + " " for k in range(int((2 * n) ** .5), 0, -1))  # noqa: E731
        bodies = [(repr(one), lambda n, a=a, one=one, z=z: a + one * (n // len(one)) + z, n) for a, one, z, n in BODIES]
        for name, body, n in bodies + [("backtick runs", runs, 20000)]:
            small, big = took(self.module.parse_markers, body(n)), took(self.module.parse_markers, body(4 * n))
            # 4 when it grows with the length, 16 with its square; the constant is for a busy machine.
            self.assertLess(big, 8 * small + 0.1, "%s: %.3f s, then %.3f s" % (name, small, big))

    def test_what_a_marker_means_is_unchanged(self):
        for body, paths, left in (
                ("a [file: /a] b [send:/b ] [attach: ]", ["/a", "/b", ""], "a  b"),
                ("[file: /a", [], "[file: /a"), ("[file: [file: /a]", ["[file: /a"], ""),
                ("[file: /x]` [file: /a]", ["/a"], "[file: /x]`"), ("[file: [file: /a]` [file: /b]", ["/b"], "[file: [file: /a]`"),
                ("``[file: /x] ` y`` [file: /a]", ["/a"], "``[file: /x] ` y``"), ("`` ` [file: /a]", ["/a"], "`` `"),
                ("```\n[file: /x]\n```\n[file: /a]", ["/a"], "```\n[file: /x]\n```"), ("    [file: /x]\n[file: /a]", ["/a"], "[file: /x]")):
            got = self.module.parse_markers(body)
            self.assertEqual(([a.value for a in got.actions], got.body), (paths, left), body)

    def test_leading_markers_in_any_order(self):
        got = self.module.parse_markers("**[core: 2]**\n[thread]\n [channel:  C1 ]\n[reply: 12345678901234567]\n[thread: $r]\nhi")
        self.assertEqual([(a.kind, a.value) for a in got.actions], [
            ("thread-ask", ""), ("redirect", "C1"), ("reply", "12345678901234567"), ("thread", "$r")])
        self.assertEqual(got.body, "**[core: 2]**\nhi")
        self.assertEqual(self.module.parse_markers("[deduped:  task-1 ] x").actions[0].extra, "task-1")


class PackagedGrowth(Growth):
    module = packaged


if __name__ == "__main__":
    unittest.main()
