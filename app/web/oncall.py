"""The on-call page and the calendar file. Read only: changes are made in Slack (`/pikett oncall ...`).

Names only. The Slack IDs and the ntfy topics (the topic is the password of a person's pushes) never leave the service.
"""

from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from app.oncall_ics import build_ics, segments
from app.oncall_store import OnCallProvider
from app.web.templating import render

router = APIRouter()
WEEKS = 12


def _provider(request: Request) -> OnCallProvider:
    provider: OnCallProvider | None = getattr(request.app.state, "oncall", None)
    if provider is None:
        raise HTTPException(status_code=404)
    return provider


@router.get("/oncall", response_class=HTMLResponse)
async def oncall_page(request: Request) -> HTMLResponse:
    oncall = _provider(request).current
    locale = request.app.state.locale
    now = datetime.now(UTC)
    first, second = oncall.primary(now), oncall.secondary(now)
    context = {
        "rotation": [p.name for p in oncall.rotation()],
        "now_name": first.name if first else "",
        "second": second.name if second else "",
        "weeks": segments(oncall, locale, now, WEEKS),
        "quiet": oncall.quiet(),
        "names": oncall.names(),
        "covers": [
            (oncall.names().get(c.slack_user_id, c.slack_user_id), c.starts_at, c.ends_at)
            for c in oncall.covers()
            if c.ends_at > now
        ],
    }
    return render(request, "oncall.html", context)


@router.get("/oncall.ics")
async def oncall_calendar(request: Request) -> Response:
    oncall = _provider(request).current
    body = build_ics(oncall, request.app.state.locale, datetime.now(UTC), weeks=WEEKS)
    return Response(
        body,
        media_type="text/calendar; charset=utf-8",
        headers={"Content-Disposition": 'inline; filename="oncall.ics"'},
    )
