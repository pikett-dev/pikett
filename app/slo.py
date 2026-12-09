"""SLOs to vmalert rules: `slo.yml` in, burn-rate alert rules out.

An SLO is a target for one service over a window ("99.9 % of the requests of acme-api succeed over 30 days"). The
error budget is what the target leaves (0.1 %). A burn rate says how fast the budget is spent: 1 spends it exactly
over the window, 14.4 spends 2 % of a 30-day budget in one hour. The rules follow the multiwindow, multi-burn-rate
scheme of the Google SRE workbook: an alert needs the burn in a long window and in a short one, so it fires fast when
the budget goes quickly and stops firing quickly once the problem is over.

    slos:
      - service: acme-api        # the service.name of the span metrics
        target: 99.9             # percent of the requests that must succeed
        window: 30d              # 7d to 90d
        latency:                 # optional: percent of the requests that must be faster than the threshold
          threshold: 0.5         # seconds: 0.05, 0.1, 0.25, 0.5, 1, 2 or 5 (the histogram buckets)
          target: 99

Run `python -m app.slo slo.yml -o deploy/vmalert/rules.local/slo.yml` and deploy the file with the other own rules.
The default rules (`HighErrorRate`, `SlowRoute`) stay as they are; the generated alerts are added next to them.
Nothing here needs a running service, a database or a network.
"""

import argparse
import json
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

import yaml

MAX_SLOS = 50
MIN_WINDOW_DAYS, MAX_WINDOW_DAYS = 7, 90
_SERVICE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,99}")
_WINDOW = re.compile(r"(\d{1,3})d")
CALLS = "traces.span.metrics.calls"
BUCKET = "traces.span.metrics.duration_bucket"
ERRORS_ONLY = '"status.code"="STATUS_CODE_ERROR"'
# The bucket boundaries of the duration histogram in milliseconds, as deploy/app-host/alloy/config.alloy sets them
# (the connector's unit is ms). A latency threshold must be one of them, or its `le` selects no series.
BUCKETS_MS = (50, 100, 250, 500, 1000, 2000, 5000)
_BUCKET_OF = {ms / 1000: ms for ms in BUCKETS_MS}  # threshold in seconds -> its bucket; exact, no rounding


class Burn(NamedTuple):
    """One burn-rate alert: how much of the budget goes in how long, seen in a long and a short window."""

    suffix: str
    severity: str
    share: float  # of the budget
    long: str  # the window the share is spent in
    short: str  # the short window that stops the alert early once the problem is over
    hours: int  # of the long window
    hold: str  # how long the condition must hold


# 2 % of the budget in 1 hour and 5 % in 6 hours page; 10 % in 3 days is a P2.
_ALERTS = (
    Burn("Fast", "P1", 0.02, "1h", "5m", 1, "2m"),
    Burn("Slow", "P1", 0.05, "6h", "30m", 6, "5m"),
    Burn("Ticket", "P2", 0.10, "3d", "6h", 72, "15m"),
)


class SloError(ValueError):
    """The file is not a valid slo.yml; the message names the problem."""


@dataclass(frozen=True)
class Latency:
    threshold: float  # seconds
    target: float  # percent


@dataclass(frozen=True)
class Slo:
    service: str
    target: float  # percent
    window_days: int
    latency: Latency | None = None

    @property
    def budget(self) -> float:
        return (100 - self.target) / 100


def _number(value: Any, what: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not low <= value < high:
        raise SloError(f"{what} must be a number from {low} up to (not including) {high}")
    return float(value)


def parse(text: str) -> list[Slo]:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as error:
        raise SloError(f"not valid YAML: {str(error).splitlines()[0] if str(error) else 'parse error'}") from None
    if not isinstance(data, dict) or set(data) != {"slos"} or not isinstance(data["slos"], list) or not data["slos"]:
        raise SloError("the file needs a list `slos:` and nothing else on the top level")
    if len(data["slos"]) > MAX_SLOS:
        raise SloError(f"at most {MAX_SLOS} SLOs")
    slos: list[Slo] = []
    for position, item in enumerate(data["slos"], start=1):
        where = f"slo {position}"
        if not isinstance(item, dict) or not {"service", "target", "window"} <= set(item) <= {
            "service", "target", "window", "latency",
        }:  # fmt: skip
            raise SloError(f"{where}: needs service, target and window (and optionally latency), nothing else")
        service = item["service"]
        if not isinstance(service, str) or not _SERVICE.fullmatch(service):
            raise SloError(f"{where}: service must be a service.name such as acme-api")
        window = _WINDOW.fullmatch(str(item["window"]))
        if window is None or not MIN_WINDOW_DAYS <= int(window.group(1)) <= MAX_WINDOW_DAYS:
            raise SloError(f"{where}: window must be {MIN_WINDOW_DAYS}d to {MAX_WINDOW_DAYS}d, for example 30d")
        latency = None
        if "latency" in item:
            raw = item["latency"]
            if not isinstance(raw, dict) or set(raw) != {"threshold", "target"}:
                raise SloError(f"{where}: latency needs threshold (seconds) and target (percent)")
            threshold = raw["threshold"]
            if isinstance(threshold, bool) or not isinstance(threshold, int | float) or threshold not in _BUCKET_OF:
                bounds = ", ".join(_number_text(ms / 1000) for ms in BUCKETS_MS)
                raise SloError(f"{where}: latency threshold must be a bucket boundary in seconds: {bounds}")
            latency = Latency(float(threshold), _number(raw["target"], f"{where}: latency target", 90, 100))
        slos.append(Slo(service, _number(item["target"], f"{where}: target", 90, 100), int(window.group(1)), latency))
    names = [s.service for s in slos]
    if len(set(names)) != len(names):
        raise SloError("every service may have one SLO")
    return slos


def burn_rate(share: float, window_days: int, long_hours: int) -> float:
    """How many times faster than allowed the budget is spent when `share` of it goes in `long_hours` hours."""
    return share * window_days * 24 / long_hours


def selector(service: str, *extra: str) -> str:
    """The label matchers of the server spans of a service; json quoting keeps a name inside its string."""
    labels = ['"span.kind"="SPAN_KIND_SERVER"', f'"service.name"={json.dumps(service)}', *extra]
    return ", ".join(labels)


def _error_ratio(service: str, window: str) -> str:
    bad = f'sum(rate({{__name__="{CALLS}", {selector(service, ERRORS_ONLY)}}}[{window}]))'
    total = f'sum(rate({{__name__="{CALLS}", {selector(service)}}}[{window}]))'
    return f"({bad} / {total})"


def _slow_ratio(service: str, threshold: float, window: str) -> str:
    bound = "le=" + json.dumps(str(_BUCKET_OF[threshold]))  # seconds in slo.yml, milliseconds in the buckets
    fast = f'sum(rate({{__name__="{BUCKET}", {selector(service, bound)}}}[{window}]))'
    total = f'sum(rate({{__name__="{BUCKET}", {selector(service, "le=" + json.dumps("+Inf"))}}}[{window}]))'
    return f"(1 - {fast} / {total})"


def _number_text(value: float) -> str:
    return f"{value:.6g}"


def _rule(slo: Slo, sli: str, burn: Burn) -> str:
    latency = slo.latency
    rate = burn_rate(burn.share, slo.window_days, burn.hours)
    if sli == "availability":
        budget, target = slo.budget, slo.target
        long_expr, short_expr = _error_ratio(slo.service, burn.long), _error_ratio(slo.service, burn.short)
        name, what = f"SLOBurn{burn.suffix}", "failed requests"
    else:
        assert latency is not None  # noqa: S101 (only called for an SLO that has one)
        budget, target = (100 - latency.target) / 100, latency.target
        long_expr = _slow_ratio(slo.service, latency.threshold, burn.long)
        short_expr = _slow_ratio(slo.service, latency.threshold, burn.short)
        name, what = f"SLOLatencyBurn{burn.suffix}", f"requests slower than {_number_text(latency.threshold)} s"
    limit = _number_text(rate * budget)
    summary = (
        f"{slo.service}: {what} burn the {_number_text(target)} % {sli} budget {_number_text(rate)}x too fast "
        f"({_number_text(burn.share * 100)} % of {slo.window_days} days in {burn.long})"
    )
    return "\n".join(
        [
            f"      - alert: {name}",
            "        expr: |",
            f"          {long_expr} > {limit}",
            f"          and {short_expr} > {limit}",
            f"        for: {burn.hold}",
            "        labels:",
            f"          severity: {burn.severity}",
            f"          service.name: {json.dumps(slo.service)}",
            f"          sli: {sli}",
            "        annotations:",
            f"          summary: {json.dumps(summary)}",
        ]
    )


def generate(slos: Sequence[Slo]) -> str:
    """The vmalert rule file for these SLOs. The same input always gives the same text."""
    rules: list[str] = []
    for slo in slos:
        for burn in _ALERTS:
            long_days = int(burn.long[:-1]) / (24 if burn.long.endswith("h") else 1) if burn.long[-1] in "dh" else 0
            if long_days > slo.window_days:
                continue  # a window longer than the SLO window says nothing
            rules.append(_rule(slo, "availability", burn))
            if slo.latency is not None:
                rules.append(_rule(slo, "latency", burn))
    header = (
        "# Generated by `python -m app.slo` from slo.yml: do not edit, change slo.yml and generate again.\n"
        "# Burn-rate alerts (multiwindow, multi-burn-rate) next to the default rules HighErrorRate and SlowRoute.\n"
    )
    body = "\n\n".join(rules)
    return f"{header}groups:\n  - name: slo\n    interval: 60s\n    rules:\n{body}\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.slo", description="Generate vmalert burn-rate rules from slo.yml"
    )
    parser.add_argument("slo_file", type=Path)
    parser.add_argument("-o", "--output", type=Path, help="write the rules here (default: standard output)")
    args = parser.parse_args(argv)
    try:
        text = generate(parse(args.slo_file.read_text(encoding="utf-8")))
    except (SloError, OSError) as error:
        print(f"slo.yml: {error}", file=sys.stderr)
        return 2
    if args.output is None:
        sys.stdout.write(text)
    else:
        temp = args.output.with_name(f".{args.output.name}.tmp")
        temp.write_text(text, encoding="utf-8")
        temp.replace(args.output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
