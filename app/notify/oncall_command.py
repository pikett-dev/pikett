"""`/pikett oncall ...`: who is on call, swaps, people, quiet hours.

Writing needs a user on SLACK_ALLOWED_USERS, reading does not. Every change reloads the rotation at once, so it takes
effect without a restart. A swap is a cover: `swap bob 2d` puts Bob on first-line duty from now for two days.
"""

import re
from collections.abc import Callable
from datetime import date, datetime, time, timedelta

from app.i18n import Locale
from app.incidents.silences import SilenceError, parse_duration
from app.oncall_store import OnCallError, OnCallProvider, OnCallStore

_MENTION = re.compile(r"<@([A-Z0-9]+)(?:\|[^>]*)?>")
_RANGE = re.compile(r"(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def parse_quiet(text: str) -> tuple[time, time]:
    match = _RANGE.fullmatch(text.strip())
    if match is None:
        raise OnCallError("use 22:00-07:00, or off")
    h1, m1, h2, m2 = (int(g) for g in match.groups())
    if h1 > 23 or h2 > 23 or m1 > 59 or m2 > 59 or (h1, m1) == (h2, m2):
        raise OnCallError("that is not a time range")
    return time(h1, m1), time(h2, m2)


class OnCallCommands:
    def __init__(
        self,
        store: OnCallStore,
        provider: OnCallProvider,
        locale: Locale,
        clock: Callable[[], datetime],
        anchor: date,
    ) -> None:
        self._store = store
        self._provider = provider
        self._locale = locale
        self._clock = clock
        self._anchor = anchor

    def _now(self) -> datetime:
        return self._clock()

    async def run(self, user_id: str, words: list[str], *, allowed: bool) -> str:
        t = self._locale.t
        sub = words[0].lower() if words else "who"
        if sub in ("who", "list", "show"):
            return await self._who()
        if not allowed:
            return t("errors.not_allowed")
        try:
            if sub in ("swap", "cover"):
                return await self._swap(user_id, words[1:])
            if sub == "cancel":
                return await self._cancel(words[1:])
            if sub == "add":
                return await self._add(words[1:])
            if sub == "remove":
                return await self._remove(words[1:])
            if sub == "phone":
                return await self._phone(words[1:])
            if sub == "quiet":
                return await self._quiet(words[1:])
        except (OnCallError, SilenceError) as error:
            return t("command.oncall.refused", reason=str(error))
        return t("command.oncall.usage")

    async def _who(self) -> str:
        now = self._now()
        oncall = self._provider.current
        lines = [oncall.describe(now)]
        rotation = ", ".join(p.name for p in oncall.rotation())
        if rotation:
            lines.append(self._locale.t("command.oncall.rotation", names=rotation))
        for cover_id, cover in await self._store.covers():
            lines.append(
                self._locale.t(
                    "command.oncall.cover_line",
                    id=cover_id,
                    id_slack=cover.slack_user_id,
                    start=self._locale.date_time(cover.starts_at),
                    end=self._locale.date_time(cover.ends_at),
                )
            )
        quiet = oncall.quiet()
        if quiet:
            lines.append(self._locale.t("command.oncall.quiet", start=f"{quiet[0]:%H:%M}", end=f"{quiet[1]:%H:%M}"))
        return "\n".join(lines)

    async def _swap(self, user_id: str, args: list[str]) -> str:
        if not args:
            raise OnCallError("who takes over? /pikett oncall swap bob 2d")
        name, rest = args[0], args[1:]
        start = self._now()
        if len(rest) >= 2 and rest[-2].lower() == "from" and _DATE.fullmatch(rest[-1]):
            local = date.fromisoformat(rest[-1])
            start = datetime.combine(local, time.min, tzinfo=self._locale.tz)
            rest = rest[:-2]
        end = self._end_of_week(start) if not rest else start + parse_duration(rest[0])
        cover = await self._store.cover(name, start, end, f"<@{user_id}>")
        await self._provider.refresh()
        return self._locale.t(
            "command.oncall.swapped",
            id=cover.slack_user_id,
            start=self._locale.date_time(cover.starts_at),
            end=self._locale.date_time(cover.ends_at),
        )

    def _end_of_week(self, moment: datetime) -> datetime:
        local = moment.astimezone(self._locale.tz).date()
        monday = local + timedelta(days=7 - local.weekday())
        return datetime.combine(monday, time.min, tzinfo=self._locale.tz)

    async def _cancel(self, args: list[str]) -> str:
        if len(args) != 1 or not args[0].isdecimal():
            raise OnCallError("which cover? /pikett oncall cancel 3")
        done = await self._store.cancel_cover(int(args[0]))
        await self._provider.refresh()
        key = "command.oncall.cancelled" if done else "command.oncall.no_cover"
        return self._locale.t(key, id=args[0])

    async def _add(self, args: list[str]) -> str:
        if len(args) not in (3, 4):
            raise OnCallError("/pikett oncall add bob @bob <ntfy-topic> [+436641234567]")
        mention = _MENTION.fullmatch(args[1])
        person = await self._store.add_person(
            args[0], mention.group(1) if mention else args[1], args[2], self._anchor, args[3] if len(args) == 4 else ""
        )
        await self._provider.refresh()
        return self._locale.t("command.oncall.added", name=person.name)

    async def _phone(self, args: list[str]) -> str:
        if len(args) not in (1, 2):
            raise OnCallError("/pikett oncall phone bob +436641234567 (or: phone bob, to clear it)")
        number = args[1] if len(args) == 2 else ""
        if not await self._store.set_phone(args[0], number):
            raise OnCallError(f"{args[0][:40]} is not in the rotation")
        await self._provider.refresh()
        key = "command.oncall.phone_set" if number else "command.oncall.phone_cleared"
        return self._locale.t(key, name=args[0][:40])  # the number itself is never repeated

    async def _remove(self, args: list[str]) -> str:
        if len(args) != 1:
            raise OnCallError("/pikett oncall remove bob")
        if not await self._store.remove_person(args[0]):
            raise OnCallError(f"{args[0][:40]} is not in the rotation")
        await self._provider.refresh()
        return self._locale.t("command.oncall.removed", name=args[0][:40])

    async def _quiet(self, args: list[str]) -> str:
        if len(args) != 1:
            raise OnCallError("use 22:00-07:00, or off")
        if args[0].lower() == "off":
            await self._store.set_quiet(None, self._anchor)
            await self._provider.refresh()
            return self._locale.t("command.oncall.quiet_off")
        quiet = parse_quiet(args[0])
        await self._store.set_quiet(quiet, self._anchor)
        await self._provider.refresh()
        return self._locale.t("command.oncall.quiet_set", start=f"{quiet[0]:%H:%M}", end=f"{quiet[1]:%H:%M}")
