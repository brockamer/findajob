"""``findajob.interview.research.save_briefing``: a saved briefing never costs an existing file (#1585).

The waits between tries are the only moments when another writer can commit, so ``Waits`` stands in
for ``sleep`` there: it plays the other writer's next step.
"""

from __future__ import annotations

import errno
import hashlib
import os
import sqlite3
import sys
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from findajob import actions
from findajob.db import connect
from findajob.interview import research
from findajob.interview.research import SavedBriefing, save_briefing
from findajob.prep.briefing import HOLDING_FOLDERS, find_briefing, research_state
from findajob.prep.quarantine import quarantine_stale_prep_folders
from findajob.prep_naming import prep_folder_prefix
from tests.job_page_seed import make_base, seed_job

SCRIPTS = Path(__file__).parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import watchdog  # noqa: E402

COMPANY, TITLE = "Lakeside Supply", "Operations Coordinator"  # the defaults of ``seed_job``
PREFIX = prep_folder_prefix(COMPANY, TITLE)
NOW = datetime(2026, 12, 24, 10, 0, 0)
TEXT = "# Research\n\nThe company moves goods — by rail."
OLD = f"{PREFIX}2026-12-01_090000"
SENT = {
    "Candidate Resume - Lakeside Supply.md": "resume",
    "Candidate Resume - Lakeside Supply.applied-2026-12-02.md": "resume",
    "Candidate Resume - Lakeside Supply.docx": "word",
    "JD - Lakeside Supply - Operations Coordinator.txt": "posting",
}


def _briefing(second: int, ext: str = "md") -> str:
    return f"Candidate Briefing - {COMPANY} - {TITLE} - 20261224-1000{second:02}.{ext}"


class Waits:
    """Stands in for ``sleep``. Each wait must find the write lock released, then runs the next step."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.count = 0
        self.steps: list[Callable[[], object]] = []

    def __call__(self, _seconds: float) -> None:
        assert not self.conn.in_transaction
        self.count += 1
        if self.steps:
            self.steps.pop(0)()


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = make_base(tmp_path, monkeypatch)
    monkeypatch.setattr(actions, "BASE", str(path))
    monkeypatch.setattr(watchdog, "BASE", str(path))
    monkeypatch.setattr(research, "read_file_prefix", lambda: "Candidate")
    return path


@pytest.fixture()
def root(base: Path) -> Path:
    companies = base / "companies"
    (companies / "_applied").mkdir()
    return companies


@pytest.fixture()
def db(base: Path) -> Iterator[sqlite3.Connection]:
    conn = connect(base / "pipeline.db", timeout=0.05)
    conn.row_factory = sqlite3.Row
    yield conn
    conn.close()


@pytest.fixture()
def waits(db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> Waits:
    fake = Waits(db)
    monkeypatch.setattr(research, "sleep", fake)
    return fake


def _folder(root: Path, place: str = "_applied", files: dict[str, str] = SENT) -> Path:
    folder = root / place / OLD
    folder.mkdir(parents=True)
    for name, text in files.items():
        (folder / name).write_text(text, encoding="utf-8")
        os.utime(folder / name, (1_000_000, 1_000_000))
    return folder


def _tree(root: Path) -> dict[str, tuple[str, int] | None]:
    """Every name below ``root``: a file's hash and time, or None for a folder."""
    return {
        str(p.relative_to(root)): (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
        if p.is_file()
        else None
        for p in root.rglob("*")
    }


def _save(db: sqlite3.Connection, job_id: str, root: Path, **kwargs: Any) -> SavedBriefing:
    return save_briefing(db, job_id, TEXT, companies_root=root, now=NOW, **kwargs)


def _stored(db: sqlite3.Connection, job_id: str) -> str | None:
    return db.execute("SELECT prep_folder_path FROM jobs WHERE id=?", (job_id,)).fetchone()[0]


def _commit_path(base: Path, job_id: str, path: Path) -> None:
    """Another process's commit. No timeout, so it fails at once if the save still holds the lock."""
    other = connect(base / "pipeline.db", timeout=0)
    try:
        other.execute("UPDATE jobs SET prep_folder_path=? WHERE id=?", (str(path), job_id))
        other.commit()
    finally:
        other.close()


def test_a_new_folder_is_made_under_applied(base: Path, root: Path, db: sqlite3.Connection, waits: Waits) -> None:
    job_id = seed_job(base, stage="interview")
    result = _save(db, job_id, root)

    folder = root / "_applied" / f"{PREFIX}2026-12-24_100000"
    assert result == SavedBriefing("saved", str(folder), _briefing(0), _briefing(0, "docx"))
    assert _stored(db, job_id) == str(folder)
    assert [p.name for p in folder.iterdir()] == [_briefing(0)]
    assert (folder / _briefing(0)).read_text(encoding="utf-8") == TEXT
    assert find_briefing(folder) == folder / _briefing(0)
    plain = base / "plain.md"
    plain.write_text("x")
    assert (folder / _briefing(0)).stat().st_mode == plain.stat().st_mode
    assert waits.count == 0 and not db.in_transaction


def test_an_existing_folder_gains_only_the_briefing(
    base: Path, root: Path, db: sqlite3.Connection, waits: Waits
) -> None:
    folder = _folder(root)
    job_id = seed_job(base, stage="interview", prep_folder_path=str(folder))
    before = _tree(root)
    result = _save(db, job_id, root)

    assert result == SavedBriefing("saved", str(folder), _briefing(0), _briefing(0, "docx"))
    assert set(_tree(root)) - set(before) == {f"_applied/{OLD}/{_briefing(0)}"}
    assert _stored(db, job_id) == str(folder)


@pytest.mark.parametrize("empty_mtime", [1_000_000, 4_000_000_000], ids=["old", "from-the-future"])
def test_no_existing_file_changes(
    base: Path, root: Path, db: sqlite3.Connection, waits: Waits, empty_mtime: int
) -> None:
    empty = "Candidate Briefing - Lakeside Supply - 20261201-090000.md"
    folder = _folder(root, files={**SENT, empty: ""})
    os.utime(folder / empty, (empty_mtime, empty_mtime))
    job_id = seed_job(base, stage="interview", prep_folder_path=str(folder))
    before = _tree(root)

    assert _save(db, job_id, root).outcome == "saved"
    after = _tree(root)
    assert {name: after.get(name) for name in before} == before
    assert set(after) - set(before) == {f"_applied/{OLD}/{_briefing(0)}"}
    assert find_briefing(folder) == folder / _briefing(0)
    assert research_state(str(folder), root) == "ready"


def test_existing_research_is_used_and_nothing_is_written(
    base: Path, root: Path, db: sqlite3.Connection, waits: Waits
) -> None:
    folder = _folder(root, files={"briefing.md": "research"})
    job_id = seed_job(base, stage="interview", prep_folder_path=str(folder))
    before = _tree(root)
    assert _save(db, job_id, root) == SavedBriefing("already", str(folder))
    assert _tree(root) == before
    assert not db.in_transaction


def test_a_name_collision_takes_the_next_second(base: Path, root: Path, db: sqlite3.Connection, waits: Waits) -> None:
    # An empty briefing has the first name, and a Word file has the second.
    folder = _folder(root, files={_briefing(0): "", _briefing(1, "docx"): "word"})
    job_id = seed_job(base, stage="interview", prep_folder_path=str(folder))
    before = _tree(root)

    result = _save(db, job_id, root)
    assert (result.briefing_name, result.docx_name) == (_briefing(2), _briefing(2, "docx"))
    after = _tree(root)
    assert {name: after.get(name) for name in before} == before
    assert set(after) - set(before) == {f"_applied/{OLD}/{_briefing(2)}"}


@pytest.mark.parametrize("place", ["_applied", "_rejected", "_applied/_rejected"])
def test_a_moved_folder_is_followed(base: Path, root: Path, db: sqlite3.Connection, waits: Waits, place: str) -> None:
    """The mover has committed the new path, and moves the folder only during the wait."""
    folder = _folder(root, place)
    target = root / OLD
    job_id = seed_job(base, stage="scored", prep_folder_path=str(target))
    waits.steps.append(lambda: folder.rename(target))

    assert _save(db, job_id, root).folder == str(target)
    assert waits.count == 1
    assert {p.name for p in target.iterdir()} == {*SENT, _briefing(0)}
    assert not folder.exists()
    assert _stored(db, job_id) == str(target)


def test_a_folder_moved_before_its_commit_is_followed(
    base: Path, root: Path, db: sqlite3.Connection, waits: Waits
) -> None:
    """``_move_folder_to_applied``: the folder has moved, and the path is committed during the wait."""
    folder = _folder(root)
    job_id = seed_job(base, stage="interview", prep_folder_path=str(root / OLD))
    waits.steps.append(lambda: _commit_path(base, job_id, folder))

    assert _save(db, job_id, root).folder == str(folder)
    assert waits.count == 1
    assert {p.name for p in folder.iterdir()} == {*SENT, _briefing(0)}
    assert not (root / OLD).exists()


@pytest.mark.parametrize("moment", ["before-the-replace", "after-the-replace"])
def test_a_folder_that_disappears_during_the_save_is_retried(
    base: Path, root: Path, db: sqlite3.Connection, waits: Waits, monkeypatch: pytest.MonkeyPatch, moment: str
) -> None:
    folder, target = _folder(root, ""), root / "_applied" / OLD
    job_id = seed_job(base, stage="interview", prep_folder_path=str(folder))
    real = os.replace

    def replace(*args: Any, **kwargs: Any) -> None:
        if moment == "before-the-replace" and folder.exists():
            folder.rename(target)
        real(*args, **kwargs)
        if folder.exists():
            folder.rename(target)

    monkeypatch.setattr(os, "replace", replace)

    def commit_late() -> None:
        assert {p.name for p in target.iterdir()} == set(SENT)  # the first try took its file back
        _commit_path(base, job_id, target)

    waits.steps.append(commit_late)
    assert _save(db, job_id, root).folder == str(target)
    assert waits.count == 1
    assert {p.name for p in target.iterdir()} == {*SENT, _briefing(0)}
    assert not folder.exists()


@pytest.mark.parametrize("place", ["", *HOLDING_FOLDERS])
def test_a_new_name_is_free_in_every_holding_folder(
    base: Path, root: Path, db: sqlite3.Connection, waits: Waits, place: str
) -> None:
    taken = root / place / f"{PREFIX}2026-12-24_100000"
    taken.mkdir(parents=True)
    job_id = seed_job(base, stage="interview")

    result = _save(db, job_id, root)
    assert result.folder == str(root / "_applied" / f"{PREFIX}2026-12-24_100001")
    assert result.briefing_name == _briefing(1)
    assert list(taken.iterdir()) == []
    if place != "_applied":
        assert not (root / "_applied" / taken.name).exists()


def test_an_unreadable_folder_saves_nothing(
    base: Path, root: Path, db: sqlite3.Connection, waits: Waits, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _folder(root)
    job_id = seed_job(base, stage="interview", prep_folder_path=str(folder))
    before = _tree(root)
    real = os.scandir

    def scandir(path: Any = ".") -> Any:
        if not isinstance(path, int) and os.fspath(path) == str(folder):
            raise PermissionError(str(path))
        return real(path)

    with monkeypatch.context() as patched:
        patched.setattr(os, "scandir", scandir)
        assert _save(db, job_id, root) == SavedBriefing("failed")
    assert waits.count == 4
    assert _tree(root) == before
    assert _stored(db, job_id) == str(folder)
    assert not db.in_transaction


def test_a_full_disk_leaves_nothing_behind(
    base: Path, root: Path, db: sqlite3.Connection, waits: Waits, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _folder(root)
    job_id = seed_job(base, stage="interview", prep_folder_path=str(folder))
    before = _tree(root)

    def full(_fd: int) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "fsync", full)
    assert _save(db, job_id, root) == SavedBriefing("failed")
    assert _tree(root) == before


def test_a_new_prep_wins(base: Path, root: Path, db: sqlite3.Connection, waits: Waits) -> None:
    folder = _folder(root)
    job_id = seed_job(base, stage="prep_in_progress", prep_folder_path=str(folder))
    before = _tree(root)
    assert _save(db, job_id, root) == SavedBriefing("new_prep")
    assert _tree(root) == before
    assert waits.count == 0 and not db.in_transaction


@pytest.mark.parametrize("has_folder", [True, False], ids=["existing-folder", "new-folder"])
def test_a_failed_update_removes_only_its_own_files(
    base: Path, root: Path, db: sqlite3.Connection, waits: Waits, has_folder: bool
) -> None:
    folder = _folder(root)
    job_id = seed_job(base, stage="interview", prep_folder_path=str(folder) if has_folder else None)
    # The UPDATE then matches no row, which the write lock makes impossible otherwise.
    db.execute("CREATE TRIGGER refuse BEFORE UPDATE OF prep_folder_path ON jobs BEGIN SELECT RAISE(IGNORE); END")
    db.commit()
    before = _tree(root)

    assert _save(db, job_id, root) == SavedBriefing("failed")
    assert waits.count == 4
    assert _tree(root) == before
    assert db.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0


def test_a_locked_database_is_tried_again(base: Path, root: Path, db: sqlite3.Connection, waits: Waits) -> None:
    job_id = seed_job(base, stage="interview")
    other = connect(base / "pipeline.db")
    other.execute("BEGIN IMMEDIATE")
    waits.steps.append(other.rollback)
    try:
        assert _save(db, job_id, root).outcome == "saved"
    finally:
        other.close()
    assert waits.count == 1


def test_an_open_transaction_is_refused(base: Path, root: Path, db: sqlite3.Connection, waits: Waits) -> None:
    job_id = seed_job(base, stage="interview")
    db.execute("BEGIN")
    with pytest.raises(RuntimeError):
        _save(db, job_id, root)
    assert db.in_transaction  # the caller's own work is not ended
    db.rollback()


def test_only_the_allowed_columns_change(base: Path, root: Path, db: sqlite3.Connection, waits: Waits) -> None:
    def job(job_id: str) -> dict[str, object]:
        return dict(db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())

    cols = {"fit_score": 41.0, "probability_score": 42.0, "updated_at": "2026-12-02T09:00:00+00:00"}
    scored = seed_job(base, fingerprint="a", stage="interview", stage_updated="2026-12-02T09:00:00+00:00", **cols)
    unscored = seed_job(base, fingerprint="b", stage="interview", stage_updated="2026-12-02T09:00:00+00:00", **cols)
    before = {job_id: job(job_id) for job_id in (scored, unscored)}

    first = _save(db, scored, root, fit_score=71.0, probability_score=35.5)
    second = _save(db, unscored, root)
    assert first.folder and second.folder
    assert job(scored) == {
        **before[scored],
        "prep_folder_path": first.folder,
        "fit_score": 71.0,
        "probability_score": 35.5,
    }
    assert job(unscored) == {**before[unscored], "prep_folder_path": second.folder}

    audit = db.execute("SELECT job_id, field_changed, new_value, changed_by FROM audit_log ORDER BY id").fetchall()
    assert [tuple(row) for row in audit] == [
        (scored, "company_research", os.path.basename(first.folder), "user"),
        (unscored, "company_research", os.path.basename(second.folder), "user"),
    ]
    assert db.execute("SELECT COUNT(*) FROM feedback_log").fetchone()[0] == 0


def test_the_watchdog_and_quarantine_leave_the_folder(
    base: Path, root: Path, db: sqlite3.Connection, waits: Waits
) -> None:
    job_id = seed_job(base, stage="interview")
    folder = Path(_save(db, job_id, root).folder or "")
    os.utime(folder, (1_000_000, 1_000_000))
    # Also in the moment before the job points at it.
    db.execute("UPDATE jobs SET prep_folder_path=NULL WHERE id=?", (job_id,))
    db.commit()

    assert watchdog.sweep_orphan_folders(db) == 0
    assert quarantine_stale_prep_folders(db, str(root), PREFIX, "") == []
    assert (folder / _briefing(0)).is_file()


@pytest.mark.parametrize("gone", [False, True])
def test_undo_apply_keeps_a_folder_linked_while_it_runs(
    base: Path, root: Path, db: sqlite3.Connection, waits: Waits, monkeypatch: pytest.MonkeyPatch, gone: bool
) -> None:
    job_id = seed_job(base, stage="applied", prep_folder_path=str(root / "_applied" / OLD) if gone else None)
    job = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    saved: list[SavedBriefing] = []
    stage_before = actions._stage_before

    def save_first(*args: Any) -> str:  # called after the path is read and before it is written
        saved.append(_save(db, job_id, root))
        return stage_before(*args)

    monkeypatch.setattr(actions, "_stage_before", save_first)
    actions.un_apply_job(db, job)

    assert [s.outcome for s in saved] == ["saved"]
    (stored,) = db.execute("SELECT prep_folder_path FROM jobs WHERE id=?", (job_id,)).fetchone()
    assert stored == saved[0].folder
    assert research_state(stored, root) == "ready"


def test_undo_apply_and_pass_can_move_it(base: Path, root: Path, db: sqlite3.Connection, waits: Waits) -> None:
    def job() -> sqlite3.Row:
        return db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()

    job_id = seed_job(base, stage="applied")
    name = os.path.basename(_save(db, job_id, root).folder or "")

    actions.un_apply_job(db, job())
    assert job()["prep_folder_path"] == str(root / name)
    assert research_state(str(root / name), root) == "ready"

    actions.handle_rejection(db, job(), "Other")
    assert job()["prep_folder_path"] == str(root / "_rejected" / name)
    assert research_state(str(root / "_rejected" / name), root) == "ready"

    actions.un_reject_job(db, job(), {})
    assert job()["prep_folder_path"] == str(root / name)
    assert (root / name / _briefing(0)).read_text(encoding="utf-8") == TEXT
