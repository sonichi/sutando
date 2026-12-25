"""How long a message has been tried: the one rule for every sender that gives a message up after some time.

Only the time spent trying counts. The gap between two failed tries counts as at most the pause that was planned
before the later one, and what a try may take. So ordinary tries count in full, a night asleep or with the sender
off counts as one pause, and a clock set back as nothing.
"""
from __future__ import annotations

# What one try may take by itself: two requests, each with its own limit of 30 seconds.
TRY_TAKES_MAX_S = 60.0


def counted_gap(last: float, now: float, planned_pause_s: float) -> float:
    """What the time from one failed try (`last`) to the next (`now`) adds to the time a message has been tried."""
    return min(max(now - last, 0.0), max(planned_pause_s, 0.0) + TRY_TAKES_MAX_S)
