import logging
import re
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.service import AnalysisService
from app.models import ActionJob, FixPr, Incident, IncidentAlert, IncidentAnalysis, IncidentEvent
from app.rules import RuleSource
from app.web import activity
from app.web.activity import people_names
from app.web.incident_list import STATES, load_page
from app.web.templating import render

log = logging.getLogger(__name__)
router = APIRouter()


router.include_router(activity.router)


def named(text: str, people: dict[str, str]) -> str:
    """A timeline detail with the Slack user ids it mentions replaced by names; unknown ids stay as they are."""
    if not people:
        return text
    ids = "|".join(re.escape(user_id) for user_id in sorted(people, key=len, reverse=True))
    return re.sub(rf"(?<![\w])({ids})(?![\w])", lambda match: people[match.group(1)], text)


@router.get("/incidents", response_class=HTMLResponse)
async def incident_list(request: Request, state: str = "all", page: int = Query(1, ge=1, le=10_000)) -> HTMLResponse:
    sessions: async_sessionmaker[AsyncSession] = request.app.state.sessions
    state = state if state in STATES else "all"
    async with sessions() as session:
        rows, has_older = await load_page(session, state, page, datetime.now(UTC))
    context = {"rows": rows, "state": state, "page": page, "has_older": has_older, "people": people_names(request)}
    return render(request, "incidents.html", context)


@router.get("/incidents/{incident_id}", response_class=HTMLResponse)
async def incident_detail(incident_id: int, request: Request) -> HTMLResponse:
    sessions: async_sessionmaker[AsyncSession] = request.app.state.sessions
    async with sessions() as session:
        incident = await session.get(Incident, incident_id)
        if incident is None:
            raise HTTPException(status_code=404, detail=request.app.state.locale.t("web.error.incident_not_found"))
        events = (
            await session.scalars(
                select(IncidentEvent).where(IncidentEvent.incident_id == incident_id).order_by(IncidentEvent.at)
            )
        ).all()
        alerts = (
            await session.scalars(
                select(IncidentAlert).where(IncidentAlert.incident_id == incident_id).order_by(IncidentAlert.id)
            )
        ).all()
        analyses = (
            await session.scalars(
                select(IncidentAnalysis)
                .where(IncidentAnalysis.incident_id == incident_id)
                .order_by(IncidentAnalysis.started_at.desc())
                .limit(5)
            )
        ).all()
        actions = (
            await session.scalars(
                select(ActionJob).where(ActionJob.incident_id == incident_id).order_by(ActionJob.created_at.desc())
            )
        ).all()
        fixes = (
            await session.scalars(select(FixPr).where(FixPr.incident_id == incident_id).order_by(FixPr.id.desc()))
        ).all()
    rules: RuleSource | None = getattr(request.app.state, "rules", None)
    alertname = incident.labels.get("alertname", "")
    rule = await rules.find(alertname) if rules is not None and alertname else None
    agent: AnalysisService | None = getattr(request.app.state, "analysis", None)
    budget = None
    if agent is not None:
        try:
            budget = await agent.budget_status()
        except Exception:  # the incident itself is more important than the budget line
            log.exception("could not read the budget for the incident page")
    people = people_names(request)
    context = {
        "people": people,
        "details": {e.id: named(e.detail, people) for e in events},
        "incident": incident,
        "alertname": alertname,
        "alerts": alerts if len(alerts) > 1 else [],  # an incident of one alert has nothing to group
        "rule": rule,
        "events": events,
        "analyses": analyses,
        "budget": budget,
        "actions": actions,
        "fixes": fixes,
    }
    return render(request, "incident.html", context)
