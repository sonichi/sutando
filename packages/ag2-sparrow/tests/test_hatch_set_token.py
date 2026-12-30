#!/usr/bin/env python3
"""`ag2-sparrow-hatch set-token`: the relay token read from stdin (asked for without echo on a terminal)
lands in relay.env as its one REMOTE_TASK_TOKEN line, 0600, through a temp file and a rename, the file's
other lines kept; the value never reaches output. With --agent, an install config or relay.env naming
another agent refuses before stdin is read, unless --replace. Driven in-process; no relay or Sparrow."""
from __future__ import annotations

import contextlib
import io
import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).resolve().parents[3] / "tests"))
from _helpers.hermetic_env import isolate_os_environ  # noqa: E402

isolate_os_environ()
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ag2_sparrow import connect_common  # noqa: E402
from ag2_sparrow.adapters.hatch import cli as hatch_cli  # noqa: E402

AGENT = "@agent-a:ag2.space"
OTHER = "@agent-b:ag2.space"
SECRET = "bearer-SECRET-9f8e7d"
TOKEN = f"https://relay.example.test/relay|{SECRET}"


class _Stdin(io.StringIO):
    def __init__(self, text: str, tty: bool = False):
        super().__init__(text)
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


class SetToken(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home)
        self.env_file = self.home / ".config" / "ag2-sparrow" / "relay.env"
        self.config = self.home / ".config" / "ag2-sparrow-hatch" / "config"
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home), "AG2_DEVICE_ENV": str(self.env_file),
                                               "SPARROW_HATCH_CONFIG": str(self.config)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_cli(self, stdin: str, *args: str, tty: bool = False):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "stdin", _Stdin(stdin, tty)), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            rc = hatch_cli.main(["set-token", *args])
        return rc, out.getvalue(), err.getvalue()

    def assert_no_secret(self, *texts):
        for text in texts:
            self.assertNotIn(SECRET, text)

    def test_stdin_token_written_0600_and_never_printed(self):
        rc, out, err = self.run_cli(TOKEN + "\n")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.env_file.read_text(), f"REMOTE_TASK_TOKEN={TOKEN}\n")
        self.assertEqual(stat.S_IMODE(self.env_file.stat().st_mode), 0o600)
        self.assertIn("saved", out)
        self.assertIn("takes it over by itself, within about 30 seconds", out)
        self.assertIn("ag2-sparrow-hatch keepalive keepawake", out)
        self.assertNotIn("restart the listener", out)
        self.assertIn("unless the new token names another gateway address (then restart it)", out)
        self.assert_no_secret(out, err)

    def test_the_stated_seconds_are_the_bridges_own_default(self):
        from ag2_sparrow import remote_gateway_bridge
        self.assertEqual(hatch_cli.AUTH_RECHECK_SECONDS, remote_gateway_bridge.AUTH_RECHECK_INTERVAL)

    def test_a_token_that_cannot_be_saved_privately_is_refused_and_the_file_is_as_it_was(self):
        self.env_file.parent.mkdir(parents=True)
        self.env_file.write_text("KEEP=1\n")
        with mock.patch.object(hatch_cli.gateway_credential_sources.private_file, "open_temp",
                               side_effect=hatch_cli.gateway_credential_sources.private_file.NotPrivate("no")):
            rc, out, err = self.run_cli(TOKEN + "\n")
        self.assertEqual((rc, out, self.env_file.read_text()), (hatch_cli.SET_TOKEN_REFUSED, "", "KEEP=1\n"))
        self.assertIn("the relay token was not saved", err)
        self.assertIn("(NotPrivate)", err)
        self.assert_no_secret(out, err)

    def test_terminal_asks_without_echo(self):
        with mock.patch.object(connect_common.getpass, "getpass", return_value=TOKEN) as ask:
            rc, out, err = self.run_cli("", tty=True)
        self.assertEqual(rc, 0, err)
        ask.assert_called_once()
        self.assertIn(f"REMOTE_TASK_TOKEN={TOKEN}", self.env_file.read_text())
        self.assert_no_secret(out, err)

    def test_other_lines_kept_and_old_token_replaced(self):
        self.env_file.parent.mkdir(parents=True)
        self.env_file.write_text("# keep me\nAGENT_MXID=@agent-a:ag2.space\nREMOTE_TASK_TOKEN=https://old.test/r|old\n"
                                 "export AG2_REMOTE_TOKEN='https://old.test/r|older'\nREMOTE_TASK_URL=https://old.test/r\n"
                                 "OTHER=1\n")
        os.chmod(self.env_file, 0o644)
        rc, out, err = self.run_cli(f"REMOTE_TASK_TOKEN={TOKEN}\n")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.env_file.read_text(), "# keep me\nAGENT_MXID=@agent-a:ag2.space\nOTHER=1\n"
                                                    f"REMOTE_TASK_TOKEN={TOKEN}\n")
        self.assertEqual(stat.S_IMODE(self.env_file.stat().st_mode), 0o600)
        self.assertEqual(list(self.env_file.parent.glob(".relay.env.*")), [])

    def test_malformed_or_empty_input_writes_nothing(self):
        for bad in ("", "\n", SECRET, "https://relay.example.test/relay|", f"http://relay.example.test/r|{SECRET}",
                    f"{TOKEN} extra"):
            with self.subTest(bad=bad):
                rc, out, err = self.run_cli(bad + "\nsecond line\n")
                self.assertEqual(rc, hatch_cli.SET_TOKEN_REFUSED)
                self.assertFalse(self.env_file.exists())
                self.assert_no_secret(out, err)

    def test_only_the_first_line_is_read(self):
        rc, _out, err = self.run_cli(TOKEN + "\nREMOTE_TASK_TOKEN=https://x.test/r|smuggled\n")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.env_file.read_text(), f"REMOTE_TASK_TOKEN={TOKEN}\n")

    def test_another_agent_refused_before_stdin_is_read(self):
        for where in ("config", "relay.env"):
            with self.subTest(where=where):
                self.env_file.parent.mkdir(parents=True, exist_ok=True)
                self.config.parent.mkdir(parents=True, exist_ok=True)
                self.config.write_text(f"AGENT_MXID={OTHER}\n" if where == "config" else "")
                before = f"AGENT_MXID={OTHER}\n" if where == "relay.env" else "REMOTE_TASK_TOKEN=https://o.test/r|keep\n"
                self.env_file.write_text(before)
                stdin = _Stdin(TOKEN + "\n")
                with mock.patch.object(sys, "stdin", stdin), contextlib.redirect_stdout(io.StringIO()), \
                        contextlib.redirect_stderr(io.StringIO()) as err:
                    rc = hatch_cli.main(["set-token", "--agent", AGENT])
                self.assertEqual(rc, hatch_cli.SET_TOKEN_REFUSED)
                self.assertIn(OTHER, err.getvalue())
                self.assertEqual(stdin.tell(), 0)
                self.assertEqual(self.env_file.read_text(), before)

    def test_replace_overrides_another_agent_and_says_so(self):
        self.config.parent.mkdir(parents=True)
        self.config.write_text(f"AGENT_MXID={OTHER}\n")
        rc, out, err = self.run_cli(TOKEN + "\n", "--agent", AGENT, "--replace")
        self.assertEqual(rc, 0, err)
        self.assertIn(f"REMOTE_TASK_TOKEN={TOKEN}", self.env_file.read_text())
        self.assertIn(f"install --mxid {AGENT}", out)
        self.assert_no_secret(out, err)

    def test_same_agent_needs_no_replace(self):
        self.config.parent.mkdir(parents=True)
        self.config.write_text(f"AGENT_MXID={AGENT.upper()}\n")
        rc, _out, err = self.run_cli(TOKEN + "\n", "--agent", AGENT)
        self.assertEqual(rc, 0, err)

    def test_symlinked_env_file_refused(self):
        self.env_file.parent.mkdir(parents=True)
        target = self.home / "elsewhere"
        target.write_text("X=1\n")
        self.env_file.symlink_to(target)
        rc, _out, _err = self.run_cli(TOKEN + "\n")
        self.assertEqual(rc, hatch_cli.SET_TOKEN_REFUSED)
        self.assertEqual(target.read_text(), "X=1\n")

    def test_an_agent_that_is_not_an_mxid_is_refused(self):
        rc, _out, err = self.run_cli(TOKEN + "\n", "--agent", "not-an-mxid")
        self.assertEqual(rc, hatch_cli.SET_TOKEN_REFUSED)
        self.assertIn("not an MXID", err)
        self.assertFalse(self.env_file.exists())

    def test_an_unreadable_env_file_is_left_untouched(self):
        self.env_file.parent.mkdir(parents=True)
        self.env_file.write_bytes(b"X=\xff\n")
        rc, out, err = self.run_cli(TOKEN + "\n")
        self.assertEqual(rc, hatch_cli.SET_TOKEN_REFUSED)
        self.assertIn("cannot read", err)
        self.assertNotIn(SECRET, out + err)
        self.assertEqual(self.env_file.read_bytes(), b"X=\xff\n")


    def run_with_agent(self, *extra: str):
        stdin = _Stdin(TOKEN + "\n")
        with mock.patch.object(sys, "stdin", stdin), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            rc = hatch_cli.main(["set-token", "--agent", AGENT, *extra])
        return rc, err.getvalue(), stdin

    def test_non_regular_destination_refused_before_it_is_read(self):
        self.env_file.parent.mkdir(parents=True)
        target = self.home / "elsewhere"
        target.write_text(f"AGENT_MXID={OTHER}\n")
        self.env_file.symlink_to(target)
        rc, err, stdin = self.run_with_agent()
        self.assertEqual(rc, hatch_cli.SET_TOKEN_REFUSED)
        self.assertIn("not a regular file", err)
        self.assertNotIn(OTHER, err)
        self.assertEqual(stdin.tell(), 0)
        self.assertEqual(target.read_text(), f"AGENT_MXID={OTHER}\n")

    def test_unreadable_install_config_keeps_the_existing_token(self):
        self.env_file.parent.mkdir(parents=True)
        self.env_file.write_text("REMOTE_TASK_TOKEN=https://o.test/r|keep\n")
        self.config.parent.mkdir(parents=True)
        for make in (lambda: self.config.write_bytes(b"AGENT_MXID=\xff\n"), self.config.mkdir):
            with self.subTest(make=make):
                make()
                rc, err, stdin = self.run_with_agent("--replace")
                self.assertEqual(rc, hatch_cli.SET_TOKEN_REFUSED)
                self.assertIn(f"cannot read {self.config}", err)
                self.assertEqual(stdin.tell(), 0)
                self.assertEqual(self.env_file.read_text(), "REMOTE_TASK_TOKEN=https://o.test/r|keep\n")
                shutil.rmtree(self.config) if self.config.is_dir() else self.config.unlink()

    def test_identity_is_checked_again_after_stdin(self):
        self.env_file.parent.mkdir(parents=True)
        self.env_file.write_text("REMOTE_TASK_TOKEN=https://o.test/r|keep\n")
        read_token = connect_common.read_token

        def other_agent_installs_meanwhile(stream):
            self.config.parent.mkdir(parents=True, exist_ok=True)
            self.config.write_text(f"AGENT_MXID={OTHER}\n")
            return read_token(stream)

        with mock.patch.object(connect_common, "read_token", other_agent_installs_meanwhile):
            rc, err, _stdin = self.run_with_agent()
        self.assertEqual(rc, hatch_cli.SET_TOKEN_REFUSED)
        self.assertIn(OTHER, err)
        self.assertEqual(self.env_file.read_text(), "REMOTE_TASK_TOKEN=https://o.test/r|keep\n")
        self.assertNotIn(SECRET, err)

if __name__ == "__main__":
    unittest.main()
