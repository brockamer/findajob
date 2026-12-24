"""#1424 — a job stranded at ``prep_in_progress`` returns to a state the user can act on.

Covers the watchdog's stranded-job pass (``reap_stranded_prep``), the guarded
reset it calls (``actions.reset_stranded_prep``), the immediate reset after a
launch that raised, and the strand paths the pass recovers: a worker that died
between the claim and ``record_start``, a folder delete that raised, a folder
move that raised.
"""

from __future__ import annotations

import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from findajob import actions, audit
from findajob.background_tasks import KIND_TIMEOUT_MINUTES, record_failed, record_start
from tests.conftest import init_test_db

SCRIPTS = Path(__file__).parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import watchdog  # noqa: E402

OLD = KIND_TIMEOUT_MINUTES["prep"] + 30  # minutes: past the prep timeout
BRIEFING_NAME = "Tester Briefing - Acme - Sr Ops - 20260513-120000.md"


class _FakePopen:
    pid = 99999

    def __init__(self, args, **_kw):
        pass


@pytest.fixture()
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> sqlite3.Connection:
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    monkeypatch.setattr(actions.subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(watchdog, "load_env", lambda *a, **k: {})
    (tmp_path / "companies").mkdir()
    path = tmp_path / "pipeline.db"
    init_test_db(path)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    yield conn
    conn.close()


def _job(
    db: sqlite3.Connection,
    stage: str,
    *,
    fp: str = "fp",
    folder: Path | None = None,
    briefing: bool = False,
) -> str:
    if folder is not None:
        folder.mkdir(parents=True, exist_ok=True)
        if briefing:
            (folder / BRIEFING_NAME).write_text("# Briefing\n\nBody.")
    db.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, prep_folder_path, stage_updated) "
        "VALUES (?, ?, 'https://x.test', 'Sr Ops', 'Acme', 'test', ?, ?, ?)",
        (f"id_{fp}", fp, stage, str(folder) if folder is not None else None, datetime.now(UTC).isoformat()),
    )
    db.commit()
    return f"id_{fp}"


def _age(db: sqlite3.Connection, job_id: str, *, minutes: int = OLD) -> str:
    """Move the job's ``stage_updated`` into the past (the claim's ISO format) and return it."""
    stamp = (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat()
    db.execute("UPDATE jobs SET stage_updated=? WHERE id=?", (stamp, job_id))
    db.commit()
    return stamp


def _row(db: sqlite3.Connection, job_id: str) -> tuple[str, str | None]:
    r = db.execute("SELECT stage, prep_folder_path FROM jobs WHERE id=?", (job_id,)).fetchone()
    return r["stage"], r["prep_folder_path"]


def _stage_audit(db: sqlite3.Connection, job_id: str) -> list[tuple[str, str]]:
    return [
        (r["old_value"], r["new_value"])
        for r in db.execute(
            "SELECT old_value, new_value FROM audit_log WHERE job_id=? AND field_changed='stage' ORDER BY id",
            (job_id,),
        )
    ]


def _events(name: str) -> list[dict]:
    import json

    path = Path(audit.LOG_PATH)
    if not path.exists():
        return []
    return [
        e for e in (json.loads(line) for line in path.read_text().splitlines() if line.strip()) if e["event"] == name
    ]


# ── the pass: which rows it resets, and to where ────────────────────────────────


def test_no_task_and_old_with_no_folder_returns_to_scored(db):
    job_id = _job(db, "prep_in_progress")
    _age(db, job_id)

    assert watchdog.reap_stranded_prep(db) == 1

    assert _row(db, job_id) == ("scored", None)
    assert _stage_audit(db, job_id) == [("prep_in_progress", "scored")]
    assert [e["to_stage"] for e in _events("watchdog_stranded_prep_reset")] == ["scored"]


def test_a_briefing_on_disk_returns_to_briefing_ready_and_keeps_the_path(db, tmp_path):
    folder = tmp_path / "companies" / "Acme_1"
    job_id = _job(db, "prep_in_progress", folder=folder, briefing=True)
    _age(db, job_id)

    assert watchdog.reap_stranded_prep(db) == 1

    assert _row(db, job_id) == ("briefing_ready", str(folder))
    assert _stage_audit(db, job_id) == [("prep_in_progress", "briefing_ready")]


def _empty_briefing(folder: Path) -> Path:
    folder.mkdir(parents=True)
    (folder / BRIEFING_NAME).write_text("")
    return folder


def test_an_empty_briefing_alone_returns_to_scored_and_stays_on_disk(db, tmp_path):
    """#1621: "Briefing ready" would offer drafts with no research behind them."""
    folder = _empty_briefing(tmp_path / "companies" / "Acme_1")
    job_id = _job(db, "prep_in_progress", folder=folder)
    _age(db, job_id)

    assert watchdog.reap_stranded_prep(db) == 1

    row = db.execute("SELECT stage, prep_folder_path FROM jobs WHERE id=?", (job_id,)).fetchone()
    assert tuple(row) == ("scored", None)
    assert (folder / BRIEFING_NAME).exists()


@pytest.mark.parametrize("kind", ["Resume", "Interview Prep"])
def test_an_empty_briefing_beside_the_users_files_keeps_the_path(db, tmp_path, kind):
    """A reset to scored clears the path, which would take the files off the job's page."""
    folder = _empty_briefing(tmp_path / "companies" / "Acme_1")
    (folder / f"Tester {kind} - Acme - Sr Ops - 20260513-120000.md").write_text("Mine.")
    job_id = _job(db, "prep_in_progress", folder=folder)
    _age(db, job_id)

    assert watchdog.reap_stranded_prep(db) == 1

    row = db.execute("SELECT stage, prep_folder_path FROM jobs WHERE id=?", (job_id,)).fetchone()
    assert tuple(row) == ("briefing_ready", str(folder))


def test_a_briefing_that_cannot_be_read_is_not_taken_for_an_empty_one(db, tmp_path):
    folder = tmp_path / "companies" / "Acme_1"
    folder.mkdir(parents=True)
    (folder / BRIEFING_NAME).write_bytes(b"\xff\xfe not text")
    job_id = _job(db, "prep_in_progress", folder=folder)
    _age(db, job_id)

    assert watchdog.reap_stranded_prep(db) == 1

    row = db.execute("SELECT stage, prep_folder_path FROM jobs WHERE id=?", (job_id,)).fetchone()
    assert tuple(row) == ("briefing_ready", str(folder))


def test_a_path_without_a_briefing_file_returns_to_scored_and_clears_the_path(db, tmp_path):
    folder = tmp_path / "companies" / "Acme_1"
    job_id = _job(db, "prep_in_progress", folder=folder, briefing=False)
    _age(db, job_id)

    assert watchdog.reap_stranded_prep(db) == 1

    assert _row(db, job_id) == ("scored", None)


def test_a_path_to_a_deleted_folder_returns_to_scored(db, tmp_path):
    job_id = _job(db, "prep_in_progress")
    db.execute("UPDATE jobs SET prep_folder_path=? WHERE id=?", (str(tmp_path / "companies" / "Gone"), job_id))
    db.commit()
    _age(db, job_id)

    assert watchdog.reap_stranded_prep(db) == 1

    assert _row(db, job_id) == ("scored", None)


def test_a_young_row_is_not_reset(db):
    job_id = _job(db, "prep_in_progress")
    _age(db, job_id, minutes=KIND_TIMEOUT_MINUTES["prep"] - 5)

    assert watchdog.reap_stranded_prep(db) == 0

    assert _row(db, job_id)[0] == "prep_in_progress"
    assert _stage_audit(db, job_id) == []


@pytest.mark.parametrize("kind", ["prep", "prep_phase_b"])
def test_a_row_with_a_running_task_is_not_reset(db, kind):
    job_id = _job(db, "prep_in_progress")
    record_start(db, job_id=job_id, kind=kind)
    _age(db, job_id)

    assert watchdog.reap_stranded_prep(db) == 0

    assert _row(db, job_id)[0] == "prep_in_progress"


def test_a_row_whose_task_finished_is_reset(db):
    """The reaper failed the task but its reset never landed: no running task, so this pass takes the row."""
    job_id = _job(db, "prep_in_progress")
    task_id = record_start(db, job_id=job_id, kind="prep")
    assert record_failed(db, task_id, error_message="watchdog: subprocess > 60min")
    _age(db, job_id)

    assert watchdog.reap_stranded_prep(db) == 1

    assert _row(db, job_id)[0] == "scored"


def test_other_stages_are_left_alone(db):
    ids = [_job(db, stage, fp=stage) for stage in ("scored", "briefing_ready", "materials_drafted", "rejected")]
    for job_id in ids:
        _age(db, job_id)

    assert watchdog.reap_stranded_prep(db) == 0


@pytest.mark.parametrize("stamp", ["not a date", "", "2026-13-45T99:00:00"])
def test_an_unparseable_stage_updated_is_skipped(db, stamp):
    job_id = _job(db, "prep_in_progress")
    db.execute("UPDATE jobs SET stage_updated=? WHERE id=?", (stamp, job_id))
    db.commit()

    assert watchdog.reap_stranded_prep(db) == 0

    assert _row(db, job_id)[0] == "prep_in_progress"
    assert _stage_audit(db, job_id) == []


def test_a_null_stage_updated_falls_back_to_updated_at(db):
    """A row inserted by hand has no stage_updated: its age comes from updated_at, then created_at."""
    old_job = _job(db, "prep_in_progress", fp="old")
    young_job = _job(db, "prep_in_progress", fp="young")
    old_stamp = (datetime.now(UTC) - timedelta(minutes=OLD)).isoformat()
    db.execute("UPDATE jobs SET stage_updated=NULL, updated_at=? WHERE id=?", (old_stamp, old_job))
    db.execute("UPDATE jobs SET stage_updated=NULL WHERE id=?", (young_job,))  # updated_at is now
    db.commit()

    assert watchdog.reap_stranded_prep(db) == 1

    assert _row(db, old_job)[0] == "scored"
    assert _row(db, young_job)[0] == "prep_in_progress"


def test_a_null_stage_updated_and_updated_at_falls_back_to_created_at(db):
    job_id = _job(db, "prep_in_progress")
    old_stamp = (datetime.now(UTC) - timedelta(minutes=OLD)).strftime("%Y-%m-%d %H:%M:%S")
    db.execute("UPDATE jobs SET stage_updated=NULL, updated_at=NULL, created_at=? WHERE id=?", (old_stamp, job_id))
    db.commit()

    assert watchdog.reap_stranded_prep(db) == 1

    assert _row(db, job_id)[0] == "scored"
    # The write compared the column it read (NULL), and stamped it.
    assert db.execute("SELECT stage_updated FROM jobs WHERE id=?", (job_id,)).fetchone()[0] is not None


def test_a_present_but_unreadable_stage_updated_does_not_fall_back(db):
    job_id = _job(db, "prep_in_progress")
    old_stamp = (datetime.now(UTC) - timedelta(minutes=OLD)).isoformat()
    db.execute(
        "UPDATE jobs SET stage_updated='garbage', updated_at=?, created_at=? WHERE id=?", (old_stamp,) * 2 + (job_id,)
    )
    db.commit()

    assert watchdog.reap_stranded_prep(db) == 0


def test_the_pass_does_not_depend_on_the_callers_row_factory(tmp_path):
    conn = sqlite3.connect(tmp_path / "plain.db")
    from findajob.db.migrate import apply_pending

    apply_pending(conn)
    assert conn.row_factory is None
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, stage_updated) "
        "VALUES ('j', 'f', 'https://x.test', 'T', 'C', 'test', 'prep_in_progress', ?)",
        ((datetime.now(UTC) - timedelta(minutes=OLD)).isoformat(),),
    )
    conn.commit()

    assert watchdog.reap_stranded_prep(conn) == 1
    conn.close()


def test_sqlites_own_timestamp_format_is_read(db):
    job_id = _job(db, "prep_in_progress")
    stamp = (datetime.now(UTC) - timedelta(minutes=OLD)).strftime("%Y-%m-%d %H:%M:%S")
    db.execute("UPDATE jobs SET stage_updated=? WHERE id=?", (stamp, job_id))
    db.commit()

    assert watchdog.reap_stranded_prep(db) == 1


def test_a_claim_landing_between_the_read_and_the_write_is_not_overwritten(db, monkeypatch):
    """The row is re-claimed (new stage_updated) after the pass read it: the conditional UPDATE writes nothing."""
    job_id = _job(db, "prep_in_progress")
    _age(db, job_id)
    real = watchdog.reset_stranded_prep

    def _claimed_meanwhile(conn, jid, *, seen_stage_updated):
        conn.execute("UPDATE jobs SET stage_updated=? WHERE id=?", (datetime.now(UTC).isoformat(), jid))
        conn.commit()
        return real(conn, jid, seen_stage_updated=seen_stage_updated)

    monkeypatch.setattr(watchdog, "reset_stranded_prep", _claimed_meanwhile)

    assert watchdog.reap_stranded_prep(db) == 0

    assert _row(db, job_id)[0] == "prep_in_progress"
    assert _stage_audit(db, job_id) == []


def test_a_task_started_between_the_read_and_the_write_is_not_overwritten(db, monkeypatch):
    job_id = _job(db, "prep_in_progress")
    _age(db, job_id)
    real = watchdog.reset_stranded_prep

    def _launched_meanwhile(conn, jid, *, seen_stage_updated):
        record_start(conn, job_id=jid, kind="prep")
        return real(conn, jid, seen_stage_updated=seen_stage_updated)

    monkeypatch.setattr(watchdog, "reset_stranded_prep", _launched_meanwhile)

    assert watchdog.reap_stranded_prep(db) == 0

    assert _row(db, job_id)[0] == "prep_in_progress"


def test_the_helper_refuses_a_path_that_changed_since_it_was_read(db, tmp_path, monkeypatch):
    """The UPDATE pins ``prep_folder_path``: a writer that changes it between the read and the write wins."""
    import findajob.prep.briefing as briefing_mod

    folder = tmp_path / "companies" / "Acme_1"
    job_id = _job(db, "prep_in_progress", folder=folder, briefing=True)
    seen = _age(db, job_id)
    real = briefing_mod.find_briefing

    def _path_changes_meanwhile(path):
        found = real(path)
        db.execute("UPDATE jobs SET prep_folder_path='elsewhere' WHERE id=?", (job_id,))
        db.commit()
        return found

    monkeypatch.setattr(briefing_mod, "find_briefing", _path_changes_meanwhile)

    assert actions.reset_stranded_prep(db, job_id, seen_stage_updated=seen) is None

    assert _row(db, job_id) == ("prep_in_progress", "elsewhere")


@pytest.mark.parametrize("stage_dir", ["_waitlisted", "_rejected"])
def test_a_briefing_under_a_stage_directory_is_moved_back_to_companies(db, tmp_path, stage_dir):
    stranded = tmp_path / "companies" / stage_dir / "Acme_1"
    job_id = _job(db, "prep_in_progress", folder=stranded, briefing=True)
    _age(db, job_id)

    assert watchdog.reap_stranded_prep(db) == 1

    dest = tmp_path / "companies" / "Acme_1"
    assert _row(db, job_id) == ("briefing_ready", str(dest))
    assert (dest / BRIEFING_NAME).is_file()
    assert not stranded.exists()
    assert _stage_audit(db, job_id) == [("prep_in_progress", "briefing_ready")]
    assert len(_events("prep_stranded_folder_moved")) == 1


def test_a_stage_directory_briefing_whose_destination_exists_returns_to_scored(db, tmp_path):
    stranded = tmp_path / "companies" / "_waitlisted" / "Acme_1"
    job_id = _job(db, "prep_in_progress", folder=stranded, briefing=True)
    (tmp_path / "companies" / "Acme_1").mkdir()
    _age(db, job_id)

    assert watchdog.reap_stranded_prep(db) == 1

    assert _row(db, job_id) == ("scored", None)
    assert (stranded / BRIEFING_NAME).is_file()  # nothing moved, nothing deleted
    assert len(_events("prep_stranded_folder_kept")) == 1


def test_a_move_that_raises_after_the_commit_is_logged_and_left(db, tmp_path, monkeypatch):
    stranded = tmp_path / "companies" / "_waitlisted" / "Acme_1"
    job_id = _job(db, "prep_in_progress", folder=stranded, briefing=True)
    _age(db, job_id)

    def _boom(_src, _dst, *a, **k):
        raise OSError("cross-device link")

    monkeypatch.setattr(actions.shutil, "move", _boom)

    assert watchdog.reap_stranded_prep(db) == 1

    assert _row(db, job_id) == ("briefing_ready", str(tmp_path / "companies" / "Acme_1"))
    assert (stranded / BRIEFING_NAME).is_file()
    assert [e["error"] for e in _events("prep_stranded_move_failed")] == ["OSError: cross-device link"]


def test_a_reactivate_and_prep_whose_move_raised_with_a_briefing_is_brought_back(db, tmp_path, monkeypatch):
    waitlisted = tmp_path / "companies" / "_waitlisted" / "Acme_1"
    job_id = _job(db, "waitlisted", folder=waitlisted, briefing=True)
    real_move = actions.shutil.move

    def _boom(_src, _dst, *a, **k):
        raise OSError("device busy")

    monkeypatch.setattr(actions.shutil, "move", _boom)
    with pytest.raises(OSError):
        actions.request_reactivate_and_prep(db, "fp")
    monkeypatch.setattr(actions.shutil, "move", real_move)
    _age(db, job_id)

    assert watchdog.reap_stranded_prep(db) == 1

    assert _row(db, job_id) == ("briefing_ready", str(tmp_path / "companies" / "Acme_1"))
    assert (tmp_path / "companies" / "Acme_1" / BRIEFING_NAME).is_file()


def test_the_helper_refuses_a_stale_stage_updated(db):
    job_id = _job(db, "prep_in_progress")
    seen = _age(db, job_id)
    db.execute("UPDATE jobs SET stage_updated=? WHERE id=?", (datetime.now(UTC).isoformat(), job_id))
    db.commit()

    assert actions.reset_stranded_prep(db, job_id, seen_stage_updated=seen) is None

    assert _row(db, job_id)[0] == "prep_in_progress"


def test_a_row_error_is_rolled_back_and_the_sweep_continues(db, monkeypatch):
    first = _job(db, "prep_in_progress", fp="a")
    second = _job(db, "prep_in_progress", fp="b")
    for job_id in (first, second):
        _age(db, job_id)
    db.execute("UPDATE jobs SET stage_updated=? WHERE id=?", ("2020-01-01T00:00:00+00:00", first))
    db.commit()
    real_write_audit = actions.write_audit
    calls: list[str] = []

    def _write_audit(conn, job_id, *args, **kwargs):
        calls.append(job_id)
        if len(calls) == 1:
            raise sqlite3.OperationalError("disk I/O error")
        return real_write_audit(conn, job_id, *args, **kwargs)

    monkeypatch.setattr(actions, "write_audit", _write_audit)

    assert watchdog.reap_stranded_prep(db) == 1

    assert _row(db, first)[0] == "prep_in_progress"
    assert _row(db, second)[0] == "scored"
    errors = _events("watchdog_prep_row_error")
    assert [(e["job_id"], e["error_type"]) for e in errors] == [(first, "OperationalError")]


def test_main_runs_the_pass_after_both_reapers(db, monkeypatch):
    order: list[str] = []
    for name in ("reap_prep", "reap_prep_phase_b", "reap_stranded_prep"):
        monkeypatch.setattr(watchdog, name, lambda conn, n=name: order.append(n) or 0)
    for name in (
        "reap_briefing_ready_stale",
        "reap_interview_prep",
        "reap_speculative_research",
        "reap_podcast",
        "reap_study_materials",
        "sweep_orphan_folders",
    ):
        monkeypatch.setattr(watchdog, name, lambda conn: 0)

    class _Keep:
        def __init__(self, conn):
            self._conn = conn

        def __getattr__(self, name):
            return getattr(self._conn, name)

        def close(self):
            pass

    monkeypatch.setattr(watchdog, "connect", lambda *a, **k: _Keep(db))

    watchdog.main()

    assert order == ["reap_prep", "reap_prep_phase_b", "reap_stranded_prep"]
    assert _events("watchdog_run")[0]["stranded_prep_reset"] == 0


@pytest.mark.parametrize("start", ["scored", "briefing_ready"])
def test_a_stranded_redo_returns_to_the_start(db, tmp_path, start):
    """#1584: a research redo keeps the old folder, and a briefing in it does not decide the stage."""
    folder = tmp_path / "companies" / "Acme_1"
    job_id = _job(db, start, folder=folder, briefing=True)
    claim = {"from_stages": (start,), "audit_old_value": start, "changed_by": actions.RESEARCH_REDO}
    assert actions.claim_prep_slot(db, job_id, **claim) == "claimed"
    _age(db, job_id)

    assert watchdog.reap_stranded_prep(db) == 1

    assert _row(db, job_id) == (start, str(folder))
    assert _stage_audit(db, job_id) == [(start, "prep_in_progress"), ("prep_in_progress", start)]
    assert [e["to_stage"] for e in _events("watchdog_stranded_prep_reset")] == [start]


# ── the strand paths the pass recovers ──────────────────────────────────────────


def test_worker_death_between_the_claim_and_record_start(db):
    job_id = _job(db, "scored")
    assert (
        actions.claim_prep_slot(db, job_id, from_stages=("scored",), audit_old_value="scored", changed_by="user")
        == "claimed"
    )
    assert db.execute("SELECT COUNT(*) FROM background_tasks").fetchone()[0] == 0
    _age(db, job_id)

    assert watchdog.reap_stranded_prep(db) == 1

    assert _row(db, job_id) == ("scored", None)


def test_a_folder_delete_that_raised_in_redo(db, tmp_path, monkeypatch):
    folder = tmp_path / "companies" / "Acme_1"
    job_id = _job(db, "materials_drafted", folder=folder)
    (folder / "Tester Resume - Acme - Sr Ops - 1.md").write_text("draft")  # Redo deletes only a folder with drafts
    # Redo is refused without a usable posting (#1523).
    posting = "Coordinate weekly deliveries across two warehouses and lead the operations team."
    db.execute("UPDATE jobs SET raw_jd_text=? WHERE id=?", (posting, job_id))
    db.commit()

    def _boom(_path, *a, **k):
        raise OSError("device busy")

    monkeypatch.setattr(actions.shutil, "rmtree", _boom)
    with pytest.raises(OSError):
        actions.request_regenerate(db, "fp")
    assert _row(db, job_id)[0] == "prep_in_progress"
    assert db.execute("SELECT COUNT(*) FROM background_tasks").fetchone()[0] == 0
    _age(db, job_id)

    assert watchdog.reap_stranded_prep(db) == 1

    assert _row(db, job_id) == ("scored", None)


def test_a_folder_move_that_raised_in_reactivate_and_prep(db, tmp_path, monkeypatch):
    waitlisted = tmp_path / "companies" / "_waitlisted" / "Acme_1"
    job_id = _job(db, "waitlisted", folder=waitlisted)

    def _boom(_src, _dst, *a, **k):
        raise OSError("cross-device link")

    monkeypatch.setattr(actions.shutil, "move", _boom)
    with pytest.raises(OSError):
        actions.request_reactivate_and_prep(db, "fp")
    assert _row(db, job_id)[0] == "prep_in_progress"
    assert db.execute("SELECT COUNT(*) FROM background_tasks").fetchone()[0] == 0
    _age(db, job_id)

    assert watchdog.reap_stranded_prep(db) == 1

    assert _row(db, job_id) == ("scored", None)


# ── a launch that raised resets the job at once ─────────────────────────────────


def _popen_raises(monkeypatch):
    def _boom(*_a, **_k):
        raise OSError("exec format error")

    monkeypatch.setattr(actions.subprocess, "Popen", _boom)


def test_a_failed_phase_a_launch_returns_the_job_to_scored_and_still_raises(db, monkeypatch):
    job_id = _job(db, "scored")
    _popen_raises(monkeypatch)

    with pytest.raises(OSError, match="exec format error"):
        actions.request_prep(db, "fp")

    assert _row(db, job_id) == ("scored", None)
    task = db.execute("SELECT kind, status FROM background_tasks WHERE job_id=?", (job_id,)).fetchone()
    assert (task["kind"], task["status"]) == ("prep", "failed")
    assert _stage_audit(db, job_id)[-1] == ("prep_in_progress", "scored")


def test_a_failed_phase_b_launch_returns_the_job_to_briefing_ready_with_its_folder(db, tmp_path, monkeypatch):
    folder = tmp_path / "companies" / "Acme_1"
    job_id = _job(db, "briefing_ready", folder=folder, briefing=True)
    _popen_raises(monkeypatch)

    with pytest.raises(OSError):
        actions.request_continue_prep(db, "fp")

    assert _row(db, job_id) == ("briefing_ready", str(folder))
    task = db.execute("SELECT kind, status FROM background_tasks WHERE job_id=?", (job_id,)).fetchone()
    assert (task["kind"], task["status"]) == ("prep_phase_b", "failed")


def test_a_failed_reactivate_and_prep_launch_keeps_the_briefing_it_moved_back(db, tmp_path, monkeypatch):
    waitlisted = tmp_path / "companies" / "_waitlisted" / "Acme_1"
    job_id = _job(db, "waitlisted", folder=waitlisted, briefing=True)
    _popen_raises(monkeypatch)

    with pytest.raises(OSError, match="exec format error"):
        actions.request_reactivate_and_prep(db, "fp")

    dest = tmp_path / "companies" / "Acme_1"
    assert _row(db, job_id) == ("briefing_ready", str(dest))
    assert (dest / BRIEFING_NAME).is_file()
    assert _stage_audit(db, job_id)[-1] == ("prep_in_progress", "briefing_ready")


def test_a_failed_reactivate_and_prep_launch_does_not_take_an_empty_briefing_for_research(db, tmp_path, monkeypatch):
    folder = _empty_briefing(tmp_path / "companies" / "_waitlisted" / "Acme_1")
    job_id = _job(db, "waitlisted", folder=folder)
    _popen_raises(monkeypatch)

    with pytest.raises(OSError, match="exec format error"):
        actions.request_reactivate_and_prep(db, "fp")

    assert _row(db, job_id) == ("scored", None)
    assert (tmp_path / "companies" / "Acme_1" / BRIEFING_NAME).is_file()


def test_a_failed_launch_never_overwrites_a_newer_claim(db, monkeypatch):
    """The reset keeps the "no newer prep run" half of the run token."""
    job_id = _job(db, "scored")

    def _boom_after_a_newer_claim(*_a, **_k):
        record_start(db, job_id=job_id, kind="prep")  # a newer run's task
        raise OSError("exec format error")

    monkeypatch.setattr(actions.subprocess, "Popen", _boom_after_a_newer_claim)

    with pytest.raises(OSError):
        actions.request_prep(db, "fp")

    assert _row(db, job_id)[0] == "prep_in_progress"


def test_a_reset_that_fails_after_a_failed_launch_does_not_mask_the_launch_error(db, monkeypatch):
    _job(db, "scored")
    _popen_raises(monkeypatch)

    def _boom(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(actions, "reset_prep_to_scored", _boom)

    with pytest.raises(OSError, match="exec format error"):
        actions.request_prep(db, "fp")

    assert [e["error"] for e in _events("prep_reset_failed")] == ["OperationalError: database is locked"]
