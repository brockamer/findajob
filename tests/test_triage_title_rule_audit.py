"""#1474: triage hands the title rejects to the audit, after the null retry, and never fails because of it."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from findajob.scorer_prefilter import TITLE_REJECT_NOTE_PREFIX
from tests.conftest import init_test_db

JD = "A usable description. " * 10
GOOD = {
    "relevance_score": 8,
    "interview_likelihood": 7,
    "strengths_alignment": "Strong",
    "industry_sector": "",
    "comp_estimate": "",
    "ai_notes": "Good fit",
    "score_status": "scored",
    "score_flag_reason": "",
    "remote_status": "Remote",
    "scored_by": "llm",
    "company_tier": "unknown",
}
TITLE_REJECT = {
    **GOOD,
    "relevance_score": 1,
    "scored_by": "prefilter_stage1",
    "ai_notes": f'{TITLE_REJECT_NOTE_PREFIX} "shift supervisor"',
}
EXCLUDED = {
    **GOOD,
    "relevance_score": 1,
    "scored_by": "prefilter_stage1",
    "ai_notes": 'Pre-filter excluded employer: "Example Corp"',
    "score_flag_reason": "excluded_employer",
}


class _KnownJobAdapter:
    name = "fake"

    def fetch(self, queries: list[str]) -> list[dict]:
        return [
            {
                "title": "Lead 1",
                "company": "Example Corp",
                "location": "Remote",
                "url": "https://example.com/1",
                "source": "manual",
            }
        ]


class _EmptyAdapter:
    name = "fake"

    def fetch(self, queries: list[str]) -> list[dict]:
        return []


class Harness:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from findajob.triage import orchestrator

        self.orchestrator = orchestrator
        self.db = tmp_path / "pipeline.db"
        init_test_db(self.db)
        (tmp_path / "data").mkdir(parents=True, exist_ok=True)
        (tmp_path / "data" / ".onboarding-complete").write_text("2026-01-01T00:00:00Z\n")
        profile = tmp_path / "profile.md"
        profile.write_text("Test candidate profile.\n")
        conn = sqlite3.connect(self.db)
        for i in (1, 2, 3):
            conn.execute(
                "INSERT INTO jobs (id, fingerprint, url, title, company, location, raw_jd_text, stage, source) "
                "VALUES (?, ?, ?, ?, 'Example Corp', 'Remote', ?, 'enriched', 'manual')",
                (f"j{i}", f"fp{i}", f"https://example.com/{i}", f"Lead {i}", JD),
            )
        conn.commit()
        conn.close()
        monkeypatch.setattr(orchestrator, "BASE", str(tmp_path))
        monkeypatch.setattr(orchestrator, "DB_PATH", str(self.db))
        monkeypatch.setattr(orchestrator, "PROFILE_PATH", str(profile))
        monkeypatch.setattr(orchestrator, "iter_configured_adapters", lambda: iter([_KnownJobAdapter()]))
        monkeypatch.setattr(orchestrator, "fetch_jd", lambda job: "A usable job description. " * 10)
        monkeypatch.setattr(orchestrator, "find_contacts", lambda company: [])
        monkeypatch.setattr(orchestrator, "SCORE_WORKERS", 1)
        monkeypatch.setattr(orchestrator.free_mode, "launch_refusal", lambda kind, **kw: None)
        self.events: list[tuple[str, dict]] = []
        monkeypatch.setattr(orchestrator, "log_event", lambda e, **kw: self.events.append((e, kw)))
        self.order: list[str] = []

        def null_retry(conn, profile):
            self.order.append("null_retry")
            return 0

        monkeypatch.setattr(orchestrator, "score_null_manual_review_rows", null_retry)
        by_title = {"Lead 1": (TITLE_REJECT, None), "Lead 2": (EXCLUDED, None), "Lead 3": (GOOD, object())}

        def fake_score(title, company, location, jd, profile, feedback_block="", *, other_locations=""):
            scored, completion = by_title[title]
            if completion is not None:
                completion = type(
                    "C",
                    (),
                    {
                        "model": "openrouter:vendorx/paid-model",
                        "cost_usd": 0.0,
                        "prompt_tokens": 1,
                        "completion_tokens": 1,
                    },
                )()
            return (dict(scored), 5, completion)

        monkeypatch.setattr(orchestrator, "score_job", fake_score)

    def run(self) -> None:
        self.orchestrator.main()

    def names(self) -> list[str]:
        return [e for e, _ in self.events]


@pytest.fixture
def harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Harness:
    return Harness(tmp_path, monkeypatch)


def _spy(harness: Harness, monkeypatch: pytest.MonkeyPatch, seen: list) -> None:
    def run_audit(conn, profile, ids, **kw):
        harness.order.append("audit")
        seen.append(list(ids))
        return 0

    monkeypatch.setattr(harness.orchestrator.title_rule_audit, "run_audit", run_audit)


def test_audit_receives_only_title_branch_ids(harness, title_rule_audit_on, monkeypatch):
    seen: list = []
    _spy(harness, monkeypatch, seen)
    harness.run()
    assert seen == [["j1"]]


def test_audit_runs_after_the_null_retry(harness, title_rule_audit_on, monkeypatch):
    _spy(harness, monkeypatch, [])
    harness.run()
    assert harness.order == ["null_retry", "audit"]


def test_audit_gets_an_empty_list_when_phase_two_is_skipped(harness, title_rule_audit_on, monkeypatch):
    seen: list = []
    _spy(harness, monkeypatch, seen)
    conn = sqlite3.connect(harness.db)
    conn.execute("UPDATE jobs SET stage = 'scored'")
    conn.commit()
    conn.close()
    harness.run()
    assert seen == [[]]


@pytest.mark.parametrize("state", ["launch_refused", "offline", "paused_mid_run"])
def test_no_audit_while_paused_or_offline(harness, title_rule_audit_on, monkeypatch, state):
    from findajob.llm.openrouter import FreeModelsPaused

    seen: list = []
    _spy(harness, monkeypatch, seen)
    orch = harness.orchestrator
    if state == "launch_refused":
        monkeypatch.setattr(orch.free_mode, "launch_refusal", lambda kind, **kw: "paused")
    elif state == "offline":
        from types import SimpleNamespace

        monkeypatch.setattr(orch, "iter_configured_adapters", lambda: iter([_EmptyAdapter()]))
        monkeypatch.setattr(orch.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout="000"))
        monkeypatch.setattr(orch.time, "sleep", lambda s: None)
    else:
        real = orch.score_job

        def pausing(title, *a, **kw):
            if title == "Lead 2":
                raise FreeModelsPaused(reason="daily_cap", role="job_scorer")
            return real(title, *a, **kw)

        monkeypatch.setattr(orch, "score_job", pausing)
    harness.run()
    assert seen == []


def test_an_escaped_error_is_logged_and_triage_completes(harness, title_rule_audit_on, monkeypatch):
    def boom(*a, **kw):
        raise ValueError("x")

    monkeypatch.setattr(harness.orchestrator.title_rule_audit, "run_audit", boom)
    harness.run()
    assert "title_rule_audit_error" in harness.names() and "pipeline_complete" in harness.names()
    [err] = [kw for e, kw in harness.events if e == "title_rule_audit_error"]
    assert err["error"] == "ValueError: x"


def test_the_audit_is_off_unless_a_test_asks(monkeypatch):
    from findajob.triage import orchestrator

    calls: list = []
    monkeypatch.setattr(orchestrator.title_rule_audit, "run_audit", lambda *a, **kw: calls.append(a) or 0)
    assert orchestrator._run_title_rule_audit(None, "", ["x"]) is None
    assert calls == []
