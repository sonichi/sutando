"""Why a connector's agent cannot answer, told to the server through its bridge's health row.

A connector (Claude Code, Codex, Antigravity) knows when its runtime is out of usage, out of credits or
signed out; its bridge posts the heartbeat. The connector keeps one small record in the bridge's state dir
(`StopReport.tell`), and the bridge sends it as the row (`row`) while the connector keeps it fresh: the
reason, since when, and when the limit resets if the runtime said. Never the runtime's words, an account or
a message.

Healthy ends the stop on the server, so it takes evidence: a turn that was answered, or a limit's reset time
gone by, newer than the last sign of trouble and than this process (`worked`, `doubt`). When neither a stop nor
that is known, no row is sent (`stand`). A record nobody refreshes is no evidence either: a connector that ended,
or is in a long turn, sends no row."""
from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path

from . import health_command

FILE = "connector-stop.json"
USAGE_LIMIT, OUT_OF_CREDITS, SIGNED_OUT = "quota-limit", "out-of-credits", "needs-login"
REASONS = (USAGE_LIMIT, OUT_OF_CREDITS, SIGNED_OUT)
# Seconds: a connector's own look at its state, the rewrite of an unchanged record, the oldest record sent.
CHECK_S, BEAT_S, FRESH_S = 10.0, 30.0, 120.0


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
    if "reason" not in rec or (reason is not None and reason not in REASONS):
        return None
    out = {"alive": True, "motion": "unknown", "condition": "abnormal" if reason else "healthy",
           "reason": reason, "since": since if _epoch(since) else None}
    if reason == USAGE_LIMIT and _epoch(resets_at):
        out["resets_at"] = resets_at
    return health_command.validate(out)[0]


class StopReport:
    """The connector's side. `state_dir` is its bridge's; without one nothing is told."""

    def __init__(self, state_dir, log=lambda *a: None, now=time.time):
        self.state_dir, self.log, self.now = str(state_dir or ""), log, now
        self._next = 0.0
        self._failed = False
        self._good, self._bad = 0.0, now()      # the newest evidence that it works, the newest sign that it may not

    def due(self) -> bool:
        """Whether to look again; asking counts as looking."""
        if not self.state_dir or self.now() < self._next:
            return False
        self._next = self.now() + CHECK_S
        return True

    def reason(self) -> "str | None":
        """The reason being told, by this process or the one before it; None when healthy or nothing is (`hush`)."""
        rec = load(self.state_dir) if self.state_dir else {}
        return rec.get("reason") if _epoch(rec.get("at")) else None

    def worked(self, at: "float | None" = None) -> None:
        """A turn was answered, or a limit's reset time passed, at `at` (now)."""
        self._good = max(self._good, self.now() if at is None else at)

    def doubt(self, at: "float | None" = None) -> None:
        """Something at `at` (now) says that the agent may not be able to answer."""
        self._bad = max(self._bad, self.now() if at is None else at)

    def turn_ended(self, answered: bool) -> None:
        """A turn ended now, answered or not: the next look is due at once."""
        (self.worked if answered else self.doubt)()
        self._next = 0.0

    def stand(self, reason: "str | None" = None, resets_at: "float | None" = None) -> None:
        """Tell the stop `reason`; without one, healthy when there is evidence of it, else nothing."""
        if reason or self._good >= self._bad:
            self.tell(reason, resets_at)
        else:
            self.hush()

    def hush(self) -> None:
        """Tell nothing from now on. The record keeps the last stop and its start for `tell` only, so that the
        same stop seen again is the same stop; `reason` no longer names it."""
        kept = load(self.state_dir) if self.state_dir else {}
        if _epoch(kept.get("at")):
            self._write(dict(kept, at=None))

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
        self._write({"reason": reason, "since": kept["since"] if same else at, "resets_at": resets_at, "at": at})

    def _write(self, rec: dict) -> None:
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
