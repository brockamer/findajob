"""The #1337 learning loop (the "learning trial") and its pure helpers.

The loop reads the operator's reject reasons and computes the score the scorer
*would* give a job, next to the score it did give. By default (``shadow``) it
only records that would-score and never changes ``relevance_score``; with
``FINDAJOB_LEARNED_ADJUSTMENT=on`` it writes the would-score to
``relevance_score``, audited, and in ``off`` or ``shadow`` it puts any lowered
score back (#1391). Its building blocks need no
database, config or LLM access: a domain-neutral title tokenizer, IDF-weighted
cosine similarity, the neighbour test, target-role containment, key
normalisation and timestamp parsing. It adds no field or seniority vocabulary:
the only word list is the generic ``_STOPWORDS`` from ``analyze_feedback``.

Interviews, offers and employer rejections (``findajob.outcomes``, #1338) never
add a record: each only scales the weight, and may freshen the date, of the
advance its job already has. The weights are at least 1, so outcomes never
lower a would-score more than the same history without them.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Literal

from findajob.analyze_feedback import _STOPWORDS
from findajob.audit import log_event, write_audit
from findajob.outcomes import REAL_JOB_SQL, OutcomeRecord, job_outcomes
from findajob.score_basis import BASE_SCORE_SQL, LOWERED_SQL, base_score, is_lowered
from findajob.timeutil import parse_utc

__all__ = [
    "BASE_SCORE_SQL",
    "ELIGIBLE_SQL",
    "KEPT_FIELD",
    "LOOP_VERSION",
    "LOWERED_SQL",
    "AdvanceRecord",
    "FeedbackHistory",
    "LoopParams",
    "Neighbor",
    "RecomputeSummary",
    "RejectRecord",
    "ShadowPassSummary",
    "ShadowResult",
    "StaleHistory",
    "TurnedDown",
    "WeeklySummary",
    "base_score",
    "build_idf",
    "company_matches",
    "is_tier1",
    "cosine",
    "is_lowered",
    "is_neighbor",
    "is_target_title",
    "learned_adjustment_mode",
    "load_history",
    "no_kept_mark_clause",
    "no_operator_stage_clause",
    "normalize_key",
    "parse_utc",
    "ranking_inputs",
    "read_evidence",
    "recompute",
    "restore_llm_scores",
    "run_shadow_pass",
    "shadow_adjustment",
    "tokenize_title",
    "turned_down_summary",
    "weekly_summary",
]

LOOP_VERSION = "outcome-v2"


def tokenize_title(title: str) -> frozenset[str]:
    """Casefolded word tokens of ``title``, minus pure digits and stopwords."""
    return frozenset(t for t in re.findall(r"\w+", title.casefold()) if not t.isdigit() and t not in _STOPWORDS)


def build_idf(titles: Iterable[str]) -> tuple[dict[str, float], int]:
    """Return ``({token: idf}, N)`` for a corpus of titles.

    ``idf(t) = ln((N + 1) / (df(t) + 1)) + 1``, where N is the number of
    titles and df the number of titles containing the token.
    """
    df: dict[str, int] = {}
    n = 0
    for title in titles:
        n += 1
        for token in tokenize_title(title):
            df[token] = df.get(token, 0) + 1
    return {t: math.log((n + 1) / (c + 1)) + 1.0 for t, c in df.items()}, n


def cosine(
    a: Collection[str],
    b: Collection[str],
    idf: Mapping[str, float],
    *,
    corpus_size: int,
) -> float:
    """Cosine of the IDF-weighted token sets.

    ``sum_shared idf^2 / (sqrt(sum_A idf^2) * sqrt(sum_B idf^2))``. A token
    absent from ``idf`` has df 0 and weighs ``ln(N + 1) + 1``, with N the
    ``corpus_size`` that ``build_idf`` returned.
    """
    if not a or not b:
        return 0.0
    unseen = math.log(corpus_size + 1) + 1.0

    def w2(t: str) -> float:
        return idf.get(t, unseen) ** 2

    shared = sum(w2(t) for t in set(a) & set(b))
    norm_a = math.sqrt(sum(w2(t) for t in set(a)))
    norm_b = math.sqrt(sum(w2(t) for t in set(b)))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return shared / (norm_a * norm_b)


def is_neighbor(
    a_tokens: Collection[str],
    b_tokens: Collection[str],
    idf: Mapping[str, float],
    theta: float,
    *,
    corpus_size: int,
) -> bool:
    """True when two titles are close enough to share a reject reason.

    All of: the smaller token set is contained in the other; a one-token
    smaller set means the two sets are equal; the cosine is at least theta.
    Empty sets are never neighbours.
    """
    a, b = set(a_tokens), set(b_tokens)
    if not a or not b:
        return False
    small, large = (a, b) if len(a) <= len(b) else (b, a)
    if not small <= large:
        return False
    if len(small) == 1 and small != large:
        return False
    return cosine(a, b, idf, corpus_size=corpus_size) >= theta


def is_target_title(tokens: Collection[str], target_lines: Iterable[Collection[str]]) -> bool:
    """True when ``tokens`` is non-empty and contained in one target-role line."""
    t = set(tokens)
    if not t:
        return False
    return any(t <= set(line) for line in target_lines)


def normalize_key(s: str) -> str:
    """Casefold and collapse whitespace."""
    return " ".join(s.casefold().split())


def is_tier1(company: str, tier1_companies: Sequence[str]) -> bool:
    """True when ``company`` matches a Tier 1 name (blank-guarded).

    An identical name (casefolded, whitespace collapsed) always matches, so a
    name that ends in punctuation is not lost to the word-boundary matcher;
    anything else goes through that matcher (word boundary, never substring).
    """
    # Lazy: find_contacts imports the LLM transport; this module stays import-light.
    from findajob.find_contacts import company_match

    if not company or not company.strip():
        return False
    names = [name for name in tier1_companies if name and name.strip()]
    if any(company_matches(name, company) for name in names):
        return True
    return any(company_match(name, company) for name in names)


def company_matches(a: str, b: str) -> bool:
    """Exact equality after normalisation; a blank value never matches.

    Deliberately not the word-boundary ``company_match()`` used for contacts.
    """
    na, nb = normalize_key(a or ""), normalize_key(b or "")
    if not na or not nb:
        return False
    return na == nb


# --------------------------------------------------------------------------
# Evidence and the would-score (pure: no database, config or LLM access)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class LoopParams:
    """Tunable constants of the shadow loop (spec section 3.5)."""

    theta: float = 0.6
    half_life_days: float = 180.0
    k: float = 4.0
    strong_n: int = 3
    strong_share: float = 0.85
    strong_r: float = 2.5  # role delta -2
    mild_n: int = 2
    mild_share: float = 0.75
    mild_r: float = 1.2  # role delta -1
    company_mild_c: float = 0.75
    company_strong_c: float = 1.5  # company delta -1 / -2
    max_total_drop: int = 2
    floor_score: int = 2
    high_base: int = 9
    high_floor: int = 7
    tier1_floor: int = 6  # a Tier 1 target-company job is never lowered below this
    max_neighbors: int = 5
    # Outcome weights (spec section 11.2): a job's outcome level scales its
    # advance in ``A``. A weight is never below 1, so an outcome never lowers
    # a job's would-score more than the same history without outcomes.
    w_interview: float = 2.0
    w_offer: float = 3.0
    w_interview_rejected: float = 1.5
    # When True an outcome also re-dates the advance to the outcome row, never
    # earlier than the advance itself.
    date_by_outcome: bool = True

    def __post_init__(self) -> None:
        for name in ("w_interview", "w_offer", "w_interview_rejected"):
            if not (getattr(self, name) >= 1):  # also refuses NaN
                raise ValueError(f"{name} must be at least 1, got {getattr(self, name)!r}")


@dataclass(frozen=True)
class RejectRecord:
    job_id: str
    title: str
    company: str
    reason: str
    at: datetime | None


@dataclass(frozen=True)
class AdvanceRecord:
    job_id: str
    title: str
    company: str
    at: datetime | None


@dataclass(frozen=True)
class FeedbackHistory:
    """Everything ``shadow_adjustment`` reads, already loaded and normalised."""

    rejects: tuple[RejectRecord, ...]
    advances: tuple[AdvanceRecord, ...]
    idf: Mapping[str, float]
    corpus_size: int
    scopes: Mapping[str, str]
    target_lines: tuple[frozenset[str], ...]
    now: datetime
    outcomes: tuple[OutcomeRecord, ...] = ()

    @classmethod
    def from_records(
        cls,
        rejects: Iterable[RejectRecord],
        advances: Iterable[AdvanceRecord],
        corpus_titles: Iterable[str],
        scopes: Mapping[str, str],
        target_role_text: str,
        now: datetime,
        *,
        outcomes: Iterable[OutcomeRecord] = (),
    ) -> FeedbackHistory:
        """Build a history from plain records. Reads no database and no config."""
        idf, corpus_size = build_idf(corpus_titles)
        lines = (tokenize_title(line) for line in (target_role_text or "").splitlines() if line.strip())
        return cls(
            rejects=tuple(rejects),
            advances=tuple(advances),
            idf=idf,
            corpus_size=corpus_size,
            scopes=dict(scopes),
            target_lines=tuple(t for t in lines if t),
            now=now,
            outcomes=tuple(outcomes),
        )


@dataclass(frozen=True)
class Neighbor:
    title: str
    company: str
    reason: str | None
    kind: Literal["reject", "advance"]
    age_days: int
    outcome: str | None = None


@dataclass(frozen=True)
class ShadowResult:
    base: int
    would_score: int
    delta: int
    status: Literal["no_history", "no_match", "below_threshold", "would_lower"]
    role_r: float = 0.0
    role_a: float = 0.0
    share: float = 0.0
    n: int = 0
    target_role_cap: bool = False
    tier1_floor: bool = False
    company_c: float = 0.0
    company_n: int = 0
    neighbors: tuple[Neighbor, ...] = field(default=())
    corpus_size: int = 0
    key_digest: str = ""

    def evidence(self, computed_at: datetime, *, mode: str) -> dict[str, Any]:
        """The JSON-ready evidence record, floats rounded to 3 places."""
        return {
            "v": LOOP_VERSION,
            "mode": mode,
            "status": self.status,
            "base": self.base,
            "would_score": self.would_score,
            "delta": self.delta,
            "role": {
                "R": round(self.role_r, 3),
                "A": round(self.role_a, 3),
                "share": round(self.share, 3),
                "n": self.n,
                "target_role_cap": self.target_role_cap,
            },
            "tier1_floor": self.tier1_floor,
            "company": {"C": round(self.company_c, 3), "n": self.company_n},
            "neighbors": [
                {
                    "title": nb.title,
                    "company": nb.company,
                    "reason": nb.reason,
                    "kind": nb.kind,
                    "age_days": nb.age_days,
                    "outcome": nb.outcome,
                }
                for nb in self.neighbors
            ],
            "corpus_size": self.corpus_size,
            "key_digest": self.key_digest,
            "computed_at": computed_at.isoformat(),
        }


@dataclass(frozen=True)
class _Act:
    """One operator act on a (title, company) key."""

    kind: Literal["reject", "advance"]
    title_key: str
    company_key: str
    title: str
    company: str
    reason: str | None
    at: datetime
    age_days: float
    weight: float = 1.0
    level: str = ""


def _latest_per_key(acts: Iterable[_Act]) -> list[_Act]:
    """Keep the latest act per (title_key, company_key).

    A tie on time goes to the advance, then to the higher weight, then to the
    level, then to the later reason, so the result never depends on record
    order. When the winner is an advance it carries the highest weight, and
    that weight's level, among the key's advance acts: a newer plain repost
    does not hide an older interview.
    """
    best: dict[tuple[str, str], _Act] = {}
    top: dict[tuple[str, str], _Act] = {}
    for act in acts:
        key = (act.title_key, act.company_key)
        cur = best.get(key)
        if cur is None or _act_order(act) > _act_order(cur):
            best[key] = act
        if act.kind == "advance":
            seen = top.get(key)
            if seen is None or (act.weight, act.level) > (seen.weight, seen.level):
                top[key] = act
    out: list[_Act] = []
    for key, winner in best.items():
        if winner.kind == "advance":
            heavy = top[key]
            if (heavy.weight, heavy.level) != (winner.weight, winner.level):
                winner = replace(winner, weight=heavy.weight, level=heavy.level)
        out.append(winner)
    return out


def _act_order(act: _Act) -> tuple[datetime, bool, float, str, str]:
    return (act.at, act.kind == "advance", act.weight, act.level, act.reason or "")


def _outcome_rank(o: OutcomeRecord) -> tuple[bool, float, bool, str, str]:
    """Which of two records of one (job, kind) stands: the earliest dated one.

    An undated record loses to a dated one. A tie goes to a rejection after an
    interview, then to the lower title and company, so the choice never depends
    on the order the records arrive in.
    """
    return (o.at is None, o.at.timestamp() if o.at is not None else 0.0, not o.after_interview, o.title, o.company)


def _outcome_levels(outcomes: Iterable[OutcomeRecord], p: LoopParams) -> dict[str, tuple[str, float, datetime | None]]:
    """``{job_id: (level, weight, date)}`` for every job whose outcomes lift its advance.

    First match wins (spec 11.2): an employer rejection after an interview or
    offer, then an offer, then an interview. A rejection before any interview
    gives no level. ``date`` is the outcome row that dates the advance; None
    when the outcome has no audit history.
    """
    by_job: dict[str, dict[str, OutcomeRecord]] = {}
    for o in outcomes:
        kinds_of_job = by_job.setdefault(o.job_id, {})
        held = kinds_of_job.get(o.kind)
        if held is None or _outcome_rank(o) < _outcome_rank(held):
            kinds_of_job[o.kind] = o
    levels: dict[str, tuple[str, float, datetime | None]] = {}
    for job_id, kinds in by_job.items():
        rejected = kinds.get("employer_rejection")
        interview = kinds.get("interview")
        offer = kinds.get("offer")
        if rejected is not None and rejected.after_interview:
            dated = interview if interview is not None and interview.at is not None else offer
            levels[job_id] = ("interview_rejected", p.w_interview_rejected, dated.at if dated else None)
        elif offer is not None:
            levels[job_id] = ("offer", p.w_offer, offer.at)
        elif interview is not None:
            levels[job_id] = ("interview", p.w_interview, interview.at)
    return levels


def shadow_adjustment(
    title: str,
    company: str,
    base_score: int,
    history: FeedbackHistory,
    *,
    exclude_job_id: str | None = None,
    tier1: bool = False,
    params: LoopParams = LoopParams(),  # noqa: B008 - frozen dataclass, safe default
    _levels: Mapping[str, tuple[str, float, datetime | None]] | None = None,
) -> ShadowResult:
    """Compute the score the scorer would give a job, with its evidence.

    Pure: never changes ``relevance_score``. Records with no timestamp and
    records of ``exclude_job_id`` are ignored. ``_levels`` is private to
    ``run_shadow_pass``: the outcome levels it built once for the whole pass
    (they depend on the history and params only); None builds them here.
    """
    p = params
    now = history.now
    j_tokens = tokenize_title(title)
    j_company = normalize_key(company or "")

    def make_act(
        kind: Literal["reject", "advance"],
        rec_title: str,
        rec_company: str,
        reason: str | None,
        at: datetime,
        weight: float = 1.0,
        level: str = "",
    ) -> _Act:
        age = max(0.0, (now - at).total_seconds() / 86400.0)
        return _Act(
            kind,
            normalize_key(rec_title),
            normalize_key(rec_company),
            rec_title,
            rec_company,
            reason,
            at,
            age,
            weight,
            level,
        )

    def weighted_decay(act: _Act) -> float:
        return act.weight * 0.5 ** (act.age_days / p.half_life_days)

    role_rejects: list[_Act] = []
    company_rejects: list[_Act] = []
    any_reject = False
    for r in history.rejects:
        if r.at is None or r.job_id == exclude_job_id:
            continue
        scope = history.scopes.get(r.reason, "none")
        if scope not in ("role", "company"):
            continue
        any_reject = True
        act = make_act("reject", r.title, r.company, r.reason, r.at)
        if scope == "role":
            role_rejects.append(act)
        elif company_matches(r.company, company):
            company_rejects.append(act)

    # An outcome re-weights, and may re-date, the advance its job already has.
    # One without an advance of its own adds nothing, and ``exclude_job_id``
    # drops the job's outcomes with its advance.
    levels = _levels if _levels is not None else _outcome_levels(history.outcomes, p)
    advances: list[_Act] = []
    for a in history.advances:
        if a.at is None or a.job_id == exclude_job_id:
            continue
        level, weight, dated = levels.get(a.job_id, ("", 1.0, None))
        at = max(a.at, dated) if (p.date_by_outcome and dated is not None) else a.at
        advances.append(make_act("advance", a.title, a.company, None, at, weight, level))

    # Role evidence: role rejects and advances on neighbouring titles.
    role_acts = _latest_per_key(
        act
        for act in (*role_rejects, *advances)
        if is_neighbor(j_tokens, tokenize_title(act.title), history.idf, p.theta, corpus_size=history.corpus_size)
    )
    role_reject_keys = [a for a in role_acts if a.kind == "reject"]
    role_advance_keys = [a for a in role_acts if a.kind == "advance"]
    role_r = sum(weighted_decay(a) for a in role_reject_keys)
    role_a = sum(weighted_decay(a) for a in role_advance_keys)
    n = len(role_reject_keys)
    denom = role_r + p.k * role_a
    share = role_r / denom if denom > 0 else 0.0

    if n >= p.strong_n and share >= p.strong_share and role_r >= p.strong_r:
        role_delta = -2
    elif n >= p.mild_n and share >= p.mild_share and role_r >= p.mild_r:
        role_delta = -1
    else:
        role_delta = 0

    target_cap = is_target_title(j_tokens, history.target_lines)
    if target_cap:
        role_delta = max(role_delta, -1)
        if role_a > 0:
            role_delta = 0

    # Company evidence: company-scope rejects and advances at J's company.
    company_acts = _latest_per_key(
        act for act in (*company_rejects, *(a for a in advances if a.company_key == j_company and j_company))
    )
    company_reject_keys = [a for a in company_acts if a.kind == "reject"]
    company_advance_keys = [a for a in company_acts if a.kind == "advance"]
    company_c = max(
        0.0,
        sum(weighted_decay(a) for a in company_reject_keys)
        - p.k * sum(weighted_decay(a) for a in company_advance_keys),
    )
    company_n = len(company_reject_keys)
    if company_c >= p.company_strong_c:
        company_delta = -2
    elif company_c >= p.company_mild_c:
        company_delta = -1
    else:
        company_delta = 0

    total = max(-p.max_total_drop, role_delta + company_delta)
    would = max(base_score + total, min(base_score, p.floor_score))
    if base_score >= p.high_base:
        would = max(would, p.high_floor)
    tier1_fired = False
    if tier1:
        floored = max(would, min(base_score, p.tier1_floor))
        tier1_fired = floored != would
        would = floored
    delta = would - base_score

    status: Literal["no_history", "no_match", "below_threshold", "would_lower"]
    if not any_reject:
        status = "no_history"
    elif n == 0 and company_n == 0 and role_a == 0 and not company_advance_keys:
        status = "no_match"
    elif delta == 0:
        status = "below_threshold"
    else:
        status = "would_lower"

    contributing: dict[tuple[str, str, str], _Act] = {}
    for act in (*role_acts, *company_acts):
        contributing.setdefault((act.kind, act.title_key, act.company_key), act)
    # An advance with an outcome level adds it and the time the row is counted from (the outcome's
    # time when it re-dated the advance), so a new interview, or one undone and entered again, rewrites the row.
    # A reject's reason is stored in the evidence and quoted in the weekly push,
    # so an edited reason must change the digest and get the row rewritten.
    key_digest = hashlib.sha256(
        json.dumps(
            sorted(
                f"{a.kind}|{a.title_key}|{a.company_key}|{a.reason or ''}"
                if a.kind == "reject"
                else f"{a.kind}|{a.title_key}|{a.company_key}" + (f"|{a.level}|{a.at.isoformat()}" if a.level else "")
                for a in contributing.values()
            )
        ).encode()
    ).hexdigest()[:16]
    # Rejects first, then advances, each youngest first: an advance, which an outcome
    # may re-date to a young age, never pushes a reject out of the stored list that
    # the job page and the weekly push quote (spec 11.5 decision 6).
    ordered = sorted(
        contributing.values(),
        key=lambda a: (a.kind != "reject", a.age_days, a.title_key, a.company_key),
    )
    neighbors = tuple(
        Neighbor(a.title, a.company, a.reason, a.kind, int(a.age_days), a.level or None)
        for a in ordered[: p.max_neighbors]
    )

    return ShadowResult(
        base=base_score,
        would_score=would,
        delta=delta,
        status=status,
        role_r=role_r,
        role_a=role_a,
        share=share,
        n=n,
        target_role_cap=target_cap,
        tier1_floor=tier1_fired,
        company_c=company_c,
        company_n=company_n,
        neighbors=neighbors,
        corpus_size=history.corpus_size,
        key_digest=key_digest,
    )


# --------------------------------------------------------------------------
# Database reader and the shared eligibility rule
# --------------------------------------------------------------------------

_NON_OPERATOR_STAGES = ("discovered", "enriched", "scored", "manual_review")
_ADVANCE_STAGES = ("prep_in_progress", "briefing_ready", "materials_drafted", "applied", "interview", "offer")


def no_operator_stage_clause(alias: str) -> str:
    """SQL: the job never moved to a stage only the operator can set.

    A row with an audit entry into any stage past ``scored`` was acted on by
    the operator, so its stored score and shadow values stay frozen. A reset
    back to ``scored`` does not undo that.
    """
    stages = ", ".join(f"'{s}'" for s in _NON_OPERATOR_STAGES)
    return (
        f"NOT EXISTS (SELECT 1 FROM audit_log a WHERE a.job_id = {alias}.id AND a.field_changed = 'stage' "
        f"AND a.new_value NOT IN ({stages}))"
    )


# The audit field that records the operator's "this one's fine" on a lowered job.
KEPT_FIELD = "learned_adjustment"


def no_kept_mark_clause(alias: str) -> str:
    """SQL: the operator never marked this job's lowered score as fine.

    ``scored_by`` alone is not enough: a later re-score resets it to ``llm``.
    """
    return f"NOT EXISTS (SELECT 1 FROM audit_log m WHERE m.job_id = {alias}.id AND m.field_changed = '{KEPT_FIELD}')"


# WHERE body for the rows the shadow loop may adjust (alias ``j``).
ELIGIBLE_SQL = (
    "j.stage = 'scored' AND j.score_status = 'scored' AND j.scored_by = 'llm' "
    "AND j.synthetic = 0 AND (j.dupe_of = '' OR j.dupe_of IS NULL) "
    "AND j.llm_relevance_score IS NOT NULL AND " + no_operator_stage_clause("j") + " AND " + no_kept_mark_clause("j")
)

_REAL_JOB = REAL_JOB_SQL

_REJECTS_SQL = f"""
    SELECT f.job_id, f.title, f.company,
           CASE WHEN j.stage = 'rejected' THEN j.reject_reason ELSE f.reject_reason END,
           f.created_at
    FROM feedback_log f JOIN jobs j ON j.id = f.job_id
    WHERE {_REAL_JOB}
    ORDER BY f.id
"""

_ADV_STAGES_SQL = ", ".join(f"'{s}'" for s in _ADVANCE_STAGES)

_ADVANCE_EVENT_SQL = (
    f"((a.field_changed = 'stage' AND a.new_value IN ({_ADV_STAGES_SQL})) "
    f"OR (a.field_changed = '{KEPT_FIELD}' AND a.new_value = 'kept'))"
)

# A job also counts as an advance once the operator tapped "No, this one's fine" on its lowered score.
_ADVANCES_SQL = f"""
    SELECT j.id, j.title, j.company,
           (SELECT MIN(a.changed_at) FROM audit_log a
             WHERE a.job_id = j.id AND {_ADVANCE_EVENT_SQL}),
           j.created_at
    FROM jobs j
    WHERE {_REAL_JOB}
      AND (j.stage IN ({_ADV_STAGES_SQL})
           OR EXISTS (SELECT 1 FROM audit_log a
                       WHERE a.job_id = j.id AND {_ADVANCE_EVENT_SQL}))
    ORDER BY j.id
"""

# Every history read has an ORDER BY: ``ranking_inputs`` compares two reads, so row order must not depend on the plan.
_CORPUS_SQL = f"SELECT j.title FROM jobs j WHERE {_REAL_JOB} ORDER BY j.id"


def load_history(
    conn: sqlite3.Connection,
    *,
    now: datetime,
    scopes: Mapping[str, str],
    profile_text: str,
) -> FeedbackHistory:
    """Read the reject, advance, outcome and corpus sets the shadow loop learns from.

    Every set is joined to ``jobs`` with ``synthetic = 0`` and no dupe, so a
    synthetic or orphaned row is never read. Outcomes (interviews, offers and
    employer rejections) come from ``findajob.outcomes.job_outcomes``. Columns are read by position.
    A read error is logged as ``shadow_history_unavailable`` and re-raised:
    the caller decides what a missing history means.
    """
    try:
        reject_rows = conn.execute(_REJECTS_SQL).fetchall()
        advance_rows = conn.execute(_ADVANCES_SQL).fetchall()
        corpus_rows = conn.execute(_CORPUS_SQL).fetchall()
        outcome_records = job_outcomes(conn)
    except sqlite3.Error as exc:
        log_event("shadow_history_unavailable", error=str(exc))
        raise
    rejects = [RejectRecord(r[0], r[1] or "", r[2] or "", r[3] or "", parse_utc(r[4])) for r in reject_rows]
    advances = [AdvanceRecord(r[0], r[1] or "", r[2] or "", parse_utc(r[3] or r[4])) for r in advance_rows]
    return FeedbackHistory.from_records(
        rejects,
        advances,
        [r[0] or "" for r in corpus_rows],
        scopes,
        target_role_text=profile_text,
        now=now,
        outcomes=outcome_records,
    )


# --------------------------------------------------------------------------
# The shadow pass, its switch and the read helpers
# --------------------------------------------------------------------------

_PASS_COMMIT_EVERY = 100
_MODE_ENV = "FINDAJOB_LEARNED_ADJUSTMENT"
_FRESH_TRIES = 3  # ``on``: passes that may start over because the history changed while they ranked


class StaleHistory(Exception):
    """The ranking inputs changed after this pass read them; the pass wrote nothing."""


def ranking_inputs(history: FeedbackHistory, tier1_companies: Sequence[str]) -> tuple[Any, ...]:
    """Everything a ranking reads, as one comparable value: the history without its clock, and the Tier 1 names.

    Two rankings with equal values give the same would-score for every row whose
    own guard still holds. ``now`` is left out: it moves with the clock, not with
    the operator's acts.
    """
    return (
        history.rejects,
        history.advances,
        tuple(sorted(history.idf.items())),
        history.corpus_size,
        tuple(sorted(history.scopes.items())),
        history.target_lines,
        history.outcomes,
        tuple(tier1_companies),
    )


def learned_adjustment_mode() -> str:
    """``"on"``, ``"shadow"`` or ``"off"``, read from ``FINDAJOB_LEARNED_ADJUSTMENT`` on every call.

    Unset or empty means shadow. Only ``on`` lets the loop change a score. An
    unknown value logs ``learned_adjustment_invalid`` and counts as off.
    """
    raw = os.environ.get(_MODE_ENV, "").strip().lower()
    if raw in ("", "shadow"):
        return "shadow"
    if raw == "on":
        return "on"
    if raw == "off":
        return "off"
    log_event("learned_adjustment_invalid", value=raw)
    return "off"


@dataclass(frozen=True)
class ShadowPassSummary:
    eligible: int
    would_lower: int
    would_drop_below_7: int
    written: int
    lowered: int = 0
    score_writes: int = 0  # relevance_score changes this pass, both directions (``on`` only)
    moved_down: int = 0  # of those, scores lowered this pass
    moved_up: int = 0  # of those, scores raised back this pass (evidence gone)


def _evidence_changed(stored_raw: str | None, new: Mapping[str, Any]) -> bool:
    """True when the stored evidence is missing, unreadable or differs in a compared field.

    ``age_days`` and ``computed_at`` move with the clock and are not compared.
    """
    stored = read_evidence(stored_raw)
    if stored is None:
        return True
    return any(stored.get(k) != new.get(k) for k in ("delta", "status", "key_digest", "v"))


# The guard every loop write repeats: the row is still an LLM-scored ``scored``
# row that no operator act has frozen, with the AI score read when computed.
_GUARD_SQL = (
    "id=:id AND stage='scored' AND score_status='scored' AND scored_by='llm' "
    "AND llm_relevance_score=:base AND relevance_score IS :read_rel "
    "AND " + no_operator_stage_clause("jobs") + " AND " + no_kept_mark_clause("jobs")
)


def run_shadow_pass(
    conn: sqlite3.Connection,
    history: FeedbackHistory,
    *,
    mode: str = "shadow",
    tier1_companies: Sequence[str] = (),
    params: LoopParams = LoopParams(),  # noqa: B008 - frozen dataclass, safe default
    at: str | None = None,
    log: bool = True,
    still_fresh: Callable[[sqlite3.Connection], bool] | None = None,
) -> ShadowPassSummary:
    """Store the would-score evidence on every eligible job; in ``on`` mode also apply it.

    Every row is computed in memory before the first write. A write happens only
    when the evidence changed (or, in ``on``, when ``relevance_score`` differs
    from the would-score), and only if the row is still an LLM-scored ``scored``
    row with the AI score and relevance read here: a row that moved on in the
    meantime is left alone. In ``shadow`` it writes ``shadow_adjustment`` and
    ``shadow_evidence`` only, with no audit entry, committed in batches. In ``on``
    it also writes ``relevance_score``, with one ``scorer_loop`` audit row per
    score that moved, all in one transaction and one commit. It never touches
    ``updated_at`` or ``stage_updated``, and makes no feedback entry or LLM call.

    ``still_fresh`` (``on`` only) is asked, after ``BEGIN IMMEDIATE`` and before
    any write, whether the inputs this ranking used are still current. If not,
    the pass rolls back, writes nothing and raises :class:`StaleHistory`, so a
    pass never writes a score ranked from inputs older than another
    connection's commit (#1391).
    """
    if mode not in ("shadow", "on"):
        raise ValueError(f"run_shadow_pass mode must be 'shadow' or 'on', not {mode!r}")
    started = time.monotonic()
    apply = mode == "on"
    rows = conn.execute(
        "SELECT j.id, j.title, j.company, j.llm_relevance_score, j.shadow_adjustment, j.shadow_evidence, "
        f"j.relevance_score FROM jobs j WHERE {ELIGIBLE_SQL}"
    ).fetchall()

    would_lower = 0
    would_drop_below_7 = 0
    pending: list[tuple[int, str, str, int, int | None, int]] = []
    levels = _outcome_levels(history.outcomes, params)
    for row in rows:
        job_id, title, company, base = row[0], row[1] or "", row[2] or "", int(row[3])
        read_rel = row[6]
        result = shadow_adjustment(
            title,
            company,
            base,
            history,
            exclude_job_id=job_id,
            tier1=is_tier1(company, tier1_companies),
            params=params,
            _levels=levels,
        )
        if result.status == "would_lower":
            would_lower += 1
        if base >= 7 and result.would_score < 7:
            would_drop_below_7 += 1
        evidence = result.evidence(history.now, mode=mode)
        if _evidence_changed(row[5], evidence) or (apply and read_rel != result.would_score):
            pending.append((result.delta, json.dumps(evidence), job_id, base, read_rel, result.would_score))

    locked = False
    if apply and still_fresh is not None:
        if conn.in_transaction:
            conn.commit()  # the caller's own finished work: never folded into, or rolled back with, this pass
        conn.execute("BEGIN IMMEDIATE")
        locked = True

    written = 0
    score_writes = 0
    moved_down = 0
    moved_up = 0
    in_batch = 0
    try:
        if still_fresh is not None and locked and not still_fresh(conn):
            conn.rollback()
            raise StaleHistory
        for delta, evidence_json, job_id, base, read_rel, would in pending:
            if apply:
                cur = conn.execute(
                    "UPDATE jobs SET relevance_score=:would, shadow_adjustment=:delta, shadow_evidence=:ev "
                    f"WHERE {_GUARD_SQL}",
                    {
                        "would": would,
                        "delta": delta,
                        "ev": evidence_json,
                        "id": job_id,
                        "base": base,
                        "read_rel": read_rel,
                    },
                )
                if cur.rowcount == 1 and would != read_rel:
                    write_audit(
                        conn, job_id, "relevance_score", read_rel, would, changed_by="scorer_loop", commit=False
                    )
                    score_writes += 1
                    if read_rel is not None and would < read_rel:
                        moved_down += 1
                    else:
                        moved_up += 1
            else:
                cur = conn.execute(
                    "UPDATE jobs SET shadow_adjustment=?, shadow_evidence=? "
                    "WHERE id=? AND stage='scored' AND scored_by='llm' AND llm_relevance_score=?",
                    (delta, evidence_json, job_id, base),
                )
            written += cur.rowcount
            in_batch += cur.rowcount
            # ``on`` commits once: a mid-pass commit would let another writer in before the last score lands.
            if not apply and in_batch >= _PASS_COMMIT_EVERY:
                conn.commit()
                in_batch = 0
        conn.commit()
    except BaseException:
        if locked and conn.in_transaction:
            conn.rollback()  # our own BEGIN IMMEDIATE: never left open for the caller to clean up
        raise

    lowered = int(
        conn.execute(f"SELECT COUNT(*) FROM jobs j WHERE {ELIGIBLE_SQL} AND {LOWERED_SQL('j')}").fetchone()[0]
    )
    summary = ShadowPassSummary(
        eligible=len(rows),
        would_lower=would_lower,
        would_drop_below_7=would_drop_below_7,
        written=written,
        lowered=lowered,
        score_writes=score_writes,
        moved_down=moved_down,
        moved_up=moved_up,
    )
    if not log:
        return summary
    extra: dict[str, Any] = {} if at is None else {"at": at}
    log_event(
        "shadow_pass_complete",
        eligible=summary.eligible,
        would_lower=summary.would_lower,
        would_drop_below_7=summary.would_drop_below_7,
        written=summary.written,
        mode=mode,
        lowered=summary.lowered,
        score_writes=summary.score_writes,
        moved_down=summary.moved_down,
        moved_up=summary.moved_up,
        loop_version=LOOP_VERSION,
        corpus_size=history.corpus_size,
        outcome_records=len(history.outcomes),
        duration_ms=int((time.monotonic() - started) * 1000),
        **extra,
    )
    return summary


def restore_llm_scores(conn: sqlite3.Connection) -> int:
    """Put every lowered, still-eligible job back at its AI score. Returns the count restored.

    Needs no history and no LLM. Each restore writes one ``scorer_loop`` audit row
    in the same transaction, committed in batches of 100. A row that changed since
    it was read is left alone.
    """
    rows = conn.execute(
        f"SELECT j.id, j.llm_relevance_score, j.relevance_score FROM jobs j WHERE {ELIGIBLE_SQL} AND {LOWERED_SQL('j')}"
    ).fetchall()
    restored = 0
    in_batch = 0
    for job_id, llm, read_rel in rows:
        cur = conn.execute(
            "UPDATE jobs SET relevance_score=llm_relevance_score "
            f"WHERE {_GUARD_SQL} AND relevance_score < llm_relevance_score",
            {"id": job_id, "base": llm, "read_rel": read_rel},
        )
        if cur.rowcount == 1:
            write_audit(conn, job_id, "relevance_score", read_rel, llm, changed_by="scorer_loop", commit=False)
            restored += 1
            in_batch += 1
            if in_batch >= _PASS_COMMIT_EVERY:
                conn.commit()
                in_batch = 0
    conn.commit()
    return restored


@dataclass(frozen=True)
class RecomputeSummary:
    mode: str
    restored: int  # lowered jobs put back at their AI score
    lowered: int  # eligible jobs still ranked below their AI score afterwards
    score_writes: int  # score changes this call, lowered and raised back (``on`` only)
    ranked_lower: int  # jobs whose score this call lowered (``on`` only)
    written: int  # jobs whose evidence or score was written
    evidence: bool  # whether the evidence/apply pass ran


def recompute(
    conn: sqlite3.Connection,
    *,
    mode: str,
    profile_text: str | Callable[[], str],
    scopes: Mapping[str, str] | Callable[[], Mapping[str, str]],
    now: datetime,
    at: str,
    evidence: bool = True,
    log: bool = True,
) -> RecomputeSummary:
    """Bring every eligible job's score in line with ``mode`` (D5). Commits its own writes.

    ``off``: restore. ``shadow``: restore, then the evidence pass when ``evidence``.
    ``on``: apply. ``profile_text`` and ``scopes`` may be given as callables, read
    only when the pass needs them: ``off`` never reads them, and ``shadow`` reads
    them after the restore has committed, so a missing profile or a bad scope can
    stop the evidence pass but never the restore. Exceptions are not caught: the
    caller (triage, the command, a web hook) decides.

    In ``on`` the pass ranks outside any lock, then opens ``BEGIN IMMEDIATE``,
    reads its inputs again (history, scopes, profile-derived lines and Tier 1
    names; not the clock) and writes only if they equal the ones it ranked from
    (:func:`ranking_inputs`). A commit that changes none of them, such as view
    state or a cost row, does not stop it. If they changed, it releases the lock
    and ranks again, up to ``_FRESH_TRIES`` times; when every try is overtaken it
    writes no score and logs ``learned_recompute_stale``.

    Logs one ``learned_recompute_complete`` event (``mode``, ``at``, ``restored``,
    ``lowered``, ``score_writes``, ``ranked_lower``, ``evidence``) and, when the
    evidence pass runs, ``shadow_pass_complete``. ``log=False`` suppresses these
    (a dry run). In ``on``, ``restored`` counts scores raised back this call.
    """
    from findajob.profile import target_company_names, target_role_text

    def _profile() -> str:
        return profile_text() if callable(profile_text) else profile_text

    def _scopes() -> Mapping[str, str]:
        return scopes() if callable(scopes) else scopes

    mode = mode if mode in ("shadow", "on") else "off"
    restored = 0
    summary: ShadowPassSummary | None = None
    if mode != "on":
        restored = restore_llm_scores(conn)
    if mode == "shadow" and evidence:
        text, scope_map = _profile(), _scopes()
        history = load_history(conn, now=now, scopes=scope_map, profile_text=target_role_text(text))
        summary = run_shadow_pass(
            conn, history, mode="shadow", at=at, tier1_companies=target_company_names(text), log=log
        )
    elif mode == "on":

        def _inputs(c: sqlite3.Connection) -> tuple[FeedbackHistory, list[str]]:
            # Read on every call: a retry follows a reject-reasons save that landed mid-pass.
            text, scope_map = _profile(), _scopes()
            history = load_history(c, now=now, scopes=scope_map, profile_text=target_role_text(text))
            return history, target_company_names(text)

        for _ in range(_FRESH_TRIES):
            history, tier1 = _inputs(conn)
            used = ranking_inputs(history, tier1)

            def _unchanged(c: sqlite3.Connection, used: tuple[Any, ...] = used) -> bool:
                # Under the write lock: re-read the inputs and compare. Any other commit (view state, a cost
                # row) leaves them equal and the pass writes; only a change the ranking reads re-ranks.
                return ranking_inputs(*_inputs(c)) == used

            try:
                summary = run_shadow_pass(
                    conn, history, mode="on", at=at, tier1_companies=tier1, log=log, still_fresh=_unchanged
                )
            except StaleHistory:
                continue
            restored = summary.moved_up
            break
        else:
            if log:
                log_event("learned_recompute_stale", at=at, tries=_FRESH_TRIES)
    lowered = (
        summary.lowered
        if summary is not None
        else int(conn.execute(f"SELECT COUNT(*) FROM jobs j WHERE {ELIGIBLE_SQL} AND {LOWERED_SQL('j')}").fetchone()[0])
    )
    result = RecomputeSummary(
        mode=mode,
        restored=restored,
        lowered=lowered,
        score_writes=summary.score_writes if summary else 0,
        ranked_lower=summary.moved_down if summary else 0,
        written=summary.written if summary else 0,
        evidence=summary is not None,
    )
    if log:
        log_event(
            "learned_recompute_complete",
            mode=mode,
            at=at,
            restored=restored,
            lowered=lowered,
            score_writes=result.score_writes,
            ranked_lower=result.ranked_lower,
            evidence=result.evidence,
        )
    return result


def read_evidence(raw: str | None) -> dict[str, Any] | None:
    """Parse stored ``shadow_evidence``; None for NULL, invalid JSON or a non-object."""
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


@dataclass(frozen=True)
class TurnedDown:
    """How often, and by which jobs, the operator turned down this kind of job."""

    count: int
    examples: tuple[tuple[str, str], ...]


def _neighbor_list(evidence: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw = evidence.get("neighbors")
    return [nb for nb in raw if isinstance(nb, dict)] if isinstance(raw, list) else []


def _evidence_count(evidence: Mapping[str, Any], section: str) -> int:
    value = evidence.get(section)
    n = value.get("n", 0) if isinstance(value, dict) else 0
    return n if isinstance(n, int) else 0


def turned_down_summary(evidence: dict[str, Any] | None) -> TurnedDown | None:
    """Data for the "turned down before" sentence; None unless the loop would lower the job."""
    if evidence is None or evidence.get("status") != "would_lower":
        return None
    count = _evidence_count(evidence, "role") + _evidence_count(evidence, "company")
    examples = tuple(
        (str(nb.get("title") or ""), str(nb.get("company") or ""))
        for nb in _neighbor_list(evidence)
        if nb.get("kind") == "reject"
    )[:3]
    return TurnedDown(count=count, examples=examples)


@dataclass(frozen=True)
class WeeklySummary:
    """New jobs of the last days that the loop would lower, and the commonest reason."""

    count: int
    top_reason: str | None


def _most_common(items: Iterable[str]) -> str | None:
    counts = Counter(items)
    if not counts:
        return None
    return min(counts, key=lambda k: (-counts[k], k))


def weekly_summary(
    conn: sqlite3.Connection, *, now: datetime, days: int = 7, lowered_only: bool = False
) -> WeeklySummary | None:
    """Count eligible jobs created in the last ``days`` days whose evidence says would_lower.

    With ``lowered_only`` a row also has to be lowered right now (a restore, a mode
    switch before the first apply, or a re-score can leave would_lower evidence on a row whose
    score is not lowered).
    """
    cutoff = now - timedelta(days=days)
    rows = conn.execute(
        f"SELECT j.created_at, j.shadow_evidence FROM jobs j WHERE {ELIGIBLE_SQL} AND j.shadow_evidence IS NOT NULL"
        + (f" AND {LOWERED_SQL('j')}" if lowered_only else "")
    ).fetchall()
    count = 0
    per_row: list[str] = []
    for created_at, raw in rows:
        evidence = read_evidence(raw)
        if evidence is None or evidence.get("status") != "would_lower":
            continue
        created = parse_utc(created_at)
        if created is None or created < cutoff:
            continue
        count += 1
        reasons = [
            nb["reason"]
            for nb in _neighbor_list(evidence)
            if nb.get("kind") == "reject" and isinstance(nb.get("reason"), str) and nb["reason"]
        ]
        top = _most_common(reasons)
        if top is not None:
            per_row.append(top)
    if count == 0:
        return None
    return WeeklySummary(count=count, top_reason=_most_common(per_row))
