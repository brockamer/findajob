"""Triage under a free-mode pause (#1355).

Scoring stops at the first daily-limit pause. Every job not yet scored stays
``enriched`` for the next run, and nothing is marked failed because of the
free limit: no manual_review row, no score_error count.
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from findajob.llm.openrouter import FreeModelsPaused
from tests.conftest import init_test_db

GOOD = {
    "relevance_score": 8,
    "interview_likelihood": 7,
    "strengths_alignment": "Strong",
    "industry_sector": "Tech",
    "comp_estimate": "$150k",
    "ai_notes": "Good fit",
    "score_status": "scored",
    "score_flag_reason": "",
    "remote_status": "Remote",
    "scored_by": "llm",
    "company_tier": "unknown",
}


class _KnownJobAdapter:
    """Returns a job triage already holds, so Phase 1 ingests nothing and Phase 2 scores the stored rows."""

    name = "fake"

    def fetch(self, queries: list[str]) -> list[dict]:
        return [
            {
                "title": "Product Manager 1",
                "company": "Acme",
                "location": "Remote",
                "url": "https://example.com/1",
                "source": "manual",
            }
        ]


class _Harness:
    def __init__(self, tmp_path: Path, monkeypatch, n_jobs: int = 5):
        from findajob.triage import orchestrator

        self.orchestrator = orchestrator
        self.db = tmp_path / "pipeline.db"
        init_test_db(self.db)
        (tmp_path / "data").mkdir(parents=True, exist_ok=True)
        (tmp_path / "data" / ".onboarding-complete").write_text("2026-01-01T00:00:00Z\n")
        profile = tmp_path / "profile.md"
        profile.write_text("Test candidate profile.\n")
        conn = sqlite3.connect(self.db)
        for i in range(1, n_jobs + 1):
            conn.execute(
                "INSERT INTO jobs (id, fingerprint, url, title, company, location, raw_jd_text, stage, source) "
                "VALUES (?, ?, ?, ?, 'Acme', 'Remote', ?, 'enriched', 'manual')",
                (f"j{i}", f"fp{i}", f"https://example.com/{i}", f"Product Manager {i}", "A usable description. " * 10),
            )
        conn.commit()
        conn.close()

        monkeypatch.setattr(orchestrator, "BASE", str(tmp_path))
        monkeypatch.setattr(orchestrator, "DB_PATH", str(self.db))
        monkeypatch.setattr(orchestrator, "PROFILE_PATH", str(profile))
        monkeypatch.setattr(orchestrator, "iter_configured_adapters", lambda: iter([_KnownJobAdapter()]))
        monkeypatch.setattr(orchestrator, "fetch_jd", lambda job: "A usable job description. " * 10)
        monkeypatch.setattr(orchestrator, "find_contacts", lambda company: [])
        # One worker makes the order of calls the order of the rows.
        monkeypatch.setattr(orchestrator, "SCORE_WORKERS", 1)
        # No free-mode state on this tree: nothing refuses the launch unless a test says so.
        monkeypatch.setattr(orchestrator.free_mode, "launch_refusal", lambda kind, **kw: None)
        self.events: list[tuple[str, dict]] = []
        self.cancelled = threading.Event()
        monkeypatch.setattr(orchestrator, "log_event", self._log)
        self.null_retry_calls = 0

        def fake_null_retry(conn, profile):
            self.null_retry_calls += 1
            return 0

        monkeypatch.setattr(orchestrator, "score_null_manual_review_rows", fake_null_retry)
        self.calls: list[str] = []

    def _log(self, event, **kw):
        self.events.append((event, kw))
        if event == "scoring_paused":
            # Pending futures are cancelled before this event, so a call parked
            # behind it can finish without a later job starting.
            self.cancelled.set()

    def scorer(self, script):
        """A fake score_job. ``script`` maps a job title's number to an exception or None."""

        def fake(title, company, location, jd, profile, feedback_block="", *, other_locations=""):
            n = int(title.rsplit(" ", 1)[1])
            self.calls.append(f"j{n}")
            action = script.get(n)
            if isinstance(action, Exception):
                raise action
            if action == "park":
                self.cancelled.wait(timeout=10)
            return ({**GOOD}, 5, None)

        return fake

    def run(self, monkeypatch, script):
        monkeypatch.setattr(self.orchestrator, "score_job", self.scorer(script))
        self.orchestrator.main()
        conn = sqlite3.connect(self.db)
        stages = dict(conn.execute("SELECT id, stage FROM jobs").fetchall())
        manual = conn.execute("SELECT COUNT(*) FROM jobs WHERE score_status='manual_review'").fetchone()[0]
        conn.close()
        return stages, manual

    def names(self):
        return [e for e, _ in self.events]

    def event(self, name):
        return [kw for e, kw in self.events if e == name]


def _paused(reason):
    return FreeModelsPaused(reason=reason, role="job_scorer")


@pytest.mark.parametrize("reason", ["daily_cap", "model_unavailable", "no_credit"])
def test_stopping_pause_cancels_pending_and_leaves_rest_enriched(tmp_path, monkeypatch, reason):
    h = _Harness(tmp_path, monkeypatch, n_jobs=5)
    # j1 scores, j2 pauses, j3 is in flight when the pause lands (parked until the
    # cancel is done), j4 and j5 are still queued and must never be sent.
    stages, manual = h.run(monkeypatch, {2: _paused(reason), 3: "park"})

    assert "j4" not in h.calls and "j5" not in h.calls
    assert stages["j1"] == "scored"
    assert stages["j2"] == "enriched"
    assert stages["j4"] == "enriched" and stages["j5"] == "enriched"
    assert manual == 0
    assert not h.event("score_error")
    paused = h.event("scoring_paused")
    assert len(paused) == 1 and paused[0]["reason"] == reason
    assert h.event("scoring_complete")[0]["errors"] == 0
    assert h.null_retry_calls == 0


def test_busy_pause_skips_that_job_only(tmp_path, monkeypatch):
    h = _Harness(tmp_path, monkeypatch, n_jobs=4)
    stages, manual = h.run(monkeypatch, {2: _paused("busy")})

    assert h.calls == ["j1", "j2", "j3", "j4"]
    assert stages == {"j1": "scored", "j2": "enriched", "j3": "scored", "j4": "scored"}
    assert manual == 0
    skipped = h.event("score_skipped_busy")
    assert len(skipped) == 1 and skipped[0]["job_id"] == "j2"
    assert not h.event("scoring_paused")
    assert not h.event("score_error")
    assert h.event("scoring_complete")[0]["errors"] == 0
    # A busy skip is not a pause: the null retry still runs.
    assert h.null_retry_calls == 1


def test_pause_active_at_phase_two_start_scores_nothing(tmp_path, monkeypatch):
    h = _Harness(tmp_path, monkeypatch, n_jobs=3)
    monkeypatch.setattr(
        h.orchestrator.free_mode,
        "launch_refusal",
        lambda kind, **kw: (
            "findajob has used today's free requests and will continue at 5:00 PM, or you can "
            "switch back to paid models now."
        ),
    )
    stages, manual = h.run(monkeypatch, {})

    assert h.calls == []
    assert set(stages.values()) == {"enriched"}
    assert manual == 0
    paused = h.event("scoring_paused")
    assert len(paused) == 1 and paused[0]["reason"] == "daily_cap"
    assert h.null_retry_calls == 0
    assert not h.event("scoring_started")


def test_launch_refusal_for_missing_credit_logs_no_credit(tmp_path, monkeypatch):
    h = _Harness(tmp_path, monkeypatch, n_jobs=2)
    monkeypatch.setattr(
        h.orchestrator.free_mode,
        "launch_refusal",
        lambda kind, **kw: h.orchestrator.free_mode.D6_SENTENCE,
    )
    stages, _ = h.run(monkeypatch, {})
    assert h.calls == []
    assert set(stages.values()) == {"enriched"}
    assert h.event("scoring_paused")[0]["reason"] == "no_credit"


def test_ordinary_error_is_still_counted(tmp_path, monkeypatch):
    """The pause branches must not swallow a normal scorer exception."""
    h = _Harness(tmp_path, monkeypatch, n_jobs=2)
    stages, _ = h.run(monkeypatch, {1: RuntimeError("boom")})
    assert len(h.event("score_error")) == 1
    assert stages["j2"] == "scored"
    assert h.event("scoring_complete")[0]["errors"] == 1


# ── scripts/rescore_all.py ───────────────────────────────────────────────


def _rescore_setup(tmp_path, monkeypatch, n_jobs=3):
    import sys

    import scripts.rescore_all as rescore_all

    db = tmp_path / "pipeline.db"
    init_test_db(db)
    conn = sqlite3.connect(db)
    for i in range(1, n_jobs + 1):
        conn.execute(
            "INSERT INTO jobs (id, fingerprint, url, title, company, location, source, raw_jd_text, stage) "
            "VALUES (?, ?, ?, ?, 'Acme', 'Remote', 'manual', 'A usable description. ', 'scored')",
            (f"j{i}", f"fp{i}", f"https://example.com/{i}", f"Product Manager {i}"),
        )
    conn.commit()
    conn.close()
    profile = tmp_path / "profile.md"
    profile.write_text("Test profile.\n")
    monkeypatch.setattr(rescore_all, "DB_PATH", str(db))
    monkeypatch.setattr(rescore_all, "PROFILE_PATH", str(profile))
    monkeypatch.setattr(rescore_all, "log_event", lambda *a, **kw: None)
    monkeypatch.setattr(rescore_all.time, "sleep", lambda s: None)
    monkeypatch.setattr(sys, "argv", ["rescore_all.py"])
    return rescore_all, db


def test_rescore_all_stops_on_a_pause_and_prints_the_sentence(tmp_path, monkeypatch, capsys):
    rescore_all, db = _rescore_setup(tmp_path, monkeypatch)
    calls = []

    def fake(title, *a, **kw):
        calls.append(title)
        if len(calls) == 2:
            raise FreeModelsPaused(reason="model_unavailable", role="job_scorer")
        return ({**GOOD}, 5, None)

    monkeypatch.setattr(rescore_all, "score_job", fake)
    rescore_all.main()  # a pause is not a failure: it returns, exit code 0

    assert len(calls) == 2
    out = capsys.readouterr().out
    assert "A free model findajob uses isn't available right now." in out
    assert "ERROR" not in out
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE stage='manual_review'").fetchone()[0] == 0
    conn.close()


def test_rescore_all_skips_a_busy_job_and_goes_on(tmp_path, monkeypatch, capsys):
    rescore_all, _ = _rescore_setup(tmp_path, monkeypatch)
    calls = []

    def fake(title, *a, **kw):
        calls.append(title)
        if len(calls) == 1:
            raise FreeModelsPaused(reason="busy", role="job_scorer")
        return ({**GOOD}, 5, None)

    monkeypatch.setattr(rescore_all, "score_job", fake)
    rescore_all.main()

    assert len(calls) == 3
    out = capsys.readouterr().out
    assert "Free models are busy right now" in out
    assert "errors=0" in out
