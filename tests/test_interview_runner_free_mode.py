"""Free-mode pause handling in findajob.onboarding.interview_runner (#1355).

``run_turn`` translates ``FreeModelsPaused`` to ``InterviewRunnerError`` with the
user's sentence and ``kind="free_paused"``, so the chat shows the cap sentence
instead of a 500. Sibling of ``test_interview_runner_spend_ceiling.py``.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from findajob.llm import free_mode
from findajob.llm.openrouter import FreeModelsPaused
from findajob.onboarding.interview_runner import InterviewRunnerError, _translate, run_turn


@pytest.mark.parametrize("reason", ["daily_cap", "model_unavailable", "busy", "no_credit"])
def test_run_turn_translates_a_pause_to_the_sentence(reason):
    exc = FreeModelsPaused(reason=reason, role="onboarding_interviewer")
    with patch("findajob.onboarding.interview_runner.complete", side_effect=exc):
        with pytest.raises(InterviewRunnerError) as info:
            run_turn(api_key="sk-test", history=[], user_message="hello")
    err = info.value
    assert err.kind == "free_paused"
    assert err.user_message == free_mode.message_for(exc)
    assert err.status_code is None
    assert err.__cause__ is exc


def test_translate_accepts_a_pause_directly():
    exc = FreeModelsPaused(reason="busy", role="onboarding_interviewer")
    err = _translate(exc)
    assert (err.kind, err.user_message) == ("free_paused", free_mode.BUSY_SENTENCE)
