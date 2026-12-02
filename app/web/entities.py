"""One page per server and one per service: what is open, what happened lately, what is muted.

Both read the labels of the incidents (`host`, `service.name`, ...), the same ones the incident list shows, so there is
no list of servers or services to keep: every name has a page, and a part with no data says so. The server page adds
what the collector and the runner reported, the service page error rate, p95 and deploys.
"""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.incidents.silences import SilenceService
from app.models import ActionJob, Incident, Silence
from app.web import reboots, server_facts, service_facts
from app.web.activity import people_names
from app.web.identity import access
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


async def _page(request: Request, entity: Entity, approved: int | None = None) -> HTMLResponse:
    sessions: async_sessionmaker[AsyncSession] = request.app.state.sessions
    now = datetime.now(UTC)
    since = now - timedelta(days=DAYS)
    fits = or_(*(Incident.labels[label].astext == entity.name for label in entity.labels))
    async with sessions() as session:
        open_rows = (
            await session.scalars(select(Incident).where(fits, Incident.status == "open").order_by(Incident.started_at))
        ).all()
        closed = (fits, Incident.status != "open", Incident.started_at > since)
        past = (
            await session.scalars(select(Incident).where(*closed).order_by(Incident.started_at.desc()).limit(RECENT))
        ).all()
        total = await session.scalar(select(func.count()).select_from(Incident).where(*closed)) or 0
        started = (await session.scalars(select(Incident.started_at).where(fits, Incident.started_at > since))).all()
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
    tz = request.app.state.locale.tz
    days_with_incident = {moment.astimezone(tz).date() for moment in (*started, *(i.started_at for i in open_rows))}
    today = now.astimezone(tz).date()
    facts = resources = service = reboot = None
    notice = ""
    metrics = getattr(request.app.state, "metrics", None)
    if entity.kind == "server":
        async with sessions() as session:
            facts, resources = await asyncio.gather(
                server_facts.load(session, entity.name, tz), server_facts.resources(metrics, entity.name, now)
            )
            reboot = await reboots.latest(request, session, entity.name, now)
            notice = await reboots.approved_notice(request, session, approved, entity.name)
    else:
        service = await service_facts.load(metrics, getattr(request.app.state, "deploys", None), entity.name, now)
    strip = [
        (day, "failed" if day in days_with_incident else "ok")
        for day in (today - timedelta(days=n) for n in range(DAYS - 1, -1, -1))
    ]
    open_now: list[IncidentRow] = [to_row(i, now) for i in open_rows]
    context = {
        "entity": entity,
        "open": open_now,
        "recent": [to_row(i, now) for i in past],
        "more": max(total - RECENT, 0),
        "facts": facts,
        "reboot": reboot,
        "reboot_access": access(request),
        "self_reboot": reboots.self_text(request.app.state.locale)
        if entity.name in request.app.state.settings.self_rebooting_hosts
        else "",
        "notice": notice,
        "resources": resources,
        "service": service,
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
async def server_page(
    name: str, request: Request, approved: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None
) -> HTMLResponse:
    return await _page(request, Entity("server", name[:MAX_NAME], HOST_LABELS), approved)


@router.get("/services/{name:path}", response_class=HTMLResponse)
async def service_page(name: str, request: Request) -> HTMLResponse:
    return await _page(request, Entity("service", name[:MAX_NAME], SERVICE_LABELS))
