#!/usr/bin/env python3
"""Exercise atomic snapshot publication and recovery of interrupted handoffs."""
from __future__ import annotations
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

from _helpers.hermetic_env import hermetic_env

REPO = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO / "src" / "session-handoff.sh"
PRIOR = "PRIOR SNAPSHOT — must survive a failed run\n"
MARKER = "<!-- session-handoff: capture complete -->"

sys.path.insert(0, str(REPO / "src"))
from util_paths import claude_project_slug


class Harness(unittest.TestCase):
    """Synthetic checkout + workspace so the real script can be executed."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = pathlib.Path(self._tmp.name)
        self.repo = root / "repo"
        self.ws = root / "ws"
        self.claude_home = root / "claude-config"
        (self.repo / "src").mkdir(parents=True)
        (self.repo / "skills").mkdir()
        (self.repo / "CLAUDE.md").write_text("# stub\n")
        self.ws.mkdir()
        self.claude_home.mkdir()
        for name in ("session-handoff.sh", "workspace_resolve.sh",
                     "sutando_config.py", "workspace_default.py", "hook_transcript_path.sh",
                     "context_resume.py", "util_paths.py"):
            shutil.copy(REPO / "src" / name, self.repo / "src" / name)
        # Without this chain the run dies before publish and every assertion
        # below passes for the wrong reason.
        (self.repo / "scripts").mkdir(exist_ok=True)
        for name in ("sutando-config.sh", "python-binary.sh"):
            shutil.copy(REPO / "scripts" / name, self.repo / "scripts" / name)
        # _find_repo_root() anchors on sutando.config.json, not the .local
        # override: writing only .local leaves root=None and resolves to $HOME.
        cfg = json.dumps({"workspace": {"path": str(self.ws)}}) + "\n"
        (self.repo / "sutando.config.json").write_text(cfg)
        (self.repo / "sutando.config.local.json").write_text(cfg)
        self.state = self.ws / "session-state.md"
        self.state.write_text(PRIOR)

    def tearDown(self):
        self._tmp.cleanup()

    #: Every exit from the publish step emits exactly one of these.
    PUBLISH_MARKERS = ("Session state saved", "publish failed", "capture incomplete")

    def assert_reached_publish(self, result):
        # Positive marker, not absence-of-known-failures: a negative list cannot
        # enumerate every early exit, and one slipped through.
        blob = (result.stdout or "") + (result.stderr or "")
        self.assertTrue(
            any(m in blob for m in self.PUBLISH_MARKERS),
            "harness never reached the publish step (no publish marker in "
            f"output) — this assertion would pass vacuously. Got: {blob[:300]!r}",
        )

    def assert_isolated(self):
        """A tmpdir is not isolation until the resolved path is checked — this
        suite previously ran against ~/sutando-workspace."""
        out = subprocess.run(
            ["bash", str(self.repo / "scripts" / "sutando-config.sh"), "workspace"],
            capture_output=True, text=True, cwd=str(self.repo),
            env=self.handoff_env(), timeout=30,
        ).stdout.strip()
        self.assertTrue(
            out and pathlib.Path(out).resolve() == self.ws.resolve(),
            f"harness is NOT isolated: script resolves workspace to {out!r}, "
            f"expected {self.ws}. Every assertion below would watch a file "
            f"nothing writes.",
        )

    def stages(self):
        """Staging files the script creates beside the destination."""
        return sorted(self.ws.glob("session-state.md.tmp.*"))

    def handoff_env(self, **extra):
        return hermetic_env(home=self.repo.parent, SUTANDO_REPO_DIR=str(self.repo),
                            CLAUDE_CONFIG_DIR=str(self.claude_home), **extra)

    def run_handoff(self, env_extra=None, timeout=180, *, hook_input=None):
        return subprocess.run(
            ["bash", str(self.repo / "src" / "session-handoff.sh")],
            capture_output=True, text=True, env=self.handoff_env(**(env_extra or {})),
            timeout=timeout, input=hook_input, cwd=str(self.repo),
            stdin=subprocess.DEVNULL if hook_input is None else None,
        )


class TestPublishBehaviour(Harness):
    def test_successful_publish_replaces_the_prior_snapshot(self):
        # The only case proving the harness can publish at all; without it the
        # failure assertions can hold vacuously.
        self.assert_isolated()
        r = self.run_handoff()
        self.assert_reached_publish(r)
        self.assertEqual(r.returncode, 0, f"expected success, got {r.returncode}: {r.stderr[:400]!r}")
        self.assertIn("Session state saved", r.stdout)
        body = self.state.read_text()
        self.assertNotEqual(body, PRIOR, "a successful publish must replace the previous snapshot")
        self.assertIn("## Recent Conversation", body,
                      "the published snapshot must be the real capture, not a stub")
        self.assertTrue(body.rstrip().endswith(MARKER),
                        "the terminal marker must be the last line of a published snapshot")
        self.assertEqual(self.stages(), [], "a successful publish must leave no staging file behind")

    def test_failed_rename_keeps_the_snapshot_and_reports_failure(self):
        # A stub `mv` on PATH: a directory at the destination does not fail the
        # rename (mv moves the file inside it), and chflags did not either.
        self.assert_isolated()
        bin_dir = pathlib.Path(self._tmp.name) / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "mv"
        stub.write_text("#!/bin/sh\nexit 1\n")
        stub.chmod(0o755)
        r = self.run_handoff(env_extra={"PATH": f"{bin_dir}:{os.environ.get('PATH','')}"})
        self.assert_reached_publish(r)
        self.assertNotEqual(r.returncode, 0, "a failed publish must exit non-zero")
        self.assertNotIn("Session state saved", r.stdout,
                         "a failed publish must not print the success line")
        self.assertEqual(self.state.read_text(), PRIOR,
                         "the previous snapshot must be byte-identical")

    def test_hook_retry_preserves_conversation_and_retires_relay_after_publish(self):
        self.assert_isolated()
        project = self.claude_home / "projects" / claude_project_slug(self.repo.resolve())
        project.mkdir(parents=True)
        decoy = {"type": "user", "message": {"content": "Unrelated latest session"}}
        (project / "latest.jsonl").write_text(json.dumps(decoy) + "\n", encoding="utf-8")
        transcript = self.repo.parent / "hook transcript.jsonl"
        turns = [("user", "Keep investigating the retry"), ("assistant", "The failing step is isolated")]
        transcript.write_text("".join(json.dumps({"type": role, "message": {"content": text}}) + "\n"
                                      for role, text in turns), encoding="utf-8")
        payload = json.dumps({"hook_event_name": "PreCompact", "transcript_path": str(transcript)})

        notes = self.ws / "relay"
        notes.mkdir()
        followup = notes / "relay-followup.md"
        decision = notes / "relay-decision.md"
        followup.write_bytes(b"New follow-up\n")
        decision.write_bytes(b"Keep the previous decision\n")
        # A stale heading must not make the new note eligible for retirement.
        prior = f"{PRIOR}\n### {followup.name}\nOlder follow-up\n".encode("utf-8")
        self.state.write_bytes(prior)

        bin_dir = self.repo.parent / "bin"
        bin_dir.mkdir()
        mv = bin_dir / "mv"
        mv.write_text('#!/bin/sh\n[ "$2" = "$FIXTURE_SNAPSHOT" ] && exit 1\ncommand -p mv "$@"\n')
        mv.chmod(0o755)
        failed = self.run_handoff({"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', os.defpath)}",
                                   "FIXTURE_SNAPSHOT": str(self.state.resolve())}, hook_input=payload)
        self.assertEqual(failed.returncode, 1)
        self.assertIn("publish failed", failed.stderr)
        self.assertNotIn("Session state saved", failed.stdout)
        self.assertEqual(self.state.read_bytes(), prior)
        self.assertEqual(followup.read_bytes(), b"New follow-up\n")
        self.assertEqual(decision.read_bytes(), b"Keep the previous decision\n")
        self.assertFalse((notes / "processed").exists())
        stage, = self.stages()
        staged_body = stage.read_text(encoding="utf-8")
        self.assertIn("**User:** Keep investigating the retry\n\n"
                      "**Assistant:** The failing step is isolated", staged_body)
        self.assertIn(f"### {followup.name}\nNew follow-up\n", staged_body)
        self.assertIn(f"### {decision.name}\nKeep the previous decision\n", staged_body)
        self.assertTrue(staged_body.endswith(MARKER + "\n"))

        with transcript.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": "user", "message": {"content": "Retry now"}}) + "\n")
        retried = self.run_handoff(hook_input=payload)
        self.assertEqual(retried.returncode, 0, retried.stderr)
        self.assertIn("Session state saved", retried.stdout)
        body = self.state.read_text(encoding="utf-8")
        self.assertIn("**User:** Keep investigating the retry\n\n"
                      "**Assistant:** The failing step is isolated\n\n**User:** Retry now", body)
        self.assertNotIn("Unrelated latest session", body)
        self.assertNotIn("Older follow-up", body)
        self.assertEqual(body.count(f"### {followup.name}\nNew follow-up\n"), 1)
        self.assertEqual(body.count(f"### {decision.name}\nKeep the previous decision\n"), 1)
        self.assertTrue(body.endswith(MARKER + "\n"))
        self.assertEqual(self.stages(), [stage])
        self.assertEqual(list(notes.glob("relay-*.md")), [])
        self.assertEqual((notes / "processed" / followup.name).read_bytes(), b"New follow-up\n")
        self.assertEqual((notes / "processed" / decision.name).read_bytes(), b"Keep the previous decision\n")

    def test_a_relay_note_is_in_the_snapshot_for_one_handoff_only(self):
        self.assert_isolated()
        notes = self.ws / "relay"
        notes.mkdir()
        header = "## Relay Notes (one cycle only: anything here that must last has to be saved to memory)"

        def handoff(note_name, note_text, said):
            (notes / note_name).write_text(note_text, encoding="utf-8")
            transcript = self.repo.parent / f"{note_name}.jsonl"
            transcript.write_text(json.dumps({"type": "user", "message": {"content": said}}) + "\n",
                                  encoding="utf-8")
            payload = json.dumps({"hook_event_name": "PreCompact", "transcript_path": str(transcript)})
            run = self.run_handoff(hook_input=payload)
            self.assertEqual(run.returncode, 0, run.stderr)
            return self.state.read_text(encoding="utf-8")

        # Neither transcript mentions the rule, so only the note can carry it.
        first = handoff("relay-20260101T000000Z.md", "Rule taught: CODE-RULE-ONE\n", "Tidy the notes")
        self.assertIn("**User:** Tidy the notes", first)
        self.assertEqual(first.count(header), 1)
        self.assertIn("CODE-RULE-ONE", first)

        second = handoff("relay-20260102T000000Z.md", "Renaming folders: CODE-UNRELATED\n", "Check the weather")
        self.assertIn("**User:** Check the weather", second)
        self.assertNotIn("Tidy the notes", second)
        self.assertEqual(second.count(header), 1)
        self.assertIn("CODE-UNRELATED", second)
        self.assertNotIn("CODE-RULE-ONE", second, "a relay note must not outlive one handoff")
        kept = [p for p in self.ws.rglob("*") if p.is_file() and "CODE-RULE-ONE" in p.read_text(errors="ignore")]
        self.assertEqual(kept, [notes / "processed" / "relay-20260101T000000Z.md"])

    def test_incomplete_capture_keeps_the_snapshot_and_pending_relay(self):
        self.assert_isolated()
        notes = self.ws / "relay"
        notes.mkdir()
        note = notes / "relay-followup.md"
        note.write_bytes(b"New follow-up\n")
        prior = f"{PRIOR}\n### {note.name}\nOlder follow-up\n".encode("utf-8")
        self.state.write_bytes(prior)

        bin_dir = self.repo.parent / "bin"
        bin_dir.mkdir()
        removed = self.repo.parent / "removed-marker"
        tail = bin_dir / "tail"
        tail.write_text('''#!/bin/sh
case "$3" in
    "$FIXTURE_SNAPSHOT".tmp.*)
        command -p tail -n 1 "$3" > "$FIXTURE_REMOVED_MARKER" || exit 1
        sed '$d' "$3" > "$3.partial" || exit 1
        command -p mv "$3.partial" "$3" || exit 1
        ;;
esac
command -p tail "$@"
''', encoding="utf-8")
        tail.chmod(0o755)
        failed = self.run_handoff({"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', os.defpath)}",
                                   "FIXTURE_SNAPSHOT": str(self.state.resolve()),
                                   "FIXTURE_REMOVED_MARKER": str(removed)})
        self.assertEqual(removed.read_text(encoding="utf-8"), MARKER + "\n")
        self.assertEqual(failed.returncode, 1)
        self.assertIn("capture incomplete", failed.stderr)
        self.assertNotIn("publish failed", failed.stderr)
        self.assertNotIn("Session state saved", failed.stdout)
        self.assertEqual(self.state.read_bytes(), prior)
        self.assertEqual(note.read_bytes(), b"New follow-up\n")
        self.assertFalse((notes / "processed").exists())
        self.assertEqual(self.stages(), [])

    def test_interrupted_capture_leaves_the_previous_snapshot_intact(self):
        # Synchronise on the staging file: a bare wait(timeout) passes when the
        # script dies early for an unrelated reason, interrupting nothing.
        self.assert_isolated()
        proc = subprocess.Popen(
            ["bash", str(self.repo / "src" / "session-handoff.sh")],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL, cwd=str(self.repo),
            env=self.handoff_env(),
        )
        try:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                if self.stages():
                    break
                if proc.poll() is not None:
                    self.fail(
                        "script exited before creating a staging file — nothing "
                        f"was interrupted (rc={proc.returncode})")
                time.sleep(0.02)
            else:
                self.fail("no staging file appeared within 30s — capture never started")

            self.assertIsNone(proc.poll(), "process must still be capturing when killed")
            proc.kill()
        finally:
            proc.communicate(timeout=10)

        self.assertEqual(self.state.read_text(), PRIOR,
                         "an interrupted run must not touch the destination")

    def test_kill_in_the_tail_window_does_not_publish(self):
        # Green under both gates: a killed run never reaches the gate at all.
        # test_the_gate_is_the_last_line_not_a_section is the discriminator.
        self.assert_isolated()
        proc = subprocess.Popen(
            ["bash", str(self.repo / "src" / "session-handoff.sh")],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL, cwd=str(self.repo),
            env=self.handoff_env(),
        )
        try:
            deadline = time.monotonic() + 60
            killed_in_window = False
            while time.monotonic() < deadline:
                stage = self.stages()
                if stage:
                    text = stage[0].read_text(errors="replace")
                    if "## Recent Conversation" in text and MARKER not in text:
                        proc.kill()
                        killed_in_window = True
                        break
                if proc.poll() is not None:
                    break
                time.sleep(0.01)
            self.assertTrue(
                killed_in_window,
                "never observed a stage past the old gate and short of the marker "
                "— the window this test exists for was not exercised")
        finally:
            proc.communicate(timeout=10)

        self.assertEqual(
            self.state.read_text(), PRIOR,
            "a run killed in the tail window must not publish")

    def test_the_gate_is_the_last_line_not_a_section(self):
        # A section gate pins a token, not a position: any section added after
        # it narrows the gate with nothing to catch the regression.
        src = SCRIPT.read_text()
        self.assertIn('tail -n 1 "$STATE_TMP"', src,
                      "the publish gate must test the LAST line of the stage")
        self.assertNotIn(
            "grep -q '^## Recent Conversation' " + chr(34) + "$STATE_TMP" + chr(34), src,
            "the section-token gate must not be the publish gate")
        body = src.split('} > "$STATE_TMP"')[0]
        self.assertLess(body.rfind("## Relay Notes"), body.rfind("CAPTURE_END_MARKER"),
                        "the marker must be emitted after every section")

    def test_a_stage_is_used_not_the_destination(self):
        src = SCRIPT.read_text()
        self.assertNotIn('} > "$STATE_FILE"', src,
                         "capture must not redirect at the destination")
        self.assertIn('} > "$STATE_TMP"', src)

    def test_success_line_is_downstream_of_the_rename(self):
        src = SCRIPT.read_text()
        tail = src.split('} > "$STATE_TMP"')[-1]
        mv_at = tail.find('mv "$STATE_TMP" "$STATE_FILE"')
        ok_at = tail.find("Session state saved")
        self.assertNotEqual(mv_at, -1, "publish must be a rename")
        self.assertNotEqual(ok_at, -1)
        self.assertLess(mv_at, ok_at,
                        "the success line must come after the rename, not before")
        self.assertRegex(tail[:ok_at], r'if\s+!\s+mv "\$STATE_TMP"',
                         "the rename's exit status must gate the success line")

    def test_script_is_syntactically_valid(self):
        r = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
