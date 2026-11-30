"""Closing stale alerts takes the host lock before the row locks, in the same order as incoming alerts."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.incidents.schemas import AlertIn
from app.incidents.service import STALE_AFTER, IncidentService
from app.models import Incident, IncidentAlert
from tests.test_api import ALERT


async def open_stale_alert(service: IncidentService, clock) -> str:
    alert = AlertIn.model_validate(ALERT)
    await service.handle_alerts([alert])
    clock.advance(STALE_AFTER + timedelta(minutes=1))
    return service._lock_key(alert.labels)


async def waits_for_the_lock(sessions) -> None:
    """Until some transaction is queued behind an advisory lock."""
    waiting = text(
        "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
        " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"  # pg_locks is server-wide
    )
    async with asyncio.timeout(5):
        while True:
            async with sessions() as session:
                if await session.scalar(waiting):
                    return
            await asyncio.sleep(0.02)


@asynccontextmanager
async def closing_behind_the_host_lock(service, sessions, clock) -> AsyncIterator[AsyncSession]:
    """A transaction that holds the host lock, as handle_alerts does first, while `_close_stale` is queued behind it."""
    key = await open_stale_alert(service, clock)
    async with sessions() as incoming, incoming.begin():
        await incoming.execute(select(func.pg_advisory_xact_lock(func.hashtext(key))))
        closing = asyncio.create_task(service._close_stale(clock()))
        await waits_for_the_lock(sessions)
        yield incoming
    await closing


async def test_no_row_is_locked_while_the_host_lock_is_awaited(service, sessions, clock) -> None:
    async with closing_behind_the_host_lock(service, sessions, clock) as incoming:
        # what handle_alerts takes next: with the rows already locked by the other side this is the deadlock
        await incoming.execute(select(IncidentAlert).with_for_update(nowait=True))

    async with sessions() as session:
        assert await session.scalar(select(Incident.status)) == "resolved"


async def test_an_alert_renewed_while_waiting_for_the_lock_stays_open(service, sessions, clock) -> None:
    async with closing_behind_the_host_lock(service, sessions, clock) as incoming:
        await incoming.execute(update(IncidentAlert).values(last_seen_at=clock()))

    async with sessions() as session:
        assert await session.scalar(select(Incident.status)) == "open"
