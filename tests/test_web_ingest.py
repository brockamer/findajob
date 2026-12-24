"""Integration tests for the manual-ingest web route (#62).

Exercises ``GET /ingest/`` and ``POST /ingest/manual`` against a real
TestClient-backed FastAPI app + on-disk SQLite.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import audit
from findajob.web.app import create_app

SCHEMA = """
CREATE TABLE jobs (
    id TEXT PRIMARY KEY,
    fingerprint TEXT UNIQUE NOT NULL,
    loose_fingerprint TEXT,
    url TEXT NOT NULL,
    title TEXT NOT NULL,
    company TEXT NOT NULL,
    location TEXT DEFAULT '',
    source TEXT NOT NULL,
    raw_jd_text TEXT,
    remote_status TEXT DEFAULT 'Unknown',
    known_contacts TEXT DEFAULT '',
    ai_notes TEXT,
    relevance_score INTEGER,
    stage TEXT DEFAULT 'discovered',
    apply_flag INTEGER DEFAULT 0,
    reject_reason TEXT DEFAULT '',
    prep_folder_path TEXT,
    scored_by TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')),
    dupe_of TEXT DEFAULT '',
    synthetic INTEGER NOT NULL DEFAULT 0,
    archived_at TEXT,
    archive_batch TEXT
);
CREATE TABLE posting_checks (
    job_id TEXT PRIMARY KEY,
    posted_again_at TEXT,
    text_is_older INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    field_changed TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT,
    changed_at TEXT DEFAULT (datetime('now')),
    changed_by TEXT DEFAULT 'system'
);
CREATE TABLE background_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    started_at TEXT NOT NULL DEFAULT (datetime('now')),
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    error_message TEXT,
    pid INTEGER
);
CREATE TABLE feedback_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    title TEXT NOT NULL,
    company TEXT NOT NULL,
    relevance_score INTEGER,
    reject_reason TEXT NOT NULL,
    jd_excerpt TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE speculative_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company TEXT NOT NULL,
    hint TEXT,
    personal_notes TEXT,
    status TEXT NOT NULL DEFAULT 'researching',
    submitted_at TEXT NOT NULL DEFAULT (datetime('now')),
    research_completed_at TEXT,
    approved_at TEXT
);
"""

_VALID_FORM: dict[str, str] = {
    "company": "Acme Data Centers",
    "title": "Senior Operations Engineer",
    "url": "https://boards.greenhouse.io/acme/jobs/42",
    "raw_jd_text": "Lead a team of ops engineers…",
    "location": "Menlo Park, CA",
    "remote_status": "On-site",
    "notes": "",
    "known_contacts": "",
}


@pytest.fixture()
def client(tmp_path: Path, monkeypatch) -> TestClient:
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))

    db_path = tmp_path / "pipeline.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(SCHEMA)
    conn.close()

    companies = tmp_path / "companies"
    companies.mkdir()
    app = create_app(companies_root=companies, db_path=db_path)
    client = TestClient(app, headers={"HX-Request": "true"})
    client._db_path = db_path  # type: ignore[attr-defined]
    return client


def _job_count(client: TestClient) -> int:
    conn = sqlite3.connect(client._db_path)  # type: ignore[attr-defined]
    n = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    conn.close()
    return int(n)


def _fetch_one(client: TestClient) -> sqlite3.Row:
    conn = sqlite3.connect(client._db_path)  # type: ignore[attr-defined]
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM jobs").fetchone()
    conn.close()
    assert row is not None
    return row


def test_get_renders_form(client: TestClient) -> None:
    resp = client.get("/ingest/")
    assert resp.status_code == 200
    html = resp.text
    assert 'id="manual-ingest-form"' in html
    assert 'hx-post="/ingest/manual"' in html
    # Speculative mode (#131) is now wired — toggle and form should be present.
    assert 'action="/ingest/speculative"' in html
    assert "Submit speculative" in html
    assert "Rows land in All jobs as new matches with a score of 8, the same as the old Google Form." in " ".join(
        html.split()
    )
    assert "Dashboard" not in html


def test_post_success_inserts_row(client: TestClient) -> None:
    resp = client.post("/ingest/manual", data=_VALID_FORM)
    assert resp.status_code == 200
    assert 'data-outcome="success"' in resp.text
    assert "Ingested" in resp.text
    assert "View on Dashboard" not in resp.text and "/board/dashboard" not in resp.text

    assert _job_count(client) == 1
    row = _fetch_one(client)
    # The link opens the job's own page; hx-boost is off so the partial's link is a full page load.
    assert _result_links(resp.text) == [(f"/jobs/{row['fingerprint']}/", "Open the job →", "false")]
    # The link goes somewhere: the job page answers for the job just saved.
    assert client.get(_result_links(resp.text)[0][0]).status_code == 200
    assert row["source"] == "web_manual"
    assert row["stage"] == "scored"
    assert row["relevance_score"] == 8
    assert row["raw_jd_text"] == "Lead a team of ops engineers…"


def test_post_missing_required_returns_error_partial(client: TestClient) -> None:
    data = dict(_VALID_FORM)
    data["raw_jd_text"] = "   "  # whitespace-only fails the non-empty check
    resp = client.post("/ingest/manual", data=data)
    assert resp.status_code == 200
    assert 'data-outcome="error"' in resp.text
    assert "Missing required field" in resp.text
    assert _job_count(client) == 0


def test_post_missing_required_formkey_returns_422(client: TestClient) -> None:
    # FastAPI's Form(...) rejects absent fields before our handler runs.
    data = {k: v for k, v in _VALID_FORM.items() if k != "company"}
    resp = client.post("/ingest/manual", data=data)
    assert resp.status_code == 422


def test_post_duplicate_returns_resurfaced_partial(client: TestClient) -> None:
    """A second identical submission strict-matches the first, which is at
    stage=scored — so the result is resurfaced, not duplicate."""
    first = client.post("/ingest/manual", data=_VALID_FORM)
    assert 'data-outcome="success"' in first.text

    second = client.post("/ingest/manual", data=_VALID_FORM)
    assert second.status_code == 200
    assert 'data-outcome="resurfaced"' in second.text
    assert "Back in your new matches — Acme Data Centers / Senior Operations Engineer (was scored)." in second.text
    assert "Dashboard" not in second.text
    assert _job_count(client) == 1


def _result_links(html: str) -> list[tuple[str, str, str | None]]:
    """The result panel's links as (href, text, hx-boost)."""
    links: list[tuple[str, str, str | None]] = []
    for href, rest, text in re.findall(r'<a href="([^"]*)"([^>]*)>([^<]*)</a>', html):
        boost = re.search(r'hx-boost="([^"]*)"', rest)
        links.append((href, text, boost.group(1) if boost else None))
    return links


def test_a_result_without_a_job_page_links_to_all_jobs(client: TestClient) -> None:
    from findajob.ingest import IngestResult

    templates = client.app.state.templates  # type: ignore[attr-defined]
    for outcome in ("success", "resurfaced", "already_applied", "not_selected"):
        html = templates.get_template("ingest/_result.html").render(
            outcome=outcome,
            message="x",
            result=IngestResult(status="ingested", job_id="j", company="c", title="t"),
            job_url="",
        )
        assert _result_links(html) == [("/jobs/", "See all jobs →", "false")], outcome
    # An error or a duplicate links nowhere.
    for outcome in ("error", "duplicate"):
        html = templates.get_template("ingest/_result.html").render(
            outcome=outcome, message="x", result=None, job_url=""
        )
        assert _result_links(html) == [], outcome


def _insert_existing_job(db_path: str, *, stage: str, score: int = 8, folder: str | None = None) -> None:
    """Seed a pre-existing job in the given stage directly into the DB."""
    from findajob.cleaning import clean_company, clean_title, fingerprint, loose_fingerprint

    co = clean_company("Acme Data Centers")
    ti = clean_title("Senior Operations Engineer")
    # location must be coarse so the loose-dedup tier fires
    loc = "United States"
    fp = fingerprint(ti, co, loc)
    lfp = loose_fingerprint(ti, co)
    job_id = f"triage-{fp}"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """INSERT INTO jobs
           (id, fingerprint, loose_fingerprint, url, title, company, location,
            source, relevance_score, stage, apply_flag, prep_folder_path)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'triage', ?, ?, 0, ?)""",
        (job_id, fp, lfp, "https://example.com/original", ti, co, loc, score, stage, folder),
    )
    conn.commit()
    conn.close()


def test_duplicate_applied_returns_already_applied_partial(client: TestClient) -> None:
    # The existing row has a coarse location so the loose dedup tier fires.
    _insert_existing_job(client._db_path, stage="applied")  # type: ignore[attr-defined]
    # Submit with a specific city — will match via loose tier.
    data = dict(_VALID_FORM)
    data["location"] = "San Francisco, CA"
    resp = client.post("/ingest/manual", data=data)
    assert resp.status_code == 200
    assert 'data-outcome="already_applied"' in resp.text
    assert "Already applied" in resp.text
    assert "/board/applied" not in resp.text
    assert "View on Applied board" not in resp.text
    assert _result_links(resp.text) == [(f"/jobs/{_fetch_one(client)['fingerprint']}/", "Open the job →", "false")]
    # DB row count unchanged (1 pre-existing row, no new insert)
    assert _job_count(client) == 1


def test_duplicate_reads_plain(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """A duplicate whose row moved twice under ingest (#1424) gets a plain message, no internals."""
    _insert_existing_job(client._db_path, stage="applied")  # type: ignore[attr-defined]
    monkeypatch.setattr("findajob.ingest._route_duplicate", lambda *a, **k: None)
    data = dict(_VALID_FORM)
    data["location"] = "San Francisco, CA"
    resp = client.post("/ingest/manual", data=data)
    assert resp.status_code == 200
    assert 'data-outcome="duplicate"' in resp.text
    assert "This job is already saved:" in resp.text
    assert "Nothing new was added." in resp.text
    assert "matched by" not in resp.text
    assert "Already in DB" not in resp.text
    assert "None" not in resp.text
    assert _job_count(client) == 1


def test_duplicate_not_selected_returns_not_selected_partial(client: TestClient) -> None:
    _insert_existing_job(client._db_path, stage="not_selected", folder="/tmp/fake_folder")  # type: ignore[attr-defined]
    data = dict(_VALID_FORM)
    data["location"] = "San Francisco, CA"
    resp = client.post("/ingest/manual", data=data)
    assert resp.status_code == 200
    assert 'data-outcome="not_selected"' in resp.text
    assert "not selected" in resp.text.lower()
    assert "/board/rejected" not in resp.text
    assert "Materials folder" not in resp.text
    assert "Rejected Applications" not in resp.text
    assert _result_links(resp.text) == [(f"/jobs/{_fetch_one(client)['fingerprint']}/", "Open the job →", "false")]
    assert _job_count(client) == 1


def test_duplicate_rejected_returns_resurfaced_and_updates_db(client: TestClient) -> None:
    _insert_existing_job(client._db_path, stage="rejected", score=4)  # type: ignore[attr-defined]
    data = dict(_VALID_FORM)
    data["location"] = "San Francisco, CA"
    resp = client.post("/ingest/manual", data=data)
    assert resp.status_code == 200
    assert 'data-outcome="resurfaced"' in resp.text
    assert "/board/dashboard" not in resp.text
    assert "View on Dashboard" not in resp.text
    assert _result_links(resp.text) == [(f"/jobs/{_fetch_one(client)['fingerprint']}/", "Open the job →", "false")]
    # Stage must be updated in DB
    conn = sqlite3.connect(client._db_path)  # type: ignore[attr-defined]
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT stage, relevance_score FROM jobs").fetchone()
    conn.close()
    assert row["stage"] == "scored"
    assert row["relevance_score"] == 8


def test_duplicate_waitlisted_returns_resurfaced(client: TestClient) -> None:
    _insert_existing_job(client._db_path, stage="waitlisted", score=7)  # type: ignore[attr-defined]
    data = dict(_VALID_FORM)
    data["location"] = "San Francisco, CA"
    resp = client.post("/ingest/manual", data=data)
    assert resp.status_code == 200
    assert 'data-outcome="resurfaced"' in resp.text
    conn = sqlite3.connect(client._db_path)  # type: ignore[attr-defined]
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT stage FROM jobs").fetchone()
    conn.close()
    assert row["stage"] == "scored"


def test_duplicate_low_scored_returns_resurfaced_and_bumps_score(client: TestClient) -> None:
    _insert_existing_job(client._db_path, stage="scored", score=3)  # type: ignore[attr-defined]
    data = dict(_VALID_FORM)
    data["location"] = "San Francisco, CA"
    resp = client.post("/ingest/manual", data=data)
    assert resp.status_code == 200
    assert 'data-outcome="resurfaced"' in resp.text
    conn = sqlite3.connect(client._db_path)  # type: ignore[attr-defined]
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT relevance_score FROM jobs").fetchone()
    conn.close()
    assert row["relevance_score"] == 8


def test_duplicate_low_scored_marks_operator(client: TestClient) -> None:
    _insert_existing_job(client._db_path, stage="scored", score=3)  # type: ignore[attr-defined]
    conn = sqlite3.connect(client._db_path)  # type: ignore[attr-defined]
    conn.execute("UPDATE jobs SET scored_by='llm'")
    conn.commit()
    conn.close()
    data = dict(_VALID_FORM)
    data["location"] = "San Francisco, CA"
    resp = client.post("/ingest/manual", data=data)
    assert resp.status_code == 200
    conn = sqlite3.connect(client._db_path)  # type: ignore[attr-defined]
    row = conn.execute("SELECT scored_by FROM jobs").fetchone()
    conn.close()
    assert row[0] == "operator"


_UNARCHIVED_SENTENCE = "It was archived, so findajob brought it back."


@pytest.mark.parametrize(
    ("stage", "outcome"),
    [("scored", "resurfaced"), ("applied", "already_applied"), ("not_selected", "not_selected")],
)
def test_an_archived_match_says_it_was_brought_back(client: TestClient, stage: str, outcome: str) -> None:
    """#1465: the result tells the user the posting was archived and is back."""
    _insert_existing_job(client._db_path, stage=stage)  # type: ignore[attr-defined]
    conn = sqlite3.connect(client._db_path)  # type: ignore[attr-defined]
    conn.execute("UPDATE jobs SET archived_at='2026-03-11T10:00:00+00:00'")
    conn.commit()
    conn.close()
    data = dict(_VALID_FORM)
    data["location"] = "San Francisco, CA"

    resp = client.post("/ingest/manual", data=data)

    assert f'data-outcome="{outcome}"' in resp.text
    assert resp.text.count(_UNARCHIVED_SENTENCE) == 1
    assert _fetch_one(client)["archived_at"] is None
    # The sentence follows the link paragraph, so "...Here's where you left it:" is followed by the link.
    assert resp.text.index("Open the job") < resp.text.index(_UNARCHIVED_SENTENCE)


def test_an_archived_match_that_ends_as_a_duplicate_still_says_so(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _insert_existing_job(client._db_path, stage="applied")  # type: ignore[attr-defined]
    conn = sqlite3.connect(client._db_path)  # type: ignore[attr-defined]
    conn.execute("UPDATE jobs SET archived_at='2026-03-11T10:00:00+00:00'")
    conn.commit()
    conn.close()
    monkeypatch.setattr("findajob.ingest._route_duplicate", lambda *a, **k: None)
    resp = client.post("/ingest/manual", data={**_VALID_FORM, "location": "San Francisco, CA"})
    assert 'data-outcome="duplicate"' in resp.text
    assert resp.text.count(_UNARCHIVED_SENTENCE) == 1
    assert resp.text.index("Nothing new was added.") < resp.text.index(_UNARCHIVED_SENTENCE)


def test_a_match_that_was_not_archived_does_not_say_so(client: TestClient) -> None:
    _insert_existing_job(client._db_path, stage="scored")  # type: ignore[attr-defined]
    data = dict(_VALID_FORM)
    data["location"] = "San Francisco, CA"
    resp = client.post("/ingest/manual", data=data)
    assert 'data-outcome="resurfaced"' in resp.text
    assert _UNARCHIVED_SENTENCE not in resp.text
    fresh = client.post("/ingest/manual", data={**_VALID_FORM, "company": "Other Co", "url": "https://x.test/9"})
    assert 'data-outcome="success"' in fresh.text
    assert _UNARCHIVED_SENTENCE not in fresh.text
