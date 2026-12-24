"""Unit tests for :func:`findajob.ingest.ingest_manual_job`.

The helper is the shared entry point for manual ingest (web form #62 + the
legacy Google-Form script). Tests cover fresh inserts, all three dedup
tiers (strict / url / loose), and raw_jd_text storage.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from findajob import audit as findajob_utils
from findajob import ingest as ingest_mod
from findajob.cleaning import clean_company, clean_title, fingerprint, loose_fingerprint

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
"""


@pytest.fixture()
def conn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> sqlite3.Connection:
    # Redirect pipeline.jsonl to tmp so log_event() calls during ingest
    # don't write to the real logs/ directory.
    monkeypatch.setattr(findajob_utils, "LOG_PATH", str(tmp_path / "events.jsonl"))
    db_path = tmp_path / "pipeline.db"
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    return c


def _submit(conn: sqlite3.Connection, **kwargs):
    defaults: dict = {
        "company": "Acme Data Centers",
        "title": "Senior Operations Engineer",
        "url": "https://boards.greenhouse.io/acme/jobs/42",
        "raw_jd_text": "Lead a team of ops engineers…",
        "location": "Menlo Park, CA",
        "source": "web_manual",
    }
    defaults.update(kwargs)
    return ingest_mod.ingest_manual_job(conn, **defaults)


def test_fresh_submission_inserts_row(conn: sqlite3.Connection):
    result = _submit(conn)
    assert result.status == "ingested"

    row = conn.execute("SELECT * FROM jobs WHERE id=?", (result.job_id,)).fetchone()
    assert row is not None
    assert row["company"] == "Acme Data Centers"
    assert row["title"] == "Senior Operations Engineer"
    assert row["source"] == "web_manual"
    assert row["stage"] == "scored"
    assert row["relevance_score"] == 8
    assert row["apply_flag"] == 0
    assert row["raw_jd_text"] == "Lead a team of ops engineers…"
    assert row["id"].startswith("web_manual-")
    assert row["loose_fingerprint"] is not None


def test_raw_jd_text_blank_stored_as_null(conn: sqlite3.Connection):
    result = _submit(conn, raw_jd_text="   ")
    row = conn.execute("SELECT raw_jd_text FROM jobs WHERE id=?", (result.job_id,)).fetchone()
    assert row["raw_jd_text"] is None


def test_clean_title_strips_nbsp_and_whitespace(conn: sqlite3.Connection):
    # NBSP (U+00A0) sneaks in via pasted job board titles; clean_title must strip it
    # so the web form produces the same fingerprint as an automated ingest would.
    result = _submit(conn, title="  Senior Operations  Engineer  ")
    row = conn.execute("SELECT title FROM jobs WHERE id=?", (result.job_id,)).fetchone()
    assert row["title"] == "Senior Operations Engineer"


def test_strict_fingerprint_duplicate(conn: sqlite3.Connection):
    first = _submit(conn)
    assert first.status == "ingested"

    second = _submit(conn)  # identical submission — existing row is scored, so resurfaced
    assert second.status == "resurfaced"
    assert second.job_id == first.job_id

    count = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    assert count == 1


def test_url_duplicate(conn: sqlite3.Connection):
    first = _submit(conn)
    # Same URL, different title/location → strict fingerprint misses, URL matches;
    # existing row is scored so returns resurfaced
    second = _submit(
        conn,
        title="Operations Manager",
        location="Remote",
    )
    assert second.status == "resurfaced"
    assert second.job_id == first.job_id


def test_tier2_loose_dedup_when_existing_has_coarse_location(conn: sqlite3.Connection):
    # Existing row has coarse location ("" / "US"); new row comes in with a
    # specific city for the same (company, title). Tier 2 should match —
    # this is the cross-source syndication case from #182 Bug C.
    first = _submit(conn, location="United States", url="https://greenhouse.io/a/1")
    second = _submit(conn, location="Barstow, TX", url="https://linkedin.com/jobs/999")
    assert second.status == "resurfaced"
    assert second.job_id == first.job_id


def test_tier2_loose_dedup_when_incoming_has_coarse_location(conn: sqlite3.Connection):
    _submit(conn, location="Barstow, TX", url="https://greenhouse.io/a/1")
    second = _submit(conn, location="", url="https://linkedin.com/jobs/999")
    assert second.status == "resurfaced"


def test_distinct_cities_do_not_collapse(conn: sqlite3.Connection):
    # Both rows have specific (non-coarse) locations — they are genuinely
    # distinct reqs (site manager in Barstow vs Prineville). Must NOT match
    # on Tier 2.
    first = _submit(conn, location="Barstow, TX", url="https://greenhouse.io/a/1")
    second = _submit(conn, location="Prineville, OR", url="https://greenhouse.io/a/2")
    assert first.status == "ingested"
    assert second.status == "ingested"
    count = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    assert count == 2


def test_source_label_threaded_through(conn: sqlite3.Connection):
    result = _submit(conn, source="manual_form")  # legacy script identifier
    row = conn.execute("SELECT source FROM jobs WHERE id=?", (result.job_id,)).fetchone()
    assert row["source"] == "manual_form"
    assert result.job_id.startswith("manual_form-")


def _insert_existing(
    conn: sqlite3.Connection,
    *,
    stage: str,
    score: int = 5,
    company: str = "Acme Data Centers",
    title: str = "Senior Operations Engineer",
    location: str = "United States",
    reject_reason: str = "",
    folder: str | None = None,
) -> sqlite3.Row:
    """Insert a pre-existing job at a given stage (imitates a row triage or a
    prior ingest created). Uses coarse location so loose-dedup fires on re-submit."""
    co = clean_company(company)
    ti = clean_title(title)
    fp = fingerprint(ti, co, location)
    lfp = loose_fingerprint(ti, co)
    job_id = f"triage-{fp}"
    conn.execute(
        """INSERT INTO jobs
           (id, fingerprint, loose_fingerprint, url, title, company, location, source,
            relevance_score, stage, apply_flag, reject_reason, prep_folder_path)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'triage', ?, ?, 0, ?, ?)""",
        (job_id, fp, lfp, f"https://example.com/{fp}", ti, co, location, score, stage, reject_reason, folder),
    )
    conn.commit()
    return conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()


class TestHandleDuplicate:
    """_handle_duplicate branch tests — each exercises one stage category."""

    def test_applied_stage_returns_already_applied(self, conn):
        _insert_existing(conn, stage="applied", score=8)
        result = _submit(conn, location="United States")
        assert result.status == "already_applied"
        assert result.existing_stage == "applied"
        # No new row
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1

    def test_interview_stage_returns_already_applied(self, conn):
        _insert_existing(conn, stage="interview", score=8)
        result = _submit(conn, location="United States")
        assert result.status == "already_applied"

    def test_offer_stage_returns_already_applied(self, conn):
        _insert_existing(conn, stage="offer", score=8)
        result = _submit(conn, location="United States")
        assert result.status == "already_applied"

    def test_withdrawn_stage_returns_already_applied(self, conn):
        # DB stores 'withdrawn' (per the jobs.stage CHECK); 'withdrew' is not a
        # legal stage value and never reaches the DB (#894).
        _insert_existing(conn, stage="withdrawn", score=8)
        result = _submit(conn, location="United States")
        assert result.status == "already_applied"

    def test_withdrawn_fallback_stage_returns_already_applied(self, conn):
        # withdrawn_fallback (#358) is a post-application stage parked in the
        # operator's fallback queue. Re-ingesting it must report already_applied,
        # not resurface (which would bump score + overwrite fields). (#894)
        _insert_existing(conn, stage="withdrawn_fallback", score=8)
        result = _submit(conn, location="United States")
        assert result.status == "already_applied"

    def test_not_selected_returns_not_selected_with_folder(self, conn, tmp_path):
        folder = str(tmp_path / "companies" / "_applied" / "Acme_Senior_2026-01-01_120000")
        _insert_existing(conn, stage="not_selected", score=8, folder=folder)
        result = _submit(conn, location="United States")
        assert result.status == "not_selected"
        assert result.existing_stage == "not_selected"
        assert result.prep_folder_path == folder
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1

    def test_rejected_returns_resurfaced_and_updates_stage(self, conn):
        existing = _insert_existing(conn, stage="rejected", score=4, reject_reason="Low Fit Score")
        # Seed a feedback_log row that should be deleted
        conn.execute(
            "INSERT INTO feedback_log (job_id, title, company, relevance_score, reject_reason)"
            " VALUES (?, 'Senior Operations Engineer', 'Acme Data Centers', 4, 'Low Fit Score')",
            (existing["id"],),
        )
        conn.commit()
        result = _submit(conn, location="United States")
        assert result.status == "resurfaced"
        assert result.existing_stage == "rejected"
        row = conn.execute("SELECT stage, relevance_score, reject_reason FROM jobs").fetchone()
        assert row["stage"] == "scored"
        assert row["relevance_score"] == 8
        assert row["reject_reason"] == ""
        assert conn.execute("SELECT COUNT(*) FROM feedback_log").fetchone()[0] == 0

    def test_waitlisted_returns_resurfaced_and_updates_stage(self, conn):
        _insert_existing(conn, stage="waitlisted", score=7)
        result = _submit(conn, location="United States")
        assert result.status == "resurfaced"
        assert result.existing_stage == "waitlisted"
        row = conn.execute("SELECT stage, relevance_score FROM jobs").fetchone()
        assert row["stage"] == "scored"
        assert row["relevance_score"] == 8

    @pytest.mark.parametrize(
        ("stage", "writer"), [("rejected", "un_reject_job"), ("waitlisted", "reactivate_from_ingest")]
    )
    def test_a_prep_claim_between_the_read_and_the_write_is_not_overwritten(self, conn, monkeypatch, stage, writer):
        """#1424: the row is claimed for prep after ingest read it. The stage write misses, the row is
        re-read and refreshed in place (the active-job path), and the claim stands."""
        existing = _insert_existing(conn, stage=stage, score=4, reject_reason="Low Fit Score")
        real = getattr(ingest_mod, writer)

        def _claimed_first(c, row, fields, **kw):
            c.execute("UPDATE jobs SET stage='prep_in_progress' WHERE id=?", (existing["id"],))
            c.execute("INSERT INTO background_tasks (job_id, kind) VALUES (?, 'prep')", (existing["id"],))
            c.commit()
            return real(c, row, fields, **kw)

        monkeypatch.setattr(ingest_mod, writer, _claimed_first)

        result = _submit(conn, location="United States")

        assert result.status == "resurfaced"
        assert result.existing_stage == "prep_in_progress"  # built from the fresh read, not the stale one
        row = conn.execute("SELECT stage, relevance_score, scored_by FROM jobs").fetchone()
        assert (row["stage"], row["relevance_score"], row["scored_by"]) == ("prep_in_progress", 8, "operator")
        assert conn.execute("SELECT COUNT(*) FROM audit_log WHERE field_changed='stage'").fetchone()[0] == 0

    def _race_after_read(self, conn, monkeypatch, existing_id, sql, *, running_task=False):
        """Run ``sql`` once, just before the waitlisted write: a move that lands after ingest read the row."""
        real = ingest_mod.reactivate_from_ingest

        def _moved_first(c, row, fields, **kw):
            c.execute(sql, (existing_id,))
            if running_task:
                c.execute("INSERT INTO background_tasks (job_id, kind) VALUES (?, 'prep')", (existing_id,))
            c.commit()
            return real(c, row, fields, **kw)

        monkeypatch.setattr(ingest_mod, "reactivate_from_ingest", _moved_first)

    def test_a_reject_landing_after_the_read_is_routed_as_rejected(self, conn, monkeypatch):
        """#1424: waitlisted when read, rejected by the time of the write. The fresh read takes the
        rejected branch; the result names the stage it found, and the row is not left half-written."""
        existing = _insert_existing(conn, stage="waitlisted", score=4)
        self._race_after_read(conn, monkeypatch, existing["id"], "UPDATE jobs SET stage='rejected' WHERE id=?")

        result = _submit(conn, location="United States")

        assert (result.status, result.existing_stage) == ("resurfaced", "rejected")
        row = conn.execute("SELECT stage, relevance_score, reject_reason FROM jobs").fetchone()
        assert (row["stage"], row["relevance_score"], row["reject_reason"]) == ("scored", 8, "")

    def test_a_row_that_stays_blocked_is_left_untouched(self, conn, monkeypatch):
        """Rejected with a prep task running: both routes miss, nothing is written (no score bump on a rejected row)."""
        existing = _insert_existing(conn, stage="rejected", score=4, reject_reason="Low Fit Score")
        conn.execute("INSERT INTO background_tasks (job_id, kind) VALUES (?, 'prep')", (existing["id"],))
        conn.commit()

        result = _submit(conn, location="United States")

        assert (result.status, result.existing_stage) == ("duplicate", "rejected")
        row = conn.execute("SELECT stage, relevance_score, scored_by FROM jobs").fetchone()
        assert (row["stage"], row["relevance_score"], row["scored_by"]) == ("rejected", 4, "")
        assert conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0

    def test_an_apply_landing_after_the_read_answers_already_applied(self, conn, monkeypatch):
        existing = _insert_existing(conn, stage="waitlisted", score=4)
        self._race_after_read(conn, monkeypatch, existing["id"], "UPDATE jobs SET stage='applied' WHERE id=?")
        # The applied write also holds a running task, so the first route misses.
        conn.execute("INSERT INTO background_tasks (job_id, kind) VALUES (?, 'prep')", (existing["id"],))
        conn.commit()

        result = _submit(conn, location="United States")

        assert (result.status, result.existing_stage) == ("already_applied", "applied")
        row = conn.execute("SELECT stage, relevance_score FROM jobs").fetchone()
        assert (row["stage"], row["relevance_score"]) == ("applied", 4)

    def test_scored_low_returns_resurfaced_and_bumps_score(self, conn):
        _insert_existing(conn, stage="scored", score=4)
        result = _submit(conn, location="United States")
        assert result.status == "resurfaced"
        row = conn.execute("SELECT relevance_score FROM jobs").fetchone()
        assert row["relevance_score"] == 8

    def test_manual_review_returns_resurfaced_and_promotes_stage(self, conn):
        _insert_existing(conn, stage="manual_review", score=6)
        result = _submit(conn, location="United States")
        assert result.status == "resurfaced"
        row = conn.execute("SELECT stage FROM jobs").fetchone()
        assert row["stage"] == "scored"

    def test_field_overwrite_on_resurface(self, conn):
        _insert_existing(conn, stage="rejected", score=4)
        result = _submit(conn, location="United States", raw_jd_text="Brand new JD content")
        assert result.status == "resurfaced"
        row = conn.execute("SELECT raw_jd_text FROM jobs").fetchone()
        assert row["raw_jd_text"] == "Brand new JD content"

    @pytest.mark.parametrize("stage", ["scored", "briefing_ready"])
    def test_resubmit_with_a_description_replaces_the_stored_one(self, conn, stage):
        """A prep-failure notice tells the user to add the job again with its
        description pasted in (#1447); that must replace the stored description."""
        _insert_existing(conn, stage=stage, score=8)
        conn.execute("UPDATE jobs SET raw_jd_text=''")
        conn.commit()
        result = _submit(conn, location="United States", raw_jd_text="The pasted description")
        assert result.status == "resurfaced"
        row = conn.execute("SELECT raw_jd_text, stage FROM jobs").fetchone()
        assert row["raw_jd_text"] == "The pasted description"
        assert row["stage"] == stage

    def test_fingerprint_populated_on_result(self, conn):
        _insert_existing(conn, stage="applied", score=8)
        result = _submit(conn, location="United States")
        assert result.fingerprint is not None

    def test_fingerprint_populated_on_fresh_insert(self, conn):
        result = _submit(conn)
        assert result.fingerprint is not None


class TestArchivedDuplicate:
    """#1465: submitting the posting of an archived job again brings it back; only the flag changes
    on the paths that promise "no stage mutation"."""

    ARCHIVED_AT = "2026-03-11T10:00:00+00:00"

    def _archive(self, conn: sqlite3.Connection, job_id: str, batch: str | None = None) -> None:
        conn.execute("UPDATE jobs SET archived_at=?, archive_batch=? WHERE id=?", (self.ARCHIVED_AT, batch, job_id))
        conn.commit()

    def _archive_audit(self, conn: sqlite3.Connection) -> list[tuple]:
        return [
            tuple(r)
            for r in conn.execute(
                "SELECT field_changed, old_value, new_value, changed_by FROM audit_log "
                "WHERE field_changed='archived' ORDER BY id"
            )
        ]

    @pytest.mark.parametrize(
        ("stage", "status", "stage_after"),
        [
            ("scored", "resurfaced", "scored"),
            ("rejected", "resurfaced", "scored"),
            ("waitlisted", "resurfaced", "scored"),
            ("applied", "already_applied", "applied"),
            ("not_selected", "not_selected", "not_selected"),
        ],
    )
    def test_the_flag_is_cleared_for_every_duplicate_outcome(self, conn, stage, status, stage_after):
        existing = _insert_existing(conn, stage=stage, score=7)
        self._archive(conn, existing["id"], batch="sweep-1")

        result = _submit(conn, location="United States")

        assert result.status == status
        assert result.unarchived is True
        row = conn.execute("SELECT stage, archived_at, archive_batch FROM jobs").fetchone()
        assert (row["archived_at"], row["archive_batch"]) == (None, None)
        assert row["stage"] == stage_after
        assert self._archive_audit(conn) == [("archived", "1", "0", "ingest")]
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1

    def test_an_archived_applied_job_gets_no_stage_mutation(self, conn):
        existing = _insert_existing(conn, stage="applied", score=7)
        self._archive(conn, existing["id"])
        before = tuple(conn.execute("SELECT stage, relevance_score, url, updated_at FROM jobs").fetchone())

        _submit(conn, location="United States", url="https://example.com/changed")

        assert tuple(conn.execute("SELECT stage, relevance_score, url, updated_at FROM jobs").fetchone()) == before
        assert conn.execute("SELECT COUNT(*) FROM audit_log WHERE field_changed='stage'").fetchone()[0] == 0

    @pytest.mark.parametrize("how", ["strict", "url", "loose"])
    def test_a_strict_url_and_loose_match_each_clear_the_flag(self, conn, how):
        first = _submit(conn, location="United States", url="https://greenhouse.io/a/1")
        self._archive(conn, first.job_id)
        kwargs = {
            "strict": {"location": "United States", "url": "https://greenhouse.io/a/1"},
            "url": {"location": "Remote", "title": "Operations Manager", "url": "https://greenhouse.io/a/1"},
            "loose": {"location": "Barstow, TX", "url": "https://linkedin.com/jobs/999"},
        }[how]

        result = _submit(conn, **kwargs)

        assert result.job_id == first.job_id
        assert result.unarchived is True
        assert conn.execute("SELECT archived_at FROM jobs").fetchone()[0] is None
        assert self._archive_audit(conn) == [("archived", "1", "0", "ingest")]

    def test_a_job_that_is_not_archived_reports_nothing_unarchived(self, conn):
        _insert_existing(conn, stage="scored", score=7)
        result = _submit(conn, location="United States")
        assert result.status == "resurfaced"
        assert result.unarchived is False
        assert self._archive_audit(conn) == []

    def test_a_fresh_insert_is_not_unarchived(self, conn):
        assert _submit(conn).unarchived is False

    def test_the_flag_is_cleared_when_the_stage_write_misses_twice(self, conn, monkeypatch):
        """The duplicate answer built after two misses still tells the user the job came back."""
        existing = _insert_existing(conn, stage="scored", score=7)
        self._archive(conn, existing["id"])
        monkeypatch.setattr(ingest_mod, "_route_duplicate", lambda *a, **k: None)

        result = _submit(conn, location="United States")

        assert result.status == "duplicate"
        assert result.unarchived is True
        assert conn.execute("SELECT archived_at FROM jobs").fetchone()[0] is None
