"""#1466: ``request_archive_sweep``, ``archive_sweep_counts``, ``request_undo_archive_sweep``, ``archive_sweeps``.

A sweep archives every waiting job found N or more local days ago, in one batch, under
SQLite's write lock. These tests run the gates on a migrated database and pin what they must
NOT do: no stage change, no ``feedback_log`` row, no ``stage`` audit row, and no job outside the
ticked lists, a running prep, a duplicate or an already archived job.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from findajob import actions, audit
from findajob.actions import SweepResult
from findajob.web import new_matches
from tests.conftest import init_test_db

NOW = datetime(2026, 3, 12, 12, 0, tzinfo=UTC)
OLD = "2026-01-02 03:04:05"  # 69 local days before NOW
RECENT = "2026-03-10 03:04:05"
_STAMP = "2026-01-02T03:04:05+00:00"


@pytest.fixture(autouse=True)
def _utc(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "UTC")


@pytest.fixture()
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    return tmp_path


@pytest.fixture()
def db(root: Path) -> sqlite3.Connection:
    path = root / "pipeline.db"
    init_test_db(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    yield conn
    conn.close()


def _job(
    db: sqlite3.Connection,
    stage: str,
    *,
    fp: str,
    created_at: str | None = OLD,
    dupe_of: str | None = None,
    archived_at: str | None = None,
    archive_batch: str | None = None,
) -> str:
    db.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, prep_folder_path, "
        "relevance_score, stage_updated, updated_at, created_at, dupe_of, archived_at, archive_batch) "
        "VALUES (?, ?, 'https://x.test', 'Sr Ops', 'Acme', 'test', ?, '/some/folder', 7, ?, ?, ?, ?, ?, ?)",
        (f"id_{fp}", fp, stage, _STAMP, _STAMP, created_at, dupe_of, archived_at, archive_batch),
    )
    db.commit()
    return f"id_{fp}"


def _row(db: sqlite3.Connection, job_id: str) -> sqlite3.Row:
    return db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()


def _archived(db: sqlite3.Connection) -> set[str]:
    return {r[0] for r in db.execute("SELECT id FROM jobs WHERE archived_at IS NOT NULL")}


def _events(root: Path, name: str) -> list[dict]:
    path = root / "events.jsonl"
    if not path.exists():
        return []
    return [e for e in (json.loads(line) for line in path.read_text().splitlines()) if e["event"] == name]


def _task(db: sqlite3.Connection, job_id: str, kind: str, status: str) -> None:
    db.execute("INSERT INTO background_tasks (job_id, kind, status) VALUES (?, ?, ?)", (job_id, kind, status))
    db.commit()


def _second_read(root: Path, job_id: str) -> tuple[str | None, str | None, list[tuple]]:
    """The flag, the batch and the ``archived`` audit rows as a SECOND connection sees them."""
    other = sqlite3.connect(root / "pipeline.db")
    try:
        row = other.execute("SELECT archived_at, archive_batch FROM jobs WHERE id=?", (job_id,)).fetchone()
        rows = other.execute(
            "SELECT old_value, new_value, changed_by FROM audit_log "
            "WHERE job_id=? AND field_changed='archived' ORDER BY id",
            (job_id,),
        ).fetchall()
    finally:
        other.close()
    return row[0], row[1], [tuple(r) for r in rows]


ALL = frozenset({"waiting", "ready", "later"})


# 1 ── constants ────────────────────────────────────────────────────────────────


def test_list_constants() -> None:
    assert actions.SWEEP_DEFAULT_LISTS == frozenset({"waiting", "ready"})
    assert list(actions.SWEEP_LISTS) == ["waiting", "ready", "later"]
    assert actions.SWEEP_LISTS["waiting"] == ("scored", "manual_review")
    assert actions.SWEEP_LISTS["ready"] == ("briefing_ready", "materials_drafted")
    assert actions.SWEEP_LISTS["later"] == ("waitlisted",)
    assert actions.SWEEP_DEFAULT_DAYS == 30
    assert actions.SWEEP_MAX_DAYS == 3650
    assert actions.SWEEP_CHANGED_BY == "archive_sweep"
    assert actions.SWEEP_BATCH_RE.match("sweep-" + "a" * 32)
    assert not actions.SWEEP_BATCH_RE.match("sweep-" + "a" * 32 + "\n")
    assert not actions.SWEEP_BATCH_RE.match("sweep-" + "A" * 32)
    assert not actions.SWEEP_BATCH_RE.match("sweep-ZZ")


# 2 ── counts ───────────────────────────────────────────────────────────────────


def test_counts_have_every_key_and_are_zero_when_empty(db: sqlite3.Connection) -> None:
    assert actions.archive_sweep_counts(db, 30, now=NOW) == {"waiting": 0, "ready": 0, "later": 0}


def test_counts_per_list(db: sqlite3.Connection) -> None:
    _job(db, "scored", fp="a")
    _job(db, "manual_review", fp="b")
    _job(db, "briefing_ready", fp="c")
    _job(db, "materials_drafted", fp="d")
    _job(db, "materials_drafted", fp="e")
    _job(db, "waitlisted", fp="f")
    _job(db, "scored", fp="new", created_at=RECENT)  # too young: not counted
    assert actions.archive_sweep_counts(db, 30, now=NOW) == {"waiting": 2, "ready": 3, "later": 1}
    assert actions.archive_sweep_counts(db, 1, now=NOW)["waiting"] == 3  # N=1: anything before today


# 3 ── which lists ──────────────────────────────────────────────────────────────


def test_default_lists_leave_waitlisted_alone(db: sqlite3.Connection) -> None:
    ids = {s: _job(db, s, fp=s) for s in ("scored", "manual_review", "briefing_ready", "materials_drafted")}
    later = _job(db, "waitlisted", fp="wl")

    result = actions.request_archive_sweep(db, 30, actions.SWEEP_DEFAULT_LISTS, now=NOW)

    assert result.outcome == "done"
    assert _archived(db) == set(ids.values())
    assert _row(db, later)["archived_at"] is None


def test_later_is_swept_only_when_ticked(db: sqlite3.Connection) -> None:
    later = _job(db, "waitlisted", fp="wl")
    scored = _job(db, "scored", fp="sc")

    result = actions.request_archive_sweep(db, 30, {"later"}, now=NOW)

    assert (result.outcome, result.count) == ("done", 1)
    assert _archived(db) == {later}
    assert _row(db, scored)["archived_at"] is None
    assert actions.request_archive_sweep(db, 30, ALL, now=NOW).count == 1
    assert _archived(db) == {later, scored}


def test_unknown_list_names_are_dropped(db: sqlite3.Connection) -> None:
    jid = _job(db, "scored", fp="a")
    assert actions.request_archive_sweep(db, 30, {"bogus", "applied"}, now=NOW) == SweepResult("nothing")
    assert _row(db, jid)["archived_at"] is None
    assert actions.request_archive_sweep(db, 30, ["bogus", "waiting"], now=NOW).outcome == "done"


# 4 ── never swept ──────────────────────────────────────────────────────────────

_NEVER = [
    "discovered",
    "enriched",
    "prep_in_progress",
    "applied",
    "response_received",
    "interview",
    "offer",
    "rejected",
    "not_selected",
    "withdrawn",
    "withdrawn_fallback",
]


@pytest.mark.parametrize("stage", _NEVER)
def test_other_stages_are_never_swept(db: sqlite3.Connection, stage: str) -> None:
    jid = _job(db, stage, fp="x")
    assert actions.archive_sweep_counts(db, 1, now=NOW) == {"waiting": 0, "ready": 0, "later": 0}
    assert actions.request_archive_sweep(db, 1, ALL, now=NOW) == SweepResult("nothing")
    assert _row(db, jid)["archived_at"] is None


@pytest.mark.parametrize("stage", ["scored", "briefing_ready"])
@pytest.mark.parametrize("kind", ["prep", "prep_phase_b"])
def test_a_running_prep_blocks_the_sweep_but_a_finished_one_does_not(
    db: sqlite3.Connection, stage: str, kind: str
) -> None:
    busy = _job(db, stage, fp="busy")
    done = _job(db, stage, fp="done")
    _task(db, busy, kind, "running")
    _task(db, done, kind, "succeeded")

    counts = actions.archive_sweep_counts(db, 30, now=NOW)
    assert sum(counts.values()) == 1
    result = actions.request_archive_sweep(db, 30, ALL, now=NOW)

    assert (result.outcome, result.count) == ("done", 1)
    assert _archived(db) == {done}
    assert _row(db, busy)["archived_at"] is None


# 5 ── exclusions ───────────────────────────────────────────────────────────────


def test_archived_duplicate_and_undated_jobs_are_left_alone(db: sqlite3.Connection) -> None:
    kept = _job(db, "scored", fp="kept", archived_at=_STAMP, archive_batch="older")
    _job(db, "scored", fp="dupe", dupe_of="id_kept")
    _job(db, "scored", fp="emptydupe", dupe_of="")  # an empty string is not a duplicate
    _job(db, "scored", fp="undated", created_at=None)
    swept = _job(db, "scored", fp="swept")

    assert actions.archive_sweep_counts(db, 30, now=NOW)["waiting"] == 2
    result = actions.request_archive_sweep(db, 30, {"waiting"}, now=NOW)

    assert result.count == 2
    assert _archived(db) == {kept, swept, "id_emptydupe"}
    assert (_row(db, kept)["archived_at"], _row(db, kept)["archive_batch"]) == (_STAMP, "older")
    assert _row(db, "id_dupe")["archived_at"] is None
    assert _row(db, "id_undated")["archived_at"] is None


# 6 ── age boundary ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("swept_at", "kept_at"),
    [
        ("2026-02-10 23:59:00", "2026-02-11 00:00:00"),
        ("2026-02-10T23:59:00+00:00", "2026-02-11T00:00:00+00:00"),
    ],
)
def test_age_boundary_at_30_days_in_utc(db: sqlite3.Connection, swept_at: str, kept_at: str) -> None:
    """Found 30 local days ago at 23:59 is swept; found 29 days ago at 00:00 is not."""
    old = _job(db, "scored", fp="old", created_at=swept_at)
    young = _job(db, "scored", fp="young", created_at=kept_at)

    assert actions.archive_sweep_counts(db, 30, now=NOW)["waiting"] == 1
    actions.request_archive_sweep(db, 30, {"waiting"}, now=NOW)

    assert _archived(db) == {old}
    assert _row(db, young)["archived_at"] is None


@pytest.mark.parametrize(
    ("swept_at", "kept_at"),
    [
        ("2026-02-11 05:59:00", "2026-02-11 06:00:00"),
        ("2026-02-11T05:59:00+00:00", "2026-02-11T06:00:00+00:00"),
        ("2026-02-10T23:59:00-06:00", "2026-02-11T00:00:00-06:00"),
    ],
)
def test_age_boundary_counts_local_days_not_utc_days(
    db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, swept_at: str, kept_at: str
) -> None:
    """In Chicago (CST, UTC-6, on Feb 11) local midnight is 06:00 UTC, so both stamps are Feb 11 in UTC."""
    monkeypatch.setenv("TZ", "America/Chicago")
    old = _job(db, "scored", fp="old", created_at=swept_at)
    young = _job(db, "scored", fp="young", created_at=kept_at)

    assert actions.archive_sweep_counts(db, 30, now=NOW)["waiting"] == 1
    actions.request_archive_sweep(db, 30, {"waiting"}, now=NOW)

    assert _archived(db) == {old}
    assert _row(db, young)["archived_at"] is None


def test_the_cutoff_agrees_with_the_days_ago_a_row_shows(db: sqlite3.Connection) -> None:
    """A job is swept at N exactly when ``job_story.days_ago`` reads N or more."""
    from findajob.web import job_story

    today = NOW.date()
    for hours in (0, 23, 24, 25, 24 * 29, 24 * 29 + 23, 24 * 30 - 1, 24 * 30, 24 * 30 + 1, 24 * 31):
        created = datetime(2026, 3, 12, 12, 0, tzinfo=UTC).timestamp() - hours * 3600
        stamp = datetime.fromtimestamp(created, UTC).strftime("%Y-%m-%d %H:%M:%S")
        label = job_story.days_ago(stamp, today=today, tz="UTC")
        days = 0 if label == "today" else 1 if label == "yesterday" else int(label.split()[0])
        db.execute("DELETE FROM jobs")
        _job(db, "scored", fp="x", created_at=stamp)
        swept = actions.archive_sweep_counts(db, 30, now=NOW)["waiting"] == 1
        assert swept == (days >= 30), (stamp, label)


# 7 ── batch ────────────────────────────────────────────────────────────────────


def test_every_landed_row_gets_the_same_batch(db: sqlite3.Connection, root: Path) -> None:
    ids = [_job(db, "scored", fp=f"s{i}") for i in range(3)] + [_job(db, "briefing_ready", fp="r")]

    result = actions.request_archive_sweep(db, 30, actions.SWEEP_DEFAULT_LISTS, now=NOW)

    assert result.outcome == "done"
    assert result.batch is not None and actions.SWEEP_BATCH_RE.match(result.batch)
    assert result.count == len(ids)
    for jid in ids:
        flag, batch, _ = _second_read(root, jid)  # committed, not just visible to the caller
        assert flag is not None
        assert batch == result.batch
    second = actions.request_archive_sweep(db, 30, actions.SWEEP_DEFAULT_LISTS, now=NOW)
    assert second.outcome == "nothing"


def test_two_sweeps_get_two_batches(db: sqlite3.Connection) -> None:
    _job(db, "scored", fp="a")
    first = actions.request_archive_sweep(db, 30, {"waiting"}, now=NOW)
    _job(db, "scored", fp="b")
    second = actions.request_archive_sweep(db, 30, {"waiting"}, now=NOW)
    assert first.batch != second.batch


# 8 ── nothing else is written ──────────────────────────────────────────────────


def test_the_sweep_writes_the_flag_and_one_audit_row_per_job_and_nothing_else(
    db: sqlite3.Connection, root: Path
) -> None:
    ids = [_job(db, "scored", fp="a"), _job(db, "materials_drafted", fp="b")]
    before = {j: _row(db, j) for j in ids}

    result = actions.request_archive_sweep(db, 30, actions.SWEEP_DEFAULT_LISTS, now=NOW)

    assert result.count == 2
    for jid in ids:
        after = _row(db, jid)
        for col in ("stage", "stage_updated", "updated_at", "prep_folder_path", "status", "reject_reason"):
            assert after[col] == before[jid][col], col
        assert db.execute("SELECT COUNT(*) FROM feedback_log WHERE job_id=?", (jid,)).fetchone()[0] == 0
        assert (
            db.execute("SELECT COUNT(*) FROM audit_log WHERE job_id=? AND field_changed='stage'", (jid,)).fetchone()[0]
            == 0
        )
        assert _second_read(root, jid)[2] == [("0", "1", "archive_sweep")]
    assert db.execute("SELECT COUNT(*) FROM feedback_log").fetchone()[0] == 0


# 9 ── nothing to do ────────────────────────────────────────────────────────────


def test_no_lists_ticked_writes_nothing(db: sqlite3.Connection, root: Path) -> None:
    jid = _job(db, "scored", fp="a")
    assert actions.request_archive_sweep(db, 30, set(), now=NOW) == SweepResult("nothing")
    assert _row(db, jid)["archived_at"] is None
    assert not db.in_transaction
    assert _events(root, "archive_sweep") == []


def test_nothing_matching_has_no_batch_and_writes_nothing(db: sqlite3.Connection, root: Path) -> None:
    _job(db, "scored", fp="a", created_at=RECENT)
    result = actions.request_archive_sweep(db, 30, ALL, now=NOW)
    assert result == SweepResult("nothing", None, 0)
    assert result.batch is None
    assert not db.in_transaction
    assert db.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0
    assert _events(root, "archive_sweep") == []


# 10 ── confirm-time selection ──────────────────────────────────────────────────


def test_the_confirm_selects_again_and_does_not_trust_the_preview(db: sqlite3.Connection) -> None:
    a = _job(db, "scored", fp="a")
    b = _job(db, "scored", fp="b")
    assert actions.archive_sweep_counts(db, 30, now=NOW)["waiting"] == 2

    db.execute("UPDATE jobs SET stage='applied' WHERE id=?", (b,))  # the operator acts between preview and confirm
    db.commit()
    result = actions.request_archive_sweep(db, 30, {"waiting"}, now=NOW)

    assert result.count == 1
    assert _archived(db) == {a}
    assert _row(db, b)["stage"] == "applied"
    assert _row(db, b)["archived_at"] is None


# 11 ── transaction and busy writer ─────────────────────────────────────────────


def test_an_open_transaction_is_refused(db: sqlite3.Connection) -> None:
    jid = _job(db, "scored", fp="a")
    db.execute("UPDATE jobs SET title='x' WHERE id=?", (jid,))
    assert db.in_transaction
    with pytest.raises(RuntimeError):
        actions.request_archive_sweep(db, 30, ALL, now=NOW)
    db.rollback()
    assert _row(db, jid)["archived_at"] is None


def test_a_busy_writer_returns_busy_and_leaves_nothing_open(db: sqlite3.Connection, root: Path) -> None:
    jid = _job(db, "scored", fp="a")
    gate = sqlite3.connect(root / "pipeline.db", timeout=0.05)
    holder = sqlite3.connect(root / "pipeline.db")
    holder.execute("BEGIN IMMEDIATE")
    try:
        result = actions.request_archive_sweep(gate, 30, ALL, now=NOW)
        assert result == SweepResult("busy")
        assert not gate.in_transaction
    finally:
        holder.rollback()
        holder.close()
        gate.close()
    assert _row(db, jid)["archived_at"] is None
    assert _events(root, "archive_sweep") == []


def test_a_failure_mid_sweep_rolls_everything_back(
    db: sqlite3.Connection, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = [_job(db, "scored", fp=f"s{i}") for i in range(3)]
    real = actions.write_audit
    calls: list[str] = []

    def flaky(conn, job_id, *args, **kw):
        calls.append(job_id)
        if len(calls) == 2:
            raise RuntimeError("audit write failed")
        return real(conn, job_id, *args, **kw)

    monkeypatch.setattr(actions, "write_audit", flaky)
    with pytest.raises(RuntimeError, match="audit write failed"):
        actions.request_archive_sweep(db, 30, {"waiting"}, now=NOW)

    assert not db.in_transaction
    for jid in ids:
        assert _second_read(root, jid) == (None, None, [])
    assert _events(root, "archive_sweep") == []


def test_an_unrelated_operational_error_is_not_reported_as_busy(db: sqlite3.Connection) -> None:
    db.execute("DROP TABLE background_tasks")  # the sweep filter reads it
    db.commit()
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        actions.request_archive_sweep(db, 30, ALL, now=NOW)
    assert not db.in_transaction


@pytest.mark.parametrize("days", [0, -1, 3651, 99999])
def test_days_out_of_range_is_a_value_error(db: sqlite3.Connection, days: int) -> None:
    with pytest.raises(ValueError):
        actions.request_archive_sweep(db, days, ALL, now=NOW)
    with pytest.raises(ValueError):
        actions.archive_sweep_counts(db, days, now=NOW)


def test_the_range_ends_are_accepted(db: sqlite3.Connection) -> None:
    assert actions.request_archive_sweep(db, 1, ALL, now=NOW).outcome == "nothing"
    assert actions.request_archive_sweep(db, 3650, ALL, now=NOW).outcome == "nothing"


# 12 ── event ───────────────────────────────────────────────────────────────────


def test_one_archive_sweep_event_with_the_batch_and_count(db: sqlite3.Connection, root: Path) -> None:
    for i in range(3):
        _job(db, "scored", fp=f"s{i}")

    result = actions.request_archive_sweep(db, 30, {"waiting"}, now=NOW)

    events = _events(root, "archive_sweep")
    assert len(events) == 1
    assert events[0]["batch"] == result.batch
    assert events[0]["count"] == 3
    assert events[0]["days"] == 30
    assert _events(root, "job_archived") == []  # one line per sweep, not one per job


def test_a_failing_event_log_does_not_hide_that_the_sweep_landed(
    db: sqlite3.Connection, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jid = _job(db, "scored", fp="a")

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(actions, "log_event", boom)
    result = actions.request_archive_sweep(db, 30, {"waiting"}, now=NOW)
    assert result.outcome == "done"
    assert _second_read(root, jid)[0] is not None


# 13 ── the duplicate literal ───────────────────────────────────────────────────


def test_the_duplicate_literal_matches_the_all_jobs_one() -> None:
    assert actions._SWEEP_NOT_DUPLICATE_SQL == new_matches.NOT_DUPLICATE_SQL


# ═══ Task 2: undo by batch and the list of past sweeps ═══════════════════════


def _two_sweeps(db: sqlite3.Connection) -> tuple[SweepResult, SweepResult, list[str], list[str], str]:
    a_ids = [_job(db, "scored", fp="a1"), _job(db, "briefing_ready", fp="a2")]
    first = actions.request_archive_sweep(db, 30, actions.SWEEP_DEFAULT_LISTS, now=NOW)
    b_ids = [_job(db, "scored", fp="b1"), _job(db, "scored", fp="b2"), _job(db, "scored", fp="b3")]
    second = actions.request_archive_sweep(db, 30, actions.SWEEP_DEFAULT_LISTS, now=NOW)
    single = _job(db, "scored", fp="single")
    assert actions.request_archive(db, "single").outcome == "done"
    return first, second, a_ids, b_ids, single


def test_undo_brings_back_exactly_that_sweep(db: sqlite3.Connection, root: Path) -> None:
    first, second, a_ids, b_ids, single = _two_sweeps(db)

    result = actions.request_undo_archive_sweep(db, first.batch)

    assert (result.outcome, result.batch, result.count) == ("done", first.batch, 2)
    for jid in a_ids:
        assert _second_read(root, jid)[:2] == (None, None)
    assert _archived(db) == set(b_ids) | {single}
    assert {_row(db, j)["archive_batch"] for j in b_ids} == {second.batch}
    assert _row(db, single)["archive_batch"] is None


def test_a_job_brought_back_and_archived_on_its_own_is_not_touched_by_the_undo(db: sqlite3.Connection) -> None:
    _job(db, "scored", fp="a")
    _job(db, "scored", fp="b")
    sweep = actions.request_archive_sweep(db, 30, {"waiting"}, now=NOW)
    assert actions.request_unarchive(db, "a").outcome == "done"
    assert actions.request_archive(db, "a").outcome == "done"

    result = actions.request_undo_archive_sweep(db, sweep.batch)

    assert result.count == 1
    assert _archived(db) == {"id_a"}
    assert _row(db, "id_a")["archive_batch"] is None
    assert _row(db, "id_b")["archived_at"] is None


def test_undo_audit_rows_and_nothing_else(db: sqlite3.Connection, root: Path) -> None:
    ids = [_job(db, "scored", fp="a"), _job(db, "materials_drafted", fp="b")]
    sweep = actions.request_archive_sweep(db, 30, actions.SWEEP_DEFAULT_LISTS, now=NOW)
    before = {j: _row(db, j) for j in ids}

    assert actions.request_undo_archive_sweep(db, sweep.batch).count == 2

    for jid in ids:
        after = _row(db, jid)
        for col in ("stage", "stage_updated", "updated_at", "prep_folder_path"):
            assert after[col] == before[jid][col], col
        assert _second_read(root, jid)[2] == [("0", "1", "archive_sweep"), ("1", "0", "archive_sweep")]
        assert db.execute("SELECT COUNT(*) FROM feedback_log WHERE job_id=?", (jid,)).fetchone()[0] == 0
        assert (
            db.execute("SELECT COUNT(*) FROM audit_log WHERE job_id=? AND field_changed='stage'", (jid,)).fetchone()[0]
            == 0
        )
    events = _events(root, "archive_sweep_undone")
    assert len(events) == 1
    assert events[0]["batch"] == sweep.batch
    assert events[0]["count"] == 2


@pytest.mark.parametrize(
    "bad",
    ["x", "", "sweep-ZZ", "sweep-" + "A" * 32, "sweep-" + "a" * 32 + "\n", "sweep-" + "a" * 31, "x' OR '1'='1", "b1"],
)
def test_a_malformed_batch_is_not_found_and_runs_no_query_on_jobs(db: sqlite3.Connection, bad: str) -> None:
    jid = _job(db, "scored", fp="a", archived_at=_STAMP, archive_batch=bad)
    statements: list[str] = []
    db.set_trace_callback(statements.append)

    assert actions.request_undo_archive_sweep(db, bad) == SweepResult("not_found")

    db.set_trace_callback(None)
    assert not [s for s in statements if "jobs" in s.lower()]
    assert not [s for s in statements if "begin" in s.lower()]
    assert _row(db, jid)["archived_at"] == _STAMP


def test_a_non_string_batch_is_not_found(db: sqlite3.Connection) -> None:
    assert actions.request_undo_archive_sweep(db, None) == SweepResult("not_found")  # type: ignore[arg-type]


def test_an_unknown_or_already_undone_batch_is_nothing(db: sqlite3.Connection) -> None:
    _job(db, "scored", fp="a")
    sweep = actions.request_archive_sweep(db, 30, {"waiting"}, now=NOW)

    assert actions.request_undo_archive_sweep(db, "sweep-" + "0" * 32) == SweepResult("nothing", "sweep-" + "0" * 32, 0)
    assert actions.request_undo_archive_sweep(db, sweep.batch).outcome == "done"
    again = actions.request_undo_archive_sweep(db, sweep.batch)
    assert (again.outcome, again.count) == ("nothing", 0)
    assert not db.in_transaction


def test_undo_with_a_busy_writer_is_busy(db: sqlite3.Connection, root: Path) -> None:
    jid = _job(db, "scored", fp="a")
    sweep = actions.request_archive_sweep(db, 30, {"waiting"}, now=NOW)
    gate = sqlite3.connect(root / "pipeline.db", timeout=0.05)
    holder = sqlite3.connect(root / "pipeline.db")
    holder.execute("BEGIN IMMEDIATE")
    try:
        assert actions.request_undo_archive_sweep(gate, sweep.batch) == SweepResult("busy", sweep.batch)
        assert not gate.in_transaction
    finally:
        holder.rollback()
        holder.close()
        gate.close()
    assert _row(db, jid)["archived_at"] is not None


def test_a_failure_during_undo_rolls_everything_back(
    db: sqlite3.Connection, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = [_job(db, "scored", fp=f"s{i}") for i in range(3)]
    sweep = actions.request_archive_sweep(db, 30, {"waiting"}, now=NOW)
    real = actions.write_audit
    calls: list[str] = []

    def flaky(conn, job_id, *args, **kw):
        calls.append(job_id)
        if len(calls) == 2:
            raise RuntimeError("audit write failed")
        return real(conn, job_id, *args, **kw)

    monkeypatch.setattr(actions, "write_audit", flaky)
    with pytest.raises(RuntimeError, match="audit write failed"):
        actions.request_undo_archive_sweep(db, sweep.batch)

    assert not db.in_transaction
    for jid in ids:
        assert _second_read(root, jid)[:2] == (_row(db, jid)["archived_at"], sweep.batch)
        assert _second_read(root, jid)[0] is not None
    assert _events(root, "archive_sweep_undone") == []


# ── the list of past sweeps ───────────────────────────────────────────────────


def test_archive_sweeps_lists_live_sweeps_newest_first(db: sqlite3.Connection) -> None:
    assert actions.archive_sweeps(db) == []
    a1 = _job(db, "scored", fp="a1")
    _job(db, "scored", fp="a2")
    first = actions.request_archive_sweep(db, 30, {"waiting"}, now=NOW)
    for fp in ("b1", "b2", "b3"):
        _job(db, "scored", fp=fp)
    second = actions.request_archive_sweep(db, 30, {"waiting"}, now=NOW)
    _job(db, "scored", fp="single")
    actions.request_archive(db, "single")  # batch NULL: never listed
    db.execute("UPDATE jobs SET archived_at='2026-03-01T00:00:00+00:00' WHERE archive_batch=?", (first.batch,))
    db.execute("UPDATE jobs SET archived_at='2026-03-02T00:00:00+00:00' WHERE archive_batch=?", (second.batch,))
    db.commit()

    assert actions.archive_sweeps(db) == [
        (second.batch, 3, "2026-03-02T00:00:00+00:00"),
        (first.batch, 2, "2026-03-01T00:00:00+00:00"),
    ]

    assert actions.request_unarchive(db, "a1").outcome == "done"  # one job back on its own: the count drops
    assert actions.archive_sweeps(db)[1] == (first.batch, 1, "2026-03-01T00:00:00+00:00")
    actions.request_undo_archive_sweep(db, first.batch)
    assert [b for b, _n, _t in actions.archive_sweeps(db)] == [second.batch]
    assert _row(db, a1)["archived_at"] is None


def test_archive_sweeps_ignores_batches_that_are_not_sweeps(db: sqlite3.Connection) -> None:
    _job(db, "scored", fp="a", archived_at=_STAMP, archive_batch="start-fresh-1")
    _job(db, "scored", fp="b", archived_at=_STAMP, archive_batch="sweep-ZZ")
    _job(db, "scored", fp="c", archived_at=None, archive_batch="sweep-" + "a" * 32)  # not archived: not counted
    assert actions.archive_sweeps(db) == []


def test_undo_refuses_an_open_transaction(db: sqlite3.Connection) -> None:
    jid = _job(db, "scored", fp="a")
    db.execute("UPDATE jobs SET title='x' WHERE id=?", (jid,))
    assert db.in_transaction
    with pytest.raises(RuntimeError):
        actions.request_undo_archive_sweep(db, "sweep-" + "a" * 32)
    db.rollback()


# 13 ── any age (#1468) ─────────────────────────────────────────────────────────


def test_any_age_archives_a_job_found_today_and_one_with_no_found_date(db: sqlite3.Connection, root: Path) -> None:
    fresh = _job(db, "scored", fp="fresh", created_at=NOW.strftime("%Y-%m-%d %H:%M:%S"))
    undated = _job(db, "briefing_ready", fp="undated", created_at=None)

    counts = actions.archive_sweep_counts(db, 30, now=NOW, any_age=True)
    assert counts == {"waiting": 1, "ready": 1, "later": 0}
    result = actions.request_archive_sweep(db, 30, actions.SWEEP_DEFAULT_LISTS, now=NOW, any_age=True)

    assert (result.outcome, result.count) == ("done", 2)
    assert _archived(db) == {fresh, undated}
    [event] = _events(root, "archive_sweep")
    assert event["any_age"] is True


def test_any_age_keeps_every_other_exclusion_and_undoes_as_one_batch(db: sqlite3.Connection) -> None:
    swept = _job(db, "scored", fp="swept", created_at=RECENT)
    old = _job(db, "scored", fp="old", archived_at=_STAMP, archive_batch="older")
    _job(db, "waitlisted", fp="later")
    _job(db, "discovered", fp="unscored")
    for i, stage in enumerate(["applied", "response_received", "interview", "offer", "prep_in_progress"]):
        _job(db, stage, fp=f"onward{i}")
    _job(db, "scored", fp="dupe", dupe_of=swept)
    busy = _job(db, "scored", fp="busy")
    _task(db, busy, "prep", "running")

    result = actions.request_archive_sweep(db, 30, actions.SWEEP_DEFAULT_LISTS, now=NOW, any_age=True)

    assert result.count == 1
    assert _archived(db) == {swept, old}
    assert result.batch is not None
    assert actions.request_undo_archive_sweep(db, result.batch).count == 1
    assert _archived(db) == {old}


def test_no_days_without_the_any_age_keyword_is_a_value_error(db: sqlite3.Connection) -> None:
    _job(db, "scored", fp="a")
    with pytest.raises(ValueError):
        actions.request_archive_sweep(db, None, ALL, now=NOW)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        actions.archive_sweep_counts(db, None, now=NOW)  # type: ignore[arg-type]
    assert _archived(db) == set()


def test_an_ordinary_sweep_logs_that_it_was_not_any_age(db: sqlite3.Connection, root: Path) -> None:
    _job(db, "scored", fp="a")
    actions.request_archive_sweep(db, 30, ALL, now=NOW)
    [event] = _events(root, "archive_sweep")
    assert (event["any_age"], event["days"]) == (False, 30)
