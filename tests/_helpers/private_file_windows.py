"""src/private_file.py believing it is on Windows, for the test of a writer that calls it.

The fake Win32 layer is the one tests/private-file.test.py defines (`FakeWindows`, `facts`,
`MINE`, `OTHER`, `READ`, `APP`): that file is loaded as a module, its cases are not run.
"""
from __future__ import annotations

import contextlib
import importlib.util
import os
from pathlib import Path
from unittest import mock

from _helpers import hermetic_env

_FAKES = None


def fakes():
    """tests/private-file.test.py as a module, loaded once without isolating the environment again."""
    global _FAKES
    if _FAKES is None:
        path = Path(__file__).resolve().parent.parent / "private-file.test.py"
        spec = importlib.util.spec_from_file_location("private_file_test_fakes", path)
        module = importlib.util.module_from_spec(spec)
        with mock.patch.object(hermetic_env, "isolate_os_environ", lambda *a, **k: os.environ):
            spec.loader.exec_module(module)
        _FAKES = module
    return _FAKES


@contextlib.contextmanager
def as_windows(record, *, app_data: str = "", **layer):
    """Yield the one FakeWindows(**layer) every helper call in the block uses. Problems go to
    `record`; `app_data` is the app's data folder `repair` trusts, none when empty."""
    f = fakes()
    win = f.FakeWindows(**layer)
    with f.as_windows(record), mock.patch.object(f.SRC, "_windows", lambda: win), \
            mock.patch.dict(os.environ, {f.SRC.APP_DATA_ENV: app_data}):
        yield win


def open_to_another_account():
    """The facts of a regular file this user owns that one other account may read."""
    f = fakes()
    return f.facts([*f.MINE, (f.OTHER, f.READ, 0, 0)])
