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
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from findajob.audit import log_event
from findajob.cost_tracking import billed_error_model, log_call
from findajob.llm.model_resolver import ModelConfigError, resolve, role_max_tokens
from findajob.llm.openrouter import (
    DEFAULT_MAX_TOKENS,
    FreeModelsPaused,
    LLMSpendCeilingExceeded,
    OpenRouterError,
    complete,
)
from findajob.openrouter_models import fetch_models

_on_no_credit: Callable[[], None] | None = None


@contextmanager
def on_no_credit(callback: Callable[[], None]) -> Iterator[None]:
    """Inside the block, call ``callback`` each time a :func:`run_role` call is refused for no credit.

    That is an HTTP 402, or the ``no_credit`` pause a 402 becomes in free mode; no other error
    counts. For the whole process, so only a process that does one job's work may use it. The
    callback must not raise. The call's own outcome does not change.
    """
    global _on_no_credit
    before = _on_no_credit
    _on_no_credit = callback
    try:
        yield
    finally:
        _on_no_credit = before


def refused_for_no_credit(err: OpenRouterError | FreeModelsPaused) -> bool:
    """True when OpenRouter answered 402: the account has no credit."""
    return err.reason == "no_credit" if isinstance(err, FreeModelsPaused) else err.status_code == 402


class RoleOutputIncomplete(Exception):
    """A role's answer was still cut off after the retry, or came back empty (#1495).

    Raised only by ``run_role(..., retry_truncated=True)``. ``reason`` is
    ``"truncated"`` or ``"empty"``.
    """

    def __init__(self, role: str, reason: str) -> None:
        super().__init__(f"{role}: output {reason}")
        self.role = role
        self.reason = reason


def retry_max_tokens(role: str, first: int) -> int | None:
    """The ``max_tokens`` for the cut-off retry, or ``None`` when a retry cannot ask for more (#1502).

    Twice ``first`` (the first attempt's limit), capped at the advertised
    completion limit of the model ``role`` resolves to now: the id the retry
    sends. With no limit to read (the model list unavailable, the model not in
    it, no positive limit listed, or the role has no model), the retry asks for twice
    ``first``. Called only once an answer was cut off, so a normal call never
    reads the model list.
    """
    limit = 2 * first
    cap = model_output_limit(role)
    if cap is not None:
        limit = min(limit, cap)
    return limit if limit > first else None


def model_output_limit(role: str) -> int | None:
    """The advertised completion limit of the model ``role`` resolves to now, or ``None``.

    ``None`` when there is no limit to read: the role has no model, the model
    list is unavailable, the model is not in it, or it lists no positive limit.
    Shared by :func:`retry_max_tokens` and the voice processor (#1146).
    """
    try:
        api_id = resolve(role).api_id
    except ModelConfigError:
        return None
    models = fetch_models()
    info = models.get(api_id) if models is not None else None
    if info is not None and info.max_completion_tokens is not None and info.max_completion_tokens > 0:
        return info.max_completion_tokens
    return None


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
    role's ``max_tokens`` (capped at the model's completion limit, see
    :func:`retry_max_tokens`), with twice the timeout; an answer still cut off,
    one with no room for a longer retry, or an empty one, raises :class:`RoleOutputIncomplete` instead of returning
    text the caller would save. Every attempt writes its own cost row.
    """
    text, cut = _call_once(
        role, prompt, cached_prefix=cached_prefix, pin_provider=pin_provider, conn=conn, job_id=job_id, timeout=timeout
    )
    if not retry_truncated:
        return text
    limit = retry_max_tokens(role, role_max_tokens(role) or DEFAULT_MAX_TOKENS) if cut else None
    if limit is not None:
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
    except LLMSpendCeilingExceeded:
        raise
    except FreeModelsPaused as e:
        if _on_no_credit is not None and refused_for_no_credit(e):
            _on_no_credit()
        raise
    except OpenRouterError as e:
        if _on_no_credit is not None and refused_for_no_credit(e):
            _on_no_credit()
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
