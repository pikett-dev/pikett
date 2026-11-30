"""Instant metric values for the server and service pages: short, optional, never a reason for a page to fail."""

import asyncio
import logging
import math
from datetime import datetime

from app.agent.errors import SourceError
from app.agent.ports import MetricSource

log = logging.getLogger(__name__)
TIMEOUT_SECONDS = 4.0


async def instant_values(metrics: MetricSource, query: str, at: datetime) -> list[tuple[dict[str, str], float]] | None:
    """(labels, value) per series; [] when there is no data, None when the source did not answer."""
    try:
        data = await asyncio.wait_for(metrics.instant(query, at), TIMEOUT_SECONDS)
        found = []
        for series in data.get("result") or []:
            value = float(series["value"][1])
            if math.isfinite(value):
                found.append((dict(series.get("metric") or {}), value))
        return found
    except (SourceError, TimeoutError, OSError):
        log.warning("no metric values for the page: the metric source did not answer")
        return None
    except (KeyError, IndexError, TypeError, ValueError):
        log.warning("no metric values for the page: unexpected answer from the metric source")
        return None
