"""Rejection-driven prefilter rule proposals.

Reads analyze_feedback's already-computed prefilter candidates, computes a
read-only preview against currently-active jobs (with a danger subset =
unactioned high-score jobs the rule would reject), and queues pending rows in
the filter_proposals table. Apply/skip/revert live below.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime

from findajob import title_rule_audit
from findajob.analyze_feedback import analyze
from findajob.audit import log_event, write_audit
from findajob.config_loader import (
    REGEX_ERRORS,
    ConfigError,
    RuleNotFound,
    add_prefilter_title_pattern,
    remove_prefilter_title_pattern,
)
from findajob.paths import BASE
from findajob.profile import target_role_text
from findajob.score_basis import base_score

# Stages a rule re-scores: jobs still surfaced and un-actioned by the operator.
# Jobs waiting in Check (manual_review) are left for the operator to decide (#1559).
_ACTIVE_STAGES = ("scored",)
_DANGER_SCORE_MIN = 7
_PREVIEW_SAMPLE_MAX = 8
_AUTO_TUNER = "auto_tuner"
_AUTO_CATEGORY = "auto_added"


def _active_jobs(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT id, title, company, relevance_score, llm_relevance_score, scored_by, score_status, stage,
               synthetic, archived_at
        FROM jobs
        WHERE (dupe_of = '' OR dupe_of IS NULL)
          AND stage IN ({})
        """.format(",".join("?" * len(_ACTIVE_STAGES))),
        _ACTIVE_STAGES,
    ).fetchall()


def base_score_of(job: sqlite3.Row) -> int | None:
    """The AI's score for an active-job row (#1391)."""
    return base_score(job["relevance_score"], job["llm_relevance_score"], job["scored_by"])


def _base(job: sqlite3.Row) -> int:
    return base_score_of(job) or 0


def _preview(regex: str, jobs: list[sqlite3.Row]) -> tuple[int, int, list[dict]]:
    """Return (match_count, danger_count, sample) for a regex over active jobs.

    danger = matched jobs whose base (AI) score >= 7 (unactioned high-scorers).
    """
    try:
        rx = re.compile(regex, re.IGNORECASE)
    except REGEX_ERRORS:
        return (0, 0, [])
    matches = [j for j in jobs if rx.search(j["title"] or "")]
    danger = [j for j in matches if _base(j) >= _DANGER_SCORE_MIN]
    sample = [
        {"title": j["title"], "company": j["company"], "score": base_score_of(j)} for j in matches[:_PREVIEW_SAMPLE_MAX]
    ]
    return (len(matches), len(danger), sample)


@dataclass(frozen=True)
class RuleReach:
    """What a title rule matches now: ``matched`` of the ``found`` jobs, and the good ones on the user's list."""

    found: int
    matched: int
    good: int
    good_sample: list[dict]


def rule_reach(
    conn: sqlite3.Connection, pattern: str, *, except_job: str, spared: re.Pattern[str] | None = None
) -> RuleReach:
    """How far a new title rule reaches (#1420). ``pattern`` compiles.

    Good jobs are the ones the rules page warns about (:func:`_preview`), without the job the rule was made
    from and without archived and outreach jobs, which are not new matches a rule could hide. ``spared`` is
    the file's context suppressors: no rule hides a title they match.
    """
    rx = re.compile(pattern, re.IGNORECASE)

    def hidden(title: str | None) -> bool:
        return bool(rx.search(title or "")) and not (spared is not None and spared.search(title or ""))

    titles = [
        row["title"]
        for row in conn.execute("SELECT title FROM jobs WHERE synthetic = 0 AND (dupe_of = '' OR dupe_of IS NULL)")
    ]
    listed = [
        j
        for j in _active_jobs(conn)
        if j["id"] != except_job
        and not j["synthetic"]
        and not j["archived_at"]
        and _base(j) >= _DANGER_SCORE_MIN
        and hidden(j["title"])
    ]
    good, _danger, sample = _preview(pattern, listed)
    return RuleReach(len(titles), sum(1 for t in titles if hidden(t)), good, sample)


def _read_profile_text(profile_path: str | None = None) -> str:
    if profile_path is None:
        profile_path = f"{BASE}/candidate_context/profile.md"
    try:
        with open(profile_path) as f:
            return f.read()
    except (FileNotFoundError, OSError):
        return ""


def generate_proposals(conn: sqlite3.Connection, profile_text: str | None = None) -> int:
    """Mine candidates and bring the suggestion queue in step with them.

    Per run (#1559): a new candidate is queued ``pending``; a ``pending`` row that is
    still a candidate gets its count, sample, reason and preview refreshed; a ``pending``
    row that is no longer a candidate becomes ``retired``; a ``retired`` row that
    qualifies again returns to ``pending``; a ``skipped`` row returns to ``pending`` only
    when its pass count is higher than the count stored when it was skipped. ``applied``
    and ``reverted`` rows are never touched (Undo promises a reverted rule is not
    suggested again). Returns the number of rows that became pending (new + resurfaced).

    Guard: a candidate whose regex also matches the candidate's own stated
    Target Role(s) (``## Target Role`` / ``## Target Roles``, excluding its
    "Not open to:" lines) is skipped rather than queued, and logged as
    ``filter_proposal_skipped_target_role`` — proposing a rule that would
    hard-reject the candidate's own target role is never useful. ``profile_text``
    defaults to reading the candidate profile file; pass it explicitly in tests.
    """
    if profile_text is None:
        profile_text = _read_profile_text()
    target_text = target_role_text(profile_text)
    qualifying: set[str] = set()
    events: list[tuple[str, dict[str, object]]] = []
    # Mine, read and write the queue under the write lock: an Apply that lands between the read and the
    # write must never be set back to pending or retired. Each write also names the status it read; under the
    # lock that is redundant, and it is kept so the rule still holds if the lock is ever moved.
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        candidates = analyze(conn).get("prefilter_candidates", [])
        jobs = _active_jobs(conn)
        became_pending = _sync_queue(conn, candidates, target_text, jobs, qualifying, events)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    for name, fields in events:
        log_event(name, **fields)
    return became_pending


def _sync_queue(
    conn: sqlite3.Connection,
    candidates: list[dict],
    target_text: str,
    jobs: list[sqlite3.Row],
    qualifying: set[str],
    events: list[tuple[str, dict[str, object]]],
) -> int:
    """The body of :func:`generate_proposals`, run inside its transaction. Events are collected, not logged."""
    became_pending = 0
    for c in candidates:
        regex = c["proposed_regex"]
        if target_text:
            try:
                targets_own_role = bool(re.search(regex, target_text, re.IGNORECASE))
            except REGEX_ERRORS:
                targets_own_role = False
            if targets_own_role:
                events.append(("filter_proposal_skipped_target_role", {"pattern": regex}))
                continue
        qualifying.add(regex)
        match_count, danger_count, sample = _preview(regex, jobs)
        support_sample = json.dumps(c.get("examples", [])[:3])
        count = c.get("count", 0)
        fields = (c.get("dominant_reason"), count, support_sample, match_count, json.dumps(sample), danger_count)
        existing = conn.execute(
            "SELECT id, status, support_count FROM filter_proposals WHERE pattern_norm = ?", (regex,)
        ).fetchone()
        if existing is None:
            conn.execute(
                """
                INSERT INTO filter_proposals
                    (pattern, pattern_norm, category, source_reason, support_count,
                     support_sample, preview_count, preview_sample, preview_danger_count, status)
                VALUES (?, ?, 'auto_added', ?, ?, ?, ?, ?, ?, 'pending')
                """,
                (regex, regex, *fields),
            )
            became_pending += 1
            continue
        status = existing["status"]
        if status == "skipped" and count <= (existing["support_count"] or 0):
            continue
        if status not in ("pending", "retired", "skipped"):
            continue  # applied / reverted: never touched
        cur = conn.execute(
            "UPDATE filter_proposals SET source_reason=?, support_count=?, support_sample=?, preview_count=?, "
            "preview_sample=?, preview_danger_count=?, status='pending', decided_at=NULL WHERE id=? AND status=?",
            (*fields, existing["id"], status),
        )
        if cur.rowcount and status != "pending":
            became_pending += 1
            events.append(("filter_proposal_resurfaced", {"proposal_id": existing["id"], "previous": status}))
    for row in conn.execute("SELECT id, pattern_norm FROM filter_proposals WHERE status = 'pending'").fetchall():
        if row["pattern_norm"] not in qualifying:
            cur = conn.execute(
                "UPDATE filter_proposals SET status='retired', decided_at=? WHERE id=? AND status='pending'",
                (datetime.now(UTC).isoformat(), row["id"]),
            )
            if cur.rowcount:
                events.append(("filter_proposal_retired", {"proposal_id": row["id"]}))
    return became_pending


def _load_pending(conn: sqlite3.Connection, proposal_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM filter_proposals WHERE id = ?", (proposal_id,)).fetchone()


def apply_proposal(conn: sqlite3.Connection, proposal_id: int, final_pattern: str, *, force: bool = False) -> dict:
    """Apply a proposal's (possibly operator-edited) regex to the live filter and
    re-filter matching active jobs to score 1. Records provenance. NEVER writes
    feedback_log.

    Returns one of:
      {"result": "noop"}                      — proposal not pending (idempotent)
      {"result": "needs_confirm", "danger_count": N, "danger_sample": [...]}
                                              — would hard-reject N UNACTIONED 7+ jobs
      {"result": "applied", "affected": N}    — applied (no danger, or force=True)

    FIREWALL: the danger check is recomputed for the FINAL pattern at apply time
    (covers operator-edited regexes). The YAML rule is written LAST so a DB failure
    can't leave an orphan rule with no record.
    """
    prop = _load_pending(conn, proposal_id)
    if prop is None or prop["status"] != "pending":
        return {"result": "noop"}

    pattern = (final_pattern or prop["pattern"]).strip()
    try:
        rx = re.compile(pattern, re.IGNORECASE)
    except REGEX_ERRORS as e:
        raise ConfigError(f"prefilter_rules: invalid regex {pattern!r} — {e}") from e

    active = _active_jobs(conn)
    matches = [j for j in active if rx.search(j["title"] or "")]
    danger = [j for j in matches if _base(j) >= _DANGER_SCORE_MIN]
    if danger and not force:
        return {
            "result": "needs_confirm",
            "danger_count": len(danger),
            "danger_sample": [{"title": j["title"], "score": base_score_of(j)} for j in danger[:_PREVIEW_SAMPLE_MAX]],
        }

    now = datetime.now(UTC).isoformat()
    affected: list[dict] = []
    for j in matches:
        affected.append(
            {
                "job_id": j["id"],
                "old_score": j["relevance_score"],
                "old_scored_by": j["scored_by"],
                "old_score_status": j["score_status"],
            }
        )
        conn.execute(
            "UPDATE jobs SET relevance_score=1, scored_by='prefilter_stage1', "
            "score_status='scored', updated_at=? WHERE id=?",
            (now, j["id"]),
        )
        write_audit(
            conn,
            j["id"],
            "relevance_score",
            j["relevance_score"],
            1,
            changed_by=_AUTO_TUNER,
            commit=False,
        )

    cur = conn.execute(
        "INSERT INTO config_changes (lever, changed_by, change_summary) VALUES (?, ?, ?)",
        ("prefilter_rules", _AUTO_TUNER, f"auto_added prefilter rule: {pattern}"),
    )
    config_change_id = cur.lastrowid
    marked = conn.execute(
        "UPDATE filter_proposals SET status='applied', decided_at=?, "
        "config_change_id=?, affected_jobs=?, pattern=? WHERE id=? AND status='pending'",
        (now, config_change_id, json.dumps(affected), pattern, proposal_id),
    )
    if marked.rowcount == 0:
        # Decided elsewhere since the read (a Skip in another tab): write no rule, change no score.
        conn.rollback()
        return {"result": "noop"}

    # Write the live rule LAST — if it raises (e.g. duplicate/invalid), roll back so
    # we never leave a DB-recorded apply without the rule.
    try:
        add_prefilter_title_pattern(pattern, category=_AUTO_CATEGORY)
    except Exception:
        conn.rollback()
        raise

    conn.commit()
    log_event("filter_proposal_applied", proposal_id=proposal_id, pattern=pattern, affected=len(affected))
    return {"result": "applied", "affected": len(affected)}


def skip_proposal(conn: sqlite3.Connection, proposal_id: int) -> bool:
    prop = _load_pending(conn, proposal_id)
    if prop is None or prop["status"] != "pending":
        return False
    now = datetime.now(UTC).isoformat()
    cur = conn.execute(
        "UPDATE filter_proposals SET status='skipped', decided_at=? WHERE id=? AND status='pending'",
        (now, proposal_id),
    )
    conn.commit()
    if cur.rowcount == 0:
        return False  # decided elsewhere since the read (a Hide them in another tab)
    log_event("filter_proposal_skipped", proposal_id=proposal_id)
    return True


def applied_proposal_id(conn: sqlite3.Connection, pattern: str) -> int | None:
    """The newest applied ``auto_added`` proposal whose pattern is ``pattern`` (stripped), or ``None``."""
    row = conn.execute(
        "SELECT id FROM filter_proposals WHERE status = 'applied' AND category = ? AND pattern = ? "
        "ORDER BY id DESC LIMIT 1",
        (_AUTO_CATEGORY, pattern.strip()),
    ).fetchone()
    return None if row is None else int(row[0])


def revert_proposal(conn: sqlite3.Connection, proposal_id: int) -> bool:
    """Remove an applied rule and restore the scores it overwrote."""
    return revert_proposal_count(conn, proposal_id) is not None


def revert_proposal_count(conn: sqlite3.Connection, proposal_id: int) -> int | None:
    """Remove an applied rule, restore the scores it overwrote, and bring back its checked good matches.

    Returns ``None`` when the proposal is not applied, otherwise the number of checked good matches
    restored (``title_rule_audit.after_rule_removed``) that are not archived.

    The write lock (``BEGIN IMMEDIATE``, unless a transaction is already open) is taken first, so a
    ``sqlite3.OperationalError`` propagates with the rules file and every row unchanged. A proposal
    that is not applied rolls the lock back and returns ``None``. A rule that is no longer in the file
    is no obstacle, but a rules file that cannot be read raises ``ConfigError`` with nothing changed.
    Anything that raises after the rule left the file rolls the transaction back and
    propagates; the proposal then stays ``applied``.
    """
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    prop = _load_pending(conn, proposal_id)
    if prop is None or prop["status"] != "applied":
        conn.rollback()
        return None

    try:
        try:
            remove_prefilter_title_pattern(prop["pattern"], category=_AUTO_CATEGORY)
        except RuleNotFound:
            # Rule already removed (e.g. operator hand-edited the file) — still restore
            # scores + mark reverted. Other exceptions propagate: the rule may still be there.
            pass

        now = datetime.now(UTC).isoformat()
        affected = json.loads(prop["affected_jobs"] or "[]")
        for a in affected:
            old_status = a.get("old_score_status")
            if old_status is not None:
                conn.execute(
                    "UPDATE jobs SET relevance_score=?, scored_by=?, score_status=?, updated_at=? WHERE id=?",
                    (a["old_score"], a["old_scored_by"], old_status, now, a["job_id"]),
                )
            else:
                conn.execute(
                    "UPDATE jobs SET relevance_score=?, scored_by=?, updated_at=? WHERE id=?",
                    (a["old_score"], a["old_scored_by"], now, a["job_id"]),
                )
            write_audit(
                conn,
                a["job_id"],
                "relevance_score",
                1,
                a["old_score"],
                changed_by="auto_tuner_revert",
                commit=False,
            )

        restored = title_rule_audit.after_rule_removed(conn, _AUTO_CATEGORY, prop["pattern"])
        conn.execute(
            "INSERT INTO config_changes (lever, changed_by, change_summary) VALUES (?, ?, ?)",
            ("prefilter_rules", "auto_tuner_revert", f"reverted prefilter rule: {prop['pattern']}"),
        )
        conn.execute(
            "UPDATE filter_proposals SET status='reverted', decided_at=? WHERE id=?",
            (now, proposal_id),
        )
        conn.commit()
        log_event("filter_proposal_reverted", proposal_id=proposal_id, restored=len(affected))
    except BaseException:
        conn.rollback()
        raise
    return restored
