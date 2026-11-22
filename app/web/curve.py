"""The curve on the incident page: the metric behind the alert rule, the threshold, and the deploys around the incident.

The data is a range query on VictoriaMetrics for the rule expression without its final comparison (`cpu > 90` is
drawn as `cpu` with a line at 90), cut down to the series that carry the labels of the incident. Everything here is
plain data and arithmetic: the page draws the SVG from it, and it fails quiet (None) when a source is unreachable.
"""

import asyncio
import logging
import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from app.agent.errors import SourceError
from app.agent.ports import ChangeSource, MetricSource

log = logging.getLogger(__name__)

WIDTH, HEIGHT = 640, 180
PAD_LEFT, PAD_RIGHT, PAD_TOP, PAD_BOTTOM = 44, 12, 14, 22
LEAD = timedelta(minutes=45)  # drawn before the incident started
TAIL = timedelta(minutes=10)  # drawn after it resolved
MAX_POINTS = 160
MAX_SERIES = 3
TIMEOUT_SECONDS = 3.0
_THRESHOLD = re.compile(r"^(?P<base>.+?)\s*(?P<op>>=|<=|==|!=|>|<)\s*(?P<value>-?\d+(?:\.\d+)?)\s*$", re.DOTALL)


@dataclass(frozen=True)
class Marker:
    x: float
    label: str  # "app 3f2a1c9" or the commit message start
    at: datetime


@dataclass(frozen=True)
class Series:
    labels: str
    path: str  # SVG path data
    last: float
    low: float
    high: float


@dataclass(frozen=True)
class Curve:
    series: list[Series]
    threshold_y: float | None
    threshold: float | None
    start_x: float  # where the incident started
    end_x: float | None  # where it resolved
    markers: list[Marker]
    y_ticks: list[tuple[float, str]]  # (y, label)
    first: datetime
    last: datetime


def split_threshold(expression: str) -> tuple[str, float | None]:
    """`node_load1 > 4` -> (`node_load1`, 4.0). An expression that does not end in a comparison with a number is
    returned as it is, without threshold."""
    match = _THRESHOLD.match(expression.strip())
    if match:
        return match["base"], float(match["value"])
    return expression.strip(), None


def _label_text(metric: dict[str, str]) -> str:
    parts = [f"{key}={value}" for key, value in sorted(metric.items()) if key not in ("__name__", "alertname")]
    return " ".join(parts[:3]) or metric.get("__name__", "")


def pick_series(result: list[dict[str, Any]], labels: dict[str, str]) -> list[dict[str, Any]]:
    """The series that fit the incident best (most labels equal), at most MAX_SERIES, without empty ones."""

    def score(item: dict[str, Any]) -> int:
        metric = item.get("metric", {})
        return sum(1 for key, value in labels.items() if metric.get(key) == value)

    usable = [item for item in result if _values(item)]
    return sorted(usable, key=score, reverse=True)[:MAX_SERIES]


def _values(item: dict[str, Any]) -> list[tuple[float, float]]:
    points = []
    for raw in item.get("values", []):
        try:
            at, value = float(raw[0]), float(raw[1])
        except (TypeError, ValueError, IndexError):
            continue
        if math.isfinite(value):
            points.append((at, value))
    return points[: MAX_POINTS * 4]


def _nice_ticks(low: float, high: float) -> tuple[float, float, list[float]]:
    if high - low < 1e-9:
        high, low = high + 1, low - 1
    raw = (high - low) / 3
    magnitude = 10 ** math.floor(math.log10(raw))
    step = next(m * magnitude for m in (1, 2, 2.5, 5, 10) if m * magnitude >= raw)
    bottom = math.floor(low / step) * step
    top = math.ceil(high / step) * step
    count = round((top - bottom) / step)
    return bottom, top, [bottom + i * step for i in range(count + 1)]


def _number(value: float) -> str:
    return f"{value:.0f}" if abs(value) >= 100 else f"{value:.3g}"


def build(
    items: list[dict[str, Any]],
    *,
    first: datetime,
    last: datetime,
    started: datetime,
    resolved: datetime | None,
    threshold: float | None,
    deploys: list[tuple[datetime, str]],
) -> Curve | None:
    """Turn query results into drawable numbers. None when there is nothing to draw."""
    drawn = [(item, _values(item)) for item in items]
    drawn = [(item, points) for item, points in drawn if points]
    if not drawn:
        return None
    values = [v for _, points in drawn for _, v in points] + ([threshold] if threshold is not None else [])
    bottom, top, ticks = _nice_ticks(min(values), max(values))
    t0, t1 = first.timestamp(), last.timestamp()
    plot_w, plot_h = WIDTH - PAD_LEFT - PAD_RIGHT, HEIGHT - PAD_TOP - PAD_BOTTOM

    def x_of(seconds: float) -> float:
        return round(PAD_LEFT + (seconds - t0) / (t1 - t0) * plot_w, 1)

    def y_of(value: float) -> float:
        return round(PAD_TOP + (top - value) / (top - bottom) * plot_h, 1)

    series = []
    for item, points in drawn:
        path = " ".join(f"{'M' if i == 0 else 'L'}{x_of(at)} {y_of(v)}" for i, (at, v) in enumerate(points))
        series.append(
            Series(
                _label_text(item.get("metric", {})),
                path,
                points[-1][1],
                min(v for _, v in points),
                max(v for _, v in points),
            )
        )
    markers = [Marker(x_of(at.timestamp()), label, at) for at, label in deploys if t0 <= at.timestamp() <= t1]
    return Curve(
        series=series,
        threshold_y=y_of(threshold) if threshold is not None else None,
        threshold=threshold,
        start_x=x_of(max(started.timestamp(), t0)),
        end_x=x_of(resolved.timestamp()) if resolved and resolved.timestamp() <= t1 else None,
        markers=markers,
        y_ticks=[(y_of(tick), _number(tick)) for tick in ticks],
        first=first,
        last=last,
    )


class CurveSource:
    """Reads the metric and the deploys for an incident. Both are optional: a missing source leaves its part out."""

    def __init__(self, metrics: MetricSource, changes: ChangeSource | None) -> None:
        self._metrics = metrics
        self._changes = changes

    async def for_incident(
        self,
        expression: str,
        labels: dict[str, str],
        started: datetime,
        resolved: datetime | None,
        now: datetime,
    ) -> Curve | None:
        try:
            return await asyncio.wait_for(self._load(expression, labels, started, resolved, now), TIMEOUT_SECONDS)
        except (SourceError, TimeoutError, OSError):
            log.warning("no curve for the incident page: the metric source did not answer")
            return None
        except Exception:  # the page must render without its curve
            log.exception("building the curve failed")
            return None

    async def _load(
        self, expression: str, labels: dict[str, str], started: datetime, resolved: datetime | None, now: datetime
    ) -> Curve | None:
        base, threshold = split_threshold(expression)
        first, last = started - LEAD, min((resolved or now) + TAIL, now)
        if last - first < timedelta(minutes=5):
            return None
        step = max(15, math.ceil((last - first).total_seconds() / MAX_POINTS))
        data = await self._metrics.range(base, first, last, step)
        result = data.get("result", [])
        picked = pick_series(result if isinstance(result, list) else [], labels)
        deploys = await self._deploys(labels)
        return build(
            picked, first=first, last=last, started=started, resolved=resolved, threshold=threshold, deploys=deploys
        )

    async def _deploys(self, labels: dict[str, str]) -> list[tuple[datetime, str]]:
        names = {labels.get(key) for key in ("service.name", "service", "application")} - {None, ""}
        if self._changes is None or not names:
            return []
        try:
            found, _ = await self._changes.deployments()
        except Exception:  # markers are a bonus: the curve stays
            log.warning("could not read the deploys for the curve", exc_info=True)
            return []
        return [
            (d.finished_at or d.created_at, f"{d.service} {d.commit[:7]}".strip())
            for d in found
            if d.service in names and not d.pull_request_id and d.status == "finished"
        ]
