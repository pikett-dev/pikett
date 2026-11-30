import asyncio
import hashlib
import json
import logging
import weakref
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from datetime import datetime, timedelta

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import DEFAULT_ESCALATION, EscalationStep, Person
from app.db import last_run, mark_run
from app.i18n import Locale
from app.incidents import decide, flapping, grouping, silences
from app.incidents.memory import INTERNAL_ORIGIN, memory_key
from app.incidents.schemas import AlertIn
from app.inputs import INPUT_LABEL
from app.models import Incident, IncidentAlert, IncidentEvent, Silence
from app.notify.base import ChatNotifier, IncidentView, Pager
from app.oncall import OnCallSource
from app.timefmt import minutes

log = logging.getLogger(__name__)

SEVERITIES = {"P1", "P2", "P3"}
# The kinds of timeline entries `_event` writes; each has a text `web.incident.event.<kind>` in every language.
EVENT_KINDS = (
    "opened",
    "posted",
    "paged",
    "repaged",
    "escalated",
    "reminder",
    "acked",
    "silenced",
    "resolved",
    "alert_added",
    "alert_resolved",
    "reopened",
    "flap_suggested",
)
DEFAULT_SEVERITY = "P2"

# vmalert has a rule that always fires. If it stops arriving, the alerting pipeline itself is broken.
WATCHDOG = "Watchdog"
PIPELINE_ALERT = "AlertingPipelineSilent"
WATCHDOG_SILENT_AFTER = timedelta(minutes=5)
# vmalert resends firing alerts on every evaluation. An open incident that was not renewed for this long has
# stopped firing without a "resolved" (rule edited or removed, vmalert restarted).
STALE_AFTER = timedelta(minutes=10)
# An alert from a webhook source (label `input`) fires once and is not renewed: it ends with its own "fixed" event, or
# when this long passes without news.
INPUT_TTL = timedelta(hours=24)


def fingerprint(labels: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(labels, sort_keys=True).encode()).hexdigest()[:32]


class IncidentService:
    """Turns alerts into incidents and tells people about them.

    State is written first and notifications follow. Every notification step records that it happened,
    so a failed Slack or ntfy call is retried by the next tick instead of being lost.
    """

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        chat: ChatNotifier,
        pager: Pager,
        oncall: OnCallSource,
        clock: Callable[[], datetime],
        base_url: str,
        *,
        locale: Locale,
        page_repeat: timedelta,
        suppressions: Mapping[str, tuple[str, ...]] = grouping.DEFAULT_SUPPRESSIONS,
        windows: silences.SilenceService | None = None,
        escalation: Sequence[EscalationStep] = DEFAULT_ESCALATION,
    ) -> None:
        self._locale = locale
        self._page_repeat = page_repeat
        self._suppressions = suppressions
        self._windows = windows
        self._chain = list(escalation)
        self._after = [timedelta(minutes=step.after_minutes) for step in self._chain]
        self._sessions = sessions
        self._chat = chat
        self._pager = pager
        self._oncall = oncall
        self._clock = clock
        self._base_url = base_url.rstrip("/")
        self._started = clock()
        # Requests and the scheduler both deliver; without a lock per incident they page it twice. A lock is
        # dropped as soon as nobody holds or awaits it.
        self._locks: weakref.WeakValueDictionary[int, asyncio.Lock] = weakref.WeakValueDictionary()

    def now(self) -> datetime:
        """The time of this service (a clock that tests can set)."""
        return self._clock()

    # ---- alerts in -------------------------------------------------------------------------

    async def handle_alerts(self, alerts: list[AlertIn]) -> None:
        now = self._clock()
        touched: list[int] = []
        refresh: set[int] = set()
        # An absorbing alert first, so it is the lead of the incident its related alerts join (and the memory key of
        # the incident is the same whatever order the alerts arrive in).
        ordered = sorted(alerts, key=lambda alert: alert.labels.get("alertname") not in self._suppressions)
        async with self._sessions() as session, session.begin():
            await self._lock_hosts(session, (alert.labels for alert in ordered))
            held = await self._windows.active(session, now) if self._windows is not None else []
            for alert in ordered:
                if alert.labels.get("alertname") == WATCHDOG:
                    await mark_run(session, "watchdog", now)
                    continue
                incident, changed = await self._apply_alert(session, alert, now)
                if incident is not None:
                    self._hold_back(session, incident, held, now)
                    touched.append(incident.id)
                    if changed:
                        refresh.add(incident.id)
                elif held and not alert.is_resolved(now):
                    await self._hold_renewed(session, alert, held, now)
        for incident_id in touched:
            await self.deliver(incident_id)
            if incident_id in refresh:
                await self._refresh_by_id(incident_id)

    def _hold_back(self, session: AsyncSession, incident: Incident, held: list[Silence], now: datetime) -> None:
        """An incident whose lead alert matches an active maintenance window is silenced until the window ends: no
        thread, no page, no reminder. If it still fires then, `deliver` tells everyone."""
        if incident.status != "open":
            return
        window = silences.active_until(held, incident.labels, now)
        if window is not None and (incident.silenced_until is None or incident.silenced_until < window.ends_at):
            incident.silenced_until = window.ends_at
            self._event(session, incident, now, "silenced", self._locale.t("incident.detail.window", id=window.id))

    async def _hold_renewed(self, session: AsyncSession, alert: AlertIn, held: list[Silence], now: datetime) -> None:
        """A renewal of an alert of an open incident: a window made after the incident opened still applies."""
        row = await session.scalar(
            select(IncidentAlert)
            .join(Incident, Incident.id == IncidentAlert.incident_id)
            .where(IncidentAlert.fingerprint == fingerprint(alert.labels), Incident.status == "open")
            .limit(1)
        )
        incident = await session.get(Incident, row.incident_id) if row is not None else None
        if incident is not None:
            self._hold_back(session, incident, held, now)

    @staticmethod
    def _lock_key(labels: Mapping[str, str]) -> str:
        host = grouping.host_of(labels) if grouping.groupable(labels, PIPELINE_ALERT) else None
        return f"incident:{host or fingerprint(dict(labels))}"

    async def _lock_hosts(self, session: AsyncSession, labels: Iterable[Mapping[str, str]]) -> None:
        """The advisory locks of a batch, all at once and in one order, before any row lock: two transactions that
        take them in a different order, or after rows, would wait for each other."""
        for key in sorted({self._lock_key(item) for item in labels}):
            await session.execute(select(func.pg_advisory_xact_lock(func.hashtext(key))))

    async def _apply_alert(self, session: AsyncSession, alert: AlertIn, now: datetime) -> tuple[Incident | None, bool]:
        """Apply one alert. Returns the incident to deliver (None: nothing to tell anyone) and whether its chat
        message has to be redrawn because the set of alerts or the severity changed."""
        fp = fingerprint(alert.labels)
        name = alert.labels.get("alertname") or self._locale.t("incident.unnamed")
        host = grouping.host_of(alert.labels) if grouping.groupable(alert.labels, PIPELINE_ALERT) else None
        # Two requests for one host (or one alert) must not both open an incident: serialize on the host. The lock is
        # taken for the whole batch in handle_alerts already; taking it again in the same transaction is free.
        await session.execute(select(func.pg_advisory_xact_lock(func.hashtext(self._lock_key(alert.labels)))))
        row = await session.scalar(
            select(IncidentAlert)
            .join(Incident, Incident.id == IncidentAlert.incident_id)
            .where(IncidentAlert.fingerprint == fp, Incident.status == "open")
            .order_by(IncidentAlert.id.desc())
            .limit(1)
            .with_for_update()
        )
        incident = await session.get(Incident, row.incident_id) if row is not None else None

        if alert.is_resolved(now):
            if row is None or incident is None or row.status != "open":
                return None, False
            return await self._resolve_alert(session, incident, row, now)

        if row is not None and incident is not None:
            incident.last_seen_at = row.last_seen_at = now
            if row.annotations != alert.annotations:
                row.annotations = alert.annotations
                if row.fingerprint == incident.fingerprint:
                    incident.annotations = alert.annotations
            if row.status == "open":
                return None, False
            # The alert fired again while another alert keeps the incident open: it is back in the incident.
            row.status, row.resolved_at = "open", None
            self._event(session, incident, now, "alert_added", name)
            return incident, True

        severity = alert.labels.get("severity", DEFAULT_SEVERITY)
        severity = severity if severity in SEVERITIES else DEFAULT_SEVERITY
        reopened = await self._reopen(session, alert, fp, severity, now)
        if reopened is not None:  # the same alert again shortly after it ended: the same incident, the same thread
            return reopened, True
        if host is not None:
            placement = await self._place(session, name, host, now)
            if placement is not None:
                joined = await self._join(session, placement, alert, fp, name, severity, now)
                if joined is not None:
                    return joined

        title = alert.labels.get("alertname", self._locale.t("incident.unnamed"))
        incident = Incident(
            fingerprint=fp,
            title=title,
            severity=severity,
            status="open",
            labels=alert.labels,
            annotations=alert.annotations,
            generator_url=alert.generatorURL,
            memory_key=memory_key(alert.labels, title),
            started_at=alert.startsAt or now,
            last_seen_at=now,
            last_notified_at=now,
        )
        session.add(incident)
        await session.flush()
        session.add(self._alert_row(incident.id, alert, fp, name, severity, now, absorbed=False))
        self._event(session, incident, now, "opened")
        return incident, False

    @staticmethod
    def _alert_row(
        incident_id: int, alert: AlertIn, fp: str, name: str, severity: str, now: datetime, *, absorbed: bool
    ) -> IncidentAlert:
        return IncidentAlert(
            incident_id=incident_id,
            fingerprint=fp,
            alertname=name,
            severity=severity,
            status="open",
            labels=alert.labels,
            annotations=alert.annotations,
            absorbed=absorbed,
            started_at=alert.startsAt or now,
            last_seen_at=now,
        )

    async def _reopen(
        self, session: AsyncSession, alert: AlertIn, fp: str, severity: str, now: datetime
    ) -> Incident | None:
        """The resolved incident of this alert when it ended less than REOPEN_WINDOW ago, open again."""
        row = await session.scalar(
            select(IncidentAlert)
            .join(Incident, Incident.id == IncidentAlert.incident_id)
            .where(
                IncidentAlert.fingerprint == fp,
                IncidentAlert.status == "resolved",
                Incident.status == "resolved",
                IncidentAlert.resolved_at >= now - flapping.REOPEN_WINDOW,
            )
            .order_by(IncidentAlert.resolved_at.desc())
            .limit(1)
            .with_for_update()
        )
        incident = await session.get(Incident, row.incident_id) if row is not None else None
        if row is None or incident is None:
            return None
        # The lead of this incident may have opened an incident of its own meanwhile (one open incident per lead).
        clash = await session.scalar(
            select(Incident.id).where(Incident.fingerprint == incident.fingerprint, Incident.status == "open")
        )
        if clash is not None:
            return None
        row.status, row.resolved_at, row.last_seen_at, row.annotations = "open", None, now, alert.annotations
        row.severity = severity
        incident.status, incident.resolved_at, incident.resolution_posted_at = "open", None, None
        incident.last_seen_at, incident.severity = now, severity
        # It fires again: nobody has taken it over yet (an earlier acknowledgement was for the earlier run), the person
        # on call is paged again and the escalation chain starts over from that page.
        self._fresh_paging(incident)
        if row.fingerprint == incident.fingerprint:
            incident.annotations = alert.annotations
        self._event(session, incident, now, "reopened", row.alertname)
        return incident

    @staticmethod
    def _fresh_paging(incident: Incident) -> None:
        """Paging state of an incident that needs everybody's attention again."""
        incident.acked_by = incident.acked_at = incident.paged_at = incident.escalated_at = None
        incident.silenced_until = None
        incident.escalation_step, incident.escalation_from, incident.reminder_count = 0, None, 0

    async def _place(self, session: AsyncSession, name: str, host: str, now: datetime) -> grouping.Placement | None:
        found = (
            await session.scalars(
                select(Incident)
                .where(
                    Incident.status == "open",
                    Incident.title != PIPELINE_ALERT,
                    Incident.labels["host"].astext == host,
                    ~Incident.labels.contains(INTERNAL_ORIGIN),
                )
                .order_by(Incident.started_at, Incident.id)
            )
        ).all()
        candidates = [grouping.OpenIncident(i.id, i.labels.get("alertname", i.title), i.started_at) for i in found]
        return grouping.choose(name, candidates, self._suppressions, now)

    async def _join(
        self,
        session: AsyncSession,
        placement: grouping.Placement,
        alert: AlertIn,
        fp: str,
        name: str,
        severity: str,
        now: datetime,
    ) -> tuple[Incident | None, bool] | None:
        """Add the alert to the incident it was placed in; None when that incident is gone or no longer open (the
        stale cleanup may have closed it meanwhile): the caller then opens a new incident."""
        incident = await session.get(Incident, placement.incident_id, with_for_update=True)
        if incident is None or incident.status != "open":
            return None
        session.add(self._alert_row(incident.id, alert, fp, name, severity, now, absorbed=placement.absorbed))
        incident.last_seen_at = now
        worse = grouping.worst(incident.severity, severity)
        if worse != incident.severity:
            # A more severe alert joined: even an incident somebody has taken over needs attention again.
            incident.severity = worse
            if worse == "P1":
                self._fresh_paging(incident)
        self._event(session, incident, now, "alert_added", name)
        return incident, True

    async def _resolve_alert(
        self, session: AsyncSession, incident: Incident, row: IncidentAlert, now: datetime, detail: str = ""
    ) -> tuple[Incident | None, bool]:
        """Close one alert. The incident closes with its last open alert."""
        row.status, row.resolved_at = "resolved", now
        others_open = await session.scalar(
            select(func.count()).where(
                IncidentAlert.incident_id == incident.id, IncidentAlert.status == "open", IncidentAlert.id != row.id
            )
        )
        if others_open:
            self._event(session, incident, now, "alert_resolved", row.alertname)
            return incident, True
        incident.status, incident.resolved_at = "resolved", now
        self._event(session, incident, now, "resolved", detail)
        return incident, False

    @staticmethod
    def _event(session: AsyncSession, incident: Incident, at: datetime, kind: str, detail: str = "") -> None:
        session.add(IncidentEvent(incident_id=incident.id, at=at, kind=kind, detail=detail))

    # ---- notifications -----------------------------------------------------------------------

    def _lock_for(self, incident_id: int) -> asyncio.Lock:
        lock = self._locks.get(incident_id)
        if lock is None:
            lock = self._locks[incident_id] = asyncio.Lock()
        return lock

    async def _related(self, session: AsyncSession, incident: Incident) -> tuple[str, ...]:
        """The names of the other alerts of the incident, in the order they joined."""
        names = await session.scalars(
            select(IncidentAlert.alertname)
            .where(IncidentAlert.incident_id == incident.id, IncidentAlert.fingerprint != incident.fingerprint)
            .order_by(IncidentAlert.id)
        )
        return tuple(names)

    def _view(self, incident: Incident, now: datetime, related: tuple[str, ...] = ()) -> IncidentView:
        person = self._oncall.primary(now)
        return IncidentView(
            id=incident.id,
            title=incident.title,
            severity=incident.severity,
            status=incident.status,
            summary=incident.annotations.get("summary", ""),
            started_at=incident.started_at,
            resolved_at=incident.resolved_at,
            acked_by=incident.acked_by,
            silenced_until=incident.silenced_until,
            url=f"{self._base_url}/incidents/{incident.id}",
            oncall_slack_id=person.slack_user_id if person else None,
            related=related,
        )

    async def deliver(self, incident_id: int) -> None:
        """Bring Slack and the pager up to date with the incident. Safe to call repeatedly."""
        async with self._lock_for(incident_id):
            now = self._clock()
            async with self._sessions() as session:
                incident = await session.get(Incident, incident_id)
                if incident is None:
                    return
                view = self._view(incident, now, await self._related(session, incident))
                await self._post(session, incident, view, now)
                await self._page(session, incident, view, now)
                await self._suggest_longer_for(session, incident)
                await self._announce_resolution(session, incident, view, now)

    async def _post(self, session: AsyncSession, incident: Incident, view: IncidentView, now: datetime) -> None:
        if incident.slack_ts is not None or incident.status != "open" or incident.severity == "P3":
            return
        if decide.is_silenced(incident.silenced_until, now):  # held back by a maintenance window; the tick retries
            return
        if incident.severity != "P1" and self._oncall.is_quiet(now):  # quiet hours: it waits for the morning
            return
        try:
            channel, ts = await self._chat.post_incident(view)
        except Exception:
            log.exception("posting incident %s to chat failed, retrying on the next tick", incident.id)
            return
        incident.slack_channel, incident.slack_ts = channel, ts
        incident.last_notified_at = now  # the reminder clock starts at the post, not at the (maybe hours older) start
        self._event(session, incident, now, "posted")
        await session.commit()

    async def _page(self, session: AsyncSession, incident: Incident, view: IncidentView, now: datetime) -> None:
        if incident.status != "open" or not decide.page_due(
            severity=incident.severity,
            paged_at=incident.paged_at,
            acked_at=incident.acked_at,
            silenced_until=incident.silenced_until,
            repeat_every=self._page_repeat,
            now=now,
        ):
            return
        step = self._chain[0]
        people = self._recipients(step, now)
        if not people:
            log.warning("P1 incident %s but nobody is on call", incident.id)
            return
        repeat = incident.paged_at is not None
        reached = await self._notify(
            people, view, escalated=False, channel=step.channel, what=f"paging for {incident.id}"
        )
        if not reached:
            log.error("paging for incident %s failed, retrying on the next tick", incident.id)
            return
        incident.escalation_step = max(incident.escalation_step, 1)
        incident.escalation_from = incident.escalation_from or now  # the chain counts from the first page
        # paged_at is the time of the latest page; the timeline keeps every one.
        incident.paged_at = now
        self._event(session, incident, now, "repaged" if repeat else "paged", ", ".join(p.name for p in reached))
        await session.commit()

    async def _suggest_longer_for(self, session: AsyncSession, incident: Incident) -> None:
        """From the third refire on, say once in the thread that the rule needs a longer `for:`. A recorded step: a
        failed post is retried by the tick."""
        if incident.status != "open" or incident.slack_channel is None or incident.slack_ts is None:
            return
        rows = (
            await session.execute(
                select(IncidentEvent.kind, IncidentEvent.at).where(
                    IncidentEvent.incident_id == incident.id,
                    IncidentEvent.kind.in_(("opened", "reopened", "resolved", "flap_suggested")),
                )
            )
        ).all()
        kinds = [kind for kind, _ in rows]
        refires = kinds.count("reopened")
        if refires < flapping.SUGGEST_AFTER or "flap_suggested" in kinds:
            return
        spans = flapping.runs([(k, at) for k, at in rows if k != "flap_suggested"], incident.started_at, None)
        longest = max((end - start for start, end in spans if end is not None), default=timedelta(0))
        text = self._locale.t("incident.flapping", times=refires + 1, n=flapping.for_minutes(longest))
        try:
            await self._chat.reply(incident.slack_channel, incident.slack_ts, text)
        except Exception:
            log.exception(
                "posting the flapping suggestion of incident %s failed, retrying on the next tick", incident.id
            )
            return
        self._event(session, incident, self._clock(), "flap_suggested")
        await session.commit()

    async def _announce_resolution(
        self, session: AsyncSession, incident: Incident, view: IncidentView, now: datetime
    ) -> None:
        await session.refresh(incident)  # a refire may have reopened it since it was read
        if incident.status != "resolved" or incident.resolution_posted_at is not None:
            return
        if incident.slack_ts is not None and incident.slack_channel is not None:
            # Without a posted message (resolved before anyone was told) there is nothing to correct in chat.
            took = minutes((incident.resolved_at or now) - incident.started_at)
            try:
                await self._chat.update_incident(view, incident.slack_channel, incident.slack_ts)
                await self._chat.reply(
                    incident.slack_channel, incident.slack_ts, self._locale.t("incident.resolved_after", n=took)
                )
            except Exception:
                log.exception("posting resolution of incident %s failed", incident.id)
                return
        # Only while it is still resolved: an incident that was reopened during the post is not "announced".
        await session.execute(
            update(Incident)
            .where(Incident.id == incident.id, Incident.status == "resolved")
            .values(resolution_posted_at=now)
        )
        await session.commit()

    async def _pipeline_silent(self, now: datetime) -> bool:
        async with self._sessions() as session:
            seen = await last_run(session, "watchdog")
        return now - (seen or self._started) > WATCHDOG_SILENT_AFTER

    async def _check_pipeline(self, silent: bool, now: datetime) -> None:
        """Open an incident when the watchdog stops arriving, and close it when it is back."""
        await self.handle_alerts(
            [
                AlertIn(
                    labels={"alertname": PIPELINE_ALERT, "severity": "P1"},
                    annotations={"summary": self._locale.t("incident.pipeline_silent")},
                    endsAt=None if silent else now,
                )
            ]
        )

    async def _close_stale(self, now: datetime) -> None:
        """Close alerts vmalert stopped renewing without a "resolved"; an incident closes with its last alert."""
        closed: list[int] = []
        async with self._sessions() as session, session.begin():
            query = (
                select(IncidentAlert, Incident)
                .join(Incident, Incident.id == IncidentAlert.incident_id)
                .where(
                    IncidentAlert.status == "open",
                    # vmalert renews every minute; a webhook source speaks once, so it gets a day
                    or_(
                        (~IncidentAlert.labels.has_key(INPUT_LABEL)) & (IncidentAlert.last_seen_at < now - STALE_AFTER),
                        IncidentAlert.labels.has_key(INPUT_LABEL) & (IncidentAlert.last_seen_at < now - INPUT_TTL),
                    ),
                    Incident.status == "open",
                    Incident.title != PIPELINE_ALERT,
                    ~Incident.labels.contains(INTERNAL_ORIGIN),
                )
            )
            # Host locks first, row locks second: the order of handle_alerts, else the two can deadlock. So look
            # without locking, take the locks, and read again: an alert may have been renewed while waiting.
            found = (await session.execute(query.with_only_columns(IncidentAlert.id, IncidentAlert.labels))).all()
            if not found:
                return
            await self._lock_hosts(session, (labels for _, labels in found))
            stale = (
                await session.execute(
                    query.where(IncidentAlert.id.in_([alert_id for alert_id, _ in found]))
                    .order_by(IncidentAlert.id)
                    .with_for_update(of=IncidentAlert)
                )
            ).all()
            for row, incident in stale:
                why = self._locale.t(
                    "incident.detail.no_news" if INPUT_LABEL in row.labels else "incident.detail.vmalert_gone"
                )
                done, _ = await self._resolve_alert(session, incident, row, now, why)
                if done is not None and done.status == "resolved":
                    closed.append(done.id)
        for incident_id in closed:
            await self.deliver(incident_id)

    async def tick(self) -> None:
        """Check the pipeline, retry missed notifications, then send reminders and escalations."""
        now = self._clock()
        silent = await self._pipeline_silent(now)
        await self._check_pipeline(silent, now)
        if not silent:  # While vmalert is silent no renewals can be expected, so nothing is known to be stale.
            await self._close_stale(now)
        async with self._sessions() as session:
            pending = (
                await session.scalars(
                    select(Incident.id).where(
                        (Incident.status == "open")
                        | ((Incident.status == "resolved") & Incident.resolution_posted_at.is_(None))
                    )
                )
            ).all()
        for incident_id in pending:
            await self.deliver(incident_id)
            await self._remind_or_escalate(incident_id, now)

    def _recipients(self, step: EscalationStep, now: datetime) -> list[Person]:
        if step.to == "everyone":
            return self._oncall.everyone(now)
        person = self._oncall.primary(now) if step.to == "primary" else self._oncall.secondary(now)
        return [person] if person is not None else []

    async def _notify(
        self, people: list[Person], view: IncidentView, *, escalated: bool, channel: str, what: str
    ) -> list[Person]:
        """Page each person; the ones who were reached. A failure for one person does not stop the others."""
        reached: list[Person] = []
        for person in people:
            try:
                await self._pager.page(person, view, escalated=escalated, channel=channel)
            except Exception:
                log.exception("%s failed for %s", what, person.name)
            else:
                reached.append(person)
        return reached

    async def _escalate(
        self,
        session: AsyncSession,
        incident: Incident,
        view: IncidentView,
        channel: str | None,
        ts: str | None,
        now: datetime,
    ) -> None:
        """Run the next step of the chain. Nobody to page (a team of one has no second line): the step is skipped.
        Nobody reached: the step is retried on the next tick."""
        step = self._chain[incident.escalation_step]
        people = self._recipients(step, now)
        if not people:
            incident.escalation_step += 1
            await session.commit()
            return
        reached = await self._notify(
            people, view, escalated=True, channel=step.channel, what=f"escalating incident {incident.id}"
        )
        if not reached:
            return
        incident.escalation_step += 1
        incident.escalated_at = incident.escalated_at or now
        names = ", ".join(person.name for person in reached)
        self._event(session, incident, now, "escalated", f"{step.to}/{step.channel}: {names}")
        await session.commit()
        mentions = ", ".join(f"<@{person.slack_user_id}>" for person in reached)
        if step.to == "everyone":
            text = self._locale.t("incident.escalated_everyone", names=mentions)
        elif step.channel == "call":
            text = self._locale.t("incident.escalated_call", names=mentions)
        else:
            text = self._locale.t("incident.escalated", id=reached[0].slack_user_id)
        if channel is None or ts is None:
            return  # no thread to tell: the page itself has gone out
        try:
            await self._chat.reply(channel, ts, text)
        except Exception:
            log.exception("telling the thread about the escalation of incident %s failed", incident.id)

    async def _remind_or_escalate(self, incident_id: int, now: datetime) -> None:
        async with self._lock_for(incident_id), self._sessions() as session:
            incident = await session.get(Incident, incident_id)
            if incident is None or incident.status != "open":
                return
            channel, ts = incident.slack_channel, incident.slack_ts  # None while the post to chat keeps failing
            view = self._view(incident, now)

            if decide.escalation_step_due(
                severity=incident.severity,
                started_at=incident.started_at,
                escalation_from=incident.escalation_from,
                acked_at=incident.acked_at,
                silenced_until=incident.silenced_until,
                steps_done=incident.escalation_step,
                after=self._after,
                now=now,
            ):
                await self._escalate(session, incident, view, channel, ts, now)
            elif (
                channel is not None
                and ts is not None
                and decide.reminder_due(
                    severity=incident.severity,
                    reminder_count=incident.reminder_count,
                    last_notified_at=incident.last_notified_at,
                    silenced_until=incident.silenced_until,
                    quiet=self._oncall.is_quiet(now),
                    now=now,
                )
            ):
                try:
                    await self._chat.reply(
                        channel, ts, self._locale.t("incident.reminder", n=minutes(now - incident.started_at))
                    )
                except Exception:
                    log.exception("posting reminder for incident %s failed", incident.id)
                    return
                incident.reminder_count += 1
                incident.last_notified_at = now
                self._event(session, incident, now, "reminder")
                await session.commit()

    # ---- actions from chat -------------------------------------------------------------------

    async def _act_on_open(
        self, incident_id: int, change: Callable[[Incident, AsyncSession, datetime], Awaitable[None]]
    ) -> bool:
        """Apply a change to an open incident, then refresh its chat message. False if it is not open."""
        now = self._clock()
        async with self._lock_for(incident_id), self._sessions() as session:  # not while a page is going out
            incident = await session.get(Incident, incident_id)
            if incident is None or incident.status != "open":
                return False
            await change(incident, session, now)
            await session.commit()
            await self._refresh_message(incident, now)
            return True

    async def incident_of_message(self, channel: str, ts: str) -> int | None:
        """The incident whose Slack message is this one (the thread a question was asked in), or None."""
        async with self._sessions() as session:
            return await session.scalar(
                select(Incident.id).where(Incident.slack_channel == channel, Incident.slack_ts == ts)
            )

    async def acknowledge(self, incident_id: int, user_id: str) -> bool:
        async def change(incident: Incident, session: AsyncSession, now: datetime) -> None:
            if incident.acked_at is None:
                incident.acked_by, incident.acked_at = user_id, now
                self._event(session, incident, now, "acked", user_id)

        return await self._act_on_open(incident_id, change)

    async def silence(self, incident_id: int, user_id: str, duration: timedelta) -> bool:
        async def change(incident: Incident, session: AsyncSession, now: datetime) -> None:
            incident.silenced_until = now + duration
            self._event(session, incident, now, "silenced", f"{user_id} for {minutes(duration)} min")

        return await self._act_on_open(incident_id, change)

    async def _refresh_message(self, incident: Incident, now: datetime) -> None:
        if incident.slack_channel is None or incident.slack_ts is None:
            return
        try:
            async with self._sessions() as session:
                related = await self._related(session, incident)
            view = self._view(incident, now, related)
            await self._chat.update_incident(view, incident.slack_channel, incident.slack_ts)
        except Exception:
            log.exception("updating the chat message of incident %s failed", incident.id)

    async def _refresh_by_id(self, incident_id: int) -> None:
        """Redraw the chat message after alerts joined, left or changed the severity."""
        async with self._lock_for(incident_id), self._sessions() as session:
            incident = await session.get(Incident, incident_id)
        if incident is not None:
            await self._refresh_message(incident, self._clock())
