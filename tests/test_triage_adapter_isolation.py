"""One failing adapter must not abort the nightly triage (#1140).

Before the fix, ``orchestrator.main()`` called ``adapter.fetch()`` with no
try/except, so any adapter exception killed the run before scoring.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from tests.conftest import init_test_db


class _BrokenAdapter:
    name = "broken"

    def fetch(self, queries: list[str]) -> list[dict]:
        raise ValueError("invalid literal for int() with base 10: 'Wed, 21 Oct 2015 07:28:00 GMT'")


class _WorkingAdapter:
    name = "working"

    def fetch(self, queries: list[str]) -> list[dict]:
        return [
            {
                "title": "Software Engineer",  # fixture hard-reject regex: scored without an LLM call
                "company": "Acme",
                "location": "Remote",
                "url": "https://example.com/job1",
                "source": "manual",
            }
        ]


def _run_triage(tmp_path: Path, monkeypatch, adapters: list) -> list[tuple[str, dict]]:
    """Run orchestrator.main() against ``adapters``; return the events it logged."""
    from findajob.triage import orchestrator

    db = tmp_path / "pipeline.db"
    init_test_db(db)
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / ".onboarding-complete").write_text("2026-01-01T00:00:00Z\n")
    profile = tmp_path / "profile.md"
    profile.write_text("Test candidate profile.\n")

    events: list[tuple[str, dict]] = []
    real_log_event = orchestrator.log_event

    def _capture(event_type: str, **kwargs: object) -> None:
        events.append((event_type, kwargs))
        real_log_event(event_type, **kwargs)

    monkeypatch.setattr(orchestrator, "BASE", str(tmp_path))
    monkeypatch.setattr(orchestrator, "DB_PATH", str(db))
    monkeypatch.setattr(orchestrator, "PROFILE_PATH", str(profile))
    monkeypatch.setattr(orchestrator, "iter_configured_adapters", lambda: iter(adapters))
    monkeypatch.setattr(orchestrator, "fetch_jd", lambda job: "A usable job description. " * 10)
    monkeypatch.setattr(orchestrator, "find_contacts", lambda company: [])
    # Never send a real Jobs API key check from a test (#1460); tests that
    # exercise the swap patch registry.successor_ready themselves.
    from findajob.fetchers.adapters import registry

    if registry.successor_ready.__module__ == registry.__name__:
        monkeypatch.setattr(registry, "successor_ready", lambda _name: (False, "no_key"))
    monkeypatch.setattr(orchestrator, "log_event", _capture)

    orchestrator.main()
    return events


def test_failing_adapter_is_logged_and_the_run_continues(tmp_path: Path, monkeypatch) -> None:
    events = _run_triage(tmp_path, monkeypatch, [_BrokenAdapter(), _WorkingAdapter()])

    conn = sqlite3.connect(tmp_path / "pipeline.db")
    rows = conn.execute("SELECT title, company FROM jobs").fetchall()
    conn.close()
    assert rows == [("Software Engineer", "Acme")]

    failed = [kw for name, kw in events if name == "adapter_failed"]
    assert len(failed) == 1
    assert failed[0]["adapter"] == "broken"
    assert failed[0]["error_type"] == "ValueError"
    assert failed[0]["phase"] == "fetch"

    fetched = [kw for name, kw in events if name == "jobs_fetched"]
    assert fetched[0]["adapters"] == {"working": 1}
    assert fetched[0]["failed_adapters"] == ["broken"]


def test_clean_run_jobs_fetched_is_not_a_health_check_error(tmp_path: Path, monkeypatch) -> None:
    """health_check (notifications/health_check.py) counts any event with a key
    named "error", "exception" or "failed" as an error event, so a run with no
    failed source must emit a jobs_fetched event without such a key."""
    from findajob.notifications import health_check

    events = _run_triage(tmp_path, monkeypatch, [_WorkingAdapter()])
    fetched = [{"event": name, **kw} for name, kw in events if name == "jobs_fetched"]
    assert len(fetched) == 1
    assert not any(k in fetched[0] for k in ("error", "exception", "failed", "failed_adapters"))
    assert health_check._extract_source_counts(fetched[0]) == {"working": 1}


def test_adapter_that_raises_during_setup_is_skipped(monkeypatch) -> None:
    from findajob.fetchers.adapters import registry

    class _SetupFails:
        name = "setup-fails"

        def __init__(self) -> None:
            raise PermissionError("feed_urls.txt: permission denied")

    class _Fine:
        name = "fine"

        def is_configured(self) -> bool:
            return True

    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(registry, "REGISTERED_ADAPTERS", (_SetupFails, _Fine))
    monkeypatch.setattr(registry, "_read_active_sources", lambda: ["setup-fails", "fine"])
    monkeypatch.setattr(registry, "log_event", lambda name, **kw: events.append((name, kw)))

    names = [a.name for a in registry.iter_configured_adapters()]

    assert names == ["fine"]
    assert events == [
        (
            "adapter_failed",
            {
                "adapter": "setup-fails",
                "phase": "setup",
                "error_type": "PermissionError",
                "error": "feed_urls.txt: permission denied",
            },
        )
    ]


class _EmptyAdapter:
    name = "empty"

    def fetch(self, queries: list[str]) -> list[dict]:
        return []


def test_retired_source_skip_is_logged_once_per_run_across_fetch_retries(tmp_path: Path, monkeypatch) -> None:
    """#1095: a zero-job run with the network down retries the fetch three
    times; the skip line for a stale active_sources.txt name appears once."""
    import json
    import types
    from unittest.mock import patch

    from findajob import audit
    from findajob.fetchers.adapters import registry
    from findajob.triage import orchestrator

    # #1460: no working Jobs API key here, so jsearch stays listed and is skipped.
    monkeypatch.setattr(registry, "successor_ready", lambda _name: (False, "no_key"))
    log = tmp_path / "logs" / "pipeline.jsonl"
    monkeypatch.setattr(audit, "LOG_PATH", str(log))
    monkeypatch.setattr(orchestrator.time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        orchestrator.subprocess, "run", lambda *a, **k: types.SimpleNamespace(stdout="000", returncode=0)
    )
    active = tmp_path / "active_sources.txt"
    active.write_text("jsearch\n")

    with patch("findajob.fetchers.adapters.registry._active_sources_path", return_value=active):
        events = _run_triage(tmp_path, monkeypatch, [_EmptyAdapter()])

    assert len([kw for name, kw in events if name == "fetch_retry"]) == 2
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    skipped = [r for r in rows if r["event"] == "adapter_unknown"]
    assert [(r["adapter"], r["message"]) for r in skipped] == [
        ("jsearch", "Skipped jsearch: findajob no longer supports this source.")
    ]


def test_triage_without_a_key_leaves_a_retired_source_in_the_file(tmp_path: Path, monkeypatch) -> None:
    """#1460: no RapidAPI key, so the swap to jobs-api14 is not made: the file
    stays byte-for-byte, no config_changes row names it, and no request is sent."""
    from unittest.mock import patch

    monkeypatch.delenv("RAPIDAPI_KEY", raising=False)
    monkeypatch.delenv("JOBS_API14_KEY", raising=False)

    def no_network(_key: str):
        raise AssertionError("no key check request without a key")

    monkeypatch.setattr("findajob.onboarding.rapidapi_smoke.verify_rapidapi_key", no_network)
    active = tmp_path / "config" / "active_sources.txt"
    active.parent.mkdir(parents=True)
    before = "# my sources\njsearch\ngreenhouse\n"
    active.write_text(before)

    with patch("findajob.fetchers.adapters.registry._active_sources_path", return_value=active):
        events = _run_triage(tmp_path, monkeypatch, [_WorkingAdapter()])

    assert active.read_text() == before
    conn = sqlite3.connect(tmp_path / "pipeline.db")
    rows = conn.execute("SELECT changed_by FROM config_changes WHERE lever = 'active_sources'").fetchall()
    conn.close()
    assert rows == []
    assert "adapter_replaced" not in [name for name, _ in events]


def test_triage_with_a_working_key_swaps_a_retired_source_once(tmp_path: Path, monkeypatch) -> None:
    """#1460: a key that passes the Jobs API check gets jsearch replaced by
    jobs-api14 before fetching, with exactly one config_changes row."""
    from unittest.mock import patch

    from findajob.fetchers.adapters import registry

    checks: list[str] = []

    def ready(name: str) -> tuple[bool, str]:
        checks.append(name)
        return True, ""

    monkeypatch.setattr(registry, "successor_ready", ready)
    active = tmp_path / "config" / "active_sources.txt"
    active.parent.mkdir(parents=True)
    active.write_text("jsearch\ngreenhouse\n")

    with patch("findajob.fetchers.adapters.registry._active_sources_path", return_value=active):
        events = _run_triage(tmp_path, monkeypatch, [_WorkingAdapter()])

    assert active.read_text() == "jobs-api14\ngreenhouse\n"
    assert checks == ["jobs-api14"]
    conn = sqlite3.connect(tmp_path / "pipeline.db")
    rows = conn.execute("SELECT changed_by FROM config_changes WHERE lever = 'active_sources'").fetchall()
    conn.close()
    assert rows == [(registry.REPLACED_BY,)]
    assert "adapter_unknown" not in [name for name, _ in events]
