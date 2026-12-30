#!/usr/bin/env python3
"""Agent-created files under <workspace>/projects/ reach the owner's verified DM, and nothing else.

Policy (src/policy/egress/attachment.py):
  - projects/ is an owner-DM-only root, absent from the general allowlist;
  - the root counts only while its realpath stays strictly inside the workspace's,
    checked apart from the legacy roots that are linked out on purpose;
  - `..` traversal, a symlink out of projects/, a `projects-evil` sibling stay refused.
Tier guard (src/policy/egress/result.py): a non-owner result with the marker is withheld.
Transport (s.space gateway): an owner task's [file:] under projects/ uploads to the
verified owner DM only; to a shared room, or with no DM reading, nothing is uploaded and
the reply says a file was left out, with neither its name nor its local path. The check that
decides is the one made at upload; the earlier read that names the file's outbox item admits nothing.
"""

from _helpers.hermetic_env import isolate_os_environ, isolated_child_env

isolate_os_environ()

import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "packages" / "ag2-sparrow"))

from policy.egress import attachment
from policy.egress.attachment import (gateway_send_roots, is_owner_dm_sendable,
                                      is_path_sendable, owner_dm_send_roots, owner_send_roots)
from util_paths import shared_personal_path
from policy.egress.result import guard_result_for_tier
from ag2_sparrow import send_allowlist as transport_allowlist

SCRIPT = REPO / "src" / "remote-gateway-bridge.py"
DM, SHARED = "!dm:server", "!shared:server"
# A room id of room version 12: no server part, `!` and 43 characters.
BARE_DM = "!" + "Qx7_" * 10 + "k-Z"
# The line a reply carries where the file's name is not shown.
LEFT_OUT = "I couldn't attach a file to this message."
# How an outbox item of a file ends when its bytes were never read.
EMPTY_HASH = hashlib.sha256(b"").hexdigest()[:16]


def _mk(p: Path) -> str:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('{"harmless": true}\n')
    return str(p)


def _tmp_ws() -> Path:
    return Path(tempfile.mkdtemp(prefix="attach-ws-")).resolve()


class Policy(unittest.TestCase):
    def setUp(self):
        self.ws = _tmp_ws()
        self.proj_file = _mk(self.ws / "projects" / "demo" / "file.json")

    def test_projects_is_owner_dm_only(self):
        self.assertEqual(owner_dm_send_roots(self.ws), (str(self.ws / "projects"),))
        self.assertNotIn(str(self.ws / "projects"), owner_send_roots(self.ws))
        self.assertNotIn(str(attachment._REPO / "projects"), attachment.SEND_ALLOWED_ROOTS)
        self.assertFalse(is_path_sendable(self.proj_file, extra_roots=owner_send_roots(self.ws)))
        self.assertTrue(is_owner_dm_sendable(self.proj_file, self.ws))

    def test_owner_tier_result_keeps_the_marker(self):
        body = f"Here it is.\n[file: {self.proj_file}]"
        self.assertEqual(guard_result_for_tier(body, "owner", REPO), (body, None))

    def test_non_owner_result_with_projects_marker_is_withheld(self):
        body = f"Here it is.\n[file: {self.proj_file}]"
        for tier in ("team", "other", "guest", "ambient", "", None):
            out, why = guard_result_for_tier(body, tier, REPO, scan_sensitive_data=False)
            self.assertIsNotNone(why, f"tier={tier!r} must withhold an attach marker")
            self.assertNotIn(self.proj_file, out)

    def test_dotdot_traversal_out_of_projects_is_refused(self):
        _mk(self.ws / "state" / "secret.json")
        escaped = str(self.ws / "projects" / "demo" / ".." / ".." / "state" / "secret.json")
        self.assertFalse(is_owner_dm_sendable(escaped, self.ws))

    def test_symlink_out_of_projects_is_refused(self):
        outside = _mk(self.ws / "state" / "auth" / "cloud-auth.json")
        link = self.ws / "projects" / "demo" / "link.json"
        os.symlink(outside, link)
        self.assertFalse(is_owner_dm_sendable(str(link), self.ws))

    def test_prefix_sibling_and_directory_are_refused(self):
        evil = _mk(self.ws / "projects-evil" / "x.json")
        self.assertFalse(is_owner_dm_sendable(evil, self.ws))
        self.assertFalse(is_owner_dm_sendable(str(self.ws / "projects"), self.ws))


class RootContainment(unittest.TestCase):
    """The projects root itself must resolve inside the workspace."""

    def setUp(self):
        self.ws = _tmp_ws()

    def _link_projects(self, target: Path) -> None:
        target.mkdir(parents=True, exist_ok=True)
        os.symlink(target, self.ws / "projects")

    def test_projects_linked_outside_the_workspace_is_dropped(self):
        outside = _tmp_ws() / "elsewhere"
        self._link_projects(outside)
        f = _mk(outside / "file.json")
        self.assertEqual(owner_dm_send_roots(self.ws), ())
        self.assertFalse(is_owner_dm_sendable(f, self.ws))
        self.assertFalse(is_owner_dm_sendable(str(self.ws / "projects" / "file.json"), self.ws))

    def test_projects_linked_to_the_workspace_itself_is_dropped(self):
        os.symlink(self.ws, self.ws / "projects")
        f = _mk(self.ws / "state" / "x.json")
        self.assertEqual(owner_dm_send_roots(self.ws), ())
        self.assertFalse(is_owner_dm_sendable(f, self.ws))

    def test_projects_linked_within_the_workspace_still_counts(self):
        self._link_projects(self.ws / "data" / "projects")
        f = _mk(self.ws / "data" / "projects" / "file.json")
        self.assertTrue(is_owner_dm_sendable(f, self.ws))

    def test_swap_after_first_check_is_rechecked(self):
        f = _mk(self.ws / "projects" / "file.json")
        self.assertTrue(is_owner_dm_sendable(f, self.ws))
        outside = _tmp_ws() / "elsewhere"
        os.rename(self.ws / "projects", self.ws / "old")
        self._link_projects(outside)
        g = _mk(outside / "file.json")
        self.assertFalse(is_owner_dm_sendable(g, self.ws))

    def test_intentionally_linked_legacy_root_is_unaffected(self):
        roots = owner_send_roots(self.ws)
        self.assertTrue(any(r.endswith(os.path.join("notes", "generated")) for r in roots))


def _load_gateway(ws: Path):
    os.environ["SUTANDO_TEST_WORKSPACE"] = str(ws)
    os.environ.setdefault("REMOTE_TASK_TOKEN", "test-token-0123456789abcdef")
    os.environ.setdefault("REMOTE_TASK_URL", "https://gw.invalid/relay")
    spec = importlib.util.spec_from_file_location("rgb_projects_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    with patch("workspace_default.resolve_workspace", return_value=ws):
        spec.loader.exec_module(mod)
    mod.WS = ws
    mod.TASKS_DIR = ws / "tasks"
    mod.RESULTS_DIR = ws / "results"
    mod.ARCHIVE_RESULTS_DIR = ws / "results" / "archive"
    mod.INFLIGHT_FILE = ws / "state" / "remote-task-inflight.json"
    mod.TASK_ROOMS_FILE = ws / "state" / "remote-task-rooms.json"
    for d in (mod.TASKS_DIR, mod.RESULTS_DIR, ws / "state"):
        d.mkdir(parents=True, exist_ok=True)
    return mod


class GatewayTransport(unittest.TestCase):
    def setUp(self):
        self.ws = _tmp_ws()
        self.mod = _load_gateway(self.ws)
        self.calls = []
        self.logged = []
        self.owner_dm = DM
        self.owner = "@owner:server"
        self.agent = "@publisher.agent:server"
        self.members = [{"user_id": self.owner}, {"user_id": self.agent}]

        def fake_req(method, path, payload=None, timeout=35):
            self.calls.append((method, path, payload))
            if path == "/v1/room" and payload.get("op") == "members":
                if isinstance(self.members, Exception):
                    raise self.members
                return {"members": self.members}
            return {}

        for p in (patch.object(self.mod, "_req", side_effect=fake_req),
                  patch.object(self.mod, "_registry_row", side_effect=lambda *_, **__: {
                      "owner": self.owner, "owner_dm_room": self._owner_dm_reading()}),
                  patch.object(self.mod, "_reenroll_identity", return_value=self.agent),
                  patch.object(self.mod, "_log", side_effect=lambda line, *a, **k: self.logged.append(str(line))),
                  patch.object(self.mod, "resolve_destination",
                               side_effect=lambda audience, **_: self._owner_dm_reading())):
            p.start()
            self.addCleanup(p.stop)
        self.proj_file = _mk(self.ws / "projects" / "demo" / "file.json")

    def _owner_dm_reading(self) -> str:
        if isinstance(self.owner_dm, Exception):
            raise self.owner_dm
        return self.owner_dm

    def _deliver(self, tid: str, room: str, path: str):
        (self.mod.TASKS_DIR / f"{tid}.txt").write_text(f"id: {tid}\naccess_tier: owner\ntask: fixture\n")
        self.mod._record_task_room(tid, room)
        (self.mod.RESULTS_DIR / f"{tid}.txt").write_text(f"here it is\n[file: {path}]")
        self.mod._post_ready_results({tid})
        media = [c for c in self.calls if "/media" in c[1]]
        bodies = [c[2]["body"] for c in self.calls if c[1] == "/v1/results"]
        return media, bodies

    def _skipped_for(self, reason: str) -> bool:
        return any("attachment skipped" in line and f"({reason})" in line for line in self.logged)

    def test_owner_dm_receives_the_projects_file(self):
        media, bodies = self._deliver("tdm", DM, self.proj_file)
        self.assertEqual(len(media), 1)
        self.assertIn("/v1/rooms/%21dm%3Aserver/media", media[0][1])
        self.assertEqual(media[0][2]["filename"], "file.json")
        self.assertNotIn(LEFT_OUT, bodies[0])
        self.assertNotIn("couldn't", bodies[0])

    def test_owner_result_passes_the_write_hook_then_uploads_to_the_owner_dm(self):
        from task_envelope import stamp_text

        tid = "task-guard-to-dm"
        task = (f"id: {tid}\nsource: ag2space\nchannel_id: {DM}\nchannel_kind: dm\n"
                "room_member_count: 2\naccess_tier: owner\ntask: Share the harmless fixture.\n")
        (self.mod.TASKS_DIR / f"{tid}.txt").write_text(stamp_text(task, self.ws))
        self.mod._record_task_room(tid, DM)
        target = self.mod.RESULTS_DIR / f"{tid}.txt"
        body = f"here it is\n[file: {self.proj_file}]"
        payload = {"tool_name": "Write", "tool_input": {"file_path": str(target), "content": body}}
        hook = REPO / "hooks" / "result-file-marker-guard.py"
        res = subprocess.run([sys.executable, str(hook), "--repo", str(REPO)],
                             input=json.dumps(payload), check=True, capture_output=True, text=True,
                             env=isolated_child_env(SUTANDO_TEST_MODE="1", SUTANDO_WORKSPACE=str(self.ws)))
        self.assertEqual((res.stdout, res.stderr), ("", ""), "the hook must allow, not silently fail")
        target.write_text(body)
        self.mod._post_ready_results({tid})
        media = [c for c in self.calls if "/media" in c[1]]
        self.assertEqual(len(media), 1)
        self.assertIn("/v1/rooms/%21dm%3Aserver/media", media[0][1])
        self.assertEqual(media[0][2]["filename"], "file.json")

    def test_owner_task_in_a_shared_room_uploads_nothing_and_leaks_no_path(self):
        media, bodies = self._deliver("tshared", SHARED, self.proj_file)
        self.assertEqual(media, [], "a projects/ file must never reach a shared room")
        self.assertEqual(len(bodies), 1)
        self.assertIn(LEFT_OUT, bodies[0])
        self.assertTrue(self._skipped_for(self.mod.OWNER_DM_ONLY), self.logged)
        self.assertNotIn("file.json", bodies[0])
        self.assertNotIn(str(self.ws), bodies[0])
        self.assertNotIn("projects", bodies[0])

    def test_no_verified_owner_dm_reading_uploads_nothing(self):
        self.owner_dm = ""
        media, bodies = self._deliver("tnodm", DM, self.proj_file)
        self.assertEqual(media, [])
        self.assertIn(LEFT_OUT, bodies[0])
        self.assertTrue(self._skipped_for(self.mod.OWNER_DM_ONLY), self.logged)

    def test_cached_owner_dm_is_not_enough_when_live_membership_changed(self):
        with patch.object(self.mod, "resolve_destination", return_value=DM):
            self.members.append({"user_id": "@other:server"})
            media, _ = self._deliver("tstale", DM, self.proj_file)
        self.assertEqual(media, [])

    def test_live_membership_must_include_both_the_agent_and_the_owner(self):
        self.members = [{"user_id": self.agent}]
        media, _ = self._deliver("tpartial", DM, self.proj_file)
        self.assertEqual(media, [])

    def test_unreadable_live_membership_is_not_a_private_room(self):
        self.members = None
        media, _ = self._deliver("tunknown", DM, self.proj_file)
        self.assertEqual(media, [])

    def _file_items(self, tid: str) -> list:
        return self.mod.items_of(self.mod._delivery_core("file").backend.root, self.mod._file_prefix(tid))

    def _assert_named_but_not_delivered(self, tid: str, media, bodies) -> None:
        self.assertEqual(media, [], "the upload's own check decides, whatever naming saw")
        self.assertEqual(bodies[0].count(LEFT_OUT), 1)
        self.assertTrue(self._skipped_for(self.mod.OWNER_DM_ONLY), self.logged)
        items = self._file_items(tid)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["status"], "PARKED")
        self.assertFalse(items[0]["item_id"].endswith(EMPTY_HASH), "naming read the file's bytes")

    def test_upload_time_denial_after_naming_succeeded_uploads_nothing(self):
        with patch.object(self.mod, "_is_owner_dm_room", side_effect=[True, False]) as asked:
            media, bodies = self._deliver("tflip", DM, self.proj_file)
        self.assertEqual(asked.call_count, 2, "one check when the item is named, one at upload, no more")
        self._assert_named_but_not_delivered("tflip", media, bodies)

    def test_owner_dm_reading_lost_before_upload_uploads_nothing(self):
        name_item = self.mod._file_item

        def name_then_lose_the_reading(*a, **k):
            item_id = name_item(*a, **k)
            self.owner_dm = ""
            return item_id

        with patch.object(self.mod, "_file_item", side_effect=name_then_lose_the_reading):
            media, bodies = self._deliver("tlost", DM, self.proj_file)
        self._assert_named_but_not_delivered("tlost", media, bodies)

    def test_owner_dm_check_that_raises_is_a_refusal_not_a_maybe(self):
        self.owner_dm = RuntimeError("owner DM lookup broke")
        media, bodies = self._deliver("tbroke", DM, self.proj_file)
        self.assertEqual(media, [])
        self.assertEqual(bodies[0].count(LEFT_OUT), 1)
        self.assertNotIn("couldn't confirm", bodies[0])
        self.assertTrue(self._skipped_for(self.mod.OWNER_DM_ONLY), self.logged)
        self.assertEqual([i["status"] for i in self._file_items("tbroke")], ["PARKED"])

    def test_owner_dm_note_says_the_private_chat_was_not_confirmed(self):
        note = self.mod._attachment_note
        self.assertEqual(note(self.proj_file, self.mod.OWNER_DM_ONLY, True),
                         "I couldn't attach file.json: I couldn't confirm this chat is private to you.")
        self.assertEqual(note(self.proj_file, self.mod.OWNER_DM_ONLY, False), LEFT_OUT)

    def _deliver_changed_after_naming(self, tid: str, change):
        name_item = self.mod._file_item

        def name_then_change(*a, **k):
            item_id = name_item(*a, **k)
            change()
            return item_id

        with patch.object(self.mod, "_file_item", side_effect=name_then_change):
            return self._deliver(tid, DM, self.proj_file)

    def test_third_member_joined_before_upload_uploads_nothing(self):
        media, bodies = self._deliver_changed_after_naming(
            "tjoined", lambda: self.members.append({"user_id": "@other:server"}))
        self._assert_named_but_not_delivered("tjoined", media, bodies)

    def test_membership_unknown_at_upload_uploads_nothing(self):
        media, bodies = self._deliver_changed_after_naming(
            "tunread", lambda: setattr(self, "members", OSError("members read failed")))
        self._assert_named_but_not_delivered("tunread", media, bodies)

    def test_owner_dm_whose_id_names_no_server_receives_the_projects_file(self):
        self.owner_dm = BARE_DM
        media, bodies = self._deliver("tbare", BARE_DM, self.proj_file)
        self.assertEqual(len(media), 1)
        self.assertIn(f"/v1/rooms/{BARE_DM.replace('!', '%21')}/media", media[0][1])
        self.assertNotIn(LEFT_OUT, bodies[0])

    def test_serverless_owner_dm_with_a_third_member_uploads_nothing(self):
        self.owner_dm = BARE_DM
        self.members.append({"user_id": "@other:server"})
        media, _ = self._deliver("tbare3", BARE_DM, self.proj_file)
        self.assertEqual(media, [])

    def test_malformed_or_foreign_owner_dm_ids_are_still_refused(self):
        for n, bad in enumerate((BARE_DM[:-1], BARE_DM + "A", "!dm", "dm:server", "!dm:elsewhere", "!d m:server")):
            self.owner_dm = bad
            self.assertFalse(self.mod._is_owner_dm_room(bad), bad)
            media, _ = self._deliver(f"tbad{n}", bad, self.proj_file)
            self.assertEqual(media, [], bad)

    def test_proactive_upload_to_a_shared_room_is_refused(self):
        self.assertEqual(self.mod._upload_attachment(SHARED, self.proj_file),
                         (False, self.mod.OWNER_DM_ONLY))
        self.assertEqual([c for c in self.calls if "/media" in c[1]], [])

    def test_proactive_upload_with_no_room_is_refused(self):
        self.assertFalse(self.mod._is_owner_dm_room(""))
        self.assertEqual(self.mod._upload_attachment("", self.proj_file), (False, self.mod.OWNER_DM_ONLY))
        self.assertEqual([c for c in self.calls if "/media" in c[1]], [])

    def test_unreadable_owner_registry_is_not_the_owner_dm(self):
        with patch.object(self.mod, "_registry_row", side_effect=RuntimeError("registry down")):
            self.assertFalse(self.mod._is_owner_dm_room(DM))
            media, bodies = self._deliver("tregistry", DM, self.proj_file)
        self.assertEqual(media, [])
        self.assertIn(LEFT_OUT, bodies[0])
        self.assertTrue(self._skipped_for(self.mod.OWNER_DM_ONLY), self.logged)

    def test_projects_root_linked_out_is_refused_even_in_the_owner_dm(self):
        outside = _tmp_ws() / "elsewhere"
        outside.mkdir()
        os.rename(self.ws / "projects", self.ws / "old-projects")
        os.symlink(outside, self.ws / "projects")
        f = _mk(outside / "leak.json")
        media, bodies = self._deliver("tlink", DM, str(self.ws / "projects" / "leak.json"))
        self.assertEqual(media, [])
        self.assertIn(LEFT_OUT, bodies[0])
        self.assertTrue(self._skipped_for("path not allowlisted"), self.logged)
        self.assertTrue(os.path.isfile(f))

    def test_existing_roots_in_a_shared_room_are_unchanged(self):
        fd, fpath = tempfile.mkstemp(prefix="sutando-attach-test-", suffix=".txt", dir="/tmp")
        os.write(fd, b"x")
        os.close(fd)
        self.addCleanup(os.unlink, fpath)
        media, _ = self._deliver("tprefix", SHARED, fpath)
        self.assertEqual(len(media), 1)


class GatewayGeneralRoots(unittest.TestCase):
    """The gateway's general allowlist is main's set; projects/ is its only new allowance."""

    def setUp(self):
        self.ws = _tmp_ws()
        self.generated = _tmp_ws() / "generated"
        p = patch.object(attachment, "legacy_dotted_workspace_path",
                         side_effect=lambda *parts: self.generated)
        p.start()
        self.addCleanup(p.stop)
        self.mod = _load_gateway(self.ws)

    def test_gateway_roots_equal_mains_set(self):
        mains = (
            str(self.ws / "notes"),
            str(shared_personal_path("notes", self.ws)),
            str(self.ws / "docs"),
            str(Path.home() / "Desktop" / "iclr-backups"),
            str(Path.home() / "Documents" / "sutando-launch-assets"),
        )
        self.assertEqual(gateway_send_roots(self.ws), mains)
        for root in mains:
            self.assertIn(root, transport_allowlist._EXTRA_ROOTS)
        self.assertNotIn(str(self.generated), transport_allowlist._EXTRA_ROOTS)
        self.assertNotIn(str(self.ws / "projects"), transport_allowlist._EXTRA_ROOTS)

    def test_rendered_episode_root_is_still_refused_on_the_gateway(self):
        f = _mk(self.generated / "episode.mp4")
        self.assertTrue(is_path_sendable(f, extra_roots=owner_send_roots(self.ws)),
                        "control: the shared policy admits the rendered-episode root")
        with patch.object(self.mod, "_req", return_value={}) as req, \
                patch.object(self.mod, "resolve_destination", return_value=DM):
            self.assertEqual(self.mod._upload_attachment(DM, f), (False, "path not allowlisted"))
        self.assertEqual(req.call_count, 0)


class Delegation(unittest.TestCase):
    def test_gateway_shim_takes_its_policy_from_the_owner(self):
        src = SCRIPT.read_text()
        self.assertIn("gateway_send_roots(WS)", src)
        self.assertIn("_attachment_policy.is_owner_dm_sendable(p, _ws)", src)
        self.assertIsNone(re.search(r"iclr-backups|sutando-launch-assets|\"projects\"", src),
                          "the gateway must not keep its own copy of the root list")

    def test_transport_admits_a_generally_sendable_file_without_the_predicate(self):
        fd, fpath = tempfile.mkstemp(prefix="sutando-attach-test-", dir="/tmp")
        os.close(fd)
        self.addCleanup(os.unlink, fpath)
        self.assertTrue(transport_allowlist.is_owner_dm_sendable(fpath))

    def test_transport_with_a_failing_predicate_admits_nothing(self):
        saved = transport_allowlist._OWNER_DM_ADMIT

        def boom(_path):
            raise RuntimeError("predicate failed")

        transport_allowlist.set_owner_dm_admit(boom)
        try:
            f = _mk(_tmp_ws() / "projects" / "x.json")
            self.assertFalse(transport_allowlist.is_owner_dm_sendable(f))
        finally:
            transport_allowlist.set_owner_dm_admit(saved)

    def test_policy_unresolvable_path_is_refused(self):
        ws = _tmp_ws()
        f = _mk(ws / "projects" / "x.json")
        with patch.object(attachment.os.path, "realpath", side_effect=OSError("loop")):
            self.assertFalse(is_owner_dm_sendable(f, ws))

    def test_transport_without_a_predicate_admits_nothing_extra(self):
        saved = transport_allowlist._OWNER_DM_ADMIT
        transport_allowlist.set_owner_dm_admit(None)
        try:
            f = _mk(_tmp_ws() / "projects" / "x.json")
            self.assertFalse(transport_allowlist.is_owner_dm_sendable(f))
        finally:
            transport_allowlist.set_owner_dm_admit(saved)


if __name__ == "__main__":
    unittest.main(verbosity=2)
