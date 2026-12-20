"""Run quota_record's writers as the core's own session does, for tests that are not about which session
writes, which account it is tracked on, or when a reading was current. A call whose environment names
neither the core nor a worker (SUTANDO_CORE_SESSION, SUTANDO_WORKER_ID) is placed as a test seat (not the
core) tracked on the account of the folder it names; one that sets either, even to "0", runs the production
placement and tracking. A status that names no transcript is dated at the call's `now`; one that names
a transcript is dated by the production rule."""
from __future__ import annotations

import os
import time
from unittest import mock

MARKS = ("SUTANDO_CORE_SESSION", "SUTANDO_WORKER_ID")


def as_core_session(testcase, qr) -> None:
    import claude_account
    real_dated, real_tracked = qr.observed_at, qr._tracked
    placed_on: list = []

    def dated(status, now=None):
        if isinstance(status, dict) and status.get("transcript_path"):
            return real_dated(status, now)
        return time.time() if now is None else now

    def tracked(workspace, env=None):
        return ("test-seat", placed_on[-1], None) if placed_on else real_tracked(workspace, env)

    def placed(real):
        def call(*args, env=None, config_dir=None, **kw):
            if env is not None or any(k in os.environ for k in MARKS):
                return real(*args, env=env, config_dir=config_dir, **kw)
            placed_on.append(claude_account.account_key(config_dir or os.environ.get("CLAUDE_CONFIG_DIR")))
            try:
                return real(*args, env={**os.environ, "SUTANDO_CORE_SESSION": "1"}, config_dir=config_dir, **kw)
            finally:
                placed_on.pop()
        return call

    for name, value in (("observed_at", dated), ("_tracked", tracked),
                         ("record_statusline", placed(qr.record_statusline)),
                         ("record_rate_limit", placed(qr.record_rate_limit))):
        patch = mock.patch.object(qr, name, value)
        patch.start()
        testcase.addCleanup(patch.stop)
