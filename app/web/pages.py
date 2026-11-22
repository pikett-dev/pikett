from datetime import UTC, datetime

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.web import activity, incident_page
from app.web.activity import people_names
from app.web.incident_list import STATES, load_page
from app.web.templating import render

router = APIRouter()


router.include_router(activity.router)
router.include_router(incident_page.router)


@router.get("/incidents", response_class=HTMLResponse)
async def incident_list(request: Request, state: str = "all", page: int = Query(1, ge=1, le=10_000)) -> HTMLResponse:
    sessions: async_sessionmaker[AsyncSession] = request.app.state.sessions
    state = state if state in STATES else "all"
    async with sessions() as session:
        rows, has_older = await load_page(session, state, page, datetime.now(UTC))
    context = {"rows": rows, "state": state, "page": page, "has_older": has_older, "people": people_names(request)}
    return render(request, "incidents.html", context)
