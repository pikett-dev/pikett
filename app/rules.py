"""The alert rule behind an incident: its name, group and expression, read from vmalert.

vmalert's own link in an alert (`generatorURL`) points at the host name of its container, which no browser can
reach, and the stack publishes no port for vmalert. So the incident page shows the rule inline instead of a link.
Checked against the vmalert docs and a running vmalert (v1.154): `GET /api/v1/rules` answers
`{"status": "success", "data": {"groups": [{"name", "rules": [{"name", "query", "type", ...}]}]}}`.
"""

import logging
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

log = logging.getLogger(__name__)

TIMEOUT_SECONDS = 5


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
    def __init__(self, client: httpx.AsyncClient, base_url: str) -> None:
        self._client = client
        self._url = f"{base_url.rstrip('/')}/api/v1/rules"

    async def find(self, name: str) -> RuleInfo | None:
        try:
            response = await self._client.get(self._url, timeout=TIMEOUT_SECONDS)
            response.raise_for_status()
            groups = response.json()["data"]["groups"]
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
            log.warning("could not read the rules from vmalert (%s)", type(error).__name__)
            return None
        return _match(groups, name)


def _match(groups: Any, name: str) -> RuleInfo | None:
    if not isinstance(groups, list):
        return None
    for group in groups:
        for rule in group.get("rules", []) if isinstance(group, dict) else []:
            if isinstance(rule, dict) and rule.get("type") == "alerting" and rule.get("name") == name:
                return RuleInfo(name, str(group.get("name", "")), str(rule.get("query", "")).strip())
    return None
