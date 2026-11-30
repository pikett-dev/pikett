"""What is known about one server: the newest collector reports, the runner heartbeat, disk and RAM.

Everything is read from what Pikett already has. A part without data stays `None`, and the page says that nothing was
reported instead of showing a healthy zero.
"""

import asyncio
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, tzinfo
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.ports import MetricSource
from app.models import HostReport, RebootRequest, RunnerHeartbeat
from app.security import hostreports, intrusion, lynis, patches
from app.security.images import IMAGES_STATE
from app.security.state import load_state
from app.web.metric_values import instant_values

log = logging.getLogger(__name__)
SHOWN_LOGINS = 10
SHOWN_OUTDATED = 15
_REAL_FS = 'fstype!~"tmpfs|overlay|squashfs|ramfs"'


@dataclass(frozen=True)
class Patches:
    at: datetime
    error: str | None
    ran_at: datetime | None
    packages: int
    errors: int
    reboot_required: bool
    reboot_packages: list[str]
    restart_pending: list[str]


@dataclass(frozen=True)
class Images:
    at: datetime | None
    error: str | None
    total: int
    outdated: list[str]


@dataclass(frozen=True)
class Lynis:
    at: datetime
    error: str | None
    score: int | None
    warnings: int


@dataclass(frozen=True)
class Logins:
    at: datetime
    error: str | None
    recent: list[intrusion.Login]  # newest first


@dataclass(frozen=True)
class ServerFacts:
    patches: Patches | None
    reboot_planned: datetime | None
    images: Images | None
    lynis: Lynis | None
    logins: Logins | None
    runner: RunnerHeartbeat | None
    unreadable: tuple[str, ...] = ()  # report kinds that could not be read

    @property
    def empty(self) -> bool:
        return not any((self.patches, self.images, self.lynis, self.logins, self.runner, self.unreadable))


def _patches(report: HostReport, tz: tzinfo) -> Patches:
    data = report.data
    run = patches.parse_run(str(data.get("log", "")), tz)
    return Patches(
        at=report.collected_at,
        error=hostreports.error_of(data),
        ran_at=run.started_at,
        packages=len(run.packages),
        errors=len(run.errors),
        reboot_required=bool(data.get("reboot_required")),
        reboot_packages=[str(p) for p in data.get("reboot_packages") or []],
        restart_pending=patches.pending_services(str(data.get("needrestart", ""))),
    )


def _images(state: dict[str, Any]) -> Images:
    images = state.get("images") or []
    seen = state.get("seen_at")
    return Images(
        at=datetime.fromisoformat(seen) if seen else None,
        error=state.get("error"),
        total=len(images),
        outdated=[str(i.get("image", "")) for i in images if i.get("status") == "outdated"][:SHOWN_OUTDATED],
    )


def _lynis(report: HostReport) -> Lynis:
    result = lynis.parse_report(str(report.data.get("report", "")))
    return Lynis(report.collected_at, hostreports.error_of(report.data), result.score, len(result.warnings))


def _logins(host: str, report: HostReport) -> Logins:
    found = sorted(intrusion.parse_logins(host, report.data), key=lambda login: login.at, reverse=True)
    return Logins(report.collected_at, hostreports.error_of(report.data), found[:SHOWN_LOGINS])


def _read[T](kind: str, unreadable: list[str], parse: Callable[[], T]) -> T | None:
    """One section of the page. A report is input from another machine: what cannot be read is named, not fatal."""
    try:
        return parse()
    except Exception:
        log.warning("could not read the %s report for the server page", kind, exc_info=True)
        unreadable.append(kind)
        return None


async def load(session: AsyncSession, host: str, tz: tzinfo) -> ServerFacts:
    reports = await hostreports.latest_of_host(session, host, (patches.KIND, lynis.KIND, intrusion.SSH))
    images = await load_state(session, IMAGES_STATE)
    planned = await session.scalar(
        select(RebootRequest.scheduled_for)
        .where(RebootRequest.host == host, RebootRequest.status == "approved", RebootRequest.done_at.is_(None))
        .order_by(RebootRequest.id.desc())
        .limit(1)
    )
    unreadable: list[str] = []

    def of_report[T](kind: str, parse: Callable[[HostReport], T]) -> T | None:
        report = reports.get(kind)
        return _read(kind, unreadable, lambda: parse(report)) if report else None

    def of_images() -> Images | None:
        state = (images.data.get("hosts") or {}).get(host) if images else None
        return _images(state) if state else None

    return ServerFacts(
        patches=of_report(patches.KIND, lambda report: _patches(report, tz)),
        reboot_planned=planned,
        images=_read("images", unreadable, of_images),
        lynis=of_report(lynis.KIND, _lynis),
        logins=of_report(intrusion.SSH, lambda report: _logins(host, report)),
        runner=await session.get(RunnerHeartbeat, host),
        unreadable=tuple(unreadable),
    )


@dataclass(frozen=True)
class Resources:
    disks: list[tuple[str, float]]  # (mount point, used share 0..1)
    ram: float | None


async def resources(metrics: MetricSource | None, host: str, now: datetime) -> Resources | None:
    """Disk and RAM use now, or None when the metric source has nothing or does not answer."""
    # The name comes from the URL and goes into a query: only what a collector may call a server gets in.
    if metrics is None or not re.fullmatch(hostreports.HOST_PATTERN, host):
        return None
    where = f'{{host="{host}",{_REAL_FS}}}'
    disk = f"1 - node_filesystem_avail_bytes{where} / node_filesystem_size_bytes{where}"
    ram = f'1 - node_memory_MemAvailable_bytes{{host="{host}"}} / node_memory_MemTotal_bytes{{host="{host}"}}'
    disks, memory = await asyncio.gather(instant_values(metrics, disk, now), instant_values(metrics, ram, now))
    if not disks and not memory:
        return None
    mounts = sorted((labels.get("mountpoint", "/"), value) for labels, value in disks or [])
    return Resources(mounts, memory[0][1] if memory else None)
