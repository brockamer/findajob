"""Every scheduled job is classified as paused or keeps-running, and the right scripts obey (#1467)."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from findajob import search_pause
from findajob.web.cron_registry import CRON_TILES

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / "scripts"


def _message(slug: str) -> str:
    return (
        f'classify the new scheduled job "{slug}" as paused (PAUSED_JOBS) or keeps-running '
        "(KEEPS_RUNNING) in src/findajob/search_pause.py"
    )


def _classified(slug: str) -> bool:
    return (slug in search_pause.PAUSED_JOBS) != (slug in search_pause.KEEPS_RUNNING)


def test_the_two_sets_do_not_overlap():
    assert not search_pause.PAUSED_JOBS & set(search_pause.KEEPS_RUNNING)


def test_every_scheduled_job_is_classified_exactly_once():
    jobs = yaml.safe_load((REPO_ROOT / "ops" / "scheduled-jobs.yaml").read_text())["jobs"]
    for slug in jobs:
        assert _classified(slug), _message(slug)
    known = set(jobs)
    assert search_pause.PAUSED_JOBS <= known
    assert set(search_pause.KEEPS_RUNNING) <= known


def test_every_cron_tile_is_classified():
    for tile in CRON_TILES:
        assert _classified(tile.slug), _message(tile.slug)


def test_only_the_three_scheduled_entry_scripts_call_exit_if_paused():
    callers = {p.name for p in SCRIPTS.glob("*.py") if "exit_if_paused" in p.read_text()}
    assert callers == {"triage.py", "discover_companies.py", "notify.py"}


def test_on_demand_and_keep_running_scripts_never_mention_the_pause():
    for name in (
        "prep_application.py",
        "interview_prep.py",
        "run_speculative_research.py",
        "recompute_learned_scores.py",
        "watchdog.py",
        "detect_rejections.py",
    ):
        assert "search_pause" not in (SCRIPTS / name).read_text(), name


def test_the_pause_file_is_gitignored_and_never_in_the_image():
    ignored = (REPO_ROOT / ".gitignore").read_text().splitlines()
    assert "config/search_pause.json" in [line.strip() for line in ignored]
    assert not re.search(r"^!config/search_pause", (REPO_ROOT / ".dockerignore").read_text(), re.M)
