"""Regression test for /board/trigger-triage after #650 refactor.

The route now delegates to dispatch_cron but must preserve the
banner's redirect destination (#752 contract).
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from findajob.onboarding import mark_complete
from findajob.web.app import create_app
from tests.conftest import init_test_db


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from findajob import audit

    db_path = tmp_path / "pipeline.db"
    init_test_db(db_path)
    (tmp_path / "companies").mkdir()
    (tmp_path / "logs").mkdir()
    monkeypatch.setattr(audit, "LOG_PATH", str(tmp_path / "logs" / "pipeline.jsonl"))
    mark_complete(tmp_path)
    app = create_app(
        companies_root=tmp_path / "companies",
        db_path=db_path,
        base_root=tmp_path,
    )
    return TestClient(app, follow_redirects=False)


def test_banner_route_still_redirects_to_dashboard(client: TestClient) -> None:
    """#752 contract preserved: /board/trigger-triage 303s to /board/dashboard?triage_launched=1."""
    with patch("subprocess.Popen") as popen:
        resp = client.post("/board/trigger-triage")
    popen.assert_called_once()
    assert resp.status_code == 303
    assert resp.headers["location"] == "/board/dashboard?triage_launched=1"


def test_banner_route_emits_dispatched_event_with_banner_source(client: TestClient, tmp_path: Path) -> None:
    """The audit event must carry source='dashboard_banner' so /tools/ logs
    can distinguish banner clicks from tools-panel clicks.
    """
    with patch("subprocess.Popen"):
        client.post("/board/trigger-triage")
    log = (tmp_path / "logs" / "pipeline.jsonl").read_text()
    assert '"event": "web_cron_dispatched"' in log
    assert '"cron": "triage"' in log
    assert '"source": "dashboard_banner"' in log


@pytest.mark.parametrize("next_value", ["", "job", "/decide/", "https://evil.example/", "Decide"])
def test_any_next_but_decide_keeps_the_banner_contract(client: TestClient, next_value: str) -> None:
    """Only the exact name ``decide`` changes where the route goes (#1402)."""
    with patch("subprocess.Popen") as popen:
        resp = client.post("/board/trigger-triage", data={"next": next_value})
    popen.assert_called_once()
    assert resp.status_code == 303
    assert resp.headers["location"] == "/board/dashboard?triage_launched=1"


def test_without_next_a_second_press_is_still_a_409(client: TestClient) -> None:
    with patch("subprocess.Popen"):
        first = client.post("/board/trigger-triage")
        second = client.post("/board/trigger-triage")
    assert first.status_code == 303
    assert second.status_code == 409


def test_decide_search_now_returns_to_the_deck(client: TestClient, tmp_path: Path) -> None:
    """#1402: Search now from the decide deck answers 303 to /decide/ with no count."""
    with patch("subprocess.Popen") as popen:
        resp = client.post("/board/trigger-triage", data={"next": "decide"})
    popen.assert_called_once()
    assert resp.status_code == 303
    assert resp.headers["location"] == "/decide/"
    log = (tmp_path / "logs" / "pipeline.jsonl").read_text()
    assert '"source": "decide"' in log and '"source": "dashboard_banner"' not in log


def test_decide_search_now_while_running_goes_back_to_the_deck(client: TestClient) -> None:
    """The real running check (no patch): a second press lands on /decide/ with no notice code."""
    with patch("subprocess.Popen") as popen:
        first = client.post("/board/trigger-triage", data={"next": "decide"})
        second = client.post("/board/trigger-triage", data={"next": "decide"})
    assert first.headers["location"] == "/decide/"
    assert second.status_code == 303
    assert second.headers["location"] == "/decide/"
    assert "action_error" not in second.headers["location"]
    assert popen.call_count == 1


# ── the search pause (#1467) ───────────────────────────────────────────────────


def _pause(base: Path) -> None:
    (base / "config").mkdir(exist_ok=True)
    (base / "config" / "search_pause.json").write_text('{"paused_since": "2026-12-01T00:00:00+00:00"}\n')


def test_paused_decide_search_now_answers_with_the_pause_notice(client: TestClient, tmp_path: Path) -> None:
    _pause(tmp_path)
    with patch("subprocess.Popen") as popen:
        resp = client.post("/board/trigger-triage", data={"next": "decide"})
    popen.assert_not_called()
    assert resp.status_code == 303
    assert resp.headers["location"] == "/decide/?action_error=search_paused"
    log = tmp_path / "logs" / "pipeline.jsonl"
    assert '"cron_started"' not in (log.read_text() if log.exists() else "")


def test_paused_search_now_without_next_is_a_toast_409(client: TestClient, tmp_path: Path) -> None:
    from findajob.web import pause_words
    from findajob.web.launch_refusal import TOAST_DETAIL_HEADER

    _pause(tmp_path)
    with patch("subprocess.Popen") as popen:
        resp = client.post("/board/trigger-triage")
    popen.assert_not_called()
    assert resp.status_code == 409
    assert resp.headers[TOAST_DETAIL_HEADER] == "1"
    assert resp.json()["detail"] == pause_words.REFUSED_TOAST


def test_resumed_search_now_launches_again(client: TestClient, tmp_path: Path) -> None:
    """Control: with no pause file the same request launches."""
    with patch("subprocess.Popen") as popen:
        resp = client.post("/board/trigger-triage", data={"next": "decide"})
    popen.assert_called_once()
    assert resp.headers["location"] == "/decide/"
