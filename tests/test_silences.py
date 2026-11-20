# ruff: noqa: S105, S106  (the tokens here are made up)
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.actions.deploys import HOLD, DeployWindows
from app.actions.service import MAINTENANCE_GRACE, ActionService
from app.agent.changes import HttpChanges
from app.agent.errors import SourceError
from app.config import Settings
from app.db import migrate
from app.incidents.service import IncidentService
from app.incidents.silences import (
    MAX_MATCHERS,
    SilenceError,
    SilenceService,
    active_until,
    matches,
    parse_duration,
    parse_matchers,
)
from app.main import create_app
from app.models import ActionJob, IncidentEvent, Silence
from app.notify.commands import Commands
from app.oncall import OnCall
from runner.catalog import load_catalog
from tests.conftest import run_script
from tests.fakes import ALICE, BOB, EN, START, Clock, FakeChat, FakePager
from tests.test_service import firing, incidents, resolved, tick

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
KEY = Ed25519PrivateKey.generate()
MIGRATIONS = Path(__file__).resolve().parent.parent / "app" / "migrations"


# --- pure: matchers, durations, matching ---------------------------------------------------------------------------


def test_matchers_are_key_value_pairs():
    assert parse_matchers(["host=app-1", "service.name=core"]) == {"host": "app-1", "service.name": "core"}


@pytest.mark.parametrize(
    "words",
    [
        [],
        ["host"],
        ["host="],
        ["=app-1"],
        ["1bad=x"],
        ["host=" + "x" * 121],
        [f"k{n}=v" for n in range(MAX_MATCHERS + 1)],
    ],
)
def test_bad_matchers_are_refused_with_a_message(words):
    with pytest.raises(SilenceError):
        parse_matchers(words)


@pytest.mark.parametrize(("text_", "minutes"), [("30m", 30), ("2h", 120), ("1d", 1440), (" 5 M ", 5), ("14d", 20160)])
def test_durations(text_, minutes):
    assert parse_duration(text_) == timedelta(minutes=minutes)


@pytest.mark.parametrize("text_", ["", "0m", "15d", "2", "h", "1w", "-5m", "1.5h", "99999d"])
def test_bad_durations_are_refused(text_):
    with pytest.raises(SilenceError):
        parse_duration(text_)


def test_every_matcher_must_hold_and_an_empty_set_matches_nothing():
    labels = {"host": "app-1", "alertname": "LowMemory", "service.name": "core"}
    assert matches({"host": "app-1"}, labels)
    assert matches({"host": "app-1", "alertname": "LowMemory"}, labels)
    assert not matches({"host": "app-1", "alertname": "Other"}, labels)
    assert not matches({"host": "app-2"}, labels)
    assert not matches({"missing": "x"}, labels)
    assert not matches({}, labels)  # a window without matchers would silence everything: never


def window(ends=NOW + timedelta(hours=1), starts=NOW - timedelta(minutes=1), **matchers) -> Silence:
    return Silence(
        matchers=matchers, starts_at=starts, ends_at=ends, author="u", comment="", source="user", created_at=starts
    )


def test_a_window_holds_between_its_start_and_its_end_only():
    labels = {"host": "app-1"}
    assert active_until([window(host="app-1")], labels, NOW) is not None
    assert active_until([window(host="app-1", starts=NOW + timedelta(seconds=1))], labels, NOW) is None  # not yet
    assert active_until([window(host="app-1", ends=NOW)], labels, NOW) is None  # the end itself is outside
    assert active_until([window(host="app-1", ends=NOW + timedelta(seconds=1))], labels, NOW) is not None


def test_of_several_matching_windows_the_longest_wins():
    short, long = (
        window(ends=NOW + timedelta(minutes=5), host="app-1"),
        window(ends=NOW + timedelta(hours=2), host="app-1"),
    )
    assert active_until([short, long], {"host": "app-1"}, NOW) is long


# --- the effect on alerts ------------------------------------------------------------------------------------------


@pytest.fixture
def windows(sessions, clock) -> SilenceService:
    return SilenceService(sessions, clock)


@pytest.fixture
def held(sessions, chat, pager, clock, windows) -> IncidentService:
    """The service of the other tests, with maintenance windows switched on."""
    from datetime import date

    return IncidentService(
        sessions, chat, pager, OnCall([ALICE, BOB], date(2026, 10, 19), EN), clock, "http://ops.test",
        locale=EN, page_repeat=timedelta(minutes=5), windows=windows,
    )  # fmt: skip


async def kinds(sessions) -> list[str]:
    async with sessions() as session:
        return list(await session.scalars(select(IncidentEvent.kind).order_by(IncidentEvent.id)))


async def test_an_alert_inside_a_window_opens_its_incident_but_posts_and_pages_nobody(
    held, windows, sessions, chat, pager
):
    await windows.create({"host": "app-1"}, timedelta(hours=1), "U_ALICE", "kernel update")

    await held.handle_alerts([firing("AppHostSilent", "P1", host="app-1")])

    [incident] = await incidents(sessions)
    assert incident.status == "open" and incident.silenced_until is not None
    assert chat.posted == [] and pager.pages == []
    assert "silenced" in await kinds(sessions)


async def test_an_alert_outside_every_window_is_not_held_back(held, windows, chat, pager):
    await windows.create({"host": "app-1"}, timedelta(hours=1), "U_ALICE")

    await held.handle_alerts([firing("AppHostSilent", "P1", host="app-2")])

    assert len(chat.posted) == 1 and pager.pages == [("Alice", False)]


async def test_every_matcher_counts_and_alertname_and_service_can_be_matched(held, windows, chat):
    await windows.create({"host": "app-1", "alertname": "DiskAlmostFull"}, timedelta(hours=1), "U")
    await windows.create({"service.name": "core"}, timedelta(hours=1), "U")

    await held.handle_alerts([firing("LowMemory", "P2", host="app-1")])  # right host, other alert
    await held.handle_alerts([firing("DiskAlmostFull", "P2", host="app-2")])  # right alert, other host
    assert len(chat.posted) == 2
    await held.handle_alerts([firing("DiskAlmostFull", "P2", host="app-1")])  # both: held
    await held.handle_alerts([firing("HighErrorRate", "P2", **{"service.name": "core"})])  # by service
    assert len(chat.posted) == 2


async def test_after_the_window_an_alert_that_still_fires_is_announced_and_a_p1_pages(
    held, windows, sessions, chat, pager, clock
):
    await windows.create({"host": "app-1"}, timedelta(minutes=30), "U_ALICE")
    await tick(held, firing("AppHostSilent", "P1", host="app-1"))
    clock.advance(timedelta(minutes=15))
    await tick(held, firing("AppHostSilent", "P1", host="app-1"))
    assert chat.posted == [] and pager.pages == []

    clock.advance(timedelta(minutes=16))  # the window is over
    await tick(held, firing("AppHostSilent", "P1", host="app-1"))

    # Alice is paged now. The chain counts from this first page: Bob is not paged in the same breath although the
    # incident is 31 minutes old, but ten minutes later.
    assert len(chat.posted) == 1 and pager.pages == [("Alice", False)]
    clock.advance(timedelta(minutes=11))
    await tick(held, firing("AppHostSilent", "P1", host="app-1"))
    assert pager.pages == [("Alice", False), ("Alice", False), ("Bob", True)]  # the repeat page, then the second line


async def test_an_alert_that_ends_inside_the_window_is_never_announced(held, windows, sessions, chat, pager, clock):
    await windows.create({"host": "app-1"}, timedelta(minutes=30), "U_ALICE")
    await held.handle_alerts([firing("LowMemory", "P1", host="app-1")])
    clock.advance(timedelta(minutes=10))
    await held.handle_alerts([resolved(clock, "LowMemory", "P1", host="app-1")])
    clock.advance(timedelta(minutes=30))
    await tick(held)

    assert chat.posted == [] and chat.replies == [] and pager.pages == []
    assert (await incidents(sessions))[0].status == "resolved"


async def test_a_window_made_after_the_incident_opened_holds_back_the_page_repeat_and_reminders(
    held, windows, chat, pager, clock
):
    await held.handle_alerts([firing("AppHostSilent", "P1", host="app-1")])
    assert pager.pages == [("Alice", False)]
    await windows.create({"host": "app-1"}, timedelta(hours=1), "U_ALICE")

    clock.advance(timedelta(minutes=6))
    await tick(held, firing("AppHostSilent", "P1", host="app-1"))  # the renewal sees the new window

    assert pager.pages == [("Alice", False)]  # the repeat page is held back


async def test_the_windows_can_be_listed_and_ended_and_expire_by_themselves(windows, clock):
    first = await windows.create({"host": "app-1"}, timedelta(hours=1), "U_ALICE", "a")
    await windows.create({"host": "app-2"}, timedelta(minutes=10), "U_BOB", "b")

    active, ended = await windows.listing()
    assert len(active) == 2 and ended == []

    assert await windows.end(first.id) and not await windows.end(first.id) and not await windows.end(999)
    clock.advance(timedelta(minutes=11))
    active, ended = await windows.listing()
    assert active == [] and {s.comment for s in ended} == {"a", "b"}


# --- Slack ---------------------------------------------------------------------------------------------------------


@pytest.fixture
def commands(windows) -> Commands:
    return Commands(["U_ALICE"], EN, windows)


async def test_a_silence_is_made_listed_and_ended_from_slack(commands, windows, clock):
    answer = await commands.run("U_ALICE", "silence host=app-1 service.name=core 2h kernel update")
    assert "Window #1 holds back `host=app-1` `service.name=core` until" in answer
    [row] = (await windows.listing())[0]
    assert (row.author, row.comment, row.ends_at - row.starts_at) == ("<@U_ALICE>", "kernel update", timedelta(hours=2))

    assert "#1 `host=app-1` `service.name=core` until" in await commands.run("U_BOB", "silence list")  # reading is free
    assert await commands.run("U_ALICE", "silence end 1") == "Window #1 is over."
    assert await commands.run("U_ALICE", "silence end 1") == "No active window #1."
    assert await commands.run("U_ALICE", "silence") == "No window is active."


async def test_only_allowed_users_make_or_end_a_window(commands, windows):
    assert await commands.run("U_STRANGER", "silence host=app-1 1h") == "You are not allowed to do that."
    assert (await windows.listing())[0] == []
    await commands.run("U_ALICE", "silence host=app-1 1h")
    assert await commands.run("U_STRANGER", "silence end 1") == "You are not allowed to do that."


@pytest.mark.parametrize(
    ("text_", "expected"),
    [
        ("silence host=app-1", "Use `/pikett silence"),
        ("silence 2h", "No window made:"),
        ("silence host=app-1 forever", "No window made:"),
        ("silence host= 1h", "No window made:"),
        ("silence end", "Use `/pikett silence"),
        ("silence end x", "Use `/pikett silence"),
    ],
)
async def test_a_bad_silence_command_makes_no_window_and_says_how_to_use_it(commands, windows, text_, expected):
    answer = await commands.run("U_ALICE", text_)
    assert answer.startswith(expected)
    assert (await windows.listing())[0] == []


async def test_help_and_unknown_commands(commands):
    assert "/pikett silence" in await commands.run("U_ALICE", "")
    assert "/pikett silence" in await commands.run("U_ALICE", "help")
    assert await commands.run("U_ALICE", "frobnicate now") == "Unknown command `frobnicate`. Try `/pikett help`."


async def test_without_the_windows_the_command_says_the_service_is_starting():
    assert await Commands(["U_ALICE"], EN).run("U_ALICE", "silence list") == "The service is still starting."


# --- the web page --------------------------------------------------------------------------------------------------

WEB_TOKEN = "web-token-for-tests-0123456789"


@pytest.fixture
def chat_web():
    return FakeChat()


@pytest.fixture
def client(database_url, sessions, chat_web):
    settings = Settings(
        database_url=database_url, base_url="http://ops.test", oncall_people=[ALICE, BOB], web_write_token=WEB_TOKEN
    )
    with TestClient(create_app(settings, chat=chat_web, pager=FakePager(), clock=Clock(START))) as client:
        yield client


@pytest.fixture
def read_only_client(database_url, sessions):
    settings = Settings(database_url=database_url, base_url="http://ops.test", oncall_people=[ALICE, BOB])
    with TestClient(create_app(settings, chat=FakeChat(), pager=FakePager(), clock=Clock(START))) as client:
        yield client


def post(client, path, data=None, origin="http://testserver", token=WEB_TOKEN):
    headers = {"Origin": origin} if origin else {}
    body = {**(data or {}), **({"token": token} if token is not None else {})}
    return client.post(path, data=body, headers=headers, follow_redirects=False)


def test_a_window_is_made_listed_and_ended_on_the_web_page(client, chat_web):
    form = {"matchers": "host=app-1, service.name=core", "duration": "2h", "comment": "deploy"}
    created = post(client, "/silences", form)
    assert created.status_code == 303

    page = client.get("/silences").text
    assert "<code>host=app-1</code>" in page and "<code>service.name=core</code>" in page and "deploy" in page
    assert post(client, "/silences/1/end").status_code == 303
    assert "No window is active." in client.get("/silences").text
    # Every window made or ended on a page without a login is announced in the ops channel.
    notes = [t for t in chat_web.ops if t.startswith(("A maintenance window", "Maintenance window #"))]
    assert len(notes) == 2
    assert "made on the web page: #1 holds back `host=app-1` `service.name=core`" in notes[0]
    assert notes[1] == "Maintenance window #1 was ended on the web page."


def test_without_a_token_the_page_does_not_write_at_all(read_only_client):
    page = read_only_client.get("/silences").text

    assert "set WEB_WRITE_TOKEN" in page and "<form" not in page  # no form to fill in
    data = {"matchers": "host=app-1", "duration": "1h"}
    assert post(read_only_client, "/silences", data, token="anything-at-all-0123456789").status_code == 403
    assert post(read_only_client, "/silences", data, token=None).status_code == 403
    assert post(read_only_client, "/silences/1/end", token="anything-at-all-0123456789").status_code == 403
    assert "No window is active." in read_only_client.get("/silences").text


@pytest.mark.parametrize("token", [None, "", "wrong-token-for-tests-0123456789", WEB_TOKEN[:-1], WEB_TOKEN + "x"])
def test_a_wrong_or_missing_token_makes_nothing_and_ends_nothing(client, chat_web, token):
    data = {"matchers": "host=app-1", "duration": "1h"}
    assert post(client, "/silences", data, token=token).status_code == 403
    assert post(client, "/silences", data).status_code == 303  # a window to try to end
    assert post(client, "/silences/1/end", token=token).status_code == 403

    page = client.get("/silences").text
    assert "<code>host=app-1</code>" in page  # still active
    notes = [t for t in chat_web.ops if t.startswith(("A maintenance window", "Maintenance window #"))]
    assert len(notes) == 1  # only the one that was made with the right token is announced


def test_a_request_that_does_not_come_from_this_site_is_refused_even_with_the_token(client):
    data = {"matchers": "host=app-1", "duration": "1h"}

    assert post(client, "/silences", data, origin="").status_code == 403  # no Origin header
    assert post(client, "/silences", data, origin="https://evil.example").status_code == 403
    assert post(client, "/silences/1/end", origin="https://evil.example").status_code == 403
    assert "No window is active." in client.get("/silences").text  # nothing was made


@pytest.mark.parametrize("matchers", ["severity=P1", "input=sentry", "origin=ops", "severity=P1 sli=latency"])
def test_a_window_must_name_what_it_is_about_so_one_cannot_silence_every_page(client, matchers):
    response = post(client, "/silences", {"matchers": matchers, "duration": "14d"})

    assert (
        response.status_code == 400 and "needs one of host, service.name, alertname, app or container" in response.text
    )
    assert "No window is active." in client.get("/silences").text


def test_a_bad_form_shows_the_reason_and_keeps_what_was_typed(client):
    response = post(client, "/silences", {"matchers": "host", "duration": "forever", "comment": "keep me"})

    assert response.status_code == 400
    assert "not a matcher" in response.text and "keep me" in response.text
    assert WEB_TOKEN not in response.text  # the token is never put back into the page
    assert "No window is active." in client.get("/silences").text


def test_ending_an_unknown_window_is_a_404_and_a_huge_body_is_refused(client):
    assert post(client, "/silences/999/end").status_code == 404
    huge = {"matchers": "host=a", "duration": "1h", "comment": "x" * 20_000}
    assert post(client, "/silences", huge).status_code == 413


def test_the_page_shows_the_name_of_the_person_who_made_a_window_in_slack_and_not_the_slack_id(client):
    async def make():
        await client.app.state.windows.create({"host": "app-1"}, timedelta(hours=1), "<@U_ALICE>", "from slack")
        await client.app.state.windows.create({"host": "app-2"}, timedelta(hours=1), "<@U_UNKNOWN>", "from slack")

    client.portal.call(make)

    page = client.get("/silences").text

    assert (
        "<td>Alice</td>" in page and "U_ALICE" not in page and "U_UNKNOWN" not in page
    )  # an unknown id is just "Slack"


# --- Pikett opens windows itself -----------------------------------------------------------------------------------


@pytest.fixture
def jobs(sessions, clock, windows) -> ActionService:
    return ActionService(sessions, clock, load_catalog(), KEY, {"app-1"}, locale=EN, windows=windows)


async def run_job(jobs, runbook, params=None, host="app-1") -> ActionJob:
    job = await jobs.propose(runbook, params or {}, host, "system", approved_by="U_ALICE")
    assert await jobs.claim(host) is not None
    await jobs.started(host, job.action_id)
    return job


async def test_patching_or_rebooting_a_server_holds_back_its_alerts_until_shortly_after_the_result(
    jobs, windows, clock
):
    job = await run_job(jobs, "apt_security")

    [active], _ = await windows.listing()
    assert active.matchers == {"host": "app-1"} and active.source == f"auto:action:{job.action_id}"
    assert active.ends_at - clock() == timedelta(minutes=35) and "apt_security runs on app-1" in active.comment

    clock.advance(timedelta(minutes=4))
    await jobs.finished("app-1", job.action_id, "succeeded", "done")
    [after], _ = await windows.listing()
    assert after.ends_at - clock() == MAINTENANCE_GRACE  # a few minutes for the alerts to clear


async def test_a_runbook_that_does_not_patch_or_reboot_opens_no_window(jobs, windows):
    await run_job(jobs, "image_prune")

    assert await windows.listing() == ([], [])


async def test_a_failing_window_never_fails_the_job(sessions, clock):
    class Broken:
        async def hold(self, *args, **kwargs):
            raise RuntimeError("database is gone")

        async def release(self, *args, **kwargs):
            raise RuntimeError("database is gone")

    jobs = ActionService(sessions, clock, load_catalog(), KEY, {"app-1"}, locale=EN, windows=Broken())
    job = await run_job(jobs, "apt_security")

    done = await jobs.finished("app-1", job.action_id, "succeeded", "done")

    assert done.status == "succeeded"


class FakeDeploys:
    def __init__(self, running=None, error=None):
        self.running, self.error = running or [], error

    async def running_deployments(self):
        if self.error:
            raise self.error
        return self.running


async def test_a_running_deploy_holds_back_the_alerts_of_that_app_and_ends_after_it_finished(windows, clock):
    source = FakeDeploys([("core", "abc123def456")])
    deploys = DeployWindows(source, windows, EN)

    await deploys.tick()
    active, _ = await windows.listing()
    assert sorted((s.source, s.matchers) for s in active) == [
        ("auto:deploy:core:app", {"app": "abc123def456"}),
        ("auto:deploy:core:service", {"service.name": "core"}),
    ]

    clock.advance(timedelta(minutes=2))
    await deploys.tick()  # still running: one window, pushed out
    assert len((await windows.listing())[0]) == 2
    assert all(s.ends_at - clock() == HOLD for s in (await windows.listing())[0])

    source.running = []  # the deploy is over; the windows end by themselves
    clock.advance(HOLD + timedelta(seconds=1))
    await deploys.tick()
    assert (await windows.listing())[0] == []


async def test_coolify_not_answering_changes_no_window_and_does_not_raise(windows):
    deploys = DeployWindows(FakeDeploys(error=SourceError("Coolify is not reachable")), windows, EN)

    await deploys.tick()

    assert await windows.listing() == ([], [])


async def test_a_deploy_window_makes_the_alerts_of_that_app_wait(held, windows, chat):
    await DeployWindows(FakeDeploys([("core", "abc123")]), windows, EN).tick()

    await held.handle_alerts([firing("HighErrorRate", "P1", **{"service.name": "core"})])
    await held.handle_alerts([firing("ContainerGone", "P1", host="app-1", app="abc123")])
    await held.handle_alerts([firing("HighErrorRate", "P1", **{"service.name": "other"})])

    assert len(chat.posted) == 1  # only the app that is not deploying


def coolify(rows) -> HttpChanges:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/deployments" and request.headers["authorization"] == "Bearer t0ken"
        return httpx.Response(200, json=rows)

    from pydantic import SecretStr

    return HttpChanges(
        httpx.AsyncClient(transport=httpx.MockTransport(handler)), "http://coolify:8000/", SecretStr("t0ken"), {}
    )


async def test_the_running_deployments_come_from_the_coolify_list():
    url = "/project/p1/environment/e1/application/zz9plural/deployment/d1"
    changes = coolify(
        [
            {"application_name": "core", "status": "in_progress", "pull_request_id": 0, "deployment_url": url},
            {
                "application_name": "core-pr",
                "status": "in_progress",
                "pull_request_id": 7,
                "deployment_url": url,
            },  # preview
            {"application_name": "menu", "status": "in_progress", "pull_request_id": 0},  # no url: no uuid
            {"status": "in_progress"},  # no name
            "nonsense",
        ]
    )

    assert await changes.running_deployments() == [("core", "zz9plural"), ("menu", None)]


async def test_an_unexpected_coolify_answer_is_a_source_error():
    with pytest.raises(SourceError):
        await coolify({"message": "nope"}).running_deployments()


# --- the migration has a way back ----------------------------------------------------------------------------------


async def test_migration_019_goes_down_and_up_again(own_database):
    engine = own_database
    await migrate(engine)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO silence (matchers, starts_at, ends_at, author, created_at) "
                "VALUES ('{\"host\":\"app-1\"}', now(), now() + interval '1 hour', 'u', now())"
            )
        )

    await run_script(engine, MIGRATIONS / "down" / "019_silence.down.sql")
    async with engine.connect() as conn:
        assert await conn.scalar(text("SELECT to_regclass('silence')")) is None
        recorded = text("SELECT count(*) FROM schema_migration WHERE version = '019_silence.sql'")
        assert await conn.scalar(recorded) == 0

    await migrate(engine)
    async with engine.connect() as conn:
        assert await conn.scalar(text("SELECT count(*) FROM silence")) == 0  # the windows are gone, the table is back


async def test_a_window_cannot_end_before_it_starts(sessions, windows):
    async with sessions() as session:
        session.add(window(ends=NOW - timedelta(hours=1), host="app-1"))
        with pytest.raises(Exception, match="check"):
            await session.flush()


# --- a window that ends early releases the incidents it held --------------------------------------------------------


async def test_ending_a_window_by_hand_lets_the_held_p1_through_at_once(held, windows, sessions, chat, pager, clock):
    window = await windows.create({"host": "app-1"}, timedelta(days=14), "U_ALICE", "kernel update")
    await tick(held, firing("AppHostSilent", "P1", host="app-1"))
    assert chat.posted == [] and pager.pages == []

    assert await windows.end(window.id)
    clock.advance(timedelta(minutes=1))
    await tick(held, firing("AppHostSilent", "P1", host="app-1"))

    assert len(chat.posted) == 1 and pager.pages == [("Alice", False)]  # not two weeks later


async def test_a_window_that_pikett_closes_early_after_a_runbook_does_not_keep_a_p1_quiet(
    held, windows, chat, pager, clock
):
    await windows.hold("auto:action:a1", {"host": "app-1"}, timedelta(minutes=35), "apt_security runs on app-1")
    await tick(held, firing("AppHostSilent", "P1", host="app-1"))
    assert pager.pages == []

    await windows.release("auto:action:a1", timedelta(minutes=3))  # the runbook was done after two minutes
    clock.advance(timedelta(minutes=4))
    await tick(held, firing("AppHostSilent", "P1", host="app-1"))

    assert pager.pages == [("Alice", False)]  # at minute 4, not at minute 35


async def test_ending_a_window_does_not_touch_a_silence_that_somebody_set_with_a_button(held, windows, sessions, clock):
    window = await windows.create({"host": "app-1"}, timedelta(hours=1), "U_ALICE")
    await tick(held, firing("DiskAlmostFull", "P2", host="app-1"))
    await held.silence(1, "U_ALICE", timedelta(hours=3))  # a longer silence of its own

    await windows.end(window.id)

    [incident] = await incidents(sessions)
    assert incident.silenced_until == clock() + timedelta(hours=3)


def test_a_window_without_a_matcher_that_names_something_cannot_be_made_in_slack_either():
    with pytest.raises(SilenceError, match="needs one of host"):
        parse_matchers(["severity=P1"])
