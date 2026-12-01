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
