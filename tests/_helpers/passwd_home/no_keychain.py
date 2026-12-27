"""No test changes the Keychain of the computer it runs on.

1. `no_keychain_bin/security`, a stand-in that holds nothing and refuses every change, stands on PATH before the real
   program, for this process and every process it starts, in any language. It never starts the real one.
2. In Python every start of the real program raises, by its full path too, and a change asked of the stand-in.

`tests/_helpers/__init__.py` installs both, so any import from `_helpers` does, and `sitecustomize` beside this file in
every Python child of a hermetic test. A stand-in of the test's own, first on PATH, runs as before. Not seen: the full
path of the real program in a script or program that is not Python, or a PATH given to one without the stand-in.
"""
import os
import re
import shutil
import sys

REAL = "/usr/bin/security"
STAND_IN = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "no_keychain_bin", "security")
_IN_A_SHELL = re.compile(r"(?:^|[\s;&|(`])((?:[^\s;&|(`]*/)?security)\s+(-[ihpqvl]\b|[a-z]+-[a-z-]+)")
_allowed = []


class RealKeychain(BaseException):
    """Not an Exception: the code under test answers those itself, and the call would go unnoticed."""


def _found(program, env):
    """Which program would start: the real one, the refusing stand-in, or None for a test's own or none at all."""
    path = program if os.path.dirname(program) else shutil.which(program, path=(os.environ if env is None else env).get("PATH"))
    at = os.path.realpath(path) if path else None
    return next((p for p in (REAL, STAND_IN) if at == os.path.realpath(p)), None)


def _hook(event, args):
    if event == "os.system":
        program, argv, env = "sh", ["sh", "-c", args[0]], None
    elif event == "subprocess.Popen":
        program, argv, _cwd, env = args
    elif event in ("os.exec", "os.posix_spawn"):
        program, argv, env = args
    else:
        return
    program = os.fsdecode(program)
    words = [os.fsdecode(a) for a in ([argv] if isinstance(argv, (str, bytes)) else argv)]
    name = os.path.basename(program)
    if name == "security":
        calls = [(program, words[1] if len(words) > 1 else "")]
    elif name in ("sh", "bash", "zsh") and "-c" in words[:-1]:
        calls = _IN_A_SHELL.findall(words[words.index("-c") + 1])
    else:
        return
    for called, verb in calls:
        found = _found(called, env)
        if not _allowed and found and (found == REAL or not verb.startswith("find-")):
            raise RealKeychain(f"a test would run `security {verb}` on the real Keychain: patch the call, or put "
                               "the stand-in of tests/_helpers/fake_security.py on PATH")


def with_stand_in(path):
    """`path` with the refusing stand-in right before the first folder that has the real program, or at the end."""
    folder, folders = os.path.dirname(STAND_IN), [p for p in path.split(os.pathsep) if p]
    if folder in folders:
        return path
    at = next((i for i, p in enumerate(folders) if os.path.realpath(os.path.join(p, "security")) == os.path.realpath(REAL)), len(folders))
    return os.pathsep.join([*folders[:at], folder, *folders[at:]])


def install():
    if os.name == "nt":
        return
    os.environ["PATH"] = with_stand_in(os.environ.get("PATH", os.defpath))
    if not getattr(sys, "_no_keychain", False):
        sys._no_keychain = True
        sys.addaudithook(_hook)


def this_file_changes_the_keychain_of_a_hosted_mac():
    """Called at the top of a test file that needs the real program, and only there: it is skipped anywhere but on a
    Mac of GitHub Actions, which is thrown away after the run."""
    if sys.platform != "darwin" or os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        import unittest
        raise unittest.SkipTest("needs the Keychain of a hosted Mac")
    _allowed.append(True)
    os.environ["PATH"] = os.pathsep.join(p for p in os.environ["PATH"].split(os.pathsep) if p != os.path.dirname(STAND_IN))
