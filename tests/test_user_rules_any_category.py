"""The removal gate across every rule category (#1474)."""

from __future__ import annotations

import sqlite3
import typing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from findajob import config_loader, paths, scorer_prefilter, user_rules
from tests.job_page_seed import make_base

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


RULES = f"""hard_rejects:
  spam:
    - '{SPAM}'
  auto_added:
    - '{AUTO}'
  operator_added:
    - '{SHIFT}'
"""


@pytest.fixture()
def rules(base: Path) -> Path:
    return write_rules(base, RULES)


def test_operator_added_ids_are_unchanged(rules):
    mine = {r.pattern: r.id for r in user_rules.title_rules()}
    assert {r.pattern: r.id for r in user_rules.all_title_rules() if r.category == "operator_added"} == mine


def test_all_title_rules_lists_every_category_in_file_order(rules):
    assert [(r.category, r.pattern) for r in user_rules.all_title_rules()] == [
        ("spam", SPAM),
        ("auto_added", AUTO),
        ("operator_added", SHIFT),
    ]


def test_a_setup_rule_is_removed_by_its_category_id(base, rules, conn):
    result = user_rules.request_remove_title_rule(conn, user_rules.rule_id("spam", SPAM))
    assert result == user_rules.TitleRuleRemoval("done", 0)
    assert SPAM not in rules.read_text()
    assert [(x["changed_by"], x["change_summary"]) for x in changes(base)] == [
        ("user_rule_undo", f"removed a spam title rule: {SPAM}")
    ]
    assert decisions(conn) == [("spam", SPAM, "removed")]


def test_an_auto_added_rule_with_a_proposal_goes_through_revert(base, rules, conn):
    pid = applied_proposal(conn, AUTO)
    assert user_rules.request_remove_title_rule(conn, user_rules.rule_id("auto_added", AUTO)).status == "done"
    assert conn.execute("SELECT status FROM filter_proposals WHERE id=?", (pid,)).fetchone()[0] == "reverted"
    assert [x["changed_by"] for x in changes(base)] == ["auto_tuner_revert"]
    assert AUTO not in rules.read_text()


def test_an_auto_added_rule_without_a_proposal_is_removed_directly(base, rules, conn):
    result = user_rules.request_remove_title_rule(conn, user_rules.rule_id("auto_added", AUTO))
    assert result.status == "done"
    assert AUTO not in rules.read_text()
    assert [(x["changed_by"], x["change_summary"]) for x in changes(base)] == [
        ("user_rule_undo", f"removed a auto_added title rule: {AUTO}")
    ]


def test_the_pattern_only_hash_does_not_remove_a_setup_rule(base, rules, conn):
    assert user_rules.request_remove_title_rule(conn, user_rules._rule_id(SPAM)).status == "gone"
    assert SPAM in rules.read_text()


def test_keep_records_a_decision_and_a_gone_id_is_gone(conn, rules):
    assert user_rules.request_keep_title_rule(conn, user_rules.rule_id("spam", SPAM)) == "done"
    assert decisions(conn) == [("spam", SPAM, "kept")]
    assert user_rules.request_keep_title_rule(conn, "0123456789abcdef") == "gone"
    assert decisions(conn) == [("spam", SPAM, "kept")]


def test_a_removal_that_found_the_rule_gone_records_nothing(base, rules, conn):
    rid = user_rules.rule_id("spam", SPAM)
    assert user_rules.request_remove_title_rule(conn, rid).status == "done"
    assert user_rules.request_remove_title_rule(conn, rid).status == "gone"
    assert len(changes(base)) == 1


def test_ids_do_not_collide_across_a_newline_in_a_category_or_pattern():
    assert user_rules.rule_id("operator_added", "spam\nzzz") != user_rules.rule_id("spam", "zzz")
    assert user_rules.rule_id("a", "b:c") != user_rules.rule_id("a:b", "c")
