"""The home that the user database names for this user, in a test: a folder of the test's own.

Some locks and keys are kept under that home and never under HOME, on purpose, so an environment cannot
redirect them. `install()` answers `pwd.getpwuid` for the own uid with $SUTANDO_TEST_PASSWD_HOME instead.
A child that gets no environment from its test (`env -i`, `python -I`) runs `child_code(code)`.
"""
import os

ENV = "SUTANDO_TEST_PASSWD_HOME"


def add_to(env: "dict[str, str]") -> "dict[str, str]":
    """`env`, built by product code for a Python child, with what gives that child the stand-in home."""
    here, given = os.path.dirname(os.path.abspath(__file__)), env.get("PYTHONPATH")
    return {**env, ENV: os.environ[ENV], "PYTHONPATH": os.pathsep.join(filter(None, (given, here)))}


def child_code(code: str) -> str:
    """`code` for a `python -c` child, after a prefix that gives it this process's stand-in home by itself."""
    home = os.environ.get(ENV)
    if not home:
        return code
    here = os.path.dirname(os.path.abspath(__file__))
    return (f"import sys; sys.path.insert(0, {here!r}); import own_passwd_home; "
            f"own_passwd_home.install({home!r}); sys.path.remove({here!r}); {code}")


def install(home: "str | None" = None) -> None:
    home = home or os.environ.get(ENV)
    try:
        import pwd
    except ImportError:         # Windows has no such database
        return
    if not home or getattr(pwd.getpwuid, "own_passwd_home", False):
        return
    real, me = pwd.getpwuid, os.geteuid()

    def getpwuid(uid):
        entry = real(uid)
        if uid != me:
            return entry
        fields = list(entry)
        fields[5] = home
        return pwd.struct_passwd(fields)

    getpwuid.own_passwd_home = True
    pwd.getpwuid = getpwuid
