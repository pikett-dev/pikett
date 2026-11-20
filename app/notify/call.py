"""The "call" channel of the escalation chain: a webhook for a bridge to a phone or SMS provider.

Pikett does not talk to a provider itself. It posts one small JSON object to the URL in CALL_WEBHOOK_URL, and a bridge
(a few lines on any platform) turns it into a call or an SMS with the provider of your choice. The phone number is
the person's `phone`; it is a personal number, so it stays out of logs, pages and the calendar file.
"""

import httpx
from pydantic import SecretStr

from app.config import Person
from app.i18n import Locale
from app.notify.base import IncidentView


class WebhookCallPager:
    def __init__(self, url: str, token: SecretStr | None, client: httpx.AsyncClient, locale: Locale) -> None:
        self._url = url
        self._headers = {"Authorization": f"Bearer {token.get_secret_value()}"} if token else {}
        self._client = client
        self._locale = locale

    async def page(self, person: Person, view: IncidentView, *, escalated: bool, channel: str = "call") -> None:
        text = self._locale.t("call.message", severity=view.severity, title=view.title, summary=view.summary or "-")
        response = await self._client.post(
            self._url,
            headers=self._headers,
            json={
                "to": person.phone,
                "name": person.name,
                "message": text,
                "severity": view.severity,
                "title": view.title,
                "url": view.url,
                "escalated": escalated,
            },
        )
        response.raise_for_status()
