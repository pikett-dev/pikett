"""Reboot requests on the web pages: what a server's request looks like, and the approval in two steps.

The approval is the one of the Slack button: the same `ButtonActions`, allow-list and single use. The token of the
Slack button stays on the server; the URL names the request by its number.
"""

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Path, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.actions.watch import SILENT_AFTER
from app.i18n import Locale
from app.models import ActionAudit, ActionJob, RebootRequest, RunnerHeartbeat
from app.notify.base import LOG_CHANNEL
from app.notify.slack import LogNotifier
from app.security.reboot import ASK_FROM, ASK_UNTIL, REASON_LIMIT, SELF_REBOOT_AT, RebootRules, window_text
from app.web.identity import access, csrf_token, require_access
from app.web.incident_actions import checked_press
from app.web.templating import render

router = APIRouter()
Id = Annotated[int, Path(ge=1, le=2**63 - 1)]
SHOWN_PACKAGES = 6
NOTICE_FOR = timedelta(minutes=5)
FAILED_JOB = ("failed", "rejected", "expired")  # nothing else follows: one job per approval


@dataclass(frozen=True)
class RebootView:
    """The newest reboot request of a server, as a page shows it."""

    kind: str  # a state of `RebootRules`, or job_failed
    id: int
    host: str
    text: str  # the state in one sentence
    window: datetime | None
    when: str  # the window in words, "" before the question is posted
    packages: str
    caveat: str = ""  # why an open question may still lead nowhere
    done_at: datetime | None = None
    job_path: str = ""  # the action page of the job that failed

    @property
    def server_path(self) -> str:
        return f"/servers/{quote(self.host, safe='')}"

    def confirm_path(self, *, from_overview: bool = False) -> str:
        return f"{self.server_path}/reboot/{self.id}" + ("?from=overview" if from_overview else "")


def self_text(locale: Locale) -> str:
    return locale.t("web.reboot.self", own=SELF_REBOOT_AT.strftime("%H:%M"))


def packages_text(reason: str) -> str:
    names = [name for name in reason.split(", ") if name]
    if len(reason) >= REASON_LIMIT:  # stored cut off: the last name is a fragment and the total is unknown
        return ", ".join(names[:-1][:SHOWN_PACKAGES]) + " …"
    more = len(names) - SHOWN_PACKAGES
    return ", ".join(names[:SHOWN_PACKAGES]) + (f" +{more}" if more > 0 else "")


def _kind(request: Request, row: RebootRequest, now: datetime) -> str | None:
    if row.slack_channel == LOG_CHANNEL or isinstance(getattr(request.app.state, "chat", None), LogNotifier):
        return None  # no Slack: nobody was asked, so there is nothing to approve
    rules: RebootRules = request.app.state.reboot_rules
    return rules.state(row, now)


def view_of(
    request: Request, row: RebootRequest, now: datetime, heartbeat: datetime | None = None
) -> RebootView | None:
    kind = _kind(request, row, now)
    if kind is None:
        return None
    locale: Locale = request.app.state.locale
    when = window_text(locale, row.scheduled_for) if row.scheduled_for else ""
    people: dict[str, str] = getattr(request.app.state, "people", {})
    moment = row.done_at or row.approved_at
    text = locale.t(
        f"web.reboot.{kind}",
        when=when,
        who=people.get(row.approved_by or "", row.approved_by or ""),
        at=locale.date_time(moment) if moment else "",
        start=ASK_FROM.strftime("%H:%M"),
        end=ASK_UNTIL.strftime("%H:%M"),
        own=SELF_REBOOT_AT.strftime("%H:%M"),
    )
    return RebootView(
        kind, row.id, row.host, text, row.scheduled_for, when, packages_text(row.reason), done_at=row.done_at
    )


async def _view(request: Request, session: AsyncSession, row: RebootRequest, now: datetime) -> RebootView | None:
    """The view of one server's request, with a word of caution when its runner is quiet."""
    view = view_of(request, row, now)
    if view is not None and view.kind in ("approved", "slot_passed"):
        view = await _with_failed_job(request, session, view)
    if view is None or view.kind not in ("open", "approved"):
        return view
    seen = await session.get(RunnerHeartbeat, row.host)
    if seen is not None and now - seen.last_seen_at <= SILENT_AFTER:
        return view
    return replace(view, caveat=request.app.state.locale.t("web.reboot.runner_silent"))


async def _with_failed_job(request: Request, session: AsyncSession, view: RebootView) -> RebootView:
    """The view of an approval whose reboot job failed, was rejected or ran out; else the view as it is. The job's
    output stays on the action page."""
    job = await session.scalar(
        select(ActionJob).where(ActionJob.reboot_request_id == view.id, ActionJob.status.in_(FAILED_JOB))
    )
    if job is None:
        return view
    locale: Locale = request.app.state.locale
    ended = job.finished_at
    if ended is None:  # an expired job has no end of its own, and can be retired before `expires_at`
        ended = await session.scalar(
            select(func.max(ActionAudit.at)).where(ActionAudit.job_id == job.id, ActionAudit.event == "expired")
        )
    text = locale.t(f"web.reboot.job_{job.status}", at=locale.date_time(ended or job.expires_at))
    return replace(view, kind="job_failed", text=text, job_path=f"/ops/actions/{job.id}")


async def latest(request: Request, session: AsyncSession, host: str, now: datetime) -> RebootView | None:
    row = await session.scalar(
        select(RebootRequest).where(RebootRequest.host == host).order_by(RebootRequest.id.desc()).limit(1)
    )
    return await _view(request, session, row, now) if row else None


async def open_questions(request: Request, session: AsyncSession, now: datetime) -> list[RebootView]:
    """The posted questions that wait for an approval, also those of a server that nothing can reboot."""
    rows = await session.scalars(
        select(RebootRequest)
        .where(RebootRequest.status == "asked", RebootRequest.slack_ts.is_not(None), RebootRequest.expires_at > now)
        .order_by(RebootRequest.host)
    )
    views = [view_of(request, row, now) for row in rows]
    return [view for view in views if view and view.kind in ("open", "no_runner")]


def attention(request: Request, view: RebootView, now: datetime) -> tuple[str, str]:
    """Title and reason of the entry under what needs the reader."""
    locale: Locale = request.app.state.locale
    if view.kind != "open":
        return locale.t("web.reboot.attention_blocked", host=view.host), view.text
    reason = locale.t("web.reboot.attention_reason", when=view.when, remaining=remaining(locale, view.window, now))
    return locale.t("web.reboot.attention", host=view.host), " · ".join(
        part for part in (reason, view.packages) if part
    )


def remaining(locale: Locale, window: datetime | None, now: datetime) -> str:
    """ "in 3 days", "in 20 h" or, close to the window, minutes."""
    if window is None or window <= now:
        return ""
    left = window - now
    hours = int(left.total_seconds() // 3600)
    if hours >= 48:
        return locale.t("web.reboot.in_days", n=hours // 24)
    return locale.t("web.reboot.in", d=locale.hours(left) if hours >= 2 else locale.duration(left))


async def approved_notice(
    request: Request, session: AsyncSession, request_id: int | None, host: str | None = None
) -> str:
    """The line after a press. It comes from the stored request, so a made-up address shows nothing, and only while
    the press is recent: the overview reloads itself with the same address."""
    if request_id is None:
        return ""
    row = await session.get(RebootRequest, request_id)
    if row is None or row.status != "approved" or row.scheduled_for is None or row.approved_at is None:
        return ""
    if (host is not None and row.host != host) or datetime.now(UTC) - row.approved_at > NOTICE_FOR:
        return ""
    locale: Locale = request.app.state.locale
    return locale.t("web.reboot.notice", host=row.host, when=window_text(locale, row.scheduled_for))


@router.api_route("/servers/{name:path}/reboot/{request_id}", methods=["GET", "POST"], response_model=None)
async def approve_reboot(
    name: str,
    request_id: Id,
    request: Request,
    source: Annotated[str, Query(alias="from")] = "",
) -> HTMLResponse | RedirectResponse:
    user, slack_id = require_access(request)
    locale: Locale = request.app.state.locale
    sessions: async_sessionmaker[AsyncSession] = request.app.state.sessions
    now = datetime.now(UTC)

    async def load() -> tuple[RebootRequest, RebootView]:
        async with sessions() as session:
            row = await session.get(RebootRequest, request_id)
            view = await _view(request, session, row, now) if row is not None and row.host == name else None
        if row is None or view is None:
            raise HTTPException(status_code=404, detail=locale.t("web.reboot.not_found"))
        return row, view

    row, view = await load()
    from_overview = source == "overview"
    back = "/ops" if from_overview else view.server_path  # nothing else: no redirect to an address from outside
    scope = f"reboot/{row.id}"  # a token is good for this one request only
    error = ""
    if request.method == "POST":
        buttons = await checked_press(request, user, scope)
        if view.kind in ("no_runner", "self", "obsolete", "job_failed"):
            error = view.text
        else:
            error = await buttons.handle_reboot(slack_id, f"{row.id}:{row.token}") or ""
        if not error:
            return RedirectResponse(f"{back}?approved={row.id}", status_code=303)
        row, view = await load()  # what happened in the meantime, with the name of who approved
    context = {
        "reboot": view,
        "back": back,
        "target": view.confirm_path(from_overview=from_overview),
        "token": csrf_token(request, user, scope),
        "error": error,
        "remaining": remaining(locale, view.window, now),
        "nav": "ops" if from_overview else "incidents",
        "login": user.login,
    }
    response = render(request, "reboot_confirm.html", context)
    response.status_code = 400 if error else 200
    response.headers["Cache-Control"] = "no-store"
    return response


def link(request: Request, view: RebootView) -> str:
    """Where the overview sends a reader: to the confirmation for who may approve, else to the server."""
    if view.kind == "open" and access(request).can_act:
        return view.confirm_path(from_overview=True)
    return view.server_path
