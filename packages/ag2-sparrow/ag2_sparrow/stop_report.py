"""Why a connector's agent cannot answer, told to the server through its bridge's health row.

A connector (Claude Code, Codex, Antigravity) knows when its runtime is out of usage, out of credits or
signed out; its bridge posts the heartbeat. The connector keeps one small record in the bridge's state dir
(`StopReport.tell`), and the bridge sends it as the row (`row`) while the connector keeps it fresh: the
reason, since when, and when the limit resets if the runtime said. Healthy is told too, so the server knows
a stop is over. Never the runtime's words, an account or a message.

A record nobody refreshes is no evidence: a connector that ended, or is in a long turn, sends no row."""
from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path

FILE = "connector-stop.json"
USAGE_LIMIT, OUT_OF_CREDITS, SIGNED_OUT = "quota-limit", "out-of-credits", "needs-login"
REASONS = (USAGE_LIMIT, OUT_OF_CREDITS, SIGNED_OUT)
CHECK_S = 10.0      # a connector's loop looks at its own state no more often than this
BEAT_S = 30.0       # an unchanged record is written again this often
FRESH_S = 120.0     # the bridge sends a record no older than this


def _epoch(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0


def load(state_dir) -> dict:
    try:
        rec = json.loads((Path(state_dir) / FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return rec if isinstance(rec, dict) else {}


def row(state_dir, now: "float | None" = None) -> "dict | None":
    """The health row of the connector this bridge serves; None when no connector keeps one fresh."""
    rec, now = load(state_dir), time.time() if now is None else now
    if not _epoch(rec.get("at")) or not -5.0 <= now - rec["at"] <= FRESH_S:
        return None
    reason, since, resets_at = rec.get("reason"), rec.get("since"), rec.get("resets_at")
    if reason is not None and reason not in REASONS:
        return None
    out = {"alive": True, "motion": "unknown", "condition": "abnormal" if reason else "healthy",
           "reason": reason, "since": since if _epoch(since) else None}
    if reason == USAGE_LIMIT and _epoch(resets_at):
        out["resets_at"] = resets_at
    return out


class StopReport:
    """The connector's side. `state_dir` is its bridge's; without one nothing is told."""

    def __init__(self, state_dir, log=lambda *a: None, now=time.time):
        self.state_dir, self.log, self.now = str(state_dir or ""), log, now
        self._next = 0.0
        self._failed = False

    def due(self) -> bool:
        """Whether to look again; asking counts as looking."""
        if not self.state_dir or self.now() < self._next:
            return False
        self._next = self.now() + CHECK_S
        return True

    def reason(self) -> "str | None":
        """The reason last told, by this process or the one before it."""
        return load(self.state_dir).get("reason") if self.state_dir else None

    def tell(self, reason: "str | None" = None, resets_at: "float | None" = None) -> None:
        """The agent stands stopped for `reason`, or works (None). The same reason keeps its start, across a
        restart too. Never raises: a record that cannot be kept never stops task service."""
        if not self.state_dir:
            return
        at, kept = self.now(), load(self.state_dir)
        resets_at = resets_at if reason == USAGE_LIMIT and _epoch(resets_at) else None
        same = kept.get("reason") == reason and _epoch(kept.get("since"))
        if (same and kept.get("resets_at") == resets_at and _epoch(kept.get("at"))
                and 0 <= at - kept["at"] < BEAT_S):
            return
        rec = {"reason": reason, "since": kept["since"] if same else at, "resets_at": resets_at, "at": at}
        path = os.path.join(self.state_dir, FILE)
        try:
            with open(path + ".tmp", "w", encoding="utf-8") as f:
                json.dump(rec, f, sort_keys=True)
            os.replace(path + ".tmp", path)
            self._failed = False
        except OSError as e:
            if not self._failed:
                self.log("stop report not kept:", type(e).__name__)
            self._failed = True

