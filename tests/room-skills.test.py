#!/usr/bin/env python3
"""Offline `room_ops skills` lifecycle. Run with python3 tests/room-skills.test.py."""
from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ(SUTANDO_SUPPRESS_CCD_FALLBACK_BANNER="1")

import base64
import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "skills" / "agent-room-ops")]
import action
import room_ops
import room_skills as rs
import skill_install

ROOM = "!work:example.test"
AGENT = "@helper:example.test"
KEY = "sk_0123456789abcdef"
NAME = "meeting-notes"
FIRST = "1.0.0"
INSTALL = ["install", ROOM, KEY, FIRST, "--no-task"]
RESUME = ["resume", ROOM, "op-held"]
TIMES = 48 * 1024


def manifest(files):
    return [{"path": p, "size": len(b), "sha256": hashlib.sha256(b).hexdigest()} for p, b in files.items()]


def fingerprint(entries):
    data = "".join(f"{e['sha256']}  {e['size']}  {e['path']}\n"
                   for e in sorted(entries, key=lambda f: f["path"]))
    return "sha256:" + hashlib.sha256(data.encode()).hexdigest()


class Hub:
    def __init__(self):
        self.documents = {"scripts/notes.py": b"#" * (TIMES + 30), "empty.txt": b"",
                          "SKILL.md": b"---\nname: meeting-notes\ndescription: Take notes\n---\nA guide\n"}
        self.release(FIRST)
        self.installed = FIRST
        self.calls = []
        self.status = "succeeded"
        self.op_action = rs.INSTALL
        self.fail = None
        self.edit_chunk = None

    def release(self, version):
        files = manifest(self.documents)
        self.receipt = {"agent": AGENT, "key": KEY, "skill_id": f"example.test/@publisher/{NAME}",
                        "version": version, "files": files, "digest": fingerprint(files),
                        "size": sum(f["size"] for f in files), "authorized": "owner_approval",
                        "needs": [{"kind": "files", "tools": [], "note": None}]}

    def __call__(self, method, room, name, data=None, **opts):
        self.calls.append((method, name, data, opts))
        if method != "operation":
            action.permitted(method, name)
        if name == self.fail:
            return {"ok": False, "state": "refused", "reason": "unavailable"}
        if name == rs.STAGE:
            files = {f["path"]: base64.b64decode(f["data_b64"]) for f in data["files"]}
            result = {"name": data["name"], "excluded": [], "digest": fingerprint(manifest(files))}
        elif name in (rs.PUBLISH, rs.CONTRIBUTE) or (name == rs.INSTALL and "request_id" not in data):
            return {"ok": False, "state": "held", "operation_id": opts["operation_id"]}
        elif name == rs.INSTALL:
            result = {**self.receipt, "authorized": "owner_request"}
        elif method == "operation":
            result = {"operation": {"room_id": ROOM, "action": self.op_action, "status": self.status,
                                    "operation_id": name, "result": self.receipt}}
        elif name == rs.LIST:
            result = {"skills": [{**self.receipt, "name": NAME, "publisher": {"agent": "@author:example.test"},
                                  "installed": [{"agent": AGENT, "version": self.installed}]}]}
        elif name == rs.FETCH:
            path, offset = data["path"], data["offset"]
            f = next(e for e in self.receipt["files"] if e["path"] == path)
            piece = self.documents[path][offset:offset + TIMES]
            end = offset + len(piece)
            result = {**f, **{k: self.receipt[k] for k in ("key", "version", "digest", "skill_id")},
                      "offset": offset, "data_b64": base64.b64encode(piece).decode(),
                      "next_offset": end if end < f["size"] else None}
            if self.edit_chunk:
                result.update(self.edit_chunk)
        elif name == rs.CONFIRM:
            result = {"confirmed": True, "key": data["skill"], "version": data["version"], "digest": data["digest"]}
        else:
            raise AssertionError(name)
        return {"ok": True, "state": "done", "result": result, "acting_as": AGENT}


class RoomSkills(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.home = self.base / "core"
        self.root = self.home / "skills"
        self.target = self.root / NAME
        self.hub = Hub()
        env = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.home), "SUTANDO_CORE_RUNTIME": "claude"})
        env.start()
        self.addCleanup(env.stop)

    def invoke(self, *args):
        return rs.run(args, call=self.hub)

    def source(self):
        directory = self.base / NAME
        for p, data in self.hub.documents.items():
            (directory / p).parent.mkdir(parents=True, exist_ok=True)
            (directory / p).write_bytes(data)
        return directory

    def test_publish_stages_exact_bytes_and_holds_for_owner(self):
        directory = self.source()
        argv = ["publish", ROOM, str(directory), "--task-file", "task.txt", "--operation-id", "publish"]
        out = self.invoke(*argv)
        self.assertEqual((out["state"], out["operation_id"]), ("held", "publish"))
        stage, publish = self.hub.calls
        self.assertEqual((stage[1], publish[1]), (rs.STAGE, rs.PUBLISH))
        self.assertEqual(publish[2], {"digest": self.hub.receipt["digest"]})
        self.assertEqual(stage[3]["task_file"], "task.txt")
        self.assertNotIn("data_b64", json.dumps(out))
        self.hub.calls.clear()
        (directory / "link.md").symlink_to(directory / "SKILL.md")
        self.assertFalse(self.invoke(*argv)["ok"])
        self.assertFalse(self.hub.calls)

    def test_contribution_stages_exact_base_and_resumes_without_installing(self):
        out = self.invoke("contribute", ROOM, KEY, FIRST, str(self.source()), "--changelog", "Add a template",
                          "--task-file", "task.txt")
        self.assertEqual(out["state"], "held")
        stage, proposal = self.hub.calls
        self.assertEqual((stage[1], proposal[1]), (rs.STAGE, rs.CONTRIBUTE))
        self.assertEqual(proposal[2], {"skill": KEY, "base_version": FIRST, "digest": self.hub.receipt["digest"],
                                       "changelog": "Add a template"})
        self.hub.op_action = rs.CONTRIBUTE
        self.hub.receipt = {"proposal_id": "sp_0123456789abcdef", "published": None, "changed": True}
        out = self.invoke("resume", ROOM, out["operation_id"])
        self.assertEqual(out["state"], "proposed")
        self.assertEqual(out["result"], self.hub.receipt)
        self.assertFalse(self.root.exists())

    def test_owner_dm_outcome_follows_the_same_agent_to_the_checked_source_room(self):
        dm = "!dm:example.test"
        _, pp = action._owners()
        visits = []
        gate = {AGENT: {"rooms": [dm]}}
        identity = {dm: "fixture", ROOM: "different"}

        def credential(room, *_args, **_kw):
            visits.append(room)
            return "https://example.test/relay", identity[room], AGENT

        def tool(method, payload):
            if method == "operation.inspect":
                return self.hub("operation", visits[-1], payload["operation_id"])["result"]
            self.assertEqual(payload["room_id"], ROOM)
            verb = method.rsplit(".", 1)[1]
            result = self.hub(verb, ROOM, payload["action"], payload["arguments"])
            return {"status": "completed", "action": payload["action"], "result": result["result"]}

        argv = ["resume", dm, "op-held", "--from-outcome"]
        with mock.patch.object(action, "credential", credential), mock.patch.object(
                action._gateway, "load_gate", return_value=gate), mock.patch.object(
                pp.Actions, "tool", side_effect=tool):
            self.assertFalse(rs.run(argv)["ok"])
            gate[AGENT]["rooms"].append(ROOM)
            self.assertFalse(rs.run(argv)["ok"])
            self.assertFalse(self.target.exists())
            identity[ROOM] = identity[dm]
            visits.clear()
            out = rs.run(argv)
            self.assertEqual(out["state"], "installed", out)
            self.assertEqual(visits[0], dm)
            self.assertEqual(set(visits[1:]), {ROOM})
            self.assertEqual(skill_install.read_provenance(self.target)["room_id"], ROOM)
            self.assertEqual(self.hub.calls[-1][1], rs.CONFIRM)

    def test_cli_approval_then_discovery_and_confirmation(self):
        def cli(args):
            with mock.patch.object(action, "run", self.hub), contextlib.redirect_stdout(io.StringIO()) as stream:
                rc = room_ops._main(["skills", *args])
            return rc, json.loads(stream.getvalue())

        rc, held = cli([*INSTALL, "--operation-id", "op-held"])
        self.assertEqual((rc, held["state"]), (1, "held"))
        for status in ("pending", "cancelled", "failed"):
            self.hub.status = status
            self.assertEqual(cli(RESUME)[1]["state"], status)
            self.assertFalse(self.root.exists())
        self.hub.status = "succeeded"
        rc, out = cli(RESUME)
        self.assertEqual((rc, out["state"]), (0, "installed"), out)
        self.assertEqual(Path(out["result"]["entrypoint"]), self.target / "SKILL.md")
        self.assertEqual(skill_install.local_version(self.target), FIRST)
        for p, data in self.hub.documents.items():
            self.assertEqual((self.target / p).read_bytes(), data)
        fetches = [data for _, name, data, _ in self.hub.calls if name == rs.FETCH]
        self.assertEqual([d["offset"] for d in fetches], [0, TIMES, 0, 0])
        self.assertTrue(all(d["digest"] == self.hub.receipt["digest"] for d in fetches))
        self.assertEqual(self.hub.calls[-1][1], rs.CONFIRM)
        self.assertEqual(sum(c[1] == rs.INSTALL for c in self.hub.calls), 1)

    def test_request_and_receipt_retry_without_reinstalling(self):
        self.hub.fail = rs.CONFIRM
        out = self.invoke(*INSTALL, "--request-id", "sr_0123456789abcdef")
        self.assertEqual(out["state"], "confirmation_pending", out)
        self.assertEqual(self.hub.calls[0][2]["request_id"], "sr_0123456789abcdef")
        self.hub.fail = None
        self.hub.calls.clear()
        with mock.patch.object(skill_install, "atomic_install", side_effect=AssertionError):
            self.assertTrue(self.invoke("confirm", ROOM, KEY)["ok"])
            self.assertFalse(self.invoke(*RESUME)["result"]["changed"])
        self.assertNotIn(rs.FETCH, [c[1] for c in self.hub.calls])

    def test_list_only_offers_update_and_local_edits_are_preserved(self):
        self.assertTrue(self.invoke(*RESUME)["ok"])
        self.hub.release("1.0.1")
        self.hub.calls.clear()
        entry = self.invoke("list", ROOM)["result"]["skills"][0]
        self.assertEqual((entry["local_version"], entry["update_available"]), (FIRST, True))
        self.assertEqual([c[1] for c in self.hub.calls], [rs.LIST])
        self.hub.installed = "1.0.1"
        file = self.target / "SKILL.md"
        file.write_text("owner edit")
        self.assertFalse(self.invoke(*RESUME)["ok"])
        self.assertEqual(file.read_text(), "owner edit")

    def test_update_swap_failure_rolls_back_then_recovers(self):
        self.assertTrue(self.invoke(*RESUME)["ok"])
        self.hub.installed = "1.1.0"
        self.hub.documents["SKILL.md"] += b"new version"
        self.hub.release(self.hub.installed)
        before = (self.target / "SKILL.md").read_bytes()
        replace = os.replace

        def fail(source, target):
            if target == self.target and not source.name.endswith(".previous"):
                raise OSError("failed swap")
            replace(source, target)

        with mock.patch.object(os, "replace", side_effect=fail):
            self.assertFalse(self.invoke(*RESUME)["ok"])
        self.assertEqual((self.target / "SKILL.md").read_bytes(), before)
        self.target.rename(self.root / f".{NAME}.previous")
        self.assertTrue(self.invoke(*RESUME)["ok"])
        self.assertEqual(skill_install.local_version(self.target), "1.1.0")

    def interrupted_cleanup(self):
        self.assertTrue(self.invoke(*RESUME)["ok"])
        self.hub.installed = "1.1.0"
        self.hub.documents["SKILL.md"] += b"updated instructions"
        self.hub.release(self.hub.installed)
        self.hub.receipt["previous_version"] = FIRST
        backup = self.root / f".{NAME}.previous"
        self.hub.calls.clear()
        with mock.patch.object(skill_install.shutil, "rmtree", side_effect=OSError("interrupted")) as remove:
            self.assertFalse(self.invoke(*RESUME)["ok"])
            remove.assert_called_once_with(backup)
        self.assertEqual(skill_install.local_version(self.target), self.hub.installed)
        self.assertEqual(skill_install.local_version(backup), FIRST)
        self.assertNotIn(rs.CONFIRM, [c[1] for c in self.hub.calls])
        self.hub.calls.clear()
        return backup

    def test_resume_completes_interrupted_cleanup_without_reinstalling(self):
        backup = self.interrupted_cleanup()
        with mock.patch.object(skill_install, "atomic_install", side_effect=AssertionError):
            out = self.invoke(*RESUME)
        self.assertTrue(out["ok"], out)
        self.assertFalse(out["result"]["changed"])
        self.assertFalse(backup.exists())
        self.assertEqual((self.target / "SKILL.md").read_bytes(), self.hub.documents["SKILL.md"])
        self.assertNotIn(rs.FETCH, [c[1] for c in self.hub.calls])
        self.assertEqual(self.hub.calls[-1][1], rs.CONFIRM)

    def assert_cleanup_refused(self, backup):
        def contents():
            return {p: p.read_bytes() for d in (self.target, backup) for p in d.rglob("*") if p.is_file()}

        before = contents()
        self.assertFalse(self.invoke(*RESUME)["ok"])
        self.assertEqual(contents(), before)
        self.assertNotIn(rs.CONFIRM, [c[1] for c in self.hub.calls])

    def test_interrupted_cleanup_preserves_edited_target_and_backup(self):
        backup = self.interrupted_cleanup()
        (self.target / "SKILL.md").write_text("owner edit")
        self.assert_cleanup_refused(backup)

    def test_interrupted_cleanup_preserves_target_and_edited_backup(self):
        backup = self.interrupted_cleanup()
        (backup / "empty.txt").write_text("local notes")
        self.assert_cleanup_refused(backup)

    def test_interrupted_cleanup_preserves_both_when_receipt_is_stale(self):
        backup = self.interrupted_cleanup()
        self.hub.installed = "1.2.0"
        self.assert_cleanup_refused(backup)

    def test_interrupted_cleanup_requires_the_exact_approved_digest(self):
        backup = self.interrupted_cleanup()
        self.hub.documents["SKILL.md"] += b"different package"
        self.hub.release(self.hub.installed)
        self.assert_cleanup_refused(backup)

    def test_failed_loader_readback_restores_prior_pin_and_skips_confirmation(self):
        self.assertTrue(self.invoke(*RESUME)["ok"])
        self.hub.calls.clear()
        self.hub.installed = "2.0.0"
        self.hub.documents["SKILL.md"] += b"a change"
        self.hub.release(self.hub.installed)
        read_version = skill_install.local_version

        def reject_new(directory):
            found = read_version(directory)
            return None if found == self.hub.installed else found

        with mock.patch.object(skill_install, "local_version", side_effect=reject_new):
            failed = self.invoke(*RESUME)
        self.assertIn("runtime did not find", failed["reason"])
        self.assertEqual(read_version(self.target), FIRST)
        self.assertNotIn(rs.CONFIRM, [c[1] for c in self.hub.calls])

    def test_invalid_operation_id_or_worker_session_cannot_start_install(self):
        for invalid in (".", "..", "invalid id"):
            self.assertFalse(self.invoke(*INSTALL, "--operation-id", invalid)["ok"])
        with mock.patch.dict(os.environ, {"SUTANDO_WORKER_ID": "f" * 32}):
            self.assertFalse(self.invoke(*INSTALL)["ok"])
        self.assertFalse(self.hub.calls)

    def test_rejects_stale_or_wrong_agent_receipts(self):
        self.hub.installed = "1.1.0"
        self.assertFalse(self.invoke(*RESUME)["ok"])
        self.hub.receipt["agent"] = "@other:example.test"
        self.assertFalse(self.invoke(*RESUME)["ok"])
        self.assertFalse(self.invoke("resume", "!other:example.test", "op-held")["ok"])
        self.assertFalse(self.target.exists())

    def test_manifest_and_chunk_failures_never_confirm(self):
        for extra in ("../outside.md", "/escape.txt", "a\\b.py", "manifest.json", "second/SKILL.md",
                      ".hidden", "SKILL.MD", "scripts/NOTES.py", "empty.txt/child.md"):
            with self.subTest(path=extra):
                self.hub.receipt["files"].append({"path": extra, "sha256": "a" * 64, "size": 0})
                self.hub.receipt["digest"] = fingerprint(self.hub.receipt["files"])
                self.assertFalse(self.invoke(*RESUME)["ok"])
                self.hub.release(FIRST)
        self.hub.receipt["digest"] = "sha256:" + "f" * 64
        self.assertFalse(self.invoke(*RESUME)["ok"])
        self.assertNotIn(rs.FETCH, [c[1] for c in self.hub.calls])
        self.hub.release(FIRST)
        for bad in ({"offset": 1}, {"version": "1.0.1"}, {"data_b64": ""}, {"data_b64": "!"},
                    {"next_offset": None}, {"next_offset": 0}, {"path": "wrong"}, {"size": 1},
                    {"data_b64": base64.b64encode(b"x" * TIMES).decode()}):
            self.hub.edit_chunk = bad
            self.assertFalse(self.invoke(*RESUME)["ok"])
        self.assertFalse(self.target.exists())
        self.assertNotIn(rs.CONFIRM, [c[1] for c in self.hub.calls])

    def test_existing_directory_and_engine_symlink_are_not_replaced(self):
        self.target.mkdir(parents=True)
        self.assertFalse(self.invoke(*RESUME)["ok"])
        self.target.rmdir()
        self.target.symlink_to(self.base)
        self.assertFalse(self.invoke(*RESUME)["ok"])
        self.assertTrue(self.target.is_symlink())


if __name__ == "__main__":
    unittest.main()
