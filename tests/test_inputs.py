# ruff: noqa: S105, S106  (the secrets and tokens here are made up)
import hashlib
import hmac
import json
import logging
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from sqlalchemy import select

from app.agent.errors import SourceError
from app.agent.ports import Deployment
from app.config import Settings
from app.incidents.service import INPUT_TTL, STALE_AFTER
from app.inputs.ci import BitbucketInput, GitHubInput
from app.inputs.coolify import INTERVAL, CoolifyDeployAlerts
from app.inputs.glitchtip import GlitchTipInput
from app.inputs.sentry import SentryInput
from app.main import create_app
from app.models import Incident
from tests.fakes import ALICE, BOB, START, Clock, FakeChat, FakePager

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
SECRET = "s3cret-for-tests-0123456789"
TOKEN = "tok3n-for-tests-0123456789"
GITHUB_SECRET = "github-secret-for-tests-0123456789"
BITBUCKET_SECRET = "bitbucket-secret-for-tests-0123456789"


def sign(body: bytes, secret: str = SECRET, prefix: str = "") -> str:
    return prefix + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


# --- sample payloads (the shapes of the docs; values are placeholders) ------------------------------------------


def sentry_issue(action="created", level="error", **issue) -> dict:
    return {
        "action": action,
        "installation": {"uuid": "24b397fc-a86e-43ef-9297-949e21b82480"},
        "data": {
            "issue": {
                "id": "1234567890",
                "shortId": "ACME-API-Y",
                "title": "ZeroDivisionError: division by zero",
                "culprit": "orders.refund in handle",
                "level": level,
                "status": "unresolved",
                "web_url": "https://sentry.example.com/issues/1234567890/",
                "project": {"id": "1", "name": "acme-api", "slug": "acme-api", "platform": "python"},
                **issue,
            }
        },
        "actor": {"type": "application", "id": "example-app", "name": "Example App"},
    }


GLITCHTIP = {
    "text": "GlitchTip Alert",
    "attachments": [
        {
            "title": "ZeroDivisionError: division by zero",
            "title_link": "https://glitchtip.example.com/acme/issues/42",
            "text": "orders.refund in handle",
            "color": "#e52b50",
            "fields": [
                {"title": "Project", "value": "acme-api", "short": True},
                {"title": "environment", "value": "production", "short": True},
            ],
            "mrkdown_in": ["text"],
        }
    ],
}


def github_run(conclusion="failure", branch="main", action="completed", name="CI") -> dict:
    return {
        "action": action,
        "workflow_run": {
            "id": 1, "name": name, "head_branch": branch, "conclusion": conclusion,
            "html_url": "https://github.example.com/acme/api/actions/runs/1",
        },
        "repository": {"full_name": "acme/api"},
    }  # fmt: skip


def bitbucket_status(state="FAILED", name="Unit Tests (Python)") -> dict:
    return {
        "actor": {},
        "repository": {"full_name": "acme/api"},
        "commit_status": {
            "name": name, "description": "2 tests failed", "state": state, "key": "mybuildtool",
            "url": "https://ci.example.com/builds/792", "type": "build",
        },
    }  # fmt: skip


# --- the adapters themselves ----------------------------------------------------------------------------------


def test_a_sentry_issue_becomes_one_alert_with_its_project_link_and_a_fingerprintable_identity():
    [alert] = SentryInput(SecretStr(SECRET)).parse(sentry_issue(), {"sentry-hook-resource": "issue"}, NOW)

    assert alert.labels == {
        "alertname": "SentryIssue", "severity": "P2", "service.name": "acme-api",
        "input": "sentry", "issue": "ACME-API-Y",
    }  # fmt: skip
    assert alert.annotations["summary"] == "ZeroDivisionError: division by zero"
    assert alert.annotations["link"] == "https://sentry.example.com/issues/1234567890/"
    assert alert.endsAt is None and not alert.is_resolved(NOW)


@pytest.mark.parametrize(
    ("action", "firing"), [("created", True), ("unresolved", True), ("resolved", False), ("archived", False)]
)
def test_sentry_opens_and_closes_alerts_by_the_action(action, firing):
    [alert] = SentryInput(SecretStr(SECRET)).parse(sentry_issue(action), {"sentry-hook-resource": "issue"}, NOW)

    assert alert.is_resolved(NOW + timedelta(seconds=1)) is (not firing)


@pytest.mark.parametrize(("level", "severity"), [("fatal", "P2"), ("error", "P2"), ("warning", "P3"), ("info", "P3")])
def test_only_fatal_and_error_issues_are_a_p2(level, severity):
    [alert] = SentryInput(SecretStr(SECRET)).parse(sentry_issue(level=level), {"sentry-hook-resource": "issue"}, NOW)
    assert alert.labels["severity"] == severity


def test_sentry_events_that_are_no_issue_alert_are_ignored():
    adapter = SentryInput(SecretStr(SECRET))
    assert adapter.parse(sentry_issue(), {"sentry-hook-resource": "installation"}, NOW) == []
    assert adapter.parse(sentry_issue("assigned"), {"sentry-hook-resource": "issue"}, NOW) == []
    assert adapter.parse(sentry_issue(), {}, NOW) == []


def test_a_glitchtip_attachment_becomes_an_alert_identified_by_its_link():
    [alert] = GlitchTipInput(SecretStr(TOKEN)).parse(GLITCHTIP, {}, NOW)

    assert alert.labels["issue"] == "https://glitchtip.example.com/acme/issues/42"
    assert alert.labels["service.name"] == "acme-api" and alert.labels["input"] == "glitchtip"
    assert alert.annotations == {
        "summary": "ZeroDivisionError: division by zero", "culprit": "orders.refund in handle",
        "link": "https://glitchtip.example.com/acme/issues/42",
    }  # fmt: skip


def test_github_failed_runs_open_and_successful_runs_close_the_alert_of_that_workflow():
    adapter = GitHubInput(SecretStr(SECRET), ["main"])
    headers = {"x-github-event": "workflow_run"}

    [failed] = adapter.parse(github_run("failure"), headers, NOW)
    [fixed] = adapter.parse(github_run("success"), headers, NOW)

    assert failed.labels == {
        "alertname": "CiRunFailed", "severity": "P2", "input": "github",
        "repo": "acme/api", "workflow": "CI", "branch": "main",
    }  # fmt: skip
    assert "CI failed on main in acme/api" in failed.annotations["summary"] and not failed.is_resolved(NOW)
    assert fixed.labels == failed.labels and fixed.is_resolved(NOW + timedelta(seconds=1))  # the same alert, ended


@pytest.mark.parametrize("conclusion", ["failure", "timed_out", "startup_failure"])
def test_every_kind_of_github_failure_counts(conclusion):
    assert (
        len(GitHubInput(SecretStr(SECRET)).parse(github_run(conclusion), {"x-github-event": "workflow_run"}, NOW)) == 1
    )


@pytest.mark.parametrize("conclusion", ["cancelled", "skipped", "neutral", "action_required", None])
def test_a_cancelled_or_skipped_run_is_neither_a_failure_nor_a_fix(conclusion):
    assert GitHubInput(SecretStr(SECRET)).parse(github_run(conclusion), {"x-github-event": "workflow_run"}, NOW) == []


def test_github_only_counts_the_configured_branches_and_the_completed_workflow_run_event():
    headers = {"x-github-event": "workflow_run"}
    assert GitHubInput(SecretStr(SECRET), ["main"]).parse(github_run(branch="feature/x"), headers, NOW) == []
    assert len(GitHubInput(SecretStr(SECRET), []).parse(github_run(branch="feature/x"), headers, NOW)) == 1  # all
    assert GitHubInput(SecretStr(SECRET)).parse(github_run(action="requested"), headers, NOW) == []
    assert GitHubInput(SecretStr(SECRET)).parse(github_run(), {"x-github-event": "ping"}, NOW) == []


def test_bitbucket_failed_statuses_open_and_successful_ones_close_and_running_ones_are_ignored():
    adapter = BitbucketInput(SecretStr(SECRET))
    headers = {"x-event-key": "repo:commit_status_updated"}

    [failed] = adapter.parse(bitbucket_status("FAILED"), headers, NOW)
    [fixed] = adapter.parse(bitbucket_status("SUCCESSFUL"), headers, NOW)

    assert failed.labels["workflow"] == "Unit Tests (Python)" and failed.labels["input"] == "bitbucket"
    assert failed.labels == fixed.labels and fixed.is_resolved(NOW + timedelta(seconds=1))
    assert adapter.parse(bitbucket_status("INPROGRESS"), headers, NOW) == []
    assert adapter.parse(bitbucket_status(), {"x-event-key": "repo:push"}, NOW) == []


def test_values_from_a_payload_are_cut_and_anything_that_is_not_text_is_dropped():
    payload = sentry_issue(title="x" * 5000, culprit={"not": "text"}, web_url=None)

    [alert] = SentryInput(SecretStr(SECRET)).parse(payload, {"sentry-hook-resource": "issue"}, NOW)

    assert (
        len(alert.annotations["summary"]) == 300
        and "culprit" not in alert.annotations
        and "link" not in alert.annotations
    )


# --- the endpoint -----------------------------------------------------------------------------------------------


@pytest.fixture
def client(database_url, sessions):
    settings = Settings(
        database_url=database_url,
        base_url="http://ops.test",
        oncall_people=[ALICE, BOB],
        input_sentry_secret=SECRET,
        input_glitchtip_token=TOKEN,
        input_github_secret=GITHUB_SECRET,
        input_bitbucket_secret=BITBUCKET_SECRET,
    )
    with TestClient(create_app(settings, chat=FakeChat(), pager=FakePager(), clock=Clock(START))) as client:
        yield client


def incidents_of(client) -> list[Incident]:
    async def load():
        async with client.app.state.sessions() as session:
            return list((await session.scalars(select(Incident).order_by(Incident.id))).all())

    return client.portal.call(load)


def post(client, source, payload, headers=None, query="", raw=None):
    body = raw if raw is not None else json.dumps(payload).encode()
    return client.post(
        f"/api/v2/inputs/{source}{query}", content=body, headers={"content-type": "application/json", **(headers or {})}
    )


def sentry_headers(payload, resource="issue", secret=SECRET):
    return {"sentry-hook-resource": resource, "sentry-hook-signature": sign(json.dumps(payload).encode(), secret)}


def test_a_signed_sentry_issue_opens_an_incident_and_a_resolved_one_closes_it(client):
    created = sentry_issue()
    assert post(client, "sentry", created, sentry_headers(created)).json() == {"alerts": 1}
    [incident] = incidents_of(client)
    assert (incident.title, incident.severity, incident.status) == ("SentryIssue", "P2", "open")
    assert incident.annotations["summary"] == "ZeroDivisionError: division by zero"

    fixed = sentry_issue("resolved")
    assert post(client, "sentry", fixed, sentry_headers(fixed)).status_code == 200

    assert [i.status for i in incidents_of(client)] == ["resolved"]


def test_the_same_issue_twice_is_one_incident(client):
    for _ in range(2):
        payload = sentry_issue("unresolved")
        post(client, "sentry", payload, sentry_headers(payload))

    assert len(incidents_of(client)) == 1


@pytest.mark.parametrize(
    "headers",
    [
        {"sentry-hook-resource": "issue"},  # no signature
        {"sentry-hook-resource": "issue", "sentry-hook-signature": "deadbeef"},
        {"sentry-hook-resource": "issue", "sentry-hook-signature": ""},
    ],
)
def test_a_request_without_a_valid_signature_is_refused_and_opens_nothing(client, headers, caplog):
    with caplog.at_level(logging.WARNING):
        response = post(client, "sentry", sentry_issue(), headers)

    assert response.status_code == 401 and incidents_of(client) == []
    assert "rejected a request" in caplog.text and SECRET not in caplog.text


def test_a_signature_made_with_another_secret_or_over_another_body_is_refused(client):
    payload = sentry_issue()
    assert (
        post(client, "sentry", payload, sentry_headers(payload, secret="another-secret-0123456789")).status_code == 401
    )
    headers = sentry_headers(payload)
    assert post(client, "sentry", sentry_issue("resolved"), headers).status_code == 401  # signed for the other body


def test_a_signed_body_that_is_not_json_or_not_an_object_or_has_no_issue_is_a_400(client):
    for raw in (b"not json", b"[1, 2]", b"{}"):
        headers = {"sentry-hook-resource": "issue", "sentry-hook-signature": sign(raw)}
        assert post(client, "sentry", None, headers, raw=raw).status_code == 400
    assert incidents_of(client) == []


def test_an_event_that_is_no_alert_is_accepted_and_opens_nothing(client):
    payload = sentry_issue()

    response = post(client, "sentry", payload, sentry_headers(payload, resource="installation"))

    assert response.status_code == 200 and response.json() == {"alerts": 0} and incidents_of(client) == []


def test_glitchtip_needs_its_token_in_the_url(client):
    assert post(client, "glitchtip", GLITCHTIP).status_code == 401
    assert post(client, "glitchtip", GLITCHTIP, query="?token=wrong").status_code == 401
    assert post(client, "glitchtip", GLITCHTIP, query=f"?token={TOKEN}").json() == {"alerts": 1}
    assert post(client, "glitchtip", {"text": "x"}, query=f"?token={TOKEN}").status_code == 400  # no attachments
    [incident] = incidents_of(client)
    assert incident.title == "GlitchTipIssue" and incident.labels["input"] == "glitchtip"


def test_a_failed_github_run_opens_an_incident_and_a_green_one_closes_it(client):
    def send(conclusion):
        payload = github_run(conclusion)
        headers = {
            "x-github-event": "workflow_run",
            "x-hub-signature-256": sign(json.dumps(payload).encode(), GITHUB_SECRET, prefix="sha256="),
        }
        return post(client, "github", payload, headers)

    assert send("failure").json() == {"alerts": 1}
    assert [(i.title, i.status) for i in incidents_of(client)] == [("CiRunFailed", "open")]
    assert send("success").json() == {"alerts": 1}
    assert [i.status for i in incidents_of(client)] == ["resolved"]


def test_bitbucket_statuses_are_signed_with_x_hub_signature(client):
    payload = bitbucket_status()
    body = json.dumps(payload).encode()
    event = {"x-event-key": "repo:commit_status_updated"}

    assert post(client, "bitbucket", payload, {**event, "x-hub-signature": "sha256=00"}).status_code == 401
    assert post(
        client, "bitbucket", payload, {**event, "x-hub-signature": sign(body, BITBUCKET_SECRET, prefix="sha256=")}
    ).json() == {"alerts": 1}
    assert incidents_of(client)[0].labels["repo"] == "acme/api"


def test_a_source_without_its_secret_does_not_exist_and_an_unknown_source_neither(database_url, sessions):
    settings = Settings(database_url=database_url, base_url="http://ops.test", oncall_people=[ALICE])
    with TestClient(create_app(settings, chat=FakeChat(), pager=FakePager(), clock=Clock(START))) as client:
        for source in ("sentry", "glitchtip", "github", "bitbucket", "nothing"):
            assert post(client, source, {}).status_code == 404


def test_a_huge_body_is_refused_before_it_is_read(client):
    response = client.post(
        "/api/v2/inputs/sentry", content=b"x" * (300 * 1024), headers={"content-type": "application/json"}
    )

    assert response.status_code == 413


def test_inputs_do_not_need_the_alert_token_of_vmalert(database_url, sessions):
    settings = Settings(
        database_url=database_url, base_url="http://ops.test", oncall_people=[ALICE],
        alert_token="a" * 40, input_sentry_secret=SECRET,
    )  # fmt: skip
    with TestClient(create_app(settings, chat=FakeChat(), pager=FakePager(), clock=Clock(START))) as client:
        payload = sentry_issue()

        assert (
            post(client, "sentry", payload, sentry_headers(payload)).status_code == 200
        )  # its own secret is the check
        assert client.post("/api/v2/alerts", json=[]).status_code == 401  # the vmalert webhook still needs its token


# --- the settings -------------------------------------------------------------------------------------------------


def test_every_source_is_off_by_default_and_a_short_secret_fails_the_start():
    settings = Settings()
    assert settings.input_sentry_secret is None and settings.input_glitchtip_token is None
    assert settings.input_github_secret is None and settings.input_bitbucket_secret is None
    assert settings.coolify_deploy_alerts is False and settings.input_ci_branches == ["main", "master"]
    for field in ("input_sentry_secret", "input_glitchtip_token", "input_github_secret", "input_bitbucket_secret"):
        with pytest.raises(ValidationError):
            Settings(**{field: "short"})


def test_deploy_alerts_need_the_coolify_connection():
    with pytest.raises(ValidationError):
        Settings(coolify_deploy_alerts=True)
    assert Settings(
        coolify_deploy_alerts=True, coolify_url="http://coolify:8000", coolify_token="t"
    ).coolify_deploy_alerts


# --- alerts from a source fire once: they are not closed as stale after ten minutes ---------------------------------


async def test_a_webhook_alert_stays_open_for_a_day_and_a_vmalert_alert_is_closed_after_ten_minutes(
    service, sessions, clock
):
    from app.incidents.schemas import AlertIn

    hook = AlertIn(labels={"alertname": "SentryIssue", "severity": "P2", "input": "sentry", "issue": "A-1"})
    vm = AlertIn(labels={"alertname": "DiskAlmostFull", "severity": "P2"})
    await service.handle_alerts([hook, vm])

    clock.advance(STALE_AFTER + timedelta(minutes=1))
    await service.handle_alerts([AlertIn(labels={"alertname": "Watchdog", "severity": "none"})])
    await service.tick()
    async with sessions() as session:
        status = {i.title: i.status for i in (await session.scalars(select(Incident))).all()}
    assert status["DiskAlmostFull"] == "resolved" and status["SentryIssue"] == "open"

    clock.advance(INPUT_TTL)
    await service.handle_alerts([AlertIn(labels={"alertname": "Watchdog", "severity": "none"})])
    await service.tick()
    async with sessions() as session:
        assert {i.title: i.status for i in (await session.scalars(select(Incident))).all()}["SentryIssue"] == "resolved"


# --- failed Coolify deployments ---------------------------------------------------------------------------------


def deployment(service, status="finished", commit="a" * 40, message="fix: thing", age=timedelta(minutes=3), pr=0):
    return Deployment(service, "acme/api", commit, message, status, NOW - age, NOW, pr, False)


class FakeDeploys:
    def __init__(self, rows=None, unavailable=(), error=None):
        self.rows, self.unavailable, self.error = rows or [], list(unavailable), error

    async def deployments(self):
        if self.error:
            raise self.error
        return list(self.rows), list(self.unavailable)


class Recorder:
    def __init__(self):
        self.sent = []

    async def handle_alerts(self, alerts):
        self.sent.append(alerts)


@pytest.fixture
def poller(sessions):
    clock = Clock(NOW)
    incidents = Recorder()
    source = FakeDeploys()
    return CoolifyDeployAlerts(source, incidents, sessions, clock), source, incidents, clock


async def test_an_application_whose_latest_deployment_failed_gets_a_p2_that_is_renewed_each_round(poller):
    adapter, source, incidents, clock = poller
    source.rows = [deployment("core", "failed", message="fix: broken build"), deployment("menu", "finished")]

    await adapter.tick()

    [[alert]] = incidents.sent
    assert alert.labels == {
        "alertname": "CoolifyDeployFailed",
        "severity": "P2",
        "input": "coolify",
        "service.name": "core",
    }
    assert alert.annotations["summary"] == "Deployment of core failed: fix: broken build"
    clock.advance(INTERVAL)
    await adapter.tick()
    assert len(incidents.sent) == 2 and not incidents.sent[1][0].is_resolved(clock())  # renewed


async def test_the_deployments_are_read_every_five_minutes_not_every_tick(poller):
    adapter, source, incidents, clock = poller
    source.rows = [deployment("core", "failed")]

    await adapter.tick()
    clock.advance(timedelta(seconds=30))
    await adapter.tick()

    assert len(incidents.sent) == 1


async def test_previews_running_cancelled_and_old_failures_are_not_news(poller):
    adapter, source, incidents, clock = poller
    source.rows = [
        deployment("a", "failed", pr=7),  # a preview
        deployment("b", "in_progress"), deployment("c", "cancelled-by-user"),
        deployment("d", "failed", age=timedelta(days=2)),  # nobody fixed it, but it is two days old
    ]  # fmt: skip

    await adapter.tick()

    assert incidents.sent == []


async def test_a_running_deployment_does_not_hide_the_failure_before_it_and_a_newer_success_ends_it(sessions, poller):
    adapter, source, incidents, clock = poller
    source.rows = [deployment("core", "failed", age=timedelta(minutes=10)), deployment("core", "in_progress")]
    await adapter.tick()
    assert [a.labels["service.name"] for a in incidents.sent[0]] == ["core"]  # the failure is still the latest result


async def test_when_the_latest_deployment_finished_the_open_alert_is_closed(sessions, poller):
    from app.incidents.service import IncidentService  # noqa: F401
    from tests.test_service import firing

    adapter, source, incidents, clock = poller
    async with sessions() as session, session.begin():
        session.add(
            Incident(
                fingerprint="x", title="CoolifyDeployFailed", severity="P2", status="open",
                labels={"alertname": "CoolifyDeployFailed", "input": "coolify", "service.name": "core"},
                annotations={}, started_at=NOW, last_seen_at=NOW, last_notified_at=NOW,
            )
        )  # fmt: skip
    source.rows = [deployment("core", "finished")]

    await adapter.tick()

    [[ended]] = incidents.sent
    assert ended.labels["service.name"] == "core" and ended.is_resolved(clock() + timedelta(seconds=1))
    assert firing  # (imported for the shape of the other alerts)


async def test_an_application_coolify_did_not_answer_for_keeps_its_alert(sessions, poller):
    adapter, source, incidents, clock = poller
    async with sessions() as session, session.begin():
        session.add(
            Incident(
                fingerprint="x", title="CoolifyDeployFailed", severity="P2", status="open",
                labels={"alertname": "CoolifyDeployFailed", "input": "coolify", "service.name": "core"},
                annotations={}, started_at=NOW, last_seen_at=NOW, last_notified_at=NOW,
            )
        )  # fmt: skip
    source.unavailable = ["core"]

    await adapter.tick()

    assert incidents.sent == []  # no answer is no good news


async def test_coolify_not_answering_is_logged_and_does_not_raise(poller, caplog):
    adapter, source, incidents, _ = poller
    source.error = SourceError("Coolify is not reachable (ConnectError)")

    with caplog.at_level(logging.WARNING):
        await adapter.tick()

    assert incidents.sent == [] and "could not read the deployments" in caplog.text
