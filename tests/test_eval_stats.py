"""Tests for findajob.evals.stats: the family-level verdict maths of the #1331 eval.

The made-up generator below is the one in the sample-size script of
docs/superpowers/experiments/2026-11-30-1331-eval-power.md. It builds
``PairRow`` objects and calls the production verdict functions, so the
false-win and power figures pinned here are figures of the shipped code.
The RNG must be used in the script's order or the figures do not hold.
"""

from __future__ import annotations

import math
import random
import time
from collections.abc import Sequence

import pytest

from findajob.evals import stats
from findajob.evals.stats import PairRow
from findajob.scoring_loop import LoopParams

# --------------------------------------------------------------------------
# Unit tests
# --------------------------------------------------------------------------


def test_is_right_at_the_line():
    assert stats.is_right(7, True)
    assert stats.is_right(6, False)
    assert not stats.is_right(6, True)
    assert not stats.is_right(7, False)


def test_family_diffs_sums_per_family():
    rows = [
        # family b: fit, base 6 (wrong) -> new 8 (right): +1; base 8 right -> new 5 wrong: -1
        PairRow("b", True, 6, 8),
        PairRow("b", True, 8, 5),
        # family a: poor, base 8 (wrong) -> new 6 (right): +1 twice
        PairRow("a", False, 8, 6),
        PairRow("a", False, 9, 5),
        # family c: nothing changes
        PairRow("c", True, 8, 9),
    ]
    out = stats.family_diffs(rows)
    assert out == {"a": 2, "b": 0, "c": 0}
    assert list(out) == ["a", "b", "c"]


def test_family_z_examples():
    assert stats.family_z([1] * 10) == pytest.approx(math.sqrt(10))
    assert stats.family_z([1] * 9) is None
    assert stats.family_z([1, -1] * 5) == 0.0
    # zeros are dropped, so they neither count toward min_families nor dilute z
    assert stats.family_z([1] * 9 + [0] * 50) is None
    assert stats.family_z([0] * 5 + [1] * 10) == pytest.approx(math.sqrt(10))


def _values_with_z(z: float) -> list[float]:
    """Nine ones and a tenth value y, with y chosen so family_z is z (needs 1 < z < sqrt(10))."""
    # (9 + y)^2 = z^2 (9 + y^2)  ->  (1 - z^2) y^2 + 18 y + 81 - 9 z^2 = 0, larger root
    a, b, c = 1 - z * z, 18.0, 81 - 9 * z * z
    y = (-b - math.sqrt(b * b - 4 * a * c)) / (2 * a)
    return [1.0] * 9 + [y]


def test_paired_verdict_edges():
    # The scaled values land on either side of 1.96 and -1.96.
    assert stats.family_z(_values_with_z(1.96)) == pytest.approx(1.96)
    assert stats.paired_verdict(_values_with_z(1.9605)) == "better"
    assert stats.paired_verdict(_values_with_z(1.9595)) == "no_clear_difference"
    assert stats.paired_verdict([-v for v in _values_with_z(1.9605)]) == "worse"
    assert stats.paired_verdict([-v for v in _values_with_z(1.9595)]) == "no_clear_difference"
    assert stats.paired_verdict([1] * 9) == "not_enough"
    assert stats.paired_verdict([]) == "not_enough"


@pytest.mark.parametrize(("z", "verdict"), [(1.96, "better"), (-1.96, "worse"), (1.95, "no_clear_difference")])
def test_paired_verdict_boundary_is_inclusive(monkeypatch, z, verdict):
    monkeypatch.setattr(stats, "family_z", lambda values, **kw: z)
    assert stats.paired_verdict([1.0]) == verdict


def test_pool_scores_defaults():
    assert stats.pool_scores() == frozenset({7, 8})
    # A deeper drop reaches a base of 9, but the high-base guard holds it at 7.
    assert stats.pool_scores(LoopParams(max_total_drop=3)) == frozenset({7, 8})
    # A lower guard floor lets a base of 9 end below the line.
    assert stats.pool_scores(LoopParams(max_total_drop=3, high_floor=6)) == frozenset({7, 8, 9})
    assert stats.pool_scores(LoopParams(max_total_drop=4, high_floor=6)) == frozenset({7, 8, 9, 10})
    # No drop at all: nothing can fall below the line.
    assert stats.pool_scores(LoopParams(max_total_drop=0)) == frozenset()


def test_lowering_excess_counts_moved_rows_against_the_pool_rate():
    rows = [
        # pool rows (base 7 or 8): 3 poor of 4 -> q = 0.75
        PairRow("a", False, 7, 5),
        PairRow("a", False, 8, 6),
        PairRow("b", False, 7, 7),
        PairRow("b", True, 8, 8),
        # outside the pool: moved, but base 10 is not in the pool
        PairRow("c", True, 10, 6),
        # a row that did not cross the line is not counted
        PairRow("d", True, 9, 7),
    ]
    out = stats.lowering_excess(rows, pool=frozenset({7, 8}))
    assert list(out) == ["a", "b", "c", "d"]
    assert out["a"] == pytest.approx(2 * (1 - 0.75))
    assert out["b"] == 0.0
    assert out["c"] == pytest.approx(-0.75)  # a good fit moved below 7
    assert out["d"] == 0.0


def test_lowering_excess_with_an_empty_pool_uses_zero():
    rows = [PairRow("a", False, 10, 6), PairRow("b", True, 10, 6)]
    out = stats.lowering_excess(rows, pool=frozenset())
    assert out == {"a": 1.0, "b": 0.0}


def test_lowering_verdict_needs_the_control():
    assert stats.lowering_verdict([2] * 12, [0.1, -0.1] * 6) == "not_beyond_random"
    assert stats.lowering_verdict([2] * 12, [1.0] * 12) == "better"
    assert stats.lowering_verdict([2] * 12, [1.0] * 5) == "not_beyond_random"  # control None
    assert stats.lowering_verdict([-2] * 12, [1.0] * 12) == "worse"
    assert stats.lowering_verdict([-2] * 12, [0.0] * 12) == "worse"
    assert stats.lowering_verdict([1, -1] * 6, [1.0] * 12) == "no_clear_difference"
    assert stats.lowering_verdict([1] * 3, [1.0] * 12) == "not_enough"


# --------------------------------------------------------------------------
# The sample-size script's generator (made-up scores, no LLM, no network)
# --------------------------------------------------------------------------

JOBS_PER_FAMILY = 8
PATTERN_SHARE = 0.14  # families whose poor fit only the history shows
TARGET_SHARE = 0.08  # the candidate's own target titles: always a good fit
PLAIN_FIT = 0.42  # good-fit share of the other families
HINT_SD = 0.4  # the hint moves each family by this much at random
N_FAMILIES = 150
RUN_SD = 0.5
TRIALS = 200
SEED = 1331
# name: (hint helps, code helps, mean score of poor-fit families, near-miss harm)
SCENARIOS = {
    "null": (False, False, 5.0, False),
    "null, poor pool": (False, False, 7.3, False),
    "hint helps": (True, False, 5.0, False),
    "code helps": (False, True, 5.0, False),
    "both help": (True, True, 5.0, False),
    "code helps, hurts near misses": (False, True, 5.0, True),
}


def clamp(x: float) -> int:
    return max(1, min(10, round(x)))


def draw_corpus(rng: random.Random, n_fam: int, poor_mu: float):
    fams = []
    for _ in range(n_fam):
        r = rng.random()
        kind = "pattern" if r < PATTERN_SHARE else "target" if r < PATTERN_SHARE + TARGET_SHARE else "plain"
        fit = kind == "target" or (kind == "plain" and rng.random() < PLAIN_FIT)
        mu = rng.gauss(7.8, 0.8) if (fit or kind == "pattern") else rng.gauss(poor_mu, 1.5)
        fams.append((kind, fit, [mu + rng.gauss(0, 0.5) for _ in range(JOBS_PER_FAMILY)]))
    return fams


def score_pass(rng: random.Random, fams, run_sd: float, shifts: Sequence[float]):
    return [[clamp(x + s + rng.gauss(0, run_sd)) for x in jobs] for (_, _, jobs), s in zip(fams, shifts, strict=True)]


def lower(scores, deltas):
    out = []
    for fam, d in zip(scores, deltas, strict=True):
        row = []
        for s in fam:
            w = max(s + d, min(s, 2))
            row.append(max(w, 7) if s >= 9 else w)
        out.append(row)
    return out


def pair_rows(fams, new, base) -> list[PairRow]:
    return [
        PairRow(f"f{i:04d}", fit, b, n)
        for i, ((_, fit, _), nr, br) in enumerate(zip(fams, new, base, strict=True))
        for n, b in zip(nr, br, strict=True)
    ]


def one_trial(rng, n_fam, run_sd, hint_helps, code_helps, poor_mu, near_miss):
    fams = draw_corpus(rng, n_fam, poor_mu)
    shifts = [-1.2 if (hint_helps and k == "pattern") else rng.gauss(0, HINT_SD) for k, _, _ in fams]
    if code_helps:
        deltas = []
        for k, fit, _ in fams:
            if k == "pattern":
                d = -2 if rng.random() < 0.8 else 0
            else:
                d = -2 if k == "plain" and rng.random() < 0.05 else 0
            # Drawn after the existing delta draw so the earlier scenarios' RNG order holds.
            if near_miss and k == "plain" and fit and rng.random() < 0.10:
                d = -2
            deltas.append(d)
    else:
        n_pattern = sum(1 for k, _, _ in fams if k == "pattern")
        pickable = [i for i, (k, _, _) in enumerate(fams) if k != "target"]
        fire = set(rng.sample(pickable, min(n_pattern, len(pickable))))
        deltas = [-2 if i in fire else 0 for i in range(len(fams))]
    a1 = score_pass(rng, fams, run_sd, [0.0] * len(fams))
    a2 = score_pass(rng, fams, run_sd, shifts)
    a3 = lower(a1, deltas)
    pool = stats.pool_scores()
    # Arm 3 is compared with arm 2 using the arm-3-against-arm-1 excess (D3).
    control = list(stats.lowering_excess(pair_rows(fams, a3, a1), pool=pool).values())
    d21 = list(stats.family_diffs(pair_rows(fams, a2, a1)).values())
    d31 = list(stats.family_diffs(pair_rows(fams, a3, a1)).values())
    d32 = list(stats.family_diffs(pair_rows(fams, a3, a2)).values())
    return (
        stats.paired_verdict(d21),
        stats.lowering_verdict(d31, control),
        stats.paired_verdict(d31),
        stats.lowering_verdict(d32, control),
    )


def run_cell(name: str, *, n_fam: int = N_FAMILIES, run_sd: float = RUN_SD, trials: int = TRIALS) -> dict[str, int]:
    rng = random.Random(SEED)
    hint_helps, code_helps, poor_mu, near_miss = SCENARIOS[name]
    c = {"hint": 0, "trial": 0, "raw": 0, "vs_hint": 0, "wins": 0}
    for _ in range(trials):
        v21, v31, v31_raw, v32 = one_trial(rng, n_fam, run_sd, hint_helps, code_helps, poor_mu, near_miss)
        c["hint"] += v21 == "better"
        c["trial"] += v31 == "better"
        c["raw"] += v31_raw == "better"
        c["vs_hint"] += v32 == "better"
        c["wins"] += v31 == "better" and v32 == "better"
    return c


# --------------------------------------------------------------------------
# Property tests (each must use under 30 s of processor time: a busy machine
# makes a test wait, and waiting says nothing about the code, #1207)
# --------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["null", "null, poor pool"])
def test_null_false_win_rates(name):
    t0 = time.process_time()
    c = run_cell(name)
    for key in ("hint", "trial", "vs_hint", "wins"):
        assert c[key] <= 10, f"{name}: {key} better in {c[key]} of {TRIALS} trials"
    assert time.process_time() - t0 < 30


def test_control_matters_on_a_poor_pool():
    t0 = time.process_time()
    c = run_cell("null, poor pool")
    # Without the control the same data gives many false wins, so the null test
    # above passes because of the control and not by accident.
    assert c["raw"] >= 15, f"raw trial>none better in only {c['raw']} of {TRIALS} trials"
    assert c["trial"] <= 10
    assert time.process_time() - t0 < 30


def test_power_at_the_chosen_size():
    t0 = time.process_time()
    c = run_cell("code helps")
    assert c["trial"] >= 160, f"trial>none better in only {c['trial']} of {TRIALS} trials"
    assert c["wins"] >= 150, f"wins in only {c['wins']} of {TRIALS} trials"
    assert time.process_time() - t0 < 30
