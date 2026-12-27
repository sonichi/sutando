#!/usr/bin/env python3
"""result_publish.py tells the agent about an attachment that would be left out, before anything is sent.

The bridges leave out a file that isn't there or that `policy/egress/attachment.py` doesn't let go, and the reader gets
the text and a line about it. The CLI refuses such a body (exit 2, nothing written) and names the file and a folder it can
be copied to. What only the bridge can know goes out: another source's own rules, and a file kept for the owner's DM.

Run: python3 tests/result-publish-attachments.test.py
"""
from __future__ import annotations

import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ, isolated_child_env

_BOX = tempfile.TemporaryDirectory(prefix="publish-files-")
WS = Path(os.path.realpath(_BOX.name)) / "ws"
for _folder in ("tasks/archive", "results", "state", "slack-inbox"):
    (WS / _folder).mkdir(parents=True)
isolate_os_environ(SUTANDO_TEST_MODE="1", SUTANDO_WORKSPACE=str(WS))

REPO = Path(__file__).resolve().parents[1]
CLI = REPO / "src" / "result_publish.py"
sys.path.insert(0, str(REPO / "src"))

import result_publish  # noqa: E402
from policy.egress import attachment  # noqa: E402

sys.path.insert(0, str(REPO / "packages" / "ag2-sparrow"))
from ag2_sparrow import result_publish as vendored_publish  # noqa: E402

# The bridge imports the vendored copy, so what is decided in this process is checked on both.
MODULES = (result_publish, vendored_publish)

TASK = "id: {tid}\nsource: {source}\nchannel_id: !room:example.org\naccess_tier: team\nchannel_kind: room\ntask: send it\n"


class Attachments(unittest.TestCase):
    def setUp(self):
        for path in [*(WS / "results").iterdir(), *(WS / "tasks").glob("*.txt"), *(WS / "slack-inbox").iterdir()]:
            path.unlink()
        self.elsewhere = tempfile.TemporaryDirectory(prefix="elsewhere-")
        self.addCleanup(self.elsewhere.cleanup)

    def file(self, folder, name="shot.png"):
        path = Path(folder) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"png")
        return path

    def publish(self, body, *flags, source="ag2space", name="task-1.txt"):
        """(exit code, what it said, whether the result was written), through the real command line."""
        if name.startswith("task-") and source:
            (WS / "tasks" / name).write_text(TASK.format(tid=name[:-4], source=source))
        target = WS / "results" / name
        target.unlink(missing_ok=True)
        done = subprocess.run([sys.executable, str(CLI), *flags, str(target)], input=body, capture_output=True, text=True,
                              timeout=60, env=isolated_child_env(SUTANDO_TEST_MODE="1", SUTANDO_WORKSPACE=str(WS)))
        return done.returncode, done.stderr, target.exists()

    def test_a_file_from_elsewhere_is_refused_with_its_name_and_where_to_put_it(self):
        path = self.file(self.elsewhere.name, "stop-phone.png")
        for source, name in (("ag2space", "task-1.txt"), ("remote-gateway", "task-1.txt"), ("discord", "task-1.txt"),
                             ("telegram", "task-1.txt"), ("slack", "task-1.txt"), ("", "proactive-1.txt")):
            with self.subTest(source or name):
                code, said, written = self.publish(f"Here it is.\n[file: {path}]\n", source=source, name=name)
                self.assertEqual((code, written), (2, False), said)
                self.assertIn(f"  {path}: it is outside the folders files may be sent from", said)
                self.assertIn(f"Copy the file to {WS / 'results'} and name that copy", said)

    def test_the_copy_it_asks_for_goes_out(self):
        path = self.file(WS / "results", "stop-phone.png")
        for source in ("ag2space", "discord", "telegram", "slack"):
            code, said, written = self.publish(f"Here it is.\n[file: {path}]\n", source=source)
            self.assertEqual((code, written), (0, True), f"{source}: {said}")

    def test_a_missing_file_is_refused_whoever_would_send_it(self):
        for source in ("ag2space", "whatsapp"):
            code, said, written = self.publish(f"Here.\n[attach: {WS}/results/gone.png]\n", source=source)
            self.assertEqual((code, written), (2, False))
            self.assertIn("results/gone.png: there is no such file", said)
        self.assertIn("[file:]: it names no file", self.publish("Here.\n[file: ]\n")[1])

    def test_each_bad_file_is_named_and_a_good_one_is_not(self):
        good, bad = self.file(WS / "results", "good.png"), self.file(self.elsewhere.name, "bad.png")
        said = self.publish(f"Two.\n[file: {good}]\n[send: {bad}]\n[file: /nowhere/x.png]\n")[1]
        self.assertIn(f"  {bad}: it is outside", said)
        self.assertIn("  /nowhere/x.png: there is no such file", said)
        self.assertNotIn("good.png", said)

    def test_a_link_out_of_the_results_folder_is_refused(self):
        link = WS / "results" / "link.png"
        link.symlink_to(self.file(self.elsewhere.name))
        self.assertEqual(self.publish(f"Here.\n[file: {link}]\n")[0], 2)

    def test_what_attaches_nothing_goes_out(self):
        bad = self.file(self.elsewhere.name)
        for body in ("Just words.\n", f"Write it as `[file: {bad}]`.\n", f"[no-send] nothing to show\n[file: {bad}]\n"):
            code, said, written = self.publish(body)
            self.assertEqual((code, written), (0, True), f"{body}: {said}")

    def test_what_only_the_bridge_can_know_goes_out(self):
        bad = self.file(self.elsewhere.name)
        self.assertEqual(self.publish(f"Here.\n[file: {bad}]\n", source="whatsapp")[0::2], (0, True), "a source with rules of its own")
        received = self.file(WS / "slack-inbox")
        for source, name in (("slack", "task-1.txt"), ("", "proactive-1.txt")):
            self.assertEqual(self.publish(f"Here.\n[file: {received}]\n", source=source, name=name)[0::2], (0, True), name)
        self.assertEqual(self.publish(f"Here.\n[file: {received}]\n", source="discord")[0::2], (2, False), "Slack's alone")

    def test_a_file_kept_for_the_owners_dm_is_the_bridges_to_decide(self):
        kept = self.file(WS / "projects" / "p")
        (WS / "tasks" / "task-1.txt").write_text(TASK.format(tid="task-1", source="ag2space"))
        target, body = WS / "results" / "task-1.txt", f"Here.\n[file: {kept}]\n"
        for module in MODULES:
            with mock.patch.object(attachment, "is_owner_dm_sendable", lambda path, workspace: False, create=True):
                self.assertEqual(len(module.refused_files(target, body)), 1)
            with mock.patch.object(attachment, "is_owner_dm_sendable", lambda path, workspace: path == str(kept), create=True):
                self.assertEqual(module.refused_files(target, body), [])

    def test_a_pool_workers_own_results_folder_counts(self):
        own = self.file(WS / "workers" / "w" / "results")
        for module in MODULES:
            self.assertEqual(module.refused_files(own.parent / "task-1.txt", f"[file: {own}]\n"), [])
            self.assertEqual(len(module.refused_files(WS / "results" / "task-1.txt", f"[file: {own}]\n")), 1)

    def test_an_unreadable_task_and_a_copy_without_the_policy(self):
        target, body = WS / "results" / "task-1.txt", f"[file: {self.file(self.elsewhere.name)}]\n"
        (WS / "tasks" / "task-1.txt").write_bytes(b"source: \xff\n")
        for module in MODULES:
            self.assertEqual(len(module.refused_files(target, body)), 1, "every bridge leaves it out")
            with mock.patch.dict(sys.modules, {"policy.egress": None}):
                self.assertEqual(module.refused_files(target, body), [])

    def test_the_reasons_in_both_copies(self):
        bad, proactive = self.file(self.elsewhere.name), WS / "results" / "proactive-1.txt"
        for module in MODULES:
            self.assertEqual(module.refused_files(proactive, "Just words.\n"), [])
            self.assertEqual(module.refused_files(proactive, f"[file: ]\n[file: /nowhere/x.png]\n[file: {bad}]\n"), [
                ("[file:]", "it names no file"), ("/nowhere/x.png", "there is no such file"),
                (str(bad), "it is outside the folders files may be sent from")])

    def in_process(self, module, body, name="proactive-2.txt"):
        target, said = WS / "results" / name, io.StringIO()
        target.unlink(missing_ok=True)
        with mock.patch("sys.stderr", said), mock.patch.object(module, "read_stdin", lambda: body):
            return module.main(["result_publish.py", str(target)]), said.getvalue(), target.exists()

    def test_a_check_that_breaks_does_not_hold_a_reply(self):
        body = f"Here.\n[file: {self.file(self.elsewhere.name)}]\n"
        for module in MODULES:
            code, said, written = self.in_process(module, body)
            self.assertEqual((code, written), (2, False), said)
            with mock.patch.object(module, "refused_files", side_effect=RuntimeError("x")):
                code, said, written = self.in_process(module, body)
            self.assertEqual((code, written), (0, True), said)
            self.assertIn("attachment check not run (RuntimeError)", said)

    def test_a_script_and_the_override_skip_it(self):
        body = f"Here.\n[file: {self.file(self.elsewhere.name)}]\n"
        self.assertEqual(self.publish(body, "--allow-undeliverable")[0::2], (0, True))
        self.assertEqual(self.publish(body, "--machine-notice", name="proactive-1.txt")[0::2], (0, True))

    def test_slacks_folder_is_the_one_the_write_hook_knows(self):
        spec = importlib.util.spec_from_file_location("marker_guard", REPO / "hooks" / "result-file-marker-guard.py")
        hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook)
        self.assertEqual({k: v for k, v in hook.ADAPTER_EXTRA_ROOTS.items() if v}, {"slack": (result_publish._SLACK_INBOX,)})


if __name__ == "__main__":
    unittest.main()
