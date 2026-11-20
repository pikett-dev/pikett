from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Protocol

from app.config import Person
from app.i18n import Locale


@dataclass(frozen=True)
class Cover:
    """A person who has the first-line duty from `starts_at` until `ends_at` (half open), whatever the rotation says."""

    slack_user_id: str
    starts_at: datetime
    ends_at: datetime


class OnCallSource(Protocol):
    """What the incident logic needs to know about the on-call duty; the rotation itself can change at any time."""

    def primary(self, now: datetime) -> Person | None: ...

    def secondary(self, now: datetime) -> Person | None: ...

    def describe(self, now: datetime) -> str: ...

    def is_quiet(self, now: datetime) -> bool:
        """Whether P2 incidents are held back at this moment (the quiet hours, in the local time zone)."""
        ...

    def everyone(self, now: datetime) -> list[Person]:
        """The first line and everybody in the rotation, each once."""
        ...


def in_quiet_hours(now: datetime, quiet: tuple[time, time] | None, locale: Locale) -> bool:
    """Whether the local wall-clock time of `now` is inside `quiet` (from, until). A range may cross midnight
    (22:00 to 07:00). Stateless, so it is right across clock changes: it compares what the clock on the wall says."""
    if quiet is None:
        return False
    start, end = quiet
    local = now.astimezone(locale.tz).time().replace(tzinfo=None)
    if start <= end:
        return start <= local < end
    return local >= start or local < end


class OnCall:
    """Weekly rotation. Weeks start on Monday 00:00 in the locale's time zone; week 0 starts on the anchor Monday.

    A cover (a swap, a holiday) puts someone else on first-line duty for a time range. `people` are the people in the
    rotation; `known` are all people a cover or a name may refer to, among them those who left the rotation."""

    def __init__(
        self,
        people: list[Person],
        anchor: date,
        locale: Locale,
        *,
        covers: Sequence[Cover] = (),
        known: Sequence[Person] = (),
        quiet: tuple[time, time] | None = None,
    ) -> None:
        if anchor.weekday() != 0:
            raise ValueError(f"oncall anchor {anchor} is not a Monday")
        self._people = people
        self._anchor = anchor
        self._locale = locale
        self._covers = tuple(covers)
        self._known = {p.slack_user_id: p for p in (*known, *people)}
        self._quiet = quiet

    def _week_index(self, now: datetime) -> int:
        local = now.astimezone(self._locale.tz).date()
        monday = local - timedelta(days=local.weekday())
        return (monday - self._anchor).days // 7

    def rotation_primary(self, now: datetime) -> Person | None:
        """Who is on call by the rotation alone."""
        if not self._people:
            return None
        return self._people[self._week_index(now) % len(self._people)]

    def _cover_at(self, now: datetime) -> Person | None:
        found = [c for c in self._covers if c.starts_at <= now < c.ends_at and c.slack_user_id in self._known]
        if not found:
            return None
        return self._known[max(found, key=lambda c: (c.starts_at, c.ends_at)).slack_user_id]

    def primary(self, now: datetime) -> Person | None:
        return self._cover_at(now) or self.rotation_primary(now)

    def secondary(self, now: datetime) -> Person | None:
        """The next person in the rotation; the only other person in a team of two. While someone covers, the person
        the rotation has for this week is the second line. Never the same person as the first line."""
        first = self.primary(now)
        rotation = self.rotation_primary(now)
        if self._cover_at(now) is not None and rotation is not None and rotation != first:
            return rotation
        if len(self._people) < 2:
            return None
        after = self._people[(self._week_index(now) + 1) % len(self._people)]
        return after if after != first else None

    def is_quiet(self, now: datetime) -> bool:
        return in_quiet_hours(now, self._quiet, self._locale)

    def everyone(self, now: datetime) -> list[Person]:
        found = [first] if (first := self.primary(now)) is not None else []
        return found + [p for p in self._people if p not in found]

    def names(self) -> dict[str, str]:
        """Slack user id to name of everybody this knows, also of people who left: old incidents still show them."""
        return {user_id: person.name for user_id, person in self._known.items()}

    def covers(self) -> tuple[Cover, ...]:
        return self._covers

    def rotation(self) -> list[Person]:
        return list(self._people)

    def anchor(self) -> date:
        return self._anchor

    def quiet(self) -> tuple[time, time] | None:
        return self._quiet

    def describe(self, now: datetime) -> str:
        """Answer for /oncall: who is on call this week and who next week."""
        if not self._people and self.primary(now) is None:
            return self._locale.t("oncall.nobody")
        this_week = self.primary(now)
        next_week = self.primary(now + timedelta(days=7))
        if this_week is None or next_week is None:
            return self._locale.t("oncall.nobody")
        return self._locale.t(
            "oncall.describe",
            this_id=this_week.slack_user_id,
            this_name=this_week.name,
            next_id=next_week.slack_user_id,
            next_name=next_week.name,
        )


def utcnow() -> datetime:
    return datetime.now(UTC)
