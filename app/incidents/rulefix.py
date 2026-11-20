"""A ready change for a noisy alert rule: its `for:` raised to the value the alarm review suggests.

Pure text work on a vmalert rule file, so comments and layout stay as they are. The result is a unified diff that
`patch` applies to the file it was made from (checked in tests/test_rulefix.py with the shipped rules).
"""

import difflib
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

_ALERT = re.compile(r"^(?P<indent>\s*)- alert:\s*(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*(#.*)?$")
_FOR = re.compile(r"^(?P<lead>\s*for:\s*)(?P<value>\S+)(?P<rest>.*)$")
_DURATION = re.compile(r"(\d+)(s|m|h|d)")
_UNIT_MINUTES = {"s": 1 / 60, "m": 1, "h": 60, "d": 1440}
MAX_FILE_BYTES = 200_000


def duration_minutes(text: str) -> float | None:
    """`5m`, `90s`, `1h30m` as minutes; None for anything else (a template, an empty value)."""
    parts = _DURATION.findall(text)
    if not parts or "".join(n + u for n, u in parts) != text:
        return None
    return sum(int(n) * _UNIT_MINUTES[u] for n, u in parts)


def _block(lines: list[str], alertname: str) -> tuple[int, int, int] | None:
    """(first line, line after the last, indent) of the rule `alertname`; None when it is not there exactly once."""
    found: list[tuple[int, int]] = []
    for number, line in enumerate(lines):
        match = _ALERT.match(line)
        if match and match["name"] == alertname:
            found.append((number, len(match["indent"])))
    if len(found) != 1:
        return None
    start, indent = found[0]
    end = len(lines)
    for number in range(start + 1, len(lines)):
        line = lines[number]
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        here = len(line) - len(line.lstrip())
        if here < indent or (here == indent and line.lstrip().startswith("- ")):
            end = number
            break
    while end > start + 1 and not lines[end - 1].strip():
        end -= 1  # blank lines between rules belong to neither
    return start, end, indent


def current_for(text: str, alertname: str) -> float | None:
    """The `for:` of the rule in minutes; 0 when it has none; None when the rule is not in the file exactly once."""
    lines = text.splitlines()
    block = _block(lines, alertname)
    if block is None:
        return None
    start, end, _ = block
    for line in lines[start + 1 : end]:
        match = _FOR.match(line)
        if match:
            return duration_minutes(match["value"])
    return 0.0


def set_for(text: str, alertname: str, minutes: int) -> str | None:
    """The file with `for: <minutes>m` on that rule (added before `labels:` when it has none). None when the rule is
    not in the file exactly once, or its current `for:` is not a plain duration."""
    lines = text.splitlines(keepends=True)
    block = _block([line.rstrip("\n") for line in lines], alertname)
    if block is None:
        return None
    start, end, indent = block
    key_indent = " " * (indent + 2)
    for number in range(start + 1, end):
        match = _FOR.match(lines[number].rstrip("\n"))
        if match:
            if duration_minutes(match["value"]) is None:
                return None
            ending = "\n" if lines[number].endswith("\n") else ""
            lines[number] = f"{match['lead']}{minutes}m{match['rest']}{ending}"
            return "".join(lines)
    for number in range(start + 1, end):  # no `for:` yet: it goes before `labels:`, or at the end of the rule
        if lines[number].startswith(f"{key_indent}labels:"):
            lines.insert(number, f"{key_indent}for: {minutes}m\n")
            return "".join(lines)
    if lines[end - 1].endswith("\n"):
        lines.insert(end, f"{key_indent}for: {minutes}m\n")
        return "".join(lines)
    return None


def unified_diff(path: str, old: str, new: str) -> str:
    """The change as `patch -p1` wants it, for the file at `path` (relative to the repository)."""
    return "".join(
        difflib.unified_diff(
            old.splitlines(keepends=True), new.splitlines(keepends=True), f"a/{path}", f"b/{path}", n=3
        )
    )


@dataclass(frozen=True)
class RuleRef:
    file: str  # the file name, for example apps.yml
    text: str


class RuleFiles:
    """The rule files vmalert runs right now (the shipped ones and the installation's own, merged by the deploy)."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory

    def _files(self) -> Iterator[Path]:
        try:
            yield from sorted(self._directory.glob("*.yml"))
        except OSError:
            return

    def locate(self, alertname: str) -> RuleRef | None:
        """The file that holds this alert rule, when it is in exactly one file exactly once."""
        found: list[RuleRef] = []
        for path in self._files():
            try:
                if path.stat().st_size > MAX_FILE_BYTES:
                    continue
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if current_for(text, alertname) is not None:
                found.append(RuleRef(path.name, text))
        return found[0] if len(found) == 1 else None
