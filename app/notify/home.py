"""The App Home tab of the Slack app: who is on call, what is open and what waits for an approval."""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.i18n import Locale
from app.incidents.queries import open_incidents
from app.models import ActionJob, FixPr, Incident, RebootRequest
from app.notify.base import LOG_CHANNEL
from app.notify.blocks import escape
from app.security.reboot import RebootRules, window_text

MAX_INCIDENTS = 10  # the tab holds at most 100 blocks; ten incidents are more than a person reads on a phone
MAX_APPROVALS = 10
MAX_TITLE = 150  # a section holds 3000 characters; a longer one gets the whole tab refused
_ICON = {"P1": ":red_circle:", "P2": ":large_orange_circle:", "P3": ":large_yellow_circle:"}


def _incident(incident_id: int | None) -> str | None:
    return f"/incidents/{incident_id}" if incident_id else None


def _section(text: str) -> dict[str, Any]:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


class HomeView:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        oncall_text: Callable[[], str],
        locale: Locale,
        base_url: str,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        *,
        reboot_rules: RebootRules | None = None,
    ) -> None:
        self._reboot_rules = reboot_rules or RebootRules()
        self._sessions = sessions
        self._oncall_text = oncall_text
        self._locale = locale
        self._base = base_url.rstrip("/")
        self._clock = clock

    def _link(self, path: str) -> dict[str, Any]:
        return {
            "type": "button",
            "text": {"type": "plain_text", "text": self._locale.t("slack.button.details")},
            "url": f"{self._base}{path}",
        }

    async def _open_reboots(self, session: AsyncSession, now: datetime) -> list[RebootRequest]:
        rows = await session.scalars(
            select(RebootRequest)
            .where(
                RebootRequest.status == "asked",
                RebootRequest.slack_ts.is_not(None),
                RebootRequest.slack_channel != LOG_CHANNEL,
            )
            .order_by(RebootRequest.host)
        )
        return [row for row in rows if self._reboot_rules.state(row, now) == "open"]

    async def build(self) -> dict[str, Any]:
        t = self._locale.t
        now = self._clock()
        async with self._sessions() as session:
            rows, total = await open_incidents(session, MAX_INCIDENTS)
            open_jobs = (ActionJob.status == "proposed", ActionJob.expires_at > now)
            open_fixes = (FixPr.status == "proposed", FixPr.expires_at > now)
            jobs = (
                await session.scalars(
                    select(ActionJob).where(*open_jobs).order_by(ActionJob.id.desc()).limit(MAX_APPROVALS)
                )
            ).all()
            fixes = (
                await session.scalars(select(FixPr).where(*open_fixes).order_by(FixPr.id.desc()).limit(MAX_APPROVALS))
            ).all()
            reboots = await self._open_reboots(session, now)
            approvals = (
                (await session.scalar(select(func.count()).select_from(ActionJob).where(*open_jobs)) or 0)
                + (await session.scalar(select(func.count()).select_from(FixPr).where(*open_fixes)) or 0)
                + len(reboots)
            )
        blocks: list[dict[str, Any]] = [
            {"type": "header", "text": {"type": "plain_text", "text": t("home.title")}},
            _section(self._oncall_text()),
            {"type": "divider"},
            _section(f"*{t('home.open', n=total)}*"),
        ]
        if not rows:
            blocks.append(_section(t("home.none")))
        for row in rows:
            blocks.append({**_section(self._incident_text(row)), "accessory": self._link(f"/incidents/{row.id}")})
        if total > len(rows):
            blocks.append(_section(t("home.more", n=total - len(rows))))
        waiting: list[tuple[str, str | None]] = [
            (t("home.approval.runbook", runbook=escape(job.runbook), host=escape(job.host)), _incident(job.incident_id))
            for job in jobs
        ]
        waiting += [
            (
                t("home.approval.fix", repo=escape(fix.repo), title=escape(fix.title[:MAX_TITLE])),
                _incident(fix.incident_id),
            )
            for fix in fixes
        ]
        for request in reboots[:MAX_APPROVALS]:
            assert request.scheduled_for is not None  # noqa: S101 (open questions name their window)
            when = window_text(self._locale, request.scheduled_for)
            text = t("home.approval.reboot", host=escape(request.host), when=when)
            waiting.append((text, f"/servers/{quote(request.host, safe='')}"))
        blocks += [{"type": "divider"}, _section(f"*{t('home.approvals', n=approvals)}*")]
        if not waiting:
            blocks.append(_section(t("home.no_approvals")))
        for text, path in waiting:
            block = _section(text)
            if path:
                block["accessory"] = self._link(path)
            blocks.append(block)
        if approvals > len(waiting):
            blocks.append(_section(t("home.more", n=approvals - len(waiting))))
        blocks += [
            {"type": "divider"},
            {"type": "context", "elements": [{"type": "mrkdwn", "text": t("home.hint", url=self._base)}]},
        ]
        return {"type": "home", "blocks": blocks}

    def _incident_text(self, row: Incident) -> str:
        t = self._locale.t
        owner = t("slack.incident.acked", id=row.acked_by) if row.acked_by else t("home.unowned")
        since = t("slack.incident.since", at=self._locale.date_time(row.started_at))
        return f"{_ICON.get(row.severity, '')} *{row.severity} {escape(row.title[:MAX_TITLE])}*\n{since}. {owner}"
