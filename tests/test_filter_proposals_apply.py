import json
import sqlite3

import pytest

from findajob import config_loader, filter_proposals
from findajob.db.migrate import apply_pending


@pytest.fixture
def conn(tmp_path, monkeypatch):
    c = sqlite3.connect(tmp_path / "p.db")
    c.row_factory = sqlite3.Row
    apply_pending(c)
    c.commit()
    monkeypatch.setattr(config_loader, "_RULES_PATH", tmp_path / "prefilter_rules.yaml")
    config_loader._reset_cache()
    yield c
    config_loader._reset_cache()
    c.close()


def _seed_proposal(c, pattern=r"\bfleet\s+readiness\b"):
    cur = c.execute(
        "INSERT INTO filter_proposals (pattern, pattern_norm, category, status) VALUES (?, ?, 'auto_added', 'pending')",
        (pattern, pattern),
    )
    c.commit()
    return cur.lastrowid


def _seed_job(c, jid, title, score, scored_by="llm", stage="scored"):
    c.execute(
        "INSERT INTO jobs (id, fingerprint, url, source, title, company, relevance_score, scored_by, stage) "
        "VALUES (?, ?, ?, 'test', ?, 'Acme', ?, ?, ?)",
        (jid, f"fp-{jid}", f"http://x/{jid}", title, score, scored_by, stage),
    )
    c.commit()


def test_apply_low_score_match_applies_without_confirm(conn):
    pid = _seed_proposal(conn)
    _seed_job(conn, "j1", "Fleet Readiness Manager", 5)

    result = filter_proposals.apply_proposal(conn, pid, r"\bfleet\s+readiness\b")
    assert result["result"] == "applied"

    job = conn.execute("SELECT relevance_score, scored_by, stage FROM jobs WHERE id='j1'").fetchone()
    assert job["relevance_score"] == 1
    assert job["scored_by"] == "prefilter_stage1"
    assert job["stage"] == "scored"

    prop = conn.execute(
        "SELECT status, affected_jobs, config_change_id FROM filter_proposals WHERE id=?", (pid,)
    ).fetchone()
    assert prop["status"] == "applied"
    affected = json.loads(prop["affected_jobs"])
    assert affected[0]["job_id"] == "j1" and affected[0]["old_score"] == 5
    assert prop["config_change_id"] is not None
    cc = conn.execute("SELECT changed_by, lever FROM config_changes WHERE id=?", (prop["config_change_id"],)).fetchone()
    assert cc["changed_by"] == "auto_tuner" and cc["lever"] == "prefilter_rules"
    assert conn.execute("SELECT COUNT(*) FROM feedback_log").fetchone()[0] == 0


def test_apply_needs_confirm_on_danger_then_force(conn):
    pid = _seed_proposal(conn)
    _seed_job(conn, "j1", "Fleet Readiness Director", 8)

    res = filter_proposals.apply_proposal(conn, pid, r"\bfleet\s+readiness\b")
    assert res["result"] == "needs_confirm" and res["danger_count"] == 1
    assert conn.execute("SELECT status FROM filter_proposals WHERE id=?", (pid,)).fetchone()["status"] == "pending"
    assert conn.execute("SELECT relevance_score FROM jobs WHERE id='j1'").fetchone()["relevance_score"] == 8

    res2 = filter_proposals.apply_proposal(conn, pid, r"\bfleet\s+readiness\b", force=True)
    assert res2["result"] == "applied"
    assert conn.execute("SELECT relevance_score FROM jobs WHERE id='j1'").fetchone()["relevance_score"] == 1


def test_apply_is_idempotent_on_non_pending(conn):
    pid = _seed_proposal(conn)
    filter_proposals.apply_proposal(conn, pid, r"\bfleet\s+readiness\b", force=True)
    assert filter_proposals.apply_proposal(conn, pid, r"\bfleet\s+readiness\b", force=True)["result"] == "noop"


def test_skip_marks_skipped(conn):
    pid = _seed_proposal(conn)
    assert filter_proposals.skip_proposal(conn, pid) is True
    assert conn.execute("SELECT status FROM filter_proposals WHERE id=?", (pid,)).fetchone()["status"] == "skipped"


def test_revert_restores_scores_and_removes_rule(conn):
    pid = _seed_proposal(conn)
    _seed_job(conn, "j1", "Fleet Readiness Manager", 8)
    filter_proposals.apply_proposal(conn, pid, r"\bfleet\s+readiness\b", force=True)

    assert filter_proposals.revert_proposal(conn, pid) is True
    job = conn.execute("SELECT relevance_score, scored_by FROM jobs WHERE id='j1'").fetchone()
    assert job["relevance_score"] == 8 and job["scored_by"] == "llm"
    assert conn.execute("SELECT status FROM filter_proposals WHERE id=?", (pid,)).fetchone()["status"] == "reverted"
    config_loader._reset_cache()
    reject_re, _ = config_loader.load_hard_reject_rules()
    assert not reject_re.search("Fleet Readiness Manager")


def test_rule_leaves_a_job_waiting_in_check_alone(conn):
    pid = _seed_proposal(conn)
    conn.execute(
        "INSERT INTO jobs "
        "(id, fingerprint, url, source, title, company, relevance_score, scored_by, score_status, stage) "
        "VALUES ('jm','fpm','http://x/m','test','Fleet Readiness Manager',"
        "'Acme',9,'llm','manual_review','manual_review')"
    )
    conn.commit()
    # A score-9 job in Check is not a danger and is not re-scored.
    res = filter_proposals.apply_proposal(conn, pid, r"\bfleet\s+readiness\b")
    assert res == {"result": "applied", "affected": 0}
    row = conn.execute("SELECT relevance_score, scored_by, score_status, stage FROM jobs WHERE id='jm'").fetchone()
    assert tuple(row) == (9, "llm", "manual_review", "manual_review")
    filter_proposals.revert_proposal(conn, pid)
    row = conn.execute("SELECT relevance_score, scored_by, score_status, stage FROM jobs WHERE id='jm'").fetchone()
    assert tuple(row) == (9, "llm", "manual_review", "manual_review")


def test_revert_removes_edited_pattern(conn):
    """Operator edits the regex before applying; revert must remove the EDITED rule,
    not the originally-seeded one. Regression for the apply/revert pattern divergence."""
    pid = _seed_proposal(conn, r"\bfleet\b")  # original mined pattern
    _seed_job(conn, "j1", "Fleet Readiness Manager", 5)  # score 5 → no danger, applies directly
    # Operator narrows the regex, then applies the EDITED pattern.
    filter_proposals.apply_proposal(conn, pid, r"\bfleet\s+readiness\b", force=True)
    config_loader._reset_cache()
    reject_re, _ = config_loader.load_hard_reject_rules()
    assert reject_re.search("Fleet Readiness Manager"), "edited rule should be live after apply"
    # Revert must remove the EDITED rule.
    assert filter_proposals.revert_proposal(conn, pid) is True
    config_loader._reset_cache()
    reject_re2, _ = config_loader.load_hard_reject_rules()
    assert not reject_re2.search("Fleet Readiness Manager"), "revert must remove the live (edited) rule"


def _seed_lowered(c, jid, title, llm, live, scored_by="llm"):
    _seed_job(c, jid, title, live, scored_by=scored_by)
    c.execute("UPDATE jobs SET llm_relevance_score=? WHERE id=?", (llm, jid))
    c.commit()


def test_danger_counts_lowered_job_by_base_score(conn):
    pid = _seed_proposal(conn)
    _seed_lowered(conn, "j1", "Fleet Readiness Director", 8, 6)

    res = filter_proposals.apply_proposal(conn, pid, r"\bfleet\s+readiness\b")
    assert res["result"] == "needs_confirm" and res["danger_count"] == 1
    assert res["danger_sample"][0]["score"] == 8

    res2 = filter_proposals.apply_proposal(conn, pid, r"\bfleet\s+readiness\b", force=True)
    assert res2["result"] == "applied"
    prop = conn.execute("SELECT affected_jobs FROM filter_proposals WHERE id=?", (pid,)).fetchone()
    assert json.loads(prop["affected_jobs"])[0]["old_score"] == 6  # revert keeps the live score


def test_danger_ignores_stale_llm_score_on_prefilter_row(conn):
    pid = _seed_proposal(conn)
    _seed_lowered(conn, "j1", "Fleet Readiness Director", 8, 1, scored_by="prefilter_stage1")

    res = filter_proposals.apply_proposal(conn, pid, r"\bfleet\s+readiness\b")
    assert res["result"] == "applied"


def test_preview_sample_shows_base_score(conn):
    _seed_lowered(conn, "j1", "Fleet Readiness Director", 8, 6)
    jobs = filter_proposals._active_jobs(conn)
    count, danger, sample = filter_proposals._preview(r"fleet readiness", jobs)
    assert (count, danger) == (1, 1)
    assert sample[0]["score"] == 8


def test_apply_writes_nothing_when_the_rule_was_skipped_in_another_tab_meanwhile(conn, tmp_path, monkeypatch):
    """#1559: Hide them reads pending, a Skip elsewhere commits, then Hide them must not apply the rule."""
    pid = _seed_proposal(conn)
    _seed_job(conn, "j1", "Fleet Readiness Manager", 5)
    real_active = filter_proposals._active_jobs

    def skip_elsewhere_then_read(c):
        other = sqlite3.connect(tmp_path / "p.db")
        other.execute("UPDATE filter_proposals SET status='skipped' WHERE id=?", (pid,))
        other.commit()
        other.close()
        return real_active(c)

    monkeypatch.setattr(filter_proposals, "_active_jobs", skip_elsewhere_then_read)
    assert filter_proposals.apply_proposal(conn, pid, r"\bfleet\s+readiness\b")["result"] == "noop"
    assert conn.execute("SELECT status FROM filter_proposals WHERE id=?", (pid,)).fetchone()["status"] == "skipped"
    assert conn.execute("SELECT relevance_score FROM jobs WHERE id='j1'").fetchone()["relevance_score"] == 5
    assert conn.execute("SELECT COUNT(*) FROM config_changes").fetchone()[0] == 0
    rules = tmp_path / "prefilter_rules.yaml"
    assert not rules.exists() or "fleet" not in rules.read_text()


def test_skip_leaves_a_rule_applied_in_another_tab_meanwhile(conn, tmp_path, monkeypatch):
    """#1559: Skip reads pending, a Hide them elsewhere commits, then Skip must not overwrite applied."""
    pid = _seed_proposal(conn)
    real_load = filter_proposals._load_pending

    def read_then_apply_elsewhere(c, proposal_id):
        row = real_load(c, proposal_id)
        other = sqlite3.connect(tmp_path / "p.db")
        other.execute("UPDATE filter_proposals SET status='applied' WHERE id=?", (pid,))
        other.commit()
        other.close()
        return row

    monkeypatch.setattr(filter_proposals, "_load_pending", read_then_apply_elsewhere)
    assert filter_proposals.skip_proposal(conn, pid) is False
    assert conn.execute("SELECT status FROM filter_proposals WHERE id=?", (pid,)).fetchone()["status"] == "applied"
