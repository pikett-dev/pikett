"""Renovate and release-please settings that other files depend on (no Docker needed)."""

import json
import re
import tomllib
from pathlib import Path
from typing import Any, cast

import yaml

ROOT = Path(__file__).parent.parent
PINNED_TOOL = Path(__file__).parent / "test_config_files.py"


def renovate() -> dict[str, Any]:
    config: dict[str, Any] = json.loads((ROOT / "renovate.json").read_text(encoding="utf-8"))
    return config


def test_renovate_finds_the_vmalert_tool_pin() -> None:
    """Without it Renovate moves vmalert alone, and test_vmalert_tool_has_the_version_of_vmalert fails."""
    config = renovate()
    # config:recommended ignores **/tests/**; the list in renovate.json repeats the preset without it.
    assert "**/tests/**" not in config["ignorePaths"]
    (manager,) = [m for m in config["customManagers"] if m["depNameTemplate"] == "victoriametrics/vmalert-tool"]
    path = PINNED_TOOL.relative_to(ROOT).as_posix()
    assert any(re.search(pattern.strip("/"), path) for pattern in manager["managerFilePatterns"])
    (match_string,) = manager["matchStrings"]
    python_pattern = match_string.replace("(?<", "(?P<")  # JavaScript named groups
    matches = list(re.finditer(python_pattern, PINNED_TOOL.read_text(encoding="utf-8")))
    assert len(matches) == 1
    assert matches[0]["currentValue"].startswith("v") and matches[0]["currentDigest"].startswith("sha256:")


def test_release_please_has_the_version_of_pyproject_and_uv_lock() -> None:
    manifest = json.loads((ROOT / ".release-please-manifest.json").read_text(encoding="utf-8"))
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    (locked,) = [p["version"] for p in lock["package"] if p["name"] == project["name"]]
    assert manifest["."] == project["version"] == locked


def release_ci_step() -> dict[str, Any]:
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8"))
    (step,) = [s for s in workflow["jobs"]["release-please"]["steps"] if s.get("name") == "run ci on the Release PR"]
    return cast(dict[str, Any], step)


def test_release_ci_step_runs_only_with_a_release_pr() -> None:
    """Without a releasable commit release-please opens no Release PR and leaves `pr` unset."""
    condition = release_ci_step()["if"]
    assert condition == "steps.release.outputs.prs_created == 'true' && steps.release.outputs.pr != ''"


def test_release_ci_step_parses_an_empty_pr_output() -> None:
    """GitHub evaluates a step's env before its `if`, so fromJSON('') failed the job even when skipped."""
    branch = release_ci_step()["env"]["BRANCH"]
    assert branch == "${{ fromJSON(steps.release.outputs.pr || '{}').headBranchName }}"
