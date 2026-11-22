"""The buttons of the incident page: take over, mute, analyze, approve a proposed runbook.

They call the same `ButtonActions` as Slack, so the allow-list, the events and the Slack message stay one thing. Each
press is two steps: a page that says what will happen, then a POST that carries a CSRF token and comes from this host.
The routes are closed until WEB_ACTIONS is on and the visitor is known (app/web/identity.py).
"""

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import ActionJob, Incident
from app.notify.slack import ButtonActions
from app.web.identity import Access, access, csrf_ok, csrf_token, read_form, require_same_origin
from app.web.templating import render

router = APIRouter()

# web action name -> the Slack action id that ButtonActions knows
SIMPLE = {
    "ack": "incident_ack",
    "silence_1h": "incident_silence_1h",
    "silence_24h": "incident_silence_24h",
    "analyze": "incident_analyze",
    "analyze_deep": "incident_analyze_deep",
}
RUNBOOK = "approve"
NOTICES = {"ack", "silence_1h", "silence_24h", "analyze", "analyze_deep", RUNBOOK}


def _buttons(request: Request) -> ButtonActions:
    buttons: ButtonActions | None = getattr(request.app.state, "button_actions", None)
    if buttons is None:
        raise HTTPException(status_code=404)
    return buttons


def _open(request: Request) -> Access:
    granted = access(request)
    if not granted.can_act or granted.user is None:
        raise HTTPException(status_code=403, detail=request.app.state.locale.t(granted.reason))
    return granted


async def _incident(request: Request, incident_id: int) -> Incident:
    sessions: async_sessionmaker[AsyncSession] = request.app.state.sessions
    async with sessions() as session:
        incident = await session.get(Incident, incident_id)
    if incident is None:
        raise HTTPException(status_code=404, detail=request.app.state.locale.t("web.error.incident_not_found"))
    return incident


def _confirm(
    request: Request, incident: Incident, name: str, scope: str, target: str, job: ActionJob | None, error: str = ""
) -> HTMLResponse:
    user = access(request).user
    assert user is not None  # noqa: S101 (checked by _open)
    context = {
        "incident": incident,
        "name": name,
        "job": job,
        "target": target,
        "token": csrf_token(request, user, scope),
        "error": error,
        "nav": "incidents",
        "login": user.login,
    }
    response = render(request, "incident_confirm.html", context)
    response.status_code = 400 if error else 200
    return response


async def _run(
    request: Request, incident_id: int, name: str, scope: str, target: str, job_id: str | None
) -> HTMLResponse | RedirectResponse:
    granted = _open(request)
    assert granted.user is not None and granted.user.slack_id is not None  # noqa: S101 (checked by _open)
    incident = await _incident(request, incident_id)
    job: ActionJob | None = None
    if job_id is not None:
        sessions: async_sessionmaker[AsyncSession] = request.app.state.sessions
        async with sessions() as session:
            job = await session.scalar(
                select(ActionJob).where(ActionJob.action_id == job_id, ActionJob.incident_id == incident_id)
            )
        if job is None:
            raise HTTPException(status_code=404)
    if request.method == "GET":
        return _confirm(request, incident, name, scope, target, job)
    require_same_origin(request)
    fields = await read_form(request, 2 * 1024)
    if not csrf_ok(request, granted.user, scope, fields.get("token", "")):
        raise HTTPException(status_code=403, detail=request.app.state.locale.t("web.actions.bad_token"))
    buttons = _buttons(request)
    slack_id = granted.user.slack_id
    if job_id is not None:
        error = await buttons.handle_runbook(slack_id, job_id)
    else:
        error = await buttons.handle(slack_id, SIMPLE[name], incident_id)
    if error:
        return _confirm(request, incident, name, scope, target, job, error)
    return RedirectResponse(f"/incidents/{incident_id}?done={name}", status_code=303)


@router.api_route("/incidents/{incident_id}/do/{name}", methods=["GET", "POST"], response_model=None)
async def do_action(incident_id: int, name: str, request: Request) -> HTMLResponse | RedirectResponse:
    if name not in SIMPLE:
        raise HTTPException(status_code=404)
    return await _run(request, incident_id, name, f"{name}:{incident_id}", f"/incidents/{incident_id}/do/{name}", None)


@router.api_route("/incidents/{incident_id}/approve/{job_id}", methods=["GET", "POST"], response_model=None)
async def approve_runbook(incident_id: int, job_id: str, request: Request) -> HTMLResponse | RedirectResponse:
    scope = f"{RUNBOOK}:{job_id}"
    return await _run(request, incident_id, RUNBOOK, scope, f"/incidents/{incident_id}/approve/{job_id}", job_id)
