"""Chooses the adapter for the channel of a page: push through ntfy, call through the webhook."""

import logging

from app.config import Person
from app.notify.base import IncidentView, Pager

log = logging.getLogger(__name__)


class ChannelPager:
    def __init__(self, push: Pager, call: Pager | None = None) -> None:
        self._push = push
        self._call = call

    async def page(self, person: Person, view: IncidentView, *, escalated: bool, channel: str = "push") -> None:
        if channel == "call":
            if self._call is not None and person.phone:
                await self._call.page(person, view, escalated=escalated, channel="call")
                return
            # Nobody is left unpaged because a number or the bridge is missing.
            log.warning("no call channel or phone number for %s, paging by push instead", person.name)
        await self._push.page(person, view, escalated=escalated, channel="push")
