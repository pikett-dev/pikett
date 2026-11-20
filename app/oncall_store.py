"""The on-call rotation in the database: who is in it, who covers when, and the quiet hours.

`OnCallStore` reads and writes the tables (app/migrations/020_oncall.sql). `OnCallProvider` keeps the latest
`OnCall` in memory so the incident logic can ask synchronously who is on call; it reloads after every write and on the
tick, so a swap made in Slack takes effect at once and without a restart.

The first start after the upgrade copies ONCALL_PEOPLE and ONCALL_ANCHOR into the empty tables. After that the
database is the truth and the variables are ignored.
"""

import logging
import re
from collections.abc import Callable, Iterator, Mapping
from datetime import date, datetime, time, timedelta

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Person
from app.errors import UserError
from app.i18n import Locale
from app.models import OnCallConfig, OnCallOverride, OnCallPerson
from app.oncall import Cover, OnCall

log = logging.getLogger(__name__)

MAX_COVER = timedelta(days=60)
_NAME = re.compile(r"[^\s<>@|`*_~]{1,40}")  # one word, nothing Slack would turn into markup or a mention
_SLACK_ID = re.compile(r"[UW][A-Z0-9_]{2,20}")  # real ones have no underscore; test installs use U_ALICE
_TOPIC = re.compile(r"[A-Za-z0-9_-]{8,64}")
_PHONE = re.compile(r"\+?[0-9]{6,18}")


class OnCallError(UserError):
    """A change that cannot be made; the message is meant for the person who asked."""


def _person(row: OnCallPerson) -> Person:
    return Person(name=row.name, slack_user_id=row.slack_user_id, ntfy_topic=row.ntfy_topic, phone=row.phone)


class OnCallStore:
    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], clock: Callable[[], datetime], locale: Locale
    ) -> None:
        self._sessions = sessions
        self._clock = clock
        self._locale = locale

    # ---- reading ---------------------------------------------------------------------------------------

    async def load(self, fallback_anchor: date) -> OnCall:
        now = self._clock()
        async with self._sessions() as session:
            rows = (await session.scalars(select(OnCallPerson).order_by(OnCallPerson.position))).all()
            config = await session.get(OnCallConfig, 1)
            overrides = (
                await session.scalars(select(OnCallOverride).where(OnCallOverride.ends_at > now - timedelta(days=1)))
            ).all()
        quiet = (config.quiet_from, config.quiet_until) if config and config.quiet_from and config.quiet_until else None
        return OnCall(
            [_person(r) for r in rows if r.active],
            config.anchor if config else fallback_anchor,
            self._locale,
            covers=[Cover(o.slack_user_id, o.starts_at, o.ends_at) for o in overrides],
            known=[_person(r) for r in rows],
            quiet=quiet,
        )

    async def covers(self) -> list[tuple[int, OnCallOverride]]:
        """The covers that have not ended yet, soonest first, with their ids."""
        async with self._sessions() as session:
            rows = (
                await session.scalars(
                    select(OnCallOverride)
                    .where(OnCallOverride.ends_at > self._clock())
                    .order_by(OnCallOverride.starts_at)
                )
            ).all()
        return [(r.id, r) for r in rows]

    # ---- the first start --------------------------------------------------------------------------------

    async def seed(self, people: list[Person], anchor: date) -> bool:
        """Copy the rotation of the environment into empty tables. False when the database has people already."""
        async with self._sessions() as session, session.begin():
            if await session.scalar(select(func.count()).select_from(OnCallPerson)):
                return False
            if not people:
                return False
            for person in people:  # the same rules as /pikett oncall add: a bad entry fails the start, with its name
                # the topic stays as it is: installs that run today may have short ones
                self._check(person.name, person.slack_user_id, person.ntfy_topic, person.phone, strict_topic=False)
            for position, person in enumerate(people):
                session.add(
                    OnCallPerson(
                        slack_user_id=person.slack_user_id,
                        name=person.name,
                        ntfy_topic=person.ntfy_topic,
                        phone=person.phone,
                        position=position,
                    )
                )
            if await session.get(OnCallConfig, 1) is None:
                session.add(OnCallConfig(id=1, anchor=anchor))
        log.info("on-call rotation copied from ONCALL_PEOPLE into the database (%s people)", len(people))
        return True

    # ---- writing ----------------------------------------------------------------------------------------

    @staticmethod
    def _check(name: str, slack_user_id: str, ntfy_topic: str, phone: str, *, strict_topic: bool = True) -> None:
        if not _NAME.fullmatch(name):
            raise OnCallError("oncall_name")
        if not _SLACK_ID.fullmatch(slack_user_id):
            raise OnCallError("oncall_slack_id")
        if strict_topic and not _TOPIC.fullmatch(ntfy_topic):
            raise OnCallError("oncall_topic")
        if phone and not _PHONE.fullmatch(phone):
            raise OnCallError("oncall_phone")

    async def add_person(self, name: str, slack_user_id: str, ntfy_topic: str, anchor: date, phone: str = "") -> Person:
        self._check(name, slack_user_id, ntfy_topic, phone)
        async with self._sessions() as session, session.begin():
            clashes = (
                await session.scalars(
                    select(OnCallPerson).where(
                        (OnCallPerson.slack_user_id == slack_user_id) | (func.lower(OnCallPerson.name) == name.lower())
                    )
                )
            ).all()
            if any(c.active for c in clashes) or len(clashes) > 1:
                raise OnCallError("oncall_clash")
            clash = clashes[0] if clashes else None
            if clash is not None:  # somebody who left comes back, at the end of the rotation
                clash.name, clash.slack_user_id, clash.ntfy_topic, clash.active = name, slack_user_id, ntfy_topic, True
                clash.phone = phone
                clash.position = await self._next_position(session)
            else:
                session.add(
                    OnCallPerson(
                        slack_user_id=slack_user_id,
                        name=name,
                        ntfy_topic=ntfy_topic,
                        phone=phone,
                        position=await self._next_position(session),
                    )
                )
            if await session.get(OnCallConfig, 1) is None:
                session.add(OnCallConfig(id=1, anchor=anchor))
        return Person(name=name, slack_user_id=slack_user_id, ntfy_topic=ntfy_topic, phone=phone)

    @staticmethod
    async def _next_position(session: AsyncSession) -> int:
        return int(await session.scalar(select(func.coalesce(func.max(OnCallPerson.position), -1) + 1)) or 0)

    async def set_phone(self, name: str, phone: str) -> bool:
        """Set or, with an empty string, clear the number the call channel uses. False when nobody has that name."""
        if phone and not _PHONE.fullmatch(phone):
            raise OnCallError("oncall_phone")
        async with self._sessions() as session, session.begin():
            row = await session.scalar(
                select(OnCallPerson).where(func.lower(OnCallPerson.name) == name.lower(), OnCallPerson.active.is_(True))
            )
            if row is None:
                return False
            row.phone = phone
        return True

    async def remove_person(self, name: str) -> bool:
        """Take somebody out of the rotation. They stay known by name, so old incidents still show it."""
        async with self._sessions() as session, session.begin():
            row = await session.scalar(
                select(OnCallPerson).where(func.lower(OnCallPerson.name) == name.lower(), OnCallPerson.active.is_(True))
            )
            if row is None:
                return False
            row.active = False
            now = self._clock()
            # A cover of somebody who left ends with them: it would keep them on first line.
            await session.execute(
                delete(OnCallOverride).where(
                    OnCallOverride.slack_user_id == row.slack_user_id, OnCallOverride.starts_at >= now
                )
            )
            await session.execute(
                update(OnCallOverride)
                .where(
                    OnCallOverride.slack_user_id == row.slack_user_id,
                    OnCallOverride.starts_at < now,
                    OnCallOverride.ends_at > now,
                )
                .values(ends_at=now)
            )
        return True

    async def cover(self, name: str, starts_at: datetime, ends_at: datetime, author: str) -> Cover:
        """`name` has the first-line duty from `starts_at` to `ends_at`. Covers must not overlap: change or cancel the
        old one first, so it is always clear who is on call."""
        if ends_at <= starts_at or ends_at - starts_at > MAX_COVER:
            raise OnCallError("cover_range")
        async with self._sessions() as session, session.begin():
            person = await session.scalar(
                select(OnCallPerson).where(func.lower(OnCallPerson.name) == name.lower(), OnCallPerson.active.is_(True))
            )
            if person is None:
                raise OnCallError("not_in_rotation", name=name[:40])
            overlap = await session.scalar(
                select(OnCallOverride.id).where(OnCallOverride.starts_at < ends_at, OnCallOverride.ends_at > starts_at)
            )
            if overlap is not None:
                raise OnCallError("cover_overlap", id=overlap)
            session.add(
                OnCallOverride(
                    slack_user_id=person.slack_user_id,
                    starts_at=starts_at,
                    ends_at=ends_at,
                    author=author[:80],
                    created_at=self._clock(),
                )
            )
        return Cover(person.slack_user_id, starts_at, ends_at)

    async def cancel_cover(self, cover_id: int) -> bool:
        """End a cover now (one that has not started yet is removed)."""
        now = self._clock()
        async with self._sessions() as session, session.begin():
            row = await session.get(OnCallOverride, cover_id, with_for_update=True)
            if row is None or row.ends_at <= now:
                return False
            if row.starts_at >= now:
                await session.delete(row)
            else:
                row.ends_at = now
        return True

    async def set_quiet(self, quiet: tuple[time, time] | None, anchor: date) -> None:
        async with self._sessions() as session, session.begin():
            config = await session.get(OnCallConfig, 1)
            if config is None:
                config = OnCallConfig(id=1, anchor=anchor)
                session.add(config)
            config.quiet_from, config.quiet_until = quiet if quiet else (None, None)


class OnCallProvider:
    """The current `OnCall`, replaced whenever the database changed. It answers like an OnCall."""

    def __init__(self, store: OnCallStore, anchor: date, initial: OnCall) -> None:
        self._store = store
        self._anchor = anchor  # the anchor of the environment: used while the database has no config row
        self._current = initial

    async def refresh(self) -> None:
        try:
            self._current = await self._store.load(self._anchor)
        except Exception:  # keep the last known rotation: a database hiccup must not leave nobody on call
            log.exception("could not reload the on-call rotation, keeping the last one")

    async def tick(self) -> None:
        await self.refresh()

    @property
    def current(self) -> OnCall:
        return self._current

    def primary(self, now: datetime) -> Person | None:
        return self._current.primary(now)

    def secondary(self, now: datetime) -> Person | None:
        return self._current.secondary(now)

    def describe(self, now: datetime) -> str:
        return self._current.describe(now)

    def is_quiet(self, now: datetime) -> bool:
        return self._current.is_quiet(now)

    def everyone(self, now: datetime) -> list[Person]:
        return self._current.everyone(now)


class OnCallNames(Mapping[str, str]):
    """Slack user id to name, always the current one, also for people who left the rotation."""

    def __init__(self, provider: OnCallProvider) -> None:
        self._provider = provider

    def __getitem__(self, key: str) -> str:
        return self._provider.current.names()[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._provider.current.names())

    def __len__(self) -> int:
        return len(self._provider.current.names())
