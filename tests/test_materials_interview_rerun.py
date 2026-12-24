"""Tests for re-run interview prep button on the materials page (#875).

Coverage:

1. Button renders at stage='interview', not at other stages.
2. POST route triggers subprocess and redirects back.
3. POST route rejects non-interview stages with 409.
4. POST route respects per-job concurrency guard.
5. POST route respects spend-ceiling gate.
6. Without the company research nothing is launched and the button is replaced (#1585).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from findajob import actions, audit
from findajob.onboarding import mark_complete
from findajob.web.app import create_app
from tests.conftest import init_test_db
from tests.fetch_stand_ins import FETCH_STAND_INS

GOOD_JD = "Run the operations floor and own the plan for the site. " * 3


@pytest.fixture()
def folder_client(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setattr(actions, "BASE", str(tmp_path))

    def _make(
        *, stage: str = "interview", jd: str | None = GOOD_JD, synthetic: int = 0, briefing: bytes | None = b"Notes."
    ) -> TestClient:
        companies = tmp_path / "companies"
        companies.mkdir(exist_ok=True)
        folder = companies / "Acme_Eng_2026-05-20_120000"
        folder.mkdir(exist_ok=True)
        (folder / "Tester Interview Prep - Acme - Sr Ops - 20260520-120000.md").write_text("# Notes")
        (folder / "JD - Acme - Sr Ops.txt").write_text("JD body.")
        if briefing is not None:
            (folder / "briefing.md").write_bytes(briefing)

        db_path = tmp_path / "pipeline.db"
        if not db_path.exists():
            init_test_db(db_path)
        conn = sqlite3.connect(db_path)
        conn.execute(
            "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, prep_folder_path, "
            "raw_jd_text, synthetic) "
            "VALUES ('jid', 'fp', 'https://x.test', 'Sr Ops', 'Acme', 'test', ?, ?, ?, ?)",
            (stage, str(folder), jd, synthetic),
        )
        conn.commit()
        conn.close()

        mark_complete(tmp_path)
        app = create_app(companies_root=companies, db_path=db_path, base_root=tmp_path)
        return TestClient(app)

    return _make


@pytest.mark.classic_pages
def test_button_renders_at_interview_stage(folder_client):
    client = folder_client(stage="interview")
    resp = client.get("/materials/fp")
    assert resp.status_code == 200
    assert "rerun-interview-prep" in resp.text
    assert "Re-run interview prep" in resp.text


@pytest.mark.classic_pages
@pytest.mark.parametrize("stage", ["applied", "materials_drafted", "scored", "offer"])
def test_button_absent_at_non_interview_stages(stage, tmp_path, monkeypatch):
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    companies = tmp_path / "companies"
    companies.mkdir(exist_ok=True)
    folder = companies / "Acme_Eng_2026-05-20_120000"
    folder.mkdir(exist_ok=True)
    (folder / "Tester Interview Prep - Acme - Sr Ops - 20260520-120000.md").write_text("# Notes")
    (folder / "JD - Acme - Sr Ops.txt").write_text("JD body.")

    db_path = tmp_path / "pipeline.db"
    init_test_db(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, prep_folder_path) "
        "VALUES ('jid', 'fp', 'https://x.test', 'Sr Ops', 'Acme', 'test', ?, ?)",
        (stage, str(folder)),
    )
    conn.commit()
    conn.close()

    mark_complete(tmp_path)
    app = create_app(companies_root=companies, db_path=db_path, base_root=tmp_path)
    client = TestClient(app)
    resp = client.get("/materials/fp")
    assert resp.status_code == 200
    assert "rerun-interview-prep" not in resp.text


@patch("findajob.web.routes.board_actions._launch_interview_prep_subprocess")
def test_post_triggers_subprocess_and_redirects(mock_launch, folder_client):
    mock_launch.return_value = 42
    client = folder_client(stage="interview")
    resp = client.post("/materials/fp/rerun-interview-prep", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/materials/fp"
    mock_launch.assert_called_once()


def test_post_rejects_non_interview_stage(folder_client):
    client = folder_client(stage="applied")
    resp = client.post("/materials/fp/rerun-interview-prep")
    assert resp.status_code == 409


@patch("findajob.background_tasks.find_active_for_subject")
def test_post_concurrency_guard(mock_find_active, folder_client):
    mock_find_active.return_value = {"id": 1}
    client = folder_client(stage="interview")
    resp = client.post("/materials/fp/rerun-interview-prep", follow_redirects=False)
    assert resp.status_code == 303
    assert "interview_rerun_error=already_running" in resp.headers["location"]


@patch("findajob.spend_ceiling.check_launch_gate")
def test_post_spend_ceiling_gate(mock_gate, folder_client):
    from findajob.spend_ceiling import LaunchGateRefusal

    mock_gate.return_value = LaunchGateRefusal(current_sum_usd=50.0, ceiling_usd=50.0)
    client = folder_client(stage="interview")
    resp = client.post("/materials/fp/rerun-interview-prep", follow_redirects=False)
    assert resp.status_code == 303
    assert "interview_rerun_error=spend_ceiling" in resp.headers["location"]


def test_rerun_redirects_already_running_when_launcher_gate_refuses(folder_client):
    """A click that passes the pre-check but loses the launcher's atomic gate
    (a double click race, #1171) redirects with already_running and spawns nothing."""
    client = folder_client(stage="interview")
    with patch("findajob.web.routes.board_actions._launch_interview_prep_subprocess", return_value=None) as launch:
        resp = client.post("/materials/fp/rerun-interview-prep", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"].endswith("interview_rerun_error=already_running")
    assert launch.call_count == 1


_LAUNCH = "findajob.web.routes.board_actions._launch_interview_prep_subprocess"


@pytest.mark.classic_pages
@pytest.mark.parametrize("jd", [*FETCH_STAND_INS, "too short", None])
def test_rerun_with_a_missing_posting_launches_nothing_and_shows_the_sentence(folder_client, jd):
    from findajob.actions import INTERVIEW_POSTING_MISSING

    client = folder_client(jd=jd)
    with patch(_LAUNCH) as launch:
        resp = client.post("/materials/fp/rerun-interview-prep", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/materials/fp?interview_rerun_error=posting_missing"
    launch.assert_not_called()
    page = client.get(resp.headers["location"])
    assert INTERVIEW_POSTING_MISSING.replace("'", "&#39;") in page.text
    assert "Marked as interviewing" not in page.text


@pytest.mark.classic_pages
def test_rerun_page_shows_nothing_for_an_unknown_code(folder_client):
    from findajob.actions import INTERVIEW_POSTING_MISSING

    client = folder_client()
    page = client.get("/materials/fp?interview_rerun_error=posting_missing_x")
    assert INTERVIEW_POSTING_MISSING.replace("'", "&#39;") not in page.text


def test_rerun_with_a_real_posting_still_launches(folder_client):
    client = folder_client()
    with patch(_LAUNCH, return_value=7) as launch:
        resp = client.post("/materials/fp/rerun-interview-prep", follow_redirects=False)
    assert resp.headers["location"] == "/materials/fp"
    launch.assert_called_once()


def test_rerun_of_a_synthetic_job_with_a_short_posting_still_launches(folder_client):
    client = folder_client(jd="short", synthetic=1)
    with patch(_LAUNCH, return_value=7) as launch:
        resp = client.post("/materials/fp/rerun-interview-prep", follow_redirects=False)
    assert resp.headers["location"] == "/materials/fp"
    launch.assert_called_once()


def _refusing_gate():
    from findajob.spend_ceiling import LaunchGateRefusal

    return LaunchGateRefusal(current_sum_usd=50.0, ceiling_usd=50.0)


def test_rerun_with_a_missing_posting_off_stage_keeps_its_409(folder_client):
    client = folder_client(stage="applied", jd="short")
    with patch(_LAUNCH) as launch:
        resp = client.post("/materials/fp/rerun-interview-prep", follow_redirects=False)
    assert resp.status_code == 409
    launch.assert_not_called()


def test_rerun_missing_posting_is_named_before_the_spend_ceiling(folder_client):
    client = folder_client(jd="short")
    with patch("findajob.spend_ceiling.check_launch_gate", return_value=_refusing_gate()), patch(_LAUNCH) as launch:
        resp = client.post("/materials/fp/rerun-interview-prep", follow_redirects=False)
    assert resp.headers["location"] == "/materials/fp?interview_rerun_error=posting_missing"
    launch.assert_not_called()


# Research that is not there, and research that cannot be read (not UTF-8 text).
_NO_RESEARCH = [(None, "no_research"), (b"\xff\xfe", "folder_unreadable")]


@pytest.mark.parametrize(("briefing", "code"), _NO_RESEARCH)
def test_rerun_without_research_launches_nothing(folder_client, briefing, code):
    client = folder_client(briefing=briefing)
    with patch(_LAUNCH) as launch:
        resp = client.post("/materials/fp/rerun-interview-prep", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/materials/fp?interview_rerun_error={code}"
    launch.assert_not_called()


@pytest.mark.parametrize(("briefing", "code"), _NO_RESEARCH)
def test_rerun_with_a_run_going_says_so_before_the_research(folder_client, briefing, code):
    client = folder_client(briefing=briefing)
    with patch("findajob.background_tasks.find_active_for_subject", return_value={"id": 1}), patch(_LAUNCH) as launch:
        resp = client.post("/materials/fp/rerun-interview-prep", follow_redirects=False)
    assert resp.headers["location"] == "/materials/fp?interview_rerun_error=already_running"
    launch.assert_not_called()


@pytest.mark.classic_pages
def test_the_button_is_replaced_without_research(folder_client):
    page = folder_client(briefing=None).get("/materials/fp").text.replace("&#39;", "'")
    assert "rerun-interview-prep" not in page
    assert "href=\"/jobs/fp/\">findajob hasn't researched this company yet. Open the job's page to go on.</a>" in page


@pytest.mark.classic_pages
@pytest.mark.parametrize(("briefing", "offered"), [(b"Notes.", True), (None, False), (b"\xff\xfe", False)])
def test_nothing_that_needs_the_research_is_offered_without_it(folder_client, monkeypatch, briefing, offered):
    monkeypatch.setenv("GEMINI_API_KEY", "AIza" + "x" * 35)
    monkeypatch.setattr("findajob.web.routes.materials.gemini_key_usable", lambda: True)
    page = folder_client(briefing=briefing).get("/materials/fp").text
    for path in ("study-guide", "flashcards", "podcast/deep_dive"):
        assert (f'action="/materials/fp/{path}"' in page) is offered


@pytest.mark.classic_pages
def test_the_button_is_replaced_when_the_research_cannot_be_read(folder_client):
    page = folder_client(briefing=b"\xff\xfe").get("/materials/fp").text.replace("&#39;", "'")
    assert "rerun-interview-prep" not in page
    assert actions.INTERVIEW_FOLDER_UNREADABLE in page
