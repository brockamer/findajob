"""Unit tests for scripts/watchdog.py — stuck-task cleanup.

After M6 the watchdog reads ``background_tasks`` rows instead of
``jobs.stage_updated`` heuristics. Per-kind timeouts come from
:data:`findajob.background_tasks.KIND_TIMEOUT_MINUTES`.
"""

import json
import os
import sqlite3
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from findajob import actions, audit
from findajob.background_tasks import KIND_TIMEOUT_MINUTES, record_start
from findajob.db.migrate import apply_pending

# scripts/ isn't on sys.path by default; tests need watchdog importable.
SCRIPTS = Path(__file__).parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import watchdog  # noqa: E402


@pytest.fixture(autouse=True)
def _no_real_env_file(monkeypatch):
    """watchdog.main() loads data/.env (#1393); keep a real checkout's keys out of the test process."""
    monkeypatch.setattr(watchdog, "load_env", lambda *a, **k: {})


@pytest.fixture()
def db(tmp_path):
    """Open a tmp DB seeded by the production migration runner.

    Pre-M6 this fixture used a hand-written schema that lacked
    ``background_tasks``. Post-M6 we use the same runner production
    uses so the watchdog sees the real schema.
    """
    db_path = tmp_path / "wd.db"
    conn = sqlite3.connect(str(db_path))
    apply_pending(conn)
    conn.row_factory = sqlite3.Row
    yield conn
    conn.close()


@pytest.fixture(autouse=True)
def _patch_log(tmp_path, monkeypatch):
    log_path = tmp_path / "events.jsonl"
    monkeypatch.setattr(audit, "LOG_PATH", str(log_path))
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    return log_path


def _read_events(log_path: Path) -> list[dict]:
    if not log_path.exists():
        return []
    return [json.loads(line) for line in log_path.read_text().splitlines() if line.strip()]


def _insert_job(conn, *, stage: str = "prep_in_progress") -> str:
    """Insert a jobs row and return its id."""
    job_id = str(uuid.uuid4())[:8]
    stage_updated = datetime.now(UTC).isoformat()
    conn.execute(
        """INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, stage_updated)
           VALUES (?, ?, ?, 'Ops', 'Acme', 'manual', ?, ?)""",
        (job_id, f"fp_{job_id}", f"https://example.com/{job_id}", stage, stage_updated),
    )
    conn.commit()
    return job_id


def _backdate_task(conn, task_id: int, *, minutes_ago: int) -> None:
    """Push a background_tasks row's started_at into the past so find_stuck sees it."""
    cutoff = (datetime.now(UTC) - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("UPDATE background_tasks SET started_at=? WHERE id=?", (cutoff, task_id))
    conn.commit()


# ── reap_prep ────────────────────────────────────────────────────────────


def test_reap_prep_marks_failed_and_resets_jobs_stage(db, _patch_log):
    """A stuck prep background_tasks row past the kind timeout → both
    the row is marked failed AND the corresponding jobs.stage rolls
    back to scored via reset_prep_to_scored."""
    job_id = _insert_job(db, stage="prep_in_progress")
    task_id = record_start(db, job_id=job_id, kind="prep", pid=99)
    _backdate_task(db, task_id, minutes_ago=KIND_TIMEOUT_MINUTES["prep"] + 1)

    count = watchdog.reap_prep(db)

    assert count == 1
    job_stage = db.execute("SELECT stage FROM jobs WHERE id=?", (job_id,)).fetchone()["stage"]
    assert job_stage == "scored"
    task_status = db.execute("SELECT status FROM background_tasks WHERE id=?", (task_id,)).fetchone()["status"]
    assert task_status == "failed"


@pytest.mark.parametrize("start", ["scored", "briefing_ready"])
def test_a_watchdog_stop_returns_to_the_start(db, tmp_path, start):
    """#1584: a research redo stopped at the time limit goes back to its starting stage, old folder kept."""
    folder = tmp_path / "companies" / "Acme_1"
    folder.mkdir(parents=True)
    (folder / "Tester Briefing - Acme - Ops - 1.md").write_text("# Briefing")
    job_id = _insert_job(db, stage=start)
    db.execute("UPDATE jobs SET prep_folder_path=? WHERE id=?", (str(folder), job_id))
    db.commit()
    claim = {"from_stages": (start,), "audit_old_value": start, "changed_by": actions.RESEARCH_REDO}
    assert actions.claim_prep_slot(db, job_id, **claim) == "claimed"
    task_id = record_start(db, job_id=job_id, kind="prep")
    _backdate_task(db, task_id, minutes_ago=KIND_TIMEOUT_MINUTES["prep"] + 1)

    assert watchdog.reap_prep(db) == 1

    row = db.execute("SELECT stage, prep_folder_path FROM jobs WHERE id=?", (job_id,)).fetchone()
    assert tuple(row) == (start, str(folder))
    assert db.execute("SELECT status FROM background_tasks WHERE id=?", (task_id,)).fetchone()[0] == "failed"


def test_reap_prep_leaves_fresh_rows_alone(db, _patch_log):
    """A prep row inside the timeout window is not reaped."""
    job_id = _insert_job(db, stage="prep_in_progress")
    task_id = record_start(db, job_id=job_id, kind="prep")
    # default started_at = now → fresh

    count = watchdog.reap_prep(db)

    assert count == 0
    assert db.execute("SELECT status FROM background_tasks WHERE id=?", (task_id,)).fetchone()["status"] == "running"
    assert db.execute("SELECT stage FROM jobs WHERE id=?", (job_id,)).fetchone()["stage"] == "prep_in_progress"


def test_reap_prep_does_not_touch_other_kinds(db, _patch_log):
    """A stuck interview_prep row is not reaped by reap_prep."""
    job_id = _insert_job(db)
    task_id = record_start(db, job_id=job_id, kind="interview_prep")
    _backdate_task(db, task_id, minutes_ago=KIND_TIMEOUT_MINUTES["interview_prep"] + 1)

    count = watchdog.reap_prep(db)

    assert count == 0
    assert db.execute("SELECT status FROM background_tasks WHERE id=?", (task_id,)).fetchone()["status"] == "running"


def test_reap_prep_writes_audit_log_entry(db, _patch_log):
    """The stage transition still routes through findajob.actions, so
    the audit_log entry is written. Ensures the operator-visible
    history continues to record watchdog-driven resets."""
    job_id = _insert_job(db, stage="prep_in_progress")
    task_id = record_start(db, job_id=job_id, kind="prep")
    _backdate_task(db, task_id, minutes_ago=120)

    watchdog.reap_prep(db)

    audit_row = db.execute(
        "SELECT old_value, new_value FROM audit_log WHERE job_id=? AND field_changed='stage'",
        (job_id,),
    ).fetchone()
    assert audit_row is not None
    assert audit_row["old_value"] == "prep_in_progress"
    assert audit_row["new_value"] == "scored"


# ── reap_interview_prep ──────────────────────────────────────────────────


def test_reap_interview_prep_marks_failed_only(db, _patch_log):
    """interview_prep doesn't move jobs.stage to a transient state, so
    the watchdog only marks the row failed; jobs.stage is untouched."""
    job_id = _insert_job(db, stage="interview")
    task_id = record_start(db, job_id=job_id, kind="interview_prep")
    _backdate_task(db, task_id, minutes_ago=KIND_TIMEOUT_MINUTES["interview_prep"] + 1)

    count = watchdog.reap_interview_prep(db)

    assert count == 1
    task_status = db.execute("SELECT status FROM background_tasks WHERE id=?", (task_id,)).fetchone()["status"]
    assert task_status == "failed"
    job_stage = db.execute("SELECT stage FROM jobs WHERE id=?", (job_id,)).fetchone()["stage"]
    assert job_stage == "interview"


# ── reap_speculative_research ────────────────────────────────────────────


def test_reap_speculative_research_marks_both_surfaces(db, _patch_log):
    """The two-surface update: background_tasks row → failed AND
    speculative_requests row → status='failed' with error_message."""
    cur = db.execute("INSERT INTO speculative_requests (company, status) VALUES ('AcmeCorp', 'researching')")
    request_id = cur.lastrowid
    db.commit()

    task_id = record_start(db, job_id=str(request_id), kind="speculative_research")
    _backdate_task(db, task_id, minutes_ago=KIND_TIMEOUT_MINUTES["speculative_research"] + 1)

    count = watchdog.reap_speculative_research(db)

    assert count == 1
    assert db.execute("SELECT status FROM background_tasks WHERE id=?", (task_id,)).fetchone()["status"] == "failed"
    spec_row = db.execute("SELECT status, error_message FROM speculative_requests WHERE id=?", (request_id,)).fetchone()
    assert spec_row["status"] == "failed"
    assert "timed out" in (spec_row["error_message"] or "").lower()


def test_reap_speculative_research_skips_already_finished(db, _patch_log):
    """A speculative_requests row that completed naturally
    (status='ready_for_review') is not clobbered even if its
    background_tasks row is somehow stuck."""
    cur = db.execute("INSERT INTO speculative_requests (company, status) VALUES ('Done', 'ready_for_review')")
    request_id = cur.lastrowid
    db.commit()

    task_id = record_start(db, job_id=str(request_id), kind="speculative_research")
    _backdate_task(db, task_id, minutes_ago=120)

    watchdog.reap_speculative_research(db)

    # background_tasks row is marked failed (the row is genuinely stuck),
    # but speculative_requests stays at ready_for_review (the WHERE guard).
    assert db.execute("SELECT status FROM background_tasks WHERE id=?", (task_id,)).fetchone()["status"] == "failed"
    assert (
        db.execute("SELECT status FROM speculative_requests WHERE id=?", (request_id,)).fetchone()["status"]
        == "ready_for_review"
    )


# ── main() ────────────────────────────────────────────────────────────────


class _ConnWrapper:
    """Proxy that forwards to the real connection but no-ops close() so the
    in-memory DB survives main()'s finally clause."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def __getattr__(self, name: str):  # type: ignore[no-untyped-def]
        return getattr(self._conn, name)

    def close(self) -> None:
        pass


def test_main_emits_watchdog_run_event(db, monkeypatch, _patch_log):
    """main() drives all three reapers + the orphan sweep, emits one
    watchdog_run event with per-kind counts."""
    job_id = _insert_job(db, stage="prep_in_progress")
    task_id = record_start(db, job_id=job_id, kind="prep")
    _backdate_task(db, task_id, minutes_ago=120)

    monkeypatch.setattr(watchdog, "connect", lambda *a, **kw: _ConnWrapper(db))

    watchdog.main()

    events = _read_events(_patch_log)
    watchdog_events = [e for e in events if e["event"] == "watchdog_run"]
    assert len(watchdog_events) == 1
    e = watchdog_events[0]
    assert e["stale_reset"] == 1
    assert e["interview_failed"] == 0
    assert e["speculative_failed"] == 0


def test_empty_db_emits_zero_count(db, monkeypatch, _patch_log):
    monkeypatch.setattr(watchdog, "connect", lambda *a, **kw: _ConnWrapper(db))

    watchdog.main()

    events = _read_events(_patch_log)
    watchdog_events = [e for e in events if e["event"] == "watchdog_run"]
    assert len(watchdog_events) == 1
    assert watchdog_events[0]["stale_reset"] == 0


# ── sweep_orphan_folders ──────────────────────────────────────────────────


def test_sweep_orphan_folders_moves_untracked_old_folder(db, tmp_path, monkeypatch):
    """Folder on disk with no jobs row pointing at it AND mtime > 2h → moved to .stale/."""
    monkeypatch.setattr(watchdog, "BASE", str(tmp_path))
    companies = tmp_path / "companies"
    companies.mkdir()
    orphan = companies / "Acme_Director_Of_Ops_2026-04-23_120000"
    orphan.mkdir()
    # backdate mtime to 3h ago
    old_ts = (datetime.now(UTC) - timedelta(hours=3)).timestamp()
    import os

    os.utime(orphan, (old_ts, old_ts))

    count = watchdog.sweep_orphan_folders(db)

    assert count == 1
    assert not orphan.exists()
    assert (companies / ".stale" / orphan.name).is_dir()


def test_sweep_orphan_folders_skips_in_flight_prep(db, tmp_path, monkeypatch):
    """Fresh folder (mtime < 2h) is left alone — could be an in-flight prep."""
    monkeypatch.setattr(watchdog, "BASE", str(tmp_path))
    companies = tmp_path / "companies"
    companies.mkdir()
    fresh = companies / "Acme_In_Flight_2026-04-30_120000"
    fresh.mkdir()
    # mtime is current time (just created) — well within the 2h grace

    count = watchdog.sweep_orphan_folders(db)

    assert count == 0
    assert fresh.is_dir()
    assert not (companies / ".stale").exists()


def test_sweep_orphan_folders_skips_db_tracked_folder(db, tmp_path, monkeypatch):
    """Folder whose path appears in jobs.prep_folder_path is NOT swept."""
    monkeypatch.setattr(watchdog, "BASE", str(tmp_path))
    companies = tmp_path / "companies"
    companies.mkdir()
    tracked = companies / "Acme_Tracked_2026-04-23_120000"
    tracked.mkdir()
    old_ts = (datetime.now(UTC) - timedelta(hours=3)).timestamp()
    import os

    os.utime(tracked, (old_ts, old_ts))

    db.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, prep_folder_path) "
        "VALUES (?, 'fp1', 'http://x', 'Director', 'Acme', 'manual', 'materials_drafted', ?)",
        (str(uuid.uuid4()), str(tracked)),
    )
    db.commit()

    count = watchdog.sweep_orphan_folders(db)

    assert count == 0
    assert tracked.is_dir()


def test_sweep_orphan_folders_ignores_underscore_and_dot_dirs(db, tmp_path, monkeypatch):
    """_applied/, _rejected/, .stale/ etc. are stage holders — never swept."""
    monkeypatch.setattr(watchdog, "BASE", str(tmp_path))
    companies = tmp_path / "companies"
    companies.mkdir()
    for name in ("_applied", "_rejected", "_waitlisted", ".stale"):
        (companies / name).mkdir()
        old_ts = (datetime.now(UTC) - timedelta(hours=3)).timestamp()
        import os

        os.utime(companies / name, (old_ts, old_ts))

    count = watchdog.sweep_orphan_folders(db)

    assert count == 0
    for name in ("_applied", "_rejected", "_waitlisted", ".stale"):
        assert (companies / name).is_dir()


def test_sweep_orphan_folders_does_not_clobber_existing_stale_entry(db, tmp_path, monkeypatch):
    """If .stale/ already has a folder with the same name (sweep ran before),
    don't overwrite — log and skip."""
    monkeypatch.setattr(watchdog, "BASE", str(tmp_path))
    companies = tmp_path / "companies"
    companies.mkdir()
    name = "Acme_Dup_2026-04-23_120000"
    orphan = companies / name
    orphan.mkdir()
    (orphan / "marker_new.txt").write_text("new")
    old_ts = (datetime.now(UTC) - timedelta(hours=3)).timestamp()
    import os

    os.utime(orphan, (old_ts, old_ts))
    # Pre-existing .stale entry with the same name
    stale_existing = companies / ".stale" / name
    stale_existing.mkdir(parents=True)
    (stale_existing / "marker_old.txt").write_text("old")

    count = watchdog.sweep_orphan_folders(db)

    assert count == 0  # skipped, not moved
    assert orphan.is_dir()
    # Existing .stale entry unchanged
    assert (stale_existing / "marker_old.txt").read_text() == "old"
    assert not (stale_existing / "marker_new.txt").exists()


def test_sweep_orphan_folders_handles_missing_companies_dir(db, tmp_path, monkeypatch):
    """If companies/ doesn't exist, return 0 without raising."""
    monkeypatch.setattr(watchdog, "BASE", str(tmp_path))
    # companies/ deliberately not created
    assert watchdog.sweep_orphan_folders(db) == 0


# ── reap_prep_phase_b (#691) ──────────────────────────────────────────────


def _insert_job_with_folder(conn, *, stage: str, prep_folder_path: str) -> str:
    """Insert a jobs row including prep_folder_path so the Phase B reaper's
    folder-preservation invariant can be exercised."""
    job_id = str(uuid.uuid4())[:8]
    stage_updated = datetime.now(UTC).isoformat()
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, stage_updated, prep_folder_path) "
        "VALUES (?, ?, ?, 'Ops', 'Acme', 'manual', ?, ?, ?)",
        (job_id, f"fp_{job_id}", f"https://example.com/{job_id}", stage, stage_updated, prep_folder_path),
    )
    conn.commit()
    return job_id


def test_reap_prep_phase_b_resets_to_briefing_ready(db, _patch_log):
    """A stuck prep_phase_b row past the kind timeout → background_tasks row
    marked failed AND jobs.stage rolls back to briefing_ready (NOT scored).
    Critically, prep_folder_path is preserved so the operator can re-try
    Phase B without re-paying Phase A."""
    job_id = _insert_job_with_folder(db, stage="prep_in_progress", prep_folder_path="/tmp/prep_folder_xyz")
    task_id = record_start(db, job_id=job_id, kind="prep_phase_b", pid=99)
    _backdate_task(db, task_id, minutes_ago=KIND_TIMEOUT_MINUTES["prep_phase_b"] + 1)

    count = watchdog.reap_prep_phase_b(db)

    assert count == 1
    row = db.execute("SELECT stage, prep_folder_path FROM jobs WHERE id=?", (job_id,)).fetchone()
    assert row["stage"] == "briefing_ready"
    assert row["prep_folder_path"] == "/tmp/prep_folder_xyz", "Phase B reaper must preserve briefing folder"
    task_status = db.execute("SELECT status FROM background_tasks WHERE id=?", (task_id,)).fetchone()["status"]
    assert task_status == "failed"


def test_reap_prep_phase_b_leaves_fresh_rows_alone(db, _patch_log):
    """A prep_phase_b row inside the timeout window is not reaped."""
    job_id = _insert_job_with_folder(db, stage="prep_in_progress", prep_folder_path="/tmp/x")
    task_id = record_start(db, job_id=job_id, kind="prep_phase_b")
    # default started_at = now → fresh

    count = watchdog.reap_prep_phase_b(db)

    assert count == 0
    assert db.execute("SELECT status FROM background_tasks WHERE id=?", (task_id,)).fetchone()["status"] == "running"
    assert db.execute("SELECT stage FROM jobs WHERE id=?", (job_id,)).fetchone()["stage"] == "prep_in_progress"


def test_reap_prep_phase_b_does_not_touch_prep_kind(db, _patch_log):
    """A stuck kind='prep' row is left for reap_prep — different reset target.

    Regression cover for the bug this whole arc avoids: if reap_prep_phase_b
    swept up plain 'prep' rows too, Phase A subprocess crashes would land
    in briefing_ready (with an empty folder) instead of scored.
    """
    job_id = _insert_job_with_folder(db, stage="prep_in_progress", prep_folder_path="/tmp/y")
    task_id = record_start(db, job_id=job_id, kind="prep")
    _backdate_task(db, task_id, minutes_ago=KIND_TIMEOUT_MINUTES["prep"] + 1)

    count = watchdog.reap_prep_phase_b(db)

    assert count == 0
    assert db.execute("SELECT status FROM background_tasks WHERE id=?", (task_id,)).fetchone()["status"] == "running"
    # Stage still prep_in_progress (would become 'scored' under reap_prep, not 'briefing_ready' here)
    assert db.execute("SELECT stage FROM jobs WHERE id=?", (job_id,)).fetchone()["stage"] == "prep_in_progress"


def test_reap_prep_phase_b_writes_audit_log_entry(db, _patch_log):
    """The phase-B-specific transition is recorded so operator-visible
    history distinguishes 'Phase A crashed' from 'Phase B crashed'."""
    job_id = _insert_job_with_folder(db, stage="prep_in_progress", prep_folder_path="/tmp/z")
    task_id = record_start(db, job_id=job_id, kind="prep_phase_b")
    _backdate_task(db, task_id, minutes_ago=120)

    watchdog.reap_prep_phase_b(db)

    audit_row = db.execute(
        "SELECT old_value, new_value FROM audit_log WHERE job_id=? AND field_changed='stage'",
        (job_id,),
    ).fetchone()
    assert audit_row is not None
    assert audit_row["old_value"] == "prep_in_progress"
    assert audit_row["new_value"] == "briefing_ready"


# ── reap_briefing_ready_stale (#691) ──────────────────────────────────────


def _backdate_stage(conn, job_id: str, *, hours_ago: int) -> None:
    """Push a jobs row's stage_updated into the past so the briefing-stale
    reaper sees it as overdue."""
    past = (datetime.now(UTC) - timedelta(hours=hours_ago)).isoformat()
    conn.execute("UPDATE jobs SET stage_updated=? WHERE id=?", (past, job_id))
    conn.commit()


_WINDOW_H = watchdog.BRIEFING_READY_WINDOW_DEFAULT_DAYS * 24
"""The default decision window in hours (#1222: 14 days, was 48h under #691)."""


@pytest.fixture(autouse=True)
def _clear_window_env(monkeypatch):
    """Each test starts from the default window; tests that need an override set it."""
    monkeypatch.delenv(watchdog.BRIEFING_READY_WINDOW_ENV, raising=False)


def test_reap_briefing_ready_stale_resets_after_window(db, _patch_log):
    """A briefing_ready job whose stage_updated is older than the decision
    window resets to scored, preserving prep_folder_path so a re-flag
    resurfaces the existing briefing."""
    job_id = _insert_job_with_folder(db, stage="briefing_ready", prep_folder_path="/tmp/briefing_xyz")
    _backdate_stage(db, job_id, hours_ago=_WINDOW_H + 1)

    count = watchdog.reap_briefing_ready_stale(db)

    assert count == 1
    row = db.execute("SELECT stage, prep_folder_path FROM jobs WHERE id=?", (job_id,)).fetchone()
    assert row["stage"] == "scored"
    assert row["prep_folder_path"] == "/tmp/briefing_xyz", "the reaper must preserve the briefing folder"


@pytest.mark.parametrize("hold_reason", [None, "budget"])
def test_reap_briefing_ready_stale_skips_a_queued_job(db, _patch_log, hold_reason):
    """A Write waiting in the prep queue keeps its briefing past the window (#1523)."""
    queued = _insert_job_with_folder(db, stage="briefing_ready", prep_folder_path="/tmp/queued")
    other = _insert_job_with_folder(db, stage="briefing_ready", prep_folder_path="/tmp/other")
    for job_id in (queued, other):
        _backdate_stage(db, job_id, hours_ago=_WINDOW_H + 1)
    db.execute("INSERT INTO prep_queue (job_id, action, hold_reason) VALUES (?, 'write', ?)", (queued, hold_reason))
    db.commit()

    count = watchdog.reap_briefing_ready_stale(db)

    assert count == 1
    assert db.execute("SELECT stage FROM jobs WHERE id=?", (queued,)).fetchone()["stage"] == "briefing_ready"
    assert db.execute("SELECT stage FROM jobs WHERE id=?", (other,)).fetchone()["stage"] == "scored"
    assert [r["job_id"] for r in db.execute("SELECT job_id FROM prep_queue")] == [queued]


def test_reap_briefing_ready_stale_keeps_a_job_queued_after_the_read(db, _patch_log, monkeypatch):
    """The user clicks Write between the reaper's read and its reset (#1523)."""
    job_id = _insert_job_with_folder(db, stage="briefing_ready", prep_folder_path="/tmp/queued")
    _backdate_stage(db, job_id, hours_ago=_WINDOW_H + 1)
    reset = watchdog.reset_briefing_ready_to_scored

    def _queued_first(conn, job_id, reason):
        conn.execute("INSERT INTO prep_queue (job_id, action) VALUES (?, 'write')", (job_id,))
        conn.commit()
        return reset(conn, job_id, reason=reason)

    monkeypatch.setattr(watchdog, "reset_briefing_ready_to_scored", _queued_first)

    assert watchdog.reap_briefing_ready_stale(db) == 0

    assert db.execute("SELECT stage FROM jobs WHERE id=?", (job_id,)).fetchone()["stage"] == "briefing_ready"
    assert [r["job_id"] for r in db.execute("SELECT job_id FROM prep_queue")] == [job_id]


def test_reap_briefing_ready_stale_leaves_fresh_rows_alone(db, _patch_log):
    """A briefing_ready job inside the decision window is not reaped."""
    job_id = _insert_job_with_folder(db, stage="briefing_ready", prep_folder_path="/tmp/fresh")
    _backdate_stage(db, job_id, hours_ago=_WINDOW_H - 2)

    count = watchdog.reap_briefing_ready_stale(db)

    assert count == 0
    assert db.execute("SELECT stage FROM jobs WHERE id=?", (job_id,)).fetchone()["stage"] == "briefing_ready"


def test_reap_briefing_ready_stale_default_window_is_14_days(db, _patch_log):
    """#1222: the 48h window reset briefings before a weekly user saw them.
    With no override, a 3-day-old briefing stays and a 15-day-old one resets."""
    assert watchdog.BRIEFING_READY_WINDOW_DEFAULT_DAYS == 14
    recent = _insert_job_with_folder(db, stage="briefing_ready", prep_folder_path="/tmp/recent")
    _backdate_stage(db, recent, hours_ago=3 * 24)
    old = _insert_job_with_folder(db, stage="briefing_ready", prep_folder_path="/tmp/old")
    _backdate_stage(db, old, hours_ago=15 * 24)

    count = watchdog.reap_briefing_ready_stale(db)

    assert count == 1
    assert db.execute("SELECT stage FROM jobs WHERE id=?", (recent,)).fetchone()["stage"] == "briefing_ready"
    assert db.execute("SELECT stage FROM jobs WHERE id=?", (old,)).fetchone()["stage"] == "scored"


def test_reap_briefing_ready_stale_window_env_override(db, _patch_log, monkeypatch):
    """FINDAJOB_BRIEFING_READY_WINDOW_DAYS sets the window, read on each run."""
    monkeypatch.setenv(watchdog.BRIEFING_READY_WINDOW_ENV, "3")
    inside = _insert_job_with_folder(db, stage="briefing_ready", prep_folder_path="/tmp/inside")
    _backdate_stage(db, inside, hours_ago=2 * 24)
    outside = _insert_job_with_folder(db, stage="briefing_ready", prep_folder_path="/tmp/outside")
    _backdate_stage(db, outside, hours_ago=4 * 24)

    count = watchdog.reap_briefing_ready_stale(db)

    assert count == 1
    assert db.execute("SELECT stage FROM jobs WHERE id=?", (inside,)).fetchone()["stage"] == "briefing_ready"
    assert db.execute("SELECT stage FROM jobs WHERE id=?", (outside,)).fetchone()["stage"] == "scored"


def test_reap_briefing_ready_stale_window_zero_disables(db, _patch_log, monkeypatch):
    """A window of 0 turns the reaper off: briefings wait for the operator."""
    monkeypatch.setenv(watchdog.BRIEFING_READY_WINDOW_ENV, "0")
    job_id = _insert_job_with_folder(db, stage="briefing_ready", prep_folder_path="/tmp/kept")
    _backdate_stage(db, job_id, hours_ago=365 * 24)

    count = watchdog.reap_briefing_ready_stale(db)

    assert count == 0
    assert db.execute("SELECT stage FROM jobs WHERE id=?", (job_id,)).fetchone()["stage"] == "briefing_ready"


@pytest.mark.parametrize("bad", ["two weeks", "-3", "1.5"])
def test_reap_briefing_ready_stale_invalid_window_uses_default(db, _patch_log, monkeypatch, bad):
    """An unparseable or negative value falls back to the default and logs why."""
    monkeypatch.setenv(watchdog.BRIEFING_READY_WINDOW_ENV, bad)
    recent = _insert_job_with_folder(db, stage="briefing_ready", prep_folder_path="/tmp/recent")
    _backdate_stage(db, recent, hours_ago=_WINDOW_H - 2)
    old = _insert_job_with_folder(db, stage="briefing_ready", prep_folder_path="/tmp/old")
    _backdate_stage(db, old, hours_ago=_WINDOW_H + 1)

    count = watchdog.reap_briefing_ready_stale(db)

    assert count == 1
    events = [e for e in _read_events(_patch_log) if e["event"] == "briefing_ready_window_invalid"]
    assert len(events) == 1
    assert events[0]["value"] == bad


def test_reaped_briefing_folder_survives_orphan_sweep_and_quarantine(db, tmp_path, monkeypatch, _patch_log):
    """#1222 AC3: after the reset, the folder is still tracked by prep_folder_path,
    so neither the watchdog orphan sweep nor the prep-start quarantine moves it."""
    from findajob.prep.quarantine import quarantine_stale_prep_folders

    monkeypatch.setattr(watchdog, "BASE", str(tmp_path))
    companies = tmp_path / "companies"
    companies.mkdir()
    folder = companies / "Acme_Ops_2026-10-01_120000"
    folder.mkdir()
    (folder / "Cand Briefing - Acme - Ops - 20261001-120000.md").write_text("# Briefing\n")
    old_ts = (datetime.now(UTC) - timedelta(days=20)).timestamp()
    os.utime(folder, (old_ts, old_ts))
    job_id = _insert_job_with_folder(db, stage="briefing_ready", prep_folder_path=str(folder))
    _backdate_stage(db, job_id, hours_ago=_WINDOW_H + 1)

    assert watchdog.reap_briefing_ready_stale(db) == 1
    assert watchdog.sweep_orphan_folders(db) == 0
    assert quarantine_stale_prep_folders(db, str(companies), "Acme_Ops_", "Acme_Ops_2026-10-13_090000") == []
    assert folder.is_dir()
    assert not (companies / ".stale").exists()


def test_reap_briefing_ready_stale_ignores_other_stages(db, _patch_log):
    """Old jobs at other stages (scored, materials_drafted, etc.) are
    untouched — the reset is specific to the awaiting-decision stage."""
    for stage in ("scored", "materials_drafted", "prep_in_progress"):
        job_id = _insert_job_with_folder(db, stage=stage, prep_folder_path=f"/tmp/{stage}")
        _backdate_stage(db, job_id, hours_ago=_WINDOW_H + 24)

    count = watchdog.reap_briefing_ready_stale(db)

    assert count == 0


def test_reap_briefing_ready_stale_writes_audit_log_entry(db, _patch_log):
    job_id = _insert_job_with_folder(db, stage="briefing_ready", prep_folder_path="/tmp/audit")
    _backdate_stage(db, job_id, hours_ago=_WINDOW_H + 1)

    watchdog.reap_briefing_ready_stale(db)

    audit_row = db.execute(
        "SELECT old_value, new_value FROM audit_log WHERE job_id=? AND field_changed='stage'",
        (job_id,),
    ).fetchone()
    assert audit_row is not None
    assert audit_row["old_value"] == "briefing_ready"
    assert audit_row["new_value"] == "scored"


def test_main_emits_phase_b_and_briefing_stale_counts(db, monkeypatch, _patch_log):
    """main()'s watchdog_run event carries per-kind counts so daily-health
    log scrubs can spot a runaway Phase B or operator-decision backlog."""
    monkeypatch.setattr(watchdog, "connect", lambda *a, **kw: _ConnWrapper(db))

    # Stuck Phase B
    job_b = _insert_job_with_folder(db, stage="prep_in_progress", prep_folder_path="/tmp/b")
    task_b = record_start(db, job_id=job_b, kind="prep_phase_b")
    _backdate_task(db, task_b, minutes_ago=KIND_TIMEOUT_MINUTES["prep_phase_b"] + 1)

    # Stale briefing_ready
    job_br = _insert_job_with_folder(db, stage="briefing_ready", prep_folder_path="/tmp/br")
    _backdate_stage(db, job_br, hours_ago=_WINDOW_H + 1)

    watchdog.main()

    events = _read_events(_patch_log)
    e = next(ev for ev in events if ev["event"] == "watchdog_run")
    assert e["prep_phase_b_failed"] == 1
    assert e["briefing_ready_stale_reset"] == 1


# ── reap_podcast ────────────────────────────────────────────────────────


def test_reap_podcast_marks_failed_only(db, _patch_log):
    """Podcast doesn't move jobs.stage to a transient state, so the
    watchdog only marks the background_tasks row failed — unblocking the
    per-job duplicate guard for retry."""
    job_id = _insert_job(db, stage="interview")
    task_id = record_start(db, job_id=job_id, kind="podcast")
    _backdate_task(db, task_id, minutes_ago=KIND_TIMEOUT_MINUTES["podcast"] + 1)

    count = watchdog.reap_podcast(db)

    assert count == 1
    task_status = db.execute("SELECT status FROM background_tasks WHERE id=?", (task_id,)).fetchone()["status"]
    assert task_status == "failed"
    job_stage = db.execute("SELECT stage FROM jobs WHERE id=?", (job_id,)).fetchone()["stage"]
    assert job_stage == "interview"


def test_reap_podcast_leaves_fresh_rows_alone(db, _patch_log):
    job_id = _insert_job(db, stage="interview")
    task_id = record_start(db, job_id=job_id, kind="podcast")

    count = watchdog.reap_podcast(db)

    assert count == 0
    task_status = db.execute("SELECT status FROM background_tasks WHERE id=?", (task_id,)).fetchone()["status"]
    assert task_status == "running"


def test_reap_podcast_skips_already_finished(db, _patch_log):
    from findajob.background_tasks import record_succeeded

    job_id = _insert_job(db, stage="interview")
    task_id = record_start(db, job_id=job_id, kind="podcast")
    record_succeeded(db, task_id)
    _backdate_task(db, task_id, minutes_ago=KIND_TIMEOUT_MINUTES["podcast"] + 1)

    count = watchdog.reap_podcast(db)

    assert count == 0


# ── reap_study_materials (#873) ───────────────────────────────────────────


def test_reap_study_materials_marks_both_kinds_failed(db, _patch_log):
    """Stuck study_guide / flashcards rows are marked failed (no stage reset),
    unblocking the per-job duplicate guard so the materials-page button stops
    showing 'Generating…' forever after a worker dies mid-generation."""
    job_id = _insert_job(db, stage="interview")
    sg_task = record_start(db, job_id=job_id, kind="study_guide")
    fc_task = record_start(db, job_id=job_id, kind="flashcards")
    _backdate_task(db, sg_task, minutes_ago=KIND_TIMEOUT_MINUTES["study_guide"] + 1)
    _backdate_task(db, fc_task, minutes_ago=KIND_TIMEOUT_MINUTES["flashcards"] + 1)

    count = watchdog.reap_study_materials(db)

    assert count == 2
    for task_id in (sg_task, fc_task):
        status = db.execute("SELECT status FROM background_tasks WHERE id=?", (task_id,)).fetchone()["status"]
        assert status == "failed"
    job_stage = db.execute("SELECT stage FROM jobs WHERE id=?", (job_id,)).fetchone()["stage"]
    assert job_stage == "interview"


def test_reap_study_materials_leaves_fresh_rows_alone(db, _patch_log):
    job_id = _insert_job(db, stage="interview")
    sg_task = record_start(db, job_id=job_id, kind="study_guide")

    count = watchdog.reap_study_materials(db)

    assert count == 0
    status = db.execute("SELECT status FROM background_tasks WHERE id=?", (sg_task,)).fetchone()["status"]
    assert status == "running"


# ── #1141: signal the stuck prep process before resetting its row ──────────


def _fake_process(monkeypatch, db, *, pid: int, argv: list[str], pgid: int | None = None) -> list[tuple[int, int, str]]:
    """Stand in for /proc and the kill syscalls. Each signal records the
    job's stage at the moment it was sent."""
    import signal

    signalled: list[tuple[int, int, str]] = []
    exited: set[int] = set()
    monkeypatch.setattr(watchdog, "_read_cmdline", lambda p: argv if p == pid else [])
    monkeypatch.setattr(watchdog.os, "getpgid", lambda p: pgid if pgid is not None else p)
    monkeypatch.setattr(watchdog, "_group_has_live_member", lambda p: True)

    def _killpg(pgrp: int, sig: int) -> None:
        # Signal 0 is the liveness probe; the fake group exits on SIGTERM.
        if sig == 0:
            if pgrp in exited:
                raise ProcessLookupError
            return
        stages = [r["stage"] for r in db.execute("SELECT stage FROM jobs").fetchall()]
        signalled.append((pgrp, sig, ",".join(stages)))
        if sig == signal.SIGTERM:
            exited.add(pgrp)

    monkeypatch.setattr(watchdog.os, "killpg", _killpg)
    return signalled


@pytest.mark.parametrize(
    ("kind", "reap", "reset_to"),
    [("prep", "reap_prep", "scored"), ("prep_phase_b", "reap_prep_phase_b", "briefing_ready")],
)
def test_reap_signals_the_prep_process_before_the_stage_reset(db, monkeypatch, kind, reap, reset_to):
    import signal

    job_id = _insert_job(db, stage="prep_in_progress")
    task_id = record_start(db, job_id=job_id, kind=kind, pid=4242)
    _backdate_task(db, task_id, minutes_ago=KIND_TIMEOUT_MINUTES[kind] + 1)
    argv = ["/app/.venv/bin/python", "/app/scripts/prep_application.py", "--phase=a", "--", "Acme", "Ops", "u", job_id]
    signalled = _fake_process(monkeypatch, db, pid=4242, argv=argv)

    assert getattr(watchdog, reap)(db) == 1

    assert signalled == [(4242, signal.SIGTERM, "prep_in_progress")]
    assert db.execute("SELECT stage FROM jobs WHERE id=?", (job_id,)).fetchone()["stage"] == reset_to


@pytest.mark.parametrize(
    ("argv", "pgid"),
    [
        (["/usr/bin/python3", "/app/scripts/notify.py"], None),  # PID reused by another process
        (["/app/.venv/bin/python", "/app/scripts/prep_application.py", "--", "A", "B", "u", "other-job"], None),
        ([], None),  # process already gone
        # not a group leader
        (["/app/.venv/bin/python", "/app/scripts/prep_application.py", "--", "A", "B", "u", "JOB"], 1),
    ],
)
def test_reap_prep_signals_nothing_unless_the_pid_is_this_jobs_prep(db, monkeypatch, argv, pgid):
    job_id = _insert_job(db, stage="prep_in_progress")
    task_id = record_start(db, job_id=job_id, kind="prep", pid=4242)
    _backdate_task(db, task_id, minutes_ago=KIND_TIMEOUT_MINUTES["prep"] + 1)
    signalled = _fake_process(monkeypatch, db, pid=4242, argv=[a.replace("JOB", job_id) for a in argv], pgid=pgid)

    assert watchdog.reap_prep(db) == 1

    assert signalled == []
    assert db.execute("SELECT stage FROM jobs WHERE id=?", (job_id,)).fetchone()["stage"] == "scored"


def test_reap_prep_without_a_recorded_pid_still_resets(db, monkeypatch):
    job_id = _insert_job(db, stage="prep_in_progress")
    task_id = record_start(db, job_id=job_id, kind="prep", pid=None)
    _backdate_task(db, task_id, minutes_ago=KIND_TIMEOUT_MINUTES["prep"] + 1)
    signalled = _fake_process(monkeypatch, db, pid=4242, argv=[])

    assert watchdog.reap_prep(db) == 1

    assert signalled == []


def test_reap_prep_survives_a_process_that_exits_before_the_signal(db, monkeypatch):
    job_id = _insert_job(db, stage="prep_in_progress")
    task_id = record_start(db, job_id=job_id, kind="prep", pid=4242)
    _backdate_task(db, task_id, minutes_ago=KIND_TIMEOUT_MINUTES["prep"] + 1)
    argv = ["/app/.venv/bin/python", "/app/scripts/prep_application.py", "--", "A", "B", "u", job_id]
    _fake_process(monkeypatch, db, pid=4242, argv=argv)

    def _gone(_pgrp: int, _sig: int) -> None:
        raise ProcessLookupError

    monkeypatch.setattr(watchdog.os, "killpg", _gone)

    assert watchdog.reap_prep(db) == 1
    assert db.execute("SELECT stage FROM jobs WHERE id=?", (job_id,)).fetchone()["stage"] == "scored"


_PHASE_ALL_ARGV = ["/app/.venv/bin/python", "/app/scripts/prep_application.py", "--", "A", "B", "u", "JOB"]


def _phase_all_run(db, monkeypatch, *, minutes_ago: int, pid: int | None = 4242, matching_argv: bool = True):
    """A ``--phase=all`` run in its Phase B: ``kind='prep'`` task, row at ``briefing_ready``."""
    job_id = _insert_job(db, stage="briefing_ready")
    task_id = record_start(db, job_id=job_id, kind="prep", pid=pid)
    _backdate_task(db, task_id, minutes_ago=minutes_ago)
    argv = [a.replace("JOB", job_id) for a in _PHASE_ALL_ARGV] if matching_argv else ["/usr/bin/python3", "notify.py"]
    signalled = _fake_process(monkeypatch, db, pid=4242, argv=argv)
    return job_id, task_id, signalled


def _task_status(db, task_id: int) -> str:
    return db.execute("SELECT status FROM background_tasks WHERE id=?", (task_id,)).fetchone()["status"]


def _stage(db, job_id: str) -> str:
    return db.execute("SELECT stage FROM jobs WHERE id=?", (job_id,)).fetchone()["stage"]


def test_reap_prep_leaves_a_phase_all_run_in_its_phase_b_running(db, monkeypatch, _patch_log):
    """A live ``--phase=all`` run in Phase B, past the 60-minute timeout but
    under the hard cap, keeps running: the watchdog neither stops nor fails it."""
    job_id, task_id, signalled = _phase_all_run(db, monkeypatch, minutes_ago=61)

    assert watchdog.reap_prep(db) == 0

    assert signalled == []
    assert _task_status(db, task_id) == "running"
    assert _stage(db, job_id) == "briefing_ready"
    extended = [e for e in _read_events(_patch_log) if e["event"] == "watchdog_prep_extended"]
    assert len(extended) == 1
    assert (extended[0]["job_id"], extended[0]["task_id"], extended[0]["pid"]) == (job_id, task_id, 4242)
    assert extended[0]["age_minutes"] >= 61


def test_reap_prep_stops_a_phase_all_run_past_the_hard_cap(db, monkeypatch):
    import signal

    from findajob.background_tasks import PREP_PHASE_ALL_HARD_CAP_MINUTES

    assert PREP_PHASE_ALL_HARD_CAP_MINUTES == 120
    job_id, task_id, signalled = _phase_all_run(db, monkeypatch, minutes_ago=121)

    watchdog.reap_prep(db)

    assert signalled == [(4242, signal.SIGTERM, "briefing_ready")]
    assert _task_status(db, task_id) == "failed"
    assert _stage(db, job_id) == "briefing_ready"


def test_reap_prep_stops_a_phase_all_run_at_exactly_the_hard_cap(db, monkeypatch):
    """The cap is inclusive: an age of exactly 120.0 minutes is stopped."""
    job_id, task_id, signalled = _phase_all_run(db, monkeypatch, minutes_ago=120)
    monkeypatch.setattr(watchdog, "_task_age_minutes", lambda _started_at: 120.0)

    watchdog.reap_prep(db)

    assert [s[0] for s in signalled] == [4242]
    assert _task_status(db, task_id) == "failed"


def test_reap_prep_extends_a_phase_all_run_just_under_the_hard_cap(db, monkeypatch):
    job_id, task_id, signalled = _phase_all_run(db, monkeypatch, minutes_ago=120)
    monkeypatch.setattr(watchdog, "_task_age_minutes", lambda _started_at: 119.9)

    assert watchdog.reap_prep(db) == 0

    assert signalled == []
    assert _task_status(db, task_id) == "running"


@pytest.mark.parametrize(("pid", "matching_argv"), [(4242, False), (None, True)])
def test_reap_prep_fails_a_phase_all_run_whose_process_is_gone(db, monkeypatch, pid, matching_argv):
    job_id, task_id, signalled = _phase_all_run(db, monkeypatch, minutes_ago=61, pid=pid, matching_argv=matching_argv)

    watchdog.reap_prep(db)

    assert signalled == []
    assert _task_status(db, task_id) == "failed"
    assert _stage(db, job_id) == "briefing_ready"


def test_reap_prep_fails_a_phase_all_run_that_is_not_a_group_leader(db, monkeypatch):
    job_id = _insert_job(db, stage="briefing_ready")
    task_id = record_start(db, job_id=job_id, kind="prep", pid=4242)
    _backdate_task(db, task_id, minutes_ago=61)
    argv = [a.replace("JOB", job_id) for a in _PHASE_ALL_ARGV]
    signalled = _fake_process(monkeypatch, db, pid=4242, argv=argv, pgid=1)

    watchdog.reap_prep(db)

    assert signalled == []
    assert _task_status(db, task_id) == "failed"


def test_reap_prep_extends_only_at_briefing_ready(db, monkeypatch):
    """A live matching run at ``prep_in_progress`` (Phase A) is stopped and reset."""
    import signal

    job_id = _insert_job(db, stage="prep_in_progress")
    task_id = record_start(db, job_id=job_id, kind="prep", pid=4242)
    _backdate_task(db, task_id, minutes_ago=61)
    argv = [a.replace("JOB", job_id) for a in _PHASE_ALL_ARGV]
    signalled = _fake_process(monkeypatch, db, pid=4242, argv=argv)

    assert watchdog.reap_prep(db) == 1

    assert signalled == [(4242, signal.SIGTERM, "prep_in_progress")]
    assert _task_status(db, task_id) == "failed"
    assert _stage(db, job_id) == "scored"


def test_reap_prep_does_not_extend_when_a_newer_run_exists(db, monkeypatch):
    job_id, old_task, signalled = _phase_all_run(db, monkeypatch, minutes_ago=61)
    newer_task = record_start(db, job_id=job_id, kind="prep_phase_b")

    watchdog.reap_prep(db)

    assert signalled == []
    assert _task_status(db, old_task) == "failed"
    assert _task_status(db, newer_task) == "running"


def test_reap_prep_phase_b_stops_its_run_at_briefing_ready(db, monkeypatch):
    """The stop does not depend on the stage. The row stays ``briefing_ready``:
    the reset only moves a row out of ``prep_in_progress``."""
    import signal

    job_id = _insert_job(db, stage="briefing_ready")
    task_id = record_start(db, job_id=job_id, kind="prep_phase_b", pid=4242)
    _backdate_task(db, task_id, minutes_ago=KIND_TIMEOUT_MINUTES["prep_phase_b"] + 1)
    argv = [a.replace("JOB", job_id) for a in _PHASE_ALL_ARGV]
    signalled = _fake_process(monkeypatch, db, pid=4242, argv=argv)

    watchdog.reap_prep_phase_b(db)

    assert signalled == [(4242, signal.SIGTERM, "briefing_ready")]
    assert _task_status(db, task_id) == "failed"
    assert _stage(db, job_id) == "briefing_ready"


def test_reap_prep_never_signals_through_an_old_pid_when_a_newer_run_exists(db, monkeypatch):
    """A newer prep task means a newer run owns the job; the old PID is never signalled."""
    job_id = _insert_job(db, stage="prep_in_progress")
    old_task = record_start(db, job_id=job_id, kind="prep", pid=4242)
    _backdate_task(db, old_task, minutes_ago=KIND_TIMEOUT_MINUTES["prep"] + 1)
    record_start(db, job_id=job_id, kind="prep_phase_b")
    argv = [a.replace("JOB", job_id) for a in _PHASE_ALL_ARGV]
    signalled = _fake_process(monkeypatch, db, pid=4242, argv=argv)

    watchdog.reap_prep(db)

    assert signalled == []
    assert _task_status(db, old_task) == "failed"


def test_reap_prep_leaves_a_newer_runs_claim(db, monkeypatch):
    """#1319: an old ``kind='prep'`` task past the timeout is failed, but the job
    a newer Continue-prep run has since claimed is not reset out from under it."""
    job_id = _insert_job(db, stage="prep_in_progress")
    old_task = record_start(db, job_id=job_id, kind="prep", pid=4242)
    _backdate_task(db, old_task, minutes_ago=KIND_TIMEOUT_MINUTES["prep"] + 1)
    newer_task = record_start(db, job_id=job_id, kind="prep_phase_b")

    assert watchdog.reap_prep(db) == 0

    assert db.execute("SELECT stage FROM jobs WHERE id=?", (job_id,)).fetchone()["stage"] == "prep_in_progress"
    assert db.execute("SELECT status FROM background_tasks WHERE id=?", (old_task,)).fetchone()["status"] == "failed"
    assert db.execute("SELECT status FROM background_tasks WHERE id=?", (newer_task,)).fetchone()["status"] == "running"


def test_reap_prep_phase_b_leaves_a_newer_runs_claim(db):
    job_id = _insert_job(db, stage="prep_in_progress")
    old_task = record_start(db, job_id=job_id, kind="prep_phase_b")
    _backdate_task(db, old_task, minutes_ago=KIND_TIMEOUT_MINUTES["prep_phase_b"] + 1)
    record_start(db, job_id=job_id, kind="prep")  # a Regenerate / Flag for Prep claimed the job since

    assert watchdog.reap_prep_phase_b(db) == 0

    assert db.execute("SELECT stage FROM jobs WHERE id=?", (job_id,)).fetchone()["stage"] == "prep_in_progress"
    assert db.execute("SELECT status FROM background_tasks WHERE id=?", (old_task,)).fetchone()["status"] == "failed"


def test_reap_prep_signals_a_manual_run(db, monkeypatch):
    """#1319: ``manual_prep.py`` launches prep in its own session and records the
    PID, so the watchdog stops it on the same policy as a board run. The argv is
    the one ``manual_prep.py`` builds."""
    import signal

    job_id = _insert_job(db, stage="prep_in_progress")
    task_id = record_start(db, job_id=job_id, kind="prep", pid=4242)
    _backdate_task(db, task_id, minutes_ago=KIND_TIMEOUT_MINUTES["prep"] + 1)
    argv = [
        "/app/.venv/bin/python",
        "/app/scripts/prep_application.py",
        "--",
        "Acme",
        "Ops Lead",
        "https://x.test/j",
        job_id,
    ]
    signalled = _fake_process(monkeypatch, db, pid=4242, argv=argv)

    assert watchdog.reap_prep(db) == 1

    assert signalled == [(4242, signal.SIGTERM, "prep_in_progress")]
    assert db.execute("SELECT stage FROM jobs WHERE id=?", (job_id,)).fetchone()["stage"] == "scored"


# ── a task is reset only when the watchdog failed it ──────────────────────


def _finish_before_the_sweep_fails_it(monkeypatch, db, task_id: int) -> None:
    """``find_stuck`` returns the row as running, then the run records success
    before the watchdog gets to ``record_failed``."""
    real_find_stuck = watchdog.find_stuck

    def _find_stuck(conn, kind, max_age_minutes):
        rows = real_find_stuck(conn, kind=kind, max_age_minutes=max_age_minutes)
        db.execute("UPDATE background_tasks SET status='succeeded' WHERE id=?", (task_id,))
        db.commit()
        return rows

    monkeypatch.setattr(watchdog, "find_stuck", _find_stuck)


@pytest.mark.parametrize(
    ("kind", "reap"),
    [("prep", "reap_prep"), ("prep_phase_b", "reap_prep_phase_b")],
)
def test_reap_does_not_reset_a_job_when_the_task_finished_before_it_was_failed(db, monkeypatch, kind, reap):
    """The run finished and an operator claim moved the job to prep_in_progress
    before the sweep's record_failed: nothing changed, so nothing is reset."""
    job_id = _insert_job_with_folder(db, stage="prep_in_progress", prep_folder_path="Acme/Ops")
    task_id = record_start(db, job_id=job_id, kind=kind, pid=None)
    _backdate_task(db, task_id, minutes_ago=KIND_TIMEOUT_MINUTES[kind] + 1)
    _finish_before_the_sweep_fails_it(monkeypatch, db, task_id)
    audit_rows = db.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]

    assert getattr(watchdog, reap)(db) == 0

    row = db.execute("SELECT stage, prep_folder_path FROM jobs WHERE id=?", (job_id,)).fetchone()
    assert (row["stage"], row["prep_folder_path"]) == ("prep_in_progress", "Acme/Ops")
    assert _task_status(db, task_id) == "succeeded"
    assert db.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == audit_rows


# ── one bad row does not stop the sweep ──────────────────────────────────


@pytest.mark.parametrize(
    ("kind", "reap", "reset_to"),
    [("prep", "reap_prep", "scored"), ("prep_phase_b", "reap_prep_phase_b", "briefing_ready")],
)
def test_reap_continues_after_an_error_on_one_row(db, monkeypatch, _patch_log, kind, reap, reset_to):
    first = _insert_job(db, stage="prep_in_progress")
    second = _insert_job(db, stage="prep_in_progress")
    first_task = record_start(db, job_id=first, kind=kind, pid=None)
    second_task = record_start(db, job_id=second, kind=kind, pid=None)
    for task_id in (first_task, second_task):
        _backdate_task(db, task_id, minutes_ago=KIND_TIMEOUT_MINUTES[kind] + 1)
    # The older row is handled first.
    db.execute("UPDATE background_tasks SET started_at='2020-01-01 00:00:00' WHERE id=?", (first_task,))
    db.commit()
    real_stop = watchdog.stop_prep_process

    def _stop(conn, pid, job_id, task_id):
        if job_id == first:
            raise RuntimeError("boom")
        return real_stop(conn, pid, job_id, task_id)

    monkeypatch.setattr(watchdog, "stop_prep_process", _stop)

    assert getattr(watchdog, reap)(db) == 1

    assert _stage(db, second) == reset_to
    assert _stage(db, first) == "prep_in_progress"
    errors = [e for e in _read_events(_patch_log) if e["event"] == "watchdog_prep_row_error"]
    assert len(errors) == 1
    assert (errors[0]["job_id"], errors[0]["task_id"]) == (first, first_task)
    assert "boom" in errors[0]["error"]


def test_reap_prep_treats_an_unreadable_started_at_as_not_extended(db, monkeypatch):
    """A started_at the age check cannot parse falls through to the normal stop and fail."""
    job_id, task_id, signalled = _phase_all_run(db, monkeypatch, minutes_ago=61)
    db.execute("UPDATE background_tasks SET started_at='2020-01-01T00:00:00' WHERE id=?", (task_id,))
    db.commit()

    watchdog.reap_prep(db)

    assert [s[0] for s in signalled] == [4242]
    assert _task_status(db, task_id) == "failed"


@pytest.mark.parametrize(
    ("kind", "reap", "reset_to"),
    [("prep", "reap_prep", "scored"), ("prep_phase_b", "reap_prep_phase_b", "briefing_ready")],
)
def test_reap_rolls_back_a_row_whose_reset_fails_before_the_next_row_commits(
    db, monkeypatch, _patch_log, kind, reap, reset_to
):
    """The first row's stage UPDATE has run when its audit write raises. The next
    row's commit must not make that half-done reset durable."""
    first = _insert_job_with_folder(db, stage="prep_in_progress", prep_folder_path="Acme/First")
    second = _insert_job_with_folder(db, stage="prep_in_progress", prep_folder_path="Acme/Second")
    first_task = record_start(db, job_id=first, kind=kind, pid=None)
    second_task = record_start(db, job_id=second, kind=kind, pid=None)
    for task_id in (first_task, second_task):
        _backdate_task(db, task_id, minutes_ago=KIND_TIMEOUT_MINUTES[kind] + 1)
    db.execute("UPDATE background_tasks SET started_at='2020-01-01 00:00:00' WHERE id=?", (first_task,))
    db.commit()
    real_write_audit = actions.write_audit
    calls: list[str] = []

    def _write_audit(conn, job_id, *args, **kwargs):
        calls.append(job_id)
        if len(calls) == 1:
            raise sqlite3.OperationalError("disk I/O error")
        return real_write_audit(conn, job_id, *args, **kwargs)

    monkeypatch.setattr(actions, "write_audit", _write_audit)

    assert getattr(watchdog, reap)(db) == 1

    first_row = db.execute("SELECT stage, prep_folder_path FROM jobs WHERE id=?", (first,)).fetchone()
    assert (first_row["stage"], first_row["prep_folder_path"]) == ("prep_in_progress", "Acme/First")
    assert db.execute("SELECT COUNT(*) FROM audit_log WHERE job_id=?", (first,)).fetchone()[0] == 0
    assert _stage(db, second) == reset_to
    assert _task_status(db, second_task) == "failed"
    errors = [e for e in _read_events(_patch_log) if e["event"] == "watchdog_prep_row_error"]
    assert [(e["job_id"], e["error_type"]) for e in errors] == [(first, "OperationalError")]


# ── #1424: SIGKILL a prep group that outlives SIGTERM ───────────────────────


def _stoppable_prep(db, monkeypatch, *, survives_term: bool, kill_raises=None, only_zombies_left: bool = False):
    """A prep group at PID 4242 on a fake clock. Returns (signals sent, sleeps taken, job id, task id).

    Signal 0 is the liveness probe: the group answers it until it has exited. It exits on SIGTERM
    unless ``survives_term``, and always on SIGKILL.
    """
    import signal

    job_id = _insert_job(db, stage="prep_in_progress")
    task_id = record_start(db, job_id=job_id, kind="prep", pid=4242)
    argv = ["/app/.venv/bin/python", "/app/scripts/prep_application.py", "--", "A", "B", "u", job_id]
    monkeypatch.setattr(watchdog, "_read_cmdline", lambda p: argv if p == 4242 else [])
    monkeypatch.setattr(watchdog.os, "getpgid", lambda p: p)
    monkeypatch.setattr(watchdog, "_group_has_live_member", lambda p: not only_zombies_left)
    signals: list[int] = []
    sleeps: list[float] = []
    clock = [1000.0]
    alive = [True]

    def _killpg(pgrp: int, sig: int) -> None:
        if sig == 0:
            if not alive[0]:
                raise ProcessLookupError
            return
        signals.append(sig)
        if sig == signal.SIGKILL and kill_raises is not None:
            raise kill_raises
        if sig == signal.SIGKILL or not survives_term:
            alive[0] = False

    def _sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(watchdog.os, "killpg", _killpg)
    monkeypatch.setattr(watchdog.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(watchdog.time, "sleep", _sleep)
    return signals, sleeps, job_id, task_id


def test_stop_prep_process_sends_sigkill_to_a_group_that_ignores_sigterm(db, monkeypatch, _patch_log):
    import signal

    signals, sleeps, job_id, task_id = _stoppable_prep(db, monkeypatch, survives_term=True)

    assert watchdog.stop_prep_process(db, 4242, job_id, task_id) is True

    assert signals == [signal.SIGTERM, signal.SIGKILL]
    assert sum(sleeps) >= watchdog.STOP_GRACE_SECONDS
    names = [e["event"] for e in _read_events(_patch_log)]
    assert names.count("watchdog_prep_signalled") == 1
    assert names.count("watchdog_prep_killed") == 1


def test_stop_prep_process_does_not_kill_a_group_that_exits_on_sigterm(db, monkeypatch, _patch_log):
    import signal

    signals, sleeps, job_id, task_id = _stoppable_prep(db, monkeypatch, survives_term=False)

    assert watchdog.stop_prep_process(db, 4242, job_id, task_id) is True

    assert signals == [signal.SIGTERM]
    assert sum(sleeps) < watchdog.STOP_GRACE_SECONDS
    assert "watchdog_prep_killed" not in [e["event"] for e in _read_events(_patch_log)]


def test_stop_prep_process_treats_a_group_of_unreaped_zombies_as_gone(db, monkeypatch, _patch_log):
    import signal

    signals, sleeps, job_id, task_id = _stoppable_prep(db, monkeypatch, survives_term=True, only_zombies_left=True)

    assert watchdog.stop_prep_process(db, 4242, job_id, task_id) is True

    assert signals == [signal.SIGTERM]
    assert sleeps == []


def test_stop_prep_process_kills_a_live_child_behind_a_zombie_leader(db, monkeypatch, _patch_log):
    """The leader exited on SIGTERM but a child ignored it: the group still gets SIGKILL."""
    import signal

    signals, sleeps, job_id, task_id = _stoppable_prep(db, monkeypatch, survives_term=True, only_zombies_left=False)

    assert watchdog.stop_prep_process(db, 4242, job_id, task_id) is True

    assert signals == [signal.SIGTERM, signal.SIGKILL]
    assert sum(sleeps) >= watchdog.STOP_GRACE_SECONDS


def test_stop_prep_process_survives_a_group_that_exits_before_sigkill(db, monkeypatch, _patch_log):
    signals, _sleeps, job_id, task_id = _stoppable_prep(
        db, monkeypatch, survives_term=True, kill_raises=ProcessLookupError()
    )

    assert watchdog.stop_prep_process(db, 4242, job_id, task_id) is True

    assert len(signals) == 2  # SIGTERM, then the SIGKILL that found nothing
    assert "watchdog_prep_killed" not in [e["event"] for e in _read_events(_patch_log)]


def test_reap_prep_still_resets_the_job_when_sigkill_is_needed(db, monkeypatch):
    _signals, _sleeps, job_id, task_id = _stoppable_prep(db, monkeypatch, survives_term=True)
    _backdate_task(db, task_id, minutes_ago=KIND_TIMEOUT_MINUTES["prep"] + 1)

    assert watchdog.reap_prep(db) == 1

    assert _stage(db, job_id) == "scored"


def test_group_has_live_member_reads_the_real_process_table():
    """Unpatched: a running group is live; a zombie leader alone is not; a zombie leader
    whose child still runs is live."""
    import signal
    import subprocess
    import time

    def _wait_for(pred) -> bool:
        deadline = time.monotonic() + 10
        while not pred() and time.monotonic() < deadline:
            time.sleep(0.05)
        return pred()

    assert watchdog._group_has_live_member(2**22 + 12345) is False  # no such group

    lone = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    try:
        assert _wait_for(lambda: not watchdog._group_has_live_member(lone.pid))  # only a zombie left
    finally:
        lone.wait()

    parent = subprocess.Popen(
        [sys.executable, "-c", "import subprocess; subprocess.Popen(['sleep', '30'])"],
        start_new_session=True,
    )
    try:
        # Wait for the leader to exit WITHOUT reaping it, so it stays a zombie (the
        # watchdog is not its parent and cannot reap it), while its sleep child runs on.
        stat = Path(f"/proc/{parent.pid}/stat")
        assert _wait_for(lambda: stat.read_text().rpartition(")")[2].split()[0] == "Z")
        assert watchdog._group_has_live_member(parent.pid) is True
    finally:
        try:
            os.killpg(parent.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        parent.wait()
    assert _wait_for(lambda: not watchdog._group_has_live_member(parent.pid))
