"""The weekly look at the alarms: which ones fire often, end quickly and are never touched.

An alarm that fires three times a week, is gone after a few minutes and that nobody took over or acted on is a
candidate for a false alarm. The report names it and suggests what to change in the rule; whether it really is noise
stays a human decision, so nothing here changes a rule. "Touched" means taken over in Slack or with an action; an
incident somebody only read is not seen here, and a silenced one counts as untouched (silencing is a sign of noise),
so the list is a hint, not a verdict.
"""

import statistics
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.i18n import Locale
from app.incidents.flapping import SHORT_MEDIAN, for_minutes, runs
from app.incidents.memory import INTERNAL_ORIGIN
from app.incidents.rulefix import RuleFiles, current_for, set_for, unified_diff
from app.incidents.service import PIPELINE_ALERT
from app.models import ActionJob, Incident, IncidentEvent
from app.notify.blocks import escape
from app.timefmt import minutes

WINDOW = timedelta(days=7)
MIN_INCIDENTS = 3  # fewer than this is not a pattern
MAX_LISTED = 10  # alarm names per report; the rest would only bury the candidates


@dataclass(frozen=True)
class AlarmStat:
    name: str  # the alarm and, when it has one, the host: the same alarm on two hosts is two entries
    count: int
    median: timedelta  # of the incidents that ended; zero when none did
    longest: timedelta  # of the incidents that ended
    touched: int  # incidents somebody took over or that had an action
    open: int  # still firing: such an alarm is not a false alarm yet
    alertname: str = ""  # the rule this alarm comes from, without the host


def _name(incident: Incident) -> str:
    name = incident.labels.get("alertname") or incident.title
    host = incident.labels.get("host")
    return f"{name} ({host})" if host else name


async def alarm_stats(sessions: async_sessionmaker[AsyncSession], now: datetime) -> list[AlarmStat]:
    """One entry per alarm that started in the last 7 days, the most frequent first."""
    async with sessions() as session:
        incidents = (
            await session.scalars(  # the alarms of vmalert only: ops-internal ones have no rule with a `for:`
                select(Incident).where(
                    Incident.started_at >= now - WINDOW,
                    Incident.title != PIPELINE_ALERT,
                    ~Incident.labels.contains(INTERNAL_ORIGIN),
                )
            )
        ).all()
        acted = set(  # only jobs a person approved: an expired proposal of the analysis is no attention
            await session.scalars(
                select(ActionJob.incident_id).where(
                    ActionJob.incident_id.in_([i.id for i in incidents]), ActionJob.approved_by.is_not(None)
                )
            )
        )
    events: dict[int, list[tuple[str, datetime]]] = defaultdict(list)
    async with sessions() as session:
        rows = await session.execute(
            select(IncidentEvent.incident_id, IncidentEvent.kind, IncidentEvent.at).where(
                IncidentEvent.incident_id.in_([i.id for i in incidents]),
                IncidentEvent.kind.in_(("opened", "reopened", "resolved")),
            )
        )
        for incident_id, kind, at in rows:
            events[incident_id].append((kind, at))
    grouped: dict[str, list[Incident]] = defaultdict(list)
    for incident in incidents:
        grouped[_name(incident)].append(incident)
    stats = []
    for name, group in grouped.items():
        # A flapping alert is one incident that was reopened: every period it fired counts, as it did when each
        # refire was an incident of its own.
        periods = [span for i in group for span in runs(events.get(i.id, []), i.started_at, i.resolved_at)]
        seconds = [(end - start).total_seconds() for start, end in periods if end is not None]
        stats.append(
            AlarmStat(
                name=name,
                alertname=group[0].labels.get("alertname") or group[0].title,
                count=len(periods),
                median=timedelta(seconds=statistics.median(seconds) if seconds else 0),
                longest=timedelta(seconds=max(seconds, default=0)),
                touched=sum(i.acked_by is not None or i.id in acted for i in group),
                open=sum(end is None for _, end in periods),
            )
        )
    return sorted(stats, key=lambda stat: (-stat.count, stat.name))


def candidates(stats: list[AlarmStat]) -> list[AlarmStat]:
    return [s for s in stats if s.count >= MIN_INCIDENTS and s.median < SHORT_MEDIAN and s.touched == 0 and s.open == 0]


def suggestion(locale: Locale, stat: AlarmStat) -> str:
    """What to change in the rule: wait longer than the longest blip, so these no longer page."""
    return locale.t("review.suggestion", n=for_minutes(stat.longest))


def _median(locale: Locale, stat: AlarmStat) -> str:
    if stat.open == stat.count:
        return locale.t("review.median_open")
    return locale.t("review.median", n=minutes(stat.median))


MAX_DIFF_CHARS = 3000  # one change in the report; a rule file this long is not worth a wall of text in chat
MAX_DIFFS_CHARS = 20000


def _change(locale: Locale, rules: RuleFiles, stat: AlarmStat, minutes: int) -> list[str]:
    """The lines under a candidate: a ready diff for `rules.local/` that gives its rule the suggested `for:`."""
    ref = rules.locate(stat.alertname)
    if ref is None:
        return [locale.t("review.diff_no_file", rule=escape(stat.alertname))]
    waits = current_for(ref.text, stat.alertname)
    if waits is not None and waits >= minutes:
        return [locale.t("review.diff_enough", n=round(waits))]
    changed = set_for(ref.text, stat.alertname, minutes)
    if changed is None:
        return [locale.t("review.diff_cannot", rule=escape(stat.alertname))]
    diff = unified_diff(f"deploy/vmalert/rules.local/{ref.file}", ref.text, changed)
    if len(diff) > MAX_DIFF_CHARS:
        return [locale.t("review.diff_cannot", rule=escape(stat.alertname))]
    fence = "`" * 3
    # Slack reads & < > in a code block too: they go out as entities and come back as the characters when copied.
    return [locale.t("review.diff_head", file=ref.file), f"{fence}\n{escape(diff.replace(fence, chr(39) * 3))}{fence}"]


async def review_lines(
    locale: Locale, sessions: async_sessionmaker[AsyncSession], now: datetime, rules: RuleFiles | None = None
) -> list[str]:
    """The weekly alarm review. With the rule files (`rules`), every false-alarm candidate comes with a ready diff."""
    stats = await alarm_stats(sessions, now)
    if not stats:
        return [locale.t("review.none")]
    lines = [
        locale.t("review.line", name=escape(s.name), count=s.count, median=_median(locale, s), touched=s.touched)
        for s in stats[:MAX_LISTED]
    ]
    if len(stats) > MAX_LISTED:
        lines.append(locale.t("review.more", n=len(stats) - MAX_LISTED))
    found = candidates(stats)
    if not found:
        return [*lines, locale.t("review.no_candidates")]
    lines.append(locale.t("review.candidates_head"))
    # One rule, one change: the same alert on two hosts is one rule, and gets the longer of the two suggestions.
    wanted: dict[str, int] = {}
    for stat in found:
        wanted[stat.alertname] = max(wanted.get(stat.alertname, 0), for_minutes(stat.longest))
    shown: set[str] = set()
    spent = 0
    for stat in found:
        lines.append(locale.t("review.candidate_line", name=escape(stat.name), text=suggestion(locale, stat)))
        if rules is None or not stat.alertname:
            continue
        if stat.alertname in shown:
            lines.append(locale.t("review.diff_same"))
            continue
        shown.add(stat.alertname)
        change = _change(locale, rules, stat, wanted[stat.alertname])
        size = sum(len(line) for line in change)
        if spent + size > MAX_DIFFS_CHARS:
            lines.append(locale.t("review.diff_more"))
            continue
        spent += size
        lines += change
    return lines
