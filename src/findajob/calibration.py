"""Do higher scores lead to interviews? A calibration check on decided jobs (#1339).

The pure core of this module takes ``(score, outcome)`` pairs and returns
per-band counts and a verdict. It reads no database, no config and calls no LLM,
so the #1331 harness can run it on made-up data with the same
``CalibrationParams`` the page uses. The in-instance reader that builds those
pairs from findajob's own records is the only part that touches the database.
Nothing here writes.

The verdict is a Cochran-Armitage trend test over the readable bands (those
with enough jobs), behind gates on the total jobs and total interviews. An offer
counts as an interview. The null error rate of this rule is pinned by
``tests/test_calibration_bands.py``.

This is a lower layer: it imports only ``findajob.outcomes`` and
``findajob.timeutil``, and never ``scoring_loop``.
"""

from __future__ import annotations

import math
import sqlite3
from bisect import bisect_right
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from findajob.outcomes import PRE_INTERVIEW, REAL_JOB_SQL, job_outcomes
from findajob.timeutil import parse_utc

__all__ = [
    "OFFER",
    "INTERVIEW",
    "NO_INTERVIEW",
    "OUTCOMES",
    "Verdict",
    "CalibrationParams",
    "DEFAULT_PARAMS",
    "Band",
    "Bands",
    "band_index",
    "trend_z",
    "calibration_bands",
    "DecidedJob",
    "DecidedSet",
    "ScoreCheck",
    "decided_jobs",
    "score_check",
]

OFFER = "offer"
INTERVIEW = "interview"
NO_INTERVIEW = "no_interview"
OUTCOMES = frozenset({OFFER, INTERVIEW, NO_INTERVIEW})

Verdict = Literal["yes", "no_clear_difference", "opposite", "not_enough"]


@dataclass(frozen=True)
class CalibrationParams:
    """Band edges and verdict gates. Shared with the #1331 harness."""

    band_labels: tuple[str, ...] = ("6 or lower", "7", "8", "9–10")
    band_starts: tuple[int, ...] = (7, 8, 9)  # <7 -> 0, 7 -> 1, 8 -> 2, >=9 -> 3
    min_band_jobs: int = 5
    min_total_jobs: int = 30
    min_total_interviews: int = 5
    z_critical: float = 1.96
    no_reply_days: int = 30

    def __post_init__(self) -> None:
        if not self.band_starts:
            raise ValueError("band_starts needs at least one edge (two bands)")
        if len(self.band_labels) != len(self.band_starts) + 1:
            raise ValueError("band_labels must be one longer than band_starts")
        if any(a >= b for a, b in zip(self.band_starts, self.band_starts[1:], strict=False)):
            raise ValueError("band_starts must be strictly increasing")
        if not self.z_critical > 0:
            raise ValueError("z_critical must be positive")
        for name in ("min_band_jobs", "min_total_jobs", "min_total_interviews", "no_reply_days"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be at least 1")


DEFAULT_PARAMS = CalibrationParams()


def band_index(score: int, params: CalibrationParams = DEFAULT_PARAMS) -> int:
    """The band a score falls in: the number of band starts at or below it."""
    return bisect_right(params.band_starts, score)


def trend_z(bands: Sequence[tuple[int, int]]) -> float:
    """Cochran-Armitage trend z over ``(jobs, interviews)`` pairs.

    Weights run 0..m-1 over the bands given, so a caller that drops an unreadable
    band leaves no gap. Returns 0.0 when nothing can be tested: no jobs, no
    interviews, every job an interview, or zero variance.
    """
    total = sum(n for n, _ in bands)
    hits = sum(k for _, k in bands)
    if total == 0 or hits == 0 or hits == total:
        return 0.0
    p = hits / total
    t = sum(w * (k - n * p) for w, (n, k) in enumerate(bands))
    swn = sum(w * n for w, (n, _) in enumerate(bands))
    sw2n = sum(w * w * n for w, (n, _) in enumerate(bands))
    v = p * (1 - p) * (sw2n - swn * swn / total)
    if v <= 0:
        return 0.0
    return t / math.sqrt(v)


@dataclass(frozen=True)
class Band:
    """One score band. ``interviews`` includes offers."""

    label: str
    index: int
    jobs: int
    interviews: int
    offers: int
    readable: bool

    @property
    def interview_rate(self) -> float | None:
        return self.interviews / self.jobs if self.jobs else None

    @property
    def offer_rate(self) -> float | None:
        return self.offers / self.jobs if self.jobs else None


@dataclass(frozen=True)
class Bands:
    """Every band, the totals over all of them, and the verdict.

    ``z`` is ``None`` exactly when ``verdict`` is ``"not_enough"``.
    """

    bands: tuple[Band, ...]
    jobs: int
    interviews: int
    offers: int
    z: float | None
    verdict: Verdict


def calibration_bands(
    rows: Iterable[tuple[int, str]],
    params: CalibrationParams = DEFAULT_PARAMS,
) -> Bands:
    """Band ``(score, outcome)`` pairs and say whether higher scores lead to interviews.

    ``outcome`` is ``offer``, ``interview`` or ``no_interview``; an offer counts as
    an interview. The verdict is ``not_enough`` unless at least two bands are
    readable, and the totals over all bands reach the job and interview gates.
    Otherwise it follows the trend z over the readable bands (``yes`` at or above
    ``z_critical``, ``opposite`` at or below its negative). Row order does not matter.
    """
    n_bands = len(params.band_labels)
    jobs = [0] * n_bands
    interviews = [0] * n_bands
    offers = [0] * n_bands
    for score, outcome in rows:
        if isinstance(score, bool) or not isinstance(score, int):
            raise TypeError(f"score must be an int, got {score!r}")
        if outcome not in OUTCOMES:
            raise ValueError(f"unknown outcome {outcome!r}")
        i = band_index(score, params)
        jobs[i] += 1
        if outcome != NO_INTERVIEW:
            interviews[i] += 1
        if outcome == OFFER:
            offers[i] += 1
    bands = tuple(
        Band(
            label=params.band_labels[i],
            index=i,
            jobs=jobs[i],
            interviews=interviews[i],
            offers=offers[i],
            readable=jobs[i] >= params.min_band_jobs,
        )
        for i in range(n_bands)
    )
    total_jobs = sum(jobs)
    total_interviews = sum(interviews)
    readable = [b for b in bands if b.readable]
    z: float | None = None
    verdict: Verdict = "not_enough"
    if len(readable) >= 2 and total_jobs >= params.min_total_jobs and total_interviews >= params.min_total_interviews:
        z = trend_z([(b.jobs, b.interviews) for b in readable])
        verdict = "yes" if z >= params.z_critical else "opposite" if z <= -params.z_critical else "no_clear_difference"
    return Bands(
        bands=bands,
        jobs=total_jobs,
        interviews=total_interviews,
        offers=sum(offers),
        z=z,
        verdict=verdict,
    )


@dataclass(frozen=True)
class DecidedJob:
    """One job whose answer is known. ``would_score`` is ``llm + shadow_adjustment``."""

    job_id: str
    outcome: str
    relevance_score: int | None
    llm_relevance_score: int | None
    would_score: int | None


@dataclass(frozen=True)
class DecidedSet:
    """Decided jobs and the ids of applied jobs still waiting for an answer, both sorted."""

    decided: tuple[DecidedJob, ...]
    waiting: tuple[str, ...]


@dataclass(frozen=True)
class ScoreCheck:
    """The check by each score. The page uses ``relevance`` only.

    ``llm_score`` and ``would_score`` are measurement data for #1331 and the
    switch-on check; they are never shown on the board (spec section 3.8).
    """

    relevance: Bands
    llm_score: Bands
    would_score: Bands
    waiting: int


_OUTCOME_STAGES_SQL = "'interview', 'offer', 'not_selected'"

# The same candidate predicate ``outcomes._OUTCOMES_SQL`` uses, plus applied jobs.
_JOBS_SQL = f"""
    SELECT j.id, j.stage, j.relevance_score, j.llm_relevance_score, j.shadow_adjustment,
           j.stage_updated, j.updated_at
    FROM jobs j
    WHERE {REAL_JOB_SQL}
      AND (j.stage = 'applied'
           OR j.stage IN ({_OUTCOME_STAGES_SQL})
           OR EXISTS (SELECT 1 FROM audit_log x
                       WHERE x.job_id = j.id AND x.field_changed = 'stage'
                         AND (x.new_value IN ({_OUTCOME_STAGES_SQL}) OR x.old_value IN ({_OUTCOME_STAGES_SQL}))))
    ORDER BY j.id
"""

_APPLIED_STAGE_ROWS_SQL = f"""
    SELECT a.job_id, a.new_value, a.changed_at
    FROM audit_log a JOIN jobs j ON j.id = a.job_id
    WHERE {REAL_JOB_SQL} AND j.stage = 'applied' AND a.field_changed = 'stage'
    ORDER BY a.job_id, a.changed_at, a.id
"""

# A row into one of these ends the application in flight (an un-apply, or a Regenerate
# from any stage); the next row into applied is a new application.
_LEAVES_APPLIED = PRE_INTERVIEW - {"applied", "response_received"}


def _applied_dates(conn: sqlite3.Connection) -> dict[str, datetime | None]:
    """The applied time of each applied-stage job, replayed from its stage rows.

    The first row into ``applied`` sets it when none stands; any row into a
    pre-interview stage clears it, whatever the old stage, so a job withdrawn or turned
    down, rebuilt and applied to again dates from the new application. A restore
    straight back into ``applied`` never re-dates. ``changed_by`` is not read. A job
    whose rows leave no date is absent; an unparseable timestamp leaves ``None``, and
    the caller falls back to ``stage_updated``, then ``updated_at``.
    """
    dates: dict[str, datetime | None] = {}
    standing: set[str] = set()
    for job_id, new, changed_at in conn.execute(_APPLIED_STAGE_ROWS_SQL):
        if new in _LEAVES_APPLIED:
            standing.discard(job_id)
            dates.pop(job_id, None)
        if new == "applied" and job_id not in standing:
            standing.add(job_id)
            dates[job_id] = parse_utc(changed_at)
    return dates


def decided_jobs(
    conn: sqlite3.Connection,
    *,
    now: datetime | None = None,
    params: CalibrationParams = DEFAULT_PARAMS,
) -> DecidedSet:
    """The jobs whose answer is known, and the applied jobs still waiting. Reads only.

    One outcome per job: an offer, else an interview (an employer's rejection after
    an interview still counts as one), else ``no_interview`` (an employer rejection
    alone, or no reply ``params.no_reply_days`` or more after applying). A job with
    a standing outcome counts whatever its stage; any other job counts only while
    its stage is ``applied``. Synthetic rows and duplicates never count. ``now`` is
    an aware UTC test seam.
    """
    if now is None:
        now = datetime.now(UTC)
    elif now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    kinds: dict[str, set[str]] = {}
    for rec in job_outcomes(conn):
        kinds.setdefault(rec.job_id, set()).add(rec.kind)
    rows = conn.execute(_JOBS_SQL).fetchall()
    dates = _applied_dates(conn)
    cutoff = timedelta(days=params.no_reply_days)
    decided: list[DecidedJob] = []
    waiting: list[str] = []
    for job_id, stage, rel, llm, adj, stage_updated, updated_at in rows:
        outcome: str | None = None
        if job_id in kinds:
            have = kinds[job_id]
            outcome = OFFER if "offer" in have else INTERVIEW if "interview" in have else NO_INTERVIEW
        elif stage == "applied":
            applied_at = dates.get(job_id) or parse_utc(stage_updated) or parse_utc(updated_at)
            if applied_at is not None and now - applied_at >= cutoff:
                outcome = NO_INTERVIEW
            else:
                waiting.append(job_id)
                continue
        else:
            continue
        would = llm + (adj or 0) if llm is not None else None
        decided.append(DecidedJob(job_id, outcome, rel, llm, would))
    decided.sort(key=lambda d: d.job_id)
    waiting.sort()
    return DecidedSet(tuple(decided), tuple(waiting))


def _banded(decided: Iterable[DecidedJob], field: str, params: CalibrationParams) -> Bands:
    rows = [(score, d.outcome) for d in decided if (score := getattr(d, field)) is not None]
    return calibration_bands(rows, params)


def score_check(
    conn: sqlite3.Connection,
    *,
    now: datetime | None = None,
    params: CalibrationParams = DEFAULT_PARAMS,
) -> ScoreCheck:
    """Band the decided jobs by ``relevance_score``, ``llm_relevance_score`` and the would-score.

    Reads only. The page uses ``relevance`` only; the other two are measurement data
    for #1331 and the switch-on check, never shown. A decided job with a NULL score
    is left out of that score's bands. ``waiting`` counts every waiting job.
    """
    found = decided_jobs(conn, now=now, params=params)
    return ScoreCheck(
        relevance=_banded(found.decided, "relevance_score", params),
        llm_score=_banded(found.decided, "llm_relevance_score", params),
        would_score=_banded(found.decided, "would_score", params),
        waiting=len(found.waiting),
    )
