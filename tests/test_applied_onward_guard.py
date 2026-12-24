"""Research and Redo refuse a job at or after applied (#1401).

``_execute_regenerate`` deletes the prep folder, and after applying that folder holds
the materials actually sent. A prep claim would pull an applied job back into prep and
spend on a new run. A stale job page, or a stale board row, could do either, so
``request_prep`` and ``request_regenerate`` refuse every stage in
``actions.APPLIED_ONWARD_STAGES`` before any write. ``subprocess.Popen`` is faked.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import actions
from tests.job_page_seed import make_base, make_folder, seed_job
from tests.plain_copy import assert_plain

SENT = {"Resume.md": "# The resume that was sent\n", "Cover Letter.md": "The letter that was sent.\n"}

# The stage just before applying, where both actions still run, and every stage after it.
BEFORE = "materials_drafted"
AFTER = actions.APPLIED_ONWARD_STAGES


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    return make_base(tmp_path, monkeypatch)


@pytest.fixture()
def popen_calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    class _FakePopen:
        pid = 99999

        def __init__(self, args, **_kw):
            calls.append(args)

    monkeypatch.setattr(actions.subprocess, "Popen", _FakePopen)
    return calls


@pytest.fixture()
def client(base: Path, popen_calls: list[list[str]]) -> TestClient:
    from findajob.web.app import create_app

    app = create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)
    return TestClient(app, follow_redirects=False)


def _conn(base: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(base / "pipeline.db")
    conn.row_factory = sqlite3.Row
    return conn


def _row(base: Path) -> sqlite3.Row:
    conn = _conn(base)
    try:
        return conn.execute("SELECT stage, prep_folder_path, apply_flag FROM jobs WHERE fingerprint='fp'").fetchone()
    finally:
        conn.close()


def _count(base: Path, table: str) -> int:
    conn = _conn(base)
    try:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    finally:
        conn.close()


def _sent_job(base: Path, stage: str) -> Path:
    folder = make_folder(base, "_applied/Acme - Sr Ops", SENT)
    seed_job(base, stage=stage, prep_folder_path=str(folder))
    return folder


def test_the_set_covers_every_stage_from_applied_on() -> None:
    assert set(AFTER) == {
        "applied",
        "response_received",
        "interview",
        "offer",
        "not_selected",
        "withdrawn",
        "withdrawn_fallback",
    }
    assert BEFORE not in AFTER


# --- the gate functions, one test per side of the boundary ---------------------------


@pytest.mark.parametrize("stage", AFTER)
@pytest.mark.parametrize("call", ["regenerate", "prep"])
def test_refused_at_or_after_applied_before_any_write(
    base: Path, popen_calls: list[list[str]], stage: str, call: str
) -> None:
    folder = _sent_job(base, stage)
    before = _row(base)
    audit_before = _count(base, "audit_log")
    conn = _conn(base)
    try:
        fn = actions.request_regenerate if call == "regenerate" else actions.request_prep
        result = fn(conn, "fp")
    finally:
        conn.close()
    assert result.outcome == "wrong_stage"
    assert result.stage == stage
    assert tuple(_row(base)) == tuple(before)
    assert {p.name: p.read_text() for p in folder.iterdir()} == SENT
    assert popen_calls == []
    assert _count(base, "background_tasks") == 0
    assert _count(base, "audit_log") == audit_before


@pytest.mark.parametrize("call", ["regenerate", "prep"])
def test_still_runs_just_before_applied(base: Path, popen_calls: list[list[str]], call: str) -> None:
    seed_job(base, stage=BEFORE)
    conn = _conn(base)
    try:
        fn = actions.request_regenerate if call == "regenerate" else actions.request_prep
        result = fn(conn, "fp")
    finally:
        conn.close()
    # Redo runs from materials_drafted; Research reports it as already done there.
    expected = "done" if call == "regenerate" else "already"
    assert result.outcome == expected


# --- the stale click, through each route --------------------------------------------


def test_a_stale_redo_on_the_job_page_keeps_the_sent_materials(
    client: TestClient, base: Path, popen_calls: list[list[str]]
) -> None:
    """The page loaded at Drafts ready; the job was then marked applied elsewhere."""
    folder = _sent_job(base, "applied")
    r = client.post("/jobs/fp/redo-drafts")
    assert (r.status_code, r.headers["location"]) == (303, "/jobs/fp/?action_error=stale#actions")
    assert folder.is_dir()
    assert {p.name: p.read_text() for p in folder.iterdir()} == SENT
    assert _row(base)["stage"] == "applied"
    assert popen_calls == []


def test_a_stale_research_on_the_job_page_does_not_reopen_an_applied_job(
    client: TestClient, base: Path, popen_calls: list[list[str]]
) -> None:
    _sent_job(base, "interview")
    r = client.post("/jobs/fp/research")
    assert r.headers["location"] == "/jobs/fp/?action_error=stale#actions"
    assert _row(base)["stage"] == "interview"
    assert popen_calls == []


@pytest.mark.parametrize("route", ["regenerate", "prep"])
def test_the_board_answers_409_and_keeps_the_sent_materials(
    client: TestClient, base: Path, popen_calls: list[list[str]], route: str
) -> None:
    folder = _sent_job(base, "applied")
    r = client.post(f"/board/jobs/fp/{route}", headers={"HX-Request": "true"})
    assert r.status_code == 409
    # Approved copy: the board toast shows it only with this header (static/htmx_errors.js).
    assert r.headers.get("X-Findajob-Toast-Detail") == "1"
    # Approved copy (foreman, 2026-12-01): pinned word for word.
    assert r.json()["detail"] == "Not available after the job is marked applied"
    assert_plain(r.json()["detail"])
    assert {p.name: p.read_text() for p in folder.iterdir()} == SENT
    assert _row(base)["stage"] == "applied"
    assert popen_calls == []


def test_materials_redo_returns_to_the_job_and_keeps_the_sent_materials(
    client: TestClient, base: Path, popen_calls: list[list[str]]
) -> None:
    folder = _sent_job(base, "offer")
    r = client.post("/materials/fp/regenerate")
    assert (r.status_code, r.headers["location"]) == (303, "/materials/fp")
    assert {p.name: p.read_text() for p in folder.iterdir()} == SENT
    assert popen_calls == []


# --- the prep claim repeats the guard (the stage read can be stale) ------------------

CLAIM_SETS = {
    "regenerate": ("prep_in_progress", *actions.APPLIED_ONWARD_STAGES),
    "prep": ("prep_in_progress", "materials_drafted", *actions.APPLIED_ONWARD_STAGES),
}


@pytest.mark.parametrize("stage", AFTER)
@pytest.mark.parametrize("which", sorted(CLAIM_SETS))
def test_the_widened_claim_misses_every_applied_onward_job(base: Path, stage: str, which: str) -> None:
    _sent_job(base, stage)
    audit_before = _count(base, "audit_log")
    conn = _conn(base)
    try:
        claim = actions.claim_prep_slot(
            conn, "id-fp", from_stages=CLAIM_SETS[which], exclude=True, audit_old_value="materials_drafted"
        )
    finally:
        conn.close()
    assert claim == "invalid_stage"
    assert _row(base)["stage"] == stage
    assert _count(base, "audit_log") == audit_before


def _applied_job_with_snapshots(base: Path) -> tuple[Path, dict[str, bytes]]:
    folder = _sent_job(base, "applied")
    actions.snapshot_applied_md_files(folder, "2026-03-01")
    return folder, {p.name: p.read_bytes() for p in folder.iterdir()}


def _stale_row(conn: sqlite3.Connection, folder: Path) -> sqlite3.Row:
    """The row a handler read BEFORE a concurrent apply committed: the old stage and the old folder path."""
    row = conn.execute(
        "SELECT id, title, company, url, 'materials_drafted' AS stage, ? AS prep_folder_path FROM jobs "
        "WHERE fingerprint='fp'",
        (str(folder),),
    ).fetchone()
    assert row is not None
    return row


def test_execute_regenerate_with_a_stale_row_deletes_nothing_when_the_job_was_applied(
    base: Path, popen_calls: list[list[str]]
) -> None:
    """The row says materials_drafted; the database already says applied, with an _applied/ folder."""
    folder, files = _applied_job_with_snapshots(base)
    row_before, audit_before = tuple(_row(base)), _count(base, "audit_log")
    conn = _conn(base)
    try:
        claim = actions._execute_regenerate(conn, _stale_row(conn, folder), scope="all", source_event="test")
    finally:
        conn.close()
    assert claim == "invalid_stage"  # the claim missed; the caller maps it to wrong_stage
    assert {p.name: p.read_bytes() for p in folder.iterdir()} == files
    assert tuple(_row(base)) == row_before  # stage and prep_folder_path unchanged
    assert _count(base, "audit_log") == audit_before
    assert popen_calls == []
    assert _count(base, "background_tasks") == 0


def test_execute_regenerate_deletes_nothing_when_the_stage_is_not_ours_after_the_claim(
    base: Path, popen_calls: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A claim that reports success while the stored stage is applied: the re-read stops the rmtree."""
    folder, files = _applied_job_with_snapshots(base)
    monkeypatch.setattr(actions, "claim_prep_slot", lambda *_a, **_k: "claimed")
    row_before = tuple(_row(base))
    conn = _conn(base)
    try:
        claim = actions._execute_regenerate(conn, _stale_row(conn, folder), scope="all", source_event="test")
    finally:
        conn.close()
    assert claim == "invalid_stage"
    assert {p.name: p.read_bytes() for p in folder.iterdir()} == files
    assert tuple(_row(base)) == row_before
    assert popen_calls == []
    assert _count(base, "background_tasks") == 0


def _apply_between_the_read_and_the_claim(base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make a concurrent apply commit after the handler's stage read and before its claim.

    ``_spend_refusal`` runs between the two in both handlers, so the patched one applies the job
    through the real ``request_apply`` on a second connection and then reports no refusal.
    """

    def _apply(_db: sqlite3.Connection) -> None:
        other = _conn(base)
        try:
            assert actions.request_apply(other, "fp").outcome == "done"
        finally:
            other.close()

    monkeypatch.setattr(actions, "_spend_refusal", _apply)


def test_a_redo_whose_job_is_applied_after_the_read_is_wrong_stage_and_keeps_the_folder(
    base: Path, popen_calls: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    # A claim that misses because the job is applied maps to wrong_stage (the stale line on the
    # page, the 409 on the board), not lost_race, which both routes answer as if nothing was wrong.
    folder = make_folder(base, "Acme - Sr Ops", SENT)
    seed_job(base, stage="materials_drafted", prep_folder_path=str(folder))
    _apply_between_the_read_and_the_claim(base, monkeypatch)
    conn = _conn(base)
    try:
        result = actions.request_regenerate(conn, "fp")
    finally:
        conn.close()
    assert (result.outcome, result.stage) == ("wrong_stage", "applied")
    applied = base / "companies" / "_applied" / "Acme - Sr Ops"
    assert {p.name: p.read_text() for p in applied.iterdir() if ".applied-" not in p.name} == SENT
    assert any(".applied-" in p.name for p in applied.iterdir())
    assert _row(base)["stage"] == "applied"
    assert _row(base)["prep_folder_path"] == str(applied)
    assert popen_calls == []
    assert _count(base, "background_tasks") == 0


def test_a_research_whose_job_is_applied_after_the_read_is_wrong_stage_and_not_reopened(
    base: Path, popen_calls: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_job(base, stage="scored")
    _apply_between_the_read_and_the_claim(base, monkeypatch)
    conn = _conn(base)
    try:
        result = actions.request_prep(conn, "fp")
    finally:
        conn.close()
    assert (result.outcome, result.stage) == ("wrong_stage", "applied")
    assert _row(base)["stage"] == "applied"
    assert popen_calls == []
    assert _count(base, "background_tasks") == 0
    conn = _conn(base)
    try:
        assert conn.execute("SELECT COUNT(*) FROM audit_log WHERE new_value='prep_in_progress'").fetchone()[0] == 0
    finally:
        conn.close()


# --- a job that left the applied stages still holds the drafts it sent (I-3) ---------

SENT_KEPT = "You already sent these drafts, so findajob kept them."


def _snapshots(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir() if ".applied-" in p.name)


def _kept_job(base: Path) -> Path:
    """Apply, withdraw as a backup, pass, undo the pass, then draft again: a job at materials_drafted
    whose folder still holds the sent drafts' snapshots. Real action functions, so the folder moves
    (companies -> _applied -> _rejected -> companies) and the snapshots are the real ones.
    """
    folder = make_folder(base, "Acme - Sr Ops", SENT)
    seed_job(base, stage="materials_drafted", prep_folder_path=str(folder))
    conn = _conn(base)
    try:
        assert actions.request_apply(conn, "fp").outcome == "done"
        assert actions.request_withdraw_as_fallback(conn, "fp").outcome == "done"
        assert actions.request_reject(conn, "fp", "Other").outcome == "done"
        assert actions.request_un_reject(conn, "fp").outcome == "done"
        # Phase B (Write my application) runs in a subprocess, and Popen is faked here, so its
        # completion is simulated: the job is set to materials_drafted directly.
        conn.execute("UPDATE jobs SET stage='materials_drafted' WHERE fingerprint='fp'")
        conn.commit()
    finally:
        conn.close()
    kept = Path(_row(base)["prep_folder_path"])
    assert kept == base / "companies" / "Acme - Sr Ops"  # back in companies/, not in _applied/
    # One snapshot per sent .md file.
    assert [name.split(".applied-")[0] for name in _snapshots(kept)] == ["Cover Letter", "Resume"]
    return kept


def _state(base: Path, folder: Path) -> tuple[object, ...]:
    row = _row(base)
    files = {p.name: p.read_bytes() for p in folder.iterdir()}
    return (tuple(row), files, _count(base, "audit_log"), _count(base, "background_tasks"))


@pytest.mark.parametrize("refusals_first", [False, True])
def test_redo_keeps_drafts_that_were_sent_even_though_the_job_left_the_applied_stages(
    base: Path, popen_calls: list[list[str]], refusals_first: bool
) -> None:
    folder = _kept_job(base)
    assert _row(base)["stage"] == "materials_drafted"
    before, popen_before = _state(base, folder), len(popen_calls)
    conn = _conn(base)
    try:
        result = actions.request_regenerate(conn, "fp", refusals_first=refusals_first)
    finally:
        conn.close()
    assert result.outcome == "sent_kept"
    assert _state(base, folder) == before  # folder, snapshots (byte for byte), stage, audit, tasks
    assert len(popen_calls) == popen_before


def test_the_job_page_redo_keeps_sent_drafts_and_says_so(
    client: TestClient, base: Path, popen_calls: list[list[str]]
) -> None:
    folder = _kept_job(base)
    before, popen_before = _state(base, folder), len(popen_calls)
    r = client.post("/jobs/fp/redo-drafts")
    assert (r.status_code, r.headers["location"]) == (303, "/jobs/fp/?action_error=sent_kept#actions")
    assert _state(base, folder) == before
    assert len(popen_calls) == popen_before
    page = client.get("/jobs/fp/?action_error=sent_kept")
    assert SENT_KEPT in page.text


def test_the_materials_redo_keeps_sent_drafts_and_returns_to_the_job(
    client: TestClient, base: Path, popen_calls: list[list[str]]
) -> None:
    folder = _kept_job(base)
    before, popen_before = _state(base, folder), len(popen_calls)
    r = client.post("/materials/fp/regenerate")
    assert (r.status_code, r.headers["location"]) == (303, "/materials/fp")
    assert _state(base, folder) == before
    assert len(popen_calls) == popen_before


def test_the_board_redo_answers_409_with_the_approved_sentence(
    client: TestClient, base: Path, popen_calls: list[list[str]]
) -> None:
    folder = _kept_job(base)
    before, popen_before = _state(base, folder), len(popen_calls)
    r = client.post("/board/jobs/fp/regenerate", headers={"HX-Request": "true"})
    assert r.status_code == 409
    # Approved copy: the board toast shows it only with this header (static/htmx_errors.js).
    assert r.headers.get("X-Findajob-Toast-Detail") == "1"
    # Approved copy (foreman, 2026-12-01): pinned word for word.
    assert r.json()["detail"] == SENT_KEPT
    assert_plain(r.json()["detail"])
    assert _state(base, folder) == before
    assert len(popen_calls) == popen_before


def test_a_snapshot_that_appears_after_the_first_check_is_caught_after_the_claim(
    base: Path, popen_calls: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first check sees a plain folder; a snapshot lands before the claim; the claim is handed back."""
    folder = make_folder(base, "Acme - Sr Ops", SENT)
    seed_job(base, stage="materials_drafted", prep_folder_path=str(folder))
    real_claim = actions.claim_prep_slot

    def _snapshot_then_claim(*args: object, **kwargs: object) -> str:
        (folder / "Resume.applied-2026-03-01.md").write_text("sent after the first check\n")
        return real_claim(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(actions, "claim_prep_slot", _snapshot_then_claim)
    row_before = tuple(_row(base))
    audit_before = _count(base, "audit_log")
    conn = _conn(base)
    try:
        result = actions.request_regenerate(conn, "fp")
        audit = conn.execute(
            "SELECT old_value, new_value FROM audit_log WHERE field_changed='stage' ORDER BY id DESC LIMIT 2"
        ).fetchall()
    finally:
        conn.close()
    assert result.outcome == "sent_kept"
    assert sorted(p.name for p in folder.iterdir()) == sorted([*SENT, "Resume.applied-2026-03-01.md"])
    assert {p.name: p.read_text() for p in folder.iterdir() if ".applied-" not in p.name} == SENT
    assert tuple(_row(base)) == row_before  # the claim was undone: stage, path and flag as they were
    assert [tuple(a) for a in reversed(audit)] == [
        ("materials_drafted", "prep_in_progress"),
        ("prep_in_progress", "materials_drafted"),
    ]
    assert _count(base, "audit_log") == audit_before + 2
    assert popen_calls == []
    assert _count(base, "background_tasks") == 0


def test_a_job_with_no_snapshots_still_regenerates(base: Path, popen_calls: list[list[str]]) -> None:
    """The boundary: drafts that were never sent are still Redo's to delete."""
    draft = {"Tester Resume - Acme - Sr Ops - 1.md": "a draft\n"}
    folder = make_folder(base, "Acme - Sr Ops", {**draft, "Resume.applied-notes.md": "not a snapshot name\n"})
    seed_job(base, stage="materials_drafted", prep_folder_path=str(folder))
    conn = _conn(base)
    try:
        result = actions.request_regenerate(conn, "fp")
    finally:
        conn.close()
    assert result.outcome == "done"
    assert not folder.exists()
    assert _row(base)["stage"] == "prep_in_progress"
    assert _row(base)["prep_folder_path"] is None
    assert len(popen_calls) == 1
    assert _count(base, "background_tasks") == 1


def test_undo_prep_claim_leaves_a_job_that_is_no_longer_in_prep(base: Path) -> None:
    """The hand-back is guarded: it only restores a job still at prep_in_progress."""
    seed_job(base, stage="interview")
    conn = _conn(base)
    try:
        job = conn.execute("SELECT * FROM jobs WHERE fingerprint='fp'").fetchone()
        audit_before = _count(base, "audit_log")
        actions._undo_prep_claim(conn, job, "materials_drafted", "sent_materials_kept")
    finally:
        conn.close()
    assert _row(base)["stage"] == "interview"
    assert _count(base, "audit_log") == audit_before
