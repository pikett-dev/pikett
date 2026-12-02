"""Reboot question in Slack.

When the patch report says `reboot_required`, the ops channel gets "Sonntag 04:00 neu starten?" with an approval
button, posted between 08:00 and 21:00 (the report arrives at 03:40). Only allowed users may press it (checked in
ButtonActions), the button works once, from the moment the question is posted until the window it names. A question
nobody approved expires when that window starts and is asked again with the next patch report; an approval is good
until two hours after its Sunday 04:00. Approving only records who and when; the planned time is fixed when the question
is posted, and the reboot is a runbook of the ops-runner. Without an approval nothing happens.
"""

import hashlib
import hmac
import json
import logging
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta, tzinfo
from typing import Any
from urllib.parse import quote

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.i18n import Locale
from app.models import HostReport, RebootRequest
from app.notify.base import LOG_CHANNEL, ChatNotifier
from app.notify.blocks import escape
from app.security.base import CheckBase

log = logging.getLogger(__name__)

ACTION_ID = "reboot_approve"
REBOOT_WEEKDAY = 6  # Sunday
REBOOT_AT = time(4, 0)
# A server in `self_rebooting_hosts` restarts itself on Sundays when /var/run/reboot-required exists: the cron job
# /etc/cron.d/ops-weekly-reboot written by deploy/ops-server/cloud-init.yaml (`0 5 * * 0`). Keep both in step.
SELF_REBOOT_AT = time(5, 0)
SELF_REBOOT_TIME = SELF_REBOOT_AT.strftime("%H:%M")  # as texts name it
SELF_REBOOT_DONE_AFTER = timedelta(minutes=30)  # a report written before the reboot is judged this long after it
# The patch report arrives at 03:40; the question waits until people are awake, or nobody could press in time.
ASK_FROM, ASK_UNTIL = time(8, 0), time(21, 0)
# An approval is good for its own window only: a runner that was down must not reboot on Tuesday afternoon.
GRACE = timedelta(hours=2)
OPEN = ("asked", "approved")
REASON_LIMIT = 200  # characters of the package list a request keeps
# How long after its window (or, never posted, after its report) the message of a finished request is still brought up
# to date; a deleted message or channel must not be retried forever. Open requests have no such limit.
REFRESH_FOR = timedelta(days=14)
UPGRADED = "before-022"  # `slack_state` of requests that were finished before the column existed: left alone
# The pauses after a posting attempt, the last one repeating. Slack may have taken a message although the call failed,
# so trying every few minutes could fill the channel with copies.
POST_PAUSES = (timedelta(minutes=15), timedelta(hours=1), timedelta(hours=4), timedelta(hours=24))


def next_window(now: datetime, tz: tzinfo, at: time = REBOOT_AT) -> datetime:
    """The next Sunday `at` (default 04:00) in `tz` after `now`."""
    local = now.astimezone(tz)
    days = (REBOOT_WEEKDAY - local.weekday()) % 7
    candidate = datetime.combine(local.date() + timedelta(days=days), at, tzinfo=tz)
    return candidate if candidate > local else candidate + timedelta(days=7)


def window_text(locale: Locale, moment: datetime) -> str:
    at = locale.day_time(moment)
    if moment.astimezone(locale.tz).weekday() == REBOOT_WEEKDAY:
        return locale.t("security.reboot.sunday", at=at)
    return at


def window_end(request: RebootRequest) -> datetime:
    """The end of the window of a request that names one."""
    assert request.scheduled_for is not None  # noqa: S101 (the callers check for a window first)
    return request.scheduled_for + GRACE


def not_runnable(request: RebootRequest | None, now: datetime) -> str | None:
    """Why the job of this approval may not go on, for the audit log: a newer report withdrew the approval, or its
    window has ended. None while it may."""
    if request is None or request.status != "approved":
        return f"the reboot request is {request.status if request else 'gone'}"
    if request.scheduled_for is None:  # nothing writes such an approval; without a window nothing may run
        return "the approval names no window"
    return "the window of the approval has ended" if now >= window_end(request) else None


def lapsed(request: RebootRequest, now: datetime) -> bool:
    """Whether an open question or approval has run out."""
    if request.status == "approved":
        return request.scheduled_for is not None and now > window_end(request)
    return request.expires_at is not None and now >= request.expires_at


def server_path(host: str) -> str:
    return f"/servers/{quote(host, safe='')}"


async def posted_questions(session: AsyncSession) -> list[RebootRequest]:
    """Questions that are in Slack and nobody decided yet, by server. `RebootRules` says which can be approved."""
    rows = await session.scalars(
        select(RebootRequest)
        .where(
            RebootRequest.status == "asked",
            RebootRequest.slack_ts.is_not(None),
            RebootRequest.slack_channel != LOG_CHANNEL,
        )
        .order_by(RebootRequest.host)
    )
    return list(rows)


@dataclass(frozen=True)
class RebootRules:
    """What a reboot request counts as. Slack, the App Home and the web pages all ask here."""

    runners: frozenset[str] = frozenset()  # servers a reboot job can reach: a runner token and the signing key
    self_rebooting: frozenset[str] = frozenset()

    def state(self, request: RebootRequest, now: datetime) -> str:
        """waiting, open, no_runner, self, approved, slot_passed, expired, done or obsolete."""
        if request.status == "done":
            return "done"
        if request.status == "approved":
            return "slot_passed" if lapsed(request, now) else "approved"
        if request.status == "expired":
            return "slot_passed" if request.approved_at else "expired"
        # A server added to the self-rebooting ones while its question was open restarts on its own.
        if request.host in self.self_rebooting:
            return "self"
        if request.status == "obsolete":
            return "obsolete"
        if request.host not in self.runners:
            return "no_runner"
        if request.slack_ts is None or request.expires_at is None:
            return "waiting"
        return "expired" if lapsed(request, now) else "open"


def question(locale: Locale, request: RebootRequest, rules: RebootRules) -> tuple[str, list[dict[str, Any]]]:
    """The Slack message for the request in its current state."""
    head = locale.t("security.reboot.head", host=escape(request.host))
    if request.reason:
        head += f" ({escape(request.reason)})"  # package names come from the report of the server
    if request.status == "asked" and request.host not in rules.runners:
        text = locale.t("security.reboot.no_runner", head=head)
    elif request.status == "asked":
        assert request.scheduled_for is not None  # noqa: S101 (posted rows)
        when = window_text(locale, request.scheduled_for)
        text = locale.t("security.reboot.asked", head=head, when=when)
        button = {
            "type": "button",
            "text": {"type": "plain_text", "text": locale.t("security.reboot.button", when=when)},
            "style": "primary",
            "action_id": ACTION_ID,
            "value": f"{request.id}:{request.token}",
            "confirm": {
                "title": {"type": "plain_text", "text": locale.t("security.reboot.confirm_title")},
                "text": {
                    "type": "plain_text",
                    "text": locale.t("security.reboot.confirm_text", host=request.host, when=when),
                },
                "confirm": {"type": "plain_text", "text": locale.t("slack.approve")},
                "deny": {"type": "plain_text", "text": locale.t("slack.cancel")},
            },
        }
        return text, [
            {"type": "section", "text": {"type": "mrkdwn", "text": text}},
            {"type": "actions", "elements": [button]},
        ]
    elif request.status == "approved":
        assert request.approved_at is not None and request.scheduled_for is not None  # noqa: S101
        text = locale.t(
            "security.reboot.approved",
            head=head,
            id=request.approved_by,
            at=locale.clock(request.approved_at),
            when=window_text(locale, request.scheduled_for),
        )
    elif request.status == "expired" and request.approved_at is not None:
        text = locale.t("security.reboot.slot_passed", head=head)
    elif request.status == "expired":
        text = locale.t("security.reboot.expired", head=head)
    elif request.status == "obsolete" and request.retired_for_self_reboot:
        text = locale.t("security.reboot.self", head=head, own=SELF_REBOOT_TIME)
    elif request.status == "obsolete":
        text = locale.t("security.reboot.obsolete", head=head)
    else:
        text = locale.t("security.reboot.done", head=head)
    return text, [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]


def _fingerprint(text: str, blocks: list[dict[str, Any]]) -> str:
    return hashlib.sha256(json.dumps([text, blocks], sort_keys=True).encode()).hexdigest()


class RebootQuestions(CheckBase):
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        chat: ChatNotifier,
        clock: Callable[[], datetime],
        *,
        rules: RebootRules,
        locale: Locale,
    ) -> None:
        self._locale = locale
        self._sessions = sessions
        self._chat = chat
        self._clock = clock
        self.rules = rules

    async def on_patch_report(self, report: HostReport) -> None:
        """Ask when the server needs a reboot; retire the question when it no longer does."""
        if report.host in self.rules.self_rebooting:
            return
        now = self._clock()
        needed = bool(report.data.get("reboot_required"))
        reason = ", ".join(str(p) for p in report.data.get("reboot_packages") or [])[:REASON_LIMIT]
        async with self._sessions() as session, session.begin():
            current = await session.scalar(
                select(RebootRequest)
                .where(RebootRequest.host == report.host, RebootRequest.status.in_(OPEN))
                .with_for_update()  # a button press must not be overwritten by what this report decides
            )
            if current is not None and lapsed(current, now):
                current.status = "expired"
                await session.flush()  # frees the host for the new question (one open row per host)
                current = None
            if current is not None and not needed:
                current.status = "obsolete"
            elif current is not None and current.status == "asked":
                current.reason = reason  # open for days, so it has to name today's packages
            elif current is None and needed:
                token = secrets.token_urlsafe(16)
                session.add(
                    RebootRequest(host=report.host, reason=reason, requested_at=now, status="asked", token=token)
                )
        # Only this server's question: a slow Slack must not hold up a report with the retries of all the others.
        await self.periodic(now, only_host=report.host)

    async def periodic(self, now: datetime, *, only_host: str | None = None) -> None:
        """Let old questions and missed approvals expire, retire the questions of servers that now reboot themselves,
        bring posted messages up to date, and post waiting questions in the daytime (again after a Slack failure)."""
        async with self._sessions() as session:
            rows = (await session.scalars(select(RebootRequest).where(RebootRequest.status.in_(OPEN)))).all()
        for request in rows:
            if self._closes_as(request, now):
                async with self._sessions() as session, session.begin():
                    row = await session.get(RebootRequest, request.id, with_for_update=True)
                    if row is not None and row.status in OPEN and (status := self._closes_as(row, now)):
                        row.status = status
                        row.retired_for_self_reboot = status == "obsolete"
        await self._sync(now, only_host)
        if ASK_FROM <= now.astimezone(self._locale.tz).time() < ASK_UNTIL:
            async with self._sessions() as session:
                waiting = await session.scalars(
                    select(RebootRequest.id).where(
                        RebootRequest.status == "asked",
                        RebootRequest.slack_ts.is_(None),
                        or_(RebootRequest.next_post_at.is_(None), RebootRequest.next_post_at <= self._clock()),
                        *([RebootRequest.host == only_host] if only_host else []),
                    )
                )
            for request_id in waiting.all():
                await self._post(request_id)

    def _closes_as(self, request: RebootRequest, now: datetime) -> str | None:
        """The status an open request has to move to, if any. An approval stays: a person decided it."""
        if request.status == "asked" and request.host in self.rules.self_rebooting:
            return "obsolete"
        return "expired" if lapsed(request, now) else None

    async def _sync(self, now: datetime, host: str | None) -> None:
        """Update every message that no longer shows its request: a change of state or packages, or an update that
        failed before."""
        recent = and_(
            func.coalesce(RebootRequest.scheduled_for, RebootRequest.requested_at) > now - REFRESH_FOR,
            RebootRequest.slack_state.is_distinct_from(UPGRADED),
        )
        async with self._sessions() as session:
            rows = await session.scalars(
                select(RebootRequest).where(
                    RebootRequest.slack_ts.is_not(None),
                    RebootRequest.slack_channel != LOG_CHANNEL,
                    or_(RebootRequest.status.in_(OPEN), recent),
                    *([RebootRequest.host == host] if host else []),
                )
            )
        for request in rows.all():
            if request.slack_state != _fingerprint(*question(self._locale, request, self.rules)):
                await self._refresh(request.id)

    async def _refresh(self, request_id: int) -> None:
        """Bring the Slack message up to date. The row stays locked while Slack answers, so a slow edit cannot put an
        old state back over a newer one. A failure leaves `slack_state` as it was: the next periodic step tries
        again."""
        try:
            if not await self._mark_stale(request_id):
                return
            async with self._sessions() as session, session.begin():
                request = await session.get(RebootRequest, request_id, with_for_update=True)
                if request is None or request.slack_channel is None or request.slack_ts is None:
                    return
                text, blocks = question(self._locale, request, self.rules)
                state = _fingerprint(text, blocks)
                if request.slack_state == state:
                    return
                await self._chat.update_message(request.slack_channel, request.slack_ts, text, blocks)
                request.slack_state = state
        except Exception:
            log.exception("updating the reboot question %s failed", request_id)

    async def _mark_stale(self, request_id: int) -> bool:
        """Forget what the message shows before changing it, committed on its own: Slack may apply an edit although
        the call fails, and a request that then returns to its earlier state still has to be sent. False when the
        message is current."""
        async with self._sessions() as session, session.begin():
            request = await session.get(RebootRequest, request_id, with_for_update=True)
            if request is None or request.slack_ts is None:
                return False
            if request.slack_state == _fingerprint(*question(self._locale, request, self.rules)):
                return False
            request.slack_state = None
        return True

    async def _post(self, request_id: int) -> None:
        # The row stays locked while Slack answers, so a report and the periodic step cannot both post it. A failure
        # rolls the post back as a whole: the row waits for the next try, without window or validity.
        host = "?"
        try:
            if not await self._claim_attempt(request_id):
                return
            async with self._sessions() as session, session.begin():
                request = await session.get(RebootRequest, request_id, with_for_update=True)
                if request is None or request.status != "asked" or request.slack_ts is not None:
                    return
                host = request.host
                # A new token per attempt: a message Slack took although the call failed must not approve anything.
                request.token = secrets.token_urlsafe(16)
                # The time the button names is the time that is approved, and the button works until then.
                request.scheduled_for = request.expires_at = next_window(self._clock(), self._locale.tz)
                text, blocks = question(self._locale, request, self.rules)
                request.slack_channel, request.slack_ts = await self._chat.post_ops_message(text, blocks)
                request.slack_state = _fingerprint(text, blocks)
        except Exception:
            log.exception("posting the reboot question %s for %s failed, retrying later", request_id, host)

    async def _claim_attempt(self, request_id: int) -> bool:
        """Count a posting attempt and set the earliest time of the next one. Committed before Slack is called, so an
        attempt that fails, or never returns, counts too."""
        async with self._sessions() as session, session.begin():
            request = await session.get(RebootRequest, request_id, with_for_update=True)
            now = self._clock()
            if request is None or request.status != "asked" or request.slack_ts is not None:
                return False
            if request.next_post_at is not None and now < request.next_post_at:
                return False
            request.post_attempts += 1
            request.next_post_at = now + POST_PAUSES[min(request.post_attempts, len(POST_PAUSES)) - 1]
        return True

    async def approve(self, value: str, user_id: str) -> str | None:
        """The button press of an allowed user. Returns an error text, or None when approved."""
        request_id, _, token = value.partition(":")
        if not request_id.isdigit():
            return self._locale.t("errors.approval_unknown")
        async with self._sessions() as session, session.begin():
            request = await session.get(RebootRequest, int(request_id), with_for_update=True)
            now = self._clock()  # after the lock: waiting for it must not stretch the window
            # A row without a message has no button anybody should be able to press, and no window to approve.
            if request is None or request.slack_ts is None or not hmac.compare_digest(request.token, token):
                return self._locale.t("errors.approval_unknown")
            if request.status == "approved":
                return self._locale.t("errors.reboot_approved")
            state = self.rules.state(request, now)
            if state == "self":
                return self._locale.t("errors.reboot_self", own=SELF_REBOOT_TIME)
            if state == "no_runner":
                return self._locale.t("errors.reboot_no_runner")
            if state != "open":
                return self._locale.t("errors.reboot_expired")
            request.status = "approved"
            request.approved_by, request.approved_at = user_id, now
        await self._refresh(request.id)
        return None

    async def approved_reboot(self, host: str, now: datetime) -> RebootRequest | None:
        """For the ops-runner: an approved reboot of this host that is due now (within its window)."""
        async with self._sessions() as session:
            return await session.scalar(
                select(RebootRequest).where(
                    RebootRequest.host == host,
                    RebootRequest.status == "approved",
                    RebootRequest.scheduled_for <= now,
                    RebootRequest.scheduled_for > now - GRACE,
                )
            )

    async def daily_lines(self, now: datetime) -> list[str]:
        async with self._sessions() as session:
            approved = (await session.scalars(select(RebootRequest).where(RebootRequest.status == "approved"))).all()
        lines = []
        for request in approved:
            assert request.scheduled_for is not None  # noqa: S101
            lines.append(
                self._locale.t(
                    "security.reboot.line",
                    host=request.host,
                    id=request.approved_by,
                    when=window_text(self._locale, request.scheduled_for),
                )
            )
        return lines
