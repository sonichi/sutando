#!/usr/bin/env python3
"""Hermetic test for the autoCompactWindow seed in seed_claude_config.py.

On a detached (--accept-bypass) launch the seed writes `autoCompactWindow: 1000000` into
`<ccd>/settings.json` so Claude Code has no "Autocompact now defaults to 400k" question to
ask, but only when the owner has said nothing: no top-level value, no per-model value under
`modelSettings`, and no answered `autoCompactOffer` in `.claude.json`.

Run: python3 tests/start-cli-autocompact-window-seed.test.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SEED = Path(__file__).resolve().parent.parent / "src" / "agent" / "claude" / "cli" / "seed_claude_config.py"
ANSWERED = {"id1": {"claude-opus-5-5": {"eligibleLoggedAt": 1792220932192,
                                        "resolved": {"choice": "keep", "tokens": 1000000}}}}
UNANSWERED = {"id1": {"claude-opus-5-5": {"eligibleLoggedAt": 1792220932192}}}


def run(td: Path, settings=None, claude_json=None, bypass=True):
    ccd = td / "cfg"
    ccd.mkdir(exist_ok=True)
    if settings is not None:
        (ccd / "settings.json").write_text(json.dumps(settings))
    if claude_json is not None:
        (ccd / ".claude.json").write_text(
            claude_json if isinstance(claude_json, str) else json.dumps(claude_json))
    env = dict(os.environ, HOME=str(td))
    r = subprocess.run([sys.executable, str(SEED), "--config-dir", str(ccd),
                        *(["--accept-bypass"] if bypass else [])],
                       env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    sp = ccd / "settings.json"
    return (json.loads(sp.read_text()) if sp.exists() else None), r.stdout


class TestAutoCompactWindowSeed(unittest.TestCase):
    def check(self, expect_written, **kw):
        with tempfile.TemporaryDirectory() as td:
            st, out = run(Path(td), **kw)
            if expect_written:
                self.assertEqual(st.get("autoCompactWindow"), 1000000)
                self.assertIn("autoCompactWindow", out)
            else:
                self.assertNotIn("autoCompactWindow", st or {})
                self.assertNotIn("autoCompactWindow", out)
            return st

    def test_written_when_nothing_is_set(self):
        self.check(True)

    def test_written_with_unanswered_offer(self):
        self.check(True, claude_json={"autoCompactOffer": UNANSWERED})

    def test_not_written_without_bypass(self):
        with tempfile.TemporaryDirectory() as td:
            st, _ = run(Path(td), bypass=False)
            self.assertIsNone(st)

    def test_not_written_when_settings_has_a_value(self):
        for v in (400000, "auto", None):
            with tempfile.TemporaryDirectory() as td:
                st, _ = run(Path(td), settings={"autoCompactWindow": v})
                self.assertEqual(st["autoCompactWindow"], v)

    def test_not_written_when_owner_saved_a_model_value(self):
        st = self.check(False, settings={"modelSettings": {"claude-opus-5-5": {"autoCompactWindow": 400000}}})
        self.assertEqual(st["modelSettings"]["claude-opus-5-5"]["autoCompactWindow"], 400000)

    def test_model_entry_without_a_window_does_not_block(self):
        self.check(True, settings={"modelSettings": {"claude-opus-5-5": {"effortLevel": "high"}}})

    def test_not_written_when_offer_answered(self):
        self.check(False, claude_json={"autoCompactOffer": ANSWERED})

    def test_not_written_when_any_one_offer_answered(self):
        offer = {"a": UNANSWERED["id1"], "b": ANSWERED["id1"]}
        self.check(False, claude_json={"autoCompactOffer": offer})

    def test_odd_offer_shapes_count_as_answered(self):
        for odd in ("yes", 1, ["x"], True, {"id": "x"}, {"id": {"m": "x"}}, {"id": ["m"]}):
            with self.subTest(odd=odd):
                self.check(False, claude_json={"autoCompactOffer": odd})

    def test_broken_claude_json_counts_as_no_offer(self):
        self.check(True, claude_json="{not json")

    def test_odd_model_settings_counts_as_owner_set(self):
        for odd in ("x", ["a"], {"m": "x"}):
            with self.subTest(odd=odd):
                self.check(False, settings={"modelSettings": odd})

    def test_second_run_changes_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            first, _ = run(td)
            raw = (td / "cfg" / "settings.json").read_bytes()
            second, out = run(td)
            self.assertEqual(first, second)
            self.assertEqual(raw, (td / "cfg" / "settings.json").read_bytes())
            self.assertEqual(out.strip(), "")

    def test_other_settings_survive(self):
        st = self.check(True, settings={"env": {"A": "b"}, "permissions": {"allow": ["x"]}})
        self.assertEqual(st["env"], {"A": "b"})
        self.assertEqual(st["permissions"], {"allow": ["x"]})
        self.assertIs(st["skipDangerousModePermissionPrompt"], True)

    def test_added_to_a_file_that_already_skips_the_bypass_prompt(self):
        st = self.check(True, settings={"skipDangerousModePermissionPrompt": True})
        self.assertIs(st["skipDangerousModePermissionPrompt"], True)

    def test_both_keys_land_together_without_a_leftover_tmp(self):
        with tempfile.TemporaryDirectory() as td:
            st, out = run(Path(td))
            self.assertIs(st["skipDangerousModePermissionPrompt"], True)
            self.assertEqual(st["autoCompactWindow"], 1000000)
            self.assertFalse((Path(td) / "cfg" / "settings.json.tmp").exists())


if __name__ == "__main__":
    unittest.main()
