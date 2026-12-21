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


def _jobs() -> dict:
    return yaml.safe_load((REPO_ROOT / "ops" / "scheduled-jobs.yaml").read_text())["jobs"]


_DYNAMIC = "<variable>"


def _gated_slugs(source: str) -> set[str]:
    """The slugs a script passes to ``exit_if_paused``: string literals, or ``_DYNAMIC`` for a variable."""
    import ast

    out: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
        if name != "exit_if_paused" or not node.args:
            continue
        arg = node.args[0]
        out.add(arg.value if isinstance(arg, ast.Constant) and isinstance(arg.value, str) else _DYNAMIC)
    return out


def _callers() -> dict[str, set[str]]:
    """Each script that calls ``exit_if_paused``, with the slugs it passes."""
    found = {p.name: _gated_slugs(p.read_text()) for p in SCRIPTS.glob("*.py")}
    return {name: slugs for name, slugs in found.items() if slugs}


def _script_and_args(command: str) -> tuple[str, list[str]]:
    m = re.search(r"/scripts/(\w+\.py)((?:\s+\S+)*)\s*$", command)
    assert m, f"cannot find a script in command {command!r}"
    return m.group(1), m.group(2).split()


def _gate_problems(jobs: dict, callers: dict[str, set[str]], subcmds: dict[str, str]) -> list[str]:
    problems = []
    for slug in sorted(search_pause.PAUSED_JOBS):
        if slug not in jobs:
            continue  # reported by the classification test
        script, args = _script_and_args(jobs[slug]["command"])
        gated = callers.get(script, set())
        # A literal slug must match; a variable is accepted only in notify.py, whose subcommand map is checked below.
        if slug not in gated and not (script == "notify.py" and _DYNAMIC in gated):
            problems.append(
                f'scheduled job "{slug}" is paused but {script} does not call '
                f'search_pause.exit_if_paused("{slug}") first inside its state_job block (before cron_event_span)'
            )
        elif script == "notify.py" and subcmds.get(args[0] if args else "") != slug:
            problems.append(
                f'scheduled job "{slug}" runs notify.py {" ".join(args)} but _SUBCMD_TO_CRON_SLUG in '
                f'scripts/notify.py does not map that subcommand to "{slug}"'
            )
    return problems


def _notify_subcmds() -> dict[str, str]:
    import ast

    tree = ast.parse((SCRIPTS / "notify.py").read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", "") == "_SUBCMD_TO_CRON_SLUG":
            return ast.literal_eval(node.value)
    raise AssertionError("_SUBCMD_TO_CRON_SLUG not found in scripts/notify.py")


def test_every_scheduled_job_is_classified_exactly_once():
    jobs = _jobs()
    for slug in jobs:
        assert _classified(slug), _message(slug)
    for slug in sorted(search_pause.PAUSED_JOBS | set(search_pause.KEEPS_RUNNING)):
        assert slug in jobs, (
            f'"{slug}" is in PAUSED_JOBS/KEEPS_RUNNING but not in ops/scheduled-jobs.yaml; '
            "remove it from src/findajob/search_pause.py"
        )


def test_every_paused_job_runs_a_script_that_gates_it():
    assert _gate_problems(_jobs(), _callers(), _notify_subcmds()) == []


def test_the_gate_check_names_an_ungated_script():
    jobs = {**_jobs(), "triage": {"command": "python3 /app/scripts/watchdog.py"}}
    problems = _gate_problems(jobs, _callers(), _notify_subcmds())
    assert problems == [
        'scheduled job "triage" is paused but watchdog.py does not call search_pause.exit_if_paused("triage") '
        "first inside its state_job block (before cron_event_span)"
    ]


def test_the_gate_check_catches_a_wrong_slug():
    callers = {**_callers(), "triage.py": {"discover"}}
    problems = _gate_problems(_jobs(), callers, _notify_subcmds())
    assert problems == [
        'scheduled job "triage" is paused but triage.py does not call search_pause.exit_if_paused("triage") '
        "first inside its state_job block (before cron_event_span)"
    ]


def test_the_gate_check_ignores_an_import_without_a_call():
    assert _gated_slugs("from findajob.search_pause import exit_if_paused\n") == set()


def test_the_gate_check_catches_a_wrong_notify_subcommand():
    jobs = {**_jobs(), "notify-stats": {"command": "python3 /app/scripts/notify.py health-check"}}
    problems = _gate_problems(jobs, _callers(), _notify_subcmds())
    assert len(problems) == 1 and 'does not map that subcommand to "notify-stats"' in problems[0]


def test_every_cron_tile_is_classified():
    for tile in CRON_TILES:
        assert _classified(tile.slug), _message(tile.slug)


def test_only_the_three_scheduled_entry_scripts_call_exit_if_paused():
    callers = set(_callers())
    assert callers == {"triage.py", "discover_companies.py", "notify.py"}, (
        f"exit_if_paused is called from {sorted(callers)}; only the scheduled search, discovery and reminder "
        "scripts may call it, and on-demand work must never read the pause"
    )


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
