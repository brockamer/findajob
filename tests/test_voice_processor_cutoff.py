"""A cut-off voice redaction is a failure, never a saved file (#1146).

The interview asks for 3,000 to 8,000 words and the voice processor echoes
every word back. A reply the model stopped at its token limit used to be
written as a successful redaction. These tests pin that a cut-off reply, soft
(text with ``finish_reason == "length"``) or hard (no text), raises
:class:`VoiceSamplesTooLong`, that its cost is still logged, that inject()
writes no ``voice-samples.md`` and says why, and that the call asks for the
role's limit capped at the chosen model's own output limit.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import findajob.llm.role_runner as rr
from findajob.llm.model_resolver import ResolvedModel, role_max_tokens
from findajob.llm.openrouter import CompletionResult, OpenRouterError
from findajob.onboarding import voice_processor as vp
from findajob.onboarding.injector import inject
from findajob.onboarding.voice_processor import VoiceSamplesTooLong, process_voice_samples, redact_voice_samples
from findajob.openrouter_models import ModelInfo

_COST_LOG_SCHEMA = """
CREATE TABLE cost_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT,
    operation TEXT NOT NULL,
    model TEXT NOT NULL,
    latency_ms INTEGER,
    success INTEGER DEFAULT 1,
    error_message TEXT,
    logged_at TEXT DEFAULT (datetime('now')),
    input_tokens INTEGER,
    output_tokens INTEGER,
    cost_usd REAL
);
"""

_PROSE = "I lived for a while in a house by the river with my friend Jane Doe."


def _result(text: str, finish: str | None) -> CompletionResult:
    return CompletionResult(
        text=text,
        prompt_tokens=9000,
        completion_tokens=32768,
        cached_tokens=0,
        cost_usd=0.42,
        generation_id="gen-vp-cut",
        model="openrouter:vendor/model-a-20261201",
        finish_reason=finish,
    )


def _cost_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(_COST_LOG_SCHEMA)
    return conn


# ── the processor ────────────────────────────────────────────────────────────


def test_a_reply_cut_off_at_its_limit_raises_too_long() -> None:
    with patch.object(vp, "complete", return_value=_result("I lived for a while in a ho", "length")):
        with pytest.raises(VoiceSamplesTooLong):
            redact_voice_samples(_PROSE)


def test_process_voice_samples_lets_too_long_through() -> None:
    """The convenience wrapper must not turn a cut-off into ``(cleaned, False)``."""
    with patch.object(vp, "complete", return_value=_result("partial", "length")):
        with pytest.raises(VoiceSamplesTooLong):
            process_voice_samples("# Heading\n\n" + _PROSE, redact=True)


def test_a_cut_off_reply_still_logs_its_cost_as_a_failure() -> None:
    conn = _cost_conn()
    with patch.object(vp, "complete", return_value=_result("partial", "length")):
        with pytest.raises(VoiceSamplesTooLong):
            redact_voice_samples(_PROSE, conn=conn)
    rows = conn.execute("SELECT operation, model, success, cost_usd, output_tokens FROM cost_log").fetchall()
    assert len(rows) == 1
    row = rows[0]
    assert row["operation"] == "voice_processor"
    assert row["model"] == "openrouter:vendor/model-a-20261201"
    assert row["success"] == 0
    assert row["cost_usd"] == 0.42
    assert row["output_tokens"] == 32768


def test_a_cut_off_with_no_text_raises_too_long_and_logs_a_billed_cost() -> None:
    """The transport raises when the limit left no text at all; that is the same cut-off."""
    err = OpenRouterError(
        "content null",
        kind="malformed",
        finish_reason="length",
        prompt_tokens=9000,
        completion_tokens=32768,
        cost_usd=0.4,
        model="openrouter:vendor/model-a-20261201",
    )
    conn = _cost_conn()
    with patch.object(vp, "complete", side_effect=err):
        with pytest.raises(VoiceSamplesTooLong):
            redact_voice_samples(_PROSE, conn=conn)
    rows = conn.execute("SELECT success, cost_usd, model FROM cost_log").fetchall()
    assert [(r["success"], r["cost_usd"], r["model"]) for r in rows] == [(0, 0.4, "openrouter:vendor/model-a-20261201")]


def test_another_error_still_returns_the_cleaned_text_with_false() -> None:
    """Only a cut-off changes; an outage keeps the #634 ``(cleaned, False)`` contract."""
    with patch.object(vp, "complete", side_effect=OpenRouterError("boom", kind="upstream")):
        assert redact_voice_samples(_PROSE) == (_PROSE, False)


def test_a_finished_reply_is_still_a_success() -> None:
    with patch.object(vp, "complete", return_value=_result("Generalized prose.", "stop")):
        assert redact_voice_samples(_PROSE) == ("Generalized prose.", True)


def test_the_log_event_for_a_cut_off_carries_no_sample_text() -> None:
    with patch.object(vp, "complete", return_value=_result("I lived for a while", "length")):
        with patch.object(vp, "log_event") as log_event:
            with pytest.raises(VoiceSamplesTooLong):
                redact_voice_samples(_PROSE)
    names = [c.args[0] for c in log_event.call_args_list]
    assert "voice_processor_truncated" in names
    for call in log_event.call_args_list:
        dumped = repr(call)
        assert "Jane Doe" not in dumped
        assert "I lived" not in dumped


# ── the limits the call asks for ─────────────────────────────────────────────


def _info(max_completion: int | None) -> ModelInfo:
    return ModelInfo(
        id="vendor/model-a",
        name="Vendor: Model A",
        input_per_mtok=1.0,
        output_per_mtok=2.0,
        context_length=200_000,
        max_completion_tokens=max_completion,
        has_web_search=False,
        web_search_price_per_request=None,
    )


def _capture(monkeypatch: pytest.MonkeyPatch, listed: dict[str, ModelInfo] | None) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    def _fake_complete(role: str, prompt: str, **kwargs: Any) -> CompletionResult:
        captured.update(kwargs)
        return _result("Generalized prose.", "stop")

    monkeypatch.setattr(vp, "complete", _fake_complete)
    monkeypatch.setattr(rr, "resolve", lambda role: ResolvedModel(role=role, api_id="vendor/model-a", source="default"))
    monkeypatch.setattr(rr, "fetch_models", lambda fresh=False: listed)
    return captured


def test_the_role_file_leaves_room_for_the_longest_requested_sample() -> None:
    """8,000 words is about 10,700 tokens, and the default model's thinking counts too."""
    limit = role_max_tokens("voice_processor")
    assert limit is not None and limit >= 32768


def test_the_call_asks_for_the_role_limit_when_the_model_allows_it(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _capture(monkeypatch, {"vendor/model-a": _info(128_000)})
    redact_voice_samples(_PROSE)
    assert captured["max_tokens"] == role_max_tokens("voice_processor")


def test_the_call_is_capped_at_the_model_output_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _capture(monkeypatch, {"vendor/model-a": _info(16_000)})
    redact_voice_samples(_PROSE)
    assert captured["max_tokens"] == 16_000


def test_with_no_model_list_the_call_asks_for_the_role_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _capture(monkeypatch, None)
    redact_voice_samples(_PROSE)
    assert captured["max_tokens"] == role_max_tokens("voice_processor")


def test_the_default_timeout_covers_a_long_echo(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _capture(monkeypatch, None)
    process_voice_samples(_PROSE, redact=True)
    assert captured["timeout_s"] >= 600


# ── inject() ─────────────────────────────────────────────────────────────────


def test_inject_writes_no_voice_file_for_a_cut_off_and_says_why(tmp_path: Path) -> None:
    from tests.test_onboarding_injector import _MIN_FILES

    files = {**_MIN_FILES, "voice-samples.md": _PROSE}
    with patch.object(vp, "complete", return_value=_result("I lived for a while in a ho", "length")):
        result = inject(tmp_path, files, skip_smoke_check=True)

    voice_dest = tmp_path / "candidate_context" / "voice_samples" / "voice-samples.md"
    assert not voice_dest.exists(), "a cut-off redaction must never land on disk"
    assert result.voice_samples_redact_failed is True
    assert result.voice_samples_too_long is True
    assert (tmp_path / "candidate_context" / "profile.md").exists(), "other files commit normally"


def test_inject_reports_an_outage_as_not_too_long(tmp_path: Path) -> None:
    from tests.test_onboarding_injector import _MIN_FILES

    files = {**_MIN_FILES, "voice-samples.md": _PROSE}
    with patch.object(vp, "complete", side_effect=OpenRouterError("boom", kind="upstream")):
        result = inject(tmp_path, files, skip_smoke_check=True)
    assert result.voice_samples_redact_failed is True
    assert result.voice_samples_too_long is False


def test_an_empty_reply_logs_its_cost_as_a_failure() -> None:
    conn = _cost_conn()
    with patch.object(vp, "complete", return_value=_result("   ", "stop")):
        assert redact_voice_samples(_PROSE, conn=conn) == (_PROSE, False)
    assert [r["success"] for r in conn.execute("SELECT success FROM cost_log")] == [0]
