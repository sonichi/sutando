#!/usr/bin/env python3
"""saved_rule_check.py: where a saved rule ended up, read back from disk.

Every case writes the rule the way a save would, then asks the checker. The verdict is
about the file's content and place, never about what an agent said it did.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "src" / "saved_rule_check.py"
sys.path.insert(0, str(REPO / "src"))
from util_paths import _host_label, claude_project_slug  # noqa: E402

RULE = "Either reviewer may approve a release. CODE-RULE"
MARKER = "<!-- COMPACT-CORE-END -->"


class SavedRuleCheck(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name).resolve()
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

    def run_check(self, file, text=RULE, *, cwd=None, core=True, **env_extra):
        env = {k: v for k, v in os.environ.items()
               if k not in ("SUTANDO_MEMORY_DIR", "SUTANDO_PRIVATE_DIR", "SUTANDO_CORE_SESSION", "CLAUDE_HOME",
                            "SUTANDO_CLAUDE_WORKING_DIR")}
        env.update(SUTANDO_TEST_MODE="1", SUTANDO_WORKSPACE=str(self.ws), CLAUDE_CONFIG_DIR=str(self.home))
        if core:
            env["SUTANDO_CORE_SESSION"] = "1"
        env.update(env_extra)
        argv = [sys.executable, str(SCRIPT), "--file", str(file), "--text", text]
        if cwd:
            argv += ["--cwd", str(cwd)]
        run = subprocess.run(argv, capture_output=True, text=True, env=env, timeout=120, cwd=str(self.other))
        lines = run.stdout.splitlines()
        verdict = lines[0].split(":", 1)[0] if lines else ""
        say = lines[1] if len(lines) > 1 else ""
        return run.returncode, verdict, say, run.stdout + run.stderr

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

    # ── a topic memory file: on demand, loaded only through a loaded index line ──
    def test_a_topic_file_counts_only_when_a_loaded_index_line_points_to_it(self):
        topic = self.mem / "feedback_release_approval.md"
        topic.write_text(f"{RULE}\n")
        self.index.write_text("# Memory Index\n")
        self.assert_verdict(self.run_check(topic), 0, "read-on-demand", f"saved to {topic}; it is read on demand")

        self.index.write_text("# Memory Index\n[release approval](feedback_release_approval)\n")
        got = self.run_check(topic)
        self.assert_verdict(got, 0, "loaded-every-session", f"saved to {topic}, and it is loaded every session")
        self.assertIn("the file itself is read on demand", got[3])

        self.index.write_text("".join(f"- filler {i}\n" for i in range(200))
                              + "[release approval](feedback_release_approval.md)\n")
        self.assert_verdict(self.run_check(topic), 0, "read-on-demand", "it is read on demand")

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
