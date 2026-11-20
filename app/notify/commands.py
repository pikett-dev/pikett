"""The `/pikett` slash command: `/pikett silence ...` now, more subcommands later.

Kept apart from Bolt like ButtonActions: it takes the text and answers with text, so it is testable without Slack.
Writing subcommands need a user on SLACK_ALLOWED_USERS; listing does not.
"""

from app.i18n import Locale
from app.incidents.silences import SilenceError, SilenceService, parse_duration, parse_matchers
from app.notify.oncall_command import OnCallCommands


class Commands:
    def __init__(self, allowed_users: list[str], locale: Locale, windows: SilenceService | None = None) -> None:
        self._allowed = set(allowed_users)
        self._locale = locale
        self.windows = windows
        self.oncall: OnCallCommands | None = None

    async def run(self, user_id: str, text: str) -> str:
        """The answer to `/pikett <text>`, shown only to the person who typed it."""
        words = text.split()
        if not words or words[0].lower() in ("help", "?"):
            return self._locale.t("command.help")
        if words[0].lower() == "oncall":
            if self.oncall is None:
                return self._locale.t("errors.starting")
            return await self.oncall.run(user_id, words[1:], allowed=user_id in self._allowed)
        if words[0].lower() == "silence":
            return await self._silence(user_id, words[1:])
        return self._locale.t("command.unknown", word=words[0][:30])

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
