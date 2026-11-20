"""The maintenance windows page: list, create, end.

The only writing routes of the web UI. The UI has no login (it is reachable only through the tailnet), so a request
that does not come from this very page is refused: the browser's `Origin` must be this host, which keeps another
site from making a visitor's browser create or end windows.
"""

from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.incidents.silences import MAX_COMMENT, SilenceError, SilenceService, parse_duration, parse_matchers
from app.web.templating import render

router = APIRouter()
MAX_BODY = 8 * 1024
WEB_AUTHOR = "web"


def _same_origin(request: Request) -> bool:
    origin = request.headers.get("origin")
    if not origin:
        return False
    return urlsplit(origin).netloc == request.headers.get("host")


async def _fields(request: Request) -> dict[str, str]:
    body = await request.body()
    if len(body) > MAX_BODY:
        raise HTTPException(status_code=413)
    return {key: values[0] for key, values in parse_qs(body.decode("utf-8", "replace")).items()}


def _service(request: Request) -> SilenceService:
    service: SilenceService | None = getattr(request.app.state, "windows", None)
    if service is None:
        raise HTTPException(status_code=404)
    return service


async def _page(
    request: Request, *, error: str = "", form: dict[str, str] | None = None, status: int = 200
) -> HTMLResponse:
    active, ended = await _service(request).listing()
    context = {
        "active": active,
        "ended": ended,
        "error": error,
        "form": form or {},
        "now": datetime.now(UTC),
        "max_comment": MAX_COMMENT,
    }
    response = render(request, "silences.html", context)
    response.status_code = status
    return response


@router.get("/silences", response_class=HTMLResponse)
async def silences(request: Request) -> HTMLResponse:
    return await _page(request)


@router.post("/silences", response_model=None)
async def create_silence(request: Request) -> HTMLResponse | RedirectResponse:
    if not _same_origin(request):
        raise HTTPException(status_code=403, detail="cross-site request refused")
    fields = await _fields(request)
    try:
        matchers = parse_matchers(fields.get("matchers", "").replace(",", " ").split())
        duration = parse_duration(fields.get("duration", ""))
    except SilenceError as error:
        return await _page(request, error=str(error), form=fields, status=400)
    await _service(request).create(matchers, duration, WEB_AUTHOR, fields.get("comment", ""))
    return RedirectResponse("/silences", status_code=303)


@router.post("/silences/{silence_id}/end")
async def end_silence(silence_id: int, request: Request) -> RedirectResponse:
    if not _same_origin(request):
        raise HTTPException(status_code=403, detail="cross-site request refused")
    if not await _service(request).end(silence_id):
        raise HTTPException(status_code=404)
    return RedirectResponse("/silences", status_code=303)
