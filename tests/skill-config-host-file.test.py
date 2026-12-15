#!/usr/bin/env python3
"""The host skill-config.json tier of src/skill_config.py: below env and .env, above the manifest."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
import skill_config  # noqa: E402

HOST = "fixture-host"


class HostSkillConfigTier(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.ws = self.tmp / "workspace"
        skill = self.tmp / "skills" / "fixture-skill"
        skill.mkdir(parents=True)
        self.manifest = skill / "manifest.json"
        self.manifest.write_text(json.dumps(
            {"name": "fixture-skill", "config": {"FIXTURE_ROOM": "from-manifest", "FIXTURE_OTHER": "d"}}))
        skill_config._warned_bad_host_config.clear()

    def write_host(self, text):
        path = self.ws / "hosts" / HOST / "skill-config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def value(self, key, environ=None, **kw):
        return skill_config.config_value(key, self.manifest, environ=environ or {},
                                         workspace=self.ws, host=HOST, **kw)

    def test_the_file_beats_the_manifest(self):
        self.write_host(json.dumps({"fixture-skill": {"FIXTURE_ROOM": "from-host"}}))
        self.assertEqual(self.value("FIXTURE_ROOM"), "from-host")
        self.assertEqual(self.value("FIXTURE_OTHER"), "d")

    def test_env_and_cli_beat_the_file(self):
        self.write_host(json.dumps({"fixture-skill": {"FIXTURE_ROOM": "from-host"}}))
        self.assertEqual(self.value("FIXTURE_ROOM", environ={"FIXTURE_ROOM": "from-env"}), "from-env")
        self.assertEqual(self.value("FIXTURE_ROOM", cli="from-cli"), "from-cli")

    def test_empty_or_other_skill_values_fall_through(self):
        self.write_host(json.dumps({"fixture-skill": {"FIXTURE_ROOM": " "},
                                    "another-skill": {"FIXTURE_OTHER": "x"}}))
        self.assertEqual(self.value("FIXTURE_ROOM"), "from-manifest")
        self.assertEqual(self.value("FIXTURE_OTHER"), "d")

    def test_only_declared_keys_are_overridden(self):
        self.write_host(json.dumps({"fixture-skill": {"UNDECLARED": "x"}}))
        self.assertEqual(self.value("UNDECLARED"), "")

    def test_a_missing_file_is_a_no_op(self):
        self.assertEqual(skill_config.host_skill_config("fixture-skill", self.ws, HOST), {})
        self.assertEqual(self.value("FIXTURE_ROOM"), "from-manifest")

    def test_bad_json_warns_once_and_is_ignored(self):
        self.write_host("{not json")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(self.value("FIXTURE_ROOM"), "from-manifest")
            self.assertEqual(self.value("FIXTURE_ROOM"), "from-manifest")
        self.assertEqual(err.getvalue().count("invalid JSON"), 1)

    def test_a_non_object_file_is_ignored(self):
        self.write_host(json.dumps(["fixture-skill"]))
        self.assertEqual(self.value("FIXTURE_ROOM"), "from-manifest")

    def test_an_injected_environ_without_a_workspace_stays_pure(self):
        self.assertEqual(skill_config.config_value("FIXTURE_ROOM", self.manifest, environ={}),
                         "from-manifest")

    def test_the_skill_key_falls_back_to_the_directory_name(self):
        self.manifest.write_text(json.dumps({"config": {"FIXTURE_ROOM": "m"}}))
        self.assertEqual(skill_config.manifest_skill_name(self.manifest), "fixture-skill")

    def test_an_explicit_host_survives_a_normal_env_lookup_without_a_dotenv_value(self):
        self.write_host(json.dumps({"fixture-skill": {"FIXTURE_ROOM": "from-explicit-host"}}))
        other = self.ws / "hosts" / "this-machine" / "skill-config.json"
        other.parent.mkdir(parents=True)
        other.write_text(json.dumps({"fixture-skill": {"FIXTURE_ROOM": "from-this-machine"}}))
        with mock.patch.dict("os.environ", {}, clear=False), \
                mock.patch("util_paths.host_label", return_value="this-machine"), \
                mock.patch.object(skill_config, "dotenv_value", return_value=""):
            os.environ.pop("FIXTURE_ROOM", None)
            self.assertEqual(skill_config.config_value("FIXTURE_ROOM", self.manifest, workspace=self.ws,
                                                       host=HOST, repo_root=self.tmp), "from-explicit-host")

    def test_host_default_reports_the_tier_below_env(self):
        with mock.patch.object(skill_config, "host_config_path",
                               return_value=self.ws / "hosts" / HOST / "skill-config.json"), \
                mock.patch.object(skill_config, "dotenv_value", return_value=""):
            self.assertEqual(skill_config.host_default_source("FIXTURE_ROOM", self.manifest),
                             ("from-manifest", "manifest"))
            self.write_host(json.dumps({"fixture-skill": {"FIXTURE_ROOM": "from-host"}}))
            self.assertEqual(skill_config.host_default_source("FIXTURE_ROOM", self.manifest),
                             ("from-host", "skill-config.json"))
            self.assertEqual(skill_config.host_default_source("UNDECLARED", self.manifest), ("", "unset"))
            with mock.patch.dict("os.environ", {"FIXTURE_ROOM": "from-env"}):
                self.assertEqual(skill_config.host_default("FIXTURE_ROOM", self.manifest), "from-host")
                self.assertEqual(skill_config.config_value("FIXTURE_ROOM", self.manifest), "from-env")
        with mock.patch.object(skill_config, "dotenv_value", return_value="from-dotenv"):
            self.assertEqual(skill_config.host_default_source("FIXTURE_ROOM", self.manifest),
                             ("from-dotenv", ".env"))

    def test_passing_os_environ_itself_reads_the_host_tiers(self):
        self.write_host(json.dumps({"fixture-skill": {"FIXTURE_ROOM": "from-host"}}))
        with mock.patch.object(skill_config, "host_config_path",
                               return_value=self.ws / "hosts" / HOST / "skill-config.json"), \
                mock.patch.object(skill_config, "dotenv_value", return_value=""), \
                mock.patch.dict("os.environ", {}, clear=False):
            os.environ.pop("FIXTURE_ROOM", None)
            self.assertEqual(skill_config.config_value("FIXTURE_ROOM", self.manifest, environ=os.environ),
                             "from-host")
            self.assertEqual(skill_config.config_value("FIXTURE_ROOM", self.manifest, environ=dict(os.environ)),
                             "from-manifest")

    def test_the_defaults_cli_prints_every_declared_key_below_env(self):
        self.write_host(json.dumps({"fixture-skill": {"FIXTURE_ROOM": "from-host"}}))
        import subprocess
        env = {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", ""),
               "SUTANDO_HOST_LABEL": HOST, "FIXTURE_ROOM": "from-env-not-shown"}
        script = str(REPO / "src" / "skill_config.py")
        code = ("import sys, runpy, workspace_default as w; "
                f"w.resolve_workspace = lambda migrate=True: {str(self.ws)!r}; "
                f"sys.argv = [{script!r}, 'defaults', sys.argv[1], sys.argv[2]]; "
                f"runpy.run_path({script!r}, run_name='__main__')")
        out = subprocess.run([sys.executable, "-c", code, str(self.manifest), str(self.tmp)],
                             cwd=str(REPO / "src"), env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(json.loads(out.stdout), {"FIXTURE_ROOM": "from-host", "FIXTURE_OTHER": "d"}, out.stderr)

    def test_the_pool_act_as_core_opt_in_reads_the_host_file_of_its_declaring_skill(self):
        import connections
        pool = self.tmp / "skills" / "worker-pool"
        pool.mkdir(parents=True)
        (pool / "manifest.json").write_text(json.dumps({"name": "worker-pool",
                                                         "config": {connections.POOL_ACT_AS_CORE_KEY: "0"}}))
        with mock.patch.object(skill_config, "host_config_path",
                               return_value=self.ws / "hosts" / HOST / "skill-config.json"), \
                mock.patch.object(skill_config, "dotenv_value", return_value=""), \
                mock.patch.dict("os.environ", {}, clear=False):
            os.environ.pop(connections.POOL_ACT_AS_CORE_KEY, None)
            self.assertFalse(connections.pool_act_as_core_configured(manifest=pool / "manifest.json"))
            self.write_host(json.dumps({"worker-pool": {connections.POOL_ACT_AS_CORE_KEY: "1"}}))
            self.assertTrue(connections.pool_act_as_core_configured(manifest=pool / "manifest.json"))
            self.assertFalse(connections.pool_act_as_core_configured(
                environ={connections.POOL_ACT_AS_CORE_KEY: "0"}, manifest=pool / "manifest.json"))

    def test_an_unreadable_manifest_names_its_directory(self):
        self.manifest.write_text("{not json")
        self.assertEqual(skill_config.manifest_skill_name(self.manifest), "fixture-skill")

    def test_the_host_label_is_resolved_only_when_some_host_has_the_file(self):
        with mock.patch("util_paths.host_label", return_value=HOST) as label:
            self.assertIsNone(skill_config.host_config_path(self.ws))
            label.assert_not_called()
            self.write_host("{}")
            self.assertEqual(skill_config.host_config_path(self.ws),
                             self.ws / "hosts" / HOST / "skill-config.json")
            label.assert_called_once()
        with mock.patch("util_paths.host_label", side_effect=RuntimeError("no host")):
            self.assertIsNone(skill_config.host_config_path(self.ws))
            self.assertEqual(skill_config.host_skill_config("fixture-skill", self.ws), {})

    def test_the_path_is_per_host_under_the_workspace(self):
        self.assertEqual(skill_config.host_config_path(self.ws, HOST),
                         self.ws / "hosts" / HOST / "skill-config.json")


if __name__ == "__main__":
    unittest.main()
