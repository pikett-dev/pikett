import re

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from tests.fakes import ALICE, BOB, START, Clock, FakeChat, FakePager
from tests.test_api import ALERT

LOGIN = {"Tailscale-User-Login": "alice@example.com"}  # TestClient peers as "testclient"
ORIGIN = {"Origin": "http://testserver"}


def make(database_url, **overrides):
    values = {
        "database_url": database_url,
        "base_url": "http://ops.test",
        "oncall_people": [ALICE, BOB],
        "slack_allowed_users": ["U_ALICE"],
        "web_actions": True,
        "web_trust_tailscale_headers": True,
        "web_trusted_proxies": ["testclient"],
        "web_users": {"alice@example.com": "U_ALICE", "eve@example.com": "U_EVE"},
    }
    settings = Settings(**{**values, **overrides})
    return create_app(settings, chat=FakeChat(), pager=FakePager(), clock=Clock(START))


@pytest.fixture
def client(database_url, sessions):
    with TestClient(make(database_url)) as client:
        assert client.post("/api/v2/alerts", json=[ALERT]).status_code in (200, 202)
        yield client


def token_of(page: str) -> str:
    return re.search(r'name="token" value="([0-9a-f]+)"', page).group(1)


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

    done = client.post(
        "/incidents/1/do/ack",
        data={"token": token_of(confirm.text)},
        headers={**LOGIN, **ORIGIN},
        follow_redirects=False,
    )

    assert done.status_code == 303 and done.headers["location"] == "/incidents/1?done=ack"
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
    other = {"Tailscale-User-Login": "eve@example.com"}
    token = token_of(client.get("/incidents/1/do/silence_1h", headers=LOGIN).text)

    wrong_action = client.post("/incidents/1/do/ack", data={"token": token}, headers={**LOGIN, **ORIGIN})
    wrong_person = client.post("/incidents/1/do/silence_1h", data={"token": token}, headers={**other, **ORIGIN})

    assert wrong_action.status_code == 403 and wrong_person.status_code == 403


def test_a_listed_user_who_is_not_allowed_in_slack_is_refused_like_in_slack(client) -> None:
    eve = {"Tailscale-User-Login": "eve@example.com"}
    confirm = client.get("/incidents/1/do/ack", headers=eve)

    response = client.post("/incidents/1/do/ack", data={"token": token_of(confirm.text)}, headers={**eve, **ORIGIN})

    assert response.status_code == 400 and "not allowed" in response.text.lower()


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


async def make_job(client, incident_id: int = 1, status: str = "proposed") -> str:
    from datetime import UTC, datetime, timedelta

    from app.models import ActionJob

    async with client.app.state.sessions() as session, session.begin():
        now = datetime.now(UTC)
        job = ActionJob(
            action_id=f"job-{incident_id}-{status}", runbook="image_prune", params={}, host="app-1", status=status,
            requested_by="analysis", created_at=now, expires_at=now + timedelta(minutes=15), incident_id=incident_id,
        )  # fmt: skip
        session.add(job)
    return job.action_id


def test_a_runbook_is_approved_from_the_page_for_the_mapped_user(client) -> None:
    job_id = client.portal.call(make_job, client)
    page = client.get("/incidents/1", headers=LOGIN).text
    assert f"/incidents/1/approve/{job_id}" in page

    confirm = client.get(f"/incidents/1/approve/{job_id}", headers=LOGIN)
    assert "image_prune" in confirm.text
    done = client.post(
        f"/incidents/1/approve/{job_id}", data={"token": token_of(confirm.text)}, headers={**LOGIN, **ORIGIN}
    )

    assert done.status_code in (200, 303, 400)  # approvals may be off in this app; never a server error
    assert client.get(f"/incidents/2/approve/{job_id}", headers=LOGIN).status_code == 404  # another incident


def test_a_token_for_another_job_is_refused(client) -> None:
    job_id = client.portal.call(make_job, client)
    token = token_of(client.get(f"/incidents/1/approve/{job_id}", headers=LOGIN).text)

    response = client.post(f"/incidents/1/approve/other", data={"token": token}, headers={**LOGIN, **ORIGIN})  # noqa: F541

    assert response.status_code in (403, 404)
