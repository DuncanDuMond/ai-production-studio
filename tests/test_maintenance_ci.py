"""Contracts for recurring maintenance without weakening the existing CI gates."""

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def load_yaml(relative_path):
    # BaseLoader keeps GitHub's YAML 1.2 `on` key a string, unlike SafeLoader's
    # YAML 1.1 boolean coercion. BaseLoader constructs only strings/collections,
    # never Python objects; these contracts intentionally inspect string scalars.
    return yaml.load((ROOT / relative_path).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


@pytest.fixture
def workflow():
    return load_yaml(".github/workflows/ci.yml")


def test_dependabot_proposes_uv_and_actions_updates():
    config = load_yaml(".github/dependabot.yml")
    assert config["version"] == "2"
    updates = config["updates"]
    assert len(updates) == 2
    assert {update["package-ecosystem"] for update in updates} == {"uv", "github-actions"}
    for update in updates:
        assert update["directory"] == "/"
        assert update["schedule"] == {"interval": "weekly", "day": "monday", "time": "09:17"}
        assert int(update["open-pull-requests-limit"]) > 0
        assert "ignore" not in update
        assert "insecure-external-code-execution" not in update
        assert "target-branch" not in update  # Include security updates on the default branch.


def test_recurring_checks_keep_push_and_pr_gates(workflow):
    triggers = workflow["on"]
    assert set(triggers) == {"push", "pull_request", "schedule"}
    assert triggers["push"] == ""
    assert triggers["pull_request"] == ""
    # Weekly Tuesday, 06:23 UTC, off the busy start-of-hour window.
    assert triggers["schedule"] == [{"cron": "23 6 * * 2"}]
    checks = workflow["jobs"]["checks"]
    assert "if" not in checks  # Every trigger runs the same complete gates.
    assert checks["runs-on"] == "ubuntu-latest"
    assert 0 < int(checks["timeout-minutes"]) <= 20
    assert checks["env"]["STUDIO_ENABLE_LIVE"] == "false"
    assert checks["env"]["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] == "1"


def test_existing_regression_and_security_commands_remain_blocking(workflow):
    checks = workflow["jobs"]["checks"]
    steps = checks["steps"]
    commands = [step["run"] for step in steps if "run" in step]
    for command in (
        "python -m pip install uv==0.12.15",
        "uv sync --locked",
        "uv run --locked pytest -q tests deploy",
        "uv run --locked ruff check .",
        "uv run --locked python scripts/check_deploy.py",
        "docker build --tag ai-production-studio:update .",
        "uv run --locked pip-audit --progress-spinner off",
    ):
        assert command in commands
    assert any("docker compose" in command and "--profile '*' config --quiet" in command for command in commands)
    assert any("python scripts/smoke_container.py" in command for command in commands)
    audit = next(step for step in steps if step.get("run") == commands[-1])
    assert audit["run"] == "uv run --locked pip-audit --progress-spinner off"
    assert audit["if"] == "${{ always() }}"
    assert "continue-on-error" not in checks
    for step in steps:
        assert "continue-on-error" not in step
        if "run" in step:
            assert "|| true" not in step["run"]
        if step is not audit:
            assert "if" not in step


def test_workflow_keeps_read_only_permissions_and_pinned_actions(workflow):
    assert workflow["permissions"] == {"contents": "read"}
    for job in workflow["jobs"].values():
        assert "permissions" not in job
        for step in job["steps"]:
            if "uses" in step:
                assert re.fullmatch(r"[\w-]+/[\w-]+@[0-9a-f]{40}", step["uses"])
    assert "secrets." not in (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
