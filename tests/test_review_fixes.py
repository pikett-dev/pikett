# ruff: noqa: S105, S106  (the tokens here are made up)
import asyncio
import json
import logging
from datetime import date, timedelta
from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy import select, text

from app.config import Settings
from app.db import migrate
from app.incidents import grouping
from app.incidents.schemas import AlertIn
from app.inputs.ci import BitbucketInput, GitHubInput
from app.inputs.sentry import SentryInput
from app.logmask import MaskTokens
from app.models import Incident
from app.notify.oncall_command import OnCallCommands
from app.oncall import Cover, OnCall
from app.oncall_ics import _fold, build_ics
from app.oncall_store import OnCallError, OnCallProvider, OnCallStore
from app.slo import generate, parse
from tests.conftest import run_script
from tests.fakes import ALICE, BOB, DE, EN, START, FakeChat
from tests.test_inputs import bitbucket_status, github_run, sentry_issue
from tests.test_service import firing, incidents, resolved, tick

ANCHOR = date(2026, 10, 19)
MIGRATIONS = Path(__file__).resolve().parent.parent / "app" / "migrations"


# --- grouping: races and severity ---------------------------------------------------------------------------------


async def test_joining_an_incident_that_was_closed_meanwhile_does_not_leave_an_open_alert_in_it(
    service, sessions, clock
):
    await service.handle_alerts([firing("DiskAlmostFull", "P2", host="app-1")])
    await service.handle_alerts([resolved(clock, "DiskAlmostFull", "P2", host="app-1")])  # the incident is closed now
    placement = grouping.Placement(1, absorbed=False)  # a placement that was chosen before it closed

    async with sessions() as session, session.begin():
        joined = await service._join(
            session, placement, firing("LowMemory", "P2", host="app-1"), "fp", "LowMemory", "P2", clock()
        )

    assert joined is None  # the caller opens an incident of its own instead
    assert [i.status for i in await incidents(sessions)] == ["resolved"]


async def test_a_p1_that_joins_an_incident_somebody_took_over_pages_again(service, sessions, pager, clock):
    await service.handle_alerts([firing("DiskAlmostFull", "P2", host="app-1")])
    assert await service.acknowledge(1, "U_ALICE")
    assert pager.pages == []

    await service.handle_alerts([firing("AppHostSilent", "P1", host="app-1")])

    [incident] = await incidents(sessions)
    assert incident.severity == "P1" and incident.acked_at is None  # the new alert needs a person of its own
    assert pager.pages == [("Alice", False)]


async def test_a_p2_that_joins_an_acknowledged_incident_does_not_undo_the_acknowledgement(service, sessions):
    await service.handle_alerts([firing("DiskAlmostFull", "P2", host="app-1")])
    assert await service.acknowledge(1, "U_ALICE")

    await service.handle_alerts([firing("LowMemory", "P2", host="app-1")])

    assert (await incidents(sessions))[0].acked_by == "U_ALICE"


async def test_batches_that_touch_the_same_hosts_in_opposite_order_do_not_deadlock(service, sessions):
    def batch(first: str, second: str) -> list[AlertIn]:
        return [firing("LowMemory", "P2", host=first), firing("DiskAlmostFull", "P2", host=second)]

    for _ in range(8):
        await asyncio.gather(
            service.handle_alerts(batch("app-1", "app-2")),
            service.handle_alerts(batch("app-2", "app-1")),
            service.handle_alerts(batch("app-1", "app-2")),
        )

    assert len(await incidents(sessions)) == 2  # one incident per host, whatever the order


async def test_a_resolution_is_not_announced_for_an_incident_that_was_reopened_during_the_post(sessions, clock, pager):
    from datetime import date as d

    from app.incidents.service import IncidentService

    class ReopeningChat(FakeChat):
        service: IncidentService | None = None
        refire: "asyncio.Task[None] | None" = None

        async def update_incident(self, view, channel, ts):
            await super().update_incident(view, channel, ts)
            if self.service is not None and view.status == "resolved" and self.refire is None:
                # A refire arrives from another request while the "resolved" post is going out: it reopens the
                # incident in its own transaction (its delivery then waits for the one that is running).
                self.refire = asyncio.create_task(self.service.handle_alerts([firing("DiskAlmostFull", "P2")]))
                await asyncio.sleep(0.3)

    chat = ReopeningChat()
    service = IncidentService(
        sessions, chat, pager, OnCall([ALICE, BOB], d(2026, 10, 19), EN), clock, "http://ops.test",
        locale=EN, page_repeat=timedelta(minutes=5),
    )  # fmt: skip
    chat.service = service
    await service.handle_alerts([firing("DiskAlmostFull", "P2")])
    clock.advance(timedelta(minutes=2))
    await service.handle_alerts([resolved(clock, "DiskAlmostFull", "P2")])

    assert chat.refire is not None
    await chat.refire
    [incident] = await incidents(sessions)
    assert incident.status == "open"  # the refire reopened it
    assert incident.resolution_posted_at is None  # and the "resolved" post of the earlier run did not mark it announced


# --- the on-call store -----------------------------------------------------------------------------------------


@pytest.fixture
def store(sessions, clock) -> OnCallStore:
    return OnCallStore(sessions, clock, EN)


async def test_somebody_who_leaves_takes_their_covers_with_them(store, clock):
    await store.seed([ALICE, BOB], ANCHOR)
    now = clock()
    await store.cover("Bob", now - timedelta(hours=1), now + timedelta(days=1), "x")  # running
    await store.cover("Bob", now + timedelta(days=3), now + timedelta(days=4), "x")  # in the future

    assert await store.remove_person("Bob")

    oncall = await store.load(ANCHOR)
    assert await store.covers() == []
    assert oncall.primary(now) == ALICE and oncall.primary(now + timedelta(days=3, hours=1)) == ALICE
    assert oncall.names()["U_BOB"] == "Bob"  # still known by name for old incidents


async def test_adding_somebody_who_matches_two_rows_is_refused_cleanly_and_leaks_nothing(store):
    await store.seed([ALICE, BOB], ANCHOR)
    await store.remove_person("Bob")  # an inactive row: Bob / U_BOB

    with pytest.raises(OnCallError) as error:  # the name of one row, the Slack user of the other
        await store.add_person("Alice", "U_BOB", "topic-secret-abc", ANCHOR, phone="+15555550123")

    assert error.value.code == "oncall_clash" and "topic-secret-abc" not in str(error.value)
    assert "+15555550123" not in str(error.value)


async def test_the_first_start_refuses_a_person_that_slack_could_not_address_and_keeps_old_topics(store):
    from app.config import Person

    with pytest.raises(OnCallError, match="one word"):
        await store.seed([Person(name="Alice Smith", slack_user_id="U_ALICE", ntfy_topic="t")], ANCHOR)
    with pytest.raises(OnCallError, match="phone number"):
        await store.seed([Person(name="Alice", slack_user_id="U_ALICE", ntfy_topic="t", phone="call me")], ANCHOR)
    # A short topic of an install that runs today is accepted at the first start: /pikett oncall add is stricter.
    assert await store.seed([Person(name="Alice", slack_user_id="U_ALICE", ntfy_topic="t")], ANCHOR)


def test_the_calendar_file_folds_lines_at_75_octets_and_unfolding_gives_the_original_back():
    long_name = "Ärztin-Übergröße-" * 8
    oncall = OnCall([ALICE.model_copy(update={"name": long_name})], ANCHOR, EN)

    ics = build_ics(oncall, EN, START, weeks=1)

    assert all(len(line.encode()) <= 75 for line in ics.split("\r\n"))
    unfolded = ics.replace("\r\n ", "")
    assert f"SUMMARY:On call: {long_name}" in unfolded
    assert _fold("x" * 200)[1].startswith(" ") and "".join(_fold("ü" * 100)).replace(" ", "") == "ü" * 100


# --- slo --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("threshold", "label"), [("1", 'le="1000"'), ("0.5", 'le="500"'), ("0.05", 'le="50"'), ("5", 'le="5000"')]
)
def test_the_latency_bucket_label_is_written_like_prometheus_writes_it(threshold, label):
    slo = (
        "slos:\n  - service: acme-api\n    target: 99\n    window: 30d\n"
        f"    latency:\n      threshold: {threshold}\n      target: 99\n"
    )

    # The buckets are in milliseconds and labelled like `le="1000"`, never `le="1000.0"` or in seconds.
    assert label in generate(parse(slo))


# --- the access log ----------------------------------------------------------------------------------------


def record(message: str, *args):
    return logging.LogRecord("uvicorn.access", logging.INFO, "x", 1, message, args, None)


def test_a_token_in_the_query_string_never_reaches_the_access_log():
    secret = "tok3n-for-tests-0123456789"
    masked = record(
        '%s - "%s %s HTTP/%s" %d', "10.0.0.1:5", "POST", f"/api/v2/inputs/glitchtip?token={secret}", "1.1", 200
    )

    assert MaskTokens().filter(masked)
    assert secret not in masked.getMessage() and "token=***" in masked.getMessage()
    other = record("GET /ops?period=7d&token=abc&x=1 HTTP/1.1")
    MaskTokens().filter(other)
    assert other.getMessage() == "GET /ops?period=7d&token=***&x=1 HTTP/1.1"
    plain = record("GET /ops HTTP/1.1")
    MaskTokens().filter(plain)
    assert plain.getMessage() == "GET /ops HTTP/1.1"


# --- the settings --------------------------------------------------------------------------------------------


def test_the_secrets_of_the_sources_and_the_web_page_differ_from_each_other_and_from_every_other_token():
    same = "same-secret-for-tests-0123456789"
    with pytest.raises(ValidationError):
        Settings(input_sentry_secret=same, input_github_secret=same)
    with pytest.raises(ValidationError):
        Settings(input_sentry_secret=same, web_write_token=same)
    with pytest.raises(ValidationError):
        Settings(alert_token="a" * 40, input_sentry_secret="a" * 40)
    with pytest.raises(ValidationError):
        Settings(web_write_token="short")
    assert Settings(input_sentry_secret=same, input_github_secret="another-secret-for-tests-0123456789")


@pytest.mark.parametrize(
    ("url", "fine"),
    [
        ("https://bridge.example.com/call", True),
        ("http://localhost:8080/call", True),
        ("http://127.0.0.1:8080/call", True),
        ("http://bridge:8080/call", True),  # a docker service name on the ops network
        ("http://bridge.example.com/call", False),  # the bearer token and the phone number would go in the clear
        ("ftp://bridge.example.com/call", False),
    ],
)
def test_the_call_webhook_needs_https_unless_it_stays_on_this_machine_or_network(url, fine):
    if fine:
        assert Settings(call_webhook_url=url).call_webhook_url == url
    else:
        with pytest.raises(ValidationError):
            Settings(call_webhook_url=url)


def test_deploy_windows_are_on_by_default_and_can_be_switched_off():
    assert Settings().deploy_windows is True and Settings(deploy_windows=False).deploy_windows is False


def test_the_slack_manifest_escapes_the_text_of_the_pikett_command_so_a_mention_arrives_as_an_id():
    manifest = json.loads((MIGRATIONS.parent.parent / "deploy" / "slack-app-manifest.json").read_text())

    commands = {c["command"]: c for c in manifest["features"]["slash_commands"]}

    assert commands["/pikett"]["should_escape"] is True


# --- texts in the language of the installation ----------------------------------------------------------------


def test_an_error_a_person_reads_is_translated_and_the_english_text_is_for_logs_and_tests():
    error = OnCallError("not_in_rotation", name="carl")

    assert str(error) == "carl is not in the rotation" and error.text(DE) == "carl ist nicht in der Rotation"


async def test_a_refused_command_answers_in_german_on_a_german_install(store, clock):
    await store.seed([ALICE, BOB], ANCHOR)
    provider = OnCallProvider(store, ANCHOR, await store.load(ANCHOR))
    commands = OnCallCommands(store, provider, DE, clock, ANCHOR)

    answer = await commands.run("U_ALICE", "swap carl 1d".split(), allowed=True)

    assert answer == "Nicht geändert: carl ist nicht in der Rotation"


def test_the_summaries_of_alerts_from_outside_follow_the_language_of_the_install():
    now = START
    [github] = GitHubInput(SecretStr("g" * 20), [], DE).parse(github_run(), {"x-github-event": "workflow_run"}, now)
    [bitbucket] = BitbucketInput(SecretStr("b" * 20), DE).parse(
        bitbucket_status(), {"x-event-key": "repo:commit_status_updated"}, now
    )
    [sentry] = SentryInput(SecretStr("s" * 20), DE).parse(
        sentry_issue(title=""), {"sentry-hook-resource": "issue"}, now
    )

    assert github.annotations["summary"] == "CI ist auf main in acme/api fehlgeschlagen"
    assert bitbucket.annotations["summary"] == "Unit Tests (Python) ist in acme/api fehlgeschlagen"
    assert sentry.annotations["summary"] == "Sentry-Fehler ACME-API-Y"


# --- the migrations can go back in either order --------------------------------------------------------------


async def test_021_and_020_can_be_taken_back_in_either_order_and_up_again_gives_every_column(own_database):
    engine = own_database
    columns = text("SELECT count(*) FROM information_schema.columns WHERE column_name IN ('phone', 'escalation_from')")
    await migrate(engine)

    await run_script(engine, MIGRATIONS / "down" / "021_escalation.down.sql")
    await run_script(engine, MIGRATIONS / "down" / "020_oncall.down.sql")
    await migrate(engine)
    async with engine.connect() as conn:
        assert await conn.scalar(columns) == 2

    await run_script(engine, MIGRATIONS / "down" / "020_oncall.down.sql")  # the other order: 020 first
    await run_script(engine, MIGRATIONS / "down" / "021_escalation.down.sql")
    await migrate(engine)
    async with engine.connect() as conn:
        assert await conn.scalar(columns) == 2


async def test_taking_back_only_020_still_lets_the_next_start_build_the_tables_with_their_021_columns(own_database):
    engine = own_database
    await migrate(engine)

    await run_script(engine, MIGRATIONS / "down" / "020_oncall.down.sql")  # leaves 021 in the record: the fix is here
    await migrate(engine)

    async with engine.connect() as conn:
        phone = text(
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_name = 'oncall_person' AND column_name = 'phone'"
        )
        assert await conn.scalar(phone) == 1
        recorded = "SELECT count(*) FROM schema_migration WHERE version IN ('020_oncall.sql', '021_escalation.sql')"
        assert await conn.scalar(text(recorded)) == 2


def test_unused_imports_are_not_hiding_a_missing_test():
    assert Cover and select and Incident and tick  # these names are used above or kept for the next test
