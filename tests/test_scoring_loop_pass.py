"""run_shadow_pass, learned_adjustment_mode and the read helpers (#1337 Task 16)."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from findajob import audit, scoring_loop
from findajob.scoring_loop import (
    LOOP_VERSION,
    TurnedDown,
    WeeklySummary,
    learned_adjustment_mode,
    load_history,
    read_evidence,
    restore_llm_scores,
    run_shadow_pass,
    turned_down_summary,
    weekly_summary,
)
from tests.conftest import init_test_db

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
SCOPES = {"Skills Mismatch": "role", "Company Not a Fit": "company"}


@pytest.fixture
def conn(tmp_path):
    db = tmp_path / "pipeline.db"
    init_test_db(db)
    c = sqlite3.connect(db)
    yield c
    c.close()


@pytest.fixture
def events(tmp_path, monkeypatch):
    path = tmp_path / "events.jsonl"
    monkeypatch.setattr(audit, "LOG_PATH", str(path))

    def read() -> list[dict]:
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

    return read


def _job(conn, jid, title="Grant Writer", company="Northwind Analytics", **cols):
    values = {
        "id": jid,
        "fingerprint": f"fp-{jid}",
        "url": f"https://example.com/{jid}",
        "title": title,
        "company": company,
        "source": "manual",
        "stage": "scored",
        "score_status": "scored",
        "scored_by": "llm",
        "relevance_score": 8,
        "llm_relevance_score": 8,
    }
    values.update(cols)
    names = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    conn.execute(f"INSERT INTO jobs ({names}) VALUES ({marks})", list(values.values()))
    conn.commit()


def _reject(conn, jid, company, reason="Skills Mismatch", title="Grant Writer", at="2026-11-20 10:00:00"):
    _job(conn, jid, title=title, company=company, stage="rejected", reject_reason=reason, scored_by="llm")
    conn.execute(
        "INSERT INTO feedback_log (job_id, title, company, reject_reason, created_at) VALUES (?, ?, ?, ?, ?)",
        (jid, title, company, reason, at),
    )
    conn.commit()


def _seed_three_rejects(conn):
    _reject(conn, "r1", "Riverbend Clinic")
    _reject(conn, "r2", "Copperline Utilities")
    _reject(conn, "r3", "Maple Grove Schools")


def _history(conn):
    return load_history(conn, now=NOW, scopes=SCOPES, profile_text="")


def _shadow(conn, jid):
    return conn.execute("SELECT shadow_adjustment, shadow_evidence FROM jobs WHERE id = ?", (jid,)).fetchone()


# --- run_shadow_pass ---------------------------------------------------------


def test_first_pass_writes_delta_and_evidence(conn, events):
    _seed_three_rejects(conn)
    _job(conn, "j1")
    summary = run_shadow_pass(conn, _history(conn))
    delta, raw = _shadow(conn, "j1")
    assert delta == -2
    ev = json.loads(raw)
    assert ev["status"] == "would_lower"
    assert ev["v"] == LOOP_VERSION
    assert summary.eligible == 1
    assert summary.would_lower == 1
    assert summary.would_drop_below_7 == 1
    assert summary.written == 1
    # the score the operator sees is untouched
    assert conn.execute("SELECT relevance_score, llm_relevance_score FROM jobs WHERE id='j1'").fetchone() == (8, 8)
    # no side effects elsewhere
    assert conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM cost_log").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM feedback_log").fetchone()[0] == 3
    [done] = [e for e in events() if e["event"] == "shadow_pass_complete"]
    assert done["eligible"] == 1
    assert done["would_lower"] == 1
    assert done["would_drop_below_7"] == 1
    assert done["written"] == 1
    assert done["loop_version"] == LOOP_VERSION
    assert "corpus_size" in done


def test_second_pass_writes_nothing(conn, events):
    _seed_three_rejects(conn)
    _job(conn, "j1")
    run_shadow_pass(conn, _history(conn))
    again = run_shadow_pass(conn, _history(conn))
    assert again.eligible == 1
    assert again.written == 0


def test_reason_edit_rewrites_stored_evidence_and_the_weekly_reason(conn, events):
    scopes = {**SCOPES, "Not relevant": "role"}
    _seed_three_rejects(conn)
    _job(conn, "j1", created_at="2026-11-28 10:00:00")
    run_shadow_pass(conn, load_history(conn, now=NOW, scopes=scopes, profile_text=""))
    assert weekly_summary(conn, now=NOW) == WeeklySummary(count=1, top_reason="Skills Mismatch")
    # The operator edits every reject's reason; the titles and companies do not change.
    for jid in ("r1", "r2", "r3"):
        conn.execute("UPDATE jobs SET reject_reason = 'Not relevant' WHERE id = ?", (jid,))
        conn.execute("UPDATE feedback_log SET reject_reason = 'Not relevant' WHERE job_id = ?", (jid,))
    conn.commit()
    again = run_shadow_pass(conn, load_history(conn, now=NOW, scopes=scopes, profile_text=""))
    assert again.written == 1
    assert weekly_summary(conn, now=NOW) == WeeklySummary(count=1, top_reason="Not relevant")


def test_shadow_pass_complete_logs_duration(conn, events):
    _job(conn, "j1")
    run_shadow_pass(conn, _history(conn))
    [done] = [e for e in events() if e["event"] == "shadow_pass_complete"]
    assert isinstance(done["duration_ms"], int)
    assert done["duration_ms"] >= 0


def test_unparseable_stored_evidence_is_rewritten(conn, events):
    _seed_three_rejects(conn)
    _job(conn, "j1", shadow_evidence="{not json")
    assert run_shadow_pass(conn, _history(conn)).written == 1
    assert json.loads(_shadow(conn, "j1")[1])["status"] == "would_lower"


def test_operator_and_prefilter_rows_are_not_touched(conn, events):
    _seed_three_rejects(conn)
    _job(conn, "op", stage="applied")
    _job(conn, "pre", scored_by="prefilter", score_status="scored")
    _job(conn, "acted")  # scored again after an operator stage
    conn.execute(
        "INSERT INTO audit_log (job_id, field_changed, new_value, changed_at) VALUES ('acted', 'stage', 'applied', "
        "'2026-11-02 09:00:00')"
    )
    conn.commit()
    summary = run_shadow_pass(conn, _history(conn))
    assert summary.eligible == 0
    assert summary.written == 0
    for jid in ("op", "pre", "acted"):
        assert _shadow(conn, jid) == (0, None)


def test_row_changed_between_compute_and_write_is_left_alone(conn, events, monkeypatch):
    _seed_three_rejects(conn)
    _job(conn, "j1")
    real = scoring_loop.shadow_adjustment

    def racing(*args, **kwargs):
        result = real(*args, **kwargs)
        conn.execute("UPDATE jobs SET llm_relevance_score = 5 WHERE id = 'j1'")
        conn.commit()
        return result

    monkeypatch.setattr(scoring_loop, "shadow_adjustment", racing)
    summary = run_shadow_pass(conn, _history(conn))
    assert summary.written == 0
    assert _shadow(conn, "j1") == (0, None)


def test_batching_writes_every_row(conn, events):
    _seed_three_rejects(conn)
    for i in range(250):
        _job(conn, f"b{i}", title="Grant Writer", company=f"Employer {i}")
    summary = run_shadow_pass(conn, _history(conn))
    assert summary.eligible == 250
    assert summary.written == 250
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE shadow_evidence IS NOT NULL").fetchone()[0] == 250


def test_no_history_row_gets_evidence_with_zero_delta(conn, events):
    _job(conn, "j1", title="Charge Nurse", company="Maple Grove Schools")
    summary = run_shadow_pass(conn, _history(conn))
    assert summary.written == 1
    delta, raw = _shadow(conn, "j1")
    assert delta == 0
    assert json.loads(raw)["status"] == "no_history"


# --- on mode: apply and restore (#1391) -------------------------------------


def _scores(conn, jid):
    return conn.execute(
        "SELECT relevance_score, llm_relevance_score, scored_by FROM jobs WHERE id=?", (jid,)
    ).fetchone()


def _loop_audits(conn, jid=None):
    q = "SELECT job_id, field_changed, old_value, new_value, changed_by FROM audit_log WHERE changed_by='scorer_loop'"
    if jid:
        return conn.execute(q + " AND job_id=?", (jid,)).fetchall()
    return conn.execute(q).fetchall()


def _on(conn, **kw):
    return run_shadow_pass(conn, _history(conn), mode="on", **kw)


def test_on_lowers_once_with_one_audit_row_and_a_second_pass_writes_nothing(conn, events):
    _seed_three_rejects(conn)
    _job(conn, "j1")
    first = _on(conn)
    assert first.score_writes == 1
    assert first.lowered == 1
    assert _scores(conn, "j1") == (6, 8, "llm")
    assert _shadow(conn, "j1")[0] == -2
    assert json.loads(_shadow(conn, "j1")[1])["mode"] == "on"
    assert _loop_audits(conn, "j1") == [("j1", "relevance_score", "8", "6", "scorer_loop")]
    second = _on(conn)
    assert second.written == 0
    assert second.score_writes == 0
    assert len(_loop_audits(conn)) == 1
    done = [e for e in events() if e["event"] == "shadow_pass_complete"][-1]
    assert done["mode"] == "on"
    assert done["lowered"] == 1
    assert done["score_writes"] == 0


def test_shadow_to_on_with_unchanged_evidence_still_lowers(conn, events):
    _seed_three_rejects(conn)
    _job(conn, "j1")
    run_shadow_pass(conn, _history(conn))
    assert _scores(conn, "j1")[0] == 8
    # same evidence: only the score differs from the would-score
    summary = _on(conn)
    assert summary.score_writes == 1
    assert _scores(conn, "j1")[0] == 6


def test_a_reject_between_compute_and_write_leaves_the_row_alone(conn, events, monkeypatch):
    _seed_three_rejects(conn)
    _job(conn, "j1")
    real = scoring_loop.shadow_adjustment

    def racing(*args, **kwargs):
        result = real(*args, **kwargs)
        conn.execute("UPDATE jobs SET stage = 'rejected' WHERE id = 'j1'")
        conn.commit()
        return result

    monkeypatch.setattr(scoring_loop, "shadow_adjustment", racing)
    summary = _on(conn)
    assert summary.written == 0
    assert _scores(conn, "j1")[0] == 8
    assert _loop_audits(conn) == []


def test_a_rescore_between_compute_and_write_is_left_alone(conn, events, monkeypatch):
    _seed_three_rejects(conn)
    _job(conn, "j1")
    real = scoring_loop.shadow_adjustment

    def racing(*args, **kwargs):
        result = real(*args, **kwargs)
        conn.execute("UPDATE jobs SET relevance_score = 9, llm_relevance_score = 9 WHERE id = 'j1'")
        conn.commit()
        return result

    monkeypatch.setattr(scoring_loop, "shadow_adjustment", racing)
    assert _on(conn).written == 0
    assert _scores(conn, "j1") == (9, 9, "llm")
    assert _loop_audits(conn) == []


def test_a_changed_relevance_between_compute_and_write_is_left_alone(conn, events, monkeypatch):
    _seed_three_rejects(conn)
    _job(conn, "j1")
    real = scoring_loop.shadow_adjustment

    def racing(*args, **kwargs):
        result = real(*args, **kwargs)
        conn.execute("UPDATE jobs SET relevance_score = 7 WHERE id = 'j1'")
        conn.commit()
        return result

    monkeypatch.setattr(scoring_loop, "shadow_adjustment", racing)
    assert _on(conn).written == 0
    assert _scores(conn, "j1")[0] == 7


def test_a_kept_marked_row_is_never_touched(conn, events):
    _seed_three_rejects(conn)
    _job(conn, "j1", relevance_score=8)
    conn.execute(
        "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_by) "
        "VALUES ('j1', 'learned_adjustment', 'lowered', 'kept', 'user')"
    )
    conn.commit()
    # scored_by was reset to llm by a later re-score; the mark still protects the row
    summary = _on(conn)
    assert summary.eligible == 0
    assert _scores(conn, "j1") == (8, 8, "llm")
    assert _shadow(conn, "j1") == (0, None)
    assert restore_llm_scores(conn) == 0


def test_a_kept_mark_added_between_compute_and_write_is_left_alone(conn, events, monkeypatch):
    _seed_three_rejects(conn)
    _job(conn, "j1")
    real = scoring_loop.shadow_adjustment

    def racing(*args, **kwargs):
        result = real(*args, **kwargs)
        conn.execute(
            "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_by) "
            "VALUES ('j1', 'learned_adjustment', 'lowered', 'kept', 'user')"
        )
        conn.commit()
        return result

    monkeypatch.setattr(scoring_loop, "shadow_adjustment", racing)
    assert _on(conn).written == 0
    assert _scores(conn, "j1")[0] == 8


def test_restore_puts_lowered_rows_back_with_audits(conn, events):
    _seed_three_rejects(conn)
    _job(conn, "j1")
    _job(conn, "j2", title="Charge Nurse", company="Lakeside Foods")
    _on(conn)
    assert _scores(conn, "j1")[0] == 6
    assert restore_llm_scores(conn) == 1
    assert _scores(conn, "j1") == (8, 8, "llm")
    assert _scores(conn, "j2") == (8, 8, "llm")
    assert _loop_audits(conn, "j1") == [
        ("j1", "relevance_score", "8", "6", "scorer_loop"),
        ("j1", "relevance_score", "6", "8", "scorer_loop"),
    ]
    assert restore_llm_scores(conn) == 0


def test_restore_leaves_an_operator_stage_row_frozen(conn, events):
    _seed_three_rejects(conn)
    _job(conn, "j1", relevance_score=6)
    # an operator-stage row stays frozen even when lowered
    _job(conn, "j2", relevance_score=6, stage="applied")
    assert restore_llm_scores(conn) == 1
    assert _scores(conn, "j2")[0] == 6


def test_restore_skips_a_row_rescored_between_its_read_and_its_write(conn, events, monkeypatch):
    _job(conn, "j1", relevance_score=6)
    _job(conn, "j2", relevance_score=6, company="Lakeside Foods")
    real = scoring_loop.write_audit
    raced: list[str] = []

    def racing(c, job_id, *args, **kwargs):
        real(c, job_id, *args, **kwargs)
        if not raced:
            # after the restore read both rows: the other one is re-scored, and is still lower than its new AI score
            other = "j2" if job_id == "j1" else "j1"
            raced.append(other)
            c.execute("UPDATE jobs SET relevance_score = 5, llm_relevance_score = 7 WHERE id = ?", (other,))

    monkeypatch.setattr(scoring_loop, "write_audit", racing)
    assert restore_llm_scores(conn) == 1
    [other] = raced
    assert _scores(conn, other) == (5, 7, "llm")
    assert _loop_audits(conn, other) == []


def test_upgrade_is_a_no_op_in_shadow_when_scores_equal_llm(conn, events):
    _seed_three_rejects(conn)
    for i in range(3):
        _job(conn, f"u{i}", company=f"Employer {i}")
    summary = run_shadow_pass(conn, _history(conn))
    assert summary.score_writes == 0
    assert _loop_audits(conn) == []
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE relevance_score != llm_relevance_score").fetchone()[0] == 0


def test_the_loop_never_touches_updated_at_or_stage_updated(conn, events):
    _seed_three_rejects(conn)
    _job(conn, "j1", updated_at="2026-11-01 00:00:00", stage_updated="2026-11-01 00:00:00")
    _on(conn)
    assert _scores(conn, "j1")[0] == 6
    assert conn.execute("SELECT updated_at, stage_updated FROM jobs WHERE id='j1'").fetchone() == (
        "2026-11-01 00:00:00",
        "2026-11-01 00:00:00",
    )
    restore_llm_scores(conn)
    assert conn.execute("SELECT updated_at, stage_updated FROM jobs WHERE id='j1'").fetchone() == (
        "2026-11-01 00:00:00",
        "2026-11-01 00:00:00",
    )


def test_relevance_equals_llm_plus_shadow_adjustment_after_an_on_pass(conn, events):
    _seed_three_rejects(conn)
    _job(conn, "j1")
    _job(conn, "j2", title="Charge Nurse", company="Lakeside Foods")
    _on(conn)
    for rel, llm, delta in conn.execute(
        "SELECT relevance_score, llm_relevance_score, shadow_adjustment FROM jobs WHERE stage='scored'"
    ):
        assert rel == llm + delta


def test_on_batches_commit_audits_with_the_scores(conn, events):
    _seed_three_rejects(conn)
    for i in range(250):
        _job(conn, f"b{i}", company=f"Employer {i}")
    summary = _on(conn)
    assert summary.score_writes == 250
    assert len(_loop_audits(conn)) == 250
    assert restore_llm_scores(conn) == 250


# --- outcomes (#1338) --------------------------------------------------------


def _widget_history(conn, profile_text=""):
    return load_history(conn, now=NOW, scopes=SCOPES, profile_text=profile_text)


def test_a_reject_v1_row_is_rewritten_once(conn, events):
    _job(conn, "j1", title="Widget Program Lead", company="Globex")
    run_shadow_pass(conn, _widget_history(conn))
    _, raw = _shadow(conn, "j1")
    stored = json.loads(raw)
    assert stored["v"] == LOOP_VERSION == "outcome-v2"
    stored["v"] = "reject-v1"
    conn.execute("UPDATE jobs SET shadow_evidence = ? WHERE id = 'j1'", (json.dumps(stored),))
    conn.commit()
    assert run_shadow_pass(conn, _widget_history(conn)).written == 1
    assert json.loads(_shadow(conn, "j1")[1])["v"] == "outcome-v2"
    assert run_shadow_pass(conn, _widget_history(conn)).written == 0


def test_a_new_interview_rewrites_the_row_though_the_delta_is_unchanged(conn, events):
    target = "Widget Program Lead\n"
    for i, company in enumerate(("Initech", "Vandelay", "Hooli", "Wonka")):
        _reject(conn, f"r{i}", company, title="Widget Program Lead")
    _job(conn, "a1", title="Widget Program Lead", company="Acme", stage="applied")
    conn.execute(
        "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_at, changed_by) "
        "VALUES ('a1', 'stage', 'scored', 'applied', '2026-11-20 09:00:00', 'system')"
    )
    _job(conn, "j1", title="Widget Program Lead", company="Globex")
    conn.commit()
    first = run_shadow_pass(conn, _widget_history(conn, target))
    assert first.written == 1
    delta, raw = _shadow(conn, "j1")
    assert delta == 0
    assert [nb["outcome"] for nb in json.loads(raw)["neighbors"] if nb["kind"] == "advance"] == [None]
    conn.execute(
        "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_at, changed_by) "
        "VALUES ('a1', 'stage', 'applied', 'interview', '2026-11-25 09:00:00', 'system')"
    )
    conn.execute("UPDATE jobs SET stage = 'interview' WHERE id = 'a1'")
    conn.commit()
    second = run_shadow_pass(conn, _widget_history(conn, target))
    assert second.written == 1
    delta, raw = _shadow(conn, "j1")
    assert delta == 0
    assert [nb["outcome"] for nb in json.loads(raw)["neighbors"] if nb["kind"] == "advance"] == ["interview"]
    assert run_shadow_pass(conn, _widget_history(conn, target)).written == 0


def test_the_pass_logs_how_many_outcome_records_it_read(conn, events):
    _job(conn, "i1", title="Widget Program Lead", company="Acme", stage="interview", scored_by="manual")
    conn.execute(
        "INSERT INTO audit_log (job_id, field_changed, old_value, new_value, changed_at, changed_by) "
        "VALUES ('i1', 'stage', 'applied', 'interview', '2026-11-25 09:00:00', 'system')"
    )
    conn.commit()
    run_shadow_pass(conn, _widget_history(conn))
    [done] = [e for e in events() if e["event"] == "shadow_pass_complete"]
    assert done["outcome_records"] == 1


# --- learned_adjustment_mode -------------------------------------------------


def test_mode_unset_is_shadow(monkeypatch):
    monkeypatch.delenv("FINDAJOB_LEARNED_ADJUSTMENT", raising=False)
    assert learned_adjustment_mode() == "shadow"


@pytest.mark.parametrize("value", ["", "shadow", " SHADOW "])
def test_mode_shadow_values(monkeypatch, value):
    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", value)
    assert learned_adjustment_mode() == "shadow"


@pytest.mark.parametrize("value", ["off", " Off "])
def test_mode_off(monkeypatch, value, events):
    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", value)
    assert learned_adjustment_mode() == "off"
    assert not [e for e in events() if e["event"] == "learned_adjustment_invalid"]


@pytest.mark.parametrize("value", ["on", " ON "])
def test_mode_on(monkeypatch, value, events):
    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", value)
    assert learned_adjustment_mode() == "on"
    assert not [e for e in events() if e["event"] == "learned_adjustment_invalid"]


@pytest.mark.parametrize("value", ["bogus"])
def test_mode_invalid_is_off_and_logged(monkeypatch, value, events):
    monkeypatch.setenv("FINDAJOB_LEARNED_ADJUSTMENT", value)
    assert learned_adjustment_mode() == "off"
    [ev] = [e for e in events() if e["event"] == "learned_adjustment_invalid"]
    assert ev["value"] == value


# --- read helpers ------------------------------------------------------------


def test_read_evidence():
    assert read_evidence(None) is None
    assert read_evidence("{oops") is None
    assert read_evidence('{"status": "would_lower"}') == {"status": "would_lower"}
    assert read_evidence("[1, 2]") is None


def _evidence(status, role_n=0, company_n=0, neighbors=()):
    return {
        "v": LOOP_VERSION,
        "status": status,
        "role": {"n": role_n},
        "company": {"n": company_n},
        "neighbors": [{"title": t, "company": c, "reason": r, "kind": k, "age_days": 3} for (t, c, r, k) in neighbors],
    }


def test_turned_down_summary_none_unless_would_lower():
    assert turned_down_summary(None) is None
    assert turned_down_summary(_evidence("below_threshold", role_n=2)) is None
    assert turned_down_summary(_evidence("no_history")) is None


def test_turned_down_summary_counts_and_examples():
    nbs = [
        ("Grant Writer", "Riverbend Clinic", "Skills Mismatch", "reject"),
        ("Grant Writer", "Copperline Utilities", "Skills Mismatch", "reject"),
        ("Data Analyst", "Northwind Analytics", None, "advance"),
        ("Grant Writer", "Maple Grove Schools", "Skills Mismatch", "reject"),
        ("Grant Writer", "Lakeside Foods", "Skills Mismatch", "reject"),
    ]
    got = turned_down_summary(_evidence("would_lower", role_n=4, company_n=1, neighbors=nbs))
    assert got == TurnedDown(
        count=5,
        examples=(
            ("Grant Writer", "Riverbend Clinic"),
            ("Grant Writer", "Copperline Utilities"),
            ("Grant Writer", "Maple Grove Schools"),
        ),
    )


def _stamp(conn, jid, evidence, created_at):
    conn.execute(
        "UPDATE jobs SET shadow_evidence = ?, created_at = ? WHERE id = ?",
        (json.dumps(evidence) if evidence is not None else None, created_at, jid),
    )
    conn.commit()


def _fmt(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def test_weekly_summary_counts_recent_would_lower_and_top_reason(conn):
    recent = _fmt(NOW - timedelta(days=2))
    old = _fmt(NOW - timedelta(days=10))
    skills = [("Grant Writer", "Riverbend Clinic", "Skills Mismatch", "reject")] * 2
    fit = [("Grant Writer", "Copperline Utilities", "Not relevant", "reject")]
    for jid in ("w1", "w2", "w3", "w4", "w5", "w6"):
        _job(conn, jid)
    _stamp(conn, "w1", _evidence("would_lower", 3, 0, skills), recent)
    _stamp(conn, "w2", _evidence("would_lower", 3, 0, skills + fit), recent)
    _stamp(conn, "w3", _evidence("would_lower", 3, 0, fit), recent)
    _stamp(conn, "w4", _evidence("would_lower", 3, 0, skills), old)  # too old
    _stamp(conn, "w5", _evidence("below_threshold", 2, 0, skills), recent)  # not would_lower
    _stamp(conn, "w6", None, recent)  # no evidence
    # w1 -> Skills Mismatch, w2 -> Skills Mismatch (2 vs 1), w3 -> Not relevant
    assert weekly_summary(conn, now=NOW) == WeeklySummary(count=3, top_reason="Skills Mismatch")


def test_weekly_summary_ties_break_alphabetically(conn):
    recent = _fmt(NOW - timedelta(days=1))
    _job(conn, "t1")
    _job(conn, "t2")
    _stamp(conn, "t1", _evidence("would_lower", 3, 0, [("Grant Writer", "A", "Skills Mismatch", "reject")]), recent)
    _stamp(conn, "t2", _evidence("would_lower", 3, 0, [("Grant Writer", "B", "Not relevant", "reject")]), recent)
    assert weekly_summary(conn, now=NOW) == WeeklySummary(count=2, top_reason="Not relevant")


def test_weekly_summary_none_when_nothing_qualifies(conn):
    assert weekly_summary(conn, now=NOW) is None
    _job(conn, "n1")
    _stamp(conn, "n1", _evidence("below_threshold", 2), _fmt(NOW - timedelta(days=1)))
    assert weekly_summary(conn, now=NOW) is None


def test_weekly_summary_tie_within_a_row_picks_alphabetically_first(conn):
    recent = _fmt(NOW - timedelta(days=1))
    _job(conn, "u1")
    both = [
        ("Grant Writer", "Riverbend Clinic", "Skills Mismatch", "reject"),
        ("Grant Writer", "Copperline Utilities", "Not relevant", "reject"),
    ]
    _stamp(conn, "u1", _evidence("would_lower", 3, 0, both), recent)
    assert weekly_summary(conn, now=NOW) == WeeklySummary(count=1, top_reason="Not relevant")
