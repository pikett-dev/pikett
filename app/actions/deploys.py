"""Maintenance windows during a Coolify deploy.

A deploy replaces containers and restarts an app, which makes its alerts fire for a minute or two. While Coolify
runs a deployment, the alerts of that application are held back (`service.name=<name>` and, for the container alerts,
`app=<uuid>`). The window is pushed out every round and ends HOLD after the deployment was last seen running.
"""

import logging
from datetime import timedelta
from typing import Protocol

from app.agent.errors import SourceError
from app.i18n import Locale
from app.incidents.silences import AUTO, SilenceService

log = logging.getLogger(__name__)

HOLD = timedelta(minutes=4)


class RunningDeployments(Protocol):
    async def running_deployments(self) -> list[tuple[str, str | None]]: ...


class DeployWindows:
    def __init__(self, source: RunningDeployments, windows: SilenceService, locale: Locale) -> None:
        self._source = source
        self._windows = windows
        self._locale = locale

    async def tick(self) -> None:
        try:
            running = await self._source.running_deployments()
        except SourceError as error:
            log.warning("could not read the running deployments: %s", error)
            return
        for name, uuid in running:
            comment = self._locale.t("silence.auto_deploy", name=name)
            await self._windows.hold(f"{AUTO}deploy:{name}:service", {"service.name": name}, HOLD, comment)
            if uuid:
                await self._windows.hold(f"{AUTO}deploy:{name}:app", {"app": uuid}, HOLD, comment)
