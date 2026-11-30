import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models import ActionJob, FixPr, Incident, IncidentAnalysis
from tests.fakes import ALICE, BOB, EN, START, Clock, FakeChat, FakePager
from tests.test_api import ALERT
from tests.test_fix_pr import DIFF, REPO, FakeBitbucket

LOGIN = {"Tailscale-User-Login": "alice@example.com"}  # TestClient peers as "testclient"
ORIGIN = {"Origin": "http://testserver"}
APP = "abcdefghijklmnop12345678"


def make(database_url, **overrides):
    values = {
        "database_url": database_url,
        "base_url": "http://testserver",  # the Host of TestClient: identity is only read under BASE_URL's name
        "oncall_people": [ALICE, BOB],
        "slack_allowed_users": ["U_ALICE", "U_BOB"],
        "web_actions": True,
        "web_trust_tailscale_headers": True,
        "web_trusted_proxies": ["testclient"],
        "web_users": {"alice@example.com": "U_ALICE", "bob@example.com": "U_BOB", "eve@example.com": "U_EVE"},
    }
    settings = Settings(**{**values, **overrides})
    return create_app(settings, chat=FakeChat(), pager=FakePager(), clock=Clock(START))


@pytest.fixture
def client(database_url, sessions):
    with TestClient(make(database_url)) as client:
        assert client.post("/api/v2/alerts", json=[ALERT]).status_code in (200, 202)
        yield client


def token_of(page: str) -> str:
    return re.search(r'name="token" value="([0-9]+\.[0-9a-f]{64})"', page).group(1)


def query(client, work):
    """Run `work(session)` in a transaction on the app's own event loop and return its result."""

    async def run():
        async with client.app.state.sessions() as session, session.begin():
            return await work(session)

    return client.portal.call(run)


def add(client, row):
    async def work(session):
        session.add(row)
        await session.flush()
        return row

    return query(client, work)


def fetch(client, model, key):
    return query(client, lambda session: session.get(model, key))


def incident(client, incident_id: int = 1) -> Incident:
    return fetch(client, Incident, incident_id)


def make_job(client, name: str = "one", *, incident_id: int = 1, **values) -> ActionJob:
    now = datetime.now(UTC)
    fields = {
        "action_id": f"job-{name}",
        "runbook": "image_prune",
        "params": {},
        "host": "app-1",
        "status": "proposed",
        "requested_by": "analysis",
        "created_at": now,
        "expires_at": now + timedelta(minutes=15),
        "incident_id": incident_id,
    }
    return add(client, ActionJob(**{**fields, **values}))


def make_analysis(client, *, incident_id: int = 1) -> IncidentAnalysis:
    analysis = dict.fromkeys(("summary", "cause", "affected", "immediate_action", "fix_suggestion", "risk"), "x")
    return add(
        client,
        IncidentAnalysis(
            incident_id=incident_id,
            requested_by="auto",
            status="done",
            started_at=START,
            finished_at=START,
            verified=True,
            analysis={**analysis, "confidence": "high", "evidence": []},
        ),
    )


def make_fix(client, *, incident_id: int = 1, diff: str = DIFF) -> FixPr:
    analysis = make_analysis(client, incident_id=incident_id)
    return add(
        client,
        FixPr(
            token=f"slack-button-value-{analysis.id}",
            analysis_id=analysis.id,
            incident_id=incident_id,
            repo=REPO,
            title="Use the right value",
            diff=diff,
            branch=f"ops-fix/incident-{incident_id}-a{analysis.id}",
            status="proposed",
            created_at=START,
            expires_at=START + timedelta(minutes=15),
        ),
    )


def second_incident(client) -> int:
    other = {**ALERT, "labels": {"alertname": "DiskAlmostFull", "severity": "P2", "host": "app-2"}}
    assert client.post("/api/v2/alerts", json=[other]).status_code in (200, 202)
    assert incident(client, 2) is not None
    return 2


def press(client, path: str):
    """Open the confirmation page and send its form."""
    confirm = client.get(path, headers=LOGIN)
    assert confirm.status_code == 200, confirm.text
    assert confirm.headers["cache-control"] == "no-store"
    data = {"token": token_of(confirm.text)}
    return client.post(path, data=data, headers={**LOGIN, **ORIGIN}, follow_redirects=False)


@dataclass
class FakeAnalysis:
    error: str | None = None
    requests: list[tuple[int, str, bool]] = field(default_factory=list)
    ratings: list[tuple[int, str, str]] = field(default_factory=list)

    async def request(self, incident_id: int, user: str, *, deep: bool = False, question: str = "") -> str | None:
        self.requests.append((incident_id, user, deep))
        return self.error

    async def record_feedback(self, analysis_id: int, user: str, feedback: str) -> str | None:
        self.ratings.append((analysis_id, user, feedback))
        return self.error


def done(response, name: str) -> None:
    assert response.status_code == 303, response.text
    assert response.headers["location"] == f"/incidents/1?done={name}"


def test_the_buttons_are_off_until_the_switch_is_on(database_url, sessions) -> None:
    with TestClient(make(database_url, web_actions=False)) as client:
        client.post("/api/v2/alerts", json=[ALERT])
        page = client.get("/incidents/1", headers=LOGIN).text
        assert "/do/ack" not in page and "WEB_ACTIONS" in page
        assert client.get("/incidents/1/do/ack", headers=LOGIN).status_code == 403


def test_without_a_trusted_identity_the_page_is_read_only(database_url, sessions) -> None:
    with TestClient(make(database_url, web_trust_tailscale_headers=False)) as client:
        client.post("/api/v2/alerts", json=[ALERT])
        # a forged header is ignored when the service is not behind Serve
        assert client.get("/incidents/1/do/ack", headers=LOGIN).status_code == 403
        assert "/do/ack" not in client.get("/incidents/1", headers=LOGIN).text


def test_a_login_that_is_not_listed_only_reads(client) -> None:
    headers = {"Tailscale-User-Login": "mallory@example.com"}

    assert "/do/ack" not in client.get("/incidents/1", headers=headers).text
    assert client.get("/incidents/1/do/ack", headers=headers).status_code == 403


def test_a_press_has_a_confirmation_step_and_a_post_with_a_token(client) -> None:
    assert 'href="/incidents/1/do/ack"' in client.get("/incidents/1", headers=LOGIN).text

    confirm = client.get("/incidents/1/do/ack", headers=LOGIN)
    assert confirm.status_code == 200 and "alice@example.com" in confirm.text
    assert confirm.headers["cache-control"] == "no-store"
    assert incident(client).acked_by is None  # opening the page does nothing

    response = client.post(
        "/incidents/1/do/ack",
        data={"token": token_of(confirm.text)},
        headers={**LOGIN, **ORIGIN},
        follow_redirects=False,
    )

    done(response, "ack")
    assert incident(client).acked_by == "U_ALICE"
    page = client.get("/incidents/1?done=ack", headers=LOGIN).text
    assert "<dd>Alice</dd>" in page and "You took over the incident." in page  # recorded for the Slack id


@pytest.mark.parametrize(
    ("headers", "data"),
    [
        ({**LOGIN}, {"token": "x"}),  # no Origin
        ({**LOGIN, "Origin": "http://evil.example"}, {"token": "x"}),  # another site
        ({**LOGIN, **ORIGIN}, {"token": "0" * 64}),  # wrong token
        ({**LOGIN, **ORIGIN}, {}),  # no token
    ],
)
def test_a_post_without_origin_or_token_does_nothing(client, headers, data) -> None:
    response = client.post("/incidents/1/do/ack", data=data, headers=headers, follow_redirects=False)

    assert response.status_code == 403
    assert "<dd>Alice</dd>" not in client.get("/incidents/1", headers=LOGIN).text


def test_a_token_of_another_person_or_action_is_refused(client) -> None:
    other = {"Tailscale-User-Login": "bob@example.com"}  # may press too, so only the token can refuse
    token = token_of(client.get("/incidents/1/do/silence_1h", headers=LOGIN).text)

    wrong_action = client.post("/incidents/1/do/ack", data={"token": token}, headers={**LOGIN, **ORIGIN})
    wrong_person = client.post("/incidents/1/do/silence_1h", data={"token": token}, headers={**other, **ORIGIN})

    for response in (wrong_action, wrong_person):
        assert response.status_code == 403 and response.json()["detail"] == EN.t("web.actions.bad_token")
    assert incident(client).acked_by is None and incident(client).silenced_until is None


def test_a_listed_user_who_is_not_allowed_in_slack_gets_a_read_only_page(client) -> None:
    eve = {"Tailscale-User-Login": "eve@example.com"}

    page = client.get("/incidents/1", headers=eve).text
    confirm = client.get("/incidents/1/do/ack", headers=eve)
    send = client.post("/incidents/1/do/ack", data={"token": "x"}, headers={**eve, **ORIGIN})

    assert "/do/ack" not in page and EN.t("web.actions.not_allowed") in page
    assert confirm.status_code == 403 and confirm.json()["detail"] == EN.t("web.actions.not_allowed")
    assert send.status_code == 403
    assert incident(client).acked_by is None


def test_an_unknown_action_is_not_found(client) -> None:
    assert client.get("/incidents/1/do/delete", headers=LOGIN).status_code == 404
    assert client.get("/incidents/999/do/ack", headers=LOGIN).status_code == 404


def test_the_header_from_a_peer_that_is_not_a_trusted_proxy_is_ignored(database_url, sessions) -> None:
    with TestClient(make(database_url, web_trusted_proxies=["10.0.0.1"])) as client:
        client.post("/api/v2/alerts", json=[ALERT])
        assert client.get("/incidents/1/do/ack", headers=LOGIN).status_code == 403


def test_pages_cannot_be_framed(client) -> None:
    response = client.get("/incidents/1")

    assert response.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    assert "script-src 'self'" in response.headers["content-security-policy"]


@pytest.mark.parametrize(("name", "hours"), [("silence_1h", 1), ("silence_24h", 24)])
def test_a_mute_press_mutes_for_that_long(client, name, hours) -> None:
    done(press(client, f"/incidents/1/do/{name}"), name)

    assert incident(client).silenced_until == START + timedelta(hours=hours)
    assert EN.t(f"web.actions.done.{name}") in client.get(f"/incidents/1?done={name}", headers=LOGIN).text


@pytest.mark.parametrize(("name", "deep"), [("analyze", False), ("analyze_deep", True)])
def test_an_analyze_press_asks_the_analysis_service_for_the_mapped_user(client, name, deep) -> None:
    client.app.state.button_actions.analysis = analysis = FakeAnalysis()

    done(press(client, f"/incidents/1/do/{name}"), name)

    assert analysis.requests == [(1, "U_ALICE", deep)]


def test_a_refused_press_shows_the_reason_on_the_confirmation_page(client) -> None:
    client.app.state.button_actions.analysis = FakeAnalysis(error="The daily budget is used up.")

    response = press(client, "/incidents/1/do/analyze")

    assert response.status_code == 400 and "The daily budget is used up." in response.text
    assert response.headers["cache-control"] == "no-store"
    assert token_of(response.text)  # the form can be sent again


def test_an_analysis_that_is_not_set_up_is_said_so(client) -> None:
    response = press(client, "/incidents/1/do/analyze")

    assert response.status_code == 400 and EN.t("errors.analysis_off") in response.text


def test_a_press_while_the_service_is_not_ready_is_not_found(client) -> None:
    token = token_of(client.get("/incidents/1/do/ack", headers=LOGIN).text)
    client.app.state.button_actions = None

    response = client.post("/incidents/1/do/ack", data={"token": token}, headers={**LOGIN, **ORIGIN})

    assert response.status_code == 404


def test_an_oversized_form_is_refused(client) -> None:
    response = client.post("/incidents/1/do/ack", data={"token": "x" * 5000}, headers={**LOGIN, **ORIGIN})

    assert response.status_code == 413 and incident(client).acked_by is None


@pytest.mark.parametrize("verdict", ["helpful", "not_helpful"])
def test_a_rating_press_records_the_verdict_for_the_mapped_user(client, verdict) -> None:
    client.app.state.button_actions.analysis = analysis = FakeAnalysis()
    run = make_analysis(client)
    path = f"/incidents/1/rate/{run.id}/{verdict}"
    assert path in client.get("/incidents/1", headers=LOGIN).text

    done(press(client, path), verdict)

    assert analysis.ratings == [(run.id, "U_ALICE", verdict)]


def test_a_rating_with_an_unknown_verdict_or_analysis_is_not_found(client) -> None:
    run = make_analysis(client)

    assert client.get(f"/incidents/1/rate/{run.id}/great", headers=LOGIN).status_code == 404
    assert client.get("/incidents/1/rate/999/helpful", headers=LOGIN).status_code == 404


def test_a_runbook_is_approved_from_the_page_for_the_mapped_user(client) -> None:
    job = make_job(client)
    path = f"/incidents/1/approve/{job.action_id}"
    assert path in client.get("/incidents/1", headers=LOGIN).text
    assert "image_prune" in client.get(path, headers=LOGIN).text

    done(press(client, path), "approve")

    stored = fetch(client, ActionJob, job.id)
    assert (stored.status, stored.approved_by) == ("approved", "U_ALICE")


def test_a_second_approval_of_the_same_job_is_refused(client) -> None:
    job = make_job(client)
    path = f"/incidents/1/approve/{job.action_id}"
    token = token_of(client.get(path, headers=LOGIN).text)
    done(press(client, path), "approve")

    again = client.post(path, data={"token": token}, headers={**LOGIN, **ORIGIN})

    assert again.status_code == 400 and EN.t("errors.approval_done") in again.text


def test_an_expired_proposal_cannot_be_approved(client) -> None:
    # too little time left to run; not yet past, so the tick of the app does not expire it first
    job = make_job(client, expires_at=START + timedelta(seconds=30))

    response = press(client, f"/incidents/1/approve/{job.action_id}")

    assert response.status_code == 400 and EN.t("errors.approval_expired") in response.text
    assert fetch(client, ActionJob, job.id).approved_by is None


def test_the_confirmation_page_of_a_runbook_names_the_application_and_the_commits(database_url, sessions) -> None:
    with TestClient(make(database_url, runner_applications={"app-1": {APP: "core"}})) as client:
        client.post("/api/v2/alerts", json=[ALERT])
        params = {"application": APP, "current": "a" * 40, "commit": "b" * 40}
        job = make_job(client, runbook="redeploy_previous", params=params)

        confirm = client.get(f"/incidents/1/approve/{job.action_id}", headers=LOGIN)

    assert confirm.headers["cache-control"] == "no-store"
    assert f"application=core ({APP})" in confirm.text
    assert "a" * 12 in confirm.text and "b" * 12 in confirm.text and "a" * 13 not in confirm.text


def test_a_fix_pull_request_is_approved_from_the_page(client) -> None:
    bitbucket = FakeBitbucket()
    client.app.state.button_actions.fix_prs._bitbucket = bitbucket
    fix = make_fix(client)
    path = f"/incidents/1/fixpr/{fix.id}"
    page = client.get("/incidents/1", headers=LOGIN).text
    confirm = client.get(path, headers=LOGIN)
    assert path in page and fix.token not in page
    assert "+    value = 2" in confirm.text and "-    value = 1" in confirm.text
    assert fix.token not in confirm.text and confirm.headers["cache-control"] == "no-store"

    done(press(client, path), "fixpr")

    stored = fetch(client, FixPr, fix.id)
    assert (stored.status, stored.approved_by) == ("created", "U_ALICE")
    assert [call[0] for call in bitbucket.calls].count("create_branch") == 1


def test_a_bitbucket_failure_after_the_approval_is_recorded_not_a_server_error(client) -> None:
    client.app.state.button_actions.fix_prs._bitbucket = FakeBitbucket(fail_at="create_branch")
    fix = make_fix(client)

    done(press(client, f"/incidents/1/fixpr/{fix.id}"), "fixpr")

    stored = fetch(client, FixPr, fix.id)
    assert stored.status == "failed" and "500" in stored.error


def test_the_diff_on_the_confirmation_page_is_escaped(client) -> None:
    fix = make_fix(client, diff="+<script>alert(1)</script>")

    page = client.get(f"/incidents/1/fixpr/{fix.id}", headers=LOGIN).text

    assert "<script>alert(1)" not in page and "&lt;script&gt;" in page


def test_a_token_for_another_job_of_the_same_incident_is_refused(client) -> None:
    first, second = make_job(client, "one"), make_job(client, "two")
    token = token_of(client.get(f"/incidents/1/approve/{first.action_id}", headers=LOGIN).text)

    response = client.post(
        f"/incidents/1/approve/{second.action_id}", data={"token": token}, headers={**LOGIN, **ORIGIN}
    )

    assert response.status_code == 403 and response.json()["detail"] == EN.t("web.actions.bad_token")
    assert [fetch(client, ActionJob, job.id).status for job in (first, second)] == ["proposed", "proposed"]


def test_a_token_is_bound_to_its_incident(client) -> None:
    other = second_incident(client)
    token = token_of(client.get("/incidents/1/do/ack", headers=LOGIN).text)

    response = client.post(f"/incidents/{other}/do/ack", data={"token": token}, headers={**LOGIN, **ORIGIN})

    assert response.status_code == 403 and incident(client, other).acked_by is None


def test_ids_of_another_incident_are_not_found(client) -> None:
    other = second_incident(client)
    job, run, fix = make_job(client), make_analysis(client), make_fix(client)

    for path in (f"approve/{job.action_id}", f"rate/{run.id}/helpful", f"fixpr/{fix.id}"):
        assert client.get(f"/incidents/1/{path}", headers=LOGIN).status_code == 200, path
        assert client.get(f"/incidents/{other}/{path}", headers=LOGIN).status_code == 404, path
        send = client.post(f"/incidents/{other}/{path}", data={"token": "x"}, headers={**LOGIN, **ORIGIN})
        assert send.status_code == 404, path


@pytest.mark.parametrize("incident_id", ["0", "-1", "99999999999999999999", "abc"])
def test_an_incident_id_out_of_range_is_rejected_without_a_server_error(client, incident_id) -> None:
    for path in (f"/incidents/{incident_id}", f"/incidents/{incident_id}/live", f"/incidents/{incident_id}/do/ack"):
        assert client.get(path, headers=LOGIN).status_code in (404, 422), path
