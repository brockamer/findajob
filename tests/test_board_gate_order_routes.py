"""The board's refusal order, pinned at the route (#1401).

The shared gate functions in ``findajob.actions`` take ``refusals_first``. The
board routes for ``/regenerate`` and ``/continue-prep`` pass ``True``, so they keep
the order they always had: spend ceiling (402) -> free mode (409) -> unknown
fingerprint (404) -> already -> stage. ``/interview`` looks the job up first,
because it records the stage whatever the budget says (#1612).

The gate-function tests run both orders directly. Nothing else would notice a
route that dropped ``refusals_first=True``, so each case here is one where the
default order answers differently (404, a quiet "already", or the stage detail).
Every refusal must also leave the row, the task table, the audit log and the
process table untouched.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from findajob import actions, audit
from findajob.onboarding import mark_complete
from findajob.spend_ceiling import LaunchGateRefusal
from findajob.web.app import create_app
from tests.conftest import init_test_db

SPEND = LaunchGateRefusal(ceiling_usd=50.0, current_sum_usd=51.23)
FREE_SENTENCE = "The free limit is used up for today."


@pytest.fixture()
def popen_calls(monkeypatch: pytest.MonkeyPatch) -> list:
    """Every ``subprocess.Popen`` the gate functions or the routes would make."""
    from findajob.web.routes import board_actions

    calls: list = []

    class _FakePopen:
        pid = 99999

        def __init__(self, *a, **_kw):
            calls.append(a)

    monkeypatch.setattr(actions.subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(board_actions.subprocess, "Popen", _FakePopen)
    return calls


@pytest.fixture()
def db_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, popen_calls) -> Path:
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "events.jsonl"))
    monkeypatch.setattr("findajob.actions.BASE", str(tmp_path))  # the prep code reads actions.BASE (#1401)
    (tmp_path / "companies").mkdir()
    path = tmp_path / "pipeline.db"
    init_test_db(path)
    conn = sqlite3.connect(path)
    for fp, stage in (
        ("fp_scored", "scored"),
        ("fp_running", "prep_in_progress"),
        ("fp_drafted", "materials_drafted"),
        ("fp_applied", "applied"),
    ):
        conn.execute(
            "INSERT INTO jobs (id, fingerprint, url, title, company, source, stage, relevance_score) "
            "VALUES (?, ?, 'https://x.test', 'Sr Ops', 'Acme', 'test', ?, 8)",
            (fp.replace("fp_", "id_"), fp, stage),
        )
    conn.commit()
    conn.close()
    return path


@pytest.fixture()
def client(tmp_path: Path, db_path: Path) -> TestClient:
    mark_complete(tmp_path)
    app = create_app(companies_root=tmp_path / "companies", db_path=db_path, base_root=tmp_path)
    return TestClient(app, headers={"HX-Request": "true"}, follow_redirects=False)


@pytest.fixture()
def spend_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("findajob.spend_ceiling.check_launch_gate", lambda _db: SPEND)


@pytest.fixture()
def free_refuses(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Spend allows; the free gate refuses every kind. Returns the kinds it was asked about."""
    asked: list[str] = []

    def _refusal(kind: str, **_kw: object) -> str:
        asked.append(kind)
        return FREE_SENTENCE

    monkeypatch.setattr("findajob.spend_ceiling.check_launch_gate", lambda _db: None)
    monkeypatch.setattr("findajob.llm.free_mode.launch_refusal", _refusal)
    return asked


def _snapshot(db_path: Path) -> dict:
    conn = sqlite3.connect(db_path)
    try:
        return {
            "jobs": conn.execute(
                "SELECT fingerprint, stage, apply_flag, prep_folder_path FROM jobs ORDER BY fingerprint"
            ).fetchall(),
            "tasks": conn.execute("SELECT COUNT(*) FROM background_tasks").fetchone()[0],
            "audit": conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0],
        }
    finally:
        conn.close()


def _assert_refused_and_untouched(resp, db_path: Path, popen_calls: list, before: dict, *, status: int) -> None:
    assert resp.status_code == status, resp.text
    assert popen_calls == []  # nothing launched
    assert _snapshot(db_path) == before  # same stages, no task row, no audit row


# ── the spend ceiling answers first (402) ─────────────────────────────────────


@pytest.mark.parametrize("action", ["regenerate", "continue-prep"])
def test_spend_refusal_beats_the_404_for_an_unknown_fingerprint(client, db_path, popen_calls, spend_refuses, action):
    before = _snapshot(db_path)
    resp = client.post(f"/board/jobs/fp_unknown/{action}")
    _assert_refused_and_untouched(resp, db_path, popen_calls, before, status=402)
    assert "ceiling" in resp.json()["detail"].lower()
    assert "50.00" in resp.json()["detail"]


def test_interview_on_an_unknown_job_is_a_404_whatever_the_budget_says(client, db_path, popen_calls, spend_refuses):
    before = _snapshot(db_path)
    resp = client.post("/board/jobs/fp_unknown/interview")
    _assert_refused_and_untouched(resp, db_path, popen_calls, before, status=404)


def test_regenerate_spend_refusal_beats_already_for_a_running_prep(client, db_path, popen_calls, spend_refuses):
    before = _snapshot(db_path)
    resp = client.post("/board/jobs/fp_running/regenerate")
    _assert_refused_and_untouched(resp, db_path, popen_calls, before, status=402)


def test_continue_prep_spend_refusal_beats_already_for_drafted_materials(client, db_path, popen_calls, spend_refuses):
    before = _snapshot(db_path)
    resp = client.post("/board/jobs/fp_drafted/continue-prep")
    _assert_refused_and_untouched(resp, db_path, popen_calls, before, status=402)


# ── the free gate answers next (409 with the free-mode sentence) ──────────────


def test_continue_prep_free_refusal_beats_the_stage_mismatch(client, db_path, popen_calls, free_refuses):
    before = _snapshot(db_path)
    resp = client.post("/board/jobs/fp_scored/continue-prep")  # scored, not briefing_ready
    _assert_refused_and_untouched(resp, db_path, popen_calls, before, status=409)
    assert resp.json()["detail"] == FREE_SENTENCE
    assert "briefing_ready" not in resp.json()["detail"]
    assert free_refuses == ["prep_phase_b"]


def test_continue_prep_free_refusal_beats_the_404(client, db_path, popen_calls, free_refuses):
    before = _snapshot(db_path)
    resp = client.post("/board/jobs/fp_unknown/continue-prep")
    _assert_refused_and_untouched(resp, db_path, popen_calls, before, status=409)
    assert resp.json()["detail"] == FREE_SENTENCE


def test_continue_prep_free_refusal_beats_already_for_drafted_materials(client, db_path, popen_calls, free_refuses):
    before = _snapshot(db_path)
    resp = client.post("/board/jobs/fp_drafted/continue-prep")
    _assert_refused_and_untouched(resp, db_path, popen_calls, before, status=409)
    assert resp.json()["detail"] == FREE_SENTENCE


def test_regenerate_free_refusal_beats_the_404(client, db_path, popen_calls, free_refuses):
    before = _snapshot(db_path)
    resp = client.post("/board/jobs/fp_unknown/regenerate")
    _assert_refused_and_untouched(resp, db_path, popen_calls, before, status=409)
    assert resp.json()["detail"] == FREE_SENTENCE
    assert free_refuses == ["prep"]


def test_regenerate_free_refusal_beats_already_for_a_running_prep(client, db_path, popen_calls, free_refuses):
    before = _snapshot(db_path)
    resp = client.post("/board/jobs/fp_running/regenerate")
    _assert_refused_and_untouched(resp, db_path, popen_calls, before, status=409)
    assert resp.json()["detail"] == FREE_SENTENCE
