"""The on-call duty as an iCalendar file, for a calendar app. Names only: no Slack IDs and no ntfy topics.

Weeks start on Monday 00:00 local time, so a week is 167 or 169 hours long across a clock change; the events are
written in UTC (`Z`), which every calendar app converts to the viewer's time zone. Covers split a week: the person who
covers has the event for the covered range.
"""

import hashlib
from datetime import UTC, datetime, time, timedelta

from app.i18n import Locale
from app.oncall import OnCall


def _week_starts(oncall: OnCall, locale: Locale, now: datetime, weeks: int) -> list[datetime]:
    local = now.astimezone(locale.tz).date()
    monday = local - timedelta(days=local.weekday())
    return [
        datetime.combine(monday + timedelta(weeks=n), time.min, tzinfo=locale.tz).astimezone(UTC)
        for n in range(weeks + 1)
    ]


def segments(oncall: OnCall, locale: Locale, now: datetime, weeks: int) -> list[tuple[str, datetime, datetime]]:
    """(name, start, end) of who is first line, from the start of this week for `weeks` weeks; the same person
    in two neighbouring ranges is one range."""
    edges = set(_week_starts(oncall, locale, now, weeks))
    first, last = min(edges), max(edges)
    for cover in oncall.covers():
        for edge in (cover.starts_at, cover.ends_at):
            if first < edge < last:
                edges.add(edge)
    ordered = sorted(edges)
    found: list[tuple[str, datetime, datetime]] = []
    for start, end in zip(ordered, ordered[1:], strict=False):
        person = oncall.primary(start)
        if person is None:
            continue
        if found and found[-1][0] == person.name and found[-1][2] == start:
            found[-1] = (person.name, found[-1][1], end)
        else:
            found.append((person.name, start, end))
    return found


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace(";", r"\;").replace(",", "\\,").replace("\n", "\\n")


def _fold(line: str) -> list[str]:
    """RFC 5545: a line is at most 75 octets; a longer one continues on the next line after one space."""
    parts: list[str] = []
    current = ""
    for char in line:
        limit = 75 if not parts else 74  # a continuation starts with a space
        if len((current + char).encode()) > limit:
            parts.append(current)
            current = char
        else:
            current += char
    parts.append(current)
    return [parts[0], *(" " + part for part in parts[1:])]


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def build_ics(oncall: OnCall, locale: Locale, now: datetime, *, weeks: int = 12) -> str:
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Pikett//On call//EN",
        "CALSCALE:GREGORIAN",
        f"X-WR-CALNAME:{_escape(locale.t('oncall.ics_name'))}",
    ]
    for name, start, end in segments(oncall, locale, now, weeks):
        uid = hashlib.sha256(f"{name}|{_stamp(start)}".encode()).hexdigest()[:24]
        lines += [
            "BEGIN:VEVENT",
            f"UID:{uid}@pikett",
            f"DTSTAMP:{_stamp(now)}",
            f"DTSTART:{_stamp(start)}",
            f"DTEND:{_stamp(end)}",
            f"SUMMARY:{_escape(locale.t('oncall.ics_event', name=name))}",
            "TRANSP:TRANSPARENT",
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return "\r\n".join(part for line in lines for part in _fold(line)) + "\r\n"
