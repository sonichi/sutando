"""Launch the runtime with a SIGKILL seam at the task queue's hard link."""
import os
import runpy
import signal
import sys
from pathlib import Path
from unittest.mock import patch


def main():
    server, tasks = map(Path, sys.argv[1:])
    receipt_dir = tasks / ".runtime-api-idempotency"
    link = os.link

    def interrupt_publication(source, destination, *args, **kwargs):
        if Path(source).parent == receipt_dir and Path(destination).parent == tasks:
            os.kill(os.getpid(), signal.SIGKILL)
        return link(source, destination, *args, **kwargs)

    with patch.object(os, "link", interrupt_publication):
        runpy.run_path(str(server), run_name="__main__")


if __name__ == "__main__":
    main()
