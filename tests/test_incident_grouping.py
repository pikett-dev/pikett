from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.db import migrate
from app.incidents.schemas import AlertIn
from app.models import IncidentAlert, IncidentEvent
from tests.test_service import firing, incidents, resolved, tick

P1, P2 = "P1", "P2"


def host_alert(name, severity=P2, host="app-1", **labels) -> AlertIn:
    return firing(name, severity, host=host, **labels)


async def alerts(sessions, incident_id=1) -> list[IncidentAlert]:
    async with sessions() as session:
        return list(
            (
                await session.scalars(
                    select(IncidentAlert).where(IncidentAlert.incident_id == incident_id).order_by(IncidentAlert.id)
                )
            ).all()
        )


async def kinds(sessions) -> list[str]:
    async with sessions() as session:
        return list(await session.scalars(select(IncidentEvent.kind).order_by(IncidentEvent.id)))


OUTAGE = [
    host_alert("AppHostSilent", P1),
    host_alert("ContainerGone", P1, app="core"),
    host_alert("ContainerGone", P1, app="menu"),
    host_alert("LowMemory", P2),
]


async def test_one_host_outage_is_one_incident_one_thread_one_page(service, sessions, chat, pager):
    await service.handle_alerts(OUTAGE)

    [incident] = await incidents(sessions)
    assert incident.title == "AppHostSilent"  # the alert that absorbs the others leads
    assert len(chat.posted) == 1 and pager.pages == [("Alice", False)]
    found = await alerts(sessions)
    assert [(a.alertname, a.absorbed) for a in found] == [
        ("AppHostSilent", False),
        ("ContainerGone", True),
        ("ContainerGone", True),
        ("LowMemory", False),  # joined by the time window, not by a suppression rule
    ]
    assert chat.updates[-1].related == ("ContainerGone", "ContainerGone", "LowMemory")  # the thread says so


async def test_the_order_of_the_alerts_in_a_batch_does_not_change_the_incident(service, sessions):
    await service.handle_alerts(list(reversed(OUTAGE)))

    [incident] = await incidents(sessions)
    assert incident.title == "AppHostSilent"
    assert incident.memory_key is not None and "AppHostSilent" in incident.memory_key  # so the known solution matches
    assert len(await alerts(sessions)) == 4


async def test_alerts_on_different_hosts_stay_separate_incidents(service, sessions):
    await service.handle_alerts([host_alert("LowMemory", host="app-1"), host_alert("LowMemory", host="app-2")])
    await service.handle_alerts([host_alert("DiskAlmostFull", host="app-2")])

    found = await incidents(sessions)
    assert len(found) == 2
    assert [len(await alerts(sessions, i.id)) for i in found] == [1, 2]


async def test_an_incident_that_has_been_open_for_an_hour_does_not_swallow_a_new_alert(service, sessions, clock):
    await service.handle_alerts([host_alert("DiskAlmostFull")])
    for _ in range(12):  # vmalert renews the open alert every minute: last_seen_at is always fresh
        clock.advance(timedelta(minutes=5))
        await service.handle_alerts([host_alert("DiskAlmostFull")])
    await service.handle_alerts([host_alert("LowMemory")])

    assert len(await incidents(sessions)) == 2


async def test_a_suppressed_alert_is_absorbed_even_when_it_arrives_long_after_the_start(service, sessions, clock):
    await service.handle_alerts([host_alert("AppHostSilent", P1)])
    clock.advance(timedelta(hours=1))
    await service.handle_alerts([host_alert("ContainerGone", P1, app="core")])

    assert len(await incidents(sessions)) == 1
    assert [a.absorbed for a in await alerts(sessions)] == [False, True]


async def test_an_alert_without_a_host_and_an_internal_signal_are_never_grouped(service, sessions):
    await service.handle_alerts([host_alert("DiskAlmostFull")])
    await service.handle_alerts([firing("HighErrorRate", P1, **{"service.name": "core"})])
    await service.handle_alerts([firing("PatchesPending", P2, host="app-1", origin="ops")])
    await service.handle_alerts([firing("AlertingPipelineSilent", P1, host="app-1")])

    assert len(await incidents(sessions)) == 4


async def test_an_internal_signal_is_still_resolved_by_its_scope_next_to_a_grouped_incident(service, sessions, clock):
    await service.handle_alerts([host_alert("AppHostSilent", P1)])
    signal = firing("PatchesPending", P2, host="app-1", origin="ops")
    await service.handle_alerts([signal])
    await service.handle_alerts([resolved(clock, "PatchesPending", P2, host="app-1", origin="ops")])

    by_title = {i.title: i.status for i in await incidents(sessions)}
    assert by_title == {"AppHostSilent": "open", "PatchesPending": "resolved"}


async def test_the_lead_resolves_and_fires_again_while_the_incident_is_still_open(service, sessions, clock, chat):
    await service.handle_alerts([host_alert("AppHostSilent", P1), host_alert("ContainerGone", P1, app="core")])
    await service.handle_alerts([resolved(clock, "AppHostSilent", P1, host="app-1")])
    assert (await incidents(sessions))[0].status == "open"  # an absorbed alert still fires

    await service.handle_alerts([host_alert("AppHostSilent", P1)])  # no unique violation, no second incident

    [incident] = await incidents(sessions)
    assert incident.status == "open" and [a.status for a in await alerts(sessions)] == ["open", "open"]


async def test_the_incident_resolves_with_its_last_alert_and_the_resolution_is_announced_once(
    service, sessions, clock, chat
):
    await service.handle_alerts(OUTAGE)
    clock.advance(timedelta(minutes=9))
    for name, labels in (("LowMemory", {}), ("ContainerGone", {"app": "core"}), ("ContainerGone", {"app": "menu"})):
        await service.handle_alerts(
            [resolved(clock, name, P1 if name == "ContainerGone" else P2, host="app-1", **labels)]
        )
        assert (await incidents(sessions))[0].status == "open"
    assert chat.replies == []

    await service.handle_alerts([resolved(clock, "AppHostSilent", P1, host="app-1")])

    incident = (await incidents(sessions))[0]
    assert incident.status == "resolved" and incident.resolved_at is not None
    assert chat.replies == ["Resolved after 9 min."]
    assert (await kinds(sessions)).count("resolved") == 1 and (await kinds(sessions)).count("alert_resolved") == 3


async def test_a_p1_that_joins_a_p2_incident_raises_its_severity_and_pages(service, sessions, pager, chat):
    await service.handle_alerts([host_alert("DiskAlmostFull", P2)])
    assert pager.pages == []

    await service.handle_alerts([host_alert("AppHostSilent", P1)])

    [incident] = await incidents(sessions)
    assert incident.severity == P1 and pager.pages == [("Alice", False)]
    assert chat.updates[-1].severity == P1


async def test_stale_alerts_close_one_by_one_and_the_incident_with_the_last(service, sessions, clock, pager):
    await tick(service, host_alert("AppHostSilent", P1), host_alert("LowMemory"))
    clock.advance(timedelta(minutes=8))
    await tick(service, host_alert("AppHostSilent", P1))  # LowMemory stopped being reported without "resolved"
    clock.advance(timedelta(minutes=8))
    await tick(service, host_alert("AppHostSilent", P1))

    assert [a.status for a in await alerts(sessions)] == ["open", "resolved"]
    assert (await incidents(sessions))[0].status == "open"

    clock.advance(timedelta(minutes=11))
    await tick(service)

    assert (await incidents(sessions))[0].status == "resolved"


async def test_two_concurrent_requests_for_one_host_open_one_incident(service, sessions):
    import asyncio

    await asyncio.gather(
        service.handle_alerts([host_alert("LowMemory")]),
        service.handle_alerts([host_alert("DiskAlmostFull")]),
        service.handle_alerts([host_alert("ContainerGone", app="core")]),
    )

    assert len(await incidents(sessions)) == 1
    assert len(await alerts(sessions)) == 3


async def test_the_analysis_gets_all_alerts_of_the_incident_as_context():
    from app.agent.analyst import IncidentContext
    from tests.fakes import START

    context = IncidentContext(
        "AppHostSilent", P1, "no metrics", START,
        labels={"host": "app-1"},
        related=[("ContainerGone", P1, "open", {"alertname": "ContainerGone", "host": "app-1", "app": "core"})],
    )  # fmt: skip

    described = context.describe()

    assert "Related alert of this incident: ContainerGone (P1, open) app=core, host=app-1" in described


async def test_at_most_twenty_related_alerts_go_to_the_model():
    from app.agent.analyst import MAX_RELATED, IncidentContext
    from tests.fakes import START

    related = [(f"Alert{n}", P2, "open", {}) for n in range(MAX_RELATED + 5)]

    described = IncidentContext("A", P2, "", START, related=related).describe()

    assert described.count("Related alert of this incident") == MAX_RELATED


# --- the migration has a way back ---------------------------------------------------------------------------------


MIGRATIONS = Path(__file__).resolve().parent.parent / "app" / "migrations"


def test_every_migration_from_018_on_has_a_down_script_that_removes_its_own_record():
    for up in sorted(MIGRATIONS.glob("*.sql")):
        if int(up.name.split("_")[0]) < 18:
            continue  # the first 17 were written before the way back became a rule
        down = MIGRATIONS / "down" / up.name.replace(".sql", ".down.sql")
        assert down.is_file(), f"{up.name} has no {down.name}"
        deletes_its_record = ("version = '" + up.name + "'") in down.read_text()  # noqa: S608 (a text check, no query)
        assert deletes_its_record


async def run_script(engine, path: Path) -> None:
    async with engine.begin() as conn:
        raw = await conn.get_raw_connection()
        await raw.driver_connection.execute(path.read_text())


@pytest.fixture
async def own_database(database_url):
    """An empty database of its own: the shared one is truncated by every test and must keep its schema."""
    admin = create_async_engine(database_url, isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.execute(text("DROP DATABASE IF EXISTS migration_018"))
        await conn.execute(text("CREATE DATABASE migration_018"))
    engine = create_async_engine(database_url.rsplit("/", 1)[0] + "/migration_018")
    yield engine
    await engine.dispose()
    async with admin.connect() as conn:
        await conn.execute(text("DROP DATABASE IF EXISTS migration_018"))
    await admin.dispose()


async def test_migration_018_gives_every_incident_one_alert_and_can_go_down_and_up_again(own_database):
    engine = own_database
    await migrate(engine)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO incident (fingerprint, title, severity, status, labels, annotations, started_at, "
                "last_seen_at, last_notified_at) VALUES "
                "('fp-1','DiskAlmostFull','P2','open','{\"alertname\":\"DiskAlmostFull\",\"host\":\"app-1\"}','{}',now(),now(),now()),"
                "('fp-2','Untitled','P3','resolved','{}','{}',now(),now(),now())"
            )
        )

    await run_script(engine, MIGRATIONS / "down" / "018_incident_alert.down.sql")
    async with engine.connect() as conn:
        assert await conn.scalar(text("SELECT to_regclass('incident_alert')")) is None
        assert (
            await conn.scalar(text("SELECT count(*) FROM schema_migration WHERE version = '018_incident_alert.sql'"))
            == 0
        )
        assert await conn.scalar(text("SELECT count(*) FROM incident")) == 2  # the incidents themselves are untouched

    await migrate(engine)  # up again: the backfill runs on the data that is there now
    async with engine.connect() as conn:
        rows = (
            await conn.execute(text("SELECT fingerprint, alertname, status, absorbed FROM incident_alert ORDER BY id"))
        ).all()
    assert rows == [("fp-1", "DiskAlmostFull", "open", False), ("fp-2", "Untitled", "resolved", False)]


async def test_two_open_alerts_with_one_fingerprint_are_refused_by_the_database(service, sessions):
    from sqlalchemy.exc import IntegrityError

    await service.handle_alerts([host_alert("LowMemory"), host_alert("DiskAlmostFull", host="app-2")])
    async with sessions() as session:
        first, second = (await session.scalars(select(IncidentAlert).order_by(IncidentAlert.id))).all()
        second.fingerprint = first.fingerprint  # a second open alert with the fingerprint of the first
        with pytest.raises(IntegrityError):
            await session.flush()


@pytest.fixture
def client(database_url, sessions):
    from fastapi.testclient import TestClient

    from app.config import Settings
    from app.main import create_app
    from tests.fakes import ALICE, BOB, START, Clock, FakeChat, FakePager

    settings = Settings(database_url=database_url, base_url="http://ops.test", oncall_people=[ALICE, BOB])
    with TestClient(create_app(settings, chat=FakeChat(), pager=FakePager(), clock=Clock(START))) as client:
        yield client


def test_the_incident_page_lists_the_grouped_alerts_and_an_incident_of_one_alert_shows_no_list(client):
    wire = [
        {"labels": {"alertname": "AppHostSilent", "severity": "P1", "host": "app-1"}, "annotations": {}},
        {"labels": {"alertname": "ContainerGone", "severity": "P1", "host": "app-1", "app": "core"}, "annotations": {}},
        {"labels": {"alertname": "DiskAlmostFull", "severity": "P2", "host": "app-2"}, "annotations": {}},
    ]
    assert client.post("/api/v2/alerts", json=wire).status_code in (200, 202)

    grouped = client.get("/incidents/1").text
    single = client.get("/incidents/2").text

    assert "Alerts in this incident (2)" in grouped
    assert "(opened it)" in grouped and "(absorbed by the first alert)" in grouped and "app-1 · core" in grouped
    assert "Related alert joined" in grouped
    assert "Alerts in this incident" not in single


def test_a_setting_can_switch_the_suppression_off_and_the_default_is_the_shipped_rule():
    from app.config import Settings

    assert Settings().alert_suppressions == {"AppHostSilent": ["ContainerGone"]}
    assert Settings(alert_suppressions={}).alert_suppressions == {}
