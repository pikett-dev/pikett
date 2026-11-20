"""Pure decisions about reminders, escalation and silencing. No I/O, so every branch is unit-testable."""

from datetime import datetime, timedelta

ESCALATE_AFTER = timedelta(minutes=10)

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


def escalation_due(
    *,
    severity: str,
    started_at: datetime,
    acked_at: datetime | None,
    escalated_at: datetime | None,
    silenced_until: datetime | None,
    now: datetime,
) -> bool:
    """An unacknowledged P1 goes to the second person after ESCALATE_AFTER."""
    if not should_page(severity) or acked_at is not None or escalated_at is not None:
        return False
    if is_silenced(silenced_until, now):
        return False
    return now - started_at >= ESCALATE_AFTER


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
