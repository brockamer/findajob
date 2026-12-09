"""Triage runs the dead-board repair once, after the fetch and before scoring (#1473)."""

from __future__ import annotations

from datetime import datetime

from tests.test_triage_free_mode import _Harness
from tests.test_triage_zero_fetch import _zero_fetch


def _recorder(h: _Harness, monkeypatch, raises: Exception | None = None):
    def fake(conn, run_started_at, *, base=None, **kw):
        h.events.append(("repair", {"run_started_at": run_started_at, "base": base}))
        if raises is not None:
            raise raises
        return []

    monkeypatch.setattr(h.orchestrator, "repair_dead_boards", fake)


def test_repair_runs_once_after_the_fetch_with_the_run_start(tmp_path, monkeypatch):
    h = _Harness(tmp_path, monkeypatch, n_jobs=1)
    _recorder(h, monkeypatch)

    h.run(monkeypatch, {})

    names = h.names()
    assert names.count("repair") == 1
    assert names.index("jobs_fetched") < names.index("repair") < names.index("scoring_started")
    call = h.event("repair")[0]
    assert datetime.fromisoformat(call["run_started_at"]).tzinfo is not None
    assert call["base"] == tmp_path


def test_offline_run_skips_repair(tmp_path, monkeypatch):
    h = _Harness(tmp_path, monkeypatch, n_jobs=1)
    _zero_fetch(h, monkeypatch, probe="000")
    _recorder(h, monkeypatch)

    h.run(monkeypatch, {})

    assert "repair" not in h.names()


def test_a_raising_repair_does_not_stop_triage(tmp_path, monkeypatch):
    h = _Harness(tmp_path, monkeypatch, n_jobs=2)
    _recorder(h, monkeypatch, raises=RuntimeError("boom"))

    stages, _ = h.run(monkeypatch, {})

    assert h.event("board_repair_failed") == [{"phase": "run", "error_type": "RuntimeError", "error": "boom"}]
    assert all(stage != "enriched" for stage in stages.values())
