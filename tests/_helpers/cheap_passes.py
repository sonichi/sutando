"""What every delivery pass of the gateway bridge pays for and a test on a fake clock does not read.

A test enters it beside its own patches: `stack.enter_context(cheap_passes(gw))`."""
from __future__ import annotations

import contextlib
from unittest.mock import patch


@contextlib.contextmanager
def cheap_passes(gw):
    """No disk flush, no real wait on a just-written result, no lane record, no reading of sign-ins."""
    ready = __import__(f"{gw.__package__}.result_ready", fromlist=["_sleep"])
    nobody = gw.account_identity.Known((), ())      # what a hermetic run reads anyway
    with patch("os.fsync", lambda _fd: None), patch.object(ready, "_sleep", lambda _s: None), \
            patch.object(gw.agent_identity, "LANE_SUPPORTED", False), \
            patch.object(gw.account_identity, "known", lambda *_a, **_k: nobody):
        yield
