"""The cut-off retry asks for no more than the chosen model can write (#1502)."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

import findajob.llm.role_runner as rr
from findajob.llm.model_resolver import ModelConfigError, ResolvedModel
from findajob.llm.openrouter import CompletionResult, OpenRouterError
from findajob.openrouter_models import ModelInfo

_MODEL = "vendor/model-a"


def _info(max_completion: int | None) -> ModelInfo:
    return ModelInfo(
        id=_MODEL,
        name="Vendor: Model A",
        input_per_mtok=1.0,
        output_per_mtok=2.0,
        context_length=200_000,
        max_completion_tokens=max_completion,
        has_web_search=False,
        web_search_price_per_request=None,
    )


def _result(text: str, finish: str = "stop") -> CompletionResult:
    return CompletionResult(
        text=text,
        prompt_tokens=10,
        completion_tokens=500,
        cached_tokens=0,
        cost_usd=0.01,
        generation_id=None,
        model="openrouter:" + _MODEL + "-20261201",
        finish_reason=finish,
    )


class _Models:
    """Stands in for ``fetch_models`` and counts the lookups."""

    def __init__(self, listed: dict[str, ModelInfo] | None) -> None:
        self.listed = listed
        self.calls = 0

    def __call__(self, *, fresh: bool = False) -> dict[str, ModelInfo] | None:
        self.calls += 1
        return self.listed


@pytest.fixture
def models(monkeypatch: pytest.MonkeyPatch) -> _Models:
    """Role limit 1000 on ``vendor/model-a``; each test sets what the list says."""
    monkeypatch.setattr(rr, "role_max_tokens", lambda role: 1000)
    monkeypatch.setattr(rr, "resolve", lambda role: ResolvedModel(role=role, api_id=_MODEL, source="override"))
    fake = _Models(None)
    monkeypatch.setattr(rr, "fetch_models", fake)
    return fake


def _run(monkeypatch: pytest.MonkeyPatch, *outcomes: object) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    queue = list(outcomes)

    def _fake(**kwargs: Any) -> CompletionResult:
        calls.append(kwargs)
        out = queue.pop(0)
        if isinstance(out, Exception):
            raise out
        assert isinstance(out, CompletionResult)
        return out

    monkeypatch.setattr(rr, "complete", _fake)
    return calls


# ── the helper ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("listed", "expected"),
    [
        ({_MODEL: _info(1500)}, 1500),  # limit below twice the role's: capped
        ({_MODEL: _info(5000)}, 2000),  # limit above twice the role's: twice
        ({_MODEL: _info(None)}, 2000),  # no limit listed: twice
        ({_MODEL: _info(0)}, 2000),  # a zero limit is no limit: twice
        ({}, 2000),  # model not in the list: twice
        (None, 2000),  # list unavailable: twice
        ({_MODEL: _info(1000)}, None),  # cap equals the first attempt: no retry
        ({_MODEL: _info(800)}, None),  # cap below the first attempt: no retry
    ],
)
def test_retry_max_tokens(models: _Models, listed: dict[str, ModelInfo] | None, expected: int | None) -> None:
    models.listed = listed
    assert rr.retry_max_tokens("role_a", 1000) == expected


def test_retry_max_tokens_falls_back_to_twice_when_the_role_has_no_model(
    models: _Models, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _no_model(role: str) -> ResolvedModel:
        raise ModelConfigError("no model")

    monkeypatch.setattr(rr, "resolve", _no_model)
    models.listed = {_MODEL: _info(1500)}
    assert rr.retry_max_tokens("role_a", 1000) == 2000


# ── run_role ─────────────────────────────────────────────────────────────────


def test_run_role_retry_is_capped_at_the_model_limit(models: _Models, monkeypatch: pytest.MonkeyPatch) -> None:
    models.listed = {_MODEL: _info(1500)}
    calls = _run(monkeypatch, _result("# Half", "length"), _result("# Whole"))
    assert rr.run_role("role_a", "p", retry_truncated=True) == "# Whole"
    assert calls[1]["max_tokens"] == 1500


def test_run_role_retry_above_the_model_limit_is_twice(models: _Models, monkeypatch: pytest.MonkeyPatch) -> None:
    models.listed = {_MODEL: _info(5000)}
    calls = _run(monkeypatch, _result("# Half", "length"), _result("# Whole"))
    assert rr.run_role("role_a", "p", retry_truncated=True) == "# Whole"
    assert calls[1]["max_tokens"] == 2000


def test_run_role_no_limit_listed_retries_at_twice(models: _Models, monkeypatch: pytest.MonkeyPatch) -> None:
    models.listed = {_MODEL: _info(None)}
    calls = _run(monkeypatch, _result("# Half", "length"), _result("# Whole"))
    assert rr.run_role("role_a", "p", retry_truncated=True) == "# Whole"
    assert calls[1]["max_tokens"] == 2000


def test_run_role_no_room_to_retry_fails_without_a_second_call(
    models: _Models, monkeypatch: pytest.MonkeyPatch
) -> None:
    models.listed = {_MODEL: _info(1000)}
    calls = _run(monkeypatch, _result("# Half", "length"))
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(rr, "log_event", lambda name, **kw: events.append((name, kw)))
    with pytest.raises(rr.RoleOutputIncomplete) as excinfo:
        rr.run_role("role_a", "p", retry_truncated=True, job_id="j1")
    assert excinfo.value.reason == "truncated"
    assert len(calls) == 1
    names = [n for n, _ in events]
    assert "role_output_truncated_retry" not in names
    assert ("role_output_incomplete", {"role": "role_a", "job_id": "j1", "reason": "truncated"}) in events


def test_run_role_null_content_cut_off_is_capped(models: _Models, monkeypatch: pytest.MonkeyPatch) -> None:
    models.listed = {_MODEL: _info(1500)}
    err = OpenRouterError("Content not a string", kind="malformed", finish_reason="length", completion_tokens=1000)
    calls = _run(monkeypatch, err, _result("# Whole"))
    assert rr.run_role("role_a", "p", retry_truncated=True) == "# Whole"
    assert calls[1]["max_tokens"] == 1500


@pytest.mark.parametrize("retry_truncated", [True, False])
def test_run_role_reads_no_model_list_without_a_cut_off(
    models: _Models, monkeypatch: pytest.MonkeyPatch, retry_truncated: bool
) -> None:
    _run(monkeypatch, _result("# Whole"))
    rr.run_role("role_a", "p", retry_truncated=retry_truncated)
    assert models.calls == 0


def test_run_role_reads_no_model_list_on_a_cut_off_without_retry(
    models: _Models, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run(monkeypatch, _result("# Half", "length"))
    assert rr.run_role("role_a", "p") == "# Half"
    assert models.calls == 0


# ── outreach drafts ──────────────────────────────────────────────────────────

_CONTACT = {
    "name": "Pat Example",
    "title": "Director",
    "company": "Acme",
    "url": "https://example.invalid/pat",
    "connected_on": "2026-01-01",
}


def _outreach(
    tmp_path: Any, outcomes: list[object], events: list[tuple[str, dict[str, Any]]] | None = None
) -> tuple[str | None, list[dict[str, Any]]]:
    from findajob.find_contacts import generate_outreach

    calls: list[dict[str, Any]] = []
    seen = events if events is not None else []

    def _fake(**kwargs: Any) -> CompletionResult:
        calls.append(kwargs)
        out = outcomes.pop(0)
        if isinstance(out, Exception):
            raise out
        assert isinstance(out, CompletionResult)
        return out

    with (
        patch("findajob.find_contacts.complete", _fake),
        patch("findajob.find_contacts.role_max_tokens", lambda role: 1000),
        patch("findajob.find_contacts.log_event", lambda name, **kw: seen.append((name, kw))),
    ):
        path = generate_outreach(
            _CONTACT, "Acme", "JD", str(tmp_path / "o"), "P", "PR", "20260505-120000", "C", "", conn=None
        )
    return path, calls


def test_outreach_retry_is_capped_at_the_model_limit(models: _Models, tmp_path: Any) -> None:
    models.listed = {_MODEL: _info(1500)}
    path, calls = _outreach(tmp_path, [_result("Hi Pat, I", "length"), _result("Hi Pat, done.")])
    assert path and "Hi Pat, done." in open(path).read()
    assert calls[1]["max_tokens"] == 1500


def test_outreach_retry_above_the_model_limit_is_twice(models: _Models, tmp_path: Any) -> None:
    models.listed = {_MODEL: _info(5000)}
    path, calls = _outreach(tmp_path, [_result("Hi Pat, I", "length"), _result("Hi Pat, done.")])
    assert path
    assert calls[1]["max_tokens"] == 2000


def test_outreach_no_limit_listed_retries_at_twice(models: _Models, tmp_path: Any) -> None:
    models.listed = {_MODEL: _info(None)}
    path, calls = _outreach(tmp_path, [_result("Hi Pat, I", "length"), _result("Hi Pat, done.")])
    assert path
    assert calls[1]["max_tokens"] == 2000


def test_outreach_null_content_cut_off_is_capped(models: _Models, tmp_path: Any) -> None:
    models.listed = {_MODEL: _info(1500)}
    err = OpenRouterError("Content not a string", kind="malformed", finish_reason="length", completion_tokens=1000)
    path, calls = _outreach(tmp_path, [err, _result("Hi Pat, done.")])
    assert path
    assert calls[1]["max_tokens"] == 1500


@pytest.mark.parametrize("first", ["text", "null"])
def test_outreach_no_room_to_retry_writes_no_file_and_makes_one_call(
    models: _Models, tmp_path: Any, first: str
) -> None:
    models.listed = {_MODEL: _info(1000)}
    cut: object = (
        _result("Hi Pat, I", "length")
        if first == "text"
        else OpenRouterError("Content not a string", kind="malformed", finish_reason="length", completion_tokens=1000)
    )
    events: list[tuple[str, dict[str, Any]]] = []
    path, calls = _outreach(tmp_path, [cut], events)
    assert path is None
    assert len(calls) == 1
    names = [n for n, _ in events]
    assert "role_output_truncated_retry" not in names
    assert ("role_output_incomplete", {"role": "outreach_drafter", "job_id": None, "reason": "truncated"}) in events


def test_outreach_reads_no_model_list_without_a_cut_off(models: _Models, tmp_path: Any) -> None:
    path, _ = _outreach(tmp_path, [_result("Hi Pat, done.")])
    assert path
    assert models.calls == 0
