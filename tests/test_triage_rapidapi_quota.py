"""Triage wiring for the RapidAPI quota guard (#1094)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from findajob.fetchers import rapidapi_quota
from tests.test_triage_adapter_isolation import _run_triage, _WorkingAdapter


def test_run_state_reset_at_start_and_summary_at_end(tmp_path: Path, monkeypatch) -> None:
    from findajob.triage import orchestrator

    rapidapi_quota.add_owed_descriptions(50)
    calls: list[str] = []
    real_reset, real_summary = rapidapi_quota.reset_run_state, rapidapi_quota.emit_run_summary

    def reset() -> None:
        calls.append("reset")
        real_reset()

    def summary() -> None:
        calls.append("summary")
        real_summary()

    monkeypatch.setattr(rapidapi_quota, "reset_run_state", reset)
    monkeypatch.setattr(rapidapi_quota, "emit_run_summary", summary)

    real_log = orchestrator.log_event

    def tap(name: str, **kw: object) -> None:
        if name == "pipeline_complete":
            calls.append(name)
        real_log(name, **kw)

    # _run_triage wraps orchestrator.log_event, so this tap is the "real" one it calls through to.
    monkeypatch.setattr(orchestrator, "log_event", tap)

    class _Probe(_WorkingAdapter):
        name = "probe"

        def fetch(self, queries: list[str]) -> list[dict]:
            calls.append(f"fetch(owed={rapidapi_quota.owed_descriptions()})")
            return super().fetch(queries)

    _run_triage(tmp_path, monkeypatch, [_Probe()])

    assert calls == ["reset", "fetch(owed=0)", "summary", "pipeline_complete"]


def test_gmail_linkedin_rows_add_owed(tmp_path: Path, monkeypatch) -> None:
    """Pins the bookkeeping: the Gmail LinkedIn count reaches the gate.

    The later fake adapter exists only to observe the count; production runs no search after Gmail.
    """
    seen: list[int] = []

    class _Gmail:
        name = "gmail"

        def fetch(self, queries: list[str]) -> list[dict]:
            rows = [
                {"title": f"Role {i}", "company": "Acme", "location": "Remote", "url": f"https://example.com/{i}"}
                for i in range(4)
            ]
            for i, row in enumerate(rows):
                row["source"] = "gmail_linkedin" if i < 3 else "gmail_indeed"
            return rows

    class _Later:
        name = "later"

        def fetch(self, queries: list[str]) -> list[dict]:
            seen.append(rapidapi_quota.owed_descriptions())
            return []

    _run_triage(tmp_path, monkeypatch, [_Gmail(), _Later()])

    assert seen == [3]


def test_fetch_jd_runs_with_no_write_lock_held(tmp_path: Path, monkeypatch) -> None:
    from findajob.triage import orchestrator

    probed: list[str] = []

    def probe(job: dict) -> str:
        conn = sqlite3.connect(tmp_path / "pipeline.db", timeout=0)
        try:
            conn.execute("BEGIN IMMEDIATE")  # raises "database is locked" if triage holds a writer
            probed.append("free")
        finally:
            conn.rollback()
            conn.close()
        return "A usable job description. " * 10

    real_main = orchestrator.main

    def main_with_probe() -> None:
        # _run_triage stubs fetch_jd just before it calls main(); put the probe in its place.
        monkeypatch.setattr(orchestrator, "fetch_jd", probe)
        real_main()

    monkeypatch.setattr(orchestrator, "main", main_with_probe)

    _run_triage(tmp_path, monkeypatch, [_WorkingAdapter()])

    assert probed == ["free"]


def test_gate_fault_leaves_other_sources_running(tmp_path: Path, monkeypatch) -> None:
    import requests

    from findajob.fetchers.adapters import jobs_api14
    from findajob.fetchers.adapters.jobs_api14 import JobsApi14Adapter

    monkeypatch.setenv("RAPIDAPI_KEY", "test-key")
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "jsearch_queries.txt").write_text("software engineer remote\n")
    monkeypatch.setattr(jobs_api14, "read_target_locations", lambda: ["United States"])
    monkeypatch.setattr(rapidapi_quota, "_db_path", lambda: tmp_path / "missing" / "pipeline.db")

    def no_http(*a, **k):
        pytest.fail("a gate fault must refuse the request before any HTTP call")

    monkeypatch.setattr(requests, "get", no_http)
    faults: list[dict] = []

    def keep_faults(name: str, **kw: object) -> None:
        if "fault" in name:
            faults.append({"event": name, **kw})

    monkeypatch.setattr(rapidapi_quota, "log_event", keep_faults)
    monkeypatch.setattr(jobs_api14.time, "sleep", lambda _s: None)

    events = _run_triage(tmp_path, monkeypatch, [JobsApi14Adapter(), _WorkingAdapter()])

    conn = sqlite3.connect(tmp_path / "pipeline.db")
    rows = conn.execute("SELECT title, company FROM jobs").fetchall()
    conn.close()
    assert rows == [("Software Engineer", "Acme")]
    names = [name for name, _ in events]
    assert "adapter_failed" not in names
    assert [f["phase"] for f in faults if f["event"] == "rapidapi_quota_guard_fault"][:1] == ["reserve"]
