"""Run quota_record's writers as the core's own session does, for tests that are not about which session
writes or when a reading was current. A call whose environment names neither the core nor a worker
(SUTANDO_CORE_SESSION, SUTANDO_WORKER_ID) is placed as the core; one that sets either, even to "0", is
left as it is. A status that names no transcript is dated at the call's `now`; one that names a
transcript is dated by the production rule."""
from __future__ import annotations

import os
import time
from unittest import mock

MARKS = ("SUTANDO_CORE_SESSION", "SUTANDO_WORKER_ID")


def as_core_session(testcase, qr) -> None:
    real_dated = qr.observed_at

    def dated(status, now=None):
        if isinstance(status, dict) and status.get("transcript_path"):
            return real_dated(status, now)
        return time.time() if now is None else now

    def placed(real):
        def call(*args, env=None, **kw):
            if env is None and not any(k in os.environ for k in MARKS):
                env = {**os.environ, "SUTANDO_CORE_SESSION": "1"}
            return real(*args, env=env, **kw)
        return call

    for name, value in (("observed_at", dated), ("record_statusline", placed(qr.record_statusline)),
                         ("record_rate_limit", placed(qr.record_rate_limit))):
        patch = mock.patch.object(qr, name, value)
        patch.start()
        testcase.addCleanup(patch.stop)
