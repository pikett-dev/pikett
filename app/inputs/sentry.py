"""Sentry: issue webhooks of an internal integration (checked against docs.sentry.io, 2026-11-20).

Sentry sends `Sentry-Hook-Resource: issue` and signs the exact body with the integration's client secret
(`Sentry-Hook-Signature`, an HMAC-SHA256 hex digest). `created` and `unresolved` open an alert, `resolved` and
`archived` close it. A fatal or error issue is a P2; lower levels are P3 (listed, not posted to Slack).
"""

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from pydantic import SecretStr

from app.i18n import Locale
from app.incidents.schemas import AlertIn
from app.inputs import INPUT_LABEL, InputError, alert, clip, english, signature_ok

OPENING = {"created", "unresolved"}
CLOSING = {"resolved", "archived"}


class SentryInput:
    name = "sentry"

    def __init__(self, secret: SecretStr, locale: Locale | None = None) -> None:
        self._secret = secret
        self._locale = locale or english()

    def verify(self, body: bytes, headers: Mapping[str, str], query: Mapping[str, str]) -> bool:
        return signature_ok(self._secret.get_secret_value(), body, headers.get("sentry-hook-signature", ""))

    def parse(self, payload: dict[str, Any], headers: Mapping[str, str], now: datetime) -> list[AlertIn]:
        if headers.get("sentry-hook-resource") != "issue":
            return []  # installation, comment, metric alert ...: not an issue
        action = clip(payload.get("action"))
        data = payload.get("data")
        issue = data.get("issue") if isinstance(data, dict) else None
        if not isinstance(issue, dict):
            raise InputError("no issue in the payload")
        if action not in OPENING | CLOSING:
            return []  # assigned and the like
        project = issue.get("project")
        ident = clip(issue.get("shortId")) or clip(issue.get("id"))
        if not ident:
            raise InputError("the issue has no id")
        level = clip(issue.get("level")).lower()
        labels = {
            "alertname": "SentryIssue",
            "severity": "P2" if level in ("fatal", "error", "") else "P3",
            "service.name": clip(project.get("slug")) if isinstance(project, dict) else "",
            INPUT_LABEL: self.name,
            "issue": ident,
        }
        annotations = {
            "summary": clip(issue.get("title")) or self._locale.t("input.sentry.summary_default", id=ident),
            "culprit": clip(issue.get("culprit")),
            "link": clip(issue.get("web_url") or issue.get("permalink"), 500),
        }
        return [alert(labels, annotations, now=now, firing=action in OPENING, link=annotations["link"])]
