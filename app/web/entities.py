"""One page per server and one per service: what is open, what happened lately, what is muted.

Both read the labels of the incidents (`host`, `service.name`, ...), the same ones the incident list shows, so there is
no list of servers or services to keep: a name that has had an incident has a page; any other name shows the empty page.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.incidents.silences import SilenceService
from app.models import ActionJob, Incident, Silence
from app.web.activity import people_names
from app.web.incident_list import HOST_LABELS, SERVICE_LABELS, IncidentRow, to_row
from app.web.templating import render

router = APIRouter()
DAYS = 30
RECENT = 15
MAX_NAME = 200


@dataclass(frozen=True)
class Entity:
    kind: str  # server or service
    name: str
    labels: tuple[str, ...]


def _matches(entity: Entity, window: Silence) -> bool:
    return any(window.matchers.get(label) == entity.name for label in entity.labels)


async def _page(request: Request, entity: Entity) -> HTMLResponse:
    sessions: async_sessionmaker[AsyncSession] = request.app.state.sessions
    now = datetime.now(UTC)
    since = now - timedelta(days=DAYS)
    fits = or_(*(Incident.labels[label].astext == entity.name for label in entity.labels))
    async with sessions() as session:
        open_rows = (
            await session.scalars(select(Incident).where(fits, Incident.status == "open").order_by(Incident.started_at))
        ).all()
        past = (
            await session.scalars(
                select(Incident)
                .where(fits, Incident.status != "open", Incident.started_at > since)
                .order_by(Incident.started_at.desc())
            )
        ).all()
        jobs = (
            (
                await session.scalars(
                    select(ActionJob)
                    .where(ActionJob.host == entity.name)
                    .order_by(ActionJob.created_at.desc())
                    .limit(8)
                )
            ).all()
            if entity.kind == "server"
            else []
        )
    windows: SilenceService | None = getattr(request.app.state, "windows", None)
    muted = [w for w in (await windows.listing(ended_days=0))[0] if _matches(entity, w)] if windows else []
    days_with_incident = {i.started_at.astimezone(request.app.state.locale.tz).date() for i in (*open_rows, *past)}
    today = now.astimezone(request.app.state.locale.tz).date()
    strip = [
        (day, "failed" if day in days_with_incident else "ok")
        for day in (today - timedelta(days=n) for n in range(DAYS - 1, -1, -1))
    ]
    open_now: list[IncidentRow] = [to_row(i, now) for i in open_rows]
    context = {
        "entity": entity,
        "open": open_now,
        "recent": [to_row(i, now) for i in past[:RECENT]],
        "more": max(len(past) - RECENT, 0),
        "muted": muted,
        "jobs": jobs,
        "strip": strip,
        "days": DAYS,
        "worst": "problem" if any(r.incident.severity == "P1" for r in open_now) else "warn" if open_now else "ok",
        "people": people_names(request),
        "nav": "incidents",
    }
    return render(request, "entity.html", context)


@router.get("/servers/{name:path}", response_class=HTMLResponse)
async def server_page(name: str, request: Request) -> HTMLResponse:
    return await _page(request, Entity("server", name[:MAX_NAME], HOST_LABELS))


@router.get("/services/{name:path}", response_class=HTMLResponse)
async def service_page(name: str, request: Request) -> HTMLResponse:
    return await _page(request, Entity("service", name[:MAX_NAME], SERVICE_LABELS))
