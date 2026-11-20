"""Pure decisions about paging, reminders, escalation and silencing. No I/O, so every branch is unit-testable."""

from collections.abc import Sequence
from datetime import datetime, timedelta

# severity -> (interval between reminders, maximum number of reminders)
_REMINDERS = {
    "P1": (timedelta(minutes=30), 6),
    "P2": (timedelta(hours=4), 3),
}


def is_silenced(silenced_until: datetime | None, now: datetime) -> bool:
    return silenced_until is not None and silenced_until > now


def should_page(severity: str) -> bool:
    return severity == "P1"


def page_due(
    *,
    severity: str,
    paged_at: datetime | None,
    acked_at: datetime | None,
    silenced_until: datetime | None,
    repeat_every: timedelta,
    now: datetime,
) -> bool:
    """A P1 is paged at once and again every `repeat_every` until someone acknowledges it.

    `repeat_every` of zero or less pages only once. Resolving is checked by the caller (only open incidents).
    """
    if not should_page(severity) or acked_at is not None or is_silenced(silenced_until, now):
        return False
    if paged_at is None:
        return True
    return repeat_every > timedelta(0) and now - paged_at >= repeat_every


def escalation_step_due(
    *,
    severity: str,
    started_at: datetime,
    escalation_from: datetime | None = None,
    acked_at: datetime | None,
    silenced_until: datetime | None,
    steps_done: int,
    after: Sequence[timedelta],
    now: datetime,
) -> bool:
    """Whether the next step of the escalation chain is due. `after` lists every step of the chain (the first one is
    the first page, so `steps_done` starts at 1 once it went out); step `steps_done` is due that long after the start.
    An acknowledged, silenced or non-P1 incident does not escalate."""
    if not should_page(severity) or acked_at is not None or is_silenced(silenced_until, now):
        return False
    if steps_done < 1 or steps_done >= len(after):
        return False
    return now - (escalation_from or started_at) >= after[steps_done]


def reminder_due(
    *,
    severity: str,
    reminder_count: int,
    last_notified_at: datetime,
    silenced_until: datetime | None,
    now: datetime,
    quiet: bool = False,
) -> bool:
    """A reminder is due after the interval of the severity. In quiet hours only a P1 reminds."""
    policy = _REMINDERS.get(severity)
    if policy is None or is_silenced(silenced_until, now) or (quiet and severity != "P1"):
        return False
    interval, maximum = policy
    return reminder_count < maximum and now - last_notified_at >= interval
