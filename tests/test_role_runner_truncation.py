"""A cut-off answer is retried once at twice the limit, then refused (#1495)."""

from __future__ import annotations

from typing import Any

import pytest

import findajob.llm.role_runner as rr
from findajob.llm.openrouter import CompletionResult, OpenRouterError


def _result(text: str, finish: str | None = "stop") -> CompletionResult:
    return CompletionResult(
        text=text,
        prompt_tokens=10,
        completion_tokens=4096 if finish == "length" else 500,
        cached_tokens=0,
        cost_usd=0.01,
        generation_id=None,
        model="openrouter:vendor/model-a",
        finish_reason=finish,
    )


class _Fake:
    """Stands in for ``complete``: returns or raises each queued outcome in turn."""

    def __init__(self, *outcomes: object) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> CompletionResult:
        self.calls.append(kwargs)
        out = self.outcomes.pop(0)
        if isinstance(out, Exception):
            raise out
        assert isinstance(out, CompletionResult)
        return out


@pytest.fixture
def limit(monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(rr, "role_max_tokens", lambda role: 1000)
    return 1000


def test_default_still_returns_the_cut_off_text(monkeypatch: pytest.MonkeyPatch, limit: int) -> None:
    fake = _Fake(_result("half a résumé", "length"))
    monkeypatch.setattr(rr, "complete", fake)
    assert rr.run_role("role_a", "p") == "half a résumé"
    assert len(fake.calls) == 1


def test_complete_answer_is_returned_without_a_retry(monkeypatch: pytest.MonkeyPatch, limit: int) -> None:
    fake = _Fake(_result("# Whole résumé"))
    monkeypatch.setattr(rr, "complete", fake)
    assert rr.run_role("role_a", "p", retry_truncated=True) == "# Whole résumé"
    assert len(fake.calls) == 1
    assert "max_tokens" not in fake.calls[0]


def test_cut_off_answer_is_retried_at_twice_the_limit(monkeypatch: pytest.MonkeyPatch, limit: int) -> None:
    fake = _Fake(_result("# Half", "length"), _result("# Whole résumé"))
    monkeypatch.setattr(rr, "complete", fake)
    assert rr.run_role("role_a", "p", retry_truncated=True, timeout=300) == "# Whole résumé"
    assert len(fake.calls) == 2
    assert fake.calls[1]["max_tokens"] == 2 * limit
    assert fake.calls[1]["timeout_s"] == 600


def test_still_cut_off_after_the_retry_raises(monkeypatch: pytest.MonkeyPatch, limit: int) -> None:
    fake = _Fake(_result("# Half", "length"), _result("# Most", "length"))
    monkeypatch.setattr(rr, "complete", fake)
    with pytest.raises(rr.RoleOutputIncomplete) as excinfo:
        rr.run_role("role_a", "p", retry_truncated=True)
    assert excinfo.value.reason == "truncated"
    assert len(fake.calls) == 2


def test_null_content_cut_off_is_retried(monkeypatch: pytest.MonkeyPatch, limit: int) -> None:
    """The thinking used the whole budget: no text at all, finish_reason=length."""
    err = OpenRouterError("Content not a string", kind="malformed", finish_reason="length", completion_tokens=1000)
    fake = _Fake(err, _result("# Whole résumé"))
    monkeypatch.setattr(rr, "complete", fake)
    assert rr.run_role("role_a", "p", retry_truncated=True) == "# Whole résumé"
    assert fake.calls[1]["max_tokens"] == 2 * limit


def test_empty_answer_raises_without_a_retry(monkeypatch: pytest.MonkeyPatch, limit: int) -> None:
    fake = _Fake(OpenRouterError("Could not reach OpenRouter", kind="network"))
    monkeypatch.setattr(rr, "complete", fake)
    with pytest.raises(rr.RoleOutputIncomplete) as excinfo:
        rr.run_role("role_a", "p", retry_truncated=True)
    assert excinfo.value.reason == "empty"
    assert len(fake.calls) == 1


def test_every_attempt_writes_a_cost_row(monkeypatch: pytest.MonkeyPatch, limit: int) -> None:
    fake = _Fake(_result("# Half", "length"), _result("# Most", "length"))
    monkeypatch.setattr(rr, "complete", fake)
    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(rr, "log_call", lambda conn, **kw: rows.append(kw))

    class _Conn:
        def commit(self) -> None:
            pass

    with pytest.raises(rr.RoleOutputIncomplete):
        rr.run_role("role_a", "p", retry_truncated=True, conn=_Conn())  # type: ignore[arg-type]
    assert len(rows) == 2


def test_billed_null_content_attempt_is_costed_and_events_are_logged(
    monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    """The operator sees the retry and the give-up in the log, and the billed empty call is costed."""
    err = OpenRouterError(
        "Content not a string",
        kind="malformed",
        finish_reason="length",
        completion_tokens=1000,
        prompt_tokens=10,
        cost_usd=0.2,
        model="openrouter:vendor/model-a",
    )
    fake = _Fake(err, _result("# Most", "length"))
    monkeypatch.setattr(rr, "complete", fake)
    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(rr, "log_call", lambda conn, **kw: rows.append(kw))
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(rr, "log_event", lambda name, **kw: events.append((name, kw)))

    class _Conn:
        def commit(self) -> None:
            pass

    with pytest.raises(rr.RoleOutputIncomplete):
        rr.run_role("role_a", "p", retry_truncated=True, conn=_Conn(), job_id="j1")  # type: ignore[arg-type]
    assert [r["success"] for r in rows] == [False, True]
    assert rows[0]["cost_usd_override"] == 0.2
    names = [n for n, _ in events]
    assert "role_output_truncated_retry" in names
    assert ("role_output_incomplete", {"role": "role_a", "job_id": "j1", "reason": "truncated"}) in events
