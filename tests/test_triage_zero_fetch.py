"""A triage run that fetches zero jobs still scores the leftovers (#1459).

Phase 2 scores every ``enriched`` row, not only this run's rows. A run whose
sources all return nothing (dead keys, dead feeds) must still reach it, under
the same free-mode gate as a normal run, and report the real ``scored`` count.
"""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace

from tests.test_triage_free_mode import _Harness


class _EmptyAdapter:
    name = "fake"

    def fetch(self, queries: list[str]) -> list[dict]:
        return []


def _zero_fetch(h: _Harness, monkeypatch) -> None:
    monkeypatch.setattr(h.orchestrator, "iter_configured_adapters", lambda: iter([_EmptyAdapter()]))
    # The connectivity probe answers "online", so the fetch loop stops after one attempt.
    monkeypatch.setattr(h.orchestrator.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout="200"))
    monkeypatch.setattr(h.orchestrator.time, "sleep", lambda s: None)


def test_zero_fetch_scores_a_leftover_enriched_row(tmp_path, monkeypatch):
    h = _Harness(tmp_path, monkeypatch, n_jobs=1)
    _zero_fetch(h, monkeypatch)

    stages, _ = h.run(monkeypatch, {})

    assert h.calls == ["j1"]
    assert stages["j1"] != "enriched"
    assert h.null_retry_calls == 1
    assert h.event("jobs_fetched")[-1]["count"] == 0
    assert h.event("pipeline_complete") == [{"new": 0, "dupes": 0, "scored": 1, "noise_skipped": 0}]


def test_zero_fetch_under_a_free_mode_pause_leaves_the_row_enriched(tmp_path, monkeypatch):
    h = _Harness(tmp_path, monkeypatch, n_jobs=1)
    _zero_fetch(h, monkeypatch)
    monkeypatch.setattr(h.orchestrator.free_mode, "launch_refusal", lambda kind, **kw: "Paused for today.")

    stages, manual = h.run(monkeypatch, {})

    assert h.calls == []
    assert stages["j1"] == "enriched"
    assert manual == 0
    assert h.null_retry_calls == 0
    assert "scoring_paused" in h.names()
    assert h.event("pipeline_complete")[-1]["scored"] == 0


def test_zero_fetch_with_nothing_left_completes_quietly(tmp_path, monkeypatch):
    h = _Harness(tmp_path, monkeypatch, n_jobs=0)
    _zero_fetch(h, monkeypatch)

    h.run(monkeypatch, {})

    assert h.calls == []
    assert "scoring_started" not in h.names()
    assert h.event("pipeline_complete") == [{"new": 0, "dupes": 0, "scored": 0, "noise_skipped": 0}]
    conn = sqlite3.connect(h.db)
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    conn.close()
