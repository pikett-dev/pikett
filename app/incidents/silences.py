"""Maintenance windows: label matchers, a start and an end.

An alert is held back while an active window matches all of its matchers (`host=app-1`, `service.name=core`,
`alertname=DiskAlmostFull`; equality, every matcher must hold). A held-back alert still opens its incident, so nothing
is lost, but the incident posts no thread and pages nobody until the window ends. If the alert still fires then,
the notification goes out (app/incidents/service.py).

Pikett opens windows itself while it patches or reboots a server and while Coolify deploys; those carry a `source`
of the form `auto:<cause>` and are extended while the cause lasts.
"""

import re
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import Silence

MAX_MATCHERS = 6
MAX_VALUE = 120
MAX_COMMENT = 300
MAX_DURATION = timedelta(days=14)
_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}")
_DURATION = re.compile(r"(\d{1,4})\s*([mhd])", re.IGNORECASE)
_UNIT = {"m": timedelta(minutes=1), "h": timedelta(hours=1), "d": timedelta(days=1)}
USER = "user"
AUTO = "auto:"


class SilenceError(ValueError):
    """Input that cannot make a window; the message is meant for the person who typed it."""


def parse_matchers(words: list[str]) -> dict[str, str]:
    """`host=app-1 service.name=core` as a dict. At least one, at most MAX_MATCHERS, each `key=value`."""
    matchers: dict[str, str] = {}
    for word in words:
        key, sep, value = word.partition("=")
        if not sep or not _KEY.fullmatch(key) or not value or len(value) > MAX_VALUE:
            raise SilenceError(f"not a matcher: {word[:60]!r} (use key=value, for example host=app-1)")
        matchers[key] = value
    if not matchers:
        raise SilenceError("a window needs at least one matcher, for example host=app-1")
    if len(matchers) > MAX_MATCHERS:
        raise SilenceError(f"at most {MAX_MATCHERS} matchers")
    return matchers


def parse_duration(text: str) -> timedelta:
    """`30m`, `2h` or `1d`, at least a minute and at most MAX_DURATION."""
    match = _DURATION.fullmatch(text.strip())
    if match is None:
        raise SilenceError(f"not a duration: {text[:20]!r} (use 30m, 2h or 1d)")
    delta = int(match.group(1)) * _UNIT[match.group(2).lower()]
    if delta < timedelta(minutes=1) or delta > MAX_DURATION:
        raise SilenceError("a window lasts from 1 minute to 14 days")
    return delta


def matches(matchers: Mapping[str, str], labels: Mapping[str, str]) -> bool:
    return bool(matchers) and all(labels.get(key) == value for key, value in matchers.items())


def active_until(silences: list[Silence], labels: Mapping[str, str], now: datetime) -> Silence | None:
    """The window that holds this alert back for longest, if any."""
    found = [s for s in silences if s.starts_at <= now < s.ends_at and matches(s.matchers, labels)]
    return max(found, key=lambda s: s.ends_at, default=None)


class SilenceService:
    def __init__(self, sessions: async_sessionmaker[AsyncSession], clock: Callable[[], datetime]) -> None:
        self._sessions = sessions
        self._clock = clock

    def _now(self) -> datetime:
        return self._clock()

    async def create(
        self,
        matchers: dict[str, str],
        duration: timedelta,
        author: str,
        comment: str = "",
        *,
        source: str = USER,
    ) -> Silence:
        if not matchers or len(matchers) > MAX_MATCHERS:
            raise SilenceError("a window needs one to six matchers")
        now = self._now()
        row = Silence(
            matchers=matchers,
            starts_at=now,
            ends_at=now + duration,
            author=author[:80],
            comment=comment.strip()[:MAX_COMMENT],
            source=source,
            created_at=now,
        )
        async with self._sessions() as session, session.begin():
            session.add(row)
        return row

    async def active(self, session: AsyncSession, now: datetime) -> list[Silence]:
        return list(
            (await session.scalars(select(Silence).where(Silence.starts_at <= now, Silence.ends_at > now))).all()
        )

    async def listing(self, *, ended_days: int = 2) -> tuple[list[Silence], list[Silence]]:
        """(active, ended in the last `ended_days` days), the newest first."""
        now = self._now()
        async with self._sessions() as session:
            rows = (
                await session.scalars(
                    select(Silence)
                    .where(Silence.ends_at > now - timedelta(days=ended_days))
                    .order_by(Silence.ends_at.desc(), Silence.id.desc())
                )
            ).all()
        return [r for r in rows if r.ends_at > now], [r for r in rows if r.ends_at <= now]

    async def end(self, silence_id: int) -> bool:
        """End a window now. False when there is no such active window."""
        now = self._now()
        async with self._sessions() as session, session.begin():
            row = await session.get(Silence, silence_id, with_for_update=True)
            if row is None or row.ends_at <= now:
                return False
            row.ends_at = max(now, row.starts_at)
        return True

    async def hold(self, source: str, matchers: dict[str, str], duration: timedelta, comment: str) -> Silence:
        """The automatic window of one cause: opened the first time, pushed out to now + `duration` after that."""
        now = self._now()
        async with self._sessions() as session, session.begin():
            row = await session.scalar(
                select(Silence).where(Silence.source == source, Silence.ends_at > now).with_for_update()
            )
            if row is not None:
                row.ends_at = max(row.ends_at, now + duration)
                return row
            row = Silence(
                matchers=matchers,
                starts_at=now,
                ends_at=now + duration,
                author="pikett",
                comment=comment[:MAX_COMMENT],
                source=source,
                created_at=now,
            )
            session.add(row)
        return row

    async def release(self, source: str, grace: timedelta) -> None:
        """The cause is over: the window ends `grace` from now, so alerts that need a minute to clear stay held."""
        now = self._now()
        async with self._sessions() as session, session.begin():
            for row in (
                await session.scalars(
                    select(Silence).where(Silence.source == source, Silence.ends_at > now).with_for_update()
                )
            ).all():
                row.ends_at = min(row.ends_at, now + grace)
