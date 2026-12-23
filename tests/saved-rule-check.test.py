#!/usr/bin/env python3
"""saved_rule_check.py: where a saved rule ended up, read back from disk.

Every case writes the rule the way a save would, then asks the checker. The verdict is
about the file's content and place, never about what an agent said it did.
"""
import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import hermetic_env, isolate_os_environ

isolate_os_environ()

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "src" / "saved_rule_check.py"
sys.path.insert(0, str(REPO / "src"))
from util_paths import _host_label, claude_project_slug  # noqa: E402

_spec = importlib.util.spec_from_file_location("saved_rule_check", SCRIPT)
src = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(src)

RULE = "Either reviewer may approve a release. CODE-RULE"
MARKER = "<!-- COMPACT-CORE-END -->"


class SavedRuleCheck(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = self.root = Path(self._tmp.name).resolve()
        (root / "home").mkdir()
        self.ws = root / "ws"
        self.home = root / "claude-home"
        self.other = root / "other-working-folder"
        for folder in (self.ws, self.home, self.other):
            folder.mkdir()
        self.mem = self.home / "projects" / claude_project_slug(REPO) / "memory"
        self.mem.mkdir(parents=True)
        self.index = self.mem / "MEMORY.md"

    def tearDown(self):
        self._tmp.cleanup()

    def env(self, core=True, **extra):
        env = hermetic_env(home=self.root / "home", SUTANDO_TEST_MODE="1", SUTANDO_WORKSPACE=str(self.ws),
                           CLAUDE_CONFIG_DIR=str(self.home))
        for name in ("SUTANDO_MEMORY_DIR", "SUTANDO_PRIVATE_DIR", "SUTANDO_CORE_SESSION", "CLAUDE_HOME",
                     "SUTANDO_CLAUDE_WORKING_DIR"):
            env.pop(name, None)
        if core:
            env["SUTANDO_CORE_SESSION"] = "1"
        env.update(extra)
        return env

    def run_check(self, file, text=RULE, *, cwd=None, core=True, **env_extra):
        argv = ["--file", str(file), "--text", text] + (["--cwd", str(cwd)] if cwd else [])
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env(core, **env_extra), clear=True), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = src.main(argv)
        lines = out.getvalue().splitlines()
        verdict = lines[0].split(":", 1)[0] if lines else ""
        say = lines[1] if len(lines) > 1 else ""
        return code, verdict, say, out.getvalue()

    def test_the_command_line_prints_the_verdict_and_the_sentence(self):
        self.index.write_text(f"- {RULE}\n")
        run = subprocess.run([sys.executable, str(SCRIPT), "--file", str(self.index), "--text", RULE],
                             capture_output=True, text=True, env=self.env(), timeout=120, cwd=str(self.other))
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.splitlines()[1], f"say: saved to {self.index}, and it is loaded every session")
        missing = subprocess.run([sys.executable, str(SCRIPT), "--file", str(self.mem / "none.md"), "--text", RULE],
                                 capture_output=True, text=True, env=self.env(), timeout=120, cwd=str(self.other))
        self.assertEqual(missing.returncode, 1, missing.stdout)
        self.assertTrue(missing.stdout.startswith("not-saved: "), missing.stdout)

    def test_an_answer_that_cannot_be_measured_is_not_a_verdict(self):
        self.index.write_text(f"- {RULE}\n")
        with mock.patch.object(src, "_health_check", return_value=None):
            got = self.run_check(self.index)
        self.assertEqual((got[0], got[1], got[2]), (2, "cannot-answer", ""), got[3])
        broken = Path(self._tmp.name) / "broken"
        (broken / "src").mkdir(parents=True)
        for body in ("raise SystemExit(3)\n", "1 / 0\n", "x = 1\n"):
            (broken / "src" / "health-check.py").write_text(body)
            with mock.patch.object(src, "REPO", broken):
                self.assertIsNone(src._health_check(), body)
        topic = self.mem / "feedback_no_index.md"
        topic.write_text(f"{RULE}\n")
        self.index.unlink()
        self.assert_verdict(self.run_check(topic), 0, "read-on-demand", "it is read on demand")
        with mock.patch.object(src.subprocess, "run", side_effect=OSError("no bash")):
            self.assertIsNone(src.core_working_dir())
            self.assertEqual(src.injected_personal_text(), "")

    def assert_verdict(self, got, code, verdict, say_part):
        self.assertEqual((got[0], got[1]), (code, verdict), got[3])
        self.assertIn(say_part, got[2], got[3])

    # ── the memory index: stated in the loaded part, and each side of the cutoff ──
    def test_a_rule_stated_in_the_loaded_part_of_the_index_is_loaded_every_session(self):
        self.index.write_text(f"# Memory Index\n- {RULE}\n")
        self.assert_verdict(self.run_check(self.index), 0, "loaded-every-session",
                            f"say: saved to {self.index}, and it is loaded every session")

    def test_line_200_loads_and_line_201_does_not(self):
        filler = "".join(f"- filler {i}\n" for i in range(199))
        self.index.write_text(filler + f"- {RULE}\n")
        self.assert_verdict(self.run_check(self.index), 0, "loaded-every-session", "loaded every session")
        self.index.write_text("- one more\n" + filler + f"- {RULE}\n")
        self.assert_verdict(self.run_check(self.index), 0, "read-on-demand",
                            f"say: saved to {self.index}; it is read on demand")

    def test_a_rule_past_25000_bytes_of_the_index_is_not_loaded(self):
        self.index.write_text("x" * 24_990 + "\n" + f"- {RULE}\n")
        self.assert_verdict(self.run_check(self.index), 0, "read-on-demand", "it is read on demand")

    # ── a topic memory file is on demand; only the index line's own text is loaded ──
    def test_a_topic_file_is_on_demand_even_when_a_loaded_index_line_points_to_it(self):
        topic = self.mem / "feedback_release_approval.md"
        topic.write_text(f"{RULE}\n")
        self.index.write_text("# Memory Index\n")
        self.assert_verdict(self.run_check(topic), 0, "read-on-demand", f"saved to {topic}; it is read on demand")

        self.index.write_text("# Memory Index\n[release approval](feedback_release_approval)\n")
        got = self.run_check(topic)
        self.assert_verdict(got, 0, "read-on-demand", f"saved to {topic}; it is read on demand")
        self.assertIn("the rule itself is not stated there", got[3])

        self.index.write_text("".join(f"- filler {i}\n" for i in range(200))
                              + "[release approval](feedback_release_approval.md)\n")
        got = self.run_check(topic)
        self.assert_verdict(got, 0, "read-on-demand", "it is read on demand")
        self.assertIn("no index line", got[3])

        self.index.write_text(f"# Memory Index\n[{RULE}](feedback_release_approval)\n")
        self.assert_verdict(self.run_check(self.index), 0, "loaded-every-session",
                            f"saved to {self.index}, and it is loaded every session")

    # ── read-back failure: never a save ──
    def test_a_failed_read_back_is_not_saved(self):
        self.index.write_text("# Memory Index\n- a different rule\n")
        self.assert_verdict(self.run_check(self.index), 1, "not-saved", "say: not saved")
        self.assert_verdict(self.run_check(self.mem / "feedback_never_written.md"), 1, "not-saved", "say: not saved")
        self.assert_verdict(self.run_check(self.index, text="  "), 1, "not-saved", "say: not saved")

    # ── which memory folder: the CLI's and the engine's must be the same one ──
    def test_a_session_in_another_working_folder_is_not_saved(self):
        self.index.write_text(f"- {RULE}\n")
        got = self.run_check(self.index, cwd=self.other)
        self.assert_verdict(got, 1, "not-saved", "say: not saved")
        self.assertIn(claude_project_slug(self.other), got[3])
        self.assertIn(str(self.mem), got[3])

    def test_a_core_launched_from_a_separate_working_folder_is_not_saved(self):
        self.index.write_text(f"- {RULE}\n")
        got = self.run_check(self.index, SUTANDO_CLAUDE_WORKING_DIR=str(self.other))
        self.assert_verdict(got, 1, "not-saved", "say: not saved")
        self.assertIn(claude_project_slug(self.other), got[3])
        refused = self.run_check(self.index, SUTANDO_CLAUDE_WORKING_DIR="relative/folder")
        self.assertEqual((refused[0], refused[1]), (2, "cannot-answer"), refused[3])

    def test_a_memory_dir_override_that_differs_is_not_saved(self):
        override = Path(self._tmp.name).resolve() / "override-memory"
        override.mkdir()
        (override / "MEMORY.md").write_text(f"- {RULE}\n")
        self.index.write_text(f"- {RULE}\n")
        for file in (override / "MEMORY.md", self.index):
            got = self.run_check(file, SUTANDO_MEMORY_DIR=str(override))
            self.assert_verdict(got, 1, "not-saved", "say: not saved")
            self.assertIn(str(override), got[3])
        same = self.run_check(self.index, SUTANDO_MEMORY_DIR=str(self.mem))
        self.assert_verdict(same, 0, "loaded-every-session", "loaded every session")

    # ── the personal instructions file ──
    def test_personal_file_above_the_marker_in_a_core_session_only(self):
        personal = self.ws / "PERSONAL_CLAUDE.md"
        personal.write_text(f"{RULE}\n\n{MARKER}\n\nBelow: CODE-BELOW\n")
        self.assert_verdict(self.run_check(personal), 0, "loaded-every-session",
                            f"saved to {personal}, and it is loaded every session")
        self.assert_verdict(self.run_check(personal, text="Below: CODE-BELOW"), 0, "read-on-demand",
                            "it is read on demand")
        self.assert_verdict(self.run_check(personal, core=False), 0, "read-on-demand", "it is read on demand")

    def test_a_personal_copy_that_sessions_are_not_given_is_on_demand(self):
        host = self.ws / "hosts" / _host_label()
        host.mkdir(parents=True)
        (host / "PERSONAL_CLAUDE.md").write_text("Per-host rules\n")
        root_copy = self.ws / "PERSONAL_CLAUDE.md"
        root_copy.write_text(f"{RULE}\n")
        self.assert_verdict(self.run_check(root_copy), 0, "read-on-demand", "it is read on demand")

    # ── a handoff note is never a save; any other file is on demand ──
    def test_a_handoff_note_is_not_saved(self):
        for rel in ("relay/relay-20260101T000000Z.md", "relay/processed/relay-20260101T000000Z.md",
                    "session-state.md"):
            note = self.ws / rel
            note.parent.mkdir(parents=True, exist_ok=True)
            note.write_text(f"{RULE}\n")
            got = self.run_check(note)
            self.assert_verdict(got, 1, "not-saved", "say: not saved")
            self.assertIn("one handoff", got[3])

    def test_a_note_elsewhere_is_read_on_demand(self):
        note = self.ws / "notes" / "release.md"
        note.parent.mkdir()
        note.write_text(f"{RULE}\n")
        self.assert_verdict(self.run_check(note), 0, "read-on-demand", f"saved to {note}; it is read on demand")


if __name__ == "__main__":
    unittest.main(verbosity=2)
