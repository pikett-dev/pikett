"""The `/pikett` slash command: `status`, `run`, `silence` and `oncall`.

Kept apart from Bolt like ButtonActions: it takes the text and answers with text, so it is testable without Slack.
Writing subcommands need a user on SLACK_ALLOWED_USERS; listing does not.
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.actions.approvals import RunbookApprovals
from app.i18n import Locale
from app.incidents.silences import SilenceError, SilenceService, parse_duration, parse_matchers
from app.models import Incident
from app.notify.blocks import escape
from app.notify.oncall_command import OnCallCommands

MAX_STATUS = 15


class Commands:
    def __init__(self, allowed_users: list[str], locale: Locale, windows: SilenceService | None = None) -> None:
        self._allowed = set(allowed_users)
        self._locale = locale
        self.windows = windows
        self.oncall: OnCallCommands | None = None
        self.sessions: async_sessionmaker[AsyncSession] | None = None
        self.approvals: RunbookApprovals | None = None
        self.base_url = ""

    async def run(self, user_id: str, text: str) -> str:
        """The answer to `/pikett <text>`, shown only to the person who typed it."""
        words = text.split()
        if not words or words[0].lower() in ("help", "?"):
            return self._locale.t("command.help")
        if words[0].lower() == "oncall":
            if self.oncall is None:
                return self._locale.t("errors.starting")
            return await self.oncall.run(user_id, words[1:], allowed=user_id in self._allowed)
        if words[0].lower() == "status":
            return await self._status()
        if words[0].lower() == "run":
            return await self._run(user_id, words[1:])
        if words[0].lower() == "silence":
            return await self._silence(user_id, words[1:])
        return self._locale.t("command.unknown", word=words[0][:30])

    async def _status(self) -> str:
        """Who is on call and what is open: the answer to "is something burning?" in one message."""
        t = self._locale.t
        if self.sessions is None:
            return t("errors.starting")
        async with self.sessions() as session:
            rows = (
                await session.scalars(
                    select(Incident).where(Incident.status == "open").order_by(Incident.started_at).limit(MAX_STATUS)
                )
            ).all()
        lines = [await self.oncall.run("", ["who"], allowed=False)] if self.oncall else []
        if not rows:
            return "\n".join([*lines, t("command.status.none")])
        lines.append(t("command.status.head", n=len(rows)))
        for row in rows:
            who = t("command.status.owner", id=row.acked_by) if row.acked_by else t("command.status.unowned")
            link = f"{self.base_url.rstrip('/')}/incidents/{row.id}"
            title = escape(row.title)
            lines.append(t("command.status.line", id=row.id, level=row.severity, title=title, who=who, url=link))
        return "\n".join(lines)

    async def _run(self, user_id: str, words: list[str]) -> str:
        """`/pikett run restart-app app-1 application=<uuid>`: a proposal in the ops channel, approved by button."""
        t = self._locale.t
        if user_id not in self._allowed:
            return t("errors.not_allowed")
        if self.approvals is None:
            return t("errors.actions_off")
        if len(words) < 2 or "=" in words[0] or "=" in words[1]:
            return t("command.run.usage")
        if any("=" not in word for word in words[2:]):
            return t("command.run.usage")
        params = dict(word.split("=", 1) for word in words[2:])
        error = await self.approvals.propose_to_ops(words[0], params, words[1], user_id)
        return escape(error) if error else t("command.run.proposed", runbook=words[0], host=words[1])

    async def _silence(self, user_id: str, words: list[str]) -> str:
        t = self._locale.t
        if self.windows is None:
            return t("errors.starting")
        if not words or words[0].lower() == "list":
            return await self._list()
        if user_id not in self._allowed:
            return t("errors.not_allowed")
        if words[0].lower() == "end":
            if len(words) != 2 or not words[1].isdecimal():
                return t("command.silence.usage")
            ended = await self.windows.end(int(words[1]))
            return t("command.silence.ended", id=words[1]) if ended else t("command.silence.not_found", id=words[1])
        # silence host=app-1 service.name=core 2h why this is needed
        matcher_words: list[str] = []
        rest = words
        while rest and "=" in rest[0]:
            matcher_words.append(rest[0])
            rest = rest[1:]
        if not rest:
            return t("command.silence.usage")
        try:
            matchers = parse_matchers(matcher_words)
            duration = parse_duration(rest[0])
        except SilenceError as error:
            return t("command.silence.invalid", reason=error.text(self._locale))
        window = await self.windows.create(matchers, duration, f"<@{user_id}>", " ".join(rest[1:]))
        return t("command.silence.created", id=window.id, at=self._locale.clock(window.ends_at), what=_show(matchers))

    async def _list(self) -> str:
        assert self.windows is not None  # noqa: S101 (checked by the caller)
        active, _ = await self.windows.listing(ended_days=0)
        if not active:
            return self._locale.t("command.silence.none")
        lines = [
            self._locale.t(
                "command.silence.line",
                id=w.id,
                what=_show(w.matchers),
                at=self._locale.clock(w.ends_at),
                who=self._locale.t("web.silences.automatic") if w.source != "user" else w.author,
            )
            for w in active
        ]
        return "\n".join(lines)


def _show(matchers: dict[str, str]) -> str:
    return " ".join(f"`{key}={value}`" for key, value in sorted(matchers.items()))
