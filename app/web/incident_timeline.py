"""One timeline for an incident: what happened (events), what the AI did, what runbooks and fix PRs did.

The page used to list these in four tables. A person looking at an incident at night wants one sequence: the alert,
the page, who took over, what was tried, what came of it. Every entry is a plain value; the template draws it.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

from app.agent.ports import Deployment
from app.i18n import Locale
from app.models import ActionAudit, ActionJob, FixPr, IncidentAnalysis, IncidentEvent

BAD_EVENTS = {"escalated", "reopened"}
OK_EVENTS = {"resolved", "acked"}


@dataclass(frozen=True)
class Entry:
    at: datetime
    kind: str  # event, analysis, action, fix, deploy, health: says where the line comes from
    title: str
    detail: str = ""
    tone: str = "muted"  # muted, ok, warn, bad: always shown with an icon and the text, never as colour alone
    href: str = ""  # an anchor further down the page


def _who(people: dict[str, str], user: str) -> str:
    return people.get(user, user)


def build(
    locale: Locale,
    events: Sequence[IncidentEvent],
    details: dict[int, str],
    analyses: Sequence[IncidentAnalysis],
    actions: Sequence[ActionJob],
    fixes: Sequence[FixPr],
    people: dict[str, str],
    deploys: Sequence[Deployment] = (),
    checks: Sequence[ActionAudit] = (),
) -> list[Entry]:
    """All entries, oldest first."""
    t: Callable[..., str] = locale.t
    entries = [
        Entry(
            e.at,
            "event",
            locale.label("web.incident.event", e.kind),
            details.get(e.id, ""),
            "bad" if e.kind in BAD_EVENTS else "ok" if e.kind in OK_EVENTS else "muted",
        )
        for e in events
    ]
    for run in analyses:
        who = t("web.incident.auto") if run.requested_by == "auto" else _who(people, run.requested_by)
        href = f"#analysis-{run.id}"
        entries.append(Entry(run.started_at, "analysis", t("web.timeline.analysis_started", who=who), href=href))
        if run.finished_at and run.status == "failed":
            entries.append(Entry(run.finished_at, "analysis", t("web.timeline.analysis_failed"), tone="bad", href=href))
        elif run.finished_at:
            summary = (run.analysis or {}).get("summary", "")
            entries.append(Entry(run.finished_at, "analysis", t("web.timeline.analysis_done"), summary, "ok", href))
    for job in actions:
        href = f"#action-{job.id}"
        what = f"{job.runbook} / {job.host}"
        entries.append(Entry(job.created_at, "action", t("web.timeline.action_proposed", what=what), href=href))
        if job.approved_at:
            who = _who(people, job.approved_by or "")
            entries.append(
                Entry(job.approved_at, "action", t("web.timeline.action_approved", who=who), what, href=href)
            )
        if job.finished_at:
            bad = job.status in ("failed", "rejected")
            status = locale.label("web.action_status", job.status)
            title = t("web.timeline.action_finished", what=what, status=status)
            entries.append(Entry(job.finished_at, "action", title, job.summary, "bad" if bad else "ok", href))
    for fix in fixes:
        entries.append(Entry(fix.created_at, "fix", t("web.timeline.fix_proposed", repo=fix.repo), fix.title))
        if fix.approved_at:
            who = _who(people, fix.approved_by or "")
            entries.append(Entry(fix.approved_at, "fix", t("web.timeline.fix_approved", who=who), fix.title))
        if fix.pr_url and fix.finished_at:
            entries.append(Entry(fix.finished_at, "fix", t("web.timeline.fix_opened"), fix.pr_url, "ok"))
    for deploy in deploys:
        what = f"{deploy.service} {deploy.commit[:7]}".strip()
        title = t("web.timeline.deploy", what=what)
        entries.append(Entry(deploy.finished_at or deploy.created_at, "deploy", title, deploy.message[:200]))
    jobs = {job.id: job for job in actions}
    for check in checks:
        job = jobs[check.job_id or 0]
        result = check.event.removeprefix("verify_")
        title = locale.label("web.verify", result)
        tone = {"ok": "ok", "recovered": "ok", "red": "bad"}.get(result, "warn")
        detail = check.detail
        entries.append(
            Entry(check.at, "health", f"{title}: {job.runbook} / {job.host}", detail, tone, f"#action-{job.id}")
        )
    return sorted(entries, key=lambda entry: entry.at)
