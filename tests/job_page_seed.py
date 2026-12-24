"""Seeding helpers for the job page tests (#1400).

A plain helper module, like ``tests/plain_copy.py``. The job page tests (and the
folder, interview-pack and cross-page tests that follow) build an app on a
temporary base directory and seed fictional rows with these functions.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import audit
from findajob.onboarding import mark_complete
from findajob.web.app import create_app
from tests.conftest import init_test_db


def make_base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A base directory with a migrated database, onboarding marked complete, and an event log in tmp."""
    init_test_db(tmp_path / "pipeline.db")
    (tmp_path / "companies").mkdir()
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "config").mkdir(exist_ok=True)
    mark_complete(tmp_path)
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    return tmp_path


def client_for(base: Path) -> TestClient:
    app = create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)
    return TestClient(app)


def _connect(base: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(base / "pipeline.db")
    conn.row_factory = sqlite3.Row
    return conn


_DEFAULTS: dict[str, object] = {
    "title": "Operations Coordinator",
    "company": "Lakeside Supply",
    "location": "Springfield",
    "remote_status": "Hybrid",
    "url": "https://jobs.example.test/1",
    "source": "greenhouse_json",
    "raw_jd_text": "Coordinate weekly deliveries across two warehouses.",
    "relevance_score": 8,
    "strengths_alignment": "Ran shipping for two sites.",
    "created_at": "2026-03-10T14:00:00+00:00",
    "comp_estimate": "",
}


def seed_job(
    base: Path,
    *,
    fingerprint: str = "fp",
    stage: str = "scored",
    synthetic: int = 0,
    prep_folder_path: str | None = None,
    **cols: object,
) -> str:
    """Insert a jobs row with fictional defaults; ``cols`` override or add columns. Returns the id."""
    values: dict[str, object] = {**_DEFAULTS, **cols}
    job_id = str(values.pop("id", f"id-{fingerprint}"))
    values.update(
        id=job_id,
        fingerprint=fingerprint,
        stage=stage,
        synthetic=synthetic,
        prep_folder_path=prep_folder_path,
    )
    names = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    conn = _connect(base)
    try:
        conn.execute(f"INSERT INTO jobs ({names}) VALUES ({marks})", tuple(values.values()))
        conn.commit()
    finally:
        conn.close()
    return job_id


def add_posting_check(
    base: Path,
    job_id: str,
    *,
    seen: str = "2026-03-12 08:00:00",
    missed: str | None = None,
    closed: str | None = None,
    posted_again: str | None = None,
    text_is_older: bool = False,
) -> None:
    """Add one ``posting_checks`` row: what a company board's list said about a job."""
    conn = _connect(base)
    try:
        conn.execute(
            "INSERT INTO posting_checks (job_id, board, first_seen_at, last_seen_at, missed_at, closed_at, "
            "posted_again_at, text_is_older) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (job_id, "greenhouse/lakeside", seen, seen, missed, closed, posted_again, int(text_is_older)),
        )
        conn.commit()
    finally:
        conn.close()


def add_stage(
    base: Path,
    job_id: str,
    new: str,
    at: str = "2026-03-12 15:00:00",
    old: str | None = None,
    changed_by: str | None = None,
) -> None:
    """Add one ``audit_log`` stage change."""
    conn = _connect(base)
    try:
        conn.execute(
            "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_at, changed_by) "
            "VALUES (?, 'stage', ?, ?, ?, ?)",
            (job_id, old, new, at, changed_by),
        )
        conn.commit()
    finally:
        conn.close()


def add_note_version(base: Path, job_id: str, text: str, at: str) -> None:
    """Add one ``notes_history`` row (a saved version of the job's notes)."""
    conn = _connect(base)
    try:
        conn.execute("INSERT INTO notes_history (job_id, notes, updated_at) VALUES (?, ?, ?)", (job_id, text, at))
        conn.commit()
    finally:
        conn.close()


def make_folder(base: Path, name: str, files: dict[str, str]) -> Path:
    """Create ``companies/<name>`` holding ``files`` (name -> text); returns the folder."""
    folder = base / "companies" / name
    folder.mkdir(parents=True)
    for fname, text in files.items():
        (folder / fname).write_text(text, encoding="utf-8")
    return folder


def seed_cost(base: Path, job_id: str, usd: float = 0.4321) -> None:
    """Add one ``cost_log`` row for the job."""
    conn = _connect(base)
    try:
        conn.execute(
            "INSERT INTO cost_log (job_id, operation, model, cost_usd) VALUES (?, 'prep', 'test/model', ?)",
            (job_id, usd),
        )
        conn.commit()
    finally:
        conn.close()
