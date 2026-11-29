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


def test_failing_adapter_is_logged_and_the_run_continues(tmp_path: Path, monkeypatch) -> None:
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
    monkeypatch.setattr(orchestrator, "iter_configured_adapters", lambda: iter([_BrokenAdapter(), _WorkingAdapter()]))
    monkeypatch.setattr(orchestrator, "fetch_jd", lambda job: "A usable job description. " * 10)
    monkeypatch.setattr(orchestrator, "find_contacts", lambda company: [])
    monkeypatch.setattr(orchestrator, "log_event", _capture)

    orchestrator.main()

    conn = sqlite3.connect(db)
    rows = conn.execute("SELECT title, company FROM jobs").fetchall()
    conn.close()
    assert rows == [("Software Engineer", "Acme")]

    failed = [kw for name, kw in events if name == "adapter_failed"]
    assert len(failed) == 1
    assert failed[0]["adapter"] == "broken"
    assert failed[0]["error_type"] == "ValueError"

    fetched = [kw for name, kw in events if name == "jobs_fetched"]
    assert fetched[0]["adapters"] == {"working": 1}
    assert fetched[0]["failed"] == ["broken"]
