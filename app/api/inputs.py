import json
import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from app.incidents.service import IncidentService
from app.inputs import InputAdapter, InputError

log = logging.getLogger(__name__)
router = APIRouter()


@router.post("/api/v2/inputs/{source}", response_model=None)
async def receive_input(source: str, request: Request) -> dict[str, int]:
    """One endpoint for the optional sources (Sentry, GlitchTip, GitHub, Bitbucket). A source whose secret is not set
    does not exist (404); a request that fails its check is refused before the body is read as JSON (401)."""
    adapters: dict[str, InputAdapter] = getattr(request.app.state, "inputs", {})
    adapter = adapters.get(source)
    if adapter is None:
        raise HTTPException(404)
    body = await request.body()
    headers = {key.lower(): value for key, value in request.headers.items()}
    if not adapter.verify(body, headers, dict(request.query_params)):
        client = request.client.host if request.client else "unknown"
        log.warning("input %s: rejected a request from %s (wrong or missing signature or token)", source, client)
        raise HTTPException(401, "wrong or missing signature or token")
    service: IncidentService = request.app.state.service
    try:
        payload: Any = json.loads(body)
        if not isinstance(payload, dict):
            raise InputError("the body is not a JSON object")
        alerts = adapter.parse(payload, headers, service.now())
    except (ValueError, InputError) as error:  # json.JSONDecodeError is a ValueError
        raise HTTPException(400, str(error)[:200]) from None
    if alerts:
        await service.handle_alerts(alerts)
    return {"alerts": len(alerts)}
