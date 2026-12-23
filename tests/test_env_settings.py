"""Tests for findajob.env_settings: which lines of data/.env findajob uses."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from findajob import paths
from findajob.env_settings import (
    INSTANCE_SETTINGS,
    SCHEDULED_JOBS,
    SETTINGS,
    TIMEOUT_SETTINGS,
    accepted,
    is_duration,
    is_schedule,
    settings_for_restore,
)
from findajob.fetchers.adapters.registry import REGISTERED_ADAPTERS

REPO = Path(__file__).resolve().parent.parent

# Read from the container's own environment, never from data/.env.
CONTAINER_ONLY = {
    "JSP_BASE",
    "JSP_BUNDLED_CONFIG",
    "COMPANIES_ROOT",
    "DB_PATH",
    "FINDAJOB_BG_TASK_ID",
    "FINDAJOB_BUILD_SHA",
    "FLY_APP_NAME",
}


def _scheduled_jobs() -> dict[str, dict[str, str]]:
    return yaml.safe_load((REPO / "ops" / "scheduled-jobs.yaml").read_text())["jobs"]


def test_every_setting_in_the_template_and_the_reference_is_accepted() -> None:
    assignment = re.compile(r"^#?\s*([A-Z][A-Z0-9_]+)=", re.MULTILINE)
    template = set(assignment.findall((REPO / "data" / ".env.example").read_text()))
    reference = (REPO / "docs" / "operations" / "config-reference.md").read_text()
    section = reference.split("\n## data/.env\n", 1)[1].split("\n## ", 1)[0]
    documented = template | set(assignment.findall(section.split("```bash", 1)[1].split("```", 1)[0]))
    assert len(documented) > 20
    assert documented - {"KEY"} <= set(SETTINGS)


def test_every_variable_the_code_reads_is_accepted_or_container_only() -> None:
    reads = re.compile(r"""environ(?:\.get\(|\[)\s*["']([A-Z][A-Z0-9_]+)["']""")
    constants = re.compile(r"""^_?[A-Z_]*ENV[A-Z_]* = ["']([A-Z][A-Z0-9_]+)["']""", re.MULTILINE)
    found: set[str] = set()
    for root in ("src", "scripts"):
        for path in (REPO / root).rglob("*.py"):
            text = path.read_text()
            found |= set(reads.findall(text)) | set(constants.findall(text))
    assert {"OPENROUTER_API_KEY", "FINDAJOB_LEARNED_ADJUSTMENT", "JSP_BASE"} <= found
    assert found - CONTAINER_ONLY <= set(SETTINGS)
    assert not CONTAINER_ONLY & set(SETTINGS)


def test_every_job_source_key_is_accepted() -> None:
    names = {name for cls in REGISTERED_ADAPTERS for name in cls.required_env_vars}
    assert names and names <= set(SETTINGS)


def test_the_schedule_settings_match_the_scheduled_jobs() -> None:
    assert set(SCHEDULED_JOBS) == {name.replace("-", "_").upper() for name in _scheduled_jobs()}


def test_every_setting_a_scheduled_command_reads_is_a_checked_timeout() -> None:
    used = {name for job in _scheduled_jobs().values() for name in re.findall(r"\$\{?(\w+)", job["command"])}
    assert used == set(TIMEOUT_SETTINGS)
    assert all(SETTINGS[name] is is_duration for name in used)


def test_the_shipped_schedules_pass_the_shape_check() -> None:
    assert all(is_schedule(job["schedule"]) for job in _scheduled_jobs().values())


@pytest.mark.parametrize(
    "value",
    [
        "30 0 * * *",
        "*/15 * * * *",
        "0 6,18 * * 1-5",
        "0\t0 * jan-Mar MON",
        "5/10 0 * * 7",
        "0 */23 1-31/31 * 5-6/6",
        "0 0 * * 7/2",
        "@daily",
    ],
)
def test_schedules_that_are_used(value: str) -> None:
    assert is_schedule(value)


@pytest.mark.parametrize(
    "value",
    [
        "* * * *",
        "* * * * * *",
        "0 0 * * * extra",
        "0 0 * * *\n",
        "@reboot",
        "0 0 * * $",
        "60 0 * * *",
        "0 24 * * *",
        "0 0 0 * *",
        "0 0 * 13 *",
        "0 0 * * 8",
        "*/0 * * * *",
        "5-1 * * * *",
        "0 */24 * * *",
        "*/60 * * * *",
        "0 9 * * */7",
        "0 9 * * 1-7",
        "0 9 * * 0-7",
        "0 9 * * 01",
        "0 9 * * 0-05",
        "a b c d e",
        "1, * * * *",
        "",
    ],
)
def test_schedules_that_are_not(value: str) -> None:
    assert not is_schedule(value)


@pytest.mark.parametrize("value,ok", [("600", True), ("2h", True), ("600 s", False), ("1.5h", False), ("600\n", False)])
def test_durations(value: str, ok: bool) -> None:
    assert is_duration(value) is ok


@pytest.mark.parametrize(
    "name,good,bad",
    [
        ("FINDAJOB_INTERNAL_PORT", "8090", "80 90"),
        ("FINDAJOB_INTERNAL_PORT", "1", "65536"),
        ("TZ", "America/New_York", "/etc/localtime"),
        ("TZ", "UTC", "Nowhere/Land"),
        ("FINDAJOB_TRIAGE_SCHEDULE", "5 0 * * *", "daily"),
        ("FINDAJOB_TRIAGE_ENABLED", "False", "maybe"),
        ("FINDAJOB_WATCHTOWER_HTTP_URL", "http://watchtower:8080", "watchtower:8080"),
    ],
)
def test_a_value_of_the_wrong_shape_is_skipped(name: str, good: str, bad: str) -> None:
    assert accepted({name: good}) == ({name: good}, [])
    assert accepted({name: ""}) == ({name: ""}, [])
    assert accepted({name: bad}) == ({}, [f"{name} has a value findajob cannot use"])


def test_load_env_sets_and_returns_only_findajob_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text("FJ_OTHER=x\nNTFY_TOPIC=topic\nFINDAJOB_TRIAGE_TIMEOUT=soon\n")
    for name in ("FJ_OTHER", "NTFY_TOPIC", "FINDAJOB_TRIAGE_TIMEOUT"):
        monkeypatch.setenv(name, "x")
        monkeypatch.delenv(name)
    assert paths.load_env(str(env_path)) == {"NTFY_TOPIC": "topic"}
    assert os.environ["NTFY_TOPIC"] == "topic"
    assert "FJ_OTHER" not in os.environ
    assert "FINDAJOB_TRIAGE_TIMEOUT" not in os.environ


def test_the_log_names_a_proxy_but_not_a_pasted_key() -> None:
    assert accepted({"http_proxy": "x", "JBSWY3DPEHPK3PXP": ""})[1] == [
        "http_proxy is not a findajob setting",
        "a line whose name is not shown is not a findajob setting",
    ]


def test_a_restore_keeps_this_instances_own_addresses() -> None:
    backup = "FINDAJOB_WEB_URL=https://old.example\nFINDAJOB_INTERNAL_PORT=9000\nNTFY_TOPIC=topic\n"
    own = {"FINDAJOB_WEB_URL": "https://new.example", "NTFY_TOPIC": "mine"}
    assert settings_for_restore(backup, own) == "NTFY_TOPIC=topic\nFINDAJOB_WEB_URL=https://new.example\n"
    assert settings_for_restore(backup, {}) == "NTFY_TOPIC=topic\n"
    assert set(INSTANCE_SETTINGS) <= set(SETTINGS)


def test_settings_for_restore_keeps_comments_and_settings() -> None:
    text = (
        "# my notes\n\nNTFY_TOPIC='topic'\nFJ_OTHER=x\n FINDAJOB_TRIAGE_ENABLED = no \nexport RAPIDAPI_KEY=k\n"
        "TZ=nowhere\nstray text\n# note\x1cFJ_HIDDEN=x\x1cFINDAJOB_LOCATION_GATE=off"
    )
    assert settings_for_restore(text, {}) == (
        "# my notes\n\nNTFY_TOPIC=topic\nFINDAJOB_TRIAGE_ENABLED=no\n# note\nFINDAJOB_LOCATION_GATE=off\n"
    )


def test_the_crontab_step_prints_the_crontab_when_given_no_output(tmp_path: Path) -> None:
    import sys

    cmd = [
        sys.executable,
        str(REPO / "scripts" / "render_crontab.py"),
        "--input",
        str(REPO / "ops/scheduled-jobs.yaml"),
    ]
    env = {**os.environ, "PYTHONPATH": str(REPO / "src")}
    good = subprocess.run(cmd, env={**env, "FINDAJOB_TRIAGE_SCHEDULE": " 7 3 * * * "}, capture_output=True, text=True)
    assert good.returncode == 0, good.stderr
    assert "\n7 3 * * *   timeout " in good.stdout
    for name, value in {
        "FINDAJOB_TRIAGE_SCHEDULE": "0 0 * * * extra",
        "FINDAJOB_DETECT_REJECTIONS_TIMEOUT": "600 s",
        "FINDAJOB_WATCHDOG_ENABLED": "maybe",
    }.items():
        bad = subprocess.run(cmd, env={**env, name: value}, capture_output=True, text=True)
        assert bad.returncode == 1
        assert name in bad.stderr
        assert value not in bad.stderr
        assert bad.stdout == ""
