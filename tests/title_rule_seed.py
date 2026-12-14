"""Seeding helpers for the title-rule audit tests (#1474). A plain helper module."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from datetime import datetime

from findajob.title_rule_audit import Decision, Rule, stamp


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
