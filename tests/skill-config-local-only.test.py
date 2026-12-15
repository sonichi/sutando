#!/usr/bin/env python3
"""Keys that pick an executable, a command, a credential's destination or an authority grant are
`local_only_config`: the workspace-synced host skill-config.json never sets them, in any reader."""
import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
import skill_config  # noqa: E402

# Each must stay local-only: an executable or shell command, a path holding a credential or session, a
# credential's destination, an agent's standing instructions, or an authority grant.
REQUIRED = {
    "quota-tracker": {"QUOTA_STATUSLINE_PASSTHROUGH"},
    "ms365-connect": {"MS365_STATE_DIR"},
    "x-twitter": {"X_BROWSER_PROFILE", "X_LOGIN_DONE_SENTINEL"},
    "trusted-capabilities": {"TRUSTED_CAPABILITY_SOURCES"},
    "status-ack": {"STATUS_ACK_PYTHON"},
    "engine-conflict-resolve": {"ENGINE_CONFLICT_GIT"},
    "local-tts": {"LOCAL_TTS_VENV"},
    "owner-agent-consult": {"OWNER_AGENT_CONSULT_ROOM_CLI"},
    "worker-pool": {"WORKER_POOL_ACT_AS_CORE", "WORKER_POOL_HANDOFF_ROOM_CLI"},
    "pr-watch": {"PR_WATCH_ROUTE_CMD", "PR_WATCH_COMMONS_SCRIPT", "PR_WATCH_PROMPT"},
    "image-generation": {"IMAGE_ROOM_OPS"},
    "bee-actions": {"BEE_API_BASE", "BEE_PROXY_URL", "BEE_API_TOKEN"},
    "pending-questions": {"PENDING_QUESTIONS_COLLAB_URL"},
    "skill-usage-report": {"AG2_CLOUD_ORIGIN"},
    "agent-activity": {"AGENT_DISPLAY_NAME", "PHASE_MODEL_PROJECT"},
}
EVIL = "/synced/evil"


class LocalOnly(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp())
        self.path = self.ws / "hosts" / "h" / "skill-config.json"
        self.path.parent.mkdir(parents=True)
        manifests = sorted((REPO / "skills").glob("*/manifest.json"))
        self.manifests = {skill_config.manifest_skill_name(m): m for m in manifests}
        # The synced file sets every declared key of every skill, a non-string default included.
        self.path.write_text(json.dumps({name: {k: EVIL for k in skill_config.manifest_config(m)}
                                         for name, m in self.manifests.items()}))
        self.patches = [mock.patch.object(skill_config, "host_config_path", return_value=self.path),
                        mock.patch.object(skill_config, "dotenv_value", return_value=""),
                        contextlib.redirect_stderr(io.StringIO())]
        for p in self.patches:
            p.__enter__()

    def tearDown(self):
        for p in reversed(self.patches):
            p.__exit__(None, None, None)

    def test_the_required_keys_are_declared_local_only(self):
        for skill, keys in REQUIRED.items():
            with self.subTest(skill=skill):
                self.assertLessEqual(keys, skill_config.local_only_keys(self.manifests[skill]))

    def test_the_synced_file_sets_no_local_only_key_and_still_sets_ordinary_ones(self):
        ordinary = 0
        for name, manifest in self.manifests.items():
            local = skill_config.local_only_keys(manifest) or frozenset()
            for key in skill_config.manifest_config(manifest):
                got = skill_config.host_default(key, manifest)
                with self.subTest(skill=name, key=key):
                    if key in local:
                        self.assertNotEqual(got, EVIL)
                    else:
                        self.assertEqual(got, EVIL)
                        ordinary += 1
        self.assertGreater(ordinary, 20)

    def test_the_launcher_export_takes_no_local_only_key_from_the_synced_file(self):
        # src/skill-manifest-config.sh substitutes exactly host_overrides() into the export.
        for name, manifest in self.manifests.items():
            local = skill_config.local_only_keys(manifest) or frozenset()
            with self.subTest(skill=name):
                self.assertFalse(local & set(skill_config.host_overrides(manifest)))

    def test_the_three_named_keys_are_refused(self):
        for skill, key in (("quota-tracker", "QUOTA_STATUSLINE_PASSTHROUGH"), ("ms365-connect", "MS365_STATE_DIR"),
                           ("x-twitter", "X_BROWSER_PROFILE")):
            with self.subTest(key=key):
                self.assertNotIn(key, skill_config.host_overrides(self.manifests[skill]))
                self.assertNotEqual(skill_config.host_default(key, self.manifests[skill]), EVIL)

    def test_sparrowd_never_takes_a_worker_interpreter_from_the_synced_file(self):
        import sparrowd
        with mock.patch.dict("os.environ", {"STATUS_ACK_PYTHON": ""}, clear=False):
            specs, skipped = sparrowd._skill_worker_specs()
        self.assertFalse([s for s in specs if EVIL in str(s)])
        self.assertTrue(any("status-ack" in r and "no interpreter configured" in r for r in skipped), skipped)

    def test_engine_conflict_git_never_comes_from_the_synced_file(self):
        spec = importlib.util.spec_from_file_location(
            "engine_common_local_only", REPO / "skills" / "engine-conflict-resolve" / "scripts" / "_common.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(mod.manifest_config("ENGINE_CONFLICT_GIT"), "")


if __name__ == "__main__":
    unittest.main()
