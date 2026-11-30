"""The incident page and its live part.

The page answers four things at the top: what is wrong, since when, who has it, what to do next. Under it come the
curve, the alerts, the AI analyses and one timeline. The part that changes while someone watches is rendered as a
fragment (`/incidents/{id}/live`) that a small script swaps in; without the script the page is the same, just not
refreshed.
"""

import logging
import re
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.actions.approvals import describe_params
from app.agent.ports import Deployment
from app.agent.service import AnalysisService
from app.models import ActionAudit, ActionJob, FixPr, Incident, IncidentAlert, IncidentAnalysis, IncidentEvent
from app.rules import RuleSource
from app.web import incident_actions
from app.web.curve import AROUND, Curve, CurveSource, deploys_of
from app.web.deploys import DeployFeed
from app.web.identity import access
from app.web.incident_list import SERVICE_LABELS
from app.web.incident_timeline import build as build_timeline
from app.web.templating import render

log = logging.getLogger(__name__)
router = APIRouter()
CURVE_TTL = 30.0  # seconds; the live fragment is polled, the metric source should not be
CURVE_CACHE_MAX = 64
REOPEN_WATCH = timedelta(minutes=30)  # a resolved incident may fire again, keep refreshing that long


def named(text: str, people: dict[str, str]) -> str:
    """A timeline detail with the Slack user ids it mentions replaced by names; unknown ids stay as they are."""
    if not people:
        return text
    ids = "|".join(re.escape(user_id) for user_id in sorted(people, key=len, reverse=True))
    return re.sub(rf"(?<![\w])({ids})(?![\w])", lambda match: people[match.group(1)], text)


def recommended_action(analyses: list[IncidentAnalysis]) -> str:
    """The "do this now" line of the newest finished analysis, or "" when there is none."""
    for run in analyses:  # newest first
        if run.status != "failed" and run.analysis and run.analysis.get("immediate_action"):
            return str(run.analysis["immediate_action"])
    return ""


async def _curve(
    request: Request, incident: Incident, expression: str, now: datetime, deploys: list[Deployment]
) -> Curve | None:
    source: CurveSource | None = getattr(request.app.state, "curve", None)
    if source is None or not expression:
        return None
    cache: dict[tuple[int, str], tuple[float, Curve | None]] = request.app.state.curve_cache
    key = (incident.id, expression)
    cached = cache.get(key)
    if cached and time.monotonic() - cached[0] < CURVE_TTL:
        return cached[1]
    curve = await source.for_incident(
        expression, dict(incident.labels), incident.started_at, incident.resolved_at, now, deploys
    )
    if len(cache) >= CURVE_CACHE_MAX:
        cache.pop(next(iter(cache)))
    cache[key] = (time.monotonic(), curve)
    return curve


async def load(request: Request, incident_id: int) -> dict[str, Any]:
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
        checks = (
            await session.scalars(
                select(ActionAudit).where(
                    ActionAudit.job_id.in_([job.id for job in actions]), ActionAudit.event.startswith("verify_")
                )
            )
        ).all()
    locale = request.app.state.locale
    now = datetime.now(UTC)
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
    people: dict[str, str] = getattr(request.app.state, "people", {})
    details = {e.id: named(e.detail, people) for e in events}
    resolved = incident.status == "resolved"
    oncall = getattr(request.app.state, "oncall", None)
    on_call = oncall.current.primary(now) if oncall is not None and not resolved else None
    granted = access(request)
    running = any(run.status == "running" for run in analyses)
    # Only the deploys around the incident belong on its timeline.
    first, last = incident.started_at - AROUND, (incident.resolved_at or now) + AROUND
    feed: DeployFeed | None = getattr(request.app.state, "deploys", None)
    has_service = any(incident.labels.get(key) for key in SERVICE_LABELS)  # else no deploy can match
    deploys = deploys_of(await feed.read() if feed and has_service else None, dict(incident.labels))
    nearby = [d for d in deploys if first <= (d.finished_at or d.created_at) <= last]
    applications = request.app.state.settings.runner_applications
    return {
        "params": {job.id: describe_params(locale, job, applications.get(job.host)) for job in actions},
        "watch": not resolved
        or (incident.resolved_at is not None and now - incident.resolved_at < REOPEN_WATCH)
        or running,
        "people": people,
        "details": details,
        "incident": incident,
        "alertname": alertname,
        "alerts": alerts if len(alerts) > 1 else [],  # an incident of one alert has nothing to group
        "rule": rule,
        "events": events,
        "analyses": analyses,
        "budget": budget,
        "actions": actions,
        "fixes": fixes,
        "now": now,
        "resolved": resolved,
        "age": (incident.resolved_at or now) - incident.started_at,
        "on_call": on_call.name if on_call else "",
        "next_step": recommended_action(list(analyses)),
        "running": running,
        "proposed": [job for job in actions if job.status == "proposed"],
        "timeline": build_timeline(locale, events, details, analyses, actions, fixes, people, nearby, checks),
        "curve": await _curve(request, incident, rule.expression if rule else "", now, deploys),
        "access": granted,
        "agent_on": agent is not None,
        "nav": "incidents",
    }


@router.get("/incidents/{incident_id}", response_class=HTMLResponse)
async def incident_detail(incident_id: incident_actions.Id, request: Request, done: str = "") -> HTMLResponse:
    context = await load(request, incident_id)
    context["done"] = done if done in incident_actions.NOTICES else ""
    return render(request, "incident.html", context)


@router.get("/incidents/{incident_id}/live", response_class=HTMLResponse)
async def incident_live(incident_id: incident_actions.Id, request: Request) -> HTMLResponse:
    response = render(request, "incident_live.html", await load(request, incident_id))
    response.headers["Cache-Control"] = "no-store"
    return response
