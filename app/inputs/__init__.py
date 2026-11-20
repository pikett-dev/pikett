"""More ways to open an incident than vmalert: error trackers, CI and Coolify.

Each source is a small adapter that checks who sent a request and maps its payload to the alert format the rest of
Pikett already speaks (`AlertIn`), so grouping, paging, windows and the analysis work the same for all of them. Every
source is off until its own setting is set. An alert from a source carries the label `input=<source>`: it fires once
instead of being renewed every minute like a vmalert alert, so it is closed by its own "fixed" event, or after
INPUT_TTL (app/incidents/service.py) when none comes.
"""

import hashlib
import hmac
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from app.i18n import Locale
from app.incidents.schemas import AlertIn

INPUT_LABEL = "input"
MAX_TEXT = 300  # longest label or annotation value taken from a payload


class InputError(ValueError):
    """A payload that is not what the source sends; answered with 400."""


class InputAdapter(Protocol):
    name: str

    def verify(self, body: bytes, headers: Mapping[str, str], query: Mapping[str, str]) -> bool:
        """Whether the request comes from the source (a signature or a token); constant time."""
        ...

    def parse(self, payload: dict[str, Any], headers: Mapping[str, str], now: datetime) -> list[AlertIn]:
        """The alerts of the payload. An event that is no alert (a ping, a build that started) gives none."""
        ...


def english() -> Locale:
    return Locale("en", ZoneInfo("UTC"))


def clip(value: object, limit: int = MAX_TEXT) -> str:
    """A payload value as short text; anything that is not text or a number is empty."""
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        return ""
    return str(value).strip()[:limit]


def signature_ok(secret: str, body: bytes, header: str) -> bool:
    """An HMAC-SHA256 hex digest of the body, plain or as `sha256=<hex>`, compared in constant time."""
    given = header.removeprefix("sha256=").strip().lower()
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return bool(given) and hmac.compare_digest(given.encode(), expected.encode())


def token_ok(secret: str, given: str) -> bool:
    return bool(given) and hmac.compare_digest(given.encode(), secret.encode())


def alert(
    labels: dict[str, str], annotations: dict[str, str], *, now: datetime, firing: bool = True, link: str = ""
) -> AlertIn:
    """An alert in the shape of vmalert's: firing has no end, a fixed one ends now."""
    return AlertIn(
        labels={key: value for key, value in labels.items() if value},
        annotations={key: value for key, value in annotations.items() if value},
        startsAt=now if firing else None,
        endsAt=None if firing else now,
        generatorURL=link[:500] or None,
    )
