"""The restore after a title rule is removed (#1474): checked good matches come back at no cost."""

from __future__ import annotations

import json
import sqlite3
import typing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from findajob import (
    config_loader,
    filter_proposals,
    location_gate,
    paths,
    scorer_prefilter,
    title_rule_audit,
    user_rules,
)
from tests.job_page_seed import make_base
from tests.title_rule_seed import seed_check, seed_decision

SHIFT = r"\bshift\s+supervisor\b"
AUTO = r"\bfront\s+desk\b"
SPAM = r"\bwork\s+from\s+home\b"
MINE = ("operator_added", SHIFT)
NOW = datetime.now(UTC)
GOOD: dict[str, object] = {
    "relevance_score": 8,
    "interview_likelihood": 7,
    "strengths_alignment": "Ran shipping for two sites.",
    "industry_sector": "",
    "comp_estimate": "",
    "ai_notes": "Looks right",
    "score_status": "scored",
    "score_flag_reason": "",
    "remote_status": "Unknown",
    "scored_by": "llm",
    "company_tier": "unknown",
}


@pytest.fixture()
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(paths, "BASE", str(tmp_path))
    monkeypatch.setattr(config_loader, "_RULES_PATH", tmp_path / "config" / "prefilter_rules.yaml")
    monkeypatch.setattr(config_loader, "_EXCLUDED_EMPLOYERS_PATH", tmp_path / "excluded_employers.yaml")
    config_loader._reset_cache()
    root = make_base(tmp_path, monkeypatch)
    return root


@pytest.fixture()
def conn(base: Path) -> typing.Iterator[sqlite3.Connection]:
    c = sqlite3.connect(base / "pipeline.db")
    c.row_factory = sqlite3.Row
    yield c
    c.close()
    config_loader._reset_cache()


def write_rules(base: Path, text: str) -> Path:
    path = base / "config" / "prefilter_rules.yaml"
    path.write_text(text)
    config_loader._reset_cache()
    return path


def seed_reject(
    conn: sqlite3.Connection,
    job_id: str,
    *,
    title: str = "Night Shift Supervisor",
    stage: str = "scored",
    archived_at: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO jobs (id, fingerprint, url, source, title, company, location, raw_jd_text, stage, "
        "relevance_score, scored_by, ai_notes, archived_at) "
        "VALUES (?, ?, ?, 'test', ?, 'Example Corp', 'Springfield', ?, ?, 1, 'prefilter_stage1', ?, ?)",
        (
            job_id,
            f"fp-{job_id}",
            f"https://jobs.example.test/{job_id}",
            title,
            "Coordinate weekly deliveries across two warehouses and keep the floor staffed each night.",
            stage,
            scorer_prefilter.TITLE_REJECT_NOTE_PREFIX + " a rule",
            archived_at,
        ),
    )
    conn.commit()


def applied_proposal(conn: sqlite3.Connection, pattern: str) -> int:
    cur = conn.execute(
        "INSERT INTO filter_proposals (pattern, pattern_norm, category, status) VALUES (?, ?, 'auto_added', 'applied')",
        (pattern, pattern),
    )
    conn.commit()
    assert cur.lastrowid is not None
    return cur.lastrowid


def decisions(conn: sqlite3.Connection) -> list[tuple[str, str, str]]:
    return [
        (r[0], r[1], r[2])
        for r in conn.execute("SELECT category, pattern, decision FROM title_rule_decisions ORDER BY id")
    ]


def changes(base: Path) -> list[sqlite3.Row]:
    c = sqlite3.connect(base / "pipeline.db")
    c.row_factory = sqlite3.Row
    try:
        return c.execute("SELECT lever, changed_by, change_summary FROM config_changes ORDER BY id").fetchall()
    finally:
        c.close()


def job(conn: sqlite3.Connection, job_id: str) -> tuple[object, ...]:
    row = conn.execute(
        "SELECT relevance_score, llm_relevance_score, scored_by, ai_notes, stage FROM jobs WHERE id = ?", (job_id,)
    ).fetchone()
    return tuple(row)


RULES = f"hard_rejects:\n  operator_added:\n    - '{SHIFT}'\n"


def removed(
    conn: sqlite3.Connection, category: str = "operator_added", pattern: str = SHIFT
) -> user_rules.TitleRuleRemoval:
    return user_rules.request_remove_title_rule(conn, user_rules.rule_id(category, pattern))


def test_restore_writes_the_stored_answer_and_counts_it(conn, base):
    write_rules(base, RULES)
    seed_reject(conn, "j1")
    seed_check(conn, "j1", MINE, 8, NOW - timedelta(days=1), result=GOOD)
    result = user_rules.request_remove_title_rule(conn, user_rules.rule_id(*MINE))
    assert result == user_rules.TitleRuleRemoval("done", 1)
    assert job(conn, "j1") == (8, 8, "llm", "Looks right", "scored")
    assert [
        tuple(r) for r in conn.execute("SELECT field_changed, old_value, new_value, changed_by FROM audit_log")
    ] == [("relevance_score", "1", "8", "title_rule_restore")]
    assert conn.execute("SELECT COUNT(*) FROM feedback_log").fetchone()[0] == 0


@pytest.mark.parametrize(("others", "back"), [("New York, NY", 1), ("Paris, France", 0), (None, 0)])
def test_restore_looks_at_every_place(conn, base, monkeypatch, others, back):
    """#1637: a job whose first place is outside the list comes back when another place fits."""
    listed = base / "config" / "target_locations.txt"
    listed.write_text("New York, NY\n")
    monkeypatch.setattr(location_gate, "_TARGET_LOCATIONS_PATH", listed)
    monkeypatch.delenv("FINDAJOB_LOCATION_GATE", raising=False)
    write_rules(base, RULES)
    seed_reject(conn, "j1")
    conn.execute("UPDATE jobs SET location = 'London, UK', other_locations = ?", (others,))
    conn.commit()
    seed_check(conn, "j1", MINE, 8, NOW - timedelta(days=1), result=GOOD)
    result = user_rules.request_remove_title_rule(conn, user_rules.rule_id(*MINE))
    assert result == user_rules.TitleRuleRemoval("done", back)


def test_restore_skips_a_job_the_user_acted_on(conn, base):
    write_rules(base, RULES)
    seed_reject(conn, "j1", stage="rejected")
    seed_check(conn, "j1", MINE, 8, NOW - timedelta(days=1), result=GOOD)
    assert removed(conn) == user_rules.TitleRuleRemoval("done", 0)
    assert job(conn, "j1")[:3] == (1, None, "prefilter_stage1")
    assert conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 0


def test_restore_skips_a_check_below_the_floor(conn, base):
    write_rules(base, RULES)
    seed_reject(conn, "j1")
    low = title_rule_audit.DASHBOARD_SCORE_MIN - 1
    seed_check(conn, "j1", MINE, low, NOW - timedelta(days=1), result={**GOOD, "relevance_score": low})
    assert removed(conn).restored == 0
    assert job(conn, "j1")[:3] == (1, None, "prefilter_stage1")


def test_restore_skips_checks_older_than_the_latest_decision(conn, base):
    write_rules(base, RULES)
    seed_reject(conn, "j1")
    seed_check(conn, "j1", MINE, 8, NOW - timedelta(days=2), result=GOOD)
    seed_decision(conn, MINE, "kept", NOW - timedelta(days=1))
    assert removed(conn).restored == 0
    assert job(conn, "j1")[:3] == (1, None, "prefilter_stage1")


def test_the_window_does_not_limit_the_restore(conn, base):
    write_rules(base, RULES)
    seed_reject(conn, "j1")
    seed_check(conn, "j1", MINE, 8, NOW - timedelta(days=title_rule_audit.WINDOW_DAYS + 30), result=GOOD)
    assert removed(conn).restored == 1


def test_a_copy_in_another_category_keeps_the_job_hidden(conn, base):
    write_rules(base, f"hard_rejects:\n  spam:\n    - '{SHIFT}'\n  operator_added:\n    - '{SHIFT}'\n")
    seed_reject(conn, "j1")
    seed_check(conn, "j1", MINE, 8, NOW - timedelta(days=1), result=GOOD)
    assert removed(conn) == user_rules.TitleRuleRemoval("done", 0)
    assert job(conn, "j1")[:3] == (1, None, "prefilter_stage1")
    assert decisions(conn) == [("operator_added", SHIFT, "removed")]


def test_an_employer_excluded_since_the_check_keeps_it_hidden(conn, base):
    write_rules(base, RULES)
    seed_reject(conn, "j1")
    seed_check(conn, "j1", MINE, 8, NOW - timedelta(days=1), result=GOOD)
    (base / "excluded_employers.yaml").write_text('exact:\n  - "Example Corp"\n')
    assert removed(conn).restored == 0
    assert job(conn, "j1")[:3] == (1, None, "prefilter_stage1")


def test_a_job_checked_twice_takes_the_latest_answer_once(conn, base):
    write_rules(base, RULES)
    seed_reject(conn, "j1")
    seed_check(conn, "j1", MINE, 7, NOW - timedelta(days=2), result={**GOOD, "relevance_score": 7})
    seed_check(conn, "j1", MINE, 9, NOW - timedelta(days=1), result={**GOOD, "relevance_score": 9})
    assert removed(conn).restored == 1
    assert job(conn, "j1")[0] == 9
    assert conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 1


def test_an_archived_job_is_restored_but_not_counted(conn, base):
    write_rules(base, RULES)
    seed_reject(conn, "j1", archived_at="2026-12-01T00:00:00+00:00")
    seed_check(conn, "j1", MINE, 8, NOW - timedelta(days=1), result=GOOD)
    assert removed(conn) == user_rules.TitleRuleRemoval("done", 0)
    assert job(conn, "j1")[0] == 8


def test_the_removed_row_is_written_after_the_read(conn, base):
    write_rules(base, RULES)
    seed_reject(conn, "j1")
    seed_check(conn, "j1", MINE, 8, NOW - timedelta(days=1), result=GOOD)
    assert removed(conn).restored == 1
    assert decisions(conn) == [("operator_added", SHIFT, "removed")]
    assert job(conn, "j1")[0] == 8
    # The decision is newer than the check, so nothing is pending for the rule any more.
    assert title_rule_audit.pending_good_counts(conn) == {}


def test_the_suggested_rule_revert_restores_too(conn, base):
    write_rules(base, f"hard_rejects:\n  auto_added:\n    - '{AUTO}'\n")
    pid = applied_proposal(conn, AUTO)
    seed_reject(conn, "j2", title="Front Desk Lead")
    seed_check(conn, "j2", ("auto_added", AUTO), 9, NOW - timedelta(days=1), result={**GOOD, "relevance_score": 9})
    assert filter_proposals.revert_proposal(conn, pid) is True
    assert conn.execute("SELECT relevance_score FROM jobs WHERE id='j2'").fetchone()[0] == 9
    assert decisions(conn) == [("auto_added", AUTO, "removed")]


def test_revert_proposal_count_is_none_when_not_applied(conn, base):
    write_rules(base, f"hard_rejects:\n  auto_added:\n    - '{AUTO}'\n")
    pid = applied_proposal(conn, AUTO)
    conn.execute("UPDATE filter_proposals SET status='pending' WHERE id=?", (pid,))
    conn.commit()
    assert filter_proposals.revert_proposal_count(conn, pid) is None
    assert filter_proposals.revert_proposal(conn, pid) is False


def test_a_failed_restore_still_answers_done_and_rolls_back(conn, base, monkeypatch):
    path = write_rules(base, RULES)
    seed_reject(conn, "j1")
    seed_check(conn, "j1", MINE, 8, NOW - timedelta(days=1), result=GOOD)

    def boom(*_a: object, **_kw: object) -> typing.NoReturn:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(title_rule_audit, "write_audit", boom)  # runs after write_score has written the job
    assert removed(conn) == user_rules.TitleRuleRemoval("done", 0)
    assert SHIFT not in path.read_text()
    assert job(conn, "j1")[:3] == (1, None, "prefilter_stage1")
    assert decisions(conn) == []
    assert [r["changed_by"] for r in changes(base)] == ["user_rule_undo"]
    assert "title_rule_restore_failed" in (base / "events.jsonl").read_text()
    assert not conn.in_transaction


def test_the_rules_cache_is_reset_before_the_recheck(conn, base):
    write_rules(base, RULES)
    seed_reject(conn, "j1")
    seed_check(conn, "j1", MINE, 8, NOW - timedelta(days=1), result=GOOD)
    primed, _ = scorer_prefilter.prefilter_score("Night Shift Supervisor", "Example Corp", True, location="Springfield")
    assert primed is not None  # the rule is cached as hiding this title
    assert removed(conn).restored == 1


def test_the_latest_answer_wins_and_a_low_one_blocks_the_restore(conn, base):
    write_rules(base, RULES)
    seed_reject(conn, "j1")
    seed_check(conn, "j1", MINE, 9, NOW - timedelta(days=2), result={**GOOD, "relevance_score": 9})
    seed_check(conn, "j1", MINE, 3, NOW - timedelta(days=1), result={**GOOD, "relevance_score": 3})
    assert title_rule_audit.pending_good_counts(conn) == {}
    assert removed(conn) == user_rules.TitleRuleRemoval("done", 0)
    assert job(conn, "j1")[:3] == (1, None, "prefilter_stage1")


def _break_exclusions(base):
    (base / "excluded_employers.yaml").write_text("exact: 5\n")
    config_loader._reset_cache()


def test_an_unreadable_exclusions_file_keeps_the_job_hidden_but_records_the_removal(conn, base):
    path = write_rules(base, RULES)
    seed_reject(conn, "j1")
    seed_check(conn, "j1", MINE, 8, NOW - timedelta(days=1), result=GOOD)
    _break_exclusions(base)
    assert removed(conn) == user_rules.TitleRuleRemoval("done", 0)
    assert SHIFT not in path.read_text()
    assert job(conn, "j1")[:3] == (1, None, "prefilter_stage1")
    assert decisions(conn) == [("operator_added", SHIFT, "removed")]
    assert [r["changed_by"] for r in changes(base)] == ["user_rule_undo"]
    assert "title_rule_restore_unverified" in (base / "events.jsonl").read_text()
    assert not conn.in_transaction


def test_the_suggested_rule_revert_survives_an_unreadable_exclusions_file(conn, base):
    path = write_rules(base, f"hard_rejects:\n  auto_added:\n    - '{AUTO}'\n")
    pid = applied_proposal(conn, AUTO)
    seed_reject(conn, "j2", title="Front Desk Lead")
    seed_check(conn, "j2", ("auto_added", AUTO), 9, NOW - timedelta(days=1), result={**GOOD, "relevance_score": 9})
    _break_exclusions(base)
    assert filter_proposals.revert_proposal_count(conn, pid) == 0
    assert AUTO not in path.read_text()
    assert conn.execute("SELECT status FROM filter_proposals WHERE id=?", (pid,)).fetchone()[0] == "reverted"
    assert [r["changed_by"] for r in changes(base)] == ["auto_tuner_revert"]
    assert decisions(conn) == [("auto_added", AUTO, "removed")]
    assert not conn.in_transaction


BROKEN_EXCEPTIONS = "rule_exceptions:\n  - category: 'auto_added'\n"


@pytest.mark.parametrize("extra", [BROKEN_EXCEPTIONS, "context_suppressors: 5\n", "x: [\n"])
def test_a_revert_that_cannot_read_the_rules_changes_nothing(conn, base, extra):
    path = write_rules(base, f"hard_rejects:\n  auto_added:\n    - '{AUTO}'\n{extra}")
    before = path.read_bytes()
    pid = applied_proposal(conn, AUTO)
    seed_reject(conn, "j2", title="Front Desk Lead")
    affected = [{"job_id": "j2", "old_score": 6, "old_scored_by": "llm", "old_score_status": "scored"}]
    conn.execute("UPDATE filter_proposals SET affected_jobs = ? WHERE id = ?", (json.dumps(affected), pid))
    conn.commit()
    with pytest.raises(config_loader.ConfigError):
        filter_proposals.revert_proposal_count(conn, pid)
    assert not conn.in_transaction
    assert conn.execute("SELECT status FROM filter_proposals WHERE id=?", (pid,)).fetchone()[0] == "applied"
    assert job(conn, "j2")[:3] == (1, None, "prefilter_stage1")
    assert path.read_bytes() == before and changes(base) == []
    # The removal gate does not say the rule is gone: it may still be there.
    assert user_rules.request_remove_title_rule(conn, user_rules.rule_id("auto_added", AUTO)).status == "not_saved"
    assert not conn.in_transaction and path.read_bytes() == before


@pytest.mark.parametrize("text", [None, "hard_rejects:\n  spam:\n    - 'zzz'\n"])
def test_a_revert_goes_on_when_the_rule_was_already_removed_by_hand(conn, base, text):
    path = write_rules(base, text or "")
    if text is None:
        path.unlink()
    pid = applied_proposal(conn, AUTO)
    assert filter_proposals.revert_proposal_count(conn, pid) == 0
    assert conn.execute("SELECT status FROM filter_proposals WHERE id=?", (pid,)).fetchone()[0] == "reverted"


def test_a_held_write_lock_stops_the_gate_before_the_file_changes(base):
    path = write_rules(base, RULES)
    gate = sqlite3.connect(base / "pipeline.db", timeout=0.1)
    holder = sqlite3.connect(base / "pipeline.db")
    holder.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(sqlite3.OperationalError):
            user_rules.request_remove_title_rule(gate, user_rules.rule_id(*MINE))
    finally:
        holder.rollback()
        holder.close()
    assert SHIFT in path.read_text()
    assert gate.execute("SELECT COUNT(*) FROM title_rule_decisions").fetchone()[0] == 0
    gate.close()


def test_a_held_write_lock_stops_the_revert_before_the_file_changes(base):
    path = write_rules(base, f"hard_rejects:\n  auto_added:\n    - '{AUTO}'\n")
    gate = sqlite3.connect(base / "pipeline.db", timeout=0.1)
    pid = applied_proposal(gate, AUTO)
    holder = sqlite3.connect(base / "pipeline.db")
    holder.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(sqlite3.OperationalError):
            filter_proposals.revert_proposal_count(gate, pid)
    finally:
        holder.rollback()
        holder.close()
    assert AUTO in path.read_text()
    assert gate.execute("SELECT status FROM filter_proposals WHERE id=?", (pid,)).fetchone()[0] == "applied"
    gate.close()


def test_no_gate_path_leaves_a_transaction_open(conn, base):
    write_rules(base, f"hard_rejects:\n  operator_added:\n    - '{SHIFT}'\n  auto_added:\n    - '{AUTO}'\n")
    rid = user_rules.rule_id(*MINE)
    assert user_rules.request_remove_title_rule(conn, rid).status == "done"
    assert not conn.in_transaction
    assert user_rules.request_remove_title_rule(conn, rid).status == "gone"
    assert not conn.in_transaction
    pid = applied_proposal(conn, AUTO)
    assert user_rules.request_remove_title_rule(conn, user_rules.rule_id("auto_added", AUTO)).status == "done"
    assert not conn.in_transaction
    assert filter_proposals.revert_proposal_count(conn, pid) is None  # already reverted
    assert not conn.in_transaction
    assert filter_proposals.revert_proposal_count(conn, 99999) is None
    assert not conn.in_transaction


def test_pending_good_counts_matches_what_would_come_back(conn, base):
    write_rules(base, RULES)
    seed_reject(conn, "ok")
    seed_reject(conn, "acted", stage="rejected")
    seed_reject(conn, "old", archived_at="2026-12-01T00:00:00+00:00")
    for jid in ("ok", "acted", "old"):
        seed_check(conn, jid, MINE, 8, NOW - timedelta(days=1), result=GOOD)
    assert title_rule_audit.pending_good_counts(conn) == {MINE: 1}
    assert removed(conn).restored == 1
