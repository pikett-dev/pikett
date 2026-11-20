import json
import logging
import time
from collections import defaultdict, deque
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from app.incidents.service import IncidentService
from app.inputs import InputAdapter, InputError

log = logging.getLogger(__name__)
router = APIRouter()

REQUESTS_PER_MINUTE = 60  # per source: a hook that is called more often than this is broken or abused
REJECT_LOG_EVERY = 60.0  # seconds: a flood of refused requests writes one log line a minute, not one each


class Guard:
    """Counts the requests of each source (a sliding minute) and throttles the log line of refused ones."""

    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._last_reject_log: dict[str, float] = {}

    def too_many(self, source: str, now: float) -> bool:
        hits = self._hits[source]
        while hits and now - hits[0] > 60:
            hits.popleft()
        if len(hits) >= REQUESTS_PER_MINUTE:
            return True
        hits.append(now)
        return False

    def should_log_reject(self, source: str, now: float) -> bool:
        if now - self._last_reject_log.get(source, -REJECT_LOG_EVERY) >= REJECT_LOG_EVERY:
            self._last_reject_log[source] = now
            return True
        return False


def _guard(request: Request) -> Guard:
    guard: Guard | None = getattr(request.app.state, "input_guard", None)
    if guard is None:
        guard = request.app.state.input_guard = Guard()
    return guard


@router.post("/api/v2/inputs/{source}", response_model=None)
async def receive_input(source: str, request: Request) -> dict[str, int]:
    """One endpoint for the optional sources (Sentry, GlitchTip, GitHub, Bitbucket). A source whose secret is not set
    does not exist (404); a request that fails its check is refused before the body is read as JSON (401)."""
    adapters: dict[str, InputAdapter] = getattr(request.app.state, "inputs", {})
    adapter = adapters.get(source)
    if adapter is None:
        raise HTTPException(404)
    guard = _guard(request)
    if guard.too_many(source, time.monotonic()):
        raise HTTPException(429, "too many requests")
    body = await request.body()
    headers = {key.lower(): value for key, value in request.headers.items()}
    if not adapter.verify(body, headers, dict(request.query_params)):
        client = request.client.host if request.client else "unknown"
        if guard.should_log_reject(source, time.monotonic()):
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
