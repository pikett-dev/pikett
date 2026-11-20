import logging
from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy import select, text

from app.config import DEFAULT_ESCALATION, EscalationStep, Person, Settings
from app.db import migrate
from app.incidents.service import IncidentService
from app.models import Incident
from app.notify.call import WebhookCallPager
from app.notify.oncall_command import OnCallCommands
from app.notify.router import ChannelPager
from app.oncall import OnCall
from app.oncall_store import OnCallError, OnCallProvider, OnCallStore
from tests.conftest import run_script
from tests.fakes import ALICE, BOB, EN, START, FakePager, view
from tests.test_service import firing, incidents, resolved, tick

ANCHOR = date(2026, 10, 19)
MIGRATIONS = Path(__file__).resolve().parent.parent / "app" / "migrations"
P1 = "P1"
CHAIN = [
    EscalationStep(after_minutes=0, to="primary"),
    EscalationStep(after_minutes=5, to="primary", channel="call"),
    EscalationStep(after_minutes=10, to="secondary"),
    EscalationStep(after_minutes=20, to="everyone"),
]


def make(sessions, chat, pager, clock, *, chain=CHAIN, people=(ALICE, BOB)) -> IncidentService:
    return IncidentService(
        sessions, chat, pager, OnCall(list(people), ANCHOR, EN), clock, "http://ops.test",
        locale=EN, page_repeat=timedelta(0), escalation=chain,
    )  # fmt: skip


async def at_minute(service, clock, minute) -> None:
    """The tick at `minute` after the start, with the alert still firing."""
    clock.now = START + timedelta(minutes=minute)
    await tick(service, firing("AppServerSilent", P1))


# --- the configuration ---------------------------------------------------------------------------------------------


def test_the_default_chain_is_the_one_there_always_was():
    assert Settings().escalation == DEFAULT_ESCALATION
    assert [(s.after_minutes, s.to, s.channel) for s in DEFAULT_ESCALATION] == [
        (0, "primary", "push"),
        (10, "secondary", "push"),
    ]


def test_a_chain_can_be_set_as_json_like_the_one_in_the_issue():
    steps = [
        {"after_minutes": 0, "to": "primary"},
        {"after_minutes": 5, "to": "primary", "channel": "call"},
        {"after_minutes": 10, "to": "secondary"},
        {"after_minutes": 20, "to": "everyone"},
    ]
    settings = Settings(escalation=steps, call_webhook_url="https://bridge.example.com/call")

    assert [s.channel for s in settings.escalation] == ["push", "call", "push", "push"]


@pytest.mark.parametrize(
    "chain",
    [
        [],
        [{"after_minutes": 5, "to": "primary"}],  # the first step is the first page
        [{"after_minutes": 0}, {"after_minutes": 10}, {"after_minutes": 10}],  # not strictly later
        [{"after_minutes": 0}, {"after_minutes": 10}, {"after_minutes": 5}],
        [{"after_minutes": 0, "to": "nobody"}],
        [{"after_minutes": 0, "channel": "fax"}],
        [{"after_minutes": 0}, {"after_minutes": -1}],
        [{"after_minutes": n * 10} for n in range(9)],  # more than eight steps
        [{"after_minutes": 0}, {"after_minutes": 5, "channel": "call"}],  # a call without a call webhook
    ],
)
def test_a_bad_chain_fails_the_start_instead_of_failing_in_the_night(chain):
    with pytest.raises(ValidationError):
        Settings(escalation=chain)


def test_the_call_webhook_must_be_an_http_url():
    with pytest.raises(ValidationError):
        Settings(call_webhook_url="ftp://bridge.example.com")


# --- the chain, step by step ---------------------------------------------------------------------------------------


async def test_each_step_runs_once_at_its_time_with_its_person_and_channel(sessions, chat, pager, clock):
    service = make(sessions, chat, pager, clock)

    for minute in (0, 4, 5, 9, 10, 15, 19, 20, 25, 40):
        await at_minute(service, clock, minute)

    assert pager.pages == [
        ("Alice", False),  # 0: push the person on call
        ("Alice", True),  # 5: call her
        ("Bob", True),  # 10: the second person
        ("Alice", True),
        ("Bob", True),  # 20: everybody
    ]
    assert pager.channels == ["push", "call", "push", "push", "push"]
    texts = [r for r in chat.replies if r.startswith("Nobody took over")]
    assert texts == [
        "Nobody took over. <@U_ALICE> is being called.",
        "Nobody took over. <@U_BOB> was notified as well.",
        "Nobody took over. Everybody on the rotation was notified: <@U_ALICE>, <@U_BOB>.",
    ]
    [incident] = await incidents(sessions)
    assert incident.escalation_step == 4 and incident.escalated_at is not None


async def test_acknowledging_stops_the_chain_at_any_point(sessions, chat, pager, clock):
    service = make(sessions, chat, pager, clock)
    await at_minute(service, clock, 0)
    await at_minute(service, clock, 5)
    assert await service.acknowledge(1, "U_ALICE")

    for minute in (10, 20, 60):
        await at_minute(service, clock, minute)

    assert pager.pages == [("Alice", False), ("Alice", True)]


async def test_resolving_stops_the_chain(sessions, chat, pager, clock):
    service = make(sessions, chat, pager, clock)
    await at_minute(service, clock, 0)
    clock.now = START + timedelta(minutes=7)
    await service.handle_alerts([resolved(clock, "AppServerSilent", P1)])

    clock.now = START + timedelta(minutes=30)
    await tick(service)  # nothing fires any more

    assert pager.pages == [("Alice", False)]  # the call at 5 minutes never went out


async def test_an_incident_that_is_reopened_pages_again_and_the_chain_starts_over_from_that_page(
    sessions, chat, pager, clock
):
    service = make(sessions, chat, pager, clock)
    await at_minute(service, clock, 0)
    clock.now = START + timedelta(minutes=3)
    await service.handle_alerts([resolved(clock, "AppServerSilent", P1)])

    await at_minute(service, clock, 22)  # it fires again: a new first page, not the steps that were due long ago

    assert pager.pages == [("Alice", False), ("Alice", False)]
    [incident] = await incidents(sessions)
    assert incident.status == "open" and incident.escalation_step == 1
    await at_minute(service, clock, 24)
    assert len(pager.pages) == 2  # two minutes later nothing is due
    await at_minute(service, clock, 28)  # five minutes after the page: the call
    assert pager.pages[-1] == ("Alice", True) and pager.channels[-1] == "call"


async def test_a_reopened_incident_that_somebody_had_taken_over_is_paged_again(sessions, chat, pager, clock):
    service = make(sessions, chat, pager, clock, chain=[EscalationStep(after_minutes=0)])  # page repeat is off
    await at_minute(service, clock, 0)
    assert await service.acknowledge(1, "U_ALICE")
    clock.now = START + timedelta(minutes=3)
    await service.handle_alerts([resolved(clock, "AppServerSilent", P1)])

    await at_minute(service, clock, 9)

    assert pager.pages == [("Alice", False), ("Alice", False)]  # the old acknowledgement was for the earlier run
    [incident] = await incidents(sessions)
    assert incident.acked_at is None and incident.acked_by is None


async def test_the_chain_counts_from_the_first_page_not_from_the_start_of_the_incident(sessions, chat, pager, clock):
    from app.incidents.service import IncidentService as Service

    service = make(sessions, chat, pager, clock)
    await at_minute(service, clock, 0)
    # Simulate a P1 whose first page went out late (held in a window, or a P2 that became a P1 after 40 minutes).
    async with sessions() as session, session.begin():
        row = (await session.scalars(select(Incident))).one()
        row.escalation_step, row.escalation_from, row.paged_at = 0, None, None
        row.started_at = START - timedelta(minutes=40)
    pager.pages.clear()
    pager.channels.clear()

    await at_minute(service, clock, 1)  # the first page goes out now, 41 minutes after the start
    await at_minute(service, clock, 2)
    assert pager.pages == [("Alice", False)] and isinstance(service, Service)  # no escalation in the same breath

    await at_minute(service, clock, 7)  # five minutes after the first page: the call
    assert pager.pages[-1] == ("Alice", True)


async def test_a_p1_without_a_chat_thread_still_escalates(sessions, chat, pager, clock):
    chat.fail_next_post = True  # slack is down when the incident opens
    service = make(sessions, chat, pager, clock)
    await service.handle_alerts([firing("AppServerSilent", P1)])
    assert chat.posted == [] and pager.pages == [("Alice", False)]

    chat.fail_next_post = True  # and stays down
    await at_minute(service, clock, 6)

    assert ("Alice", True) in pager.pages  # the call goes out although there is no thread to tell


async def test_a_silence_holds_the_chain_back_and_it_goes_on_afterwards(sessions, chat, pager, clock):
    service = make(sessions, chat, pager, clock)
    await at_minute(service, clock, 0)
    await service.silence(1, "U_ALICE", timedelta(minutes=30))

    await at_minute(service, clock, 12)
    assert pager.pages == [("Alice", False)]

    await at_minute(service, clock, 31)
    assert ("Alice", True) in pager.pages  # the next step in line goes out first


async def test_a_step_that_fails_is_retried_and_later_steps_wait_for_it(sessions, chat, pager, clock):
    service = make(sessions, chat, pager, clock)
    await at_minute(service, clock, 0)
    pager.fail_for = {"Alice"}

    await at_minute(service, clock, 6)  # the call fails
    await at_minute(service, clock, 11)  # step 3 (Bob) is due too, but the call is first in line
    assert pager.pages == [("Alice", False)]

    pager.fail_for = set()
    await at_minute(service, clock, 12)
    await at_minute(service, clock, 13)

    assert pager.pages == [("Alice", False), ("Alice", True), ("Bob", True)]


async def test_a_step_for_everybody_counts_when_one_person_was_reached(sessions, chat, pager, clock):
    chain = [EscalationStep(after_minutes=0), EscalationStep(after_minutes=5, to="everyone")]
    service = make(sessions, chat, pager, clock, chain=chain)
    await at_minute(service, clock, 0)
    pager.fail_for = {"Bob"}

    await at_minute(service, clock, 6)
    await at_minute(service, clock, 7)

    assert pager.pages == [("Alice", False), ("Alice", True)]  # Bob failed; Alice got it once, not at every tick
    assert chat.replies[-1] == "Nobody took over. Everybody on the rotation was notified: <@U_ALICE>."


async def test_a_step_that_reaches_nobody_is_retried(sessions, chat, pager, clock):
    chain = [EscalationStep(after_minutes=0), EscalationStep(after_minutes=5, to="everyone")]
    service = make(sessions, chat, pager, clock, chain=chain)
    await at_minute(service, clock, 0)
    pager.fail_for = {"Alice", "Bob"}
    await at_minute(service, clock, 6)
    assert pager.pages == [("Alice", False)]

    pager.fail_for = set()
    await at_minute(service, clock, 7)

    assert len(pager.pages) == 3


async def test_a_team_of_one_skips_the_second_line_and_goes_on_with_the_next_step(sessions, chat, pager, clock):
    service = make(sessions, chat, pager, clock, people=(ALICE,))

    for minute in (0, 5, 11, 21):
        await at_minute(service, clock, minute)

    assert pager.pages == [("Alice", False), ("Alice", True), ("Alice", True)]  # no second person; then "everyone"
    assert pager.channels == ["push", "call", "push"]


async def test_an_empty_rotation_pages_nobody_and_the_chain_does_not_break(sessions, chat, pager, clock):
    service = make(sessions, chat, pager, clock, people=())

    for minute in (0, 11, 25):
        await at_minute(service, clock, minute)

    assert pager.pages == []


async def test_the_timeline_says_who_was_asked_how(sessions, chat, pager, clock):
    from sqlalchemy import select

    from app.models import IncidentEvent

    service = make(sessions, chat, pager, clock)
    await at_minute(service, clock, 0)
    await at_minute(service, clock, 5)

    async with sessions() as session:
        rows = (
            await session.execute(select(IncidentEvent.kind, IncidentEvent.detail).order_by(IncidentEvent.id))
        ).all()
    assert ("paged", "Alice") in rows and ("escalated", "primary/call: Alice") in rows


async def test_the_first_step_can_be_another_person_or_channel_and_is_repeated_like_before(
    sessions, chat, pager, clock
):
    chain = [
        EscalationStep(after_minutes=0, to="secondary", channel="push"),
        EscalationStep(after_minutes=30, to="primary"),
    ]
    service = IncidentService(
        sessions, chat, pager, OnCall([ALICE, BOB], ANCHOR, EN), clock, "http://ops.test",
        locale=EN, page_repeat=timedelta(minutes=5), escalation=chain,
    )  # fmt: skip
    await at_minute(service, clock, 0)
    await at_minute(service, clock, 6)

    assert pager.pages == [("Bob", False), ("Bob", False)]


# --- the second pager adapter, behind the same port ----------------------------------------------------------------


class Recorder:
    def __init__(self):
        self.calls = []

    async def page(self, person, view, *, escalated, channel="push"):
        self.calls.append((person.name, channel))


async def test_the_router_sends_a_call_to_the_call_adapter_and_a_push_to_ntfy():
    push, call = Recorder(), Recorder()
    pager = ChannelPager(push, call)
    dora = Person(name="Dora", slack_user_id="U_DORA", ntfy_topic="topic-dora", phone="+15555550123")

    await pager.page(dora, view(), escalated=True, channel="call")
    await pager.page(dora, view(), escalated=False)

    assert call.calls == [("Dora", "call")] and push.calls == [("Dora", "push")]


async def test_a_call_without_a_number_or_without_a_call_adapter_falls_back_to_a_push(caplog):
    push, call = Recorder(), Recorder()
    nobody_to_call = Person(name="Eve", slack_user_id="U_EVE", ntfy_topic="topic-eve")  # no phone number

    with caplog.at_level(logging.WARNING):
        await ChannelPager(push, call).page(nobody_to_call, view(), escalated=True, channel="call")
        await ChannelPager(push, None).page(
            Person(name="Dora", slack_user_id="U_D", ntfy_topic="topic-dora", phone="+15555550124"),
            view(), escalated=True, channel="call",
        )  # fmt: skip

    assert push.calls == [("Eve", "push"), ("Dora", "push")] and call.calls == []
    assert "paging by push instead" in caplog.text and "+15555550124" not in caplog.text  # the number stays out of logs


async def test_the_webhook_adapter_posts_one_small_json_object_with_the_token():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(url=str(request.url), auth=request.headers["authorization"], body=request.read())
        return httpx.Response(204)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    adapter = WebhookCallPager("https://bridge.example.com/call", SecretStr("t0ken"), client, EN)
    dora = Person(name="Dora", slack_user_id="U_DORA", ntfy_topic="topic-dora", phone="+15555550123")

    await adapter.page(dora, view(), escalated=True)

    import json

    body = json.loads(seen["body"])
    assert seen["url"] == "https://bridge.example.com/call" and seen["auth"] == "Bearer t0ken"
    assert body == {
        "to": "+15555550123", "name": "Dora", "severity": "P1", "title": "AppServerSilent", "escalated": True,
        "message": "P1 AppServerSilent: Keine Metriken vom App-Server. Open the incident page and take it over.",
        "url": "http://ops.test/incidents/7",
    }  # fmt: skip
    assert "topic-dora" not in seen["body"].decode()  # the ntfy topic is not for the bridge


async def test_a_bridge_that_answers_with_an_error_fails_the_page():
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(502)))
    adapter = WebhookCallPager("https://bridge.example.com/call", None, client, EN)

    with pytest.raises(httpx.HTTPStatusError):
        await adapter.page(
            Person(name="D", slack_user_id="U", ntfy_topic="t", phone="+15555550124"), view(), escalated=True
        )


# --- phone numbers -------------------------------------------------------------------------------------------------


@pytest.fixture
async def commands(sessions, clock):
    store = OnCallStore(sessions, clock, EN)
    await store.seed([ALICE, BOB], ANCHOR)
    provider = OnCallProvider(store, ANCHOR, await store.load(ANCHOR))
    cmd = OnCallCommands(store, provider, EN, clock, ANCHOR)
    cmd.provider, cmd.store = provider, store  # type: ignore[attr-defined]
    return cmd


async def say(commands, line, allowed=True):
    return await commands.run("U_ALICE", line.split(), allowed=allowed)


async def test_a_number_is_saved_per_person_and_never_repeated(commands):
    answer = await say(commands, "phone bob +15555550123")

    assert answer == "The call number of bob is saved."  # no number in the answer
    bob = next(p for p in commands.provider.current.rotation() if p.name == "Bob")
    assert bob.phone == "+15555550123"
    assert await say(commands, "phone bob") == "The call number of bob is removed."


async def test_a_bad_number_or_a_stranger_changes_nothing(commands):
    assert "Not changed" in await say(commands, "phone bob 12")
    assert "Not changed" in await say(commands, "phone bob call-me-maybe")
    assert "is not in the rotation" in await say(commands, "phone nobody +15555550123")
    assert await say(commands, "phone bob +15555550123", allowed=False) == "You are not allowed to do that."
    assert all(not p.phone for p in commands.provider.current.rotation())


async def test_a_person_can_be_added_with_a_number_and_the_number_comes_from_the_environment_too(
    commands, sessions, clock
):
    await say(commands, "add Carl <@U0CARL001> topic-carl-1 +15555550123")
    assert [p.phone for p in commands.provider.current.rotation()] == ["", "", "+15555550123"]

    other = OnCallStore(sessions, clock, EN)
    with pytest.raises(OnCallError):
        await other.add_person("Dora", "U0DORA001", "topic-dora-1", ANCHOR, phone="nope")


async def test_the_page_and_the_calendar_never_show_a_number(commands, database_url, sessions):
    from fastapi.testclient import TestClient

    from app.main import create_app
    from tests.fakes import Clock, FakeChat

    people = [Person(name="Alice", slack_user_id="U_ALICE", ntfy_topic="topic-alice", phone="+15555550123")]
    settings = Settings(database_url=database_url, base_url="http://ops.test", oncall_people=people)
    async with sessions() as session, session.begin():
        await session.execute(text("TRUNCATE oncall_person, oncall_config, oncall_override RESTART IDENTITY"))
    with TestClient(create_app(settings, chat=FakeChat(), pager=FakePager(), clock=Clock(START))) as client:
        bodies = [client.get("/oncall").text, client.get("/oncall.ics").text]

    assert all("5555550123" not in body for body in bodies)


# --- the migration ---------------------------------------------------------------------------------------------------


async def test_migration_021_goes_down_and_up_again_and_marks_old_escalations(own_database):
    engine = own_database
    await migrate(engine)
    await run_script(engine, MIGRATIONS / "down" / "021_escalation.down.sql")
    async with engine.connect() as conn:
        columns = text(
            "SELECT count(*) FROM information_schema.columns WHERE column_name IN ('escalation_step', 'phone')"
        )
        assert await conn.scalar(columns) == 0
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO incident (fingerprint, title, severity, status, labels, annotations, started_at, "
                "last_seen_at, last_notified_at, paged_at, escalated_at) VALUES "
                "('a','Escalated','P1','open','{}','{}',now(),now(),now(),now(),now()), "
                "('b','Paged','P1','open','{}','{}',now(),now(),now(),now(),NULL), "
                "('c','Fresh','P2','open','{}','{}',now(),now(),now(),NULL,NULL)"
            )
        )

    await migrate(engine)  # up again

    async with engine.connect() as conn:
        steps = (await conn.execute(text("SELECT title, escalation_step FROM incident ORDER BY id"))).all()
        # step 1 is the first page, step 2 the old escalation to the second person
        assert steps == [("Escalated", 2), ("Paged", 1), ("Fresh", 0)]
        assert await conn.scalar(columns) == 2
