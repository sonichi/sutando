#!/usr/bin/env python3
"""The strict walk to a record (team_result_guard._walk) looks at every step from the record folder down, on real folders:
no link anywhere on the way is followed, and only what is surely missing reads as absent."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "packages" / "ag2-sparrow"))

from ag2_sparrow import team_result_guard as guard  # noqa: E402

NS = guard.WITHHELD_RESULT_DIR
THERE, ABSENT, REFUSED = "there", "absent", "refused"


@unittest.skipIf(os.name == "nt", "links need a privilege on Windows")
class Walk(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = Path(tmp.name)
        self.ns, outside = self.top / "state" / NS, self.top / "outside"
        for folder in (self.ns / "archive" / "superseded", self.ns / NS, outside):
            folder.mkdir(parents=True)
        for record in (self.ns / "wr_1.json", self.ns / "archive" / "superseded" / "wr_2.json", self.ns / NS / "wr_3.json",
                       outside / "wr_x.json"):
            record.write_text("{}")
        for name, target in (("in", "archive"), ("out", outside), ("loop", "loop"), ("dead", "nowhere"),
                             ("wr_in.json", "wr_1.json"), ("wr_out.json", outside / "wr_x.json")):
            (self.ns / name).symlink_to(target)
        (self.top / "linked").symlink_to(self.top / "state")

    def outcome(self, path):
        try:
            return ABSENT if guard._walk(path) is None else THERE
        except OSError:
            return REFUSED

    def test_what_each_path_is(self):
        for path, expected in {
                "": THERE, "wr_1.json": THERE, "archive/superseded/wr_2.json": THERE, f"{NS}/wr_3.json": THERE,
                "missing": ABSENT, "missing/wr_1.json": ABSENT, "archive/wr_1.json": ABSENT,
                "wr_in.json": REFUSED, "wr_out.json": REFUSED, "dead": REFUSED, "loop": REFUSED, "loop/wr_1.json": REFUSED,
                "in/superseded/wr_2.json": REFUSED, "out/wr_x.json": REFUSED, "wr_1.json/below": REFUSED,
                "in/../wr_1.json": REFUSED, "archive/../wr_1.json": THERE, "missing/../wr_1.json": ABSENT}.items():
            for state in ("state", "linked"):       # a link above the record folder is the owner's own and is followed
                with self.subTest(path, state=state):
                    self.assertEqual(self.outcome(self.top / state / NS / path), expected)
                    self.assertEqual(self.outcome(f"{self.top}//{state}/{NS}/{path}"), expected, "a string, a double slash")

    def test_every_step_is_looked_at_once_from_the_record_folder_down(self):
        looked, real = [], os.lstat
        with mock.patch.object(guard.os, "lstat", lambda p, *a, **k: looked.append(Path(p)) or real(p, *a, **k)):
            guard._walk(self.ns / "archive" / "superseded" / "wr_2.json")
            self.assertEqual(looked, [self.ns, self.ns / "archive", self.ns / "archive" / "superseded",
                                      self.ns / "archive" / "superseded" / "wr_2.json"])
            looked.clear()
            guard._walk(self.ns)
            self.assertEqual(looked, [self.ns])
            looked.clear()
            guard._walk(self.ns / NS / "wr_3.json")
            self.assertEqual(looked, [self.ns / NS, self.ns / NS / "wr_3.json"], "the innermost record folder")
            looked.clear()
            guard._walk(self.top / "outside" / "wr_x.json")
            self.assertEqual(looked, [self.top / "outside", self.top / "outside" / "wr_x.json"], "no record folder: the parent")


if __name__ == "__main__":
    unittest.main()
