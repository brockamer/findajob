"""The pure score-vs-interview trend check (#1339): bands, trend test, verdict."""

from __future__ import annotations

import ast
import random
import time
from pathlib import Path

import pytest

from findajob.calibration import (
    CalibrationParams,
    band_index,
    calibration_bands,
    trend_z,
)

SRC = Path(__file__).resolve().parent.parent / "src" / "findajob"


def _rows(score: int, n: int, interviews: int) -> list[tuple[int, str]]:
    return [(score, "interview" if i < interviews else "no_interview") for i in range(n)]


def test_params_defaults():
    p = CalibrationParams()
    assert p.band_labels == ("6 or lower", "7", "8", "9–10")
    assert p.band_starts == (7, 8, 9)
    assert p.min_band_jobs == 5
    assert p.min_total_jobs == 30
    assert p.min_total_interviews == 5
    assert p.z_critical == 1.96
    assert p.no_reply_days == 30


def test_params_reject_bad_shapes():
    with pytest.raises(ValueError):
        CalibrationParams(band_labels=("a", "b", "c"), band_starts=(7, 8, 9))
    with pytest.raises(ValueError):
        CalibrationParams(band_starts=(7, 7, 9))
    with pytest.raises(ValueError):
        CalibrationParams(z_critical=0)
    with pytest.raises(ValueError):
        CalibrationParams(min_band_jobs=0)
    with pytest.raises(ValueError):
        CalibrationParams(min_band_jobs=True)
    with pytest.raises(ValueError):
        CalibrationParams(band_labels=("a",), band_starts=())


def test_band_index_edges():
    assert [band_index(s) for s in (1, 6, 7, 8, 9, 10)] == [0, 0, 1, 2, 3, 3]


def test_offer_counts_as_interview():
    b = calibration_bands([(9, "offer")]).bands[3]
    assert b.interviews == 1
    assert b.offers == 1
    b = calibration_bands([(9, "interview")]).bands[3]
    assert b.interviews == 1
    assert b.offers == 0
    b = calibration_bands([(8, "offer"), (8, "interview"), (8, "no_interview")]).bands[2]
    assert b.jobs == 3
    assert b.interviews == 2
    assert b.offers == 1
    assert b.interview_rate == pytest.approx(2 / 3)
    assert b.offer_rate == pytest.approx(1 / 3)


def test_band_readable_floor():
    assert not calibration_bands(_rows(7, 4, 0)).bands[1].readable
    assert calibration_bands(_rows(7, 5, 0)).bands[1].readable


def test_trend_z_reindexes_over_readable_bands():
    rows = _rows(5, 10, 1) + _rows(7, 3, 1) + _rows(8, 12, 3) + _rows(9, 10, 5)
    result = calibration_bands(rows)
    assert result.jobs == 35
    assert result.interviews == 10
    assert not result.bands[1].readable
    # Weights run 0..m-1 over the readable bands. With the original band
    # indices (0, 2, 3) z would be 1.888, which is "no clear difference".
    assert result.z == pytest.approx(1.98934, abs=1e-4)
    assert result.verdict == "yes"
    assert trend_z([(10, 1), (12, 3), (10, 5)]) == pytest.approx(1.98934, abs=1e-4)


def test_trend_z_degenerate():
    assert trend_z([(10, 0), (10, 0)]) == 0.0
    assert trend_z([(10, 10), (5, 5)]) == 0.0
    assert trend_z([(10, 3)]) == 0.0


def test_not_enough_gates():
    one_band = calibration_bands(_rows(9, 40, 10))
    too_few_jobs = calibration_bands(_rows(5, 14, 0) + _rows(9, 15, 5))
    too_few_interviews = calibration_bands(_rows(5, 20, 0) + _rows(9, 20, 4))
    for result in (one_band, too_few_jobs, too_few_interviews):
        assert result.verdict == "not_enough"
        assert result.z is None


def test_verdict_exactly_at_the_gates():
    result = calibration_bands(_rows(5, 15, 0) + _rows(9, 15, 5))
    assert result.verdict == "yes"
    assert result.z == pytest.approx(2.44949, abs=1e-4)


def test_opposite_and_no_clear_difference():
    result = calibration_bands(_rows(5, 15, 5) + _rows(9, 15, 0))
    assert result.verdict == "opposite"
    assert result.z == pytest.approx(-2.44949, abs=1e-4)
    result = calibration_bands(_rows(5, 15, 3) + _rows(9, 15, 3))
    assert result.verdict == "no_clear_difference"
    assert result.z == 0.0


def test_z_critical_is_inclusive():
    rows = _rows(5, 15, 0) + _rows(9, 15, 5)
    z = calibration_bands(rows).z
    assert z is not None
    assert calibration_bands(rows, CalibrationParams(z_critical=z)).verdict == "yes"
    mirror = _rows(5, 15, 5) + _rows(9, 15, 0)
    mz = calibration_bands(mirror).z
    assert mz is not None
    assert calibration_bands(mirror, CalibrationParams(z_critical=-mz)).verdict == "opposite"


def test_gates_count_unreadable_bands():
    # Only the unreadable band 7 (4 jobs, 1 interview) lifts the totals to 30 jobs
    # and 5 interviews; summing readable bands alone would give "not_enough" (D5).
    rows = _rows(5, 13, 0) + _rows(7, 4, 1) + _rows(9, 13, 4)
    result = calibration_bands(rows)
    assert (result.jobs, result.interviews) == (30, 5)
    assert not result.bands[1].readable
    assert result.verdict == "yes"
    assert result.z == pytest.approx(2.17423, abs=1e-4)


def test_rejects_bad_rows():
    with pytest.raises(ValueError):
        calibration_bands([(9, "employer_rejection")])
    for bad in (True, None, 7.0):
        with pytest.raises(TypeError):
            calibration_bands([(bad, "interview")])  # type: ignore[list-item]


def test_empty_rows():
    result = calibration_bands([])
    assert len(result.bands) == 4
    for b in result.bands:
        assert b.jobs == 0
        assert not b.readable
        assert b.interview_rate is None
        assert b.offer_rate is None
    assert result.verdict == "not_enough"


def test_order_does_not_matter():
    rows = _rows(5, 10, 1) + _rows(7, 6, 1) + _rows(8, 12, 3) + _rows(9, 10, 5)
    shuffled = list(rows)
    random.Random(7).shuffle(shuffled)
    assert shuffled != rows
    assert calibration_bands(shuffled) == calibration_bands(rows)


def test_calibration_imports_stay_low():
    def findajob_imports(path: Path) -> set[str]:
        found: set[str] = set()
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                found |= {a.name for a in node.names if a.name.split(".")[0] == "findajob"}
            elif isinstance(node, ast.ImportFrom) and node.module and node.module.split(".")[0] == "findajob":
                found.add(node.module)
        return found

    assert findajob_imports(SRC / "calibration.py") <= {"findajob.outcomes", "findajob.timeutil"}
    assert "findajob.calibration" not in findajob_imports(SRC / "outcomes.py")


# --- the null error rate and a power check, on made-up data ---

MIX = (0.10, 0.30, 0.35, 0.25)
SCORES = (5, 7, 8, 9)
TRIALS = 300
SEED = 1339


def _trial(rng, n_jobs, rates):
    rows = []
    for _ in range(n_jobs):
        b = rng.choices(range(4), MIX)[0]
        rows.append((SCORES[b], "interview" if rng.random() < rates[b] else "no_interview"))
    return rows


def _verdicts(rates, n_jobs):
    rng = random.Random(SEED)
    counts = {"yes": 0, "no_clear_difference": 0, "opposite": 0, "not_enough": 0}
    for _ in range(TRIALS):
        counts[calibration_bands(_trial(rng, n_jobs, rates)).verdict] += 1
    return counts


@pytest.mark.parametrize("rate", [0.10, 0.20])
@pytest.mark.parametrize("n_jobs", [80, 150])
def test_flat_rate_wrong_verdicts_stay_rare(rate, n_jobs):
    """With no real trend, "yes" or "opposite" is rare among the verdicts given.

    The bound is close to the limit (the worst of 40 seeds measured 9.0% against
    10%) and the seed is fixed on purpose. Do not "fix" a flaky run by changing
    the seed: a failure means the verdict logic changed.
    """
    started = time.perf_counter()
    counts = _verdicts((rate,) * 4, n_jobs)
    shown = TRIALS - counts["not_enough"]
    assert shown >= 250  # never vacuous
    assert (counts["yes"] + counts["opposite"]) / shown <= 0.10
    assert time.perf_counter() - started < 10


def test_strong_trend_is_found():
    """A real trend is found most of the time, so the null test is not passing because the rule never answers."""
    started = time.perf_counter()
    counts = _verdicts((0.03, 0.08, 0.15, 0.30), 150)
    assert counts["yes"] / TRIALS >= 0.75
    assert counts["opposite"] == 0
    assert time.perf_counter() - started < 10
