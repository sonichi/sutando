"""Screens as a real tmux gives them back. tmux keeps a style for each cell and writes a code only where it changes, in its
own order and across rows, so a stand-in that hands back what a test wrote shows a screen no tmux would.
"""
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

HAS_TMUX = bool(shutil.which("tmux"))


def shown(screens: "dict[str, str]", columns: int = 80, rows: int = 24) -> "dict[str, str]":
    """Each of `screens` drawn in a pane of a throwaway server and read with `capture-pane -e -J`, without the empty rows
    below it. Without tmux they come back as they are."""
    if not HAS_TMUX:
        return dict(screens)
    out = {}
    folder = Path(tempfile.mkdtemp(prefix="ts", dir="/tmp"))
    tmux = ["tmux", "-S", str(folder / "s"), "-f", "/dev/null"]
    try:
        for n, (name, screen) in enumerate(screens.items()):
            # A mark of its own behind the screen says when all of it is drawn; it is cut off again.
            (folder / str(n)).write_text(screen.rstrip("\n") + f"\x1b[0m\n\nDRAWN-{n}")
            subprocess.run([*tmux, "new-session", "-d", "-s", f"c{n}", "-x", str(columns), "-y", str(rows),
                            f"cat {folder}/{n}; exec sleep 120"], check=True, capture_output=True)
            end = time.monotonic() + 60
            while True:
                got = subprocess.run([*tmux, "capture-pane", "-e", "-J", "-p", "-t", f"c{n}"], capture_output=True,
                                     text=True).stdout
                if f"DRAWN-{n}" in got:
                    break
                if time.monotonic() > end:
                    raise AssertionError(f"tmux never showed {name!r}: {got!r}")
                time.sleep(0.02)
            body = got[:got.index(f"DRAWN-{n}")]
            out[name] = body[:body.rindex("\n")].rstrip("\n") + "\n" if screen.strip() else ""
    finally:
        subprocess.run([*tmux, "kill-server"], capture_output=True)
        shutil.rmtree(folder, ignore_errors=True)
    return out
