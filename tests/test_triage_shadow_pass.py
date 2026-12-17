"""The end-of-triage shadow pass through orchestrator.main() (#1337 Task 16)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.conftest import init_test_db


class _FakeAdapter:
    name = "fake"

    def fetch(self, queries: list[str]) -> list[dict]:
        return [
            {
                "title": "Software Engineer",  # matches the fixture hard-reject regex
                "company": "Acme",
                "location": "Remote",
                "url": "https://example.com/job1",
                "source": "manual",
            }
        ]


class _EmptyAdapter:
    name = "fake"

    def fetch(self, queries: list[str]) -> list[dict]:
        return []


def _seed(db: Path) -> None:
    conn = sqlite3.connect(db)
    cols = (
        "(id, fingerprint, url, title, company, source, stage, score_status, scored_by, "
        "relevance_score, llm_relevance_score, reject_reason)"
    )
    conn.execute(
        f"INSERT INTO jobs {cols} VALUES ('j1', 'fp-j1', 'https://example.com/j1', 'Grant Writer', "
        "'Northwind Analytics', 'manual', 'scored', 'scored', 'llm', 8, 8, '')"
    )
    for jid, company in (("r1", "Riverbend Clinic"), ("r2", "Copperline Utilities"), ("r3", "Maple Grove Schools")):
        conn.execute(
            f"INSERT INTO jobs {cols} VALUES (?, ?, ?, 'Grant Writer', ?, 'manual', 'rejected', 'scored', 'llm', "
            "3, 3, 'Skills Mismatch')",
            (jid, f"fp-{jid}", f"https://example.com/{jid}", company),
        )
        conn.execute(
            "INSERT INTO feedback_log (job_id, title, company, reject_reason, created_at) "
            "VALUES (?, 'Grant Writer', ?, 'Skills Mismatch', datetime('now', '-5 days'))",
            (jid, company),
        )
    conn.commit()
    conn.close()


@pytest.fixture
def harness(tmp_path: Path, monkeypatch):
    from findajob import audit, config_loader
    from findajob.triage import orchestrator

    db = tmp_path / "pipeline.db"
    init_test_db(db)
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / ".onboarding-complete").write_text("2026-01-01T00:00:00Z\n")
    profile = tmp_path / "profile.md"
    profile.write_text("Test candidate profile.\n")
    log = tmp_path / "events.jsonl"

    monkeypatch.setattr(audit, "LOG_PATH", str(log))
    reasons = tmp_path / "reject_reasons.yaml"
    reasons.write_text('reasons:\n  - Skills Mismatch\nscorer_scope:\n  "Skills Mismatch": role\n')
    monkeypatch.setattr(config_loader, "_REJECT_REASONS_PATH", reasons)
    monkeypatch.setattr(orchestrator, "BASE", str(tmp_path))
    monkeypatch.setattr(orchestrator, "DB_PATH", str(db))
    monkeypatch.setattr(orchestrator, "PROFILE_PATH", str(profile))
    monkeypatch.setattr(orchestrator, "iter_configured_adapters", lambda: iter([_FakeAdapter()]))
    monkeypatch.setattr(orchestrator, "fetch_jd", lambda job: "A usable job description. " * 10)
    monkeypatch.setattr(orchestrator, "find_contacts", lambda company: [])
    _seed(db)

    def events() -> list[str]:
        return [json.loads(line)["event"] for line in log.read_text().splitlines() if line.strip()]

    def row():
        c = sqlite3.connect(db)
        try:
            return c.execute(
                "SELECT shadow_adjustment, shadow_evidence, relevance_score FROM jobs WHERE id = 'j1'"
            ).fetchone()
        finally:
            c.close()

    return orchestrator, events, row


def test_triage_writes_shadow_columns_before_pipeline_complete(harness) -> None:
    orchestrator, events, row = harness
    orchestrator.main()
    delta, raw, relevance = row()
    assert delta == -2
    assert json.loads(raw)["status"] == "would_lower"
    assert relevance == 8
    seen = events()
    assert "shadow_pass_complete" in seen
    assert seen.index("shadow_pass_complete") < seen.index("pipeline_complete")


def test_mode_off_leaves_columns_untouched(harness, monkeypatch) -> None:
    orchestrator, events, row = harness
    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", "off")
    orchestrator.main()
    assert row() == (0, None, 8)
    assert "shadow_pass_complete" not in events()


def test_shadow_failure_never_crashes_triage(harness, monkeypatch) -> None:
    orchestrator, events, row = harness

    from findajob import scoring_loop

    def boom(conn, history, **kwargs):
        raise RuntimeError("shadow exploded")

    monkeypatch.setattr(scoring_loop, "run_shadow_pass", boom)
    orchestrator.main()
    seen = events()
    assert "shadow_pass_failed" in seen
    assert "pipeline_complete" in seen
    assert row() == (0, None, 8)


def test_history_read_error_never_crashes_triage(harness, monkeypatch) -> None:
    orchestrator, events, row = harness

    def unavailable(conn, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    from findajob import scoring_loop

    monkeypatch.setattr(scoring_loop, "load_history", unavailable)
    orchestrator.main()
    seen = events()
    assert "shadow_pass_failed" in seen
    assert "pipeline_complete" in seen
    assert row() == (0, None, 8)


def test_no_new_jobs_still_runs_the_pass(harness, monkeypatch) -> None:
    # A zero-fetch run goes on to scoring and the shadow pass like any other run (#1459).
    orchestrator, events, row = harness
    monkeypatch.setattr(orchestrator, "iter_configured_adapters", lambda: iter([_EmptyAdapter()]))
    monkeypatch.setattr(orchestrator.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout="200"))
    monkeypatch.setattr(orchestrator.time, "sleep", lambda s: None)
    orchestrator.main()
    delta, _, relevance = row()
    assert (delta, relevance) == (-2, 8)
    seen = events()
    assert seen.index("shadow_pass_complete") < seen.index("pipeline_complete")


def _events_full(tmp_path):
    return [json.loads(x) for x in (tmp_path / "events.jsonl").read_text().splitlines() if x.strip()]


def test_start_pass_runs_before_scoring_and_off_restores(harness, monkeypatch, tmp_path) -> None:
    orchestrator, events, row = harness
    db = tmp_path / "pipeline.db"
    c = sqlite3.connect(db)
    c.execute("UPDATE jobs SET relevance_score = 5 WHERE id = 'j1'")
    c.commit()
    c.close()
    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", "off")
    orchestrator.main()
    assert row()[2] == 8
    recs = [e for e in _events_full(tmp_path) if e["event"] == "learned_recompute_complete"]
    assert recs[0]["at"] == "start" and recs[0]["restored"] == 1
    seen = events()
    assert seen.index("learned_recompute_complete") < seen.index("scoring_started")
    assert seen.index("learned_recompute_complete") < seen.index("pipeline_complete")


def test_shadow_start_is_restore_only(harness, tmp_path) -> None:
    orchestrator, events, row = harness
    orchestrator.main()
    complete = [e for e in _events_full(tmp_path) if e["event"] == "shadow_pass_complete"]
    assert [e["at"] for e in complete] == ["end"]


def test_on_lowers_before_pipeline_complete(harness, monkeypatch, tmp_path) -> None:
    orchestrator, events, row = harness
    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", "on")
    orchestrator.main()
    delta, _, relevance = row()
    assert (delta, relevance) == (-2, 6)
    complete = [e for e in _events_full(tmp_path) if e["event"] == "shadow_pass_complete"]
    assert {e["at"] for e in complete} == {"start", "end"}
    seen = events()
    assert seen.index("shadow_pass_complete") < seen.index("pipeline_complete")


def test_failed_pass_rolls_back_partial_batch(harness, monkeypatch, tmp_path) -> None:
    orchestrator, events, row = harness
    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", "on")
    from findajob import scoring_loop

    def partial(conn, history, **kwargs):
        conn.execute("UPDATE jobs SET shadow_adjustment = -9 WHERE id = 'j1'")
        raise RuntimeError("mid-batch")

    monkeypatch.setattr(scoring_loop, "run_shadow_pass", partial)
    orchestrator.main()
    assert row()[0] == 0
    assert "pipeline_complete" in events()
    failed = [e for e in _events_full(tmp_path) if e["event"] == "shadow_pass_failed"]
    assert failed and failed[0]["at"] == "start"


def _bad_scopes() -> dict[str, str]:
    raise ValueError("scorer_scope: unknown scope")


@pytest.mark.parametrize("mode", ["off", "shadow"])
def test_a_bad_scope_never_blocks_the_restore(harness, monkeypatch, tmp_path, mode) -> None:
    orchestrator, events, row = harness
    db = tmp_path / "pipeline.db"
    c = sqlite3.connect(db)
    c.execute("UPDATE jobs SET relevance_score = 5 WHERE id = 'j1'")
    c.commit()
    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", mode)
    monkeypatch.setattr(orchestrator, "load_scorer_scopes", _bad_scopes)
    orchestrator._run_learning_pass(c, "Test candidate profile.\n", "end")
    c.close()
    assert row()[2] == 8
    failed = [e for e in _events_full(tmp_path) if e["event"] == "shadow_pass_failed"]
    assert len(failed) == (1 if mode == "shadow" else 0)


def test_both_triage_passes_start_with_no_open_transaction(harness, monkeypatch) -> None:
    orchestrator, events, row = harness
    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", "on")
    seen: list[tuple[str, bool]] = []
    real = orchestrator.recompute

    def watching(conn, **kw):
        seen.append((kw["at"], conn.in_transaction))
        return real(conn, **kw)

    monkeypatch.setattr(orchestrator, "recompute", watching)
    orchestrator.main()
    assert seen == [("start", False), ("end", False)]


def test_triage_pass_rereads_the_scopes_under_the_lock(harness, monkeypatch, tmp_path) -> None:
    orchestrator, events, row = harness
    from findajob import scoring_loop

    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", "on")
    current = {"scopes": {"Skills Mismatch": "role"}}
    monkeypatch.setattr(orchestrator, "load_scorer_scopes", lambda: dict(current["scopes"]))
    real_load = scoring_loop.load_history

    def save_mid_pass(c, **kw):
        history = real_load(c, **kw)
        if not c.in_transaction and current["scopes"]["Skills Mismatch"] == "role":
            current["scopes"] = {"Skills Mismatch": "none"}
        return history

    monkeypatch.setattr(scoring_loop, "load_history", save_mid_pass)
    c = sqlite3.connect(tmp_path / "pipeline.db")
    orchestrator._run_learning_pass(c, "Test candidate profile.\n", "end")
    c.close()
    assert row()[2] == 8
