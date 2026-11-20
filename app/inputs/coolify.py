"""Failed Coolify deployments, read from the Coolify API (no webhook, nothing inbound).

Every INTERVAL the latest production deployment of each application is looked at (`HttpChanges.deployments`, the
same read the analyst uses). One that failed in the last day opens a P2 `CoolifyDeployFailed` for that application;
a later deployment that finished closes it. The alert is renewed on every round, so it stays open as long as the
deployment is the latest one and failed.
"""

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.errors import SourceError
from app.agent.ports import Deployment
from app.i18n import Locale
from app.incidents.schemas import AlertIn
from app.inputs import INPUT_LABEL, alert, clip, english
from app.models import Incident

log = logging.getLogger(__name__)

INTERVAL = timedelta(minutes=5)
RECENT = timedelta(hours=24)  # an older failure that nobody fixed is not news any more
ALERTNAME = "CoolifyDeployFailed"


class Deployments(Protocol):
    async def deployments(self) -> tuple[list[Deployment], list[str]]: ...


class Incidents(Protocol):
    async def handle_alerts(self, alerts: list[AlertIn]) -> None: ...


def _labels(service: str) -> dict[str, str]:
    return {"alertname": ALERTNAME, "severity": "P2", INPUT_LABEL: "coolify", "service.name": service}


class CoolifyDeployAlerts:
    def __init__(
        self,
        source: Deployments,
        incidents: Incidents,
        sessions: async_sessionmaker[AsyncSession],
        clock: Callable[[], datetime],
        locale: Locale | None = None,
    ) -> None:
        self._locale = locale or english()
        self._source = source
        self._incidents = incidents
        self._sessions = sessions
        self._clock = clock
        self._last: datetime | None = None

    async def tick(self) -> None:
        now = self._clock()
        if self._last is not None and now - self._last < INTERVAL:
            return  # the tick runs every 30 seconds; the deployments are read every few minutes
        self._last = now
        try:
            deployments, unavailable = await self._source.deployments()
        except SourceError as error:
            log.warning("could not read the deployments for the deploy alerts: %s", error)
            return
        failed = self._failed_now(deployments, now, self._locale)
        alerts = [alert(_labels(service), {"summary": text}, now=now) for service, text in failed.items()]
        # An application whose latest deployment is fine now (or that Coolify answered nothing for is left alone).
        async with self._sessions() as session:
            open_services = await self._open_services(session)
        for service in open_services - set(failed) - set(unavailable):
            alerts.append(alert(_labels(service), {}, now=now, firing=False))
        if alerts:
            await self._incidents.handle_alerts(alerts)

    @staticmethod
    def _failed_now(deployments: list[Deployment], now: datetime, locale: Locale) -> dict[str, str]:
        """Application name -> what failed, for every application whose latest production deployment failed."""
        latest: dict[str, Deployment] = {}
        for item in deployments:
            if item.pull_request_id or item.status in ("queued", "in_progress", "cancelled-by-user"):
                continue  # a preview, one that is still running, one somebody cancelled
            if item.service not in latest or item.created_at > latest[item.service].created_at:
                latest[item.service] = item
        return {
            name: locale.t("input.coolify.summary", name=name, what=clip(item.message, 120) or item.commit[:12])
            for name, item in latest.items()
            if item.status == "failed" and now - item.created_at <= RECENT
        }

    @staticmethod
    async def _open_services(session: AsyncSession) -> set[str]:
        rows = await session.scalars(select(Incident).where(Incident.status == "open", Incident.title == ALERTNAME))
        return {i.labels.get("service.name", "") for i in rows if i.labels.get(INPUT_LABEL) == "coolify"} - {""}
