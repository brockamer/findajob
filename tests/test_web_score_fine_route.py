"""POST /jobs/{fp}/score-fine through the job page (#1391 Task 6)."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import actions
from tests.job_page_seed import make_base, seed_job


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(actions, "BASE", str(tmp_path))
    return make_base(tmp_path, monkeypatch)


@pytest.fixture()
def client(base: Path) -> TestClient:
    from findajob.web.app import create_app

    app = create_app(companies_root=base / "companies", db_path=base / "pipeline.db", base_root=base)
    return TestClient(app, follow_redirects=False)


def test_fine_redirects_with_the_notice_and_the_page_shows_it(client: TestClient, base: Path) -> None:
    seed_job(base, scored_by="llm", relevance_score=6, llm_relevance_score=8)
    r = client.post("/jobs/fp/score-fine")
    assert r.status_code == 303
    assert "done=score_restored" in r.headers["location"]
    page = client.get(r.headers["location"])
    assert "Back to how findajob first ranked it." in page.text


def test_fine_on_a_job_not_at_scored_is_stale(client: TestClient, base: Path) -> None:
    seed_job(base, stage="rejected", scored_by="llm", relevance_score=6, llm_relevance_score=8)
    r = client.post("/jobs/fp/score-fine")
    assert (r.status_code, r.headers["location"]) == (303, "/jobs/fp/?action_error=stale#actions")


def test_fine_on_a_job_a_rule_hid_since_the_page_loaded_is_stale(client: TestClient, base: Path) -> None:
    seed_job(base, scored_by="prefilter_stage1", relevance_score=1, llm_relevance_score=8)
    r = client.post("/jobs/fp/score-fine")
    assert (r.status_code, r.headers["location"]) == (303, "/jobs/fp/?action_error=stale#actions")
    page = client.get(r.headers["location"])
    assert "This job changed since the page loaded." in page.text
    assert "Back to how findajob first ranked it." not in page.text


def test_fine_on_an_unknown_job_is_404(client: TestClient) -> None:
    assert client.post("/jobs/nope/score-fine").status_code == 404


def test_busy_gate_redirects_with_the_notice(client: TestClient, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_job(base, scored_by="llm", relevance_score=6, llm_relevance_score=8)
    monkeypatch.setattr(
        actions, "request_keep_learned_score", lambda db, fp: actions.ActionResult("busy", stage="scored")
    )
    r = client.post("/jobs/fp/score-fine")
    assert r.status_code == 303
    assert "action_error=save_busy" in r.headers["location"]
    assert "findajob is busy right now. Try again in a minute." in client.get(r.headers["location"]).text
