#!/usr/bin/env python3
"""A start file that takes a login, a message or a declaration as a word never prints a refused line back.

Each real file is run with a line it must refuse, so nothing of it starts: an empty home and workspace, no login.

Run: python3 tests/refused-words-not-printed.test.py
"""
from _helpers.hermetic_env import isolated_child_env, isolate_os_environ

isolate_os_environ()

import contextlib
import io
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))
import quiet_args  # noqa: E402

TOKEN, MESSAGE = "dummy-token-7f3a", "dummy message text"
LINES = {
    "sparrow_core_bridge.py": [[TOKEN], [f"--{TOKEN}", MESSAGE], ["--exp", "a", MESSAGE]],
    "sparrowd.py": [[TOKEN], [f"--{TOKEN}", MESSAGE], ["--rescan-s", TOKEN], [f"--rescan-s={MESSAGE}"]],
    "sparrow_agent_bridge.py": [[TOKEN], [TOKEN, MESSAGE], [f"--{TOKEN}"], [f"/nowhere/{TOKEN}.bridge/worker.json"], ["x" * 5000 + TOKEN]],
    "activity_bus.py": [[TOKEN, MESSAGE], ["transition", TOKEN], ["event", "t", "k", "--session", "s", "--seq", TOKEN, "--text", MESSAGE],
                        ["in-progress", "t", "--max-age", TOKEN]],
    "owner_notice.py": [["--key", "k", "--mesage", MESSAGE], ["--key", "k", "--message", "m", TOKEN]],
    "pending_questions_reader.py": [["ack", "a", "--tokn", TOKEN], [TOKEN], ["resolve", "a", "--how", MESSAGE]],
    "delivery/pane_gate.py": [["deliver", "s", MESSAGE, "--runtime", TOKEN], ["deliver", "s", MESSAGE, TOKEN, "--runtime", "claude"], [TOKEN]],
    "runtime-cli/sutando-runtime.py": [[TOKEN, MESSAGE], ["approval", "request", "--reson", MESSAGE, "--action", "a", TOKEN]],
}


class Refused(unittest.TestCase):
    def test_no_word_that_was_passed_is_printed(self):
        with tempfile.TemporaryDirectory() as d:
            env = isolated_child_env(HOME=d, SUTANDO_WORKSPACE=d, SUTANDO_TEST_MODE="1")
            for name, lines in LINES.items():
                for words in lines:
                    with self.subTest(file=name, words=words):
                        done = subprocess.run([sys.executable, str(SRC / name), *words], cwd=d, env=env, capture_output=True, text=True,
                                              timeout=60, stdin=subprocess.DEVNULL)
                        said = done.stdout + done.stderr
                        self.assertIn(done.returncode, (0, 2, 64) if name == "activity_bus.py" else (2, 64), said[-500:])
                        self.assertTrue("usage" in said or "not starting" in said, said[-500:])
                        self.assertEqual([w for w in (TOKEN, MESSAGE, "--mesage", "--tokn", "--reson", "Traceback") if w in said], [])

    def test_the_vault_command_does_not_repeat_its_first_word(self):
        with tempfile.TemporaryDirectory() as d:
            done = subprocess.run([sys.executable, str(SRC.parent / "skills" / "secret-vault" / "secret-vault.py"), TOKEN, MESSAGE], cwd=d,
                                  env=isolated_child_env(HOME=d, SUTANDO_WORKSPACE=d), capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, "Usage" in done.stderr), (1, True))
        self.assertFalse(TOKEN in done.stdout + done.stderr or MESSAGE in done.stdout + done.stderr)

    def test_a_body_file_that_cannot_be_used_is_not_named(self):
        """By the shared reader, and by the three commands that read one and refuse an empty one."""
        import body_file
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / f"{TOKEN}-big").write_text("x" * (body_file.MAX_BODY_BYTES + 1))
            (root / f"{TOKEN}-odd").write_bytes(MESSAGE.encode() + b"\xff")
            (root / f"{TOKEN}-empty").write_text(" \n")
            for name in (TOKEN, ".", f"{TOKEN}-big", f"{TOKEN}-odd"):
                with self.subTest(name=name), self.assertRaises(SystemExit) as refused:
                    body_file.read_body_file(str(root / name))
                self.assertTrue(str(refused.exception).startswith("ERROR: "))
                self.assertFalse(any(w in str(refused.exception) for w in (TOKEN, MESSAGE, d, "0xff")), refused.exception)
            for file in ("src/discord-bridge.py", "skills/bot2bot-post/post.py", "skills/collaboration-intelligence/scripts/notify_reviewers.py"):
                line, = re.findall(r"^.*is empty — refusing to .*$", (SRC.parent / file).read_text(), re.M)
                self.assertNotIn("{", line, f"{file}: a fixed line")

    def test_these_files_use_no_other_parser(self):
        for name in LINES:
            self.assertIsNone(re.search(r"argparse\.ArgumentParser\(", (SRC / name).read_text()), name)

    def test_what_the_parser_still_says(self):
        ap = quiet_args.QuietParser(prog="p")
        ap.add_argument("--count", type=int)
        ap.add_argument("--country")
        sub = ap.add_subparsers(dest="cmd", required=True).add_parser("go")
        sub.add_argument("--to", required=True)
        for line, want in ((["--count", TOKEN, "go"], "argument --count: this value can't be used"), (["--coun", TOKEN], "a word it does not know"),
                           (["go"], "the following arguments are required: --to"), (["go", "--to", "a", TOKEN], "a word it does not know"),
                           ([TOKEN], "argument cmd: this value can't be used (choose from go)")):
            err = io.StringIO()
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ended:
                ap.parse_args(line)
            self.assertEqual((ended.exception.code, want in err.getvalue(), TOKEN in err.getvalue()), (2, True, False), err.getvalue())
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            ap.error("go needs a day")
        self.assertIn("go needs a day", err.getvalue(), "a file's own words are its own to choose")


if __name__ == "__main__":
    unittest.main()
