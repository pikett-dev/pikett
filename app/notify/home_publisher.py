"""Keeps the App Home tab current: publishes it to the people who opened it whenever something in Slack changes.

Every state change of an incident or approval posts or updates a message, so those calls are the signal. Who opened
the tab is only kept in memory: after a restart Slack still shows the last view until the person opens it again.
"""

import asyncio
import logging
from typing import Any

from app.notify.home import HomeView

log = logging.getLogger(__name__)
MAX_VIEWERS = 50
SETTLE_SECONDS = 2.0  # several changes in a row are one publish


class HomePublisher:
    def __init__(self, view: HomeView, client: Any, settle: float = SETTLE_SECONDS) -> None:
        self._view = view
        self._client = client
        self._settle = settle
        self._viewers: dict[str, None] = {}  # insertion ordered, the oldest drops out
        self._worker: asyncio.Task[None] | None = None
        self._dirty = False  # something changed that is not published yet
        self._lock = asyncio.Lock()  # an older view must not overtake a newer one

    async def opened(self, user_id: str) -> None:
        self._viewers.pop(user_id, None)
        self._viewers[user_id] = None
        while len(self._viewers) > MAX_VIEWERS:
            self._viewers.pop(next(iter(self._viewers)))
        await self._publish([user_id])

    def changed(self) -> None:
        """Something changed: publish soon, once."""
        self._dirty = True
        if self._viewers and (self._worker is None or self._worker.done()):
            self._worker = asyncio.create_task(self._work())

    async def _work(self) -> None:
        while self._dirty:
            await asyncio.sleep(self._settle)
            self._dirty = False  # a change from here on needs another round
            await self._publish(list(self._viewers))

    async def _publish(self, users: list[str]) -> None:
        async with self._lock:
            try:
                view = await self._view.build()
            except Exception:
                log.exception("building the App Home failed")
                return
            for user_id in users:
                try:
                    await self._client.views_publish(user_id=user_id, view=view)
                except Exception:
                    log.exception("publishing the App Home failed")
