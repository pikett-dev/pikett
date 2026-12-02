"""The server and service pages, the setup page and the server links of the check cards."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.agent.errors import SourceError
from app.agent.ports import Deployment
from app.config import Settings
from app.main import create_app
from app.models import ActionJob, CheckState, HostReport, Incident, RebootRequest, RunnerHeartbeat
from app.security.reboot import window_text
from app.slo import selector
from app.web import deploys as deploys_module
from app.web import metric_values, server_facts, service_facts
from app.web.deploys import DeployFeed
from app.web.setup_catalog import runbooks
from tests.fakes import ALICE, BOB, DE, EN, START, Clock, FakeChat, FakePager

AT = datetime(2026, 10, 19, 1, 40, tzinfo=UTC)  # 03:40 in Vienna
APP_UUID = "abcdefghijklmnop12345678"
SECRETS = {
    "alert": "alert-token-that-is-long-enough-000000",
    "runner": "runner-token-that-is-long-enough-00000",
    "report": "report-token-that-is-long-enough-00000",
    "signing": "signing-key-placeholder-000000000000000",
    "coolify": "coolify-token-placeholder",
    "bitbucket": "bitbucket-token-placeholder",
    "write": "web-write-token-placeholder-000000000000",
}


def make(database_url, **overrides):
    values = {"database_url": database_url, "oncall_people": [ALICE, BOB], "timezone": "Europe/Vienna"}
    settings = Settings(**{**values, **overrides})
    return create_app(settings, chat=FakeChat(), pager=FakePager(), clock=Clock(START))


@pytest.fixture
def client(database_url, sessions):
    with TestClient(make(database_url)) as client:
        client.app.state.metrics = None
        client.app.state.deploys = None
        yield client


def add(client, *rows) -> None:
    async def work() -> None:
        async with client.app.state.sessions() as session, session.begin():
            session.add_all(rows)

    client.portal.call(work)


def vector(*values: tuple[dict[str, str], str]) -> dict:
    return {"resultType": "vector", "result": [{"metric": m, "value": [0, v]} for m, v in values]}


class Metrics:
    """Answers by the first key that is part of the query."""

    def __init__(self, answers: dict[str, dict] | None = None, error: Exception | None = None) -> None:
        self.answers, self.error, self.queries = answers or {}, error, []

    async def instant(self, query, at):
        self.queries.append(query)
        if self.error:
            raise self.error
        return next((data for key, data in self.answers.items() if key in query), vector())


class Changes:
    def __init__(self, found=(), error: Exception | None = None) -> None:
        self.found, self.error = list(found), error

    async def deployments(self):
        if self.error:
            raise self.error
        return self.found, []


# ---- the server page ---------------------------------------------------------------------------


def report(kind: str, data: dict, *, at: datetime = AT, host: str = "app-1") -> HostReport:
    return HostReport(host=host, kind=kind, collected_at=at, received_at=at, data=data)


PATCH_LOG = (
    "2026-10-19 03:00:01,100 INFO Starting unattended upgrades script\n"
    "2026-10-19 03:00:09,100 INFO Packages that will be upgraded: openssl curl\n"
    "2026-10-19 03:00:30,100 ERROR dpkg returned an error\n"
)
LOGIN_MESSAGE = "Accepted publickey for {user} from 192.0.2.10 port 50000 ssh2: ED25519 SHA256:abc"


def full_server(client) -> None:
    patches = {
        "log": PATCH_LOG,
        "needrestart": "NEEDRESTART-SVC: docker.service\n",
        "reboot_required": True,
        "reboot_packages": ["linux-image-generic"],
    }
    logins = [
        {"at": "2026-10-18T20:00:00+00:00", "message": LOGIN_MESSAGE.format(user="deploy")},
        {"at": "2026-10-18T22:30:00+00:00", "message": LOGIN_MESSAGE.format(user="root")},
        {"at": "not a time", "message": LOGIN_MESSAGE.format(user="broken")},
    ]
    images = [{"image": "nginx:1.27", "status": "outdated"}, {"image": "postgres:18", "status": "current"}]
    add(
        client,
        report("patches", {"log": "", "reboot_required": False}, at=AT - timedelta(days=1)),  # superseded
        report("patches", patches),
        report("lynis", {"report": "hardening_index=71\nwarning[]=AUTH-1|weak|\nwarning[]=SSH-2|old|\n"}),
        report("ssh", {"logins": logins}),
        report("lynis", {"report": "hardening_index=12\n"}, host="app-2"),
        CheckState(
            name="image_updates",
            data={"hosts": {"app-1": {"images": images, "seen_at": AT.isoformat()}}},
            updated_at=AT,
        ),
        RunnerHeartbeat(host="app-1", last_seen_at=datetime.now(UTC) - timedelta(minutes=10), version="0.9.9-test"),
        RebootRequest(
            host="app-1",
            reason="kernel",
            requested_at=AT,
            status="approved",
            token="t",  # noqa: S106
            scheduled_for=AT + timedelta(days=1),
        ),
    )


@pytest.mark.parametrize(
    ("kind", "data"),
    [
        ("patches", {"reboot_packages": 17}),
        ("ssh", {"logins": [None]}),
        ("lynis", {"report": "hardening_index=\u00b2"}),
    ],
)
def test_a_report_that_cannot_be_read_is_named_and_the_page_stays_up(client, kind, data) -> None:
    add(client, report(kind, data))

    response = client.get("/servers/app-1")

    assert response.status_code == 200
    assert EN.t("web.server.unreadable", kinds=kind) in response.text


def test_the_server_page_shows_what_the_collector_the_runner_and_the_metrics_reported(client) -> None:
    full_server(client)
    client.app.state.metrics = metrics = Metrics(
        {
            "node_filesystem": vector(({"mountpoint": "/data"}, "0.91"), ({"mountpoint": "/"}, "0.42")),
            "node_memory": vector(({}, "0.5")),
        }
    )

    page = client.get("/servers/app-1").text

    ran = EN.date_time(datetime(2026, 10, 19, 1, 0, 1, tzinfo=UTC))  # the log is written in Vienna time
    assert "03:00" in ran and EN.t("web.server.patch_run", at=ran, n=2) in page
    assert EN.t("web.server.patch_errors", n=1) in page
    assert EN.t("web.server.restart_pending", services="docker.service") in page
    assert EN.t("web.server.reboot_needed") in page and "linux-image-generic" in page
    assert EN.t("web.reboot.slot_passed", when=window_text(EN, AT + timedelta(days=1))) in page  # a window long past
    assert EN.t("web.server.images_count", total=2, outdated=1) in page
    assert "<code>nginx:1.27</code>" in page and "<code>postgres:18</code>" not in page
    assert EN.t("web.server.lynis", score=71, warnings=2) in page
    assert page.index("<strong>root</strong>") < page.index("<strong>deploy</strong>")  # newest first
    assert "192.0.2.10" in page and "broken" not in page
    assert "0.9.9-test" in page
    assert page.index("<code>/</code>") < page.index("<code>/data</code>")
    for percent in (42, 91, 50):
        assert EN.t("web.server.used", percent=percent) in page
    assert len(metrics.queries) == 2 and all('host="app-1"' in query for query in metrics.queries)


def test_a_server_without_any_data_says_that_nothing_was_reported(client) -> None:
    response = client.get("/servers/never-seen")

    assert response.status_code == 200
    assert EN.t("web.server.nothing") in response.text and EN.t("web.server.no_report") in response.text
    assert EN.t("web.server.used", percent=0) not in response.text  # no healthy zero


def test_parts_without_data_say_so_next_to_the_parts_that_have_some(client) -> None:
    add(client, RunnerHeartbeat(host="app-1", last_seen_at=datetime.now(UTC), version=""))

    page = client.get("/servers/app-1").text

    assert EN.t("web.server.nothing") not in page
    for key in ("no_report", "no_check", "no_metrics"):
        assert EN.t(f"web.server.{key}") in page


def test_a_failed_collector_run_shows_its_error_and_no_healthy_state(client) -> None:
    error = {"error": "collector broke"}
    add(client, report("patches", error), report("lynis", error), report("ssh", error))

    page = client.get("/servers/app-1").text

    assert page.count("collector broke") == 3
    assert EN.t("web.server.reboot_none") not in page and EN.t("web.server.no_logins") not in page


@pytest.mark.parametrize(
    "metrics",
    [
        Metrics(error=SourceError("down")),
        Metrics(error=OSError("refused")),
        Metrics(error=TimeoutError()),
        Metrics({"node_": {"result": [{"value": []}]}}),
        Metrics({"node_": vector(({}, "NaN"))}),
        Metrics(),
    ],
    ids=["source-error", "network", "timeout", "malformed", "nan", "empty"],
)
def test_the_server_page_renders_when_the_metrics_give_nothing(client, metrics) -> None:
    client.app.state.metrics = metrics

    response = client.get("/servers/app-1")

    assert response.status_code == 200 and EN.t("web.server.nothing") in response.text


async def test_a_slow_metric_source_is_given_up_on(monkeypatch) -> None:
    class Slow:
        async def instant(self, query, at):
            await metric_values.asyncio.sleep(1)

    monkeypatch.setattr(metric_values, "TIMEOUT_SECONDS", 0.01)

    assert await metric_values.instant_values(Slow(), "up", AT) is None


@pytest.mark.parametrize(
    "name",
    ['app-1"', 'x"} or up{host="y', "App-1", "büro", "-app", "a" * 64, "a" * 5000],
    ids=["quote", "injection", "capital", "umlaut", "dash-first", "too-long", "huge"],
)
def test_a_name_no_collector_could_have_never_reaches_a_metric_query(client, name) -> None:
    client.app.state.metrics = metrics = Metrics()

    response = client.get("/servers/" + "".join(f"%{byte:02X}" for byte in name.encode()))

    assert response.status_code == 200 and metrics.queries == []
    assert 'x"} or' not in response.text


@pytest.mark.parametrize("name", ["app-1\n", 'app-1"', ""])
async def test_resources_are_not_queried_for_a_name_that_is_not_exactly_a_host(name) -> None:
    metrics = Metrics()

    assert await server_facts.resources(metrics, name, AT) is None and metrics.queries == []


def test_a_line_break_in_a_name_is_escaped_in_the_query_literal() -> None:
    assert '"service.name"="a\\nb\\"c"' in selector('a\nb"c')


# ---- the service page --------------------------------------------------------------------------


def deploy(commit: str, hours: int, *, service="core", status="finished", pr=0, message="m") -> Deployment:
    at = AT + timedelta(hours=hours)
    return Deployment(service, None, commit, message, status, at, at, pr, False)


def test_the_service_page_shows_error_rate_p95_and_deploys(client) -> None:
    client.app.state.metrics = Metrics(
        {
            "max_over_time((histogram": vector(({}, "2.5")),
            "max_over_time(((sum": vector(({}, "0.2")),
            "histogram_quantile": vector(({}, "0.25")),
            "STATUS_CODE_ERROR": vector(({}, "0.0123")),
        }
    )
    client.app.state.deploys = DeployFeed(
        Changes(
            [
                deploy("aaaaaaa111", 1, message="First line\nsecond line"),
                deploy("bbbbbbb222", 2, status="failed"),
                deploy("ccccccc333", 3, pr=5),
                deploy("ddddddd444", 4, service="admin"),
            ]
        )
    )

    page = client.get("/services/core").text

    assert "<strong>1.23 %</strong>" in page and EN.t("web.service.worst", value="20 %") in page
    assert "<strong>250 ms</strong>" in page and EN.t("web.service.worst", value="2.5 s") in page
    assert page.index("bbbbbbb") < page.index("aaaaaaa")  # newest first
    assert "ccccccc" not in page and "ddddddd" not in page and "second line" not in page


def test_a_service_without_spans_and_deploys_says_so(client) -> None:
    client.app.state.metrics = Metrics()
    client.app.state.deploys = DeployFeed(Changes())

    page = client.get("/services/core").text

    assert EN.t("web.service.no_spans") in page and EN.t("web.service.no_deploys") in page


@pytest.mark.parametrize("source", ["raising", "missing"])
def test_the_service_page_renders_when_its_sources_raise_or_are_missing(client, source) -> None:
    if source == "raising":
        client.app.state.metrics = Metrics(error=SourceError("down"))
        client.app.state.deploys = DeployFeed(Changes(error=RuntimeError("coolify down")))

    response = client.get("/services/core")

    assert response.status_code == 200
    assert EN.t("web.server.no_metrics") in response.text and EN.t("web.service.no_source") in response.text


async def test_a_slow_deploy_source_is_given_up_on(monkeypatch) -> None:
    class Slow:
        async def deployments(self):
            await metric_values.asyncio.sleep(1)

    monkeypatch.setattr(deploys_module, "TIMEOUT_SECONDS", 0.01)

    assert (await service_facts.load(None, DeployFeed(Slow()), "core", AT)).deploys is None


@pytest.mark.parametrize(
    "name",
    ['x"} or up{a="', "back\\slash\\", "Büro-Dienst", "acme/api"],
    ids=["quote", "backslash", "umlaut", "slash"],
)
def test_a_service_name_stays_inside_the_promql_string(client, name) -> None:
    client.app.state.metrics = metrics = Metrics()

    response = client.get("/services/" + "".join(f"%{byte:02X}" for byte in name.encode()))

    assert response.status_code == 200 and metrics.queries
    literal = json.dumps(name)
    assert json.loads(literal) == name
    for query in metrics.queries:
        assert f'"service.name"={literal}' in query
        assert 'up{a="' not in query.replace(literal, "")


def test_a_very_long_service_name_is_cut(client) -> None:
    client.app.state.metrics = metrics = Metrics()

    assert client.get("/services/" + "s" * 3000).status_code == 200

    assert all("s" * 200 in query and "s" * 201 not in query for query in metrics.queries)


# ---- incidents on both pages -------------------------------------------------------------------


def closed_incident(number: int, started: datetime) -> Incident:
    return Incident(
        fingerprint=f"f{number}",
        title=f"Old-{number:02d}",
        severity="P2",
        status="resolved",
        labels={"host": "app-1"},
        annotations={},
        started_at=started,
        resolved_at=started + timedelta(minutes=5),
        last_seen_at=started,
        last_notified_at=started,
        escalation_step=0,
        reminder_count=0,
    )


def test_many_closed_incidents_show_the_newest_and_count_the_rest(client) -> None:
    now = datetime.now(UTC)
    add(client, *(closed_incident(i, now - timedelta(hours=i + 1)) for i in range(40)))
    add(
        client,
        ActionJob(
            action_id="a",
            runbook="image_prune",
            params={},
            host="app-1",
            status="succeeded",
            requested_by="x",
            created_at=now,
            expires_at=now,
        ),  # fmt: skip
    )

    page = client.get("/servers/app-1").text

    assert "Old-00" in page and "Old-14" in page and "Old-15" not in page
    assert EN.t("web.entity.more", n=25) in page
    assert EN.label("web.action_status", "succeeded") in page


def test_an_incident_late_in_the_evening_counts_for_the_next_day_in_vienna(client) -> None:
    day = datetime.now(UTC).date() - timedelta(days=3)
    started = datetime(day.year, day.month, day.day, 23, 30, tzinfo=UTC)  # already the next day in Vienna
    add(client, closed_incident(1, started))

    page = client.get("/servers/app-1").text

    next_day = day + timedelta(days=1)
    assert f"<title>{EN.day_of(next_day)}: {EN.t('web.strip.failed')}</title>" in page
    assert f"<title>{EN.day_of(day)}: {EN.t('web.strip.ok')}</title>" in page


# ---- setup and the check cards -----------------------------------------------------------------


def configured(database_url, **overrides):
    return make(
        database_url,
        alert_token=SECRETS["alert"],
        runner_tokens={"app-1": SECRETS["runner"]},
        runner_applications={"app-1": {APP_UUID: "core"}},
        host_report_tokens={"app-1": SECRETS["report"]},
        coolify_url="http://coolify.example.com",
        coolify_token=SECRETS["coolify"],
        bitbucket_write_tokens={"acme/api": SECRETS["bitbucket"]},
        web_write_token=SECRETS["write"],
        **overrides,
    )


def test_the_setup_page_shows_the_calendar_and_the_runbooks_with_names_only(database_url, sessions) -> None:
    with TestClient(configured(database_url)) as client:
        page = client.get("/setup").text

    calendar = page.split('aria-labelledby="rotation-title"')[1].split("</section>")[0]
    assert "<strong>Alice</strong>" in calendar and "<strong>Bob</strong>" in calendar
    catalog = page.split('aria-labelledby="catalog-title"')[1].split("</section>")[0]
    assert "<code>container_restart</code>" in catalog and 'href="/servers/app-1"' in catalog
    assert f"{EN.t('web.setup.applications')} core (app-1)" in catalog
    for hidden in (*SECRETS.values(), APP_UUID, ALICE.ntfy_topic, ALICE.slack_user_id):
        assert hidden not in page


def test_the_setup_page_without_runners_or_people_says_so(database_url, sessions) -> None:
    with TestClient(make(database_url, oncall_people=[], language="de")) as client:
        page = client.get("/setup").text

    assert DE.t("oncall.nobody") in page and DE.t("web.setup.runs_nowhere") in page
    assert "app-1" not in page.split('aria-labelledby="catalog-title"')[1].split("</section>")[0]


def test_a_runner_without_allowed_applications_is_said_so(database_url, sessions) -> None:
    app = make(database_url, runner_tokens={"app-1": SECRETS["runner"]})
    with TestClient(app) as client:
        assert EN.t("web.setup.no_applications") in client.get("/setup").text


def test_no_catalog_gives_no_rows() -> None:
    assert runbooks(None, Settings(), "en") == []


def test_the_check_cards_link_to_the_servers_they_expect_reports_from(database_url, sessions) -> None:
    with TestClient(make(database_url, security_hosts=["app-1", "ops-server"])) as client:
        page = client.get("/ops").text

    cards = page.split('<span class="check-hosts">')[1:]
    assert cards
    for card in cards:
        links = card.split("</span>")[0]
        assert links.count('href="/servers/app-1"') <= 1 and links.count('href="/servers/ops-server"') <= 1
    assert 'href="/servers/app-1"' in page and 'href="/servers/ops-server"' in page
