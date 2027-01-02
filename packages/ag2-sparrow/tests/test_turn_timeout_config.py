#!/usr/bin/env python3
"""TURN_TIMEOUT in a job's config reaches every connector as --turn-timeout, from one place (connect_bridge).

Run:
    python3 -m pytest -q packages/ag2-sparrow/tests/test_turn_timeout_config.py
"""
import contextlib
import io
import sys
import unittest
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

# Before the imports below: the connectors reach the agent's token file (the room tools' exchange).
isolate_os_environ()

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import importlib  # noqa: E402

cb = importlib.import_module("ag2_sparrow.connect_bridge")
antigravity_connector = importlib.import_module("ag2_sparrow.adapters.antigravity.antigravity_connector")
agy_cli = importlib.import_module("ag2_sparrow.adapters.antigravity.cli")
codex_connector = importlib.import_module("ag2_sparrow.adapters.codex.codex_connector")
codex_cli = importlib.import_module("ag2_sparrow.adapters.codex.connect_cli")
openclaw_connector = importlib.import_module("ag2_sparrow.adapters.openclaw.openclaw_connector")
openclaw_cli = importlib.import_module("ag2_sparrow.adapters.openclaw.cli")

AGY = {"ACP_COMMAND": "agy acp", "CWD": "/c"}
CODEX = {"CODEX": "/bin/codex", "ROOT": "/w"}
OPENCLAW = {"ACP_COMMAND": "openclaw acp", "CWD": "/c", "REPLY_COMMAND": "reply"}
BUILDERS = ((agy_cli, AGY), (codex_cli, CODEX), (openclaw_cli, OPENCLAW))


class TurnTimeout(unittest.TestCase):
    def test_unset_no_flag_is_passed_and_each_connector_keeps_its_default(self):
        for cli, cfg in BUILDERS:
            self.assertNotIn("--turn-timeout", cli.connector_argv(cfg, "/w", 7), cli.__name__)
            self.assertNotIn("--turn-timeout", cli.connector_argv(dict(cfg, TURN_TIMEOUT=" "), "/w", 7))
            self.assertIn("TURN_TIMEOUT", cli.CONFIG_KEYS, "kept when the job's config is written")

    def test_set_it_is_the_last_two_arguments_of_every_connector(self):
        for cli, cfg in BUILDERS:
            argv = cli.connector_argv(dict(cfg, TURN_TIMEOUT="2700"), "/w", 7)
            self.assertEqual(argv[-2:], ["--turn-timeout", "2700"], cli.__name__)
            self.assertEqual(argv.count("--turn-timeout"), 1)

    def test_a_value_that_is_not_whole_seconds_within_the_limits_is_not_passed_and_says_so(self):
        for bad in ("soon", "30", "59", "21601", "-900", "900.5", "1e3", "900 --allow-owner-shell-web", "９００"):
            said = io.StringIO()
            with contextlib.redirect_stderr(said):
                self.assertEqual(cb.turn_timeout_argv({"TURN_TIMEOUT": bad}), [], bad)
                self.assertNotIn("--turn-timeout", agy_cli.connector_argv(dict(AGY, TURN_TIMEOUT=bad), "/w", 7))
            self.assertIn("TURN_TIMEOUT must be whole seconds from 60 to 21600", said.getvalue())
            self.assertIn("the default is used", said.getvalue())
        self.assertEqual(cb.turn_timeout_argv({"TURN_TIMEOUT": "60"}), ["--turn-timeout", "60"])
        self.assertEqual(cb.turn_timeout_argv({"TURN_TIMEOUT": "21600"}), ["--turn-timeout", "21600"])
        self.assertEqual(cb.turn_timeout_argv({}), [])

    def test_the_connectors_take_the_flag_and_antigravity_waits_thirty_minutes_by_default(self):
        import inspect
        for module, default in ((antigravity_connector, "default=1800"), (codex_connector, "default=600"),
                                (openclaw_connector, "default=900")):
            source = inspect.getsource(module)
            line = next(ln for ln in source.splitlines() if '"--turn-timeout"' in ln)
            self.assertIn(default, line, module.__name__)
        # Codex's room-tools grant is as long as its turn may be, so it follows the same setting.
        self.assertIn("self.args.turn_timeout + self.args.interrupt_grace", inspect.getsource(codex_connector))


if __name__ == "__main__":
    unittest.main()
