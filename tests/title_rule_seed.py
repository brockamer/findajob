"""Seeding helpers for the title-rule audit tests (#1474). A plain helper module."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml

from findajob import config_loader, scorer_prefilter
from findajob.title_rule_audit import Decision, Rule, stamp
from tests.job_page_seed import _connect, seed_job

CATEGORY = "operator_added"


def seed_check(
    conn: sqlite3.Connection,
    job_id: str,
    rule: Rule,
    score: int,
    at: datetime,
    *,
    model: str = "openrouter:vendorx/paid-model",
    result: Mapping[str, object] | None = None,
) -> None:
    conn.execute(
        "INSERT INTO title_rule_checks (job_id, category, pattern, audit_score, checked_at, model, audit_result) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (job_id, rule[0], rule[1], score, stamp(at), model, json.dumps(result or {"relevance_score": score})),
    )
    conn.commit()


def seed_decision(conn: sqlite3.Connection, rule: Rule, decision: Decision, at: datetime) -> None:
    conn.execute(
        "INSERT INTO title_rule_decisions (category, pattern, decision, decided_at) VALUES (?, ?, ?, ?)",
        (rule[0], rule[1], decision, stamp(at)),
    )
    conn.commit()


def seed_cost(conn: sqlite3.Connection, operation: str, model: str, logged_at: datetime) -> None:
    conn.execute(
        "INSERT INTO cost_log (operation, model, logged_at) VALUES (?, ?, ?)",
        (operation, model, stamp(logged_at)),
    )
    conn.commit()


def write_rules(path: Path, *patterns: str) -> None:
    """Put ``patterns`` in ``hard_rejects.operator_added`` of the rules file at ``path`` and drop the cache."""
    path.write_text(yaml.safe_dump({"hard_rejects": {CATEGORY: list(patterns)}}), encoding="utf-8")
    config_loader._reset_cache()


def seed_flagged(base: Path, pattern: str, *, good: int = 2, tag: str = "a") -> None:
    """``good`` high checks (so the rule is flagged: 2 or more, a third or more) for ``pattern``."""
    conn = _connect(base)
    try:
        for i in range(good):
            job_id = seed_job(
                base,
                fingerprint=f"{tag}{i}",
                url=f"https://example.org/{tag}{i}",
                stage="rejected",
                title="Night Shift Supervisor" if i % 2 else "Shift Supervisor, Community Programs",
                company="Example Corp",
            )
            seed_check(conn, job_id, (CATEGORY, pattern), 8, datetime.now(UTC) - timedelta(days=1))
    finally:
        conn.close()


def seed_narrowable(base: Path, pattern: str, *, low: bool = True) -> None:
    """A flagged "development director" rule with two good matches it hid, which can come back.

    With ``low`` there is also a low-rated title and two unchecked ones, so the words "community" and
    "housing" set the good matches apart. Without it there is nothing to compare them with.
    """
    jobs: list[tuple[str, str, int | None]] = [
        ("good1", "Community Development Director", 8),
        ("good2", "Community Housing Development Director", 8),
    ]
    if low:
        jobs += [
            ("low", "Development Director, Annual Giving", 2),
            ("other1", "Development Director, Events", None),
            ("other2", "Development Director, Major Gifts", None),
        ]
    answer = {
        "relevance_score": 8,
        "interview_likelihood": 7,
        "strengths_alignment": "Ran programmes for two sites.",
        "industry_sector": "",
        "comp_estimate": "",
        "ai_notes": "Looks right",
        "score_status": "scored",
        "score_flag_reason": "",
        "remote_status": "Unknown",
        "scored_by": "llm",
        "company_tier": "unknown",
    }
    for tag, title, score in jobs:
        job_id = seed_job(
            base,
            fingerprint=tag,
            url=f"https://example.org/{tag}",
            stage="scored",
            title=title,
            company="Example Corp",
            location="Springfield",
            relevance_score=1,
            scored_by="prefilter_stage1",
            ai_notes=scorer_prefilter.TITLE_REJECT_NOTE_PREFIX + " a rule",
            raw_jd_text="Plan the yearly programme with partner groups and report progress each quarter.",
        )
        conn = _connect(base)
        try:
            conn.execute("UPDATE jobs SET created_at = ? WHERE id = ?", (stamp(datetime.now(UTC)), job_id))
            conn.commit()
            if score is not None:
                at = datetime.now(UTC) - timedelta(days=1)
                seed_check(conn, job_id, (CATEGORY, pattern), score, at, result={**answer, "relevance_score": score})
        finally:
            conn.close()
