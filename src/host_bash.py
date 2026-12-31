"""The bash a native process may spawn. On Windows a bare `bash` can resolve to the WSL launcher
in System32, so the Git for Windows shell is named by path; elsewhere it stays `bash`.
Stdlib only."""
import os
import sys


def _windows_candidates(environ):
    for var, tail in (("ProgramFiles", r"Git\bin\bash.exe"), ("ProgramFiles(x86)", r"Git\bin\bash.exe"),
                      ("LOCALAPPDATA", r"Programs\Git\bin\bash.exe")):
        root = environ.get(var)
        if root:
            yield os.path.join(root, tail)


def bash_exe(environ=None, platform=None, isfile=os.path.isfile):
    """`bash` on POSIX. On Windows: $SUTANDO_BASH, else the first installed Git for Windows bash,
    else the default install path, so a missing shell fails to spawn and never starts another."""
    environ = os.environ if environ is None else environ
    if (sys.platform if platform is None else platform) != "win32":
        return "bash"
    override = environ.get("SUTANDO_BASH")
    if override:
        return override
    candidates = list(_windows_candidates(environ))
    for path in candidates:
        if isfile(path):
            return path
    return candidates[0] if candidates else r"C:\Program Files\Git\bin\bash.exe"


if __name__ == "__main__":
    print(bash_exe())
