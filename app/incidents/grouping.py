"""Which open incident a new alert belongs to. Fixed, explainable rules, no model, no I/O.

Rules, in this order (see `choose`):
1. A suppression rule: an open incident whose lead alert is `AppHostSilent` on `app-1` absorbs `ContainerGone` on
   `app-1` for as long as that incident is open (the containers are gone because the host is).
2. The same host within 5 minutes of the start of the incident: the alerts of one outage arrive within a few
   evaluation rounds. The window counts from the start of the incident, never from its last renewal: vmalert renews
   every open alert every minute, so an incident that has been open for days must not swallow new alerts.

Only alerts with a `host` label are grouped (an alert without one, like a service-wide error rate, never is), and
never the ones the ops service raises itself (`origin=ops`) or the pipeline alert: those are resolved by their
scope and title (app/security/signals.py) and have to stay separate.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.incidents.memory import INTERNAL_ORIGIN

GROUP_WINDOW = timedelta(minutes=5)
HOST_LABEL = "host"  # `instance` is not used: for a database exporter it names the database, not the server
# Lead alertname -> the alertnames it absorbs on the same host.
DEFAULT_SUPPRESSIONS: dict[str, tuple[str, ...]] = {"AppHostSilent": ("ContainerGone",)}
_RANK = {"P1": 0, "P2": 1, "P3": 2}


def host_of(labels: Mapping[str, str]) -> str | None:
    return labels.get(HOST_LABEL) or None


def groupable(labels: Mapping[str, str], pipeline_alert: str) -> bool:
    """Whether an alert may join an incident, or be joined: it names a host and is a vmalert alert."""
    if INTERNAL_ORIGIN.items() <= labels.items() or labels.get("alertname") == pipeline_alert:
        return False
    return host_of(labels) is not None


def worst(a: str, b: str) -> str:
    """The more severe of two severities (P1 before P2 before P3)."""
    return a if _RANK.get(a, 9) <= _RANK.get(b, 9) else b


@dataclass(frozen=True)
class OpenIncident:
    """What the decision needs to know of an open incident that has the same host."""

    id: int
    lead: str  # alertname of the alert that opened it
    started_at: datetime


@dataclass(frozen=True)
class Placement:
    incident_id: int
    absorbed: bool  # a suppression rule, not just the time window


def choose(
    alertname: str,
    candidates: list[OpenIncident],
    suppressions: Mapping[str, tuple[str, ...]],
    now: datetime,
) -> Placement | None:
    """The incident an alert with this name joins, or None when it opens its own. `candidates` are the open
    incidents on the same host, oldest first."""
    for incident in candidates:
        if alertname in suppressions.get(incident.lead, ()):
            return Placement(incident.id, absorbed=True)
    for incident in candidates:
        if now - incident.started_at <= GROUP_WINDOW:
            return Placement(incident.id, absorbed=False)
    return None
