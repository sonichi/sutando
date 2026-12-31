"""Skill, hook and helper scripts load where Python has no fcntl, and their locks exclude another process.

On Windows this is the real thing; elsewhere fcntl is hidden and msvcrt answers from a stand-in.
"""
import errno
import importlib.util
import json
import multiprocessing
import os
import shlex
import signal
import subprocess  # before msvcrt is imitated: it picks its half by it
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from _helpers.hermetic_env import isolate_os_environ

isolate_os_environ()
REPO = Path(__file__).resolve().parents[1]
WINDOWS = sys.platform == "win32"
FCNTL_NAME = (
    "hooks/human-action-bridge.py", "scripts/skill-read-receipt.py",
    "skills/commons-app-builder/scripts/build_request.py", "skills/connect-apps/hooks/connect-precheck.py",
    "skills/connect-apps/scripts/connectors.py", "skills/learning-window/scripts/dispatch_collection.py",
    "skills/learning-window/scripts/pending_candidates.py", "skills/learning-window/scripts/window_state.py",
    "skills/observe/observe_policy.py", "skills/pr-shepherd-contract/scripts/shepherd_github.py",
    "skills/tutorial/scripts/getting_started.py",
)
OWN_LOCK = {"skills/pr-watch/scripts/pr_watch.py": ("lock_file(fh, blocking=False)", "unlock_file(fh)"),
            "skills/skill-usage-report/usage_lock.py": ("_try_lock(fh.fileno())", "_unlock(fh.fileno())")}


def _msvcrt():
    """What Windows' msvcrt.locking answers: a byte range has one holder per open file."""
    held = set()

    def locking(fd, mode, count):
        key = os.fstat(fd).st_ino
        if mode == 0:
            held.remove(key)
        elif key in held:
            raise PermissionError(errno.EACCES, "Permission denied")
        else:
            held.add(key)
    return types.SimpleNamespace(locking=locking, LK_UNLCK=0, LK_LOCK=1, LK_NBLCK=2)


def _load(rel, home, lock="", unlock="", then=""):
    """In a process of its own: the script loads without fcntl, its lock has one holder, `then` holds."""
    os.chdir(REPO)
    os.environ.update(HOME=home, USERPROFILE=home, SUTANDO_WORKSPACE_DIR=home)
    if not WINDOWS:
        sys.modules["fcntl"], sys.modules["msvcrt"] = None, _msvcrt()
    sys.modules.pop("file_lock", None)
    sys.path.insert(0, os.path.dirname(os.path.abspath(rel)))
    spec = importlib.util.spec_from_file_location("under_test", rel)
    m = importlib.util.module_from_spec(spec)
    sys.modules["under_test"] = m
    spec.loader.exec_module(m)

    def run(code, stream=None):
        exec(code, {**vars(m), "fh": stream, "signal": signal})

    if lock:
        path = os.path.join(home, "lock")
        with open(path, "a+b") as fh, open(path, "a+b") as second:
            run(lock, fh)
            try:
                run(lock, second)
            except OSError as exc:
                assert exc.errno in (errno.EACCES, errno.EAGAIN), exc
            else:
                raise AssertionError("two holders at once")
            run(unlock, fh)
            run(lock, second)
            run(unlock, second)
    if then:
        run(then)


class SkillScripts(unittest.TestCase):
    def load(self, *args, **kwargs):
        # multiprocessing, not subprocess: the coverage gate follows it.
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            child = multiprocessing.get_context("spawn").Process(target=_load, args=(args[0], tmp, *args[1:]), kwargs=kwargs)
            child.start()
            child.join(120)
            if child.exitcode is None:
                child.kill()
                child.join()
            return child.exitcode

    def test_each_script_loads_and_its_lock_has_one_holder(self):
        flock = ("fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)", "fcntl.flock(fh, fcntl.LOCK_UN)")
        for rel, (lock, unlock) in {**dict.fromkeys(FCNTL_NAME, flock), **OWN_LOCK}.items():
            with self.subTest(rel):
                self.assertEqual(self.load(rel, lock, unlock), 0)

    def test_a_regular_file_is_read_whole(self):
        code = ("import importlib.util, sys; s = importlib.util.spec_from_file_location('m', sys.argv[1]);"
                "m = importlib.util.module_from_spec(s); s.loader.exec_module(m);"
                "sys.stdout.buffer.write(bytes(eval(sys.argv[2])))")
        with tempfile.TemporaryDirectory() as tmp:
            page = Path(tmp) / "page.html"
            page.write_bytes(b"one\r\ntwo\x1athree\r\n")
            done = subprocess.run([sys.executable, "-c", code, "skills/tutorial/scripts/tour_page.py",
                                   f"m.read_regular(__import__('pathlib').Path({str(page)!r}), 100)"],
                                  cwd=REPO, capture_output=True, timeout=120)
            self.assertEqual(done.stdout, page.read_bytes(), done.stderr)

    def test_the_first_run_answers_are_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "new" / "onboarding.json"
            done = subprocess.run([sys.executable, "src/agent/agy/onboarding_seed.py", str(target)],
                                  cwd=REPO, capture_output=True, text=True, timeout=120)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIsInstance(json.loads(target.read_text()), dict)
            self.assertEqual([p.name for p in target.parent.iterdir()], ["onboarding.json"])

    @unittest.skipIf(WINDOWS, "imitates a Python without SIGHUP; the runner is refused there")
    def test_pr_watch_says_it_does_not_run_there_and_leaves_nothing_behind(self):
        then = ("import contextlib, io, os; del signal.SIGHUP; said = io.StringIO()\n"
                "with contextlib.redirect_stdout(said): rc = cmd_run(None)\n"
                "assert rc == 3 and 'PR_WATCH_NOTE pr-watch does not run on Windows yet' in said.getvalue()\n"
                "assert not os.listdir(os.environ['HOME'])")
        self.assertEqual(self.load("skills/pr-watch/scripts/pr_watch.py", then=then), 0)


class SkillLinks(unittest.TestCase):
    """skills/install.sh links a skill's folder, so a change in the checkout is live at once."""

    def link(self, folder, link, prelude="", python=None, then='link_dir "$1" "$2"'):
        text = (REPO / "skills/install.sh").read_text(encoding="utf-8")
        body = text[text.index("_JUNCTION='"):]
        prelude += f"PY={shlex.quote(python or Path(sys.executable).as_posix())}\n"
        body = body[:body.index("link_skills() {")]
        bash = "bash"
        if WINDOWS:
            bash = next((p for p in (Path("C:/Program Files/Git/bin/bash.exe"),) if p.exists()), None)
            if bash is None:
                self.skipTest("no Git Bash")
        return subprocess.run([str(bash), "-c", prelude + body + then, "x",
                               Path(folder).as_posix() + "/", Path(link).as_posix()],
                              capture_output=True, text=True, timeout=60)

    def test_a_refused_junction_leaves_no_folder_of_its_own(self):
        text = (REPO / "skills/install.sh").read_text(encoding="utf-8")
        code = text.split("_JUNCTION='", 1)[1].split("'\n", 1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            link = Path(tmp) / "link"

            def refuse(_target, name):
                Path(name).mkdir(exist_ok=True)
                raise OSError("no junctions on this drive")

            for there in (False, True):
                if there:
                    link.mkdir()
                with mock.patch.dict(sys.modules, {"_winapi": mock.Mock(CreateJunction=refuse)}), \
                        mock.patch.object(sys, "argv", ["-c", tmp, str(link)]), self.assertRaises(OSError):
                    exec(compile(code, "junction", "exec"), {})
                self.assertEqual(link.exists(), there)

    def test_the_link_shows_the_folder_as_it_is_now(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Characters cmd.exe would read as its own.
            skill, link = Path(tmp) / "R&D %USERNAME% it's" / "a skill", Path(tmp) / "links ^&" / "a skill"
            skill.mkdir(parents=True)
            link.parent.mkdir()
            done = self.link(skill, link)
            self.assertEqual(done.returncode, 0, done.stderr)
            (skill / "SKILL.md").write_text("new")
            self.assertEqual((link / "SKILL.md").read_text(), "new")
            (os.rmdir if WINDOWS else os.unlink)(link)
            self.assertTrue((skill / "SKILL.md").exists())

    def test_a_second_run_knows_its_own_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            mine, other, link = Path(tmp) / "a skill", Path(tmp) / "other", Path(tmp) / "link"
            mine.mkdir()
            other.mkdir()
            self.assertEqual(self.link(mine, link, then='link_dir "${1%/}" "$2"').returncode, 0)
            # As install.sh asks it: the workspace as Windows writes it, the skill's name after it.
            for folder, own in ((mine, True), (other, False), (Path(tmp) / "gone", False)):
                done = self.link(folder, link, then=f'd={shlex.quote(str(tmp))}/{shlex.quote(folder.name)}; links_to "$2" "$d"')
                self.assertEqual((done.returncode == 0, done.stderr), (own, ""), folder)
            (os.rmdir if WINDOWS else os.unlink)(link)

    @unittest.skipIf(WINDOWS, "imitates Git Bash")
    def test_git_bash_asks_for_a_junction(self):
        done = self.link("/c/skills/one", "/c/home/skills/one",
                         'OSTYPE=msys; cygpath() { printf "win:%s" "$2"; }; python() { shift 2; printf "%s|" "$@" >&2; }\n',
                         python="python")
        self.assertEqual(done.stderr, "win:/c/skills/one|win:/c/home/skills/one|", done.stdout)


if __name__ == "__main__":
    unittest.main()
