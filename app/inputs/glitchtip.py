"""GlitchTip: the webhook of an alert recipient.

GlitchTip posts a Slack-compatible object (`text` and `attachments`, each with `title`, `title_link`, `text` as the
culprit and `fields` such as `Project`; read from glitchtip-backend, apps/alerts/webhooks.py, 2026-11-20). It sends
no signature and no id, so the secret is a token in the URL (`?token=...`) and the issue is identified by its link.
GlitchTip never says that an issue is fixed, so these alerts end after INPUT_TTL.
"""

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from pydantic import SecretStr

from app.incidents.schemas import AlertIn
from app.inputs import INPUT_LABEL, InputError, alert, clip, token_ok

MAX_ATTACHMENTS = 20


class GlitchTipInput:
    name = "glitchtip"

    def __init__(self, token: SecretStr) -> None:
        self._token = token

    def verify(self, body: bytes, headers: Mapping[str, str], query: Mapping[str, str]) -> bool:
        return token_ok(self._token.get_secret_value(), query.get("token", ""))

    def parse(self, payload: dict[str, Any], headers: Mapping[str, str], now: datetime) -> list[AlertIn]:
        attachments = payload.get("attachments")
        if not isinstance(attachments, list):
            raise InputError("no attachments in the payload")
        alerts = []
        for item in attachments[:MAX_ATTACHMENTS]:
            if not isinstance(item, dict) or not clip(item.get("title")):
                continue
            link = clip(item.get("title_link"), 500)
            fields = item.get("fields")
            project = next(
                (
                    clip(f.get("value"))
                    for f in (fields if isinstance(fields, list) else [])
                    if isinstance(f, dict) and clip(f.get("title")).lower() == "project"
                ),
                "",
            )
            labels = {
                "alertname": "GlitchTipIssue",
                "severity": "P2",
                "service.name": project,
                INPUT_LABEL: self.name,
                "issue": link or clip(item.get("title")),
            }
            annotations = {"summary": clip(item.get("title")), "culprit": clip(item.get("text")), "link": link}
            alerts.append(alert(labels, annotations, now=now, link=link))
        return alerts
