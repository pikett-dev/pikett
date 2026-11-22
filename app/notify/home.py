"""The App Home tab of the Slack app: who is on call and what is open, without typing a command."""

from collections.abc import Callable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.i18n import Locale
from app.models import Incident
from app.notify.blocks import escape

MAX_INCIDENTS = 10  # the tab holds at most 100 blocks; ten incidents are more than a person reads on a phone
_ICON = {"P1": ":red_circle:", "P2": ":large_orange_circle:", "P3": ":large_yellow_circle:"}


class HomeView:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        oncall_text: Callable[[], str],
        locale: Locale,
        base_url: str,
    ) -> None:
        self._sessions = sessions
        self._oncall_text = oncall_text
        self._locale = locale
        self._base = base_url.rstrip("/")

    async def build(self) -> dict[str, Any]:
        t = self._locale.t
        async with self._sessions() as session:
            rows = (
                await session.scalars(
                    select(Incident)
                    .where(Incident.status == "open")
                    .order_by(Incident.severity, Incident.started_at)
                    .limit(MAX_INCIDENTS)
                )
            ).all()
        blocks: list[dict[str, Any]] = [
            {"type": "header", "text": {"type": "plain_text", "text": t("home.title")}},
            {"type": "section", "text": {"type": "mrkdwn", "text": self._oncall_text()}},
            {"type": "divider"},
            {"type": "section", "text": {"type": "mrkdwn", "text": f"*{t('home.open', n=len(rows))}*"}},
        ]
        if not rows:
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": t("home.none")}})
        for row in rows:
            owner = t("slack.incident.acked", id=row.acked_by) if row.acked_by else t("home.unowned")
            since = t("slack.incident.since", at=self._locale.clock(row.started_at))
            text = f"{_ICON.get(row.severity, '')} *{row.severity} {escape(row.title)}*\n{since}. {owner}"
            blocks.append(
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": text},
                    "accessory": {
                        "type": "button",
                        "text": {"type": "plain_text", "text": t("slack.button.details")},
                        "url": f"{self._base}/incidents/{row.id}",
                    },
                }
            )
        blocks += [
            {"type": "divider"},
            {"type": "context", "elements": [{"type": "mrkdwn", "text": t("home.hint", url=self._base)}]},
        ]
        return {"type": "home", "blocks": blocks}
