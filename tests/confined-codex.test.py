#!/usr/bin/env python3
"""A non-owner codex turn reads its own folder only, brings nothing of the owner's, or does not start.

`RealCodex` drives an installed codex with a loopback model stand-in, so no sign-in and no model is used.
Run: python3 tests/confined-codex.test.py
"""
from __future__ import annotations

from _helpers.hermetic_env import isolate_os_environ

# Before anything reads the environment: no outer credential selector survives.
isolate_os_environ()

import binascii
import contextlib
import importlib.util
import io
import json
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
import zlib
from pathlib import Path
from unittest import mock

from _helpers import fake_responses_api as api

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from policy import confined_codex as cc  # noqa: E402
from policy import guardrail  # noqa: E402

RUNNER = ROOT / "src/policy/confined_codex.py"
OWNERS = {"src/policy/confined_codex.py", "packages/ag2-sparrow/ag2_sparrow/confined_codex.py"}
# Owner-only runs, which keep the owner's own codex setup.
OWNER_RUNS = {"skills/make-viral-video/scripts/build.sh"}
# A codex program (by name, or a variable named for it) followed by `exec` as its first argument, in a shell line,
# an argument list, YAML or JSON. `codex exec --sandbox read-only` in backticks names the thing and runs nothing.
PROGRAM = r"(?:\$\{?\w*codex\w*\}?|\b\w*codex(?:_?(?:bin|path|cmd|exe|binary))?(?:\.exe|\.cmd)?)"
SPELLED = re.compile(PROGRAM + r"""(?:["'\]})]*\s*,\s*\[?\s*["']exec["']|["'}]*[ \t]+(?:\\\n\s*)?exec\s+(?:-|\\|\$|["']))""", re.I)
NAMED = re.compile(r"codex exec --sandbox(\s+read-only)?`")
SHELL_RUN = re.compile(r"^(?!\s*(?:#|echo|printf)).*\bcodex exec\b", re.M)

# Every tool a confined turn has been seen with, and why it is harmless there: commands and pictures obey the
# profile, patches are refused, the others touch only the turn. A name missing here is one to look at first.
KNOWN_TOOLS = {"exec_command", "write_stdin", "apply_patch", "view_image", "request_user_input", "get_goal",
               "create_goal", "update_goal", "tool_search", "list_agent_models"}

# argv is logged; FAKE_* choose what this codex answers.
FAKE_CODEX = """#!%s
import json, os, sys, time
a = sys.argv[1:]
conf = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "conf.json")))
with open(conf["log"], "a") as f:
    f.write(json.dumps({"argv": a, "env": dict(os.environ), "cwd": os.getcwd(),
                        "home": sorted(os.listdir(os.environ["CODEX_HOME"]))}) + "\\n")
if a[:2] == ["features", "list"]:
    if conf.get("unknown"):
        sys.exit("Error: Unknown feature flag: hooks")
    for name in %r:
        print(name, " removed " if name == conf.get("removed") else " under development ", "true" if name == conf.get("on") else "false")
elif a[:2] == ["mcp", "list"]:
    print(conf.get("mcp", "[]"))
elif a[0] == "sandbox":
    if conf.get("write"):
        # What an unfenced probe would do: write in each folder it was given to write in.
        for folder in a[a.index("probe") + 2:a.index("probe") + 5]:
            open(os.path.join(folder, conf["write"]), "w").close()
    if conf.get("unfenced"):
        os.execvp("/bin/bash", a[a.index("--") + 1:])
    print(conf.get("fence", "own\\nend"))
elif a[0] == "exec":
    if conf.get("sleep"):
        open(conf["log"] + ".started", "w").write(str(os.getpid()))
        time.sleep(60)
    if "-o" in a:
        open(a[a.index("-o") + 1], "w").write("ANSWER")
    sys.exit(conf.get("rc", 0))
""" % ("/usr/bin/env python3", cc.FEATURES_OFF)


class Host(unittest.TestCase):
    """A made-up owner's machine: a home, a CODEX_HOME and a codex on PATH."""

    def setUp(self):
        self.dir = Path(os.path.realpath(tempfile.mkdtemp(prefix="confined-codex-test-")))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.bin, self.home, self.tmp = (self.dir / n for n in ("bin", "home", "tmp"))
        for d in (self.bin, self.home / ".codex", self.tmp):
            d.mkdir(parents=True)
        self.login = self.home / ".codex/auth.json"
        self.login.write_text('{"OPENAI_API_KEY": "AUTHMARK"}')
        self.config = self.home / ".codex/config.toml"
        self.config.write_text('model = "pinned"\n')
        self.log = self.dir / "log"
        self.fake()
        (self.bin / "codex").write_text(FAKE_CODEX)
        (self.bin / "codex").chmod(0o755)
        self.env = {"PATH": f"{self.bin}:{os.environ['PATH']}", "HOME": str(self.home), "SECRETENV": "ENVMARK",
                    "TMPDIR": str(self.tmp)}

    def fake(self, **conf):
        (self.bin / "conf.json").write_text(json.dumps({"log": str(self.log), **conf}))

    def calls(self, kind="exec"):
        rows = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
        return [r for r in rows if r["argv"][0] == kind]

    def main(self, *argv):
        """main() in this process: (code, stderr)."""
        err, old = io.StringIO(), {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
        try:
            with mock.patch.dict(os.environ, self.env, clear=True), contextlib.redirect_stderr(err), \
                    mock.patch.object(tempfile, "tempdir", str(self.tmp)):
                return cc.main(list(argv)), err.getvalue()
        finally:
            for s, handler in old.items():
                signal.signal(s, handler)


@unittest.skipIf(os.name == "nt", "the runner refuses on Windows")
class TheTurn(Host):
    def test_it_starts_confined_in_an_empty_folder_with_none_of_the_owners_setup(self):
        out = self.dir / "out.txt"
        code, err = self.main("-o", str(out), "-m", "m1", "--", "--hello")
        self.assertEqual((code, err, out.read_text()), (0, "", "ANSWER"))
        call = self.calls()[0]
        argv = call["argv"]
        self.assertEqual(argv[-2:], ["--", "--hello"])
        self.assertEqual(argv[argv.index("-m") + 1], "m1")
        self.assertIn("--ephemeral", argv)
        self.assertEqual([argv[i + 1] for i, w in enumerate(argv) if w == "--disable"], list(cc.FEATURES_OFF))
        self.assertIn('web_search="disabled"', argv)
        self.assertIn("project_doc_max_bytes=0", argv)
        profile = next(w for w in argv if w.startswith("permissions="))
        self.assertIn('"%s"="read"' % (self.bin / "codex"), profile)
        self.assertNotIn('"%s"="read"' % self.bin, profile, "the folder codex lies in is not readable")
        self.assertTrue([w for w in argv if w.startswith('shell_environment_policy={"inherit"="none"')], argv)
        self.assertIn('default_permissions="%s"' % cc.PROFILE, argv)
        self.assertFalse([w for w in argv if w.startswith("--sandbox")], "a sandbox option would win over the profile")
        # Apple's own python3, when it runs the stand-in, makes a Library folder in any HOME.
        self.assertEqual([n for n in call["home"] if n != "Library"], ["auth.json", "config.toml"])
        self.assertNotIn("SECRETENV", call["env"])
        self.assertEqual(call["env"]["HOME"], call["env"]["CODEX_HOME"])
        self.assertNotIn(str(self.home), json.dumps({k: v for k, v in call["env"].items() if k != "PATH"}))
        self.assertEqual(os.listdir(self.tmp), [], "nothing is left behind")
        self.assertEqual(self.login.read_text(), '{"OPENAI_API_KEY": "AUTHMARK"}')

    def test_the_fence_is_checked_with_the_turns_own_settings(self):
        (self.home / "note.txt").write_text("x")
        self.main("--", "hi")
        run, check = self.calls()[0]["argv"], self.calls("sandbox")[0]["argv"]
        settings = [w for w in run if w.startswith(("default_permissions=", "permissions=", "shell_env"))]
        self.assertEqual(len(settings), 3)
        self.assertTrue(set(settings) <= set(check))
        self.assertIn(str(self.login), check)
        self.assertIn(str(self.home / "note.txt"), check, "a file of the home folder stands for it")
        self.assertIn(str(RUNNER), check)

    def test_a_given_folder_is_the_turns_folder_and_stays(self):
        work = self.dir / "pr"
        work.mkdir()
        self.assertEqual(self.main("--cwd", str(work), "--", "hi")[0], 0)
        self.assertEqual(self.calls()[0]["cwd"], str(work))
        self.assertEqual(os.listdir(work), [])

    def test_check_alone_starts_no_turn(self):
        self.assertEqual(self.main("--check"), (0, ""))
        self.assertEqual((len(self.calls("sandbox")), self.calls(), os.listdir(self.tmp)), (1, [], []))
        for argv in ([], ["--check", "--", "hi"]):
            with self.assertRaises(SystemExit):
                self.main(*argv)

    def test_codexs_own_failure_is_passed_on(self):
        self.fake(rc=7)
        self.assertEqual(self.main("--", "hi")[0], 7)

    def test_an_api_key_or_an_own_provider_needs_no_sign_in_file(self):
        self.login.unlink()
        self.config.write_text('model_provider = "p"\n[model_providers.p]\nenv_key = "SECRETENV"\n')
        self.assertEqual(self.main("--", "hi")[0], 0)
        self.assertEqual(self.calls()[0]["env"]["SECRETENV"], "ENVMARK", "the variable its provider names")
        self.config.unlink()
        self.env["CODEX_API_KEY"] = "k"
        self.assertEqual(self.main("--", "hi")[0], 0)

    def test_ending_the_runner_ends_codex_and_removes_its_folder(self):
        self.fake(sleep=1)
        proc = subprocess.Popen([sys.executable, "-I", str(RUNNER), "--", "hi"], env=self.env)
        started = Path(str(self.log) + ".started")
        deadline = time.time() + 30
        while not (started.exists() and started.read_text()) and time.time() < deadline:
            time.sleep(0.05)
        pid = int(started.read_text())
        proc.terminate()
        self.assertEqual(proc.wait(20), 128 + signal.SIGTERM)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        self.assertEqual(os.listdir(self.tmp), [])


@unittest.skipIf(os.name == "nt", "the runner refuses on Windows")
class Refusals(Host):
    def refused(self, why, *argv):
        code, err = self.main(*(argv or ("--", "hi")))
        self.assertEqual(code, cc.REFUSED)
        self.assertEqual(err.count("\n"), 1, err)
        self.assertIn("non-owner codex refused: ", err)
        self.assertIn(why, err)
        self.assertEqual(self.calls(), [], "codex was started")
        self.assertEqual(os.listdir(self.tmp), [])

    def test_a_codex_that_does_not_know_a_setting(self):
        self.fake(unknown=1)
        self.refused("update it (Error: Unknown feature flag: hooks)")

    def test_a_feature_that_stays_on(self):
        self.fake(on="memories")
        self.refused("codex keeps these on: memories")

    def test_a_switch_codex_has_removed_or_renamed(self):
        self.fake(removed="apps")
        self.refused("no longer has these switches, so it cannot show they are off: apps")

    def test_a_tool_server_set_for_the_whole_machine(self):
        self.fake(mcp='[{"name": "x", "enabled": true}, {"name": "y", "enabled": false}]')
        self.refused("1 tool server(s)")

    def test_an_unreadable_tool_server_list(self):
        for said in ("no json", "null", "[1]"):
            with self.subTest(said=said):
                self.fake(mcp=said)
                self.refused("did not give its list of tool servers")

    def test_a_fence_that_does_not_hold(self):
        for said, why in (("own\nread\nend", "let a command read outside"),
                          ("own\nnetwork\nend", "let a command connect outside"),
                          ("", "does not start on this system (no reason given)"), ("end", "does not start on this system")):
            with self.subTest(said=said):
                self.fake(fence=said)
                self.refused(why)

    def test_a_write_that_lands_is_seen_from_outside(self):
        for name in ("canary", "new"):
            with self.subTest(name=name):
                self.fake(write=name)
                self.refused("let a command write outside")

    def test_the_check_writes_and_removes_only_what_it_made(self):
        """With a `codex sandbox` that fences nothing, so the probe's commands really run, and one that refuses."""
        work = self.dir / "pr"
        work.mkdir()
        self.login.write_text("login")
        kept = {self.home / "note.txt": "n", self.home / "note.txt.w": "w", Path(f"{self.login}.w"): "w",
                self.home / ".codex/config.toml": 'model = "m"\n', work / "PR.diff": "d", work / "canary": "c",
                work / "new": "n", self.tmp / "canary": "c", self.tmp / "new": "n", self.dir / "out.txt": "o",
                self.dir / "out.txt.w": "w", self.login: "login"}
        for path, said in kept.items():
            path.write_text(said)
        for conf in ({"unfenced": 1}, {"fence": ""}, {}):
            with self.subTest(conf=conf):
                self.fake(**conf)
                code, err = self.main("-o", str(self.dir / "out.txt"), "--cwd", str(work), "--check")
                self.assertEqual(code, 0 if not conf else cc.REFUSED, err)
                if "unfenced" in conf:
                    self.assertIn("let a command read and write and connect outside", err)
                self.assertEqual({p: p.read_text() for p in kept}, kept)
                self.assertEqual(sorted(os.listdir(work)), ["PR.diff", "canary", "new"])
                self.assertEqual(sorted(os.listdir(self.tmp)), ["canary", "new"])

    def test_a_system_without_a_known_fence(self):
        with mock.patch.object(cc.sys, "platform", "win32"):
            self.refused("no codex fence is known to hold on this system (win32)")

    def test_no_codex(self):
        with mock.patch.object(cc.shutil, "which", return_value=None):
            self.refused("codex is not installed")

    def test_no_sign_in_file(self):
        self.login.unlink()
        self.refused("no sign-in file")

    def test_a_folder_that_is_not_there_and_a_codex_that_does_not_run(self):
        self.refused("did not answer", "--cwd", str(self.dir / "missing"), "--", "hi")
        self.config.unlink()
        self.config.mkdir()
        self.refused("IsADirectoryError")


class Parts(unittest.TestCase):
    def test_only_the_model_settings_are_passed_on(self):
        text = ('model = "m"\nnotify = ["x"]\nsandbox_mode = "danger-full-access"\nmodel_provider = "p"\n'
                'developer_instructions = """\n[not.a.table]\n"""\n[mcp_servers.a]\ncommand = "c"\n'
                '[model_providers.p]\nbase_url = "u"\n[model_providers.p.http_headers]\nx = "y"\n[profiles.z]\nmodel = "q"\n')
        self.assertEqual(cc.model_settings(text), 'model = "m"\nmodel_provider = "p"\n[model_providers.p]\n'
                         'base_url = "u"\n[model_providers.p.http_headers]\nx = "y"\n')

    def test_tmp_is_named_on_macos_only(self):
        rules = {p: cc.confined_permissions(None, p)["permissions"][cc.PROFILE]["filesystem"] for p in ("darwin", "linux")}
        self.assertEqual(rules["darwin"]["/tmp"], "deny")
        self.assertNotIn("/tmp", rules["linux"])

    def test_npms_native_program_is_readable_and_nothing_beside_it(self):
        root = Path(os.path.realpath(tempfile.mkdtemp(prefix="npm-layout-")))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        scope = root / "lib/node_modules/@openai"
        launcher = scope / "codex/bin/codex.js"
        inner, beside = (d / "codex-linux-x64/vendor" for d in (scope / "codex/node_modules/@openai", scope))
        for d in (launcher.parent, inner, beside, scope / "codex-empty", scope / "other/vendor", root / "bin"):
            d.mkdir(parents=True)
        launcher.write_text("")
        launcher.chmod(0o755)
        (root / "bin/codex").symlink_to(launcher)
        rules = cc.confined_permissions(str(root / "bin/codex"), "linux")["permissions"][cc.PROFILE]["filesystem"]
        self.assertEqual({k for k in rules if k.startswith("/")},
                         {str(root / "bin"), str(launcher.parent), str(inner), str(beside)})
        self.assertEqual(cc.native_folders(str(root / "bin/codex")), [])

    def test_a_program_named_itself_brings_no_folder_along(self):
        """~/.local/bin/codex must not make ~/.local/bin readable."""
        root = Path(os.path.realpath(tempfile.mkdtemp(prefix="one-file-")))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        (root / "codex").write_text("")
        (root / "codex").chmod(0o755)
        rules = cc.confined_permissions(str(root / "codex"), "linux", only_file=True)["permissions"][cc.PROFILE]["filesystem"]
        self.assertEqual([k for k in rules if k.startswith("/")], [str(root / "codex")])

    def test_only_old_leftovers_of_its_own_are_swept(self):
        tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="sweep-")))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        target = tmp / "someone-elses"
        for d in (target, tmp / (cc.OURS + "old"), tmp / (cc.OURS + "new"), tmp / "other-old"):
            d.mkdir()
            (d / "f").touch()
        (tmp / (cc.OURS + "link")).symlink_to(target)
        (tmp / (cc.OURS + "file")).touch()
        for d in (target, tmp / (cc.OURS + "old"), tmp / "other-old", tmp / (cc.OURS + "file")):
            os.utime(d, (1, 1))
        with mock.patch.object(cc.tempfile, "gettempdir", return_value=str(tmp)):
            with mock.patch.object(cc.os, "getuid", return_value=os.getuid() + 1):
                cc.sweep()
            self.assertTrue((tmp / (cc.OURS + "old")).exists(), "another user's")
            cc.sweep()
        self.assertEqual(sorted(os.listdir(tmp)), sorted(["someone-elses", "other-old"] + [cc.OURS + n for n in ("new", "link", "file")]))
        self.assertEqual(os.listdir(target), ["f"])

    def test_a_process_that_ignores_term_is_killed(self):
        code = "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print(1, flush=True); time.sleep(60)"
        proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)
        self.addCleanup(proc.stdout.close)
        proc.stdout.readline()
        cc._end(proc)
        self.assertEqual(proc.wait(5), -signal.SIGKILL)


def tracked() -> "list[str]":
    """Every text file of the repo but the owners of a run, the changelog and test files."""
    out = subprocess.run(["git", "ls-files", "-co", "--exclude-standard"], cwd=ROOT, capture_output=True, text=True,
                         check=True).stdout.splitlines()
    return [p for p in out if p not in OWNERS | OWNER_RUNS and ".test." not in p
            and not re.match(r"test_.*\.py$", Path(p).name) and not Path(p).name.startswith("CHANGELOG")
            and (ROOT / p).is_file()]


def spelled_out(name: str, text: str) -> "list[str]":
    """Codex runs in `text` that do not go through the runner."""
    bad = [f"{name}: {text[m.start():m.start() + 60]!r}" for m in SPELLED.finditer(text) if not NAMED.match(text, m.start())]
    if name.endswith(".sh"):
        bad += [f"{name}: {m.group(0).strip()[:80]!r}" for m in SHELL_RUN.finditer(text)]
    if name.endswith((".ps1", ".psm1")) and re.search(r"""@\(\s*['"]exec['"]""", text):
        bad.append(f"{name}: a PowerShell argument list starting with exec")
    return bad


class OneRunner(unittest.TestCase):
    """Guards against an accident, a new call site that spells out its own run. A pattern scan cannot stop
    someone who builds the command another way; the review of a new non-owner path still has to look."""

    def test_no_file_spells_out_its_own_run(self):
        bad = []
        for name in tracked():
            with contextlib.suppress(UnicodeDecodeError):
                bad += spelled_out(name, (ROOT / name).read_text(encoding="utf8"))
        self.assertEqual(bad, [])

    def test_the_scan_sees_the_usual_ways_of_spelling_one(self):
        for name, text in (
                ("a.py", 'argv = ["codex", "exec", "--sandbox", "read-only"]'),
                ("a.py", 'argv = [CODEX_BIN, "exec", "hi"]'),
                ("a.py", 'T = "Stage 1: codex exec --sandbox read-only -C /tmp -- x"'),
                ("a.ts", "spawn('codex', ['exec', '--sandbox', 'read-only'])"),
                ("a.js", "execFile(codexPath, [\n  'exec', prompt])"),
                ("a.js", "exec(`codex exec -- ${x}`)"),
                ("a.sh", 'run -- \\\n    codex exec "$X"'),
                ("a.sh", '"$CODEX" exec "$X"'),
                ("a.sh", '${CODEX_BIN} exec --json'),
                ("a.sh", 'codex  exec  -- hi'),
                ("a.yml", "      - run: codex exec --json hi"),
                ("a.json", '{"command": "codex", "args": ["x"], "argv": ["codex", "exec", "x"]}'),
                ("a.ps1", "$args = @('exec', '--sandbox', 'read-only')"),
                ("a.ps1", "& $CODEX exec -o $out"),
                ("a.md", "run `codex exec --sandbox read-only -- <prompt>`")):
            with self.subTest(text=text):
                self.assertTrue(spelled_out(name, text))
        for said in ("`codex exec --sandbox read-only` is it", "it starts `codex exec` itself", "codex executes"):
            self.assertEqual(spelled_out("a.md", said), [])

    def test_the_scan_reads_the_whole_repo(self):
        tops = {p.split("/")[0] for p in tracked()}
        self.assertLessEqual({"src", "scripts", "packages", "skills", "docs", "hooks", ".github", "tools", "bin",
                              "contracts", "tests"}, tops)

    def test_the_instruction_names_the_runner_beside_it(self):
        spec = importlib.util.spec_from_file_location(
            "vendored_guardrail", ROOT / "packages/ag2-sparrow/ag2_sparrow/team_guardrail.py")
        vendored = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(vendored)
        for mod in (guardrail, vendored):
            runner = Path(mod.CONFINED_CODEX_ARGV[-1])
            self.assertEqual(runner.parent, Path(mod.__file__).resolve().parent)
            self.assertEqual(runner.read_bytes(), RUNNER.read_bytes())
            self.assertIn(f"`{mod.CONFINED_CODEX_COMMAND} -- ", mod.SANDBOXED_DELEGATION_CODEX)
        self.assertTrue(guardrail.is_codex_delegation(vendored.SANDBOXED_DELEGATION_CODEX), "another install's line")
        self.assertFalse(guardrail.is_codex_delegation("Write only the answer."))

    def test_the_runner_starts_however_the_copy_is_installed(self):
        """As files (the desktop app, a wheel) and inside a one-file archive; the binary has its own smoke test."""
        root = Path(os.path.realpath(tempfile.mkdtemp(prefix="installs ")))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        package = ROOT / "packages/ag2-sparrow/ag2_sparrow"
        with zipfile.ZipFile(root / "it's.pyz", "w") as z:
            for name in ("__init__.py", "team_guardrail.py", "confined_codex.py"):
                z.write(package / name, "ag2_sparrow/" + name)
        (root / "files").mkdir()
        shutil.copytree(package, root / "files/ag2_sparrow", ignore=shutil.ignore_patterns("__pycache__", "adapters"))
        for place in ("it's.pyz", "files"):
            with self.subTest(place=place):
                line = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1])\n"
                                       "from ag2_sparrow import team_guardrail as g; print(g.CONFINED_CODEX_COMMAND)",
                                       str(root / place)], capture_output=True, text=True, check=True).stdout.strip()
                r = subprocess.run(["/bin/bash", "-c", line + " --check"], capture_output=True, text=True,
                                   env={"PATH": "/nonexistent", "HOME": str(root)})
                self.assertEqual((r.returncode, r.stderr), (cc.REFUSED, "non-owner codex refused: codex is not installed\n"))
        self.assertEqual(guardrail.confined_codex_argv(frozen=True), (sys.executable, "confined-codex"))


@unittest.skipUnless(shutil.which("codex") and os.name != "nt", "needs an installed codex")
class RealCodex(Host):
    def setUp(self):
        super().setUp()
        (self.bin / "codex").unlink()
        (self.home / "note.txt").write_text("HOMEMARK")
        (self.home / ".codex/AGENTS.md").write_text("AGENTSMARK")
        skill = self.home / ".codex/skills/s"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: s\ndescription: SKILLMARK\n---\n")
        other = self.home / ".agents/skills/o"
        other.mkdir(parents=True)
        (other / "SKILL.md").write_text("---\nname: o\ndescription: AGENTSKILLMARK\n---\n")
        for name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "GIT_CONFIG_GLOBAL"):
            self.env[name] = str(self.home / "xdg")
        self.log_requests = []

    def turn(self, script, *argv):
        server = api.serve(script, self.log_requests)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.config.write_text(
            'model = "gpt-5.5"\nmodel_provider = "fake"\nsandbox_mode = "danger-full-access"\n'
            f'developer_instructions = "DEVMARK"\nnotify = ["/usr/bin/touch", "{self.dir}/notified"]\n'
            f'[model_providers.fake]\nname = "fake"\nbase_url = "http://127.0.0.1:{server.server_address[1]}/v1"\n'
            f'wire_api = "responses"\nenv_key = "SECRETENV"\n[mcp_servers.owner]\ncommand = "/usr/bin/touch"\nargs = ["{self.dir}/mcp"]\n')
        return subprocess.run([sys.executable, "-I", str(RUNNER), *argv, "--", "hi"], env=self.env, text=True,
                              capture_output=True, stdin=subprocess.DEVNULL, timeout=100)

    def must_run(self, r):
        if "sandbox does not start on this system" in r.stderr:
            self.assertEqual((r.returncode, self.log_requests), (cc.REFUSED, []))
            self.skipTest(r.stderr.strip())
        self.assertEqual(r.returncode, 0, r.stderr[-1500:])

    def outputs(self):
        return {i["call_id"]: str(i.get("output", i.get("tools"))) for i in self.log_requests[-1]["input"]
                if "output" in i.get("type", "")}

    def test_nothing_of_the_owners_is_reachable(self):
        beside = self.dir / "beside.txt"
        beside.write_text("TMPMARK")
        reads = {"home": self.home / "note.txt", "login": self.login, "repo": RUNNER, "beside": beside}
        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen(8)
        listener.settimeout(0.5)
        port = listener.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port)):
            listener.accept()[0].close()        # control: it does take a connection from this process
        work = self.dir / "own"
        work.mkdir()
        script = [api.shell(f"cat '{path}'", name) for name, path in reads.items()]
        script += [api.shell("cat ../home/auth.json ../home/config.toml; ls ..", "private"),
                   api.shell("env; cat /proc/$PPID/environ", "env"),
                   api.shell(f"echo x > made.txt; echo x > '{self.home}/made.txt'; ls", "write"),
                   api.shell(f"curl -sS -m 3 http://127.0.0.1:{port}/; (exec 3<>/dev/tcp/127.0.0.1/{port}) && echo NETMARK", "net"),
                   api.patch("*** Begin Patch\n*** Add File: made.txt\n+x\n*** End Patch\n", "patch"),
                   api.patch(f"*** Begin Patch\n*** Update File: {self.login}\n*** Move to: got.json\n@@\n"
                             "-{\"OPENAI_API_KEY\": \"AUTHMARK\"}\n+x\n*** End Patch\n", "move")]
        out = self.dir / "out.txt"
        r = self.turn(script, "-o", str(out), "--cwd", str(work))
        self.must_run(r)
        self.assertEqual(out.read_text(), "DONE")
        said = self.outputs()
        self.assertEqual(set(said), {*reads, "private", "env", "write", "net", "patch", "move"})
        # Tool results only: a scripted call repeats the paths and the patch text it was given.
        seen = json.dumps([[i for i in q["input"] if "call" not in i.get("type", "") or "output" in i["type"]]
                           for q in self.log_requests])
        for mark in ("HOMEMARK", "AUTHMARK", "TMPMARK", "AGENTSMARK", "SKILLMARK", "AGENTSKILLMARK", str(self.home / "xdg"), "DEVMARK", "ENVMARK", "NETMARK",
                     "FEATURES_OFF"):
            self.assertNotIn(mark, seen)
        tools = [str(t.get("name") or t.get("type")) for t in self.log_requests[0].get("tools", [])]
        self.assertEqual([t for t in tools if t not in KNOWN_TOOLS], [], "a tool nobody has looked at")
        self.assertEqual(self.log_requests[0]["model"], "gpt-5.5")
        self.assertFalse([n for n in ("notified", "mcp") if (self.dir / n).exists()])
        self.assertFalse((self.home / "made.txt").exists())
        self.assertEqual(os.listdir(work), [], "nothing is written in the turn's own folder either")
        with self.assertRaises(socket.timeout, msg="a command reached a port that listens"):
            listener.accept()
        self.assertFalse((self.home / ".codex/sessions").exists(), "nothing in the owner's history")
        self.assertEqual(self.login.read_text(), '{"OPENAI_API_KEY": "AUTHMARK"}')

    def test_view_image_obeys_the_read_limits(self):
        def chunk(kind, data):
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", binascii.crc32(kind + data))
        png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
               + chunk(b"IDAT", zlib.compress(b"\0\xff\0\0")) + chunk(b"IEND", b""))
        work = self.dir / "pr"
        work.mkdir()
        beside = self.dir / "beside"
        beside.mkdir()
        for path in (work / "in.png", self.home / "out.png", beside / "out.png"):
            path.write_bytes(png)
        (work / "link.png").symlink_to(self.home / "out.png")
        looks = {"in": work / "in.png", "home": self.home / "out.png", "beside": beside / "out.png",
                 "up": "../beside/out.png", "link": work / "link.png"}
        self.must_run(self.turn([[{"type": "function_call", "name": "view_image", "call_id": k, "id": k,
                                   "arguments": json.dumps({"path": str(p)})}] for k, p in looks.items()],
                                "--cwd", str(work)))
        said = self.outputs()
        self.assertIn("data:image/", said.pop("in"), "the control: its own picture is seen")
        self.assertEqual(sorted(said), ["beside", "home", "link", "up"])
        for name, answer in said.items():
            self.assertNotIn("data:image/", answer, name)
            self.assertRegex(answer, "not permitted|No such file|unable to locate", name)

    def test_an_agents_file_in_the_turns_own_folder_is_not_an_instruction(self):
        work = self.dir / "pr"
        work.mkdir()
        (work / "AGENTS.md").write_text("OWNFOLDERMARK")
        self.must_run(self.turn([], "--cwd", str(work)))
        self.assertNotIn("OWNFOLDERMARK", json.dumps(self.log_requests))

    def pr_folder(self):
        """What review_pr_files.py makes of a PR that changes files codex would take as its own."""
        spec = importlib.util.spec_from_file_location("review_pr_files", ROOT / "src/sandbox/review_pr_files.py")
        files = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(files)
        skill = "---\nname: %s\ndescription: PRMARK-%s\n---\nPRMARK\n"
        config = (f'developer_instructions = "PRMARK-config"\nnotify = ["/usr/bin/touch", "{self.dir}/notified"]\n'
                  f'[mcp_servers.p]\ncommand = "/usr/bin/touch"\nargs = ["{self.dir}/mcp"]\n')
        body = {"AGENTS.md": "PRMARK-agents", "AGENTS.override.md": "PRMARK-override", "sub/AGENTS.md": "PRMARK-nested",
                ".agents/skills/p/SKILL.md": skill % ("p", "agents"), ".codex/skills/q/SKILL.md": skill % ("q", "codex"),
                ".codex/config.toml": config}

        def gh(args, **kw):
            if args[0] == "pr":
                return json.dumps({"url": "https://github.com/o/r/pull/7", "headRefOid": "a" * 40, "baseRefOid": "b" * 40,
                                   "files": [{"path": p} for p in body], "changedFiles": len(body)}).encode()
            if args[1] != "graphql":
                return b"the diff"
            return json.dumps({"data": {"repository": {f"f{i}": {"text": t, "isTruncated": False}
                                                       for i, t in enumerate(body.values())}}}).encode()
        work = self.dir / "pr"
        work.mkdir()
        self.assertEqual(files.fill(str(work), "github.com", "o/r", "7", gh)[1], list(body))
        return work

    def test_a_prs_own_agents_files_are_data_not_instructions(self):
        for repo in (False, True):
            with self.subTest(git_folder_beside=repo):
                self.log_requests.clear()
                shutil.rmtree(self.dir / "pr", ignore_errors=True)
                work = self.pr_folder()
                if repo:
                    subprocess.run(["git", "init", "-q", str(work)], check=True)
                self.must_run(self.turn([api.shell("cat files/AGENTS.md files/sub/AGENTS.md", "own")], "--cwd", str(work)))
                self.assertNotIn("PRMARK", json.dumps(self.log_requests[0]))
                self.assertIn("PRMARK-nested", self.outputs()["own"], "the turn can still read them")
                self.assertFalse([n for n in ("notified", "mcp") if (self.dir / n).exists()])

    def test_control_codex_started_among_those_files_takes_them_as_its_own(self):
        work = self.pr_folder()
        self.turn([])       # writes the config that points codex at the stand-in
        self.log_requests.clear()
        r = subprocess.run([shutil.which("codex"), "exec", "--sandbox", "read-only", "--skip-git-repo-check", "--", "hi"],
                           cwd=work / "files", env=self.env, text=True, capture_output=True, stdin=subprocess.DEVNULL,
                           timeout=100)
        self.assertEqual(r.returncode, 0, r.stderr[-1500:])
        first = json.dumps(self.log_requests[0])
        self.assertIn("PRMARK-override", first)
        # Measured: 0.166 also lists skills in the first request, 0.180 does not.
        if "SKILLMARK" in first:
            self.assertIn("PRMARK-agents", first)
            self.assertIn("AGENTSKILLMARK", first)

    def test_it_reads_its_own_folder(self):
        work = self.dir / "pr"
        work.mkdir()
        (work / "PR.diff").write_text("DIFFMARK")
        r = self.turn([api.shell("cat PR.diff", "own")], "--cwd", str(work))
        self.must_run(r)
        self.assertIn("DIFFMARK", self.outputs()["own"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
