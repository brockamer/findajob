"""``cost_rollups.role_use_estimate``: what one use of a role costs on a given model (#1169)."""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from findajob.cost_rollups import UseEstimate, role_use_estimate
from findajob.openrouter_models import ModelInfo, ModelList

_LOG = "openrouter:vendor-a/new-model"
_API = "vendor-a/new-model"


@pytest.fixture
def db(tmp_path: Path) -> sqlite3.Connection:
    db_path = tmp_path / "pipeline.db"
    subprocess.run(
        [sys.executable, "scripts/init_db.py", str(db_path)],
        check=True,
        cwd=Path(__file__).resolve().parent.parent,
    )
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    yield conn
    conn.close()


def _row(
    conn: sqlite3.Connection,
    *,
    operation: str = "alpha",
    model: str = "openrouter:vendor-b/old-model",
    cost: float | None = 0.10,
    tin: int | None = None,
    tout: int | None = None,
    days_ago: int = 1,
) -> None:
    conn.execute(
        """INSERT INTO cost_log (job_id, operation, model, input_tokens, output_tokens, cost_usd, success, logged_at)
           VALUES (NULL, ?, ?, ?, ?, ?, 1, datetime('now', ?))""",
        (operation, model, tin, tout, cost, f"-{days_ago} days"),
    )
    conn.commit()


def _models(input_per_mtok: float = 2.0, output_per_mtok: float = 10.0, model_id: str = _API) -> ModelList:
    return {
        model_id: ModelInfo(
            id=model_id,
            name=model_id,
            input_per_mtok=input_per_mtok,
            output_per_mtok=output_per_mtok,
            context_length=None,
            max_completion_tokens=None,
            has_web_search=False,
            web_search_price_per_request=None,
        )
    }


def _estimate(db: sqlite3.Connection, models: ModelList | None, ops: tuple[str, ...] = ("alpha",)) -> UseEstimate:
    return role_use_estimate(db, operations=ops, log_model=_LOG, api_id=_API, models=models)


# ── history ──────────────────────────────────────────────────────────────


def test_history_is_the_median_cost_of_this_model(db: sqlite3.Connection) -> None:
    for c in (0.10, 0.50, 0.20):
        _row(db, model=_LOG, cost=c)
    est = _estimate(db, None)
    assert est.basis == "history"
    assert est.usd == pytest.approx(0.20)
    assert est.n_samples == 3


def test_history_ignores_other_models_old_rows_and_null_costs(db: sqlite3.Connection) -> None:
    _row(db, model=_LOG, cost=0.30)
    _row(db, model="openrouter:vendor-b/old-model", cost=9.0)
    _row(db, model=_LOG, cost=9.0, days_ago=45)
    _row(db, model=_LOG, cost=None)
    est = _estimate(db, None)
    assert (est.basis, est.usd) == ("history", pytest.approx(0.30))


def test_history_pools_every_operation_of_the_role(db: sqlite3.Connection) -> None:
    _row(db, operation="score", model=_LOG, cost=0.01)
    _row(db, operation="rescore", model=_LOG, cost=0.03)
    _row(db, operation="other_role", model=_LOG, cost=5.0)
    est = _estimate(db, None, ("score", "rescore"))
    assert est.basis == "history"
    assert est.usd == pytest.approx(0.02)


def test_history_wins_over_rates(db: sqlite3.Connection) -> None:
    _row(db, model=_LOG, cost=0.40, tin=1_000_000, tout=1_000_000)
    est = _estimate(db, _models())  # rates would say $12
    assert (est.basis, est.usd) == ("history", pytest.approx(0.40))


# ── rates (cold model) ───────────────────────────────────────────────────


def test_rates_use_median_tokens_from_any_model(db: sqlite3.Connection) -> None:
    _row(db, model="openrouter:vendor-b/old-model", tin=1000, tout=200)
    _row(db, model="openrouter:vendor-c/other", tin=3000, tout=600)
    _row(db, model="openrouter:vendor-b/old-model", tin=2000, tout=400)
    est = _estimate(db, _models(input_per_mtok=2.0, output_per_mtok=10.0))
    assert est.basis == "rates"
    # median in 2000 x $2/M + median out 400 x $10/M
    assert est.usd == pytest.approx(2000 * 2.0 / 1e6 + 400 * 10.0 / 1e6)
    assert est.n_samples == 3


def test_rates_need_both_token_counts_and_a_recent_row(db: sqlite3.Connection) -> None:
    _row(db, tin=1000, tout=None)
    _row(db, tin=None, tout=1000)
    _row(db, tin=1000, tout=1000, days_ago=45)
    est = _estimate(db, _models())
    assert (est.usd, est.basis) == (None, "none")


def test_rates_ignore_rows_of_other_operations(db: sqlite3.Connection) -> None:
    _row(db, operation="beta", tin=1000, tout=1000)
    assert _estimate(db, _models()).basis == "none"


def test_rates_with_a_free_model_are_zero(db: sqlite3.Connection) -> None:
    _row(db, tin=1000, tout=1000)
    est = _estimate(db, _models(0.0, 0.0))
    assert (est.basis, est.usd) == ("rates", 0.0)


# ── none ─────────────────────────────────────────────────────────────────


def test_none_when_no_rows(db: sqlite3.Connection) -> None:
    assert _estimate(db, _models()) == UseEstimate(usd=None, basis="none")


def test_none_when_the_model_list_is_unavailable(db: sqlite3.Connection) -> None:
    _row(db, tin=1000, tout=1000)
    assert _estimate(db, None).basis == "none"


def test_none_when_the_model_is_not_in_the_list(db: sqlite3.Connection) -> None:
    _row(db, tin=1000, tout=1000)
    est = _estimate(db, _models(model_id="vendor-z/something-else"))
    assert (est.usd, est.basis) == (None, "none")


# ── role_use_estimates: the same answers for a whole list at once ─────────


def test_batch_matches_the_single_estimate_for_every_model(db: sqlite3.Connection) -> None:
    from findajob.cost_rollups import role_use_estimates

    _row(db, operation="alpha", model=_LOG, cost=0.20)
    _row(db, operation="alpha", model=_LOG, cost=0.40)
    _row(db, operation="alpha", model=_LOG, cost=None, tin=100, tout=100)
    _row(db, operation="alpha", model="openrouter:vendor-b/old-model", cost=0.10, tin=3000, tout=1500)
    _row(db, operation="alpha", model="openrouter:vendor-b/old-model", cost=0.12, tin=1000, tout=500)
    _row(db, operation="beta", model="openrouter:vendor-c/other", cost=9.0, tin=9, tout=9)  # another role
    _row(db, operation="alpha", model="openrouter:vendor-c/stale", cost=7.0, tin=9, tout=9, days_ago=45)
    models = {
        **_models(),
        **_models(1.0, 4.0, model_id="vendor-b/old-model"),
        **_models(0.0, 0.0, model_id="vendor-c/free"),
    }
    batch = role_use_estimates(db, operations=("alpha",), models=models)
    assert set(batch) == set(models)
    for mid in models:
        assert batch[mid] == role_use_estimate(
            db, operations=("alpha",), log_model=f"openrouter:{mid}", api_id=mid, models=models
        ), mid
    assert batch[_API].basis == "history"
    assert batch["vendor-c/free"].basis == "rates"


def test_batch_with_no_rows_or_no_operations_is_none_for_every_model(db: sqlite3.Connection) -> None:
    from findajob.cost_rollups import role_use_estimates

    models = _models()
    assert role_use_estimates(db, operations=("alpha",), models=models) == {_API: UseEstimate(usd=None, basis="none")}
    assert role_use_estimates(db, operations=(), models=models) == {_API: UseEstimate(usd=None, basis="none")}


# ── rows that made no call (a prefilter reject is written as a zero "score" row) ──


def test_no_call_rows_are_left_out_of_history_and_rates_and_batch(db: sqlite3.Connection) -> None:
    from findajob.cost_rollups import role_use_estimates

    for _ in range(6):
        _row(db, model=_LOG, cost=0.0, tin=0, tout=0)  # no call: zero tokens, zero cost
        _row(db, model="openrouter:vendor-b/old-model", cost=0.0, tin=0, tout=0)
    for _ in range(4):
        _row(db, model=_LOG, cost=0.002, tin=4000, tout=300)
        _row(db, model="openrouter:vendor-b/old-model", cost=0.003, tin=4000, tout=300)
    models = {**_models(), **_models(1.0, 4.0, model_id="vendor-b/old-model"), **_models(2.0, 10.0, model_id="v/c")}
    hist = _estimate(db, models)
    assert (hist.basis, hist.n_samples) == ("history", 4)
    assert hist.usd == pytest.approx(0.002)
    # A model nobody ran is priced from the medians of real calls: 4000 in and 300 out.
    unseen = role_use_estimate(db, operations=("alpha",), log_model="openrouter:v/c", api_id="v/c", models=models)
    assert unseen.basis == "rates"
    assert unseen.usd == pytest.approx(4000 * 2.0 / 1e6 + 300 * 10.0 / 1e6)
    batch = role_use_estimates(db, operations=("alpha",), models=models)
    assert batch[_API] == hist
    assert batch["v/c"] == unseen


def test_a_role_with_only_no_call_rows_has_no_estimate(db: sqlite3.Connection) -> None:
    from findajob.cost_rollups import role_use_estimates

    for _ in range(3):
        _row(db, model=_LOG, cost=0.0, tin=0, tout=0)
    assert _estimate(db, _models()).basis == "none"
    assert role_use_estimates(db, operations=("alpha",), models=_models())[_API].basis == "none"


def test_a_billed_failed_call_still_counts(db: sqlite3.Connection) -> None:
    """A failed call that carries tokens and a cost was paid for; only a call that never happened is left out."""
    db.execute(
        """INSERT INTO cost_log (job_id, operation, model, input_tokens, output_tokens, cost_usd, success, logged_at)
           VALUES (NULL, 'alpha', ?, 1000, 0, 0.05, 0, datetime('now', '-1 days'))""",
        (_LOG,),
    )
    db.commit()
    est = _estimate(db, None)
    assert (est.basis, est.usd) == ("history", pytest.approx(0.05))
