#!/usr/bin/env python3
"""src/flaky_key.py: the identity of a flaky-test tracker issue and the run links it may publish.

- make_key / read_key round-trip any repo, file and scenario, even one holding "-->" or "}";
  a body with no key, a malformed one or one missing a field reads as None.
- key_matches is exact on file and scenario; only the repo ignores case.
- canonical_run accepts only https://github.com/<repo>/actions/runs/<id>[/job/<id>] in the given
  repo and rebuilds it from the ids, so query, fragment and trailing slash never survive.
- runs_in finds those links in prose, canonical and de-duplicated.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import flaky_key as fk  # noqa: E402


class Key(unittest.TestCase):
    def test_round_trip(self):
        for scenario in ("test_x", "drains the queue", "odd --> }{ name"):
            body = f"text\n\n{fk.make_key('o/r', 'tests/a b.test.ts', scenario)}\n"
            self.assertEqual(fk.read_key(body), {"repo": "o/r", "file": "tests/a b.test.ts",
                                                 "scenario": scenario})

    def test_absent_or_malformed_is_none(self):
        for body in ("", "no key", "<!-- flaky-key {not json} -->",
                     '<!-- flaky-key {"repo": "o/r", "file": "f"} -->', None):
            self.assertIsNone(fk.read_key(body))

    def test_match_is_exact(self):
        key = fk.read_key(fk.make_key("O/R", "tests/t.py", "test_a"))
        self.assertTrue(fk.key_matches(key, "o/r", "tests/t.py", "test_a"))
        self.assertFalse(fk.key_matches(key, "o/r", "tests/t.py", "test_ab"))
        self.assertFalse(fk.key_matches(key, "o/r", "tests/T.py", "test_a"))
        self.assertFalse(fk.key_matches(None, "o/r", "tests/t.py", "test_a"))


class Run(unittest.TestCase):
    def test_canonical(self):
        cases = {
            "https://github.com/o/r/actions/runs/1": "https://github.com/o/r/actions/runs/1",
            "https://GitHub.com/O/R/actions/runs/1/job/2/?x=1#frag": "https://github.com/o/r/actions/runs/1/job/2",
            " https://github.com/o/r/actions/runs/1/ ": "https://github.com/o/r/actions/runs/1",
        }
        for raw, want in cases.items():
            self.assertEqual(fk.canonical_run(raw, "o/r"), want, raw)

    def test_refused(self):
        for raw in ("http://github.com/o/r/actions/runs/1", "https://github.com/o/x/actions/runs/1",
                    "https://github.com.evil.example/o/r/actions/runs/1", "https://u@github.com/o/r/actions/runs/1",
                    "https://github.com/o/r/actions/runs/1/attempts/2", "https://github.com/o/r/actions/runs/abc",
                    "https://github.com/o/r/pull/1", "", None):
            self.assertIsNone(fk.canonical_run(raw, "o/r"), raw)

    def test_runs_in_prose(self):
        text = ("failed in https://github.com/o/r/actions/runs/5?pr=1, again "
                "(https://github.com/o/r/actions/runs/5/job/6) and https://github.com/x/y/actions/runs/7.")
        self.assertEqual(fk.runs_in(text, "o/r"), ["https://github.com/o/r/actions/runs/5",
                                                    "https://github.com/o/r/actions/runs/5/job/6"])


if __name__ == "__main__":
    unittest.main()
