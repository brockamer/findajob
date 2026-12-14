"""Storage for the scorer's spot checks of title-rule rejects (#1474).

The only reader and writer of ``title_rule_checks`` and ``title_rule_decisions`` (migration 0028).
Nothing in scoring, the shadow loop or ``feedback_log`` reads them. The record helpers do not commit.
"""

from __future__ import annotations

import json
import random
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from typing import Final, Literal

from findajob import config_loader
from findajob.actions import DASHBOARD_SCORE_MIN
from findajob.classification import jd_is_usable
from findajob.llm import model_resolver
from findajob.llm.free_mode import next_utc_midnight
from findajob.scorer_prefilter import TITLE_REJECT_NOTE_PREFIX, passes_after_title

PAID_CHECKS_PER_RUN: Final = 5
FREE_CHECKS_PER_UTC_DAY: Final = 5
WINDOW_DAYS: Final = 90
FLAG_MIN_GOOD: Final = 2
FLAG_MIN_SHARE: Final = Fraction(1, 3)
REST_AFTER_CHECKS: Final = 6
OPERATION: Final = "title_rule_audit"
RESTORED_BY: Final = "title_rule_restore"

Rule = tuple[str, str]
Decision = Literal["kept", "removed"]


@dataclass(frozen=True)
class RuleCounts:
    checks: int
    good: int


def stamp(moment: datetime) -> str:
    """A naive or aware datetime as naive UTC ``YYYY-MM-DD HH:MM:SS`` (a naive one is taken as UTC)."""
    if moment.tzinfo is not None:
        moment = moment.astimezone(UTC)
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def rule_key(category: str, pattern: str) -> Rule:
    return (category, pattern.strip())


def record_check(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    rule: Rule,
    audit_score: int,
    model: str,
    audit_result: Mapping[str, object],
    now: datetime,
) -> None:
    conn.execute(
        "INSERT INTO title_rule_checks (job_id, category, pattern, audit_score, checked_at, model, audit_result) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (job_id, rule[0], rule[1], audit_score, stamp(now), model, json.dumps(audit_result)),
    )


def record_decision(conn: sqlite3.Connection, rule: Rule, decision: Decision, *, now: datetime) -> None:
    conn.execute(
        "INSERT INTO title_rule_decisions (category, pattern, decision, decided_at) VALUES (?, ?, ?, ?)",
        (rule[0], rule[1], decision, stamp(now)),
    )


def rule_counts(conn: sqlite3.Connection, *, now: datetime) -> dict[Rule, RuleCounts]:
    """Checks per rule in the window that are newer than the rule's latest decision."""
    rows = conn.execute(
        "WITH last AS ("
        " SELECT category, pattern, MAX(decided_at) AS at FROM title_rule_decisions GROUP BY category, pattern) "
        "SELECT c.category, c.pattern, COUNT(*), SUM(c.audit_score >= ?) "
        "FROM title_rule_checks c "
        "LEFT JOIN last l ON l.category = c.category AND l.pattern = c.pattern "
        "WHERE c.checked_at >= ? AND (l.at IS NULL OR c.checked_at > l.at) "
        "GROUP BY c.category, c.pattern",
        (DASHBOARD_SCORE_MIN, stamp(now - timedelta(days=WINDOW_DAYS))),
    ).fetchall()
    return {(r[0], r[1]): RuleCounts(checks=int(r[2]), good=int(r[3])) for r in rows}


def free_calls_today(conn: sqlite3.Connection, *, now: datetime) -> int:
    """Free-model audit calls since 00:00 UTC. Every call counts, usable answer or not."""
    since = stamp(next_utc_midnight(now) - timedelta(days=1))
    row = conn.execute(
        "SELECT COUNT(*) FROM cost_log WHERE operation = ? AND model LIKE '%:free' AND logged_at >= ?",
        (OPERATION, since),
    ).fetchone()
    return int(row[0])


@dataclass(frozen=True)
class Candidate:
    job_id: str
    title: str
    company: str
    location: str
    jd: str
    rule: Rule


def is_title_reject(scored: Mapping[str, object], completion: object | None) -> bool:
    """True for a job the Stage-1 title rule hid: no LLM call, prefilter stage 1, title-branch note."""
    note = scored.get("ai_notes")
    return (
        completion is None
        and scored.get("scored_by") == "prefilter_stage1"
        and isinstance(note, str)
        and note.startswith(TITLE_REJECT_NOTE_PREFIX)
    )


def rules_hiding(title: str, rules: Sequence[tuple[str, str]], suppressors: Sequence[str]) -> list[Rule]:
    """The distinct rules that match ``title``; empty when a context suppressor matches."""
    t = (title or "").strip()
    if any(config_loader.title_pattern_matches(s, t) for s in suppressors):
        return []
    found: list[Rule] = []
    for category, pattern in rules:
        key = rule_key(category, pattern)
        if key not in found and config_loader.title_pattern_matches(pattern, t):
            found.append(key)
    return found


def find_candidates(
    conn: sqlite3.Connection,
    job_ids: Sequence[str],
    rules: Sequence[tuple[str, str]],
    suppressors: Sequence[str],
) -> list[Candidate]:
    """Jobs that exactly one rule hides and that would reach the scorer without it."""
    if not job_ids:
        return []
    marks = ",".join("?" * len(job_ids))
    rows = conn.execute(
        "SELECT id, title, company, location, raw_jd_text FROM jobs "
        f"WHERE id IN ({marks}) AND COALESCE(synthetic, 0) = 0 AND COALESCE(dupe_of, '') = '' "
        "AND stage = 'scored' AND relevance_score = 1 AND scored_by = 'prefilter_stage1'",
        tuple(job_ids),
    ).fetchall()
    by_id = {r[0]: r for r in rows}
    out: list[Candidate] = []
    for job_id in job_ids:
        row = by_id.get(job_id)
        if row is None:
            continue
        _, title, company, location, jd = row
        hiding = rules_hiding(title, rules, suppressors)
        if len(hiding) != 1 or not jd_is_usable(jd) or not passes_after_title(company or "", location or ""):
            continue
        out.append(Candidate(job_id, title, company or "", location or "", jd, hiding[0]))
    return out


def allowance(conn: sqlite3.Connection, *, now: datetime) -> int:
    """How many checks this run may make: five when paid, what is left of the UTC day when free."""
    parsed = model_resolver.parse_model_id(model_resolver.resolve("job_scorer").api_id)
    if parsed is None or not parsed.free:
        return PAID_CHECKS_PER_RUN
    return max(0, FREE_CHECKS_PER_UTC_DAY - free_calls_today(conn, now=now))


def is_resting(counts: RuleCounts) -> bool:
    return counts.checks >= REST_AFTER_CHECKS and counts.good == 0


def pick(
    candidates: Sequence[Candidate],
    counts: Mapping[Rule, RuleCounts],
    limit: int,
    rng: random.Random,
) -> list[Candidate]:
    """One random candidate per rule, least-checked rules first, resting rules skipped."""
    groups: dict[Rule, list[Candidate]] = {}
    for c in candidates:
        groups.setdefault(c.rule, []).append(c)
    empty = RuleCounts(0, 0)
    live = [r for r in groups if not is_resting(counts.get(r, empty))]
    rng.shuffle(live)
    live.sort(key=lambda r: counts.get(r, empty).checks)
    return [rng.choice(sorted(groups[r], key=lambda c: c.job_id)) for r in live[: max(0, limit)]]
