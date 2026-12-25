"""Spot checks of title-rule rejects by the scorer: storage, candidate picking, the run step and the flag query (#1474).

The only reader and writer of ``title_rule_checks`` and ``title_rule_decisions`` (migration 0028). Nothing in
scoring, the shadow loop or ``feedback_log`` reads them. Holds the storage helpers, candidate picking
(``find_candidates``, ``pick``, ``allowance``), ``run_audit``, the flag query (``flagged_rules``,
``is_flagged``), ``latest_checks`` (for ``title_rule_narrow``, #1537) and ``is_title_reject``. The record
helpers do not commit; ``run_audit`` commits each cost row and each stored check on its own.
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
from findajob.audit import log_event, write_audit
from findajob.classification import jd_is_usable
from findajob.cost_tracking import log_call, role_model
from findajob.llm import model_resolver
from findajob.llm.free_mode import next_utc_midnight
from findajob.llm.openrouter import FreeModelsPaused, LLMSpendCeilingExceeded
from findajob.scorer_prefilter import TITLE_REJECT_NOTE_PREFIX, passes_after_title, prefilter_score
from findajob.scoring import score_job_llm, write_score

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


_LAST_DECISION_SQL: Final = (
    "WITH last AS ("
    " SELECT category, pattern, MAX(decided_at) AS at FROM title_rule_decisions GROUP BY category, pattern)"
)

# Shared by rule_counts and the flagged titles query: checks in the window newer than the rule's latest decision.
_LIVE_CHECKS_SQL: Final = (
    _LAST_DECISION_SQL + ", "
    "live AS ("
    " SELECT c.* FROM title_rule_checks c "
    " LEFT JOIN last l ON l.category = c.category AND l.pattern = c.pattern "
    " WHERE c.checked_at >= ? AND (l.at IS NULL OR c.checked_at > l.at)) "
)


# The restore counts every check newer than the rule's latest decision, however old, so it binds this
# in place of the window start (every stamp sorts after the empty string).
_NO_WINDOW: Final = ""

# A job a restore may touch: still the title prefilter's score 1, not acted on, not a duplicate.
_RESTORABLE_JOB_SQL: Final = (
    "j.relevance_score = 1 AND j.scored_by = 'prefilter_stage1' AND j.stage = 'scored' AND COALESCE(j.dupe_of, '') = ''"
)


def rule_counts(conn: sqlite3.Connection, *, now: datetime) -> dict[Rule, RuleCounts]:
    """Checks per rule in the window that are newer than the rule's latest decision."""
    rows = conn.execute(
        _LIVE_CHECKS_SQL + "SELECT category, pattern, COUNT(*), SUM(audit_score >= ?) "
        "FROM live GROUP BY category, pattern",
        (stamp(now - timedelta(days=WINDOW_DAYS)), DASHBOARD_SCORE_MIN),
    ).fetchall()
    return {(r[0], r[1]): RuleCounts(checks=int(r[2]), good=int(r[3])) for r in rows}


def is_flagged(counts: RuleCounts) -> bool:
    return counts.good >= FLAG_MIN_GOOD and counts.checks > 0 and Fraction(counts.good, counts.checks) >= FLAG_MIN_SHARE


@dataclass(frozen=True)
class FlaggedRule:
    category: str
    pattern: str
    checks: int
    good: int
    titles: tuple[str, ...]


def flagged_rules(
    conn: sqlite3.Connection,
    rules: Sequence[tuple[str, str]],
    *,
    now: datetime | None = None,
) -> list[FlaggedRule]:
    """Rules in ``rules`` that keep hiding good matches.

    One statement, and a second when a rule is flagged, whatever the number of rules.
    """
    moment = now or datetime.now(UTC)
    in_file = {rule_key(c, p) for c, p in rules}
    flagged = {r: n for r, n in rule_counts(conn, now=moment).items() if r in in_file and is_flagged(n)}
    if not flagged:
        return []
    rows = conn.execute(
        _LIVE_CHECKS_SQL + "SELECT v.category, v.pattern, j.title FROM live v JOIN jobs j ON j.id = v.job_id "
        "WHERE v.audit_score >= ? ORDER BY v.checked_at DESC, v.id DESC",
        (stamp(moment - timedelta(days=WINDOW_DAYS)), DASHBOARD_SCORE_MIN),
    ).fetchall()
    titles: dict[Rule, list[str]] = {}
    for category, pattern, title in rows:
        if (category, pattern) in flagged:
            # Deduped by text: titles are only a sample for the rule's plain words.
            seen = titles.setdefault((category, pattern), [])
            if title not in seen:
                seen.append(title)
    out = [FlaggedRule(r[0], r[1], n.checks, n.good, tuple(titles.get(r, ()))) for r, n in flagged.items()]
    return sorted(out, key=lambda f: (-f.good, f.category, f.pattern))


@dataclass(frozen=True)
class CheckedJob:
    job_id: str
    title: str
    company: str
    location: str
    score: int
    since_decision: bool  # the check is newer than the rule's latest decision


def latest_checks(conn: sqlite3.Connection) -> dict[Rule, list[CheckedJob]]:
    """Each checked job's latest answer for each rule, however old. One statement."""
    rows = conn.execute(
        _LAST_DECISION_SQL + " SELECT c.category, c.pattern, c.job_id, j.title, j.company, j.location, "
        "c.audit_score, l.at IS NULL OR c.checked_at > l.at FROM title_rule_checks c "
        "JOIN jobs j ON j.id = c.job_id "
        "LEFT JOIN last l ON l.category = c.category AND l.pattern = c.pattern "
        "ORDER BY c.checked_at, c.id"
    ).fetchall()
    latest: dict[tuple[Rule, str], CheckedJob] = {}  # ascending order, so the last check of a job wins
    for category, pattern, job_id, title, company, location, score, since in rows:
        latest[(category, pattern), job_id] = CheckedJob(
            job_id, (title or "").strip(), company or "", location or "", int(score), bool(since)
        )
    out: dict[Rule, list[CheckedJob]] = {}
    for (rule, _), job in latest.items():
        out.setdefault(rule, []).append(job)
    return out


def newest_ids(conn: sqlite3.Connection) -> tuple[int | None, int | None]:
    """The ids of the newest check and the newest decision: unchanged while neither table has a new row."""
    row = conn.execute(
        "SELECT (SELECT MAX(id) FROM title_rule_checks), (SELECT MAX(id) FROM title_rule_decisions)"
    ).fetchone()
    return row[0], row[1]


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
    other_locations: str = ""


def is_title_reject(scored: Mapping[str, object], completion: object | None) -> bool:
    """True for a job the Stage-1 title rule hid: no LLM call, prefilter stage 1, title-branch note."""
    note = scored.get("ai_notes")
    return (
        completion is None
        and scored.get("scored_by") == "prefilter_stage1"
        and isinstance(note, str)
        and note.startswith(TITLE_REJECT_NOTE_PREFIX)
    )


def rules_hiding(
    title: str,
    rules: Sequence[tuple[str, str]],
    suppressors: Sequence[str],
    exceptions: Mapping[Rule, Sequence[str]] | None = None,
) -> list[Rule]:
    """The distinct rules that hide ``title``; empty when a context suppressor matches.

    A rule whose own exception matches the title (``exceptions``, keyed by :func:`rule_key`) is left out.
    """
    t = (title or "").strip()
    if any(config_loader.title_pattern_matches(s, t) for s in suppressors):
        return []
    found: list[Rule] = []
    for category, pattern in rules:
        key = rule_key(category, pattern)
        if key in found or not config_loader.title_pattern_matches(pattern, t):
            continue
        if not any(config_loader.title_pattern_matches(e, t) for e in (exceptions or {}).get(key, ())):
            found.append(key)
    return found


def find_candidates(
    conn: sqlite3.Connection,
    job_ids: Sequence[str],
    rules: Sequence[tuple[str, str]],
    suppressors: Sequence[str],
    exceptions: Mapping[Rule, Sequence[str]] | None = None,
) -> list[Candidate]:
    """Jobs that exactly one rule hides and that would reach the scorer without it."""
    if not job_ids:
        return []
    marks = ",".join("?" * len(job_ids))
    rows = conn.execute(
        "SELECT id, title, company, location, raw_jd_text, other_locations FROM jobs "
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
        _, title, company, location, jd, others = row
        others = others or ""
        hiding = rules_hiding(title, rules, suppressors, exceptions)
        if len(hiding) != 1 or not jd_is_usable(jd):
            continue
        if not passes_after_title(company or "", location or "", others):
            continue
        out.append(Candidate(job_id, title, company or "", location or "", jd, hiding[0], others))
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


def usable_score(scored: Mapping[str, object]) -> int | None:
    """The 1 to 10 score of a real scorer answer, or ``None`` for anything else (a bool is not a score)."""
    if scored.get("score_status") != "scored" or scored.get("scored_by") != "llm":
        return None
    score = scored.get("relevance_score")
    if isinstance(score, int) and not isinstance(score, bool) and 1 <= score <= 10:
        return score
    return None


def run_audit(
    conn: sqlite3.Connection,
    candidate_profile: str,
    job_ids: Sequence[str],
    *,
    now: datetime | None = None,
    rng: random.Random | None = None,
) -> int:
    """Send a few Stage-1 title rejects to the scorer and store what it says. Returns the checks stored.

    Stops for the run at the first pause or spend-ceiling stop, or when saving a call's cost row fails
    (``reason="cost_log_failed"``); any other error skips that job. Never changes a job.
    Every call is logged to ``cost_log`` (the free-model day allowance counts those rows) and committed.
    """
    if not job_ids:
        return 0
    moment = now or datetime.now(UTC)
    rules, suppressors = config_loader.load_hard_reject_patterns()
    exceptions = config_loader.load_rule_exceptions()
    candidates = find_candidates(conn, job_ids, rules, suppressors, exceptions)
    chosen = pick(
        candidates,
        rule_counts(conn, now=moment),
        allowance(conn, now=moment),
        rng or random.Random(),
    )
    stored = 0
    for cand in chosen:
        try:
            scored, latency_ms, completion = score_job_llm(
                cand.title,
                cand.company,
                cand.location,
                cand.jd,
                candidate_profile,
                other_locations=cand.other_locations,
            )
            model = completion.model if completion is not None else role_model("job_scorer")
            log_call(
                conn,
                job_id=cand.job_id,
                operation=OPERATION,
                model=model,
                latency_ms=latency_ms,
                success=True,
                cost_usd_override=(completion.cost_usd if completion is not None else 0.0),
                input_tokens_override=(completion.prompt_tokens if completion is not None else 0),
                output_tokens_override=(completion.completion_tokens if completion is not None else 0),
            )
            conn.commit()
        except (FreeModelsPaused, LLMSpendCeilingExceeded) as e:
            conn.rollback()
            reason = e.reason if isinstance(e, FreeModelsPaused) else "spend_ceiling"
            log_event("title_rule_audit_stopped", reason=reason, job_id=cand.job_id, checked=stored)
            break
        except sqlite3.Error as e:
            conn.rollback()
            log_event(
                "title_rule_audit_stopped",
                reason="cost_log_failed",
                job_id=cand.job_id,
                checked=stored,
                error=f"{type(e).__name__}: {e}",
            )
            break
        except Exception as e:  # noqa: BLE001 - one bad job must not stop the others
            conn.rollback()
            log_event("title_rule_audit_error", job_id=cand.job_id, error=f"{type(e).__name__}: {e}")
            continue
        try:
            score = usable_score(scored)
            if score is not None:
                record_check(
                    conn,
                    job_id=cand.job_id,
                    rule=cand.rule,
                    audit_score=score,
                    model=model,
                    audit_result=dict(scored),
                    now=moment,
                )
                conn.commit()
                stored += 1
        except Exception as e:  # noqa: BLE001 - one bad job must not stop the others
            conn.rollback()
            log_event("title_rule_audit_error", job_id=cand.job_id, error=f"{type(e).__name__}: {e}")
    return stored


def _restore_good_matches(conn: sqlite3.Connection, rule: Rule) -> tuple[int, int]:
    """Bring back the checked good matches of a rule that has just changed in the rules file. Does not commit.

    Run it after the file changed, inside the caller's write lock. It resets the rules cache, then looks
    at each job's latest check newer than the rule's latest decision (the window does not apply) and
    restores the job when that check is a good one, the job still has the title
    prefilter's score 1 at stage ``scored``, and ``prefilter_score`` would now send it to the scorer.
    A ``ConfigError`` from that re-check (a rules or exclusions file that cannot be read) means the job
    cannot be verified: it stays hidden, ``title_rule_restore_unverified`` is logged, and the rest go on.
    The job gets its latest stored scorer answer through ``scoring.write_score`` (which also rewrites
    ``stage_updated`` and ``status``) and one ``audit_log`` row (``changed_by='title_rule_restore'``).
    Returns the number restored that are not archived, and the number that could not be verified.
    """
    config_loader._reset_cache()
    rows = conn.execute(
        _LIVE_CHECKS_SQL + "SELECT j.id, j.title, j.company, j.location, j.raw_jd_text, v.audit_result, "
        "j.archived_at, v.audit_score, j.other_locations FROM live v JOIN jobs j ON j.id = v.job_id "
        f"WHERE v.category = ? AND v.pattern = ? AND {_RESTORABLE_JOB_SQL} "
        "ORDER BY v.checked_at, v.id",
        (_NO_WINDOW, rule[0], rule[1]),
    ).fetchall()
    latest = {r[0]: r for r in rows}  # ascending order, so the last check of a job wins
    restored = 0
    unverified = 0
    for job_id, title, company, location, jd, audit_result, archived_at, audit_score, others in latest.values():
        if audit_score < DASHBOARD_SCORE_MIN:  # the latest answer is not a good match
            continue
        try:
            outcome = prefilter_score(
                title, company or "", jd_is_usable(jd), location=location or "", other_locations=others or ""
            )
        except config_loader.ConfigError:
            unverified += 1  # cannot verify the rules now in force, so the job stays hidden
            continue
        if outcome != (None, None):
            continue
        try:
            scored = json.loads(audit_result)
        except (TypeError, ValueError):
            continue
        score = scored.get("relevance_score") if isinstance(scored, dict) else None
        if not isinstance(score, int) or isinstance(score, bool):
            continue
        write_score(conn, job_id, scored)
        write_audit(conn, job_id, "relevance_score", 1, score, changed_by=RESTORED_BY, commit=False)
        if archived_at is None:
            restored += 1
    if unverified:
        log_event("title_rule_restore_unverified", reason="rules_unreadable", jobs=unverified)
    return restored, unverified


def after_rule_removed(conn: sqlite3.Connection, category: str, pattern: str, *, now: datetime | None = None) -> int:
    """After a rule has left the rules file: restore its checked good matches, then record ``removed``.

    Does not commit. See :func:`_restore_good_matches`; a job that cannot be verified stays hidden.
    Returns the number restored that are not archived.
    """
    rule = rule_key(category, pattern)
    moment = now or datetime.now(UTC)
    restored, _ = _restore_good_matches(conn, rule)
    record_decision(conn, rule, "removed", now=moment)
    return restored


def after_rule_narrowed(conn: sqlite3.Connection, category: str, pattern: str, *, now: datetime | None = None) -> int:
    """After a rule got new exceptions (#1537): restore its checked good matches, then record ``kept``.

    Only what the rules file now lets through comes back. Does not commit.
    Returns the number restored that are not archived. Raises ``ConfigError`` when a
    good match could not be verified: the decision would retire its check, and unlike after a removal
    the caller can still undo the change to the file.
    """
    rule = rule_key(category, pattern)
    moment = now or datetime.now(UTC)
    restored, unverified = _restore_good_matches(conn, rule)
    if unverified:
        raise config_loader.ConfigError(f"{unverified} good matches could not be checked against the rules")
    record_decision(conn, rule, "kept", now=moment)
    return restored


def pending_good_counts(conn: sqlite3.Connection) -> dict[Rule, int]:
    """Jobs per rule that a removal would try to restore: latest check newer than the latest decision, good.

    Same job conditions as :func:`_restore_good_matches`, not archived. It does not re-run the prefilter,
    so it is an upper bound on what comes back.
    """
    rows = conn.execute(
        _LIVE_CHECKS_SQL + "SELECT v.category, v.pattern, COUNT(DISTINCT v.job_id) FROM live v "
        "JOIN jobs j ON j.id = v.job_id "
        f"WHERE v.audit_score >= ? AND {_RESTORABLE_JOB_SQL} AND j.archived_at IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM live w WHERE w.job_id = v.job_id AND w.category = v.category "
        "AND w.pattern = v.pattern AND (w.checked_at > v.checked_at OR (w.checked_at = v.checked_at AND w.id > v.id))) "
        "GROUP BY v.category, v.pattern",
        (_NO_WINDOW, DASHBOARD_SCORE_MIN),
    ).fetchall()
    return {(r[0], r[1]): int(r[2]) for r in rows}
