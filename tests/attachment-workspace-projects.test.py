#!/usr/bin/env python3
"""Agent-created files under <workspace>/projects/ reach the owner, and only the owner.

(a) the attachment allowlist admits a file under projects/, on both the shared
    policy and the s.space transport's copy that the gateway shim seeds from it;
(b) a non-owner (room / guest / team) result carrying the same marker is still
    withheld by the tier guard, and its notice names only the file, not the path;
(c) `..` traversal, a symlink escaping projects/, and a `projects-evil` sibling
    stay refused.
"""

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()

import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "packages" / "ag2-sparrow"))

from policy.egress import attachment
from policy.egress.attachment import is_path_sendable, owner_send_roots
from policy.egress.result import attachment_notice_name, guard_result_for_tier
from ag2_sparrow import send_allowlist as transport_allowlist


def _mk(p: Path) -> str:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('{"harmless": true}\n')
    return str(p)


class WorkspaceProjectsAttach(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="attach-ws-")).resolve()
        self.roots = owner_send_roots(self.ws)
        self.proj_file = _mk(self.ws / "projects" / "demo" / "file.json")

    # (a) owner delivery
    def test_projects_root_is_part_of_the_policy(self):
        self.assertIn(str(self.ws / "projects"), self.roots)
        self.assertIn(str(attachment._REPO / "projects"), attachment.SEND_ALLOWED_ROOTS)

    def test_projects_file_is_sendable(self):
        self.assertTrue(is_path_sendable(self.proj_file, extra_roots=self.roots))

    def test_transport_copy_admits_projects_once_seeded_from_policy(self):
        self.assertFalse(transport_allowlist.is_path_sendable(self.proj_file))
        transport_allowlist.register_extra_roots(*self.roots)
        try:
            self.assertTrue(transport_allowlist.is_path_sendable(self.proj_file))
        finally:
            for r in self.roots:
                transport_allowlist._EXTRA_ROOTS.remove(r)

    def test_owner_tier_result_keeps_the_marker(self):
        body = f"Here it is.\n[file: {self.proj_file}]"
        out, why = guard_result_for_tier(body, "owner", REPO)
        self.assertEqual(out, body)
        self.assertIsNone(why)

    # (b) room / non-owner delivery unchanged
    def test_non_owner_result_with_projects_marker_is_withheld(self):
        body = f"Here it is.\n[file: {self.proj_file}]"
        for tier in ("team", "other", "guest", "ambient", "", None):
            out, why = guard_result_for_tier(body, tier, REPO, scan_sensitive_data=False)
            self.assertIsNotNone(why, f"tier={tier!r} must withhold an attach marker")
            self.assertNotIn(self.proj_file, out)

    def test_non_owner_notice_hides_the_local_path(self):
        self.assertEqual(attachment_notice_name(self.proj_file, "team"), "file.json")
        self.assertEqual(attachment_notice_name(self.proj_file, "owner"), self.proj_file)

    # (c) escapes stay refused
    def test_dotdot_traversal_out_of_projects_is_refused(self):
        _mk(self.ws / "state" / "secret.json")
        escaped = str(self.ws / "projects" / "demo" / ".." / ".." / "state" / "secret.json")
        self.assertFalse(is_path_sendable(escaped, extra_roots=self.roots))

    def test_symlink_out_of_projects_is_refused(self):
        outside = _mk(self.ws / "state" / "auth" / "cloud-auth.json")
        link = self.ws / "projects" / "demo" / "link.json"
        os.symlink(outside, link)
        self.assertFalse(is_path_sendable(str(link), extra_roots=self.roots))

    def test_prefix_sibling_is_not_projects(self):
        evil = _mk(self.ws / "projects-evil" / "x.json")
        self.assertFalse(is_path_sendable(evil, extra_roots=self.roots))

    def test_directory_itself_is_refused(self):
        self.assertFalse(is_path_sendable(str(self.ws / "projects"), extra_roots=self.roots))


class GatewayDelegation(unittest.TestCase):
    def test_gateway_shim_seeds_roots_from_the_policy_owner(self):
        src = (REPO / "src" / "remote-gateway-bridge.py").read_text()
        self.assertIn("owner_send_roots(WS)", src)
        self.assertIsNone(re.search(r"iclr-backups|sutando-launch-assets", src),
                          "the gateway must not keep its own copy of the root list")


if __name__ == "__main__":
    unittest.main(verbosity=2)
