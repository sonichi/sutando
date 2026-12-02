"""Named Hatch installs (`ag2-sparrow-hatch --instance NAME`): two listeners on one host.

The primary install keeps its unsuffixed names; a named one gets its own hook, script, config,
unit, dirs, keepawake task and log, and every command acts on one install only. Run:
    python3 packages/ag2-sparrow/tests/test_hatch_instances.py
"""
import io
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import hermetic_env, isolate_os_environ  # noqa: E402

# Before anything below reads the environment: no outer credential selector survives.
isolate_os_environ()

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_hatch_adapter as ha  # noqa: E402

from ag2_sparrow import outbox, service_manager as sm  # noqa: E402
from ag2_sparrow.adapters.hatch import cli as hatch_cli, keepalive, self_upgrade  # noqa: E402

AGENT, DEV_AGENT = ha.AGENT, "@dev-agent:dev.ag2.space"
DEV_TID = "task-dev~task-1784700000001"


def snapshot(root: Path) -> dict:
    """Every file under `root` with its bytes, so an install's side effects can be compared."""
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


class Instances(ha.Base):
    def setUp(self):
        super().setUp()
        self.addCleanup(hatch_cli.set_instance, "")
        self.state = self.home / "state"

    def env(self, **extra):
        env = ha.py_env(self.home)
        env.update(PATH=f"{self.bin}:{os.environ['PATH']}", AGENT_CONNECT_TASK_DIR=str(self.tasks),
                   AGENT_CONNECT_RESULT_DIR=str(self.results), AGENT_CONNECT_STATE_DIR=str(self.state),
                   **extra)
        return env

    def cli(self, *args, **env):
        return ha.run_main(hatch_cli.main, args, self.env(**env))

    def install(self, *args, **env):
        r = self.cli(*args, **env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def dev_root(self):
        return self.home / ".ag2-sparrow" / "instances" / "dev"

    def register(self, hook_id):
        """What hooks.add writes from the staged definition of `hook_id`'s install."""
        staged = json.loads((self.home / ".config" / hook_id / "hook-definition.json").read_text())
        target = self.home / "hooks" / "definitions" / f"{hook_id}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(dict(staged, enabled=True), indent=2))
        return target

    def test_the_primary_keeps_every_name_it_had(self):
        hatch_cli.set_instance("")
        home = Path(os.path.expanduser("~"))
        self.assertEqual(hatch_cli.hook_id(), "ag2-sparrow-hatch")
        self.assertEqual(hatch_cli.script_name(), "ag2-sparrow-hatch.sh")
        self.assertEqual(hatch_cli.service_name(), "ag2-sparrow.service")
        self.assertEqual(hatch_cli.service_name(), hatch_cli.SERVICE_NAME)
        self.assertEqual(hatch_cli.service_path(),
                         home / ".config" / "systemd" / "user" / "ag2-sparrow.service")
        with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=True):
            self.assertEqual(hatch_cli.config_path(), home / ".config" / "ag2-sparrow-hatch" / "config")
            self.assertEqual(hatch_cli.device_env_path(), home / ".config" / "ag2-sparrow" / "relay.env")
        self.assertEqual(hatch_cli.definition_path(),
                         home / "hooks" / "definitions" / "ag2-sparrow-hatch.json")
        self.assertEqual(hatch_cli.hook_script(), ha.SCRIPT.read_text(), "the shipped script, unrendered")
        self.assertEqual(keepalive.task_name(), "sparrow-keepawake")
        self.assertEqual(keepalive.task_file(), "sparrow-keepawake__interval@15m.md")
        self.assertEqual(keepalive.log_name(), "keepalive-probe.log")
        self.assertEqual(hatch_cli.command_line("/x/ag2-sparrow-hatch"), "/x/ag2-sparrow-hatch")
        self.assertEqual(keepalive.health_command("/x/ag2-sparrow-hatch"),
                         "/x/ag2-sparrow-hatch keepalive health")

    def test_a_primary_install_writes_exactly_the_files_it_always_did(self):
        r = self.install("install", "--mxid", AGENT, "--no-service")
        files = set(snapshot(self.home))
        for want in ("hooks/scripts/ag2-sparrow-hatch.sh", ".config/ag2-sparrow-hatch/config",
                     ".config/ag2-sparrow-hatch/hook-definition.json",
                     ".config/ag2-sparrow-hatch/installed-script.sha256",
                     "workspace/cron.d/minutely/sparrow-keepawake__interval@15m.md"):
            self.assertIn(want, files)
        self.assertFalse([f for f in files if "dev" in f or "instances" in f], files)
        definition = json.loads((self.home / ".config/ag2-sparrow-hatch/hook-definition.json").read_text())
        self.assertEqual(definition["id"], "ag2-sparrow-hatch")
        self.assertEqual(definition["script_path"], "~/hooks/scripts/ag2-sparrow-hatch.sh")
        self.assertNotIn("--instance", definition["prompt"] + r.stdout)
        cfg = hatch_cli.read_config(self.home / ".config/ag2-sparrow-hatch/config")
        self.assertEqual((cfg["TASK_DIR"], cfg["GATEWAY_INSTANCE"]), (str(self.tasks.resolve()), ""))
        self.assertEqual((self.home / "hooks/scripts/ag2-sparrow-hatch.sh").read_text(), ha.SCRIPT.read_text())

    def test_two_instances_get_disjoint_names_and_files(self):
        self.install("install", "--mxid", AGENT, "--no-service")
        primary = snapshot(self.home)
        r = self.install("install", "--instance", "dev", "--mxid", DEV_AGENT, "--no-service")
        after = snapshot(self.home)
        self.assertEqual({k: v for k, v in after.items() if k in primary}, primary,
                         "installing dev changed none of the primary's files")
        added = set(after) - set(primary)
        self.assertEqual(added, {
            "hooks/scripts/ag2-sparrow-hatch.dev.sh", ".config/ag2-sparrow-hatch.dev/config",
            ".config/ag2-sparrow-hatch.dev/hook-definition.json",
            ".config/ag2-sparrow-hatch.dev/installed-script.sha256",
            "workspace/cron.d/minutely/sparrow-keepawake.dev__interval@15m.md",
            ".ag2-sparrow/instances/dev/state/upgrade.lock"})
        cfg = hatch_cli.read_config(self.home / ".config/ag2-sparrow-hatch.dev/config")
        self.assertEqual(cfg["GATEWAY_INSTANCE"], "dev")
        self.assertEqual(cfg["AGENT_MXID"], DEV_AGENT)
        for key, sub in (("TASK_DIR", "task_dir"), ("RESULT_DIR", "result_dir"), ("STATE_DIR", "state")):
            self.assertEqual(cfg[key], str((self.dev_root() / sub).resolve()), "not the AGENT_CONNECT_* dirs")
        definition = json.loads((self.home / ".config/ag2-sparrow-hatch.dev/hook-definition.json").read_text())
        self.assertEqual(definition["id"], "ag2-sparrow-hatch.dev")
        self.assertEqual(definition["script_path"], "~/hooks/scripts/ag2-sparrow-hatch.dev.sh")
        self.assertIn(f"`{self.reply_stub} --instance dev reply <result_file>`", definition["prompt"])
        self.assertIn(f"`{self.reply_stub} --instance dev wake-context`", definition["prompt"])
        script = (self.home / "hooks/scripts/ag2-sparrow-hatch.dev.sh").read_text()
        self.assertIn('CONFIG_FILE="$HOME/.config/ag2-sparrow-hatch.dev/config"', script)
        self.assertIn('HOOK_ID="${HATCH_HOOK_ID:-ag2-sparrow-hatch.dev}"', script)
        self.assertIn('REPLY="${REPLY_COMMAND:-ag2-sparrow-hatch} --instance dev"', script)
        task = (self.home / "workspace/cron.d/minutely/sparrow-keepawake.dev__interval@15m.md").read_text()
        self.assertIn(f"{self.reply_stub} --instance dev keepalive keepawake", task)
        self.assertIn(f"REQUIRED keepalive: sparrow-keepawake.dev every 15 minutes: timeout 120 "
                      f"{self.reply_stub} --instance dev keepalive keepawake", r.stdout)
        hatch_cli.set_instance("dev")
        self.assertEqual(hatch_cli.service_name(), "ag2-sparrow.dev.service")
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=True):
            self.assertEqual(keepalive.log_path(cfg), self.home / "keepalive-probe.dev.log")
            self.assertEqual(hatch_cli.device_env_path(),
                             self.home / ".config" / "ag2-sparrow" / "relay.dev.env")

    def test_the_instance_can_follow_the_subcommand_and_only_install_reads_the_environment(self):
        self.install("install", "--mxid", DEV_AGENT, "--no-service", "--instance", "dev")
        self.assertTrue((self.home / ".config/ag2-sparrow-hatch.dev/config").is_file())
        self.assertFalse((self.home / ".config/ag2-sparrow-hatch/config").exists())
        # Any other command ignores GATEWAY_INSTANCE: it acts on the primary, not installed here.
        with mock.patch.object(hatch_cli, "verify", return_value=0) as verify:
            self.assertEqual(self.cli("verify", GATEWAY_INSTANCE="dev").returncode, 0)
            self.assertEqual(verify.call_count, 1)
        self.assertEqual(hatch_cli.instance(), "")
        self.assertEqual(self.cli("--instance", "dev", "keepalive", "status").returncode, 0)
        self.assertEqual(hatch_cli.instance(), "dev")
        self.install("install", "--mxid", AGENT, "--no-service", "--instance", "qa",
                     GATEWAY_INSTANCE="dev")
        self.assertTrue((self.home / ".config/ag2-sparrow-hatch.qa/config").is_file(), "the flag wins")
        r = self.cli("--instance", "dev", "install", "--mxid", DEV_AGENT, "--gateway-instance", "prod")
        self.assertEqual(r.returncode, 2)
        self.assertIn("differ", r.stderr)

    def test_install_reads_gateway_instance_from_its_environment(self):
        self.install("install", "--mxid", DEV_AGENT, "--no-service", GATEWAY_INSTANCE="dev")
        self.assertEqual(hatch_cli.read_config(self.home / ".config/ag2-sparrow-hatch.dev/config")
                         ["GATEWAY_INSTANCE"], "dev")
        self.assertFalse((self.home / ".config/ag2-sparrow-hatch/config").exists())

    def test_a_name_unsafe_in_a_unit_path_or_shell_word_is_refused(self):
        for bad in ("-x", "--", "_x", "Dev", "a b", "a.b", "a/b", "../x", "x;y", "$x", "a" * 33, "é"):
            with self.subTest(name=bad):
                before = snapshot(self.home)
                for args in (["--instance", bad, "install", "--mxid", DEV_AGENT, "--no-service"],
                             [f"--instance={bad}", "verify"], ["reply", f"--instance={bad}", "x.txt"]):
                    r = self.cli(*args)
                    self.assertEqual(r.returncode, 2, (args, r.stdout, r.stderr))
                self.assertEqual(snapshot(self.home), before, "nothing written")
                self.assertTrue(hatch_cli.instance_problem(bad))
        r = self.cli("install", "--mxid", DEV_AGENT, "--no-service", GATEWAY_INSTANCE="-x")
        self.assertEqual(r.returncode, 2)
        for good in ("dev", "a", "0", "a_b-c", "a" * 32):
            with self.subTest(name=good):
                self.assertEqual(hatch_cli.instance_problem(good), "")
                hatch_cli.set_instance(good)
                self.assertRegex(hatch_cli.service_name(), sm.UNIT_RE)
                self.assertEqual(hatch_cli.command_line("/x/c", "reply"), f"/x/c --instance {good} reply")
        self.assertEqual(self_upgrade.main(["9.9.9", "{}", "--instance=-x"]), 2)

    def test_a_named_install_refuses_a_config_override_that_is_not_its_own(self):
        self.install("install", "--mxid", AGENT, "--no-service")
        primary = self.home / ".config/ag2-sparrow-hatch/config"
        before = snapshot(self.home)
        for args in (["--instance", "dev", "install", "--mxid", DEV_AGENT, "--no-service"],
                     ["--instance", "dev", "verify"], ["--instance", "dev", "keepalive", "status"]):
            with self.subTest(args=args):
                r = self.cli(*args, SPARROW_HATCH_CONFIG=str(primary))
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn("is not instance dev's config", r.stderr)
                self.assertEqual(snapshot(self.home), before, "the primary's config was not rewritten")
        own = self.home / ".config/ag2-sparrow-hatch.dev/config"
        self.install("--instance", "dev", "install", "--mxid", DEV_AGENT, "--no-service",
                     SPARROW_HATCH_CONFIG=str(own))
        self.assertEqual(hatch_cli.read_config(own)["AGENT_MXID"], DEV_AGENT)
        self.assertEqual(hatch_cli.read_config(primary)["AGENT_MXID"], AGENT)
        script = (self.home / "hooks/scripts/ag2-sparrow-hatch.dev.sh").read_text()
        self.assertIn('CONFIG_FILE="$HOME/.config/ag2-sparrow-hatch.dev/config"\n', script)
        self.assertNotIn("SPARROW_HATCH_CONFIG", script, "the named hook never reads another config")

    def test_a_shipped_script_without_an_anchor_once_fails_to_render(self):
        shipped = ha.SCRIPT.read_text()
        hatch_cli.set_instance("dev")
        for anchor in (hatch_cli._SCRIPT_CONFIG, hatch_cli._SCRIPT_REPLY, hatch_cli._SCRIPT_HOOK_ID):
            for text in (shipped.replace(anchor, ""), shipped.replace(anchor, anchor + "\n" + anchor)):
                with self.subTest(anchor=anchor, count=text.count(anchor)), \
                        mock.patch.object(hatch_cli, "_shipped", return_value=text):
                    with self.assertRaises(RuntimeError):
                        hatch_cli.hook_script()

    def test_two_installs_on_one_python_share_one_upgrade_lock(self):
        dev_state, qa_state = self.home / "dev-state", self.home / "qa-state"
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=True):
            hatch_cli.set_instance("dev")
            dev_lock = self_upgrade.env_lock_path()
            hatch_cli.set_instance("qa")
            self.assertEqual(self_upgrade.env_lock_path(), dev_lock, "keyed by the Python environment")
            self.assertEqual(dev_lock.parent, self.home / ".ag2-sparrow" / "upgrade-locks")
            with self_upgrade.upgrade_lock(dev_state) as dev:
                self.assertTrue(dev)
                # Another process holding the environment's lock: here, a second open of it.
                with self_upgrade.upgrade_lock(qa_state) as qa:
                    self.assertFalse(qa, "qa may not upgrade the shared environment while dev does")
                cfg = {"STATE_DIR": str(qa_state), "AGENT_MXID": DEV_AGENT}
                with mock.patch.object(self_upgrade, "_upgrade_locked") as inner:
                    self.assertEqual(self_upgrade.run_upgrade(cfg, "9.9.9", {}), "already-running")
                inner.assert_not_called()
                self.assertFalse((qa_state / self_upgrade.STATE_NAME).exists(), "qa's journal untouched")
            with self_upgrade.upgrade_lock(qa_state) as qa:
                self.assertTrue(qa)
            self.assertEqual(sorted(p.name for p in dev_state.iterdir()), [self_upgrade.LOCK_NAME])

    def test_installing_b_refuses_a_dir_a_uses(self):
        self.install("install", "--mxid", AGENT, "--no-service")
        before = snapshot(self.home)
        r = self.cli("--instance", "dev", "install", "--mxid", DEV_AGENT, "--no-service",
                     "--state-dir", str(self.state))
        self.assertEqual(r.returncode, 2)
        self.assertIn(f"STATE_DIR {self.state} is already the one", r.stderr)
        self.assertEqual(snapshot(self.home), before, "nothing written")

    def test_a_primary_named_by_gateway_instance_before_stays_the_primary(self):
        self.install("install", "--mxid", AGENT, "--no-service", "--gateway-instance", "blue")
        before = snapshot(self.home)
        r = self.install("--instance", "blue", "install", "--mxid", AGENT, "--no-service")
        self.assertIn("is kept under the unsuffixed names", r.stdout)
        self.assertFalse((self.home / ".config/ag2-sparrow-hatch.blue").exists())
        self.assertEqual(set(snapshot(self.home)), set(before))
        cfg = hatch_cli.read_config(self.home / ".config/ag2-sparrow-hatch/config")
        self.assertEqual(cfg["GATEWAY_INSTANCE"], "blue")

    def test_installing_b_leaves_a_units_and_service_alone(self):
        fake = ha.FakeSystemd()
        sparrow_bin = self.bin / hatch_cli.SPARROW_COMMAND
        ha.executable(sparrow_bin, "#!/bin/sh\nexit 0\n")
        relay = self.home / ".config" / "ag2-sparrow"
        relay.mkdir(parents=True)
        for name in ("relay.env", "relay.dev.env"):
            (relay / name).write_text("REMOTE_TASK_TOKEN=https://relay.example|tok\n")
            (relay / name).chmod(0o600)
        units = self.home / ".config" / "systemd" / "user"
        real_which = hatch_cli.shutil.which
        which = mock.patch.object(hatch_cli.shutil, "which", side_effect=lambda name, *a, **k:
                                  "/usr/bin/systemctl" if name == "systemctl" else real_which(name, *a, **k))
        with which, mock.patch.object(sm, "_run", side_effect=ha.systemd_seam(fake)):
            self.install("install", "--mxid", AGENT, USER="hatch")
            primary_unit = (units / "ag2-sparrow.service").read_text()
            fake.calls.clear()
            self.install("install", "--instance", "dev", "--mxid", DEV_AGENT, USER="hatch")
        dev_unit = (units / "ag2-sparrow.dev.service").read_text()
        self.assertEqual((units / "ag2-sparrow.service").read_text(), primary_unit)
        systemctl = [c for c in fake.calls if c[:1] == ["--user"]]
        self.assertTrue(systemctl, fake.calls)
        for call in systemctl:
            self.assertNotIn("ag2-sparrow.service", call, f"dev's install reached the primary's unit: {call}")
        self.assertIn(["--user", "enable", "--now", "ag2-sparrow.dev.service"], systemctl)
        self.assertIn("Description=ag2-sparrow dev (s.space listener)", dev_unit)
        self.assertIn(f"Environment=AGENT_CONNECT_STATE_DIR={(self.dev_root() / 'state').resolve()}", dev_unit)
        self.assertIn("Environment=GATEWAY_INSTANCE=dev", dev_unit)
        self.assertIn(f"Environment=AG2_DEVICE_ENV={relay / 'relay.dev.env'}", dev_unit)
        self.assertIn(f'Environment="REMOTE_HEALTH_COMMAND={self.reply_stub} --instance dev keepalive '
                      'health"', dev_unit)
        self.assertIn(f"Environment=AG2_DEVICE_ENV={relay / 'relay.env'}", primary_unit)
        self.assertNotIn("instance", primary_unit)

    def test_reply_with_an_instance_answers_only_that_instances_task(self):
        self.install("install", "--mxid", AGENT, "--no-service")
        self.install("--instance", "dev", "install", "--mxid", DEV_AGENT, "--no-service")
        dev_tasks, dev_results = self.dev_root() / "task_dir", self.dev_root() / "result_dir"
        dev_tasks.mkdir(parents=True)
        dev_results.mkdir(parents=True)
        (dev_tasks / f"{DEV_TID}.txt").write_text(ha.task_text(DEV_TID, "$ev1", "@bob:dev.ag2.space"))
        result = dev_results / f"{DEV_TID}.txt"
        with mock.patch.object(sys, "stdin", io.StringIO("")), \
                mock.patch.object(outbox, "_activity_completed", return_value=None):
            wrong = self.cli("reply", str(result), "--no-send")
            self.assertEqual(wrong.returncode, 2, "the primary does not own dev's result_file")
            self.assertIn(f"in {self.results.resolve()}", wrong.stderr)
            self.assertFalse(result.exists())
            r = self.cli("--instance", "dev", "reply", str(result), "--no-send")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"closed: {DEV_TID}.txt, nothing posted", r.stdout)
        self.assertEqual(result.read_text(), "[no-send]\n")
        self.assertEqual(list(self.results.iterdir()), [], "nothing in the primary's result dir")

    def test_verify_with_an_instance_checks_only_that_install(self):
        self.install("install", "--mxid", AGENT, "--no-service")
        self.install("--instance", "dev", "install", "--mxid", DEV_AGENT, "--no-service")
        self.register("ag2-sparrow-hatch.dev")
        dev_state = self.dev_root() / "state"
        dev_state.mkdir(parents=True, exist_ok=True)
        (self.dev_root() / "task_dir").mkdir()
        (dev_state / "gateway-status.dev.json").write_text(json.dumps({"connected": True, "ts": int(time.time())}))
        hatch_cli.set_instance("dev")
        sha = hatch_cli._sha256(hatch_cli.hook_script())
        (dev_state / hatch_cli.HOOK_RUN_FILE).write_text(f"{int(time.time())} {sha}\n")
        r = self.cli("--instance", "dev", "verify")
        script = self.home / "hooks/scripts/ag2-sparrow-hatch.dev.sh"
        self.assertIn(f"PASS hook script: {script}\n", r.stdout)
        self.assertIn(f"PASS hook definition: {self.home / 'hooks/definitions/ag2-sparrow-hatch.dev.json'}", r.stdout)
        self.assertIn(f"PASS config: {self.home / '.config/ag2-sparrow-hatch.dev/config'} ({DEV_AGENT})", r.stdout)
        self.assertIn("PASS sparrow: running and connected", r.stdout)
        self.assertIn("gateway-status.dev.json", r.stdout)
        self.assertIn("PASS hook run: last run", r.stdout)
        self.assertIn(f"PASS reply command: {self.reply_stub}", r.stdout)
        primary = self.cli("verify")
        self.assertEqual(primary.returncode, 1)
        self.assertIn("FAIL hook definition:", primary.stdout, "the primary's hook is not registered")
        self.assertNotIn("dev", primary.stdout.split("Manual test")[0])

    def test_keepalive_and_uninstall_with_an_instance_touch_only_that_instance(self):
        self.install("install", "--mxid", AGENT, "--no-service")
        self.install("--instance", "dev", "install", "--mxid", DEV_AGENT, "--no-service")
        crons = self.home / "workspace/cron.d/minutely"
        r = self.cli("--instance", "dev", "keepalive", "status")
        self.assertEqual(r.returncode, 0, r.stderr)
        with mock.patch.object(keepalive, "keepawake", return_value=0) as run:
            self.assertEqual(self.cli("--instance", "dev", "keepalive", "keepawake").returncode, 0)
        cfg, log = run.call_args.args
        self.assertEqual(cfg["GATEWAY_INSTANCE"], "dev")
        self.assertEqual(cfg["STATE_DIR"], str((self.dev_root() / "state").resolve()))
        self.assertEqual(log, self.home / "keepalive-probe.dev.log")
        r = self.cli("--instance", "dev", "uninstall", "--keepalive")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([p.name for p in crons.iterdir()], ["sparrow-keepawake__interval@15m.md"])
        self.assertIn("The keepalive log", r.stdout)

    def test_self_upgrade_reinstalls_the_same_instance(self):
        self.install("--instance", "dev", "install", "--mxid", DEV_AGENT, "--no-service")
        hatch_cli.set_instance("dev")
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=True):
            cfg = hatch_cli._installed_config()
            argv = self_upgrade.install_argv(cfg)
        self.assertEqual(argv[:4], [str(self.reply_stub), "--instance", "dev", "install"])
        self.assertIn("--gateway-instance=dev", argv)
        self.assertNotIn("--no-keepalive", argv, "dev's own keepawake task was found")
        with mock.patch.object(self_upgrade, "run_upgrade", return_value="ok") as run, \
                mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=True):
            hatch_cli.set_instance("")
            self.assertEqual(self_upgrade.main(["9.9.9", json.dumps({"a.whl": "0" * 64}),
                                                "--instance", "dev"]), 0)
        self.assertEqual(run.call_args.args[0]["AGENT_MXID"], DEV_AGENT)
        self.assertEqual(hatch_cli.instance(), "dev")

    def test_the_dev_hook_script_reads_its_own_config_and_hands_out_its_reply_command(self):
        self.install("install", "--mxid", AGENT, "--no-service")
        self.install("--instance", "dev", "install", "--mxid", DEV_AGENT, "--no-service")
        dev_tasks = self.dev_root() / "task_dir"
        dev_tasks.mkdir(parents=True)
        (self.dev_root() / "result_dir").mkdir()
        (dev_tasks / f"{DEV_TID}.txt").write_text(ha.task_text(DEV_TID, "$ev1", "@bob:dev.ag2.space"))
        self.add_task("task-1784700000009", "$primary")  # the primary's, never dev's
        (self.home / "runtime.sh").write_text(ha.RUNTIME)
        events, wake = self.home / "events", self.home / "wake.json"
        env = hermetic_env(self.home, PYTHONPATH=str(ha.PKG_ROOT))
        env.update(PATH=f"{self.bin}:{os.environ['PATH']}", HATCH_HOOK_RUNTIME=str(self.home / "runtime.sh"),
                   STATE_FILE=str(self.home / "hook-state.json"), EVENTS=str(events), WAKE_OUT=str(wake),
                   PYTHONPATH=str(ha.PKG_ROOT))
        r = subprocess.run(["bash", str(self.home / "hooks/scripts/ag2-sparrow-hatch.dev.sh")], env=env,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        payload = json.loads(wake.read_text())
        self.assertEqual([m["task_id"] for m in payload["matches"]], [DEV_TID])
        self.assertEqual(payload["matches"][0]["result_file"],
                         str((self.dev_root() / "result_dir").resolve() / f"{DEV_TID}.txt"))
        self.assertIn(f"`{self.reply_stub} --instance dev reply <its result_file>`", payload["worker_note"])
        self.assertTrue((self.home / "hooks/state/ag2-sparrow-hatch.dev.lock").exists())
        self.assertTrue((self.dev_root() / "state" / hatch_cli.HOOK_RUN_FILE).exists())
        self.assertFalse((self.state / hatch_cli.HOOK_RUN_FILE).exists())


if __name__ == "__main__":
    unittest.main()
