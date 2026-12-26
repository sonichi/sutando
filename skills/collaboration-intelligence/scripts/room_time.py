"""When a room message was sent, for the scripts that look for one of their own. It imports nothing of ours."""
from __future__ import annotations

import datetime
from typing import Optional


def message_time(ts) -> Optional[datetime.datetime]:
    """A message timestamp (epoch seconds or ms, or ISO 8601 with a zone); None when unreadable."""
    if isinstance(ts, bool):
        return None
    if isinstance(ts, (int, float)):
        seconds = ts / 1000 if ts > 1e11 else ts
        try:
            return datetime.datetime.fromtimestamp(seconds, datetime.timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    try:
        when = datetime.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo is not None else None
