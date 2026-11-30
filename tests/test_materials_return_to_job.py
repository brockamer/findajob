"""The three materials generate routes can send the operator back to the job page (#1400).

``next`` is a NAME, never a URL: only the exact value ``job`` changes the
redirect; every other value gives today's redirect byte for byte.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from findajob import audit
from findajob.onboarding import mark_complete
from findajob.web.app import create_app
from findajob.web.return_to import JOB_PAGE, job_page_url, wants_job_page
from tests.conftest import init_test_db

# route, generator patched, today's success redirect, job-page success redirect
CASES = [
    (
        "/materials/fp/podcast/brief",
        "findajob.interview.orchestrator.generate_podcast_for_job",
        "/materials/fp#podcasts",
        "/jobs/fp/#listen",
    ),
    (
        "/materials/fp/study-guide",
        "findajob.interview.orchestrator.generate_study_guide_for_job",
        "/materials/fp#study-materials",
        "/jobs/fp/#interview",
    ),
    (
        "/materials/fp/flashcards",
        "findajob.interview.orchestrator.generate_flashcards_for_job",
        "/materials/fp#study-materials",
        "/jobs/fp/#interview",
    ),
]
IDS = ["podcast", "study-guide", "flashcards"]


@pytest.fixture()
def folder_client(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))

    def _make(*, with_briefing: bool = True) -> TestClient:
        companies = tmp_path / "companies"
        companies.mkdir(exist_ok=True)
        folder = companies / "Lakeside_Ops_2026-05-20_120000"
        folder.mkdir(exist_ok=True)
        (folder / "Tester Interview Prep - Lakeside Supply - Ops Coordinator - 20260520-120000.md").write_text("# N")
        (folder / "JD - Lakeside Supply - Ops Coordinator.txt").write_text("JD body.")
        if with_briefing:
            (folder / "Tester Briefing - Lakeside Supply - Ops Coordinator - 20260520-120000.md").write_text("# B")

        db_path = tmp_path / "pipeline.db"
        if not db_path.exists():
            init_test_db(db_path)
        conn = sqlite3.connect(db_path)
        conn.execute(
            "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, prep_folder_path, raw_jd_text) "
            "VALUES ('jid', 'fp', 'https://x.test', 'Ops Coordinator', 'Lakeside Supply', 'test', 'interview', ?, "
            "'JD body.')",
            (str(folder),),
        )
        conn.commit()
        conn.close()

        mark_complete(tmp_path)
        return TestClient(create_app(companies_root=companies, db_path=db_path, base_root=tmp_path))

    return _make


# ── the helper ───────────────────────────────────────────────────────────


def test_wants_job_page_only_for_the_exact_name():
    assert JOB_PAGE == "job"
    assert wants_job_page("job") is True
    for other in (None, "", "Job", " job", "job ", "https://elsewhere.test/", "/jobs/x/", "models"):
        assert wants_job_page(other) is False


def test_job_page_url_quotes_the_fingerprint():
    assert job_page_url("fp") == "/jobs/fp/"
    assert job_page_url("a/b?c#d") == "/jobs/a%2Fb%3Fc%23d/"


# ── success redirects ────────────────────────────────────────────────────


@pytest.mark.parametrize(("route", "gen", "old", "new"), CASES, ids=IDS)
def test_absent_next_is_todays_redirect(route, gen, old, new, folder_client):
    with patch(gen):
        resp = folder_client().post(route, follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == old


@pytest.mark.parametrize(("route", "gen", "old", "new"), CASES, ids=IDS)
def test_next_job_returns_to_the_job_page(route, gen, old, new, folder_client):
    with patch(gen):
        resp = folder_client().post(route, data={"next": "job"}, follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == new


@pytest.mark.parametrize("bad_next", ["https://elsewhere.test/", "/jobs/x/"])
@pytest.mark.parametrize(("route", "gen", "old", "new"), CASES, ids=IDS)
def test_any_other_next_is_todays_redirect(route, gen, old, new, bad_next, folder_client):
    with patch(gen):
        resp = folder_client().post(route, data={"next": bad_next}, follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == old
    assert "elsewhere" not in resp.headers["location"]


# ── error redirects ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("route", "param", "anchor"),
    [
        ("/materials/fp/study-guide", "study_materials_error", "#interview"),
        ("/materials/fp/flashcards", "study_materials_error", "#interview"),
        ("/materials/fp/podcast/brief", "podcast_error", "#listen"),
    ],
    ids=IDS,
)
@patch("findajob.spend_ceiling.check_launch_gate")
def test_spend_ceiling_with_next_job(mock_gate, route, param, anchor, folder_client):
    from findajob.spend_ceiling import LaunchGateRefusal

    mock_gate.return_value = LaunchGateRefusal(current_sum_usd=50.0, ceiling_usd=50.0)
    client = folder_client()
    resp = client.post(route, data={"next": "job"}, follow_redirects=False)
    assert resp.headers["location"] == f"/jobs/fp/?{param}=spend_ceiling{anchor}"
    resp = client.post(route, follow_redirects=False)
    assert resp.headers["location"] == f"/materials/fp?{param}=spend_ceiling"


@pytest.mark.parametrize(
    ("route", "param", "anchor"),
    [
        ("/materials/fp/study-guide", "study_materials_error", "#interview"),
        ("/materials/fp/podcast/brief", "podcast_error", "#listen"),
    ],
    ids=["study-guide", "podcast"],
)
def test_missing_artifacts_with_next_job(route, param, anchor, folder_client):
    client = folder_client(with_briefing=False)
    resp = client.post(route, data={"next": "job"}, follow_redirects=False)
    assert resp.headers["location"] == f"/jobs/fp/?{param}=missing_artifacts{anchor}"
    resp = client.post(route, follow_redirects=False)
    assert resp.headers["location"] == f"/materials/fp?{param}=missing_artifacts"
