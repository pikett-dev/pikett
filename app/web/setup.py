"""The setup page: what is configured and what is still missing, the on-call calendar and the runbook catalog.

It reads the settings only, never a secret value: a step is done when its setting is present. What a step needs is
written next to it, so a new install can be finished from this page without the README.
"""

from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from app.config import Settings
from app.oncall_ics import segments
from app.web.setup_catalog import runbooks
from app.web.templating import render

router = APIRouter()
WEEKS = 8

SLACK_SCOPES = (
    "chat:write",
    "commands",
    "app_mentions:read",  # questions in an incident thread (@Pikett ...)
)
SLACK_EVENTS = ("app_home_opened", "app_mention")


@dataclass(frozen=True)
class Step:
    key: str  # the i18n key stem: web.setup.<key>.title / .why / .how
    state: str  # ok (done), warn (works, but open to more than it should), new (not set up yet)
    optional: bool = False


def steps(settings: Settings, people: int) -> list[Step]:
    """The checklist, in the order a new install goes through it."""
    return [
        Step("alerts", "ok" if settings.alert_token else "warn"),
        Step(
            "slack",
            "ok" if settings.slack_bot_token and settings.slack_app_token and settings.slack_alerts_channel else "new",
        ),
        Step("allowed", "ok" if settings.slack_allowed_users else "new"),
        Step("oncall", "ok" if people else "new"),
        Step("agent", "ok" if settings.anthropic_api_key else "new", optional=True),
        Step("runner", "ok" if settings.runner_tokens and settings.runner_signing_key else "new", optional=True),
        Step("reports", "ok" if settings.host_report_tokens else "new", optional=True),
        Step("rules", "ok" if settings.vmalert_url else "new", optional=True),
        Step("coolify", "ok" if settings.coolify_url and settings.coolify_token else "new", optional=True),
        Step("changes", "ok" if settings.bitbucket_read_tokens else "new", optional=True),
        Step("fixpr", "ok" if settings.bitbucket_write_tokens else "new", optional=True),
        Step("backups", "ok" if settings.backup_databases and settings.coolify_token else "new", optional=True),
        Step(
            "inputs",
            "ok"
            if any(
                (
                    settings.input_sentry_secret,
                    settings.input_glitchtip_token,
                    settings.input_github_secret,
                    settings.input_bitbucket_secret,
                    settings.coolify_deploy_alerts,
                )
            )
            else "new",
            optional=True,
        ),
        Step("call", "ok" if settings.call_webhook_url else "new", optional=True),
        Step("heartbeat", "ok" if settings.healthchecks_ping_url else "new", optional=True),
        Step("silences", "ok" if settings.web_write_token else "new", optional=True),
        Step("review", "ok" if settings.rules_dir else "new", optional=True),
        Step(
            "web",
            "ok" if settings.web_actions and settings.web_trust_tailscale_headers and settings.web_users else "new",
            optional=True,
        ),
    ]


@router.get("/setup", response_class=HTMLResponse)
async def setup_page(request: Request) -> HTMLResponse:
    settings: Settings = request.app.state.settings
    oncall = getattr(request.app.state, "oncall", None)
    people = len(oncall.current.rotation()) if oncall is not None else 0
    rows = steps(settings, people)
    required = [s for s in rows if not s.optional]
    calendar = segments(oncall.current, request.app.state.locale, datetime.now(UTC), WEEKS) if oncall else []
    context = {
        "calendar": calendar,
        "runbooks": runbooks(getattr(request.app.state, "catalog", None), settings, request.app.state.locale.language),
        "steps": rows,
        "done": sum(s.state == "ok" for s in rows),
        "required_open": sum(s.state != "ok" for s in required),
        "scopes": SLACK_SCOPES,
        "events": SLACK_EVENTS,
        "nav": "setup",
    }
    return render(request, "setup.html", context)
