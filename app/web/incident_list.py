"""The rows of the incident list: what is shown besides the title, and which slice of the history."""

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Incident

PAGE_SIZE = 50
STATES = ("all", "open")
# The alert labels that name the server and the application or service, first match wins. They are the ones the
# shipped rules use (`host`, `app`, OpenTelemetry's `service.name`) plus the usual alternatives.
HOST_LABELS = ("host", "instance", "server")
SERVICE_LABELS = ("service.name", "service", "app", "application", "container")


@dataclass(frozen=True)
class IncidentRow:
    incident: Incident
    host: str
    service: str
    duration: timedelta  # to the resolution, or until now while the incident is open
    acked_by: str | None


def first_label(labels: dict[str, str], names: tuple[str, ...]) -> str:
    return next((labels[name] for name in names if labels.get(name)), "")


def to_row(incident: Incident, now: datetime) -> IncidentRow:
    end = incident.resolved_at or now
    return IncidentRow(
        incident=incident,
        host=first_label(incident.labels, HOST_LABELS),
        service=first_label(incident.labels, SERVICE_LABELS),
        duration=max(end - incident.started_at, timedelta(0)),
        acked_by=incident.acked_by,
    )


async def load_page(session: AsyncSession, state: str, page: int, now: datetime) -> tuple[list[IncidentRow], bool]:
    """The incidents of one page, newest first, and whether an older page exists."""
    query = select(Incident).order_by(Incident.started_at.desc(), Incident.id.desc())
    if state == "open":
        query = query.where(Incident.status == "open")
    found = (await session.scalars(query.offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE + 1))).all()
    return [to_row(incident, now) for incident in found[:PAGE_SIZE]], len(found) > PAGE_SIZE
