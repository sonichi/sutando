"""No test changes the Keychain of the computer it runs on.

1. `no_keychain_bin/security`, a stand-in that holds nothing and refuses every change, stands on PATH before the real
   program, for this process and every process it starts, in any language. It never starts the real one.
2. In Python a start of `security` for anything but a look (`find-…`) raises, by its full path too.

`tests/_helpers/__init__.py` installs both, so any import from `_helpers` does, and `sitecustomize` beside this file in
every Python child of a hermetic test. A stand-in of the test's own, first on PATH, runs as before. Not seen: the full
path of the real program in a script or program that is not Python.
"""
import os
import re
import shutil
import sys

REAL = "/usr/bin/security"
STAND_IN = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "no_keychain_bin", "security")
_IN_A_SHELL = re.compile(r"(?:^|[\s;&|(`])([^\s;&|(`]*/)?security\s+(?:-i\b|(?!find-)[a-z]+-[a-z-]*(?:password|keychain|certificate|identity)s?\b)")
_allowed = []


class RealKeychain(BaseException):
    """Not an Exception: the code under test answers those itself, and the call would go unnoticed."""


def _is_refused(program, env):
    """Whether `program` is the real one, the refusing stand-in or none at all; else it is a stand-in of the test's own."""
    found = program if os.path.dirname(program) else shutil.which(program, path=(os.environ if env is None else env).get("PATH"))
    return not found or os.path.realpath(found) in (os.path.realpath(REAL), os.path.realpath(STAND_IN))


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
        changes = not (len(words) > 1 and words[1].startswith("find-"))
    elif name in ("sh", "bash", "zsh") and "-c" in words[:-1]:
        changes = _IN_A_SHELL.search(words[words.index("-c") + 1])
        program = (changes and changes.group(1) or "") + "security"
    else:
        return
    if changes and not _allowed and _is_refused(program, env):
        raise RealKeychain("a test would change the real Keychain with `security`: patch the call, or put "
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
