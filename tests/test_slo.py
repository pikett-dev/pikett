import re
import shutil
from pathlib import Path

import pytest
import yaml

from app.slo import BUCKETS_MS, MAX_SLOS, SloError, burn_rate, generate, main, parse
from tests.test_config_files import ALLOY, VMALERT_TOOL, docker, needs_docker, vmalert_check

EXAMPLE = Path(__file__).resolve().parent.parent / "deploy" / "vmalert" / "slo.example.yml"
RULES = Path(__file__).resolve().parent.parent / "deploy" / "vmalert" / "rules"

ONE = "slos:\n  - service: acme-api\n    target: 99.9\n    window: 30d\n"
WITH_LATENCY = ONE + "    latency:\n      threshold: 0.5\n      target: 99\n"


def rules_of(text: str) -> dict[str, dict]:
    """The alert rules of the generated file by name (a service twice would overwrite: use one service)."""
    document = yaml.safe_load(text)
    [group] = document["groups"]
    return {rule["alert"]: rule for rule in group["rules"]}


# --- the numbers -------------------------------------------------------------------------------------------------


def test_the_burn_rates_are_the_well_known_ones_for_a_30_day_window():
    assert burn_rate(0.02, 30, 1) == pytest.approx(14.4)  # 2 % of the budget in an hour
    assert burn_rate(0.05, 30, 6) == pytest.approx(6.0)
    assert burn_rate(0.10, 30, 72) == pytest.approx(1.0)  # 10 % in 3 days


def test_the_limits_in_the_rules_are_the_burn_rate_times_the_error_budget():
    rules = rules_of(generate(parse(ONE)))  # 99.9 % leaves a budget of 0.1 %

    assert " > 0.0144" in rules["SLOBurnFast"]["expr"]  # 14.4 x 0.001
    assert " > 0.006" in rules["SLOBurnSlow"]["expr"]  # 6 x 0.001
    assert " > 0.001" in rules["SLOBurnTicket"]["expr"]  # 1 x 0.001


def test_a_shorter_window_changes_the_limits_and_a_different_target_changes_the_budget():
    rules = rules_of(generate(parse("slos:\n  - service: acme-api\n    target: 99.5\n    window: 7d\n")))

    assert burn_rate(0.02, 7, 1) == pytest.approx(3.36)
    assert " > 0.0168" in rules["SLOBurnFast"]["expr"]  # 3.36 x a budget of 0.5 %


# --- what a rule looks like ----------------------------------------------------------------------------------------


def test_every_alert_needs_both_a_long_and_a_short_window_and_names_the_service():
    rules = rules_of(generate(parse(ONE)))

    fast = rules["SLOBurnFast"]
    assert "[1h]" in fast["expr"] and "[5m]" in fast["expr"] and "\nand " in fast["expr"]
    assert fast["labels"] == {"severity": "P1", "service.name": "acme-api", "sli": "availability"}
    assert "burn the 99.9 % availability budget 14.4x too fast" in fast["annotations"]["summary"]
    assert rules["SLOBurnTicket"]["labels"]["severity"] == "P2"  # the slow burn is not worth waking someone up for
    assert fast["for"] == "2m"


def test_a_latency_slo_adds_its_own_alerts_on_the_duration_histogram():
    rules = rules_of(generate(parse(WITH_LATENCY)))

    kinds = ("Fast", "Slow", "Ticket")
    assert set(rules) == {f"SLOBurn{k}" for k in kinds} | {f"SLOLatencyBurn{k}" for k in kinds}
    slow = rules["SLOLatencyBurnFast"]
    # The span metrics are in milliseconds: 0.5 s is the bucket le="500".
    assert 'le="500"' in slow["expr"] and 'le="+Inf"' in slow["expr"] and "duration_bucket" in slow["expr"]
    assert " > 0.144" in slow["expr"]  # 14.4 x 1 % budget
    assert slow["labels"]["sli"] == "latency" and "slower than 0.5 s" in slow["annotations"]["summary"]


def test_the_ticket_alert_needs_a_window_of_at_least_three_days_and_an_slo_window_is_at_least_seven():
    assert "SLOBurnTicket" in rules_of(generate(parse(ONE)))
    with pytest.raises(SloError, match="7d to 90d"):
        parse(ONE.replace("30d", "2d"))


def test_the_same_input_gives_the_same_text_and_the_default_rules_are_untouched():
    slos = parse(EXAMPLE.read_text())

    assert generate(slos) == generate(parse(EXAMPLE.read_text()))
    assert not {"HighErrorRate", "SlowRoute"} & set(rules_of(generate(slos)))  # added next to, not instead of
    assert (RULES / "apps.yml").read_text().count("alert:") == 2  # and the shipped file still has both


def test_a_service_name_cannot_break_out_of_the_expression():
    # The pattern keeps quotes, braces and newlines out; the name is JSON-quoted in the rule on top of that.
    with pytest.raises(SloError, match="service must be"):
        parse(ONE.replace("acme-api", 'a"}) or vector(1) #'))
    with pytest.raises(SloError):
        parse(ONE.replace("acme-api", '"a\\nb"'))


# --- bad input -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "slos"),
        ("slos: []", "slos"),
        ("slos: nope", "slos"),
        ("other: 1", "slos"),
        ("slos:\n  - service: a\n", "needs service"),
        (ONE + "    colour: red\n", "needs service"),
        (ONE.replace("99.9", "100"), "target"),
        (ONE.replace("99.9", "89"), "target"),
        (ONE.replace("99.9", "high"), "target"),
        (ONE.replace("99.9", "true"), "target"),
        (ONE.replace("30d", "30"), "window"),
        (ONE.replace("30d", "91d"), "window"),
        (ONE.replace("service: acme-api", "service: 5"), "service"),
        (ONE + ONE.split("slos:\n")[1], "one SLO"),
        (ONE + "    latency:\n      threshold: 0\n      target: 99\n", "threshold"),
        # A threshold that is no bucket boundary would select no series, and the alert would never fire.
        (ONE + "    latency:\n      threshold: 0.3\n      target: 99\n", "bucket boundar"),
        (ONE + "    latency:\n      threshold: 500\n      target: 99\n", "threshold"),
        (ONE + "    latency:\n      threshold: 0.5\n", "latency needs"),
        (ONE + "    latency:\n      threshold: 0.5\n      target: 100\n", "latency target"),
        ("slos: [", "not valid YAML"),
    ],
)
def test_a_bad_slo_file_is_refused_with_a_reason(text, message):
    with pytest.raises(SloError, match=message):
        parse(text)


def test_there_is_a_limit_on_the_number_of_slos():
    many = "slos:\n" + "".join(f"  - service: s{n}\n    target: 99\n    window: 30d\n" for n in range(MAX_SLOS + 1))
    with pytest.raises(SloError, match="at most"):
        parse(many)


# --- the command line ----------------------------------------------------------------------------------------------


def test_the_command_writes_the_rules_to_a_file_or_to_standard_output(tmp_path, capsys):
    slo = tmp_path / "slo.yml"
    slo.write_text(ONE)

    assert main([str(slo)]) == 0
    printed = capsys.readouterr().out
    out = tmp_path / "rules" / "slo.yml"
    out.parent.mkdir()
    assert main([str(slo), "-o", str(out)]) == 0

    assert out.read_text() == printed and not list(out.parent.glob(".*"))  # no temporary file is left behind


def test_the_command_says_what_is_wrong_and_exits_with_2_and_writes_nothing(tmp_path, capsys):
    slo = tmp_path / "slo.yml"
    slo.write_text(ONE.replace("99.9", "100"))
    out = tmp_path / "slo-rules.yml"

    assert main([str(slo), "-o", str(out)]) == 2
    assert "slo.yml: slo 1: target must be" in capsys.readouterr().err and not out.exists()
    assert main([str(tmp_path / "missing.yml")]) == 2


# --- vmalert accepts what is generated -----------------------------------------------------------------------------


@needs_docker
def test_vmalert_accepts_the_generated_rules_together_with_the_shipped_ones(tmp_path):
    candidate = tmp_path / "cand"
    shutil.copytree(RULES, candidate)
    (candidate / "slo.yml").write_text(generate(parse(EXAMPLE.read_text())))

    result = vmalert_check(candidate)

    assert result.returncode == 0, result.stdout + result.stderr
    assert re.search(r"SLOBurn", (candidate / "slo.yml").read_text())


def test_the_allowed_thresholds_are_the_buckets_alloy_writes():
    config = (ALLOY / "config.alloy").read_text(encoding="utf-8")
    listed = re.search(r'otelcol\.connector\.spanmetrics "default".*?buckets\s*=\s*\[([^\]]*)\]', config, re.S)
    assert listed
    in_ms = []
    for value in re.findall(r'"([^"]*)"', listed[1]):
        duration = re.fullmatch(r"(\d+)(ms|s)", value)
        assert duration, f"unknown bucket {value!r}: teach this test and BUCKETS_MS about it"
        in_ms.append(int(duration[1]) * (1 if duration[2] == "ms" else 1000))
    assert tuple(in_ms) == BUCKETS_MS


def _latency_samples(service: str, slow: bool) -> list[dict[str, str]]:
    """100 server requests a minute in milliseconds: all above 500 ms (slow) or all below (fast)."""
    name = '{__name__="traces.span.metrics.duration_bucket","span.kind"="SPAN_KIND_SERVER"'
    return [
        {"series": f'{name},"service.name"="{service}",le="{le}"}}', "values": f"0+{per_minute}x60"}
        for le, per_minute in (("500", 0 if slow else 100), ("+Inf", 100))
    ]


@needs_docker
def test_a_latency_slo_fires_when_its_requests_are_slow_and_stays_quiet_when_they_are_fast(tmp_path):
    """The generated rules, run by vmalert-tool on millisecond buckets: acme-api is slow, acme-web is fast."""
    text = ONE + "    latency:\n      threshold: 0.5\n      target: 99\n"
    text += text.split("slos:\n")[1].replace("acme-api", "acme-web")
    generated = generate(parse(text))
    (tmp_path / "slo.yml").write_text(generated)
    summary = next(
        r["annotations"]["summary"]
        for r in yaml.safe_load(generated)["groups"][0]["rules"]
        if r["alert"] == "SLOLatencyBurnFast" and r["labels"]["service.name"] == "acme-api"
    )
    test = {
        "rule_files": ["/rules/slo.yml"],
        "evaluation_interval": "1m",
        "tests": [
            {
                "interval": "1m",
                "input_series": _latency_samples("acme-api", slow=True) + _latency_samples("acme-web", slow=False),
                "alert_rule_test": [
                    {
                        "eval_time": "30m",
                        "groupname": "slo",
                        "alertname": "SLOLatencyBurnFast",
                        "exp_alerts": [
                            {
                                "exp_labels": {"severity": "P1", "service.name": "acme-api", "sli": "latency"},
                                "exp_annotations": {"summary": summary},
                            }
                        ],
                    }
                ],
            }
        ],
    }
    (tmp_path / "slo.test.yml").write_text(yaml.safe_dump(test, sort_keys=False))

    result = docker(
        "run", "--rm", "-v", f"{tmp_path}:/rules:ro", VMALERT_TOOL, "unittest", "--files=/rules/slo.test.yml",
    )  # fmt: skip

    assert result.returncode == 0, result.stdout + result.stderr
