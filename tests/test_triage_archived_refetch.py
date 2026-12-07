"""A triage re-fetch of an archived posting keeps it archived (#1465).

Triage's dedup path only buffers a ``duplicate_groups`` row and moves on; it never writes the
existing job. So the flag, the stage and the audit trail stay as they were. Only a manual ingest
(``/ingest/``) brings an archived job back. This pins the no-code-change behaviour for the three
tiers: the strict fingerprint, the URL fallback and the loose fingerprint.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from findajob.cleaning import fingerprint as real_fingerprint
from findajob.cleaning import loose_fingerprint
from tests.conftest import init_test_db

_TITLE, _COMPANY, _LOCATION = "Operations Coordinator", "Lakeside Supply", "Springfield, IL"
_URL = "https://jobs.example.test/seed"
_ARCHIVED_AT = "2026-03-11T10:00:00+00:00"


class _RefetchAdapter:
    name = "fake"

    def fetch(self, queries: list[str]) -> list[dict]:
        return [
            # Strict: the same title, company and location from a different URL.
            {
                "title": _TITLE,
                "company": _COMPANY,
                "location": _LOCATION,
                "url": "https://jobs.example.test/strict",
                "source": "manual",
            },
            # URL: the same URL with a changed title, so the strict fingerprint misses.
            {
                "title": "Operations Coordinator II",
                "company": _COMPANY,
                "location": _LOCATION,
                "url": _URL,
                "source": "manual",
            },
            # Loose: the same title and company with a coarse location and a new URL.
            {
                "title": _TITLE,
                "company": _COMPANY,
                "location": "Remote",
                "url": "https://jobs.example.test/loose",
                "source": "manual",
            },
        ]


def test_a_triage_refetch_keeps_an_archived_job_archived(tmp_path: Path, monkeypatch) -> None:
    from findajob import audit
    from findajob.triage import orchestrator

    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    seed = sqlite3.connect(db)
    seed.execute(
        "INSERT INTO jobs (id, fingerprint, loose_fingerprint, url, title, company, location, source, stage, "
        "relevance_score, archived_at, archive_batch) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'manual', 'scored', 8, ?, 'sweep-1')",
        (
            "seed-job",
            real_fingerprint(_TITLE, _COMPANY, _LOCATION),
            loose_fingerprint(_TITLE, _COMPANY),
            _URL,
            _TITLE,
            _COMPANY,
            _LOCATION,
            _ARCHIVED_AT,
        ),
    )
    seed.commit()
    before = tuple(seed.execute("SELECT stage, stage_updated, updated_at FROM jobs").fetchone())
    seed.close()

    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / ".onboarding-complete").write_text("2026-01-01T00:00:00Z\n")
    profile = tmp_path / "profile.md"
    profile.write_text("Test candidate profile.\n")
    monkeypatch.setattr(orchestrator, "BASE", str(tmp_path))
    monkeypatch.setattr(orchestrator, "DB_PATH", str(db))
    monkeypatch.setattr(orchestrator, "PROFILE_PATH", str(profile))
    monkeypatch.setattr(orchestrator, "iter_configured_adapters", lambda: iter([_RefetchAdapter()]))
    monkeypatch.setattr(orchestrator, "fetch_jd", lambda job: "A usable job description. " * 10)
    monkeypatch.setattr(orchestrator, "find_contacts", lambda company: [])

    orchestrator.main()

    conn = sqlite3.connect(db)
    try:
        row = conn.execute("SELECT archived_at, archive_batch, stage, stage_updated, updated_at FROM jobs").fetchone()
        assert row[:2] == (_ARCHIVED_AT, "sweep-1")
        assert tuple(row[2:]) == before
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1  # nothing new was added
        assert conn.execute("SELECT COUNT(*) FROM audit_log WHERE field_changed='archived'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM duplicate_groups").fetchone()[0] == 3  # all three were deduped
    finally:
        conn.close()
