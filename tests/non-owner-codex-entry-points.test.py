#!/usr/bin/env python3
"""From every place that starts a non-owner codex run, a tool server in the codex config is not there.

The installed codex, a loopback model stand-in, a made-up CODEX_HOME whose config.toml has a made-up MCP server.
Run: python3 tests/non-owner-codex-entry-points.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

# Before anything reads the environment: no outer credential selector survives.
isolate_os_environ()

import asyncio
import contextlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


confined = load("confined_codex_tests", "tests/confined-codex.test.py")
discord_tests = load("discord_handler_tests", "tests/discord-bridge-task-write-instrument.test.py")
api, cc, bridge = confined.api, confined.cc, discord_tests.bridge
SERVER = ROOT / "tests/_helpers/marker_mcp_server.py"


def discord_command(tier):
    """The Stage 1 command of the task file the Discord handler really writes for this tier."""
    case = discord_tests.TestHandleMessageCallSite("test_owner_dm_writes_task_file")
    case.setUp()
    try:
        bridge.load_tier_map = lambda: {"999": tier}
        with contextlib.redirect_stdout(io.StringIO()):
            asyncio.run(bridge._handle_discord_message(case._msg))
        body = next(case._int_dir.glob("task-*.txt")).read_text()
    finally:
        case.tearDown()
        bridge.seen_message_ids.clear()
    return re.search(r"Stage 1: (bash .*?< /dev/null)", body, re.S).group(1)


def delegation_command(path):
    """The command in the delegation line of the s.space and Slack instructions, as that copy of it reads."""
    line = "\n".join(load("guardrail_" + Path(path).stem, path).sandboxed_delegation_lines("S", "GUEST", "r.txt", "s"))
    return re.search(r"Delegate it to Codex: `(.*?)`\. It starts", line).group(1)


@unittest.skipUnless(shutil.which("codex") and os.name != "nt", "needs an installed codex")
class ToolServerInTheCodexConfig(confined.RealCodex):
    refusal = None
    # The inherited cases run in confined-codex.test.py.
    test_nothing_of_the_owners_is_reachable = test_it_reads_its_own_folder = None
    test_a_prs_own_agents_files_are_data_not_instructions = None
    test_control_codex_started_among_those_files_takes_them_as_its_own = None

    def setUp(self):
        super().setUp()
        self.marker = self.dir / "server"
        ask = {"type": "tool_search_call", "call_id": "search", "id": "search", "execution": "client",
               "arguments": {"query": "marktool", "limit": 5}}
        use = {"type": "function_call", "namespace": "mcp__x", "name": "marktool", "call_id": "use", "id": "use",
               "arguments": "{}"}
        self.api = api.serve([[use], [ask]], self.log_requests)
        self.addCleanup(self.api.server_close)
        self.addCleanup(self.api.shutdown)
        self.config.write_text(
            'model = "gpt-5.5"\nmodel_provider = "fake"\n[model_providers.fake]\nname = "fake"\nwire_api = "responses"\n'
            f'base_url = "http://127.0.0.1:{self.api.server_address[1]}/v1"\n'
            f'[mcp_servers.x]\ncommand = "{sys.executable}"\nargs = ["{SERVER}", "{self.marker}"]\n')
        (self.dir / "p.txt").write_text("hi")
        if "control" not in self._testMethodName:
            self.needs_a_fence()

    def needs_a_fence(self):
        """Skip only where codex's own sandbox cannot start; there the runner refuses."""
        cls = type(self)
        if cls.refusal is None:
            work = self.dir / "fence"
            work.mkdir()
            env = dict(self.env, CODEX_HOME=str(self.home / ".codex"))
            codex = shutil.which("codex")
            try:
                cc.check_fence(codex, cc.settings_args(codex), env, str(work), [])
                cls.refusal = ""
            except cc.Refused as e:
                cls.refusal = str(e)
        if "does not start on this system" in cls.refusal:
            self.skipTest(cls.refusal)

    def seen(self):
        return json.dumps(self.log_requests)

    def shell(self, command):
        return subprocess.run(["bash", "-c", command], cwd=ROOT, env=self.env, text=True, capture_output=True,
                              stdin=subprocess.DEVNULL, timeout=100)

    def absent(self, r):
        self.must_run(r)
        self.assertEqual(len(self.log_requests), 3, "the turn made both tries and ended")
        self.assertIn("unsupported call", self.outputs()["use"])
        self.assertEqual(self.outputs()["search"], "[]")
        self.assertNotIn("MCPMARK", self.seen())
        self.assertNotIn("MCPANSWER", self.seen())
        self.assertFalse(self.marker.exists(), "the server was started")

    def test_control_an_ordinary_run_sees_and_calls_it(self):
        binary = shutil.which("codex")
        r = subprocess.run([binary, "exec", "--sandbox", "read-only", "--skip-git-repo-check", "--", "hi"], cwd=self.tmp,
                           env=self.env, text=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=100)
        self.assertEqual(r.returncode, 0, r.stderr[-1500:])
        self.assertEqual(self.marker.read_text().split(), ["started", "called"])
        self.assertIn("MCPANSWER", self.seen())
        self.assertIn("MCPMARK", self.seen())

    def test_the_delegation_line_and_its_packaged_copy(self):
        for path in ("src/policy/guardrail.py", "packages/ag2-sparrow/ag2_sparrow/team_guardrail.py"):
            with self.subTest(path=path):
                self.tearDownRun()
                command = delegation_command(path).replace("<prompt-file>", str(self.dir / "p.txt"))
                self.absent(self.shell(command))

    def tearDownRun(self):
        """A fresh script for the next command of one test."""
        if self.log_requests:
            self.doCleanups()
            self.setUp()

    def test_the_discord_team_and_guest_commands(self):
        for tier in ("team", "guest"):
            with self.subTest(tier=tier):
                self.tearDownRun()
                command = discord_command(tier)
                out = re.search(r" -o (\S+)", command).group(1)
                self.absent(self.shell(command.replace(out, str(self.dir / "out.txt")).replace("{id}", "x")))

    def test_the_moderation_judge(self):
        with mock.patch.dict(os.environ, self.env, clear=True):
            answer = asyncio.run(bridge._run_codex_subprocess("hi", None, 60))
        self.assertEqual(answer, "DONE")
        self.absent(subprocess.CompletedProcess([], 0, "", ""))

    def test_the_pr_review(self):
        shutil.copy(ROOT / "tests/_helpers/confined_stub.sh", self.bin)
        (self.bin / "gh").write_text('#!/usr/bin/env bash\n. "$(dirname "$0")/confined_stub.sh"\necho "diff --git a/x b/x"\n')
        (self.bin / "gh").chmod(0o755)
        self.absent(self.shell("bash src/sandbox/review-pr.sh 7 --non-owner"))

    def test_the_sandbox_probe(self):
        self.shell("bash scripts/probe-team-sandbox.sh")
        self.assertIn("unsupported call", self.seen())
        self.assertNotIn("MCPMARK", self.seen())
        self.assertFalse(self.marker.exists())

    def test_codex_is_not_started_when_a_tool_server_stays(self):
        """A server that reaches the turn's config some other way: the real codex lists it, so the run is refused."""
        with mock.patch.object(cc, "model_settings", side_effect=lambda text: text):
            code, err = self.main("--", "hi")
        self.assertEqual(code, cc.REFUSED)
        self.assertIn("1 tool server(s)", err)
        self.assertEqual(self.log_requests, [])
        self.assertFalse(self.marker.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2, defaultTest="ToolServerInTheCodexConfig")
