"""The maintenance windows page: list, create, end.

The only writing routes of the web UI. The UI has no login, so a window made here could silence every page. Writing
therefore stays off until WEB_WRITE_TOKEN is set, and every request must carry that token (a form field). A request
whose `Origin` is not this host is refused as well, and every window made or ended here is announced in the ops
channel. Windows from Slack need no token: the Slack allow-list applies there.
"""

import hmac
import logging
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.incidents.silences import MAX_COMMENT, SilenceError, SilenceService, parse_duration, parse_matchers
from app.web.templating import render

log = logging.getLogger(__name__)
router = APIRouter()
MAX_BODY = 8 * 1024
WEB_AUTHOR = "web"


def _token_ok(request: Request, given: str) -> bool:
    token = request.app.state.web_write_token
    return token is not None and hmac.compare_digest(given.encode(), token.encode())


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
    names = getattr(request.app.state, "people", {})
    context = {
        "writable": request.app.state.web_write_token is not None,
        "author": lambda s: _author(s.author, s.source, names),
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


def _author(author: str, source: str, names: Mapping[str, str]) -> str:
    """Who made a window, as a name: Slack ids of the form <@U123> become the name from the rotation."""
    if source != "user":
        return "pikett"
    match = re.fullmatch(r"<@([A-Z0-9_]+)>", author)
    return names.get(match.group(1), "Slack") if match else author


def _what(matchers: Mapping[str, str]) -> str:
    return " ".join(f"`{key}={value}`" for key, value in sorted(matchers.items()))


async def _announce(request: Request, key: str, **values: Any) -> None:
    """Tell the ops channel: a window made from a page without a login must not go unnoticed."""
    chat = getattr(request.app.state, "chat", None)
    if chat is None:
        return
    locale = request.app.state.locale
    if "at" in values:
        values["at"] = locale.date_time(values["at"])
    try:
        await chat.post_ops(locale.t(key, **values))
    except Exception:
        log.exception("could not announce the maintenance window in the ops channel")


@router.get("/silences", response_class=HTMLResponse)
async def silences(request: Request) -> HTMLResponse:
    return await _page(request)


@router.post("/silences", response_model=None)
async def create_silence(request: Request) -> HTMLResponse | RedirectResponse:
    if not _same_origin(request):
        raise HTTPException(status_code=403, detail="cross-site request refused")
    fields = await _fields(request)
    if not _token_ok(request, fields.get("token", "")):
        return await _page(request, error="the token is missing or wrong", form={**fields, "token": ""}, status=403)
    try:
        matchers = parse_matchers(fields.get("matchers", "").replace(",", " ").split())
        duration = parse_duration(fields.get("duration", ""))
    except SilenceError as error:
        return await _page(request, error=error.text(request.app.state.locale), form=fields, status=400)
    window = await _service(request).create(matchers, duration, WEB_AUTHOR, fields.get("comment", ""))
    await _announce(request, "web.silences.announce_created", id=window.id, what=_what(matchers), at=window.ends_at)
    return RedirectResponse("/silences", status_code=303)


@router.post("/silences/{silence_id}/end")
async def end_silence(silence_id: int, request: Request) -> RedirectResponse:
    if not _same_origin(request):
        raise HTTPException(status_code=403, detail="cross-site request refused")
    if not _token_ok(request, (await _fields(request)).get("token", "")):
        raise HTTPException(status_code=403, detail="the token is missing or wrong")
    if not await _service(request).end(silence_id):
        raise HTTPException(status_code=404)
    await _announce(request, "web.silences.announce_ended", id=silence_id)
    return RedirectResponse("/silences", status_code=303)
