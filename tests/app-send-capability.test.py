#!/usr/bin/env python3
"""The heartbeat lists `app_send.v1` only when the host says this install has the app-send playbook.

Pinned here: present with the playbook, absent without it, with no host hook, and with a hook
that fails; the Sutando launcher's hook answers from this checkout's skills through
agent_triggers; a skills root without the playbook gives no.

Run: python3 tests/app-send-capability.test.py
"""
from __future__ import annotations

import json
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
_SANDBOX = tempfile.TemporaryDirectory()
os.environ["AGENT_CONNECT_STATE_DIR"] = str(Path(_SANDBOX.name) / "state")
os.environ["AGENT_CONNECT_TASK_DIR"] = str(Path(_SANDBOX.name) / "tasks")
os.environ["AGENT_CONNECT_RESULT_DIR"] = str(Path(_SANDBOX.name) / "results")
os.environ.setdefault("REMOTE_TASK_URL", "https://gw.example/relay")
os.environ.setdefault("REMOTE_TASK_TOKEN", "dummy-secret")
os.environ["REMOTE_TASK_PROVIDER"] = "remote-gateway"
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "packages" / "ag2-sparrow"))
import agent_triggers as at  # noqa: E402

from ag2_sparrow import remote_gateway_bridge as rgb  # noqa: E402


class Heartbeat(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, value in (("_STATE", Path(tmp.name)), ("_heartbeat_retry_at", 0.0),
                            ("_last_heartbeat_at", 0.0), ("_last_core_health", None),
                            ("_HEALTH_COMMAND", None), ("_RUNTIME_PROFILE_READER", None),
                            ("_QUOTA_STATUS_READER", None), ("_QUOTA_STATE_READER", None),
                            ("_CORE_RECOVERY_READER", None)):
            p = mock.patch.object(rgb, name, value)
            p.start()
            self.addCleanup(p.stop)

    def beat(self, hook):
        sent = []

        def capture(method, path, body, timeout=None):
            sent.append(body)
            return {}
        snap = {"checked_at": 1.0, "agents": []}
        with mock.patch.object(rgb, "_APP_SEND_PLAYBOOK", hook), \
                mock.patch.object(rgb, "_health_snapshot", return_value=snap), \
                mock.patch.object(rgb, "_req", capture), mock.patch.object(rgb, "_log"):
            self.assertTrue(rgb._post_heartbeat(set(), force=True))
        return sent[-1]["capabilities"]

    def test_the_capability_is_listed_with_the_playbook(self):
        self.assertEqual(rgb.APP_SEND_CAPABILITY, "app_send.v1")
        self.assertIn("app_send.v1", self.beat(lambda: True))

    def test_the_capability_is_absent_without_the_playbook(self):
        self.assertNotIn("app_send.v1", self.beat(lambda: False))

    def test_the_capability_is_absent_without_a_host_hook(self):
        self.assertNotIn("app_send.v1", self.beat(None))

    def test_the_capability_is_absent_when_the_hook_fails_or_answers_loosely(self):
        def broken():
            raise RuntimeError("no")
        for hook in (broken, lambda: "yes", lambda: 1, lambda: None):
            self.assertNotIn("app_send.v1", self.beat(hook))


class Host(unittest.TestCase):
    def test_a_skills_root_without_the_playbook_resolves_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(at.resolve_playbook("commons.app_send", None, Path(d)))
        self.assertIsNotNone(at.resolve_playbook("commons.app_send", None, REPO / "skills"))

    def test_the_sutando_launcher_asks_its_own_checkout(self):
        code = ("import importlib.util, sys\n"
                f"spec = importlib.util.spec_from_file_location('rgb_launcher', {str(REPO / 'src' / 'remote-gateway-bridge.py')!r})\n"
                "m = importlib.util.module_from_spec(spec); sys.modules['rgb_launcher'] = m\n"
                "spec.loader.exec_module(m)\n"
                "print('APP_SEND', m._app_send_ready(), json.dumps(m.APP_SEND_CAPABILITY))\n")
        with tempfile.TemporaryDirectory() as d:
            out = subprocess.run([sys.executable, "-c", "import json\n" + code], capture_output=True,
                                 text=True, timeout=60, cwd=d,
                                 env=hermetic_env(SUTANDO_WORKSPACE_DIR=d))
        self.assertIn('APP_SEND True "app_send.v1"', out.stdout, out.stderr[-600:])


if __name__ == "__main__":
    unittest.main()
