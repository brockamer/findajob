"""run_role() and score_job() let FreeModelsPaused through (#1355).

A free-mode pause is not a failure: the role runner must not swallow it to an
empty string, and the scorer must not turn it into a manual_review row.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from findajob.llm.openrouter import FreeModelsPaused, OpenRouterError
from findajob.llm.role_runner import run_role
from findajob.scoring import score_job


@pytest.mark.parametrize("reason", ["daily_cap", "model_unavailable", "busy", "no_credit"])
def test_run_role_reraises_free_models_paused(reason):
    paused = FreeModelsPaused(reason=reason, role="any_role")
    with patch("findajob.llm.role_runner.complete", side_effect=paused):
        with pytest.raises(FreeModelsPaused) as info:
            run_role("any_role", "any_prompt")
    assert info.value.reason == reason


def test_run_role_writes_no_cost_row_on_pause():
    """A pause is not a billed failure: nothing is logged against the connection."""
    from unittest.mock import MagicMock

    conn = MagicMock()
    paused = FreeModelsPaused(reason="daily_cap", role="any_role")
    with patch("findajob.llm.role_runner.complete", side_effect=paused):
        with pytest.raises(FreeModelsPaused):
            run_role("any_role", "any_prompt", conn=conn)
    conn.execute.assert_not_called()


def test_run_role_still_swallows_openrouter_error():
    with patch("findajob.llm.role_runner.complete", side_effect=OpenRouterError("boom", kind="network")):
        assert run_role("any_role", "any_prompt") == ""


@pytest.mark.parametrize("reason", ["daily_cap", "model_unavailable", "busy", "no_credit"])
def test_score_job_raises_free_models_paused_not_a_manual_review_dict(reason):
    paused = FreeModelsPaused(reason=reason, role="job_scorer")
    with (
        patch("findajob.scoring.complete", side_effect=paused),
        patch("findajob.scoring.prefilter_score", return_value=(None, "")),
    ):
        with pytest.raises(FreeModelsPaused) as info:
            score_job("Product Manager", "Acme", "Remote", "A usable job description. " * 10, "profile")
    assert info.value.reason == reason
