"""The scheduled entry scripts under a pause, run as real subprocesses (#1467)."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import init_test_db

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def base(tmp_path: Path) -> Path:
    b = tmp_path / "base"
    (b / "config").mkdir(parents=True)
    (b / "config" / "search_pause.json").write_text(json.dumps({"paused_since": "2026-12-01T00:00:00+00:00"}))
    return b


def _run(base: Path, script: str, *args: str) -> subprocess.CompletedProcess[str]:
    # A minimal allowlist, not os.environ: a regressed gate must not reach real keys.
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "VIRTUAL_ENV") if k in os.environ}
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    env["JSP_BASE"] = str(base)
    return subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / script), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _events(base: Path) -> list[dict]:
    log = base / "logs" / "pipeline.jsonl"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


@pytest.mark.parametrize(
    ("script", "args", "slug", "event"),
    [
        ("triage.py", (), "triage", "triage_skipped_paused"),
        ("discover_companies.py", (), "discover", "discover_skipped_paused"),
        ("notify.py", ("apply-reminder",), "notify-apply", "notify_apply_skipped_paused"),
        ("notify.py", ("daily-stats",), "notify-stats", "notify_stats_skipped_paused"),
        ("notify.py", ("feedback-review",), "notify-feedback", "notify_feedback_skipped_paused"),
    ],
)
def test_a_paused_scheduled_script_skips(base, script, args, slug, event):
    proc = _run(base, script, *args)
    assert proc.returncode == 0, proc.stderr
    assert f"{slug}: skipped, the search is paused" in proc.stdout
    events = _events(base)
    names = [e["event"] for e in events]
    assert event in names
    finished = [e for e in events if e["event"] == "cron_finished"]
    assert [(e["cron"], e["status"]) for e in finished] == [(slug, "skipped_paused")]
    # A1: the check runs before the span, so the script logs no cron_started and no failure.
    assert "cron_started" not in names
    assert not any(e.get("status") == "failed" for e in events)
    assert not (base / "data" / "pipeline.db").exists()


def test_detect_rejections_keeps_running_while_paused(base):
    (base / "data").mkdir()
    init_test_db(base / "data" / "pipeline.db")
    proc = _run(base, "detect_rejections.py")
    assert proc.returncode == 0, proc.stderr
    names = [e["event"] for e in _events(base)]
    assert "rejection_scan_skipped" in names
    assert not any(n.endswith("_skipped_paused") for n in names)


def test_watchdog_keeps_running_while_paused(base):
    (base / "data").mkdir()
    init_test_db(base / "data" / "pipeline.db")
    proc = _run(base, "watchdog.py")
    assert proc.returncode == 0, proc.stderr
    names = [e["event"] for e in _events(base)]
    assert "watchdog_run" in names


@pytest.fixture
def notify_module(monkeypatch):
    spec = importlib.util.spec_from_file_location("notify_script_under_test", REPO_ROOT / "scripts" / "notify.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    reached: list[str] = []
    monkeypatch.setattr(mod, "_inner_main", lambda: reached.append(sys.argv[1]))
    mod.reached = reached
    return mod


@pytest.fixture
def paused_here(tmp_path, monkeypatch):
    """Pause under the default base (the autouse fixture points it at tmp_path)."""
    from findajob import audit, search_pause

    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))

    search_pause.pause()
    assert search_pause.is_paused()


@pytest.mark.parametrize("subcmd", ["send-raw", "health-check"])
def test_send_raw_and_health_check_never_pause(notify_module, paused_here, monkeypatch, subcmd):
    monkeypatch.setattr(sys, "argv", ["notify.py", subcmd])
    notify_module.main()
    assert notify_module.reached == [subcmd]


def test_a_paused_reminder_never_reaches_the_inner_main(notify_module, paused_here, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["notify.py", "daily-stats"])
    with pytest.raises(SystemExit) as exc:
        notify_module.main()
    assert exc.value.code == 0
    assert notify_module.reached == []


def test_the_pause_check_sits_inside_the_restore_lock(base):
    """A restore in progress wins: the script says so and logs no skip (the check is inside state_job)."""
    from findajob import restore_lock

    with restore_lock.restoring(base):
        proc = _run(base, "triage.py")
    assert proc.returncode == 0, proc.stderr
    assert "triage: skipped, a restore from backup is in progress" in proc.stdout
    assert "skipped, the search is paused" not in proc.stdout
    assert not any(e["event"] == "triage_skipped_paused" for e in _events(base))
