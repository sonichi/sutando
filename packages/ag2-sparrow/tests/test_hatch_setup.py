"""`ag2-sparrow-hatch setup` and `verify --wait`: a first setup in one command that prints facts, with
the hook and scheduled-task definitions in full; safe to repeat; a named instance leaves the primary
alone; the token never reaches output. Driven in-process; no relay, Sparrow, hooks tool or scheduler. Run:
    python3 packages/ag2-sparrow/tests/test_hatch_setup.py
"""
import io
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_hatch_adapter as ha  # noqa: E402
import test_hatch_instances as hi  # noqa: E402

from ag2_sparrow.adapters.hatch import cli as hatch_cli, keepalive  # noqa: E402

AGENT, DEV_AGENT = ha.AGENT, hi.DEV_AGENT
SECRET = "bearer-SECRET-9f8e7d"
TOKEN = f"https://relay.example.test/relay|{SECRET}"


class Common(ha.Base):
    """Instances' helpers without its tests."""
    env, cli, install, dev_root, register = (
        hi.Instances.env, hi.Instances.cli, hi.Instances.install,
        hi.Instances.dev_root, hi.Instances.register)

    def setUp(self):
        super().setUp()
        self.addCleanup(hatch_cli.set_instance, "")
        self.state = self.home / "state"

    def token(self, name="relay.env", text=None, mode=0o600):
        path = self.home / ".config" / "ag2-sparrow" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text if text is not None else f"REMOTE_TASK_TOKEN={TOKEN}\n")
        path.chmod(mode)
        return path


class Setup(Common):

    def setup_cmd(self, *args, rc=0):
        r = self.cli("setup", "--mxid", AGENT, "--no-service", *args)
        self.assertEqual(r.returncode, rc, r.stdout + r.stderr)
        self.assertNotIn(SECRET, r.stdout + r.stderr)
        return r

    def test_without_a_usable_token_file_nothing_is_changed(self):
        before = hi.snapshot(self.home)
        for write, why in ((lambda: None, "does not exist"),
                           (lambda: self.token(mode=0o644), "not mode 600"),
                           (lambda: self.token(text="# nothing here\n"), "holds no relay token"),
                           (lambda: self.token(text=f"AGENT_MXID={DEV_AGENT}\nREMOTE_TASK_TOKEN={TOKEN}\n"),
                            f"names {DEV_AGENT}")):
            write()
            r = self.setup_cmd(rc=2)
            self.assertIn(why, r.stderr)
            self.assertIn("nothing was changed", r.stderr)
            after = hi.snapshot(self.home)
            after.pop(".config/ag2-sparrow/relay.env", None)
            self.assertEqual(after, {k: v for k, v in before.items() if k != ".config/ag2-sparrow/relay.env"})
            self.assertFalse((self.home / ".config" / "ag2-sparrow-hatch").exists())

    def test_an_agent_id_that_is_not_an_mxid_refuses_before_anything_is_looked_at(self):
        r = self.cli("setup", "--mxid", "nope", "--no-service")
        self.assertEqual(r.returncode, 2)
        self.assertIn("is not an MXID", r.stderr)
        self.assertFalse((self.home / ".config" / "ag2-sparrow-hatch").exists())

    def test_a_token_path_that_is_not_a_file_or_cannot_be_read_is_refused(self):
        path = self.token()
        with mock.patch.object(hatch_cli.gateway_credential_io, "read_file", return_value=(None, "too large")):
            r = self.setup_cmd(rc=2)
        self.assertIn("cannot be read (too large)", r.stderr)
        path.unlink()
        path.mkdir()
        r = self.setup_cmd(rc=2)
        self.assertIn("is not a regular file", r.stderr)

    def test_an_install_that_wrote_no_config_is_reported_with_its_exit_code(self):
        self.token()
        with mock.patch.object(hatch_cli, "install", return_value=3):
            r = self.setup_cmd(rc=3)
        self.assertIn("install did not finish (exit 3); the install config is not there", r.stdout)

    def test_a_registered_hook_with_another_definition_is_printed_again_in_full(self):
        self.token()
        self.setup_cmd()
        registered = self.register("ag2-sparrow-hatch")
        registered.write_text(registered.read_text().replace('"poll_interval_secs": 5', '"poll_interval_secs": 9'))
        r = self.setup_cmd()
        self.assertIn("hook ag2-sparrow-hatch: not registered with this definition yet", r.stdout)
        self.assertIn('"poll_interval_secs": 5', r.stdout)
        self.assertNotIn("REQUIRED", r.stdout)

    def test_a_missing_staged_definition_is_said_not_raised(self):
        self.token()
        self.setup_cmd()
        with mock.patch.object(hatch_cli, "install", return_value=0), \
                mock.patch.object(hatch_cli, "staged_definition_path", return_value=self.home / "none.json"):
            r = self.setup_cmd()
        self.assertIn("hook ag2-sparrow-hatch: no definition was staged (install exit 0)", r.stdout)

    def test_the_output_is_facts_with_both_definitions_in_full_and_no_token(self):
        self.token()
        r = self.setup_cmd()
        out = r.stdout
        self.assertNotIn("REQUIRED", out)
        self.assertIn(f"setup for {AGENT}", out)
        self.assertIn("(mode 600, holds a relay token; not shown)", out)
        definition = (self.home / ".config/ag2-sparrow-hatch/hook-definition.json").read_text()
        self.assertIn(definition, out, "the whole hook definition, as staged")
        cfg = hatch_cli.read_config(self.home / ".config/ag2-sparrow-hatch/config")
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=True):
            command = keepalive.scheduled_command(cfg)
        self.assertIn(f"  command: {command}", out)
        self.assertIn("  every: 15 minutes", out)
        self.assertIn("verify --wait 60", out)
        self.assertTrue(out.rstrip().splitlines()[-1].startswith("If the owner later asks to check the wake-up"))
        self.assertTrue(Path(cfg["RESULT_DIR"]).is_dir())

    def test_the_hook_definition_is_the_one_install_stages(self):
        self.install("install", "--mxid", AGENT, "--no-service")
        want = (self.home / ".config/ag2-sparrow-hatch/hook-definition.json").read_bytes()
        (self.home / ".config/ag2-sparrow-hatch/hook-definition.json").unlink()
        self.token()
        self.setup_cmd()
        self.assertEqual((self.home / ".config/ag2-sparrow-hatch/hook-definition.json").read_bytes(), want)

    def test_a_repeat_changes_nothing_and_says_what_is_registered(self):
        self.token()
        self.setup_cmd()
        self.register("ag2-sparrow-hatch")
        first = hi.snapshot(self.home)
        r = self.setup_cmd()
        self.assertEqual(hi.snapshot(self.home), first)
        self.assertIn("hook ag2-sparrow-hatch: already registered, with this definition", r.stdout)
        self.assertNotIn('"poll_interval_secs"', r.stdout)
        log = self.home / "keepalive-probe.log"
        log.write_text("2026-12-29T10:00:00Z keepawake listener=up restarted=0\n")
        self.assertIn("has run (last", self.setup_cmd().stdout)

    def test_hook_fetch_is_off_unless_asked_for_and_a_repeat_keeps_what_the_config_says(self):
        self.token()
        cfg_path = self.home / ".config/ag2-sparrow-hatch/config"
        self.assertIn("hook fetch: off", self.setup_cmd().stdout)
        self.assertNotIn("HOOK_FETCH", cfg_path.read_text())
        self.assertIn("hook fetch: on (HOOK_FETCH=1)", self.setup_cmd("--hook-fetch").stdout)
        self.assertEqual(hatch_cli.read_config(cfg_path)["HOOK_FETCH"], "1")
        self.assertIn("hook fetch: on", self.setup_cmd().stdout, "a repeat without the flag keeps it")
        self.assertIn("hook fetch: off", self.setup_cmd("--no-hook-fetch").stdout)

    def test_a_named_instance_leaves_the_first_install_alone(self):
        self.token()
        self.setup_cmd()
        self.register("ag2-sparrow-hatch")
        primary = hi.snapshot(self.home)
        (self.home / ".config/ag2-sparrow").mkdir(exist_ok=True)
        r = self.cli("setup", "--instance", "dev", "--mxid", DEV_AGENT, "--no-service")
        self.assertEqual(r.returncode, 2, "the dev token file is its own: relay.dev.env")
        self.assertIn("relay.dev.env does not exist", r.stderr)
        self.assertEqual(hi.snapshot(self.home), primary)
        self.token("relay.dev.env", f"REMOTE_TASK_TOKEN={TOKEN}X\n")
        primary = hi.snapshot(self.home)
        r = self.cli("setup", "--instance", "dev", "--mxid", DEV_AGENT, "--no-service")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn(SECRET, r.stdout + r.stderr)
        after = hi.snapshot(self.home)
        self.assertEqual({k: v for k, v in after.items() if k in primary}, primary,
                         "every file of the first install, token and hook included, is as it was")
        self.assertIn("(instance dev)", r.stdout)
        self.assertIn("hook ag2-sparrow-hatch.dev: not registered", r.stdout)
        self.assertIn("name: sparrow-keepawake.dev", r.stdout)
        self.assertIn(f"{self.reply_stub} --instance dev keepalive keepawake", r.stdout)
        self.assertIn("--instance dev verify --wait 60", r.stdout)
        self.assertTrue((self.dev_root() / "result_dir").is_dir())


class NoValueLeaks(Common):
    """A token pasted into an agent-id line or option appears in no message, and in no file but its own."""
    PASTED = "https://relay.example.test/relay|FAKE-SECRET-123"
    NEW = "https://relay.example.test/relay|NEWTOKEN-456-abcdefghij"

    def token_with(self, agent_line):
        return self.token(text=f"{agent_line}={self.PASTED}\nREMOTE_TASK_TOKEN={TOKEN}\n")

    def set_token(self, *args):
        with mock.patch.object(sys, "stdin", io.StringIO(self.NEW + "\n")):
            return self.cli("set-token", *args)

    def assert_nowhere(self, *results):
        for r in results:
            self.assertNotIn("FAKE-SECRET-123", r.stdout + r.stderr)
            self.assertNotIn("NEWTOKEN-456", r.stdout + r.stderr)
        for path in self.home.rglob("*"):
            if path.is_file() and path.parent.name != "ag2-sparrow":
                self.assertNotIn("FAKE-SECRET-123", path.read_text(errors="replace"), path)

    def test_setup_does_not_print_a_token_pasted_into_the_agent_line(self):
        for key in ("AGENT_MXID", "AGENT_ID"):
            self.token_with(key)
            r = self.cli("setup", "--mxid", AGENT, "--no-service")
            self.assertEqual(r.returncode, 2)
            self.assertIn("names something that is not an agent id, not " + AGENT, r.stderr)
            self.assert_nowhere(r)

    def test_a_valid_other_agent_is_still_named(self):
        self.token(text=f"AGENT_MXID={DEV_AGENT}\nREMOTE_TASK_TOKEN={TOKEN}\n")
        r = self.cli("setup", "--mxid", AGENT, "--no-service")
        self.assertIn(f"names {DEV_AGENT}, not {AGENT}", r.stderr)

    def test_a_token_given_as_the_agent_id_is_never_printed(self):
        self.token()
        results = [self.cli("setup", "--mxid", self.PASTED, "--no-service"),
                   self.cli("install", "--mxid", self.PASTED, "--no-service"),
                   self.set_token("--agent", self.PASTED)]
        for r in results:
            self.assertEqual(r.returncode, 2)
        self.assertIn("--mxid is not an MXID", results[0].stderr)
        self.assertIn("--mxid is not an MXID", results[1].stderr)
        self.assertIn("--agent is not an MXID", results[2].stderr)
        self.assert_nowhere(*results)

    def test_set_token_does_not_print_a_token_pasted_into_the_agent_line(self):
        env = self.token_with("AGENT_MXID")
        refused = self.set_token("--agent", AGENT)
        self.assertEqual(refused.returncode, 2)
        self.assertIn("names something that is not an agent id, not " + AGENT, refused.stderr)
        replaced = self.set_token("--agent", AGENT, "--replace")
        self.assertEqual(replaced.returncode, 0, replaced.stderr)
        self.assertIn("still names something that is not an agent id", replaced.stdout)
        self.assert_nowhere(refused, replaced)
        self.assertTrue(env.is_file())


class VerifyWait(Common):
    def setUp(self):
        super().setUp()
        running = mock.patch.object(hatch_cli, "check_sparrow", return_value=(hatch_cli.SPARROW_OK, "running"))
        running.start()
        self.addCleanup(running.stop)
        self.install("install", "--mxid", AGENT, "--no-service")
        self.sleeps = []
        clock = [0.0]
        self.clock = clock

        def sleep(s):
            self.sleeps.append(s)
            clock[0] += s
            if len(self.sleeps) == self.hook_after:
                self.register("ag2-sparrow-hatch")
                self.hook_ran()
        self.hook_after = 10 ** 6
        for name, fn in (("WAIT_SLEEP", sleep), ("WAIT_CLOCK", lambda: clock[0])):
            p = mock.patch.object(hatch_cli, name, fn)
            p.start()
            self.addCleanup(p.stop)

    def wait(self, n="60"):
        return self.cli("verify", "--wait", n)

    def test_the_hook_missing_after_the_wait_is_named_and_polled_every_five_seconds(self):
        r = self.wait()
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.sleeps, [5] * 12)
        self.assertIn("not ready after waiting up to 60 s: missing: hook definition, hook run", r.stdout)

    def test_the_hook_that_runs_during_the_wait_ends_it_with_ready(self):
        self.hook_after = 3
        r = self.wait()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(self.sleeps, [5, 5, 5])
        self.assertTrue(r.stdout.rstrip().endswith("ready: every check passed"))

    def test_a_failure_that_waiting_cannot_fix_ends_it_at_once(self):
        self.register("ag2-sparrow-hatch")
        self.hook_ran()
        (self.home / "hooks/scripts/ag2-sparrow-hatch.sh").unlink()
        r = self.wait()
        self.assertEqual((r.returncode, self.sleeps), (1, []))
        self.assertIn("missing: hook script", r.stdout)

    def test_a_wait_that_is_not_a_finite_number_in_range_is_refused_at_once(self):
        for bad in ("nan", "inf", "-inf", "-1", "601"):
            r = self.cli("verify", f"--wait={bad}")
            self.assertEqual(r.returncode, 2, bad)
            self.assertIn("--wait must be 0 to 600 seconds", r.stderr)
        self.assertEqual(self.sleeps, [])

    def test_without_wait_it_is_what_it_was(self):
        r = self.cli("verify")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.sleeps, [])
        self.assertNotIn("not ready after", r.stdout)
        self.assertNotIn("ready: every", r.stdout)


if __name__ == "__main__":
    unittest.main()
