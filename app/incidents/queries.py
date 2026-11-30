"""Reads that more than one place shows the same way."""

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Incident


async def open_incidents(session: AsyncSession, limit: int) -> tuple[list[Incident], int]:
    """The open incidents to show first (most severe, then newest) and how many are open in total."""
    rows = await session.scalars(
        select(Incident)
        .where(Incident.status == "open")
        .order_by(Incident.severity, Incident.started_at.desc(), Incident.id.desc())
        .limit(limit)
    )
    total = await session.scalar(select(func.count()).select_from(Incident).where(Incident.status == "open"))
    return list(rows), total or 0
