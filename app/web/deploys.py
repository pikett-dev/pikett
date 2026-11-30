"""The deploy list as the web pages read it: cached, bounded in time and never a reason for a page to fail.

Reading it costs one Coolify call per application, and the list is the same for every page, so it is fetched once and
shared.
"""

import asyncio
import logging
import time

from app.agent.ports import ChangeSource, Deployment

log = logging.getLogger(__name__)
TIMEOUT_SECONDS = 4.0
TTL_SECONDS = 60.0


class DeployFeed:
    def __init__(self, source: ChangeSource) -> None:
        self._source = source
        self._lock = asyncio.Lock()  # pages that miss at the same time wait for one read
        self._cached: tuple[float, list[Deployment] | None] | None = None
        self.failed: frozenset[str] = frozenset()  # applications whose deploys the last read could not get

    async def read(self) -> list[Deployment] | None:
        """The deploys of the apps themselves (no previews), or None when the source is slow or broken. A failure is
        cached too: while Coolify is down, not every page waits for it again."""
        async with self._lock:
            if self._cached and time.monotonic() - self._cached[0] < TTL_SECONDS:
                return self._cached[1]
            found: list[Deployment] | None
            try:
                deploys, failed = await asyncio.wait_for(self._source.deployments(), TIMEOUT_SECONDS)
                self.failed = frozenset(failed)
                found = [d for d in deploys if not d.pull_request_id]
            except Exception:
                log.warning("could not read the deploys for the page", exc_info=True)
                found = None
            self._cached = (time.monotonic(), found)
            return found
