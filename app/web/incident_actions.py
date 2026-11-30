"""The buttons of the incident page: take over, mute, analyze, approve a runbook or fix PR, rate an analysis.

They call the same `ButtonActions` as Slack, so the allow-list, the events and the Slack message stay one thing. Each
press is two steps: a page that says what will happen, then a POST that carries a CSRF token and comes from BASE_URL.
The routes are closed until WEB_ACTIONS is on and the visitor is known (app/web/identity.py).
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.actions.approvals import describe_params
from app.models import ActionJob, FixPr, Incident, IncidentAnalysis
from app.notify.blocks import FEEDBACK_ACTIONS
from app.notify.slack import ButtonActions
from app.web.identity import WebUser, access, csrf_ok, csrf_token, read_form, require_own_origin
from app.web.templating import render
from runner.catalog import Catalog

router = APIRouter()
Id = Annotated[int, Path(ge=1, le=2**63 - 1)]

# web action name -> the Slack action id that ButtonActions knows
SIMPLE = {
    "ack": "incident_ack",
    "silence_1h": "incident_silence_1h",
    "silence_24h": "incident_silence_24h",
    "analyze": "incident_analyze",
    "analyze_deep": "incident_analyze_deep",
}
RATINGS = {verdict: action_id for action_id, verdict in FEEDBACK_ACTIONS.items()}  # helpful, not_helpful
RUNBOOK, FIXPR = "approve", "fixpr"
NOTICES = {*SIMPLE, *RATINGS, RUNBOOK, FIXPR}


@dataclass(frozen=True)
class Press:
    """One thing a person can confirm."""

    name: str  # the i18n key stem of the button and its explanation
    path: str  # below /incidents/<id>/
    run: Callable[[ButtonActions, str], Awaitable[str | None]]  # (buttons, Slack user id) -> error
    values: dict[str, str] = field(default_factory=dict)  # placeholders of the explanation
    detail: str = ""  # what exactly is acted on (parameters, the diff)
    heading: str = ""  # instead of "<button>?"


def _not_found(request: Request) -> HTTPException:
    return HTTPException(status_code=404, detail=request.app.state.locale.t("web.error.incident_not_found"))


def _require_access(request: Request) -> tuple[WebUser, str]:
    """The visitor who may press, with their Slack id; else 403."""
    granted = access(request)
    if not granted.can_act or granted.user is None or granted.user.slack_id is None:
        raise HTTPException(status_code=403, detail=request.app.state.locale.t(granted.reason))
    return granted.user, granted.user.slack_id


async def _handle(request: Request, incident_id: int, press: Press) -> HTMLResponse | RedirectResponse:
    user, slack_id = _require_access(request)
    sessions: async_sessionmaker[AsyncSession] = request.app.state.sessions
    async with sessions() as session:
        incident = await session.get(Incident, incident_id)
    if incident is None:
        raise _not_found(request)
    scope = f"{incident_id}/{press.path}"  # a token is good for this one thing only
    error = ""
    if request.method == "POST":
        require_own_origin(request)
        fields = await read_form(request, 2 * 1024)
        if not csrf_ok(request, user, scope, fields.get("token", "")):
            raise HTTPException(status_code=403, detail=request.app.state.locale.t("web.actions.bad_token"))
        buttons: ButtonActions | None = getattr(request.app.state, "button_actions", None)
        if buttons is None:
            raise HTTPException(status_code=404)
        error = await press.run(buttons, slack_id) or ""
        if not error:
            return RedirectResponse(f"/incidents/{incident_id}?done={press.name}", status_code=303)
    context = {
        "incident": incident,
        "press": press,
        "target": f"/incidents/{scope}",
        "token": csrf_token(request, user, scope),
        "error": error,
        "nav": "incidents",
        "login": user.login,
    }
    response = render(request, "incident_confirm.html", context)
    response.status_code = 400 if error else 200
    response.headers["Cache-Control"] = "no-store"
    return response


@router.api_route("/incidents/{incident_id}/do/{name}", methods=["GET", "POST"], response_model=None)
async def do_action(incident_id: Id, name: str, request: Request) -> HTMLResponse | RedirectResponse:
    if name not in SIMPLE:
        raise HTTPException(status_code=404)
    press = Press(name, f"do/{name}", lambda buttons, user: buttons.handle(user, SIMPLE[name], incident_id))
    return await _handle(request, incident_id, press)


@router.api_route("/incidents/{incident_id}/approve/{job_id}", methods=["GET", "POST"], response_model=None)
async def approve_runbook(incident_id: Id, job_id: str, request: Request) -> HTMLResponse | RedirectResponse:
    _require_access(request)
    sessions: async_sessionmaker[AsyncSession] = request.app.state.sessions
    async with sessions() as session:
        job = await session.scalar(
            select(ActionJob).where(ActionJob.action_id == job_id, ActionJob.incident_id == incident_id)
        )
    if job is None:
        raise _not_found(request)
    locale = request.app.state.locale
    applications = request.app.state.settings.runner_applications.get(job.host)
    catalog: Catalog | None = getattr(request.app.state, "catalog", None)
    book = catalog.runbooks.get(job.runbook) if catalog else None
    title = book.text("title", locale.language) if book else job.runbook
    risk = locale.label("actions.risk", book.risk) if book else locale.t("web.actions.risk_unknown")
    press = Press(
        RUNBOOK,
        f"approve/{job_id}",
        lambda buttons, user: buttons.handle_runbook(user, job_id),
        {"title": title, "runbook": job.runbook, "host": job.host, "risk": risk},
        describe_params(locale, job, applications),
        locale.t("web.actions.heading.approve", title=title, host=job.host),
    )
    return await _handle(request, incident_id, press)


@router.api_route("/incidents/{incident_id}/fixpr/{fix_id}", methods=["GET", "POST"], response_model=None)
async def approve_fix(incident_id: Id, fix_id: Id, request: Request) -> HTMLResponse | RedirectResponse:
    """The token of the Slack button stays on the server: the URL names the fix by its number."""
    _require_access(request)
    sessions: async_sessionmaker[AsyncSession] = request.app.state.sessions
    async with sessions() as session:
        fix = await session.scalar(select(FixPr).where(FixPr.id == fix_id, FixPr.incident_id == incident_id))
    if fix is None:
        raise _not_found(request)
    token = fix.token
    press = Press(
        FIXPR,
        f"fixpr/{fix_id}",
        lambda buttons, user: buttons.handle_fixpr(user, token),
        {"repo": fix.repo, "title": fix.title},
        fix.diff,
    )
    return await _handle(request, incident_id, press)


@router.api_route("/incidents/{incident_id}/rate/{analysis_id}/{verdict}", methods=["GET", "POST"], response_model=None)
async def rate_analysis(
    incident_id: Id, analysis_id: Id, verdict: str, request: Request
) -> HTMLResponse | RedirectResponse:
    _require_access(request)
    if verdict not in RATINGS:
        raise HTTPException(status_code=404)
    sessions: async_sessionmaker[AsyncSession] = request.app.state.sessions
    async with sessions() as session:
        found = await session.scalar(
            select(IncidentAnalysis.id).where(
                IncidentAnalysis.id == analysis_id, IncidentAnalysis.incident_id == incident_id
            )
        )
    if found is None:
        raise _not_found(request)
    press = Press(
        verdict,
        f"rate/{analysis_id}/{verdict}",
        lambda buttons, user: buttons.handle_feedback(user, RATINGS[verdict], str(analysis_id)),
    )
    return await _handle(request, incident_id, press)
