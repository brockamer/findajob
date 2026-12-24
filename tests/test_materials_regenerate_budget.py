"""The materials page's "Regenerate" refuses when the monthly budget is used up (#1401).

The route used to check free mode but not the spend ceiling. It now calls the same
gate function as the board (``actions.request_regenerate``), which does.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import actions, audit, spend_ceiling
from findajob.onboarding import mark_complete
from findajob.web.app import create_app
from tests.conftest import init_test_db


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
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, popen_calls) -> TestClient:
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    companies = tmp_path / "companies"
    folder = companies / "Acme_Eng_2026-05-13_120000"
    folder.mkdir(parents=True)
    (folder / "Tester Briefing - Acme - Sr Ops - 20260513-120000.md").write_text("# Briefing\n\nBody.")
    db_path = tmp_path / "pipeline.db"
    init_test_db(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, prep_folder_path, raw_jd_text) "
        "VALUES ('jid', 'fp', 'https://x.test', 'Sr Ops', 'Acme', 'test', 'materials_drafted', ?, ?)",
        (str(folder), "Coordinate weekly deliveries across two warehouses and lead the operations team."),
    )
    conn.commit()
    conn.close()
    mark_complete(tmp_path)
    return TestClient(create_app(companies_root=companies, db_path=db_path, base_root=tmp_path))


def _stage(tmp_path: Path) -> str:
    conn = sqlite3.connect(tmp_path / "pipeline.db")
    try:
        return conn.execute("SELECT stage FROM jobs WHERE fingerprint='fp'").fetchone()[0]
    finally:
        conn.close()


def _spent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        spend_ceiling,
        "check_launch_gate",
        lambda _db: spend_ceiling.LaunchGateRefusal(ceiling_usd=50.0, current_sum_usd=51.23),
    )


def test_budget_used_up_redirects_with_the_error_and_changes_nothing(client, tmp_path, popen_calls, monkeypatch):
    _spent(monkeypatch)
    resp = client.post("/materials/fp/regenerate", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/materials/?regen_error=spend_ceiling"
    assert _stage(tmp_path) == "materials_drafted"
    assert popen_calls == []
    assert (tmp_path / "companies" / "Acme_Eng_2026-05-13_120000").is_dir()  # the drafts are still there
    conn = sqlite3.connect(tmp_path / "pipeline.db")
    try:
        assert conn.execute("SELECT COUNT(*) FROM background_tasks").fetchone()[0] == 0  # nothing claimed
        assert conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0  # nothing written
    finally:
        conn.close()


@pytest.mark.classic_pages
def test_index_banner_says_the_budget_is_used_up(client):
    page = client.get("/materials/?regen_error=spend_ceiling")
    assert page.status_code == 200
    assert "Your monthly budget is used up." in page.text


@pytest.mark.classic_pages
def test_index_banner_says_the_budget_is_used_up_after_continue_prep_too(client):
    """The continue-prep refusal redirects with ``continue_prep_error=spend_ceiling``; the page shows the same line."""
    page = client.get("/materials/?continue_prep_error=spend_ceiling")
    assert page.status_code == 200
    assert page.text.count("Your monthly budget is used up.") == 1


@pytest.mark.classic_pages
def test_index_shows_no_budget_banner_for_another_continue_prep_error(client):
    page = client.get("/materials/?continue_prep_error=something_else")
    assert page.status_code == 200
    assert "Your monthly budget is used up." not in page.text


@pytest.mark.classic_pages
def test_index_banner_is_absent_without_the_error(client):
    assert "Your monthly budget is used up." not in client.get("/materials/").text


def test_unknown_fingerprint_is_still_404_while_the_budget_is_used_up(client, monkeypatch):
    _spent(monkeypatch)
    assert client.post("/materials/nope/regenerate", follow_redirects=False).status_code == 404


def test_regenerate_still_works_with_budget_left(client, tmp_path, popen_calls):
    resp = client.post("/materials/fp/regenerate", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/materials/"
    assert _stage(tmp_path) == "prep_in_progress"
    assert len(popen_calls) == 1
