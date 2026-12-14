"""Seeding helpers for the title-rule audit tests (#1474). A plain helper module."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml

from findajob import config_loader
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
