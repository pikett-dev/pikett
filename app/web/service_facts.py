"""Error rate, p95 and deploys of one service, from the span metrics the shipped alert rules use and from Coolify."""

import asyncio
from dataclasses import dataclass
from datetime import datetime

from app.agent.ports import Deployment, MetricSource
from app.slo import BUCKET, CALLS, ERRORS_ONLY, selector
from app.web.deploys import DeployFeed
from app.web.metric_values import instant_values

SHOWN_DEPLOYS = 10


@dataclass(frozen=True)
class Measure:
    now: float | None  # None: no spans in the last 5 minutes
    worst: float | None  # highest 5 minute value of the last 24 hours


@dataclass(frozen=True)
class ServiceFacts:
    errors: Measure | None  # share of failed server spans; None: the metric source did not answer
    p95: Measure | None  # seconds
    deploys: list[Deployment] | None  # newest first; None: no deploy source or it did not answer


def _queries(service: str) -> tuple[str, str]:
    calls = f'sum(rate({{__name__="{CALLS}", {selector(service)}}}[5m]))'
    # Without a failed span there is no error series at all: that is 0 %, as long as there are calls.
    failed = f'sum(rate({{__name__="{CALLS}", {selector(service, ERRORS_ONLY)}}}[5m]))'
    errors = f"({failed} or {calls} * 0) / {calls}"
    p95 = f'histogram_quantile(0.95, sum by (le) (rate({{__name__="{BUCKET}", {selector(service)}}}[5m])))'
    return errors, p95


async def _measure(metrics: MetricSource, query: str, now: datetime) -> Measure | None:
    current, worst = await asyncio.gather(
        instant_values(metrics, query, now), instant_values(metrics, f"max_over_time(({query})[24h:5m])", now)
    )
    if current is None and worst is None:
        return None
    return Measure(current[0][1] if current else None, worst[0][1] if worst else None)


async def _deploys(feed: DeployFeed | None, service: str) -> list[Deployment] | None:
    found = await feed.read() if feed else None
    if found is None or (feed and service in feed.failed):
        return None
    mine = [d for d in found if d.service == service]
    return sorted(mine, key=lambda d: d.created_at, reverse=True)[:SHOWN_DEPLOYS]


async def load(metrics: MetricSource | None, feed: DeployFeed | None, service: str, now: datetime) -> ServiceFacts:
    if metrics is None:
        return ServiceFacts(None, None, await _deploys(feed, service))
    errors_query, p95_query = _queries(service)
    errors, p95, deploys = await asyncio.gather(
        _measure(metrics, errors_query, now), _measure(metrics, p95_query, now), _deploys(feed, service)
    )
    return ServiceFacts(errors, p95, deploys)
