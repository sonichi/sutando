#!/usr/bin/env python3
"""saved_rule_check.py: where a saved rule ended up, read back from disk.

Every case writes the rule the way a save would, then asks the checker. The verdict is
about the file's content and place, never about what an agent said it did.
"""
import contextlib
import json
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
        self.work = root / "working-folder"
        self.other = root / "other-working-folder"
        for folder in (self.ws, self.home, self.work, self.other):
            folder.mkdir()
        self.mem = self.home / "projects" / claude_project_slug(self.work) / "memory"
        self.mem.mkdir(parents=True)
        self.index = self.mem / "MEMORY.md"
        self.settings = self.work / ".claude" / "settings.json"
        self.settings.parent.mkdir()
        self.register()
        self.trust(self.work)

    def register(self, matcher="", path=None, **keys):
        """Write a settings file holding the personal-instructions hook under ``matcher`` (None: no hook)."""
        hook = {"matcher": matcher, "hooks": [{"type": "command", "command": f'bash "{src.HINT_SCRIPT}"'}]}
        body = dict({"hooks": {"SessionStart": [] if matcher is None else [hook]}}, **keys)
        (path or self.settings).write_text(json.dumps(body))

    def trust(self, *folders):
        record = {"projects": {str(f): {"hasTrustDialogAccepted": True} for f in folders}}
        (self.home / ".claude.json").write_text(json.dumps(record))

    def tearDown(self):
        self._tmp.cleanup()

    def env(self, core=True, **extra):
        env = hermetic_env(home=self.root / "home", SUTANDO_TEST_MODE="1", SUTANDO_WORKSPACE=str(self.ws),
                           CLAUDE_CONFIG_DIR=str(self.home))
        for name in ("SUTANDO_MEMORY_DIR", "SUTANDO_PRIVATE_DIR", "SUTANDO_CORE_SESSION", "CLAUDE_HOME",
                     "SUTANDO_CLAUDE_WORKING_DIR"):
            env.pop(name, None)
        env.update(SUTANDO_CLAUDE_WORKING_DIR=str(self.work), SUTANDO_MEMORY_DIR=str(self.mem))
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
        self.assertEqual(run.stdout.splitlines()[1], f"say: saved to {self.index}; configured to load every session; actual load unverified")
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
                            f"say: saved to {self.index}; configured to load every session; actual load unverified")

    def test_line_200_loads_and_line_201_does_not(self):
        filler = "".join(f"- filler {i}\n" for i in range(199))
        self.index.write_text(filler + f"- {RULE}\n")
        self.assert_verdict(self.run_check(self.index), 0, "loaded-every-session", "configured to load every session; actual load unverified")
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
                            f"saved to {self.index}; configured to load every session; actual load unverified")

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

    def test_folders_that_differ_are_answered_by_where_the_file_is(self):
        override = self.root / "override-memory"
        override.mkdir()
        (override / "MEMORY.md").write_text(f"- {RULE}\n")
        self.index.write_text(f"- {RULE}\n")
        topic = self.mem / "feedback_release_approval.md"
        topic.write_text(f"{RULE}\n")

        # In the folder the CLI loads: the normal answer, with a note about the engine's folder.
        got = self.run_check(self.index, SUTANDO_MEMORY_DIR=str(override))
        self.assert_verdict(got, 0, "loaded-every-session", f"saved to {self.index}; configured to load every session; actual load unverified")
        self.assertIn(f"note: the engine reads a different folder, {override}", got[3])
        got = self.run_check(topic, SUTANDO_MEMORY_DIR=str(override))
        self.assert_verdict(got, 0, "read-on-demand", f"saved to {topic}; it is read on demand")
        self.assertIn("note: the engine reads a different folder", got[3])

        # Only in the engine's folder: not saved, and the reason names the folder to use.
        got = self.run_check(override / "MEMORY.md", SUTANDO_MEMORY_DIR=str(override))
        self.assert_verdict(got, 1, "not-saved", "say: not saved")
        self.assertIn(f"the CLI loads memory from {self.mem}: save the rule there", got[3])

        # One folder for both: the normal answer and no note.
        same = self.run_check(self.index, SUTANDO_MEMORY_DIR=str(self.mem))
        self.assert_verdict(same, 0, "loaded-every-session", "configured to load every session; actual load unverified")
        self.assertNotIn("note:", same[3])

    # ── a worktree or subfolder shares the repository's one memory folder ──
    def git(self, *argv, cwd):
        run = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *argv],
                             cwd=str(cwd), capture_output=True, text=True, timeout=60,
                             env=hermetic_env(home=self.root / "home"))
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_a_worktree_session_loads_the_main_checkouts_memory_folder(self):
        main, tree = self.root / "main-checkout", self.root / "linked-worktree"
        main.mkdir()
        self.git("init", "-q", cwd=main)
        self.git("commit", "-q", "--allow-empty", "-m", "first", cwd=main)
        self.git("worktree", "add", "-q", str(tree), cwd=main)
        (main / "sub").mkdir()
        self.trust(tree, main / "sub")
        for folder in (tree, main / "sub"):
            (folder / ".claude").mkdir()
            self.register(path=folder / ".claude" / "settings.json")
        by_main = self.home / "projects" / claude_project_slug(main) / "memory"
        by_tree = self.home / "projects" / claude_project_slug(tree) / "memory"
        for folder in (by_main, by_tree):
            folder.mkdir(parents=True)
            (folder / "MEMORY.md").write_text(f"- {RULE}\n")
        env = dict(SUTANDO_CLAUDE_WORKING_DIR=str(tree), SUTANDO_MEMORY_DIR=str(by_main))

        got = self.run_check(by_main / "MEMORY.md", **env)
        self.assert_verdict(got, 0, "loaded-every-session", "configured to load every session; actual load unverified")
        self.assertNotIn("note:", got[3])
        got = self.run_check(by_tree / "MEMORY.md", **env)
        self.assert_verdict(got, 0, "read-on-demand", "it is read on demand")
        self.assertIn("not one a session is given", got[3])

        # The engine reading the worktree-named folder does not make the CLI load it.
        got = self.run_check(by_tree / "MEMORY.md", **dict(env, SUTANDO_MEMORY_DIR=str(by_tree)))
        self.assert_verdict(got, 1, "not-saved", "say: not saved")
        self.assertIn(f"the CLI loads memory from {by_main}", got[3])

        sub = dict(env, SUTANDO_CLAUDE_WORKING_DIR=str(main / "sub"))
        self.assert_verdict(self.run_check(by_main / "MEMORY.md", **sub), 0, "loaded-every-session",
                            "configured to load every session")

    def test_a_repository_git_cannot_name_is_load_unverified(self):
        self.index.write_text(f"- {RULE}\n")
        note = self.ws / "notes.md"
        note.write_text(f"{RULE}\n")
        for failure in (mock.Mock(returncode=128, stdout="", stderr="fatal: detected dubious ownership"),
                        mock.Mock(returncode=0, stdout="/somewhere/bare.git\n", stderr=""), OSError("no git")):
            real = subprocess.run

            def fake(argv, *a, _failure=failure, **k):
                if argv[0] != "git":
                    return real(argv, *a, **k)
                if isinstance(_failure, Exception):
                    raise _failure
                return _failure

            with mock.patch.object(src.subprocess, "run", side_effect=fake):
                got = self.run_check(self.index)
                self.assert_verdict(got, 0, "load-unverified", "is not verified")
                self.assertIn("the memory folder the CLI loads is unknown", got[3])
                self.assert_verdict(self.run_check(note), 0, "read-on-demand", "it is read on demand")

    # ── the personal instructions file ──
    def test_personal_file_above_the_marker_in_a_core_session_only(self):
        personal = self.ws / "PERSONAL_CLAUDE.md"
        personal.write_text(f"{RULE}\n\n{MARKER}\n\nBelow: CODE-BELOW\n")
        self.assert_verdict(self.run_check(personal), 0, "loaded-every-session",
                            f"saved to {personal}; configured to load every session; actual load unverified")
        self.assert_verdict(self.run_check(personal, text="Below: CODE-BELOW"), 0, "read-on-demand",
                            "it is read on demand")
        self.assert_verdict(self.run_check(personal, core=False), 0, "read-on-demand", "it is read on demand")

    def test_an_injected_part_over_the_hook_cap_is_not_loaded_every_session(self):
        personal = self.ws / "PERSONAL_CLAUDE.md"

        def injected_size(padding):
            personal.write_text("x" * padding + f"\n{RULE}\n")
            with mock.patch.dict(os.environ, self.env(), clear=True):
                return src.hook_characters(src.injected_personal_text())

        at_cap = 5_000 + (src.HOOK_CONTEXT_CAP - injected_size(5_000))
        self.assertEqual(injected_size(at_cap), 10_000)
        self.assert_verdict(self.run_check(personal), 0, "loaded-every-session", "configured to load every session; actual load unverified")

        self.assertEqual(injected_size(at_cap + 1), 10_001)
        got = self.run_check(personal)
        self.assert_verdict(got, 0, "read-on-demand", f"saved to {personal}; it is read on demand")
        self.assertIn("10001 characters", got[3])
        self.assertIn("move the marker up or shorten the part above it", got[3])

        # A marker that brings the injected part back under the cap makes the rule loaded again.
        personal.write_text(f"{RULE}\n\n{MARKER}\n\n" + "x" * 20_000 + "\n")
        self.assert_verdict(self.run_check(personal), 0, "loaded-every-session", "configured to load every session; actual load unverified")
        self.assertEqual(src.hook_characters("a\U0001F600"), 3)

    # ── the script running is not the CLI loading it: the active registration decides ──
    def test_a_missing_disabled_or_narrower_hook_is_load_unverified(self):
        personal = self.ws / "PERSONAL_CLAUDE.md"
        personal.write_text(f"{RULE}\n")
        local = self.work / ".claude" / "settings.local.json"
        user = self.home / "settings.json"
        with mock.patch.dict(os.environ, self.env(), clear=True):
            self.assertIn(RULE, src.injected_personal_text(), "the script itself must succeed in every case below")

        def unverified(reason_part):
            got = self.run_check(personal)
            self.assert_verdict(got, 0, "load-unverified",
                                f"say: saved to {personal} and read back; that every session loads it is not verified")
            self.assertIn(reason_part, got[3])

        self.assert_verdict(self.run_check(personal), 0, "loaded-every-session", "configured to load every session; actual load unverified")

        self.register(matcher=None)
        unverified("hook is not registered")
        self.settings.unlink()
        unverified("hook is not registered")

        self.register(matcher="compact")
        unverified("registered only for compact")

        self.register(disableAllHooks=True)
        unverified(f"hooks are turned off (disableAllHooks) in {self.settings}")
        self.register()
        user.write_text(json.dumps({"disableAllHooks": True}))
        unverified(f"hooks are turned off (disableAllHooks) in {user}")
        local.write_text(json.dumps({"disableAllHooks": False}))
        self.assert_verdict(self.run_check(personal), 0, "loaded-every-session", "configured to load every session; actual load unverified")
        local.write_text("{not json")
        unverified("cannot be read")
        local.unlink()
        # A lower-precedence file that cannot be read, after a higher one already answered the key.
        local.write_text(json.dumps({"disableAllHooks": False}))
        self.register(matcher=None)
        user.write_text("{not json")
        unverified(f"{user} cannot be read")
        self.register()
        local.unlink()
        user.unlink()

        self.register(matcher="*")
        self.assert_verdict(self.run_check(personal), 0, "loaded-every-session", "configured to load every session; actual load unverified")
        self.settings.unlink()
        self.register(path=user)
        self.assert_verdict(self.run_check(personal), 0, "loaded-every-session", "configured to load every session; actual load unverified")

        self.trust(self.other)
        unverified("is not recorded as a trusted folder")
        (self.home / ".claude.json").unlink()
        unverified("is not recorded as a trusted folder")

    def test_auto_memory_that_is_off_is_load_unverified_and_a_named_folder_is_followed(self):
        self.index.write_text(f"- {RULE}\n")
        self.assert_verdict(self.run_check(self.index), 0, "loaded-every-session", "configured to load every session; actual load unverified")

        got = self.run_check(self.index, CLAUDE_CODE_DISABLE_AUTO_MEMORY="1")
        self.assert_verdict(got, 0, "load-unverified", "is not verified")
        self.assertIn("auto memory is turned off (CLAUDE_CODE_DISABLE_AUTO_MEMORY=1)", got[3])

        self.register(autoMemoryEnabled=False)
        got = self.run_check(self.index)
        self.assert_verdict(got, 0, "load-unverified", "is not verified")
        self.assertIn(f"auto memory is turned off (autoMemoryEnabled) in {self.settings}", got[3])

        # A named memory folder is the one the CLI loads; the default one is then the engine's alone.
        named = self.root / "named-memory"
        named.mkdir()
        (named / "MEMORY.md").write_text(f"- {RULE}\n")
        self.register(autoMemoryDirectory=str(named))
        got = self.run_check(named / "MEMORY.md")
        self.assert_verdict(got, 0, "loaded-every-session", "configured to load every session; actual load unverified")
        self.assertIn("note: the engine reads a different folder", got[3])
        got = self.run_check(self.index)
        self.assert_verdict(got, 1, "not-saved", "say: not saved")
        self.assertIn(f"the CLI loads memory from {named}", got[3])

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
