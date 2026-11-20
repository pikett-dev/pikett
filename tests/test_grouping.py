from datetime import UTC, datetime, timedelta

import pytest

from app.incidents import grouping
from app.incidents.grouping import GROUP_WINDOW, OpenIncident, Placement, choose

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
SUPPRESS = {"AppHostSilent": ("ContainerGone",)}


def open_incident(id=1, lead="DiskAlmostFull", age=timedelta(minutes=1)) -> OpenIncident:
    return OpenIncident(id, lead, NOW - age)


def test_an_alert_on_the_same_host_within_the_window_joins_the_incident():
    assert choose("LowMemory", [open_incident()], SUPPRESS, NOW) == Placement(1, absorbed=False)


def test_the_window_counts_from_the_start_of_the_incident_not_from_its_last_renewal():
    # An incident that has been open for hours is renewed every minute by vmalert; it must not swallow new alerts.
    assert choose("LowMemory", [open_incident(age=GROUP_WINDOW + timedelta(seconds=1))], SUPPRESS, NOW) is None
    assert choose("LowMemory", [open_incident(age=GROUP_WINDOW)], SUPPRESS, NOW) is not None  # the edge is inside


def test_a_suppression_rule_absorbs_the_alert_for_as_long_as_the_incident_is_open():
    old = open_incident(lead="AppHostSilent", age=timedelta(hours=5))
    assert choose("ContainerGone", [old], SUPPRESS, NOW) == Placement(1, absorbed=True)
    assert choose("LowMemory", [old], SUPPRESS, NOW) is None  # only the listed alerts, not everything on the host


def test_a_suppression_rule_wins_over_an_older_incident_in_the_window():
    candidates = [open_incident(1, "DiskAlmostFull"), open_incident(2, "AppHostSilent")]
    assert choose("ContainerGone", candidates, SUPPRESS, NOW) == Placement(2, absorbed=True)


def test_no_open_incident_on_the_host_means_a_new_incident():
    assert choose("LowMemory", [], SUPPRESS, NOW) is None


@pytest.mark.parametrize(
    ("labels", "expected"),
    [
        ({"alertname": "LowMemory", "host": "app-1"}, True),
        ({"alertname": "HighErrorRate", "service.name": "core"}, False),  # no host: never grouped
        ({"alertname": "PostgresDown", "instance": "db-1:9187"}, False),  # `instance` is not a host
        ({"alertname": "PatchesPending", "host": "app-1", "origin": "ops"}, False),  # raised by the ops service
        ({"alertname": "AlertingPipelineSilent", "host": "app-1"}, False),
        ({"alertname": "LowMemory", "host": ""}, False),
    ],
)
def test_which_alerts_may_be_grouped(labels, expected):
    assert grouping.groupable(labels, "AlertingPipelineSilent") is expected


def test_the_more_severe_severity_wins():
    assert (
        grouping.worst("P2", "P1") == "P1" and grouping.worst("P3", "P2") == "P2" and grouping.worst("P1", "P3") == "P1"
    )
