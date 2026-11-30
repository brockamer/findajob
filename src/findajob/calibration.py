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
from bisect import bisect_right
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal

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
        if len(self.band_labels) != len(self.band_starts) + 1:
            raise ValueError("band_labels must be one longer than band_starts")
        if any(a >= b for a, b in zip(self.band_starts, self.band_starts[1:], strict=False)):
            raise ValueError("band_starts must be strictly increasing")
        if not self.z_critical > 0:
            raise ValueError("z_critical must be positive")
        for name in ("min_band_jobs", "min_total_jobs", "min_total_interviews", "no_reply_days"):
            if getattr(self, name) < 1:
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
