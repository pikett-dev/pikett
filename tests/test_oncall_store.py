import logging
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.config import Person, Settings
from app.db import migrate
from app.incidents.service import IncidentService
from app.main import create_app
from app.models import OnCallPerson
from app.notify.oncall_command import OnCallCommands, parse_quiet
from app.oncall import Cover, OnCall, in_quiet_hours
from app.oncall_ics import build_ics, segments
from app.oncall_store import OnCallError, OnCallNames, OnCallProvider, OnCallStore
from tests.conftest import run_script
from tests.fakes import ALICE, BOB, EN, START, Clock, FakeChat, FakePager
from tests.test_service import firing

ANCHOR = date(2026, 10, 19)
CARL = Person(name="Carl", slack_user_id="U0CARL001", ntfy_topic="topic-carl")
MIGRATIONS = Path(__file__).resolve().parent.parent / "app" / "migrations"


def at(year, month, day, hour=12, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


# --- covers on the pure rotation -----------------------------------------------------------------------------------


def covered(*covers, people=(ALICE, BOB), **kwargs) -> OnCall:
    return OnCall(list(people), ANCHOR, EN, covers=covers, **kwargs)


def test_a_cover_puts_someone_else_on_first_line_for_its_range_only():
    cover = Cover("U_BOB", at(2026, 10, 20, 8), at(2026, 10, 22, 8))
    oncall = covered(cover)  # this week is Alice's by the rotation

    assert oncall.primary(at(2026, 10, 20, 7)) == ALICE
    assert oncall.primary(at(2026, 10, 20, 8)) == BOB  # the start is inside
    assert oncall.primary(at(2026, 10, 22, 7, 59)) == BOB
    assert oncall.primary(at(2026, 10, 22, 8)) == ALICE  # the end is outside


def test_while_someone_covers_the_rotation_person_is_the_second_line_and_never_the_same_person_twice():
    oncall = covered(Cover("U_BOB", at(2026, 10, 20), at(2026, 10, 22)))
    assert oncall.primary(at(2026, 10, 21)) == BOB
    assert oncall.secondary(at(2026, 10, 21)) == ALICE  # not Bob, who is first line already

    alone = covered(Cover("U_ALICE", at(2026, 10, 20), at(2026, 10, 22)), people=(ALICE,))
    assert alone.primary(at(2026, 10, 21)) == ALICE and alone.secondary(at(2026, 10, 21)) is None


def test_a_cover_for_somebody_who_left_the_rotation_still_works_and_an_unknown_one_is_ignored():
    leaver = Person(name="Lea", slack_user_id="U_LEA", ntfy_topic="topic-lea")
    oncall = covered(
        Cover("U_LEA", at(2026, 10, 20), at(2026, 10, 22)), Cover("U_NOBODY", at(2026, 10, 25), at(2026, 10, 27)),
        known=[leaver],
    )  # fmt: skip
    assert oncall.primary(at(2026, 10, 21)) == leaver
    assert oncall.primary(at(2026, 10, 26)) == BOB  # the unknown id changes nothing
    assert oncall.names() == {"U_ALICE": "Alice", "U_BOB": "Bob", "U_LEA": "Lea"}


def test_of_two_covers_that_overlap_the_later_start_wins():
    first = Cover("U_BOB", at(2026, 10, 20), at(2026, 10, 24))
    second = Cover("U_ALICE", at(2026, 10, 22), at(2026, 10, 23))
    assert covered(first, second).primary(at(2026, 10, 22, 12)) == ALICE


def test_an_empty_rotation_has_nobody_and_does_not_break():
    oncall = OnCall([], ANCHOR, EN)
    assert oncall.primary(at(2026, 10, 20)) is None and oncall.secondary(at(2026, 10, 20)) is None
    assert oncall.describe(at(2026, 10, 20)) == "Nobody is registered for on-call."
    assert not oncall.is_quiet(at(2026, 10, 20))


# --- quiet hours: stateless and right across clock changes ---------------------------------------------------------


QUIET = (time(22, 0), time(7, 0))


@pytest.mark.parametrize(
    ("moment", "quiet"),
    [
        (datetime(2026, 11, 20, 21, 59, tzinfo=UTC), False),  # Vienna: 22:59 in winter... see below
    ],
)
def test_quiet_hours_use_the_local_wall_clock(moment, quiet):
    # 21:59 UTC is 22:59 in Vienna in November: inside 22:00-07:00
    assert in_quiet_hours(moment, QUIET, EN) is True


def test_quiet_hours_cross_midnight_and_have_a_half_open_end():
    day = lambda h, m=0: datetime(2026, 11, 20, h, m, tzinfo=UTC)  # noqa: E731  (UTC+1 in Vienna)
    assert in_quiet_hours(day(20, 59), QUIET, EN) is False  # 21:59 local
    assert in_quiet_hours(day(21, 0), QUIET, EN) is True  # 22:00 local
    assert in_quiet_hours(day(5, 59), QUIET, EN) is True  # 06:59 local
    assert in_quiet_hours(day(6, 0), QUIET, EN) is False  # 07:00 local: over
    assert in_quiet_hours(day(12, 0), QUIET, EN) is False


def test_a_daytime_range_and_no_range():
    assert in_quiet_hours(datetime(2026, 11, 20, 10, 0, tzinfo=UTC), (time(9, 0), time(17, 0)), EN) is True  # 11:00
    assert in_quiet_hours(datetime(2026, 11, 20, 17, 0, tzinfo=UTC), (time(9, 0), time(17, 0)), EN) is False
    assert in_quiet_hours(datetime(2026, 11, 20, 3, 0, tzinfo=UTC), None, EN) is False


def test_quiet_hours_follow_the_wall_clock_over_a_clock_change():
    # Vienna went from summer to winter time on 25 Oct 2026: 02:00-03:00 happened twice, both are inside 22:00-07:00.
    quiet = (time(22, 0), time(7, 0))
    assert in_quiet_hours(datetime(2026, 10, 25, 0, 30, tzinfo=UTC), quiet, EN)  # 02:30 CEST
    assert in_quiet_hours(datetime(2026, 10, 25, 1, 30, tzinfo=UTC), quiet, EN)  # 02:30 CET, the second time
    assert not in_quiet_hours(datetime(2026, 10, 25, 6, 30, tzinfo=UTC), quiet, EN)  # 07:30 CET


@pytest.mark.parametrize("text_", ["24:00-07:00", "22:60-07:00", "22:00-22:00", "22-07", "", "noon-midnight"])
def test_a_bad_quiet_range_is_refused(text_):
    with pytest.raises(OnCallError):
        parse_quiet(text_)


def test_a_good_quiet_range():
    assert parse_quiet("22:00-07:30") == (time(22, 0), time(7, 30))


# --- the calendar file ---------------------------------------------------------------------------------------------


def test_every_week_is_one_event_and_the_week_of_the_autumn_clock_change_is_169_hours_long():
    oncall = OnCall([ALICE, BOB], ANCHOR, EN)

    found = segments(oncall, EN, at(2026, 10, 19, 12), 3)

    assert [name for name, _, _ in found] == ["Alice", "Bob", "Alice"]
    lengths = [end - start for _, start, end in found]
    assert lengths == [
        timedelta(hours=169),
        timedelta(hours=168),
        timedelta(hours=168),
    ]  # week of the change
    assert found[0][1] == at(2026, 10, 18, 22)  # Monday 00:00 in Vienna (summer time) is Sunday 22:00 UTC


def test_the_week_of_the_spring_clock_change_is_167_hours_long():
    oncall = OnCall([ALICE, BOB], ANCHOR, EN)  # 22 Mar 2027 is a Monday; Vienna goes to summer time on 28 Mar 2027

    found = segments(oncall, EN, at(2027, 3, 24), 1)

    assert [end - start for _, start, end in found] == [timedelta(hours=167)]


def test_a_cover_splits_the_week_and_neighbouring_weeks_of_one_person_become_one_event():
    oncall = covered(Cover("U_BOB", at(2026, 10, 21, 6), at(2026, 10, 22, 6)))

    found = segments(oncall, EN, at(2026, 10, 19, 12), 1)

    assert [n for n, _, _ in found] == ["Alice", "Bob", "Alice"]
    assert found[1][1:] == (at(2026, 10, 21, 6), at(2026, 10, 22, 6))
    one_person = OnCall([ALICE], ANCHOR, EN)
    assert len(segments(one_person, EN, at(2026, 10, 19, 12), 4)) == 1  # four weeks of Alice: one event


def test_the_calendar_file_is_valid_names_only_and_stable():
    oncall = covered(Cover("U_BOB", at(2026, 10, 21, 6), at(2026, 10, 22, 6)))
    now = at(2026, 10, 19, 12)

    ics = build_ics(oncall, EN, now, weeks=2)

    assert ics.startswith("BEGIN:VCALENDAR\r\nVERSION:2.0\r\n") and ics.endswith("END:VCALENDAR\r\n")
    assert "\n" not in ics.replace("\r\n", "")  # every line ends with CRLF
    assert ics.count("BEGIN:VEVENT") == ics.count("END:VEVENT") == 4
    assert "SUMMARY:On call: Alice" in ics and "SUMMARY:On call: Bob" in ics
    assert "DTSTART:20261018T220000Z" in ics
    assert "U_ALICE" not in ics and "topic-" not in ics  # no Slack IDs, no ntfy topics
    assert build_ics(oncall, EN, now, weeks=2) == ics  # the same input gives the same UIDs


def test_a_name_with_special_characters_is_escaped_in_the_calendar_file():
    person = Person(name="Zoë, Jr.; \\ Müller", slack_user_id="U0ZOE0001", ntfy_topic="topic-zoe")
    oncall = OnCall([person], ANCHOR, EN)

    ics = build_ics(oncall, EN, at(2026, 10, 19, 12), weeks=1)

    assert "SUMMARY:On call: Zoë\\, Jr.\\; \\\\ Müller" in ics
    assert "\r\n" in ics and ics.count("\n") == ics.count("\r\n")  # the name cannot add a line


# --- the store -----------------------------------------------------------------------------------------------------


@pytest.fixture
def store(sessions, clock) -> OnCallStore:
    return OnCallStore(sessions, clock, EN)


async def rows(sessions):
    async with sessions() as session:
        return [
            (r.name, r.position, r.active)
            for r in await session.scalars(select(OnCallPerson).order_by(OnCallPerson.id))
        ]


async def test_the_environment_is_copied_once_into_empty_tables_and_never_again(store, sessions):
    assert await store.seed([ALICE, BOB], ANCHOR) is True
    assert await rows(sessions) == [("Alice", 0, True), ("Bob", 1, True)]

    assert await store.seed([CARL], ANCHOR) is False  # the database has people: the environment is ignored now
    assert await rows(sessions) == [("Alice", 0, True), ("Bob", 1, True)]
    assert await store.seed([], ANCHOR) is False


async def test_an_empty_environment_seeds_nothing_and_the_rotation_is_empty(store, sessions):
    assert await store.seed([], ANCHOR) is False
    oncall = await store.load(ANCHOR)
    assert oncall.primary(at(2026, 10, 20)) is None


async def test_the_rotation_loads_in_order_with_the_anchor_of_the_database(store):
    await store.seed([ALICE, BOB], ANCHOR)

    oncall = await store.load(date(2030, 1, 7))  # the fallback is not used: the database has a config row

    assert [p.name for p in oncall.rotation()] == ["Alice", "Bob"] and oncall.anchor() == ANCHOR


async def test_people_are_added_at_the_end_and_a_bad_person_is_refused(store, sessions):
    await store.seed([ALICE, BOB], ANCHOR)

    added = await store.add_person("Carl", "U0CARL001", "topic-carl-1", ANCHOR)

    assert added.name == "Carl" and (await rows(sessions))[-1] == ("Carl", 2, True)
    for name, user, topic in [
        ("Two Words", "U0X123456", "topic-12345"),
        ("*bold*", "U0X123456", "topic-12345"),
        ("Dora", "not-an-id", "topic-12345"),
        ("Dora", "U0DORA001", "short"),
        ("Dora", "U0DORA001", "has spaces in it"),
        ("alice", "U0OTHER01", "topic-12345"),  # the name is taken (any case)
        ("Dora", "U_ALICE", "topic-12345"),  # no valid Slack user ID
    ]:
        with pytest.raises(OnCallError):
            await store.add_person(name, user, topic, ANCHOR)


async def test_somebody_who_left_is_switched_off_and_stays_known_and_can_come_back(store, sessions):
    await store.seed([ALICE, BOB], ANCHOR)

    assert await store.remove_person("bob") is True and await store.remove_person("Bob") is False
    oncall = await store.load(ANCHOR)
    assert [p.name for p in oncall.rotation()] == ["Alice"]
    assert oncall.names()["U_BOB"] == "Bob"  # old incidents still show the name

    await store.add_person("Bob", "U_BOB", "topic-bob-2", ANCHOR)
    assert [p.name for p in (await store.load(ANCHOR)).rotation()] == ["Alice", "Bob"]
    assert (await rows(sessions))[-1] == ("Bob", 2, True)


async def test_a_cover_is_stored_and_an_overlapping_one_is_refused_but_a_neighbour_is_fine(store, clock):
    await store.seed([ALICE, BOB], ANCHOR)
    start = clock()
    await store.cover("Bob", start, start + timedelta(days=2), "<@U_ALICE>")

    with pytest.raises(OnCallError, match="overlaps"):
        await store.cover("Alice", start + timedelta(days=1), start + timedelta(days=3), "x")
    await store.cover("Alice", start + timedelta(days=2), start + timedelta(days=3), "x")  # [a, b) then [b, c)
    for bad in (("Nobody", timedelta(days=1)), ("Bob", timedelta(0)), ("Bob", timedelta(days=61))):
        with pytest.raises(OnCallError):
            await store.cover(bad[0], start + timedelta(days=10), start + timedelta(days=10) + bad[1], "x")


async def test_a_cover_can_be_cancelled_before_and_during(store, clock):
    await store.seed([ALICE, BOB], ANCHOR)
    now = clock()
    await store.cover("Bob", now - timedelta(hours=1), now + timedelta(days=1), "x")
    await store.cover("Alice", now + timedelta(days=2), now + timedelta(days=3), "x")
    ids = [cover_id for cover_id, _ in await store.covers()]

    assert await store.cancel_cover(ids[0]) and await store.cancel_cover(ids[1])
    assert not await store.cancel_cover(ids[0]) and not await store.cancel_cover(999)
    assert await store.covers() == []
    assert (await store.load(ANCHOR)).primary(now) in (ALICE, BOB)  # back to the rotation


async def test_quiet_hours_are_stored_and_cleared(store):
    await store.seed([ALICE], ANCHOR)
    await store.set_quiet((time(22, 0), time(7, 0)), ANCHOR)
    assert (await store.load(ANCHOR)).quiet() == (time(22, 0), time(7, 0))

    await store.set_quiet(None, ANCHOR)
    assert (await store.load(ANCHOR)).quiet() is None


async def test_the_provider_reloads_after_a_change_and_keeps_the_last_rotation_when_the_database_fails(store, clock):
    await store.seed([ALICE, BOB], ANCHOR)
    provider = OnCallProvider(store, ANCHOR, await store.load(ANCHOR))
    names = OnCallNames(provider)
    assert dict(names) == {"U_ALICE": "Alice", "U_BOB": "Bob"} and names["U_BOB"] == "Bob" and len(names) == 2

    await store.add_person("Carl", "U0CARL001", "topic-carl-1", ANCHOR)
    await provider.refresh()
    assert names["U0CARL001"] == "Carl"

    async def broken(anchor):
        raise RuntimeError("database is gone")

    store.load = broken  # type: ignore[method-assign]
    await provider.refresh()  # logged, not raised
    assert names["U0CARL001"] == "Carl" and provider.primary(clock()) is not None


# --- the Slack command ---------------------------------------------------------------------------------------------


@pytest.fixture
async def commands(store, clock):
    await store.seed([ALICE, BOB], ANCHOR)
    provider = OnCallProvider(store, ANCHOR, await store.load(ANCHOR))
    cmd = OnCallCommands(store, provider, EN, clock, ANCHOR)
    cmd.provider = provider  # type: ignore[attr-defined]
    return cmd


async def run(commands, text_, user="U_ALICE", allowed=True):
    return await commands.run(user, text_.split(), allowed=allowed)


async def test_who_is_on_call_and_everybody_may_ask(commands):
    answer = await run(commands, "", user="U_STRANGER", allowed=False)

    assert "This week: <@U_ALICE> (Alice). Next week: <@U_BOB> (Bob)." in answer
    assert "Rotation: Alice, Bob" in answer and "topic-" not in answer


async def test_a_swap_covers_until_the_end_of_the_week_by_default_and_takes_effect_at_once(commands, clock):
    answer = await run(commands, "swap bob")

    assert answer.startswith("<@U_BOB> is on call from")
    assert commands.provider.primary(clock()).name == "Bob"  # no restart, no waiting for the tick
    assert commands.provider.primary(clock() + timedelta(days=7)).name == "Bob"  # the rotation: week 1 is Bob's
    assert commands.provider.primary(clock() + timedelta(days=14)).name == "Alice"


async def test_a_swap_with_a_duration_and_from_a_date(commands, clock):
    await run(commands, "swap bob 2d")
    assert commands.provider.primary(clock() + timedelta(days=1)).name == "Bob"
    assert commands.provider.primary(clock() + timedelta(days=3)).name == "Alice"
    assert "overlaps" in await run(commands, "swap alice 1d")  # the first cover is still running

    answer = await run(commands, "cancel 1")
    assert answer == "Cover #1 is over."
    assert (await run(commands, "swap bob 1d from 2026-12-01")).startswith("<@U_BOB> is on call from")
    assert "Cover #2" in await run(commands, "")


async def test_a_swap_that_cannot_be_made_says_why_and_changes_nothing(commands, clock):
    assert "is not in the rotation" in await run(commands, "swap carl 1d")
    assert "not a duration" in await run(commands, "swap bob soon")
    assert "who takes over" in await run(commands, "swap")
    assert commands.provider.primary(clock()).name == "Alice"


async def test_only_allowed_users_change_anything(commands, clock):
    for text_ in ("swap bob 1d", "cancel 1", "add carl @U0CARL001 topic-carl-1", "remove bob", "quiet 22:00-07:00"):
        assert await run(commands, text_, user="U_STRANGER", allowed=False) == "You are not allowed to do that."
    assert commands.provider.primary(clock()).name == "Alice"


async def test_people_are_added_with_a_mention_and_removed(commands, store):
    answer = await run(commands, "add Carl <@U0CARL001|carl> topic-carl-1")
    assert answer == "Carl is in the rotation, at the end."
    assert [p.name for p in commands.provider.current.rotation()] == ["Alice", "Bob", "Carl"]

    assert await run(commands, "remove bob") == "bob is out of the rotation."
    assert "is not in the rotation" in await run(commands, "remove bob")
    assert "Not changed" in await run(commands, "add Dora notanid topic-dora-1")
    assert "Not changed" in await run(commands, "add Dora")  # the topic is missing


async def test_quiet_hours_are_set_shown_and_switched_off(commands):
    assert await run(commands, "quiet 22:00-07:00") == "P2 alerts wait from 22:00 to 07:00; P1 is never held back."
    assert "Quiet hours for P2: 22:00 to 07:00" in await run(commands, "")
    assert "Not changed" in await run(commands, "quiet 25:00-07:00")
    assert await run(commands, "quiet off") == "Quiet hours are off."
    assert "Quiet hours" not in await run(commands, "")


async def test_an_unknown_subcommand_shows_the_usage(commands):
    assert "/pikett oncall [who]" in await run(commands, "frobnicate")


# --- the effect on the incident logic ------------------------------------------------------------------------------


def posted(chat) -> list[str]:
    """The titles of the incidents posted to chat, without the pipeline alert that opens when no watchdog arrives."""
    return [view.title for view in chat.posted if view.title != "AlertingPipelineSilent"]


def make_service(sessions, chat, pager, clock, oncall) -> IncidentService:
    return IncidentService(
        sessions, chat, pager, oncall, clock, "http://ops.test", locale=EN, page_repeat=timedelta(minutes=5)
    )


async def test_a_cover_decides_who_is_paged(sessions, chat, pager, clock):
    oncall = covered(Cover("U_BOB", START - timedelta(hours=1), START + timedelta(days=1)))
    service = make_service(sessions, chat, pager, clock, oncall)

    await service.handle_alerts([firing("AppServerSilent", "P1")])

    assert pager.pages == [("Bob", False)]
    assert chat.posted[0].oncall_slack_id == "U_BOB"


async def test_nobody_in_the_rotation_pages_nobody_and_breaks_nothing(sessions, chat, pager, clock):
    service = make_service(sessions, chat, pager, clock, OnCall([], ANCHOR, EN))

    await service.handle_alerts([firing("AppServerSilent", "P1")])
    await service.tick()

    assert pager.pages == [] and len(chat.posted) == 1


async def test_a_p2_in_the_quiet_hours_waits_for_the_morning_without_a_reminder_in_the_same_tick(
    sessions, chat, pager, clock
):
    clock.now = datetime(2026, 11, 20, 22, 30, tzinfo=UTC)  # 23:30 in Vienna
    service = make_service(sessions, chat, pager, clock, covered(quiet=(time(22, 0), time(7, 0))))
    await service.handle_alerts([firing("DiskAlmostFull", "P2")])
    assert posted(chat) == [] and pager.pages == []

    clock.now = datetime(2026, 11, 21, 5, 0, tzinfo=UTC)  # 06:00: still quiet, and the incident is older than 4 hours
    await service.handle_alerts([firing("DiskAlmostFull", "P2")])
    await service.tick()
    assert posted(chat) == [] and not any(reply.startswith("Running for 3") for reply in chat.replies)

    clock.now = datetime(2026, 11, 21, 6, 30, tzinfo=UTC)  # 07:30: the quiet hours are over
    await service.handle_alerts([firing("DiskAlmostFull", "P2")])
    await service.tick()
    assert posted(chat) == ["DiskAlmostFull"]
    # no reminder on top of the post: the reminder clock starts at the post (8 hours after the start)
    assert not any(reply.startswith("Running for 48") for reply in chat.replies)
    clock.now += timedelta(hours=4, minutes=1)
    await service.handle_alerts([firing("DiskAlmostFull", "P2")])
    await service.tick()
    assert "Running for 721 min and still open." in chat.replies  # four hours after the post


async def test_a_p1_is_never_held_back_by_quiet_hours(sessions, chat, pager, clock):
    clock.now = datetime(2026, 11, 20, 22, 30, tzinfo=UTC)
    service = make_service(sessions, chat, pager, clock, covered(quiet=(time(22, 0), time(7, 0))))

    await service.handle_alerts([firing("AppServerSilent", "P1")])

    assert len(chat.posted) == 1 and pager.pages == [("Alice", False)]


# --- the app: first start, names, page, calendar -------------------------------------------------------------------


def start_app(database_url, people):
    settings = Settings(
        database_url=database_url, base_url="http://ops.test", oncall_people=people, timezone="Europe/Vienna"
    )
    return TestClient(create_app(settings, chat=FakeChat(), pager=FakePager(), clock=Clock(START)))


def test_the_first_start_copies_the_environment_and_a_later_start_keeps_the_database(database_url, sessions, caplog):
    with start_app(database_url, [ALICE, BOB]) as client:
        assert [p.name for p in client.app.state.oncall.current.rotation()] == ["Alice", "Bob"]

    with caplog.at_level(logging.INFO), start_app(database_url, [CARL]) as client:  # the environment changed
        assert [p.name for p in client.app.state.oncall.current.rotation()] == ["Alice", "Bob"]  # the database rules
    assert "ONCALL_PEOPLE is only read at the first start" in caplog.text
    assert "topic-carl" not in caplog.text


def test_a_start_without_any_people_works(database_url, sessions):
    with start_app(database_url, []) as client:
        assert "Nobody is registered for on-call." in client.get("/oncall").text
        assert client.get("/oncall.ics").status_code == 200


def test_the_page_and_the_calendar_show_names_and_never_ids_or_topics(database_url, sessions):
    with start_app(database_url, [ALICE, BOB]) as client:
        page = client.get("/oncall")
        calendar = client.get("/oncall.ics")

    assert page.status_code == 200 and "Alice" in page.text and "Bob" in page.text
    assert calendar.headers["content-type"].startswith("text/calendar")
    for body in (page.text, calendar.text):
        assert "topic-alice" not in body and "topic-bob" not in body and "U_ALICE" not in body and "U_BOB" not in body


def test_the_names_on_the_incident_page_come_from_the_database(database_url, sessions):
    with start_app(database_url, [ALICE, BOB]) as client:
        client.portal.call(client.app.state.windows.__class__.__init__ and (lambda: None))  # nothing to do here
        assert client.post("/api/v2/alerts", json=[{"labels": {"alertname": "X", "severity": "P2"}}]).status_code in (
            200,
            202,
        )
        assert client.portal.call(client.app.state.service.acknowledge, 1, "U_BOB")
        assert "<dd>Bob</dd>" in client.get("/incidents/1").text


# --- the migration has a way back ----------------------------------------------------------------------------------


async def test_migration_020_goes_down_and_up_again(own_database):
    engine = own_database
    await migrate(engine)

    await run_script(engine, MIGRATIONS / "down" / "020_oncall.down.sql")
    async with engine.connect() as conn:
        for table in ("oncall_person", "oncall_config", "oncall_override"):
            assert await conn.scalar(text("SELECT to_regclass(:t)"), {"t": table}) is None
        recorded = text("SELECT count(*) FROM schema_migration WHERE version = '020_oncall.sql'")
        assert await conn.scalar(recorded) == 0

    await migrate(engine)
    async with engine.connect() as conn:
        assert await conn.scalar(text("SELECT count(*) FROM oncall_person")) == 0
