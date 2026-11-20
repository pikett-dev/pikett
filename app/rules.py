"""The alert rule behind an incident: its name, group and expression, read from vmalert.

vmalert's own link in an alert (`generatorURL`) points at the host name of its container, which no browser can
reach, and the stack publishes no port for vmalert. So the incident page shows the rule inline instead of a link.
Checked against the vmalert docs and a running vmalert (v1.154): `GET /api/v1/rules` answers
`{"status": "success", "data": {"groups": [{"name", "rules": [{"name", "query", "type", ...}]}]}}`.
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

log = logging.getLogger(__name__)

TIMEOUT_SECONDS = 2
CACHE_SECONDS = 60  # the incident page must not wait for vmalert on every view; rules change rarely


@dataclass(frozen=True)
class RuleInfo:
    name: str
    group: str
    expression: str


class RuleSource(Protocol):
    async def find(self, name: str) -> RuleInfo | None:
        """The alerting rule with this name, or None when it is unknown or the source cannot be reached."""
        ...


class VmalertRules:
    def __init__(self, client: httpx.AsyncClient, base_url: str, *, now: Callable[[], float] = time.monotonic) -> None:
        self._client = client
        self._url = f"{base_url.rstrip('/')}/api/v1/rules"
        self._now = now
        self._cached: tuple[float, list[Any]] | None = None  # (when it was read, the groups); [] after a failure

    async def _groups(self) -> list[Any]:
        """The rule groups, read at most once per CACHE_SECONDS. A failed read is cached too, so an unreachable
        vmalert costs one short wait per minute, not one per page view."""
        if self._cached is not None and self._now() - self._cached[0] < CACHE_SECONDS:
            return self._cached[1]
        groups: list[Any] = []
        try:
            response = await self._client.get(self._url, timeout=TIMEOUT_SECONDS)
            response.raise_for_status()
            found = response.json()["data"]["groups"]
            groups = found if isinstance(found, list) else []
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
            log.warning("could not read the rules from vmalert (%s)", type(error).__name__)
        self._cached = (self._now(), groups)
        return groups

    async def find(self, name: str) -> RuleInfo | None:
        return _match(await self._groups(), name)


def _match(groups: list[Any], name: str) -> RuleInfo | None:
    for group in groups:
        rules = group.get("rules") if isinstance(group, dict) else None
        for rule in rules if isinstance(rules, list) else []:
            if isinstance(rule, dict) and rule.get("type") == "alerting" and rule.get("name") == name:
                return RuleInfo(name, str(group.get("name", "")), str(rule.get("query", "")).strip())
    return None
