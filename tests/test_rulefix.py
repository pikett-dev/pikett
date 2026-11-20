import html
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
import yaml

from app.incidents import review
from app.incidents.review import review_lines
from app.incidents.rulefix import RuleFiles, current_for, duration_minutes, set_for, unified_diff
from app.jobs import Jobs
from app.models import ActionJob  # noqa: F401  (imported for the metadata of the shared database)
from tests.fakes import EN
from tests.test_alarm_review import alert, blip
from tests.test_config_files import needs_docker, vmalert_check

RULES = Path(__file__).resolve().parent.parent / "deploy" / "vmalert" / "rules"
SHIPPED = {path.name: path.read_text() for path in sorted(RULES.glob("*.yml"))}

TWO = """groups:
  - name: g
    rules:
      # the first one waits
      - alert: First
        expr: up == 0
        for: 5m  # five minutes
        labels:
          severity: P2

      - alert: Second
        expr: up == 1
        for: 10m
        labels:
          severity: P1
"""


# --- durations ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "minutes"),
    [("5m", 5), ("90s", 1.5), ("1h", 60), ("1h30m", 90), ("2d", 2880), ("0m", 0)],
)
def test_durations_in_minutes(text, minutes):
    assert duration_minutes(text) == minutes


@pytest.mark.parametrize("text", ["", "m", "5", "5x", '"5m"', "{{ $v }}", "5m 3", "-5m", "1.5h"])
def test_anything_that_is_not_a_plain_duration_is_none(text):
    assert duration_minutes(text) is None


# --- changing one rule --------------------------------------------------------


def test_the_for_of_one_rule_changes_and_nothing_else_does():
    new = set_for(TWO, "First", 9)

    assert new is not None
    assert new.replace("for: 9m  # five minutes", "for: 5m  # five minutes") == TWO  # the comment on the line stays
    assert current_for(new, "First") == 9 and current_for(new, "Second") == 10  # the neighbour is untouched


def test_a_rule_without_for_gets_one_before_its_labels():
    text = TWO.replace("        for: 10m\n", "")

    new = set_for(text, "Second", 7)

    assert new is not None and "        for: 7m\n        labels:\n          severity: P1" in new
    assert current_for(text, "Second") == 0 and current_for(new, "Second") == 7


def test_a_rule_without_for_and_labels_gets_it_at_the_end_of_the_rule():
    text = "groups:\n  - name: g\n    rules:\n      - alert: Bare\n        expr: up == 0\n"

    assert set_for(text, "Bare", 5) == text + "        for: 5m\n"


@pytest.mark.parametrize(
    "alert_name",
    ["Missing", "Fir", "first", ""],
)
def test_a_rule_that_is_not_in_the_file_is_none(alert_name):
    assert current_for(TWO, alert_name) is None and set_for(TWO, alert_name, 9) is None


def test_a_rule_that_appears_twice_or_has_a_template_for_is_left_alone():
    assert set_for(TWO + TWO.replace("groups:\n", ""), "First", 9) is None  # which one?
    assert set_for(TWO.replace("for: 5m", 'for: "{{ $x }}"'), "First", 9) is None


def test_the_diff_has_the_paths_patch_p1_wants_and_nothing_for_an_unchanged_file():
    new = set_for(TWO, "First", 9)

    diff = unified_diff("deploy/vmalert/rules.local/x.yml", TWO, new)

    assert diff.startswith("--- a/deploy/vmalert/rules.local/x.yml\n+++ b/deploy/vmalert/rules.local/x.yml\n")
    assert "-        for: 5m  # five minutes\n+        for: 9m  # five minutes\n" in diff
    assert unified_diff("p", TWO, TWO) == ""


# --- the diff applies to the shipped rules ------------------------------------


def apply(tmp_path: Path, name: str, diff: str) -> str:
    """Put the shipped file where an installation keeps its own, and apply the diff there as the report says."""
    target = tmp_path / "deploy" / "vmalert" / "rules.local"
    target.mkdir(parents=True)
    shutil.copy(RULES / name, target / name)
    (tmp_path / "change.diff").write_text(diff)
    done = subprocess.run(  # noqa: S603
        ["patch", "-p1", "--no-backup-if-mismatch", "-i", "change.diff"],  # noqa: S607
        cwd=tmp_path, capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert done.returncode == 0, done.stdout + done.stderr
    return (target / name).read_text()


def shipped_alerts() -> list[tuple[str, str]]:
    found = []
    for name, text in SHIPPED.items():
        for group in yaml.safe_load(text)["groups"]:
            found += [(name, rule["alert"]) for rule in group["rules"] if "alert" in rule]
    return found


@pytest.mark.skipif(shutil.which("patch") is None, reason="needs patch")
@pytest.mark.parametrize(("file", "alert_name"), shipped_alerts())
def test_the_diff_for_every_shipped_rule_applies_cleanly_and_leaves_valid_yaml(tmp_path, file, alert_name):
    old = SHIPPED[file]
    new = set_for(old, alert_name, 17)
    assert new is not None and current_for(new, alert_name) == 17

    patched = apply(tmp_path, file, unified_diff(f"deploy/vmalert/rules.local/{file}", old, new))

    assert patched == new  # exactly what was meant
    rules = {r["alert"]: r for g in yaml.safe_load(patched)["groups"] for r in g["rules"] if "alert" in r}
    assert rules[alert_name]["for"] == "17m"
    before = {r["alert"]: r for g in yaml.safe_load(old)["groups"] for r in g["rules"] if "alert" in r}
    assert {k: v for k, v in before.items() if k != alert_name} == {k: v for k, v in rules.items() if k != alert_name}


@needs_docker
def test_vmalert_accepts_a_rule_file_after_the_change(tmp_path):
    candidate = tmp_path / "cand"
    shutil.copytree(RULES, candidate)
    (candidate / "apps.yml").write_text(set_for(SHIPPED["apps.yml"], "SlowRoute", 15))

    assert vmalert_check(candidate).returncode == 0


# --- finding the file ---------------------------------------------------------


def test_the_file_of_a_rule_is_found_when_it_is_in_exactly_one_file(tmp_path):
    (tmp_path / "a.yml").write_text(TWO)
    (tmp_path / "b.yml").write_text(TWO.replace("First", "Third").replace("Second", "Fourth"))
    files = RuleFiles(tmp_path)

    assert files.locate("First").file == "a.yml" and files.locate("Fourth").file == "b.yml"
    assert files.locate("Nothing") is None
    (tmp_path / "b.yml").write_text(TWO)  # now First is in two files: which one would be changed?
    assert files.locate("First") is None


def test_a_missing_directory_an_unreadable_file_and_a_huge_file_find_nothing(tmp_path):
    assert RuleFiles(tmp_path / "nowhere").locate("First") is None
    (tmp_path / "bad.yml").write_bytes(b"\xff\xfe not utf-8")
    (tmp_path / "huge.yml").write_text(TWO + "# " + "x" * 300_000)
    assert RuleFiles(tmp_path).locate("First") is None


# --- in the weekly report -----------------------------------------------------


@pytest.fixture
def own_rules(tmp_path) -> Path:
    shutil.copytree(RULES, tmp_path / "live")
    return tmp_path / "live"


async def flap(service, clock, name, minutes=3, times=3):
    for _ in range(times):
        await blip(service, clock, name, minutes)


async def test_every_candidate_comes_with_a_ready_diff_that_applies(service, sessions, clock, own_rules, tmp_path):
    (own_rules / "apps.yml").write_text(SHIPPED["apps.yml"].replace("for: 10m", "for: 1m"))  # an own, quicker rule
    await flap(service, clock, "SlowRoute")

    lines = await review_lines(EN, sessions, clock.now, RuleFiles(own_rules))
    text = "\n".join(lines)

    assert "• SlowRoute: for: usually set it to at least 5 min" in text
    assert "Change for `deploy/vmalert/rules.local/apps.yml`" in text and "patch -p1 < change.diff" in text
    slack_body = text.split("```\n")[1]
    assert "&gt;" in slack_body and ">" not in slack_body.replace("&gt;", "")  # Slack reads < and > as markup: entities
    body = html.unescape(slack_body)  # what a person gets when they copy it out of Slack
    assert body.startswith("--- a/deploy/vmalert/rules.local/apps.yml\n+++ b/deploy/vmalert/rules.local/apps.yml\n")
    assert "-        for: 1m\n+        for: 5m\n" in body
    root = _prepare(tmp_path, (own_rules / "apps.yml").read_text())
    done = subprocess.run(["patch", "-p1", "--dry-run"], input=body, text=True, cwd=root, check=False)  # noqa: S603, S607
    assert done.returncode == 0  # it applies to the file it was made from


async def test_a_rule_that_already_waits_long_enough_gets_a_hint_instead_of_a_diff(service, sessions, clock, own_rules):
    await flap(service, clock, "SlowRoute")  # suggestion 5 min, the shipped rule has for: 10m

    text = "\n".join(await review_lines(EN, sessions, clock.now, RuleFiles(own_rules)))

    assert "The rule already waits 10 min: look at its threshold instead." in text and "```" not in text


def _prepare(tmp_path: Path, content: str) -> Path:
    target = tmp_path / "deploy" / "vmalert" / "rules.local"
    target.mkdir(parents=True)
    (target / "apps.yml").write_text(content)
    return tmp_path


async def test_the_same_rule_on_two_hosts_is_one_change_with_the_longer_wait(service, sessions, clock, tmp_path):
    (tmp_path / "r.yml").write_text(TWO.replace("for: 5m  # five minutes", "for: 1m"))
    for host, minutes in (("app-1", 3), ("app-2", 8)):
        for _ in range(3):
            await service.handle_alerts(
                [alert("First").model_copy(update={"labels": {"alertname": "First", "severity": "P2", "host": host}})]
            )
            clock.advance(timedelta(minutes=minutes))
            await service.handle_alerts(
                [
                    alert("First", ends=clock.now).model_copy(
                        update={"labels": {"alertname": "First", "severity": "P2", "host": host}}
                    )
                ]
            )
            clock.advance(timedelta(hours=1))

    text = "\n".join(await review_lines(EN, sessions, clock.now, RuleFiles(tmp_path)))

    assert text.count("```\n---") == 1 and "Same rule as above, one change covers both." in text
    assert "+        for: 9m\n" in text  # the longer blip (8 minutes) decides: 8 + 1


async def test_a_candidate_whose_rule_is_in_no_file_says_so(service, sessions, clock, tmp_path):
    (tmp_path / "r.yml").write_text(TWO)
    await flap(service, clock, "MyOwnAlarm")

    text = "\n".join(await review_lines(EN, sessions, clock.now, RuleFiles(tmp_path)))

    assert "No rule file with `MyOwnAlarm` found: change its `for:` by hand." in text


async def test_without_rule_files_the_report_is_what_it_was(service, sessions, clock):
    await flap(service, clock, "SlowRoute")

    text = "\n".join(await review_lines(EN, sessions, clock.now))

    assert "```" not in text and "rule file" not in text


async def test_too_many_diffs_are_cut_off_to_keep_the_report_short(service, sessions, clock, own_rules, monkeypatch):
    monkeypatch.setattr(review, "MAX_DIFFS_CHARS", 10)
    (own_rules / "apps.yml").write_text(SHIPPED["apps.yml"].replace("for: 10m", "for: 1m"))
    await flap(service, clock, "SlowRoute")
    await flap(service, clock, "HighErrorRate")

    text = "\n".join(await review_lines(EN, sessions, clock.now, RuleFiles(own_rules)))

    assert "More changes are left out to keep the report short." in text


async def test_the_weekly_report_in_the_ops_channel_carries_the_diff(service, sessions, clock, chat, own_rules):
    (own_rules / "apps.yml").write_text(SHIPPED["apps.yml"].replace("for: 10m", "for: 1m"))
    await flap(service, clock, "SlowRoute")
    jobs = Jobs(
        service, chat, sessions, clock, "http://ops.test", None, httpx.AsyncClient(), locale=EN,
        rules=RuleFiles(own_rules),
    )  # fmt: skip

    await jobs._post_weekly(clock.now)

    assert any("+        for: 5m" in text for text in chat.ops)
