"""The bash to run a repository script with."""
import os
import shutil
from pathlib import Path


def bash() -> str:
    """Git for Windows' bash on Windows: a bare `bash` there can be the WSL launcher."""
    git = shutil.which("git") if os.name == "nt" else None
    for up in (Path(git).resolve().parents[1:3] if git else ()):
        if (up / "bin" / "bash.exe").is_file():
            return str(up / "bin" / "bash.exe")
    return "bash"
