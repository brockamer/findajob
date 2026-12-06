"""LLM role runner — single OpenRouter call wrapped with cost-log persistence.

Consolidates the byte-equivalent copies that lived in
`findajob.prep.role_runner` and `findajob.interview.role_runner` after
M3's import-only extractions (#537). The two duplicates are removed in
this PR; their callsites now import from here.

This is the canonical surface for any future caller that needs:
- a single OpenRouter call (with optional prompt-cache prefix and
  provider pinning)
- API-authoritative cost logging via `cost_log` (when `conn` is provided)
- silent recovery from `OpenRouterError` (returns "" rather than raising)
- best-effort cost-log writes (failures don't break the caller)
"""

import re
import sqlite3
import time
from typing import Any

from findajob.audit import log_event
from findajob.cost_tracking import billed_error_model, log_call
from findajob.llm.model_resolver import role_max_tokens
from findajob.llm.openrouter import (
    DEFAULT_MAX_TOKENS,
    FreeModelsPaused,
    LLMSpendCeilingExceeded,
    OpenRouterError,
    complete,
)


class RoleOutputIncomplete(Exception):
    """A role's answer was still cut off after the retry, or came back empty (#1495).

    Raised only by ``run_role(..., retry_truncated=True)``. ``reason`` is
    ``"truncated"`` or ``"empty"``.
    """

    def __init__(self, role: str, reason: str) -> None:
        super().__init__(f"{role}: output {reason}")
        self.role = role
        self.reason = reason


def run_role(
    role: str,
    prompt: str,
    *,
    cached_prefix: str | None = None,
    pin_provider: str | None = None,
    conn: sqlite3.Connection | None = None,
    job_id: str | None = None,
    timeout: int = 300,
    retry_truncated: bool = False,
) -> str:
    """Call openrouter.complete() and return assistant text.

    When ``conn`` is provided, a cost_log row is written after a successful
    response. Cost-log failures are swallowed — they cannot break the
    caller. Each call writes at most one row; caller-side retries
    (e.g. prep's briefing_writer retry) intentionally produce multiple
    rows by invoking run_role() multiple times.

    By default a cut-off answer (``finish_reason == "length"``) is returned
    as it is and an error returns ``""``. With ``retry_truncated=True`` (#1495)
    a cut-off answer is discarded and the call is made once more at twice the
    role's ``max_tokens``, with twice the timeout; an answer still cut off, or
    an empty one, raises :class:`RoleOutputIncomplete` instead of returning
    text the caller would save. Every attempt writes its own cost row.
    """
    text, cut = _call_once(
        role, prompt, cached_prefix=cached_prefix, pin_provider=pin_provider, conn=conn, job_id=job_id, timeout=timeout
    )
    if not retry_truncated:
        return text
    if cut:
        limit = 2 * (role_max_tokens(role) or DEFAULT_MAX_TOKENS)
        log_event("role_output_truncated_retry", role=role, job_id=job_id, max_tokens=limit)
        text, cut = _call_once(
            role,
            prompt,
            cached_prefix=cached_prefix,
            pin_provider=pin_provider,
            conn=conn,
            job_id=job_id,
            timeout=2 * timeout,
            max_tokens=limit,
        )
    if cut or not text:
        reason = "truncated" if cut else "empty"
        log_event("role_output_incomplete", role=role, job_id=job_id, reason=reason)
        raise RoleOutputIncomplete(role, reason)
    return text


def _call_once(
    role: str,
    prompt: str,
    *,
    cached_prefix: str | None,
    pin_provider: str | None,
    conn: sqlite3.Connection | None,
    job_id: str | None,
    timeout: int,
    max_tokens: int | None = None,
) -> tuple[str, bool]:
    """One call. Returns the cleaned text and whether the answer was cut off at ``max_tokens``."""
    overrides: dict[str, Any] = {"max_tokens": max_tokens} if max_tokens is not None else {}
    start = time.time()
    try:
        result = complete(
            role=role,
            prompt=prompt,
            cached_prefix=cached_prefix,
            pin_provider=pin_provider,
            timeout_s=timeout,
            job_id=job_id,
            **overrides,
        )
    except (LLMSpendCeilingExceeded, FreeModelsPaused):
        raise
    except OpenRouterError as e:
        log_event("openrouter_failure", role=role, kind=e.kind, status_code=e.status_code, message=str(e)[:300])
        # #955: OpenRouter bills for consumed tokens even when the response is
        # unusable (null content on finish_reason=length, etc). Record the
        # billed cost when usage was returned (e.cost_usd is not None) so
        # spend_this_month() doesn't under-count during failure storms. A
        # pre-response failure (network/auth — e.cost_usd is None) never billed,
        # so no row is written and free failures don't inflate the spend total.
        if conn is not None and e.cost_usd is not None:
            try:
                log_call(
                    conn,
                    job_id=job_id,
                    operation=role,
                    model=billed_error_model(e, role),
                    input_text=prompt,
                    output_text="",
                    latency_ms=int((time.time() - start) * 1000),
                    success=False,
                    error_message=f"{e.kind}: {str(e)[:200]}",
                    cost_usd_override=e.cost_usd,
                    input_tokens_override=e.prompt_tokens or 0,
                    output_tokens_override=e.completion_tokens or 0,
                )
                conn.commit()
            except Exception as log_err:  # noqa: BLE001 — cost tracking is best-effort
                log_event("cost_log_failed", operation=role, error=f"{type(log_err).__name__}: {log_err}")
        return "", e.finish_reason == "length"
    latency_ms = int((time.time() - start) * 1000)

    # #737: openrouter_truncated emission moved into the wrapper so every
    # direct-complete() caller (run_role, discoverer, future probes) gets the
    # diagnostic uniformly. The wrapper fires the event for us when
    # result.finish_reason == "length"; the job_id we passed above is on the
    # event payload.

    text = re.sub(r"<think>.*?</think>", "", result.text, flags=re.DOTALL).strip()

    # #955: log on every terminating branch. A billed-but-empty response
    # (``text`` strips to "") still incurred cost; only ``conn`` presence
    # gates the write. The old ``and text`` guard silently dropped these
    # rows, under-counting spend_this_month() during empty-output storms.
    if conn is not None:
        try:
            log_call(
                conn,
                job_id=job_id,
                operation=role,
                model=result.model,
                input_text=prompt,
                output_text=result.text,
                latency_ms=latency_ms,
                success=True,
                cost_usd_override=result.cost_usd,
                input_tokens_override=result.prompt_tokens,
                output_tokens_override=result.completion_tokens,
            )
            conn.commit()
        except Exception as e:  # noqa: BLE001 — cost tracking is best-effort
            log_event("cost_log_failed", operation=role, error=f"{type(e).__name__}: {e}")
    return text, result.finish_reason == "length"
