"""Verdict maths for the learning-loop eval (#1331).

Pure: no database, config or LLM access, no instance data and no ``cost_log`` row. It reads the
loop's constants from ``scoring_loop.LoopParams`` and nothing else.

The family is the unit. Jobs from one company and title family are scored
alike, so counting each job as independent would make every difference look
more certain than it is. Each family gives one number (its net count of jobs
that became right), and the test is a z-score over those numbers.

The control exists because a method that only lowers scores can look better
on this corpus without knowing anything: if the jobs sitting just above the
line are mostly poor fits, lowering a random handful of them already helps.
``lowering_excess`` measures how much better the method did than that random
lowering would, and ``lowering_verdict`` asks for that at a stricter bar.

Sample size, rule choice and false-win rates:
``docs/superpowers/experiments/2026-11-30-1331-eval-power.md``.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from findajob.scoring_loop import LoopParams

Verdict = Literal["better", "worse", "no_clear_difference", "not_beyond_random", "not_enough"]

LINE = 7
Z_CRITICAL = 1.96  # paired test: two-sided 5%
CONTROL_Z_CRITICAL = 2.58  # random-lowering control: one-sided
MIN_FAMILIES = 10  # fewer families with any difference gives "not_enough"
_DEFAULT_PARAMS = LoopParams()


@dataclass(frozen=True)
class PairRow:
    """One job scored twice: ``base`` by the reference method, ``new`` by the one under test."""

    family: str
    good_fit: bool
    base: int
    new: int


def is_right(score: int, good_fit: bool, *, line: int = LINE) -> bool:
    """A score is right when it sits on the correct side of the line for the job's true fit."""
    return (score >= line) == good_fit


def family_diffs(rows: Iterable[PairRow]) -> dict[str, int]:
    """Per family, how many more jobs the new method got right than the base did, sorted by family."""
    out: dict[str, int] = defaultdict(int)
    for r in rows:
        out[r.family] += is_right(r.new, r.good_fit) - is_right(r.base, r.good_fit)
    return dict(sorted(out.items()))


def family_z(values: Iterable[float], *, min_families: int = MIN_FAMILIES) -> float | None:
    """Sign-weighted z over families: zeros dropped, ``None`` when too few remain."""
    nz = [v for v in values if v]
    if len(nz) < min_families:
        return None
    return sum(nz) / math.sqrt(sum(v * v for v in nz))


def paired_verdict(diffs: Iterable[float]) -> Verdict:
    z = family_z(diffs)
    if z is None:
        return "not_enough"
    if z >= Z_CRITICAL:
        return "better"
    if z <= -Z_CRITICAL:
        return "worse"
    return "no_clear_difference"


def pool_scores(params: LoopParams = _DEFAULT_PARAMS, *, line: int = LINE) -> frozenset[int]:
    """Base scores 7..10 that the loop's lowest would-score can push below the line."""
    pool: set[int] = set()
    for s in range(line, 11):
        lowest = max(s - params.max_total_drop, min(s, params.floor_score))
        if s >= params.high_base:
            lowest = max(lowest, params.high_floor)
        if lowest < line:
            pool.add(s)
    return frozenset(pool)


def lowering_excess(rows: Iterable[PairRow], *, pool: frozenset[int]) -> dict[str, float]:
    """Per family, how far the rows the method pushed below the line beat random lowering.

    ``q`` is the poor-fit share of rows whose base score is in ``pool``: the
    hit rate a random lowering of those rows would have. Each moved row
    (base at or above the line, new below it) adds ``(not good_fit) - q``.
    """
    rows = list(rows)
    in_pool = [r for r in rows if r.base in pool]
    q = sum(not r.good_fit for r in in_pool) / len(in_pool) if in_pool else 0.0
    out: dict[str, float] = defaultdict(float)
    for r in rows:
        out[r.family] += 0.0
        if r.base >= LINE and r.new < LINE:
            out[r.family] += (not r.good_fit) - q
    return dict(sorted(out.items()))


def lowering_verdict(diffs: Iterable[float], excess: Iterable[float]) -> Verdict:
    """The paired verdict, but a "better" must also beat random lowering at the control's bar."""
    v = paired_verdict(diffs)
    if v != "better":
        return v
    z = family_z(excess, min_families=MIN_FAMILIES)
    return "better" if z is not None and z >= CONTROL_Z_CRITICAL else "not_beyond_random"
