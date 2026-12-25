#!/usr/bin/env python3
"""A start file that takes a login, a message or a declaration as a word never prints a refused line back.

Each real file is run with a line it must refuse, so nothing of it starts: an empty home and workspace, no login.

Run: python3 tests/refused-words-not-printed.test.py
"""
from _helpers.hermetic_env import isolated_child_env, isolate_os_environ

isolate_os_environ()

import contextlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parent.parent / "src"
# Before a bridge is loaded: it reads its channel's settings then.
os.environ["CLAUDE_CONFIG_DIR"] = tempfile.mkdtemp(prefix="ccd-refused-")
_CHANNEL = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "channels" / "discord"
_CHANNEL.mkdir(parents=True)
(_CHANNEL / "access.json").write_text('{"allowFrom": []}')
sys.path[:0] = [str(SRC), str(SRC.parent / "packages" / "ag2-sparrow")]
import quiet_args  # noqa: E402
from ag2_sparrow.adapters.claude_code.shape import LOCAL as CLAUDE_LOCAL  # noqa: E402

TOKEN, MESSAGE = "dummy-token-7f3a", "dummy message text"
LINES = {
    "sparrow_core_bridge.py": [[TOKEN], [f"--{TOKEN}", MESSAGE], ["--exp", "a", MESSAGE]],
    "sparrowd.py": [[TOKEN], [f"--{TOKEN}", MESSAGE], ["--rescan-s", TOKEN], [f"--rescan-s={MESSAGE}"]],
    "sparrow_agent_bridge.py": [[TOKEN], [TOKEN, MESSAGE], [f"--{TOKEN}"], [f"/nowhere/{TOKEN}.bridge/worker.json"], [f"agents/{TOKEN}.bridge/worker.json"], ["x" * 5000 + TOKEN]],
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

    def test_a_declaration_of_the_right_shape_is_not_named_when_it_cannot_be_run(self):
        """Missing, a folder, not JSON, not ours, a loop of links: the word is not the path of anything known."""
        def loop(home):
            home.symlink_to(home)

        def put(words):
            return lambda home: (home.mkdir(), (home / "worker.json").write_text(words))
        for made in (None, lambda home: home.mkdir(), lambda home: (home / "worker.json").mkdir(parents=True), put(MESSAGE), put("{}"),
                     put('{"written_by": "x"}'),
                     put(json.dumps({"written_by": f"{CLAUDE_LOCAL.command} install", "env": {"AGENT_MXID": "@a:b"}})), loop):
            with tempfile.TemporaryDirectory() as d:
                home = Path(d) / "agents" / f"{TOKEN}.bridge"
                home.parent.mkdir()
                if made:
                    made(home)
                done = self.run_file(SRC / "sparrow_agent_bridge.py", [str(home / "worker.json")], d)
                self.assertEqual((done.returncode, "not starting" in done.stderr), (2, True), done.stderr)

    def run_file(self, file, words, d, **env):
        """One real command with a line it must refuse; nothing that was typed may come back."""
        done = subprocess.run([sys.executable, str(file), *words], cwd=d, env=isolated_child_env(**{"HOME": d, "SUTANDO_WORKSPACE": d,
                              "SUTANDO_TEST_MODE": "1", **env}), capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        said = done.stdout + done.stderr
        self.assertEqual([w for w in (TOKEN, MESSAGE, "Traceback") if w in said], [], said[-700:])
        return done

    def test_words_after_a_body_file_are_not_repeated_and_nothing_is_sent(self):
        """The two real commands, with a stand-in for discord.py and no way to the network: a try of it ends them with 9."""
        with tempfile.TemporaryDirectory() as d:
            lib, body = Path(d) / "lib", Path(d) / "body.txt"
            (Path(d) / "channels" / "discord").mkdir(parents=True)
            (Path(d) / "channels" / "discord" / ".env").write_text("DISCORD_BOT_TOKEN=made-up\n")
            (Path(d) / "channels" / "discord" / "access.json").write_text('{"allowFrom": [], "groups": {"1": {"role": "bot2bot"}}}')
            lib.mkdir()
            body.write_text("hello")
            (lib / "sitecustomize.py").write_text("import os, socket\nsocket.socket.connect = socket.getaddrinfo = lambda *a, **k: os._exit(9)\n")
            (lib / "discord.py").write_text(
                "import types\nclass Client:\n    def __init__(self, **k): pass\n    def event(self, f): return f\n"
                "class Intents:\n    default = staticmethod(lambda: types.SimpleNamespace())\nclass DMChannel: pass\n")
            env = {"PYTHONPATH": str(lib), "CLAUDE_CONFIG_DIR": d}
            for file, lead in (("src/discord-bridge.py", ["send", "123"]), ("src/discord-bridge.py", ["edit", "123", "456"]),
                               ("skills/bot2bot-post/post.py", ["done"])):
                with self.subTest(file=file, lead=lead):
                    done = self.run_file(SRC.parent / file, [*lead, "--body-file", str(body), TOKEN, MESSAGE], d, **env)
                    self.assertEqual((done.returncode, "drop the words after its path" in done.stderr), (1, True), done.stderr)
                    self.assertEqual(self.run_file(SRC.parent / file, [*lead, "--body-file", str(body)], d, **env).returncode, 9,
                                     "without the extra words it goes on to send")
            self.assertEqual(self.run_file(SRC.parent / "skills/bot2bot-post/post.py", [TOKEN, MESSAGE], d, **env).returncode, 1)

    def test_a_peer_nobody_knows_is_not_repeated(self):
        spec = importlib.util.spec_from_file_location("post_quiet", SRC.parent / "skills" / "bot2bot-post" / "post.py")
        post = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(post)
        with self.assertRaises(SystemExit) as refused:
            post.resolve_to_target(TOKEN)
        self.assertNotIn(TOKEN, str(refused.exception))
        with mock.patch.multiple(post, load_token=lambda: "t", load_access=lambda: {"groups": {"1": {"role": "bot2bot"}}}, get_self_id=lambda t: "5"), \
                mock.patch.object(sys, "argv", ["post.py", "done", "hi", "--to", "7777123"]), self.assertRaises(SystemExit) as refused:
            post.main()
        self.assertIn("not a member", str(refused.exception))
        self.assertNotIn("7777123", str(refused.exception))

    def test_later_refusals_do_not_repeat_the_line_either(self):
        """Past the parser: a file that is not there, an id nobody has, a server that is not there or that says no."""
        lines = [("activity_bus.py", ["transition", "RUNNING", "--task-file", TOKEN], 0), ("activity_bus.py", ["transition", "RUNNING", "--task-id", f"~{TOKEN}"], 2),
                 ("activity_bus.py", ["stop-requested", "--task-id", f"~{TOKEN}"], 2), ("activity_bus.py", ["event", f"no/{TOKEN}\x7f/x", "tool", "--session", "s", "--seq", "1"], 0),
                 ("owner_notice.py", ["--key", TOKEN, "--message", MESSAGE], 3), ("owner_notice.py", ["--key", TOKEN, "--ack"], 3),
                 ("pending_questions_reader.py", ["answered", "--task-file", TOKEN], 1),
                 ("pending_questions_reader.py", ["resolve", TOKEN], 1), ("pending_questions_reader.py", ["resolve", TOKEN, "--store-adapter", MESSAGE], 1),
                 ("pending_questions_reader.py", ["ack", TOKEN, "--token", MESSAGE], 1), ("pending_questions_reader.py", ["ack", TOKEN, "--acted"], 1),
                 ("pending_questions_reader.py", ["status", TOKEN], None), ("pending_questions_reader.py", ["status", TOKEN, "--json"], None),
                 ("pending_questions_reader.py", ["verify", "--question-id", TOKEN], 1), ("pending_questions_reader.py", ["verify", "--question-id", TOKEN, "--json"], 1),
                 ("pending_questions_reader.py", ["clicks", "--store-adapter", TOKEN], 1), ("pending_questions_reader.py", ["list", "--store-adapter", TOKEN], 0),
                 ("pending_questions_reader.py", ["count", "--store-adapter", TOKEN], 0),
                 ("delivery/pane_gate.py", ["deliver", TOKEN, MESSAGE, "--runtime", "claude", "--socket", f"/nowhere/{TOKEN}"], None),
                 ("runtime-cli/sutando-runtime.py", ["task", "status", TOKEN], 1), ("runtime-cli/sutando-runtime.py", ["task", "submit", MESSAGE], 1),
                 ("runtime-cli/sutando-runtime.py", ["instance", "start", TOKEN], 1), ("runtime-cli/sutando-runtime.py", ["instance", "attach", TOKEN], 1),
                 ("runtime-cli/sutando-runtime.py", ["instance", "open", TOKEN], 1),
                 ("runtime-cli/sutando-runtime.py", ["approval", "request", "--action", "a", "--input", TOKEN], 1),
                 ("../skills/secret-vault/secret-vault.py", ["set", f"{TOKEN} {MESSAGE}"], 1), ("../skills/secret-vault/secret-vault.py", ["delete", TOKEN], 1),
                 ("../skills/secret-vault/secret-vault.py", ["set", "K", TOKEN], 1), ("../skills/secret-vault/secret-vault.py", ["env", "--", TOKEN], 127)]
        with tempfile.TemporaryDirectory() as d:
            for name, words, rc in lines:
                with self.subTest(file=name, words=words):
                    done = self.run_file(SRC / name, words, d, XDG_RUNTIME_DIR=d)
                    self.assertTrue(done.returncode == rc if rc is not None else done.returncode not in (0, 64, 2) or "status" in words,
                                    (done.returncode, (done.stdout + done.stderr)[-400:]))

    def test_the_vault_does_not_repeat_a_name_it_does_not_have(self):
        spec = importlib.util.spec_from_file_location("vault_quiet", SRC.parent / "skills" / "secret-vault" / "secret-vault.py")
        vault = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(vault)
        missing = mock.Mock(side_effect=lambda key: (_ for _ in ()).throw(KeyError(f"vault: key '{key}' not found in Keychain")))
        for call, want in ((lambda: vault.cmd_get(TOKEN), "not found"), (lambda: vault.cmd_env([TOKEN], ["true"]), "key 1 of 1 not found")):
            err = io.StringIO()
            with mock.patch.object(vault, "get_vault_key", missing), contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ended:
                call()
            self.assertEqual((ended.exception.code, want in err.getvalue(), TOKEN in err.getvalue()), (1, True, False), err.getvalue())

    def test_the_reviewer_notice_does_not_repeat_what_it_refuses(self):
        script = SRC.parent / "skills" / "collaboration-intelligence" / "scripts" / "notify_reviewers.py"
        with tempfile.TemporaryDirectory() as d:
            roster = Path(d) / "roster.json"
            roster.write_text("{}")
            for words, rc in ((["--reviewers", "a", "--message", "x", MESSAGE], 2), (["--reviewers", TOKEN, "--message", MESSAGE, "--repo", TOKEN], 7),
                              (["--reviewers", "a", "--message", MESSAGE, "--task", TOKEN], 7), (["--reviewers", "a", "--message", MESSAGE, "--pr", TOKEN], 7),
                              (["--reviewers", f"a,{TOKEN}", "--message", MESSAGE], 2), (["--reviewers", f"a,{TOKEN}", "--message", MESSAGE, "--send", "--no-repo", "x"], 2)):
                with self.subTest(words=words):
                    self.assertEqual(self.run_file(script, words, d, SUTANDO_SCI_ROSTER=str(roster)).returncode, rc)

    def test_what_another_layer_worded_loses_the_typed_words_only(self):
        said = quiet_args.unsaid(f"no '{TOKEN}' in {{\"a\": \"say \\\"x\\\"\"}}; token stays", TOKEN, 'say "x"', None, "", "to")
        self.assertEqual(said, 'no \'(what was given)\' in {"a": "(what was given)"}; token stays')
        word, out = "Secret/Word 7", quiet_args.UNSAID
        for shape, text, want in (
                ("plain", f"no {word} here", f"no {out} here"), ("in quotes", f"no '{word}'", f"no '{out}'"),
                ("in JSON", json.dumps({"id": word}), json.dumps({"id": out})), ("at the start", f"{word}: unknown", f"{out}: unknown"),
                ("in a path", f"/tmp/{word}/x", f"/tmp/{out}/x"), ("twice", f"{word} and {word}", f"{out} and {out}"),
                ("in shell quotes", f"sh -c '\\''{word}'\\''", f"sh -c '\\''{out}'\\''"), ("glued before", f"id-x{word}", f"id-x{out}"),
                ("an underscore after", f"{word}_backup", f"{out}_backup"), ("a letter after", f"{word}s", f"{out}s"),
                ("capitals", word.upper(), out), ("small letters", word.lower(), out),
                ("percent-coded", "a=Secret%2FWord%207&b=Secret%2fWord+7&c=Secret/Word%207", f"a={out}&b={out}&c={out}"),
                ("cut", word[:8], word[:8])):
            with self.subTest(shape):
                self.assertEqual(quiet_args.unsaid(text, word), want)
        self.assertEqual(quiet_args.unsaid("the tokens, a Token, token_1, token.", "token"), f"the tokens, a Token, token_1, {out}.", "a short word")
        self.assertEqual(quiet_args.unsaid("what was given", "what was given", "given"), out, "what is put in is not looked at again")
        self.assertEqual(quiet_args.unsaid("as it is"), "as it is")
        self.assertEqual(quiet_args.why(FileNotFoundError(2, "No such file or directory", TOKEN)), "FileNotFoundError: No such file or directory")
        self.assertEqual(quiet_args.why(ValueError(TOKEN)), "ValueError")

    def test_json_keeps_its_keys_and_code_words(self):
        out = {"ok": False, "state": "error", "refusals": ["error: refused is not known", 3, None], "room": "ok", "n": 1,
               "deep": [{"error": {"status": "no refusals here"}, "verdict": "refused"}], "text": ("refused",)}
        given = ("ok", "error", "refusals", "refused", "status", "state", "verdict")
        put = quiet_args.UNSAID
        self.assertEqual(json.loads(json.dumps(quiet_args.unsaid_fields(out, ("refusals", "room", "error"), *given))),
                         {"ok": False, "state": "error", "refusals": [f"{put}: {put} is not known", 3, None], "room": put, "n": 1,
                          "deep": [{"error": {"status": f"no {put} here"}, "verdict": "refused"}], "text": ["refused"]})
        self.assertEqual(out["room"], "ok", "a copy")
        self.assertEqual(quiet_args.unsaid_fields("ok", ("ok",), "ok"), "ok")

    def test_the_real_commands_json_is_whole_when_a_word_equals_one_of_its_own(self):
        put = quiet_args.UNSAID
        reader, runtime = SRC / "pending_questions_reader.py", SRC / "runtime-cli" / "sutando-runtime.py"
        with tempfile.TemporaryDirectory() as d:
            for word in ("ok", "refusals", "receipt", "error", "status", "refused", "exit", "not_found", "manual"):
                with self.subTest(word=word):
                    def ran(file, *words, code=1):
                        done = subprocess.run([sys.executable, str(file), *words], cwd=d, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
                                              env=isolated_child_env(HOME=d, SUTANDO_WORKSPACE=d, SUTANDO_TEST_MODE="1", XDG_RUNTIME_DIR=d))
                        self.assertEqual(done.returncode, code, done.stderr)
                        return json.loads(done.stdout or done.stderr)
                    self.assertEqual(ran(reader, "verify", "--question-id", word, "--room", word, "--json"),
                                     {"ok": False, "room": put, "receipt": None, "refusals": [
                                         "the platform's record could not be read (no gateway credential is configured for this room; nothing was sent)"]})
                    plain = ran(reader, "status", "ask-nobody-has", "--json", code=2)
                    self.assertEqual((plain["verdict"], plain["query"], plain["ask_id"]), ("not_verified", put, put))
                    self.assertEqual(ran(reader, "status", word, "--json", code=plain["exit"]), plain)
                    self.assertEqual(ran(runtime, "instance", "start", word), {"ok": False, "error": f"not_registered: no manifest for '{put}'"})
                    self.assertEqual(ran(runtime, "instance", "attach", word), {"ok": False, "error": f"not_registered: no manifest for '{put}'"})
                    self.assertEqual({k: v for k, v in ran(runtime, "instance", "open", word).items() if k in ("ok", "opened", "command")},
                                     {"ok": False, "opened": "manual", "command": f"sutando attach {put}"})
                    self.assertEqual(list(ran(runtime, "task", "status", word)), ["error"])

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
        self.assertNotIn("argparse", (SRC.parent / "skills/collaboration-intelligence/scripts/notify_reviewers.py").read_text())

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
