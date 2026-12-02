"""Approving a pending reboot on the web pages."""

import base64
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app.i18n import Locale
from app.models import ActionAudit, ActionJob, HostReport, RebootRequest, RunnerHeartbeat
from app.security.reboot import GRACE, RebootRules, window_text
from tests.fakes import EN
from tests.test_web_actions import LOGIN, ORIGIN, add, fetch, make, query, token_of

SHIPPED_CATALOG = Path(__file__).resolve().parent.parent / "runner" / "catalog.json"
LOCALE = Locale("en", ZoneInfo("UTC"))  # the app of these tests has no TIMEZONE set
HOST = "app-1"
SLACK_TOKEN = "slack-button-value"  # noqa: S105 (made up)
RUNNERS = {HOST: "r" * 40}
SIGNING_KEY = base64.b64encode(bytes(range(32))).decode()  # made up


@pytest.fixture
def client(database_url, sessions):
    with TestClient(make(database_url, runner_tokens=RUNNERS, runner_signing_key=SIGNING_KEY)) as client:
        client.app.state.button_actions.reboots._clock = lambda: datetime.now(UTC)  # the pages use the real time

        async def idle(now):  # the tick would post or expire the rows these tests set up
            pass

        client.app.state.button_actions.reboots.periodic = idle
        yield client


def ask(client, *, host: str = HOST, **values) -> RebootRequest:
    """A question as the service leaves it after posting, with its message in the fake chat."""
    now = datetime.now(UTC)
    window = now + timedelta(days=3)
    chat = client.app.state.chat
    chat.messages.append(("question", [{}, {}]))
    fields = {
        "host": host,
        "reason": "linux-image-6.8.0-1-generic, linux-base",
        "requested_at": now,
        "status": "asked",
        "token": SLACK_TOKEN,
        "slack_channel": "C_OPS",
        "slack_ts": f"m-{len(chat.messages)}",
        "expires_at": window,
        "scheduled_for": window,
    }
    return add(client, RebootRequest(**{**fields, **values}))


def reboot_pending(client, host: str = HOST, *, required: bool = True, later: timedelta = timedelta(0)) -> None:
    now = datetime.now(UTC) + later
    data = {"reboot_required": required, "reboot_packages": ["linux-base"] if required else []}
    add(client, HostReport(host=host, kind="patches", collected_at=now, received_at=now, data=data))


def url(row: RebootRequest) -> str:
    return f"/servers/{row.host}/reboot/{row.id}"


def confirm(client, row: RebootRequest, suffix: str = ""):
    return client.get(url(row) + suffix, headers=LOGIN)


def press(client, row: RebootRequest, token: str, suffix: str = "", headers=None):
    headers = {**LOGIN, **ORIGIN} if headers is None else headers
    return client.post(url(row) + suffix, data={"token": token}, headers=headers, follow_redirects=False)


def status_of(client, row: RebootRequest) -> str:
    return fetch(client, RebootRequest, row.id).status


def test_the_server_page_offers_the_button_to_who_may_approve(client) -> None:
    reboot_pending(client)
    row = ask(client)

    page = client.get(f"/servers/{HOST}", headers=LOGIN).text

    assert EN.t("web.reboot.open", when=window_text(LOCALE, row.scheduled_for)) in page
    assert f'href="/servers/{HOST}/reboot/{row.id}"' in page
    assert SLACK_TOKEN not in page


@pytest.mark.parametrize(
    ("headers", "reason"),
    [
        ({}, "web.actions.no_identity"),
        ({"Tailscale-User-Login": "mallory@example.com"}, "web.actions.unknown_user"),
        ({"Tailscale-User-Login": "eve@example.com"}, "web.actions.not_allowed"),
    ],
)
def test_who_may_not_approve_reads_why_and_cannot_call_the_page(client, headers, reason) -> None:
    reboot_pending(client)
    row = ask(client)

    page = client.get(f"/servers/{HOST}", headers=headers).text

    assert EN.t(reason) in page and "/reboot/" not in page
    assert client.get(url(row), headers=headers).status_code == 403
    assert press(client, row, "1.00", headers={**headers, **ORIGIN}).status_code == 403
    assert status_of(client, row) == "asked"


def test_with_web_actions_off_there_is_no_button(database_url, sessions) -> None:
    with TestClient(
        make(database_url, runner_tokens=RUNNERS, runner_signing_key=SIGNING_KEY, web_actions=False)
    ) as client:
        reboot_pending(client)
        row = ask(client)

        page = client.get(f"/servers/{HOST}", headers=LOGIN).text

        assert EN.t("web.actions.off") in page and "/reboot/" not in page
        assert confirm(client, row).status_code == 403


def test_the_confirmation_names_server_window_and_packages_and_changes_nothing(client) -> None:
    row = ask(client)

    response = confirm(client, row)

    page = response.text
    assert EN.t("web.reboot.heading", host=HOST, when=window_text(LOCALE, row.scheduled_for)) in page
    assert "linux-image-6.8.0-1-generic, linux-base" in page and EN.t("web.reboot.consequence") in page
    assert EN.t("web.actions.signed_in", login="alice@example.com") in page
    assert SLACK_TOKEN not in page and response.headers["Cache-Control"] == "no-store"
    assert status_of(client, row) == "asked"


@pytest.mark.parametrize(("query", "target"), [("", f"/servers/{HOST}"), ("?from=overview", "/ops")])
def test_confirming_approves_updates_slack_and_returns(client, query, target) -> None:
    row = ask(client)

    response = press(client, row, token_of(confirm(client, row, query).text), query)

    assert (response.status_code, response.headers["location"]) == (303, f"{target}?approved={row.id}")
    stored = fetch(client, RebootRequest, row.id)
    assert (stored.status, stored.approved_by) == ("approved", "U_ALICE")
    assert "U_ALICE" in client.app.state.chat.messages[-1][0]
    notice = EN.t("web.reboot.notice", host=HOST, when=window_text(LOCALE, row.scheduled_for))
    assert notice in client.get(response.headers["location"], headers=LOGIN).text


def test_the_return_address_cannot_be_chosen_from_outside(client) -> None:
    row = ask(client)
    query = "?from=https://evil.example.com"

    response = press(client, row, token_of(confirm(client, row, query).text), query)

    assert response.headers["location"] == f"/servers/{HOST}?approved={row.id}"


def test_the_notice_comes_from_the_stored_request_only(client) -> None:
    row = ask(client)

    page = client.get(f"/ops?approved={row.id}", headers=LOGIN).text

    assert EN.t("web.reboot.notice", host=HOST, when=window_text(LOCALE, row.scheduled_for)) not in page


def test_a_press_from_another_origin_or_with_a_foreign_or_old_token_changes_nothing(client, monkeypatch) -> None:
    row, other = ask(client), ask(client, host="app-2", token="another-button")  # noqa: S106 (made up)
    token = token_of(confirm(client, row).text)

    foreign = {**LOGIN, "Origin": "https://evil.example.com"}
    assert press(client, row, token, headers=foreign).status_code == 403
    assert press(client, other, token).status_code == 403
    later = time.time() + 16 * 60
    monkeypatch.setattr(time, "time", lambda: later)
    assert press(client, row, token).status_code == 403
    assert (status_of(client, row), status_of(client, other)) == ("asked", "asked")


def test_a_request_of_another_server_is_not_found(client) -> None:
    row = ask(client)

    assert client.get(f"/servers/app-2/reboot/{row.id}", headers=LOGIN).status_code == 404
    assert client.get(f"/servers/{HOST}/reboot/999999", headers=LOGIN).status_code == 404


def test_when_somebody_else_approved_in_the_meantime_the_page_names_them(client) -> None:
    row = ask(client)
    token = token_of(confirm(client, row).text)
    bob = {"Tailscale-User-Login": "bob@example.com", **ORIGIN}
    bobs = client.get(url(row), headers=bob).text
    assert press(client, row, token_of(bobs), headers=bob).status_code == 303

    response = press(client, row, token)

    assert response.status_code == 400
    assert EN.t("errors.reboot_approved") in response.text and "Bob" in response.text
    assert fetch(client, RebootRequest, row.id).approved_by == "U_BOB"


def test_a_question_that_expired_meanwhile_is_refused(client) -> None:
    row = ask(client)
    token = token_of(confirm(client, row).text)
    client.app.state.button_actions.reboots._clock = lambda: row.expires_at

    response = press(client, row, token)

    assert response.status_code == 400 and EN.t("errors.reboot_expired") in response.text
    assert status_of(client, row) == "asked"


def test_a_server_without_a_runner_gets_no_button(client) -> None:
    reboot_pending(client, "app-2")
    row = ask(client, host="app-2")

    page = client.get("/servers/app-2", headers=LOGIN).text

    assert LOCALE.t("web.reboot.no_runner") in page and "/reboot/" not in page
    assert 'name="token"' not in confirm(client, row).text
    overview = client.get("/ops", headers=LOGIN).text
    assert EN.t("web.reboot.attention_blocked", host="app-2") in overview
    assert EN.t("web.reboot.attention", host="app-2") not in overview


def test_a_press_is_refused_when_the_runner_went_away_after_the_page_was_shown(client) -> None:
    row = ask(client)
    token = token_of(confirm(client, row).text)
    client.app.state.reboot_rules = RebootRules()  # the pages see no runner any more

    response = press(client, row, token)

    assert response.status_code == 400 and EN.t("web.reboot.no_runner") in response.text
    assert status_of(client, row) == "asked"


def test_without_the_signing_key_nothing_can_be_approved(database_url, sessions) -> None:
    with TestClient(make(database_url, runner_tokens=RUNNERS)) as client:
        reboot_pending(client)
        row = ask(client)

        page = client.get(f"/servers/{HOST}", headers=LOGIN).text

        assert EN.t("web.reboot.no_runner") in page and "/reboot/" not in page
        assert 'name="token"' not in confirm(client, row).text


def test_a_question_that_only_went_to_the_log_offers_nothing(client) -> None:
    reboot_pending(client)
    row = ask(client, slack_channel="log", slack_ts="0")

    assert "/reboot/" not in client.get(f"/servers/{HOST}", headers=LOGIN).text
    assert EN.t("web.reboot.attention", host=HOST) not in client.get("/ops", headers=LOGIN).text
    assert confirm(client, row).status_code == 404


def test_a_question_that_became_obsolete_meanwhile_is_refused_with_the_reason(client) -> None:
    row = ask(client)
    token = token_of(confirm(client, row).text)

    async def retire(session):
        (await session.get(RebootRequest, row.id)).status = "obsolete"

    query(client, retire)

    response = press(client, row, token)

    assert response.status_code == 400 and EN.t("web.reboot.obsolete") in response.text
    assert status_of(client, row) == "obsolete"


def test_an_open_question_stays_visible_when_the_collector_failed(client) -> None:
    now = datetime.now(UTC)
    add(client, HostReport(host=HOST, kind="patches", collected_at=now, received_at=now, data={"error": "no log"}))
    row = ask(client)

    assert f"/reboot/{row.id}" in client.get(f"/servers/{HOST}", headers=LOGIN).text


def test_a_silent_runner_is_named_before_the_approval(client) -> None:
    row = ask(client)

    assert EN.t("web.reboot.runner_silent") in confirm(client, row).text
    add(client, RunnerHeartbeat(host=HOST, last_seen_at=datetime.now(UTC), version="1", catalog="c"))
    assert EN.t("web.reboot.runner_silent") not in confirm(client, row).text


def test_the_notice_belongs_to_its_server_and_fades(client) -> None:
    now = datetime.now(UTC)
    fresh = ask(client, status="approved", approved_by="U_BOB", approved_at=now)
    old = ask(client, host="app-2", status="approved", approved_by="U_BOB", approved_at=now - timedelta(minutes=6))
    window = window_text(LOCALE, fresh.scheduled_for)

    assert EN.t("web.reboot.notice", host=HOST, when=window) in client.get(f"/ops?approved={fresh.id}").text
    assert (
        EN.t("web.reboot.notice", host=HOST, when=window) not in client.get(f"/servers/app-2?approved={fresh.id}").text
    )
    assert (
        EN.t("web.reboot.notice", host="app-2", when=window_text(LOCALE, old.scheduled_for))
        not in client.get(f"/ops?approved={old.id}").text
    )


def test_after_the_reboot_the_older_report_asks_for_nothing(client) -> None:
    reboot_pending(client)  # written before the reboot below
    done = datetime.now(UTC) + timedelta(seconds=1)
    ask(client, status="done", approved_by="U_BOB", approved_at=done, done_at=done)

    page = client.get(f"/servers/{HOST}", headers=LOGIN).text

    assert LOCALE.t("web.reboot.done", at=LOCALE.date_time(done)) in page
    assert EN.t("web.server.reboot_needed") not in page and EN.t("web.server.reboot_none") in page
    assert "linux-image-6.8.0-1-generic" not in page


PAST = timedelta(days=1)


@pytest.mark.parametrize(
    ("values", "text"),
    [
        ({"slack_ts": None, "expires_at": None, "scheduled_for": None}, "web.reboot.waiting"),
        ({"status": "expired"}, "web.reboot.expired"),
        ({"status": "approved", "approved_by": "U_BOB", "approved_at": datetime.now(UTC)}, "web.reboot.approved"),
        ({"status": "expired", "approved_by": "U_BOB", "approved_at": datetime.now(UTC)}, "web.reboot.slot_passed"),
        (
            {
                "status": "approved",
                "approved_by": "U_BOB",
                "approved_at": datetime.now(UTC) - 2 * PAST,
                "scheduled_for": datetime.now(UTC) - GRACE - timedelta(minutes=1),
            },
            "web.reboot.slot_passed",
        ),
    ],
)
def test_the_other_states_are_said_without_a_button(client, values, text) -> None:
    reboot_pending(client)
    row = ask(client, **values)

    page = client.get(f"/servers/{HOST}", headers=LOGIN).text

    window = window_text(LOCALE, row.scheduled_for) if row.scheduled_for else ""
    at = LOCALE.date_time(row.approved_at) if row.approved_at else ""
    assert EN.t(text, when=window, who="Bob", at=at, start="08:00", end="21:00") in page
    assert "/reboot/" not in page
    assert EN.t("web.reboot.attention", host=HOST) not in client.get("/ops", headers=LOGIN).text


def test_a_server_that_reboots_itself_cannot_be_approved_even_with_an_open_question(database_url, sessions) -> None:
    app = make(database_url, runner_tokens=RUNNERS, runner_signing_key=SIGNING_KEY, self_rebooting_hosts=[HOST])
    with TestClient(app) as client:

        async def idle(now):  # before the periodic step has retired the question
            pass

        client.app.state.button_actions.reboots.periodic = idle
        reboot_pending(client)
        row = ask(client)

        page = client.get(f"/servers/{HOST}", headers=LOGIN).text

        assert LOCALE.t("web.reboot.self", own="05:00") in page and "/reboot/" not in page
        assert EN.t("web.reboot.attention", host=HOST) not in client.get("/ops", headers=LOGIN).text
        assert 'name="token"' not in confirm(client, row).text
        refused = client.portal.call(
            client.app.state.button_actions.handle_reboot, "U_ALICE", f"{row.id}:{SLACK_TOKEN}"
        )
        assert refused and status_of(client, row) == "asked"


def test_the_overview_lists_an_open_question_and_counts_it_until_it_is_approved(client) -> None:
    quiet = client.get("/ops", headers=LOGIN).text
    row = ask(client)

    page = client.get("/ops", headers=LOGIN).text

    assert EN.t("web.reboot.attention", host=HOST) not in quiet
    assert EN.t("web.reboot.attention", host=HOST) in page
    assert f'href="/servers/{HOST}/reboot/{row.id}?from=overview"' in page
    reader = client.get("/ops").text
    assert EN.t("web.reboot.attention", host=HOST) in reader and f'href="/servers/{HOST}"' in reader
    assert "/reboot/" not in reader
    press(client, row, token_of(confirm(client, row).text))
    assert EN.t("web.reboot.attention", host=HOST) not in client.get("/ops", headers=LOGIN).text


def reboot_job(client, row: RebootRequest, status: str, **values) -> ActionJob:
    now = datetime.now(UTC)
    fields = {
        "action_id": f"job-{row.id}",
        "runbook": "reboot_scheduled",
        "params": {"reboot_request": row.id},
        "host": row.host,
        "status": status,
        "requested_by": "system",
        "created_at": now,
        "expires_at": now - timedelta(minutes=1),
        "reboot_request_id": row.id,
        "summary": "output of the runner",
    }
    return add(client, ActionJob(**{**fields, **values}))


def approved(client) -> RebootRequest:
    return ask(client, status="approved", approved_by="U_BOB", approved_at=datetime.now(UTC))


def reboot_line(page: str) -> str:
    return page.split(f"<dt>{EN.t('web.server.reboot')}</dt>")[1].split("</dd>")[0]


@pytest.mark.parametrize("status", ["failed", "rejected", "expired"])
def test_the_server_page_says_that_the_reboot_job_did_not_work(client, status) -> None:
    reboot_pending(client)
    row = approved(client)
    finished = None if status == "expired" else datetime.now(UTC)
    job = reboot_job(client, row, status, finished_at=finished)

    page = client.get(f"/servers/{HOST}", headers=LOGIN).text

    at = LOCALE.date_time(job.finished_at or job.expires_at)
    assert LOCALE.t(f"web.reboot.job_{status}", at=at) in page
    assert f'href="/ops/actions/{job.id}"' in page
    assert EN.t("web.server.reboot_approved") not in page
    assert "output of the runner" not in reboot_line(page)  # the runbook list below shows it, as for every job
    assert 'name="token"' not in confirm(client, row).text


@pytest.mark.parametrize("status", ["approved", "delivered", "running"])
def test_a_reboot_job_on_its_way_leaves_the_approval_as_shown(client, status) -> None:
    reboot_pending(client)
    reboot_job(client, approved(client), status)

    page = client.get(f"/servers/{HOST}", headers=LOGIN).text

    assert EN.t("web.server.reboot_approved") in page
    assert EN.t("web.reboot.job_link") not in page


def test_a_newer_report_that_asks_for_nothing_ends_the_warning_of_a_failed_job(client) -> None:
    row = ask(client, status="expired", approved_by="U_BOB", approved_at=datetime.now(UTC))
    reboot_job(client, row, "failed", finished_at=datetime.now(UTC))
    reboot_pending(client, required=False, later=timedelta(seconds=1))  # rebooted by hand

    page = client.get(f"/servers/{HOST}", headers=LOGIN).text

    assert EN.t("web.server.reboot_none") in reboot_line(page)
    assert EN.t("web.reboot.job_link") not in page


def test_a_failed_job_is_shown_on_a_server_that_now_reboots_itself(database_url, sessions) -> None:
    app = make(database_url, runner_tokens=RUNNERS, runner_signing_key=SIGNING_KEY, self_rebooting_hosts=[HOST])
    with TestClient(app) as client:
        reboot_pending(client)
        reboot_job(client, approved(client), "failed", finished_at=datetime.now(UTC))

        page = client.get(f"/servers/{HOST}", headers=LOGIN).text

        assert EN.t("web.reboot.job_link") in reboot_line(page)


def test_a_job_retired_early_is_not_dated_in_the_future(client) -> None:
    reboot_pending(client)
    now = datetime.now(UTC)
    job = reboot_job(client, approved(client), "expired", expires_at=now + timedelta(days=2))
    add(client, ActionAudit(job_id=job.id, at=now, event="expired", actor="system"))

    page = client.get(f"/servers/{HOST}", headers=LOGIN).text

    assert LOCALE.t("web.reboot.job_expired", at=LOCALE.date_time(now)) in page


def test_a_lapsed_question_of_a_server_without_a_runner_is_not_listed(client) -> None:
    ask(client, host="app-2", expires_at=datetime.now(UTC) - timedelta(seconds=1))

    assert EN.t("web.reboot.attention_blocked", host="app-2") not in client.get("/ops", headers=LOGIN).text


@pytest.mark.parametrize("runbook", ["left out of its hosts", "missing"])
def test_the_installed_catalog_decides_which_servers_get_a_button(database_url, sessions, tmp_path, runbook) -> None:
    catalog = json.loads(SHIPPED_CATALOG.read_text())
    if runbook == "missing":
        del catalog["runbooks"]["reboot_scheduled"]
    else:
        catalog["runbooks"]["reboot_scheduled"]["hosts"] = ["app-2"]
    custom = tmp_path / "catalog.json"
    custom.write_text(json.dumps(catalog))
    app = make(database_url, runner_tokens=RUNNERS, runner_signing_key=SIGNING_KEY, catalog_file=custom)
    with TestClient(app) as client:
        reboot_pending(client)
        ask(client)

        page = client.get(f"/servers/{HOST}", headers=LOGIN).text

        assert EN.t("web.reboot.no_runner") in page and "/reboot/" not in page
