"""Flapping: an alert that ends and fires again within a few minutes. Pure functions, no I/O.

The same fingerprint firing again within REOPEN_WINDOW after the incident resolved reopens that incident instead of
opening a new one with a new thread. From the third refire on the thread suggests a longer `for:` in the rule, worked
out the same way as in the weekly alarm review (app/incidents/review.py).
"""

import math
from datetime import datetime, timedelta

REOPEN_WINDOW = timedelta(minutes=30)
SUGGEST_AFTER = 3  # reopenings; the third one posts the suggestion
SHORT_MEDIAN = timedelta(minutes=10)  # an alarm that ends within a few minutes on its own
MIN_FOR_MINUTES = 5  # the smallest `for:` that is suggested


def for_minutes(longest: timedelta) -> int:
    """A `for:` that is longer than the longest blip, so these no longer page."""
    blip = min(longest, SHORT_MEDIAN)  # one long run among short blips must not stretch the advice
    return max(MIN_FOR_MINUTES, math.ceil(blip.total_seconds() / 60) + 1)


def runs(
    events: list[tuple[str, datetime]], started_at: datetime, resolved_at: datetime | None
) -> list[tuple[datetime, datetime | None]]:
    """The periods an incident was firing: from `opened` or `reopened` to the next `resolved`. An incident without
    such events (written before they were recorded) is one period from its start to its resolution."""
    spans: list[tuple[datetime, datetime | None]] = []
    start: datetime | None = None
    for kind, at in sorted(events, key=lambda event: event[1]):
        if kind in ("opened", "reopened"):
            start = at
        elif kind == "resolved" and start is not None:
            spans.append((start, at))
            start = None
    if start is not None:
        spans.append((start, None))
    return spans or [(started_at, resolved_at)]
