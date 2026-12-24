"""Opt-in, process-local gateway durations. Never retain request or response data."""
import functools
import re
import threading
import time


def _stage(method, path):
    if method == "POST":
        if path == "/v1/results":
            return "result_post"
        if re.fullmatch(r"/v1/tasks/[^/]+/ack", path):
            return "task_ack"
    if method == "GET" and re.fullmatch(r"/v1/results/[^/]+/delivery", path):
        return "delivery_read"
    return None


class GatewayTimings:
    """One fixed-size accumulator per stage, across the lifetime of this bridge."""

    def __init__(self, enabled):
        self.enabled = enabled
        self._lock = threading.Lock()
        self._stats = {}

    def requests(self, request):
        if not self.enabled:
            return request

        @functools.wraps(request)
        def timed(method, path, *args, **kwargs):
            stage = _stage(method, path)
            if stage is None:
                return request(method, path, *args, **kwargs)
            return self._measure(stage, request, method, path, *args, **kwargs)

        return timed

    def owner(self, lookup, timeout):
        if not self.enabled:
            return lookup(timeout=timeout)
        return self._measure("intake_owner", lookup, timeout=timeout)

    def _measure(self, stage, call, *args, **kwargs):
        start = time.monotonic_ns()
        failed = True
        try:
            result = call(*args, **kwargs)
            failed = False
            return result
        finally:
            # Stop the clock before taking the lock. No network or disk I/O under it.
            elapsed = (time.monotonic_ns() - start) // 1_000_000
            with self._lock:
                row = self._stats.setdefault(stage, dict(count=0, errors=0, total_ms=0, max_ms=0))
                row["count"] += 1
                row["errors"] += int(failed)
                row["total_ms"] += elapsed
                row["max_ms"] = max(row["max_ms"], elapsed)
                row["last_ms"] = elapsed

    def snapshot(self):
        with self._lock:
            return {key: row.copy() for key, row in self._stats.items()}
