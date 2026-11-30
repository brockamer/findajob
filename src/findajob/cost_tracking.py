"""cost_log row writer for `findajob.llm.openrouter` callers.

Wrap-pattern for every call site: after `complete()` returns successfully,
call `log_call(conn, job_id=..., operation=role, model=result.model,
input_text=prompt, output_text=result.text, latency_ms=..., success=True,
cost_usd_override=result.cost_usd, input_tokens_override=result.prompt_tokens,
output_tokens_override=result.completion_tokens)`.

The ``model`` a row records is the one the transport reports it sent
(``CompletionResult.model``, ``StreamFinish.model``, or ``OpenRouterError.model``
on a billed failure), never a re-read of the role file: a role file edited
while a call is in flight, or a value cached at import, cannot make a row
name a model that was not called. :func:`role_model` is for the rows where no
call happened (a prefilter hit that logs an explicit zero) and for the
pre-call projection.

The override trio is required on every call — API-authoritative cost
from ``response.usage.cost`` when the LLM was actually called, or an
explicit ``0.0`` / ``0`` for a no-completion hit (prefilter reject,
pre-response error). `log_call` does not estimate a cost when an override
is omitted (#1145); a caller that cannot supply a real value is a bug.

Usage:
    from findajob.cost_tracking import log_call
    log_call(conn, job_id="...", operation="score",
             model=result.model,
             input_text=prompt, output_text=response,
             latency_ms=2300, success=True,
             cost_usd_override=result.cost_usd,
             input_tokens_override=result.prompt_tokens,
             output_tokens_override=result.completion_tokens)
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING

from findajob.audit import log_event
from findajob.llm.model_resolver import ModelConfigError, resolve

if TYPE_CHECKING:
    from findajob.llm.openrouter import OpenRouterError


def role_model(role_name: str, roles_dir: Path | None = None) -> str:
    """The ``openrouter:<id>`` a role calls now: the operator's override, else the role file's default.

    Returns ``"unknown"`` when the role has no model (missing file, or no
    ``model:`` line); the ``cost_log.model`` column then stores ``"unknown"``.
    The decision is :func:`findajob.llm.model_resolver.resolve`'s.

    ``roles_dir`` is for tests; production callers omit it and read from
    ``$BASE/config``. A given ``roles_dir`` reads its overrides from its parent
    directory, and only when it is named ``roles``.
    """
    try:
        return resolve(role_name, roles_dir=roles_dir).log_id
    except ModelConfigError:
        return "unknown"


def billed_error_model(err: OpenRouterError, role: str) -> str:
    """Return the model a billed :class:`OpenRouterError` should log.

    A billed error (``err.cost_usd is not None``) is raised only after the
    transport resolved the model, so ``err.model`` is always set there. If it
    is ``None`` something upstream broke that contract: emit
    ``cost_log_model_missing`` so the gap is visible, then fall back to the
    role file's model rather than writing a row with no model.
    """
    if err.model:
        return err.model
    log_event("cost_log_model_missing", operation=role, kind=err.kind)
    return role_model(role)


def log_call(
    conn: sqlite3.Connection,
    *,
    job_id: str | None,
    operation: str,
    model: str,
    cost_usd_override: float,
    input_tokens_override: int,
    output_tokens_override: int,
    input_text: str | None = None,
    output_text: str | None = None,
    latency_ms: int | None = None,
    success: bool = True,
    error_message: str | None = None,
) -> None:
    """Insert a cost_log row.

    ``cost_usd_override``, ``input_tokens_override`` and
    ``output_tokens_override`` are required (#1145) — every caller must
    hand over the real cost and token counts, either API-authoritative
    from ``response.usage`` (the LLM wrapper path) or an explicit
    ``0.0`` / ``0`` for a no-completion hit (prefilter reject,
    pre-response error). There is no heuristic fallback: a caller that
    cannot supply a real value is a bug, not a case to estimate around.
    """
    conn.execute(
        """
        INSERT INTO cost_log
            (job_id, operation, model, latency_ms, success, error_message,
             input_tokens, output_tokens, cost_usd)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            job_id,
            operation,
            model,
            latency_ms,
            1 if success else 0,
            error_message,
            input_tokens_override,
            output_tokens_override,
            cost_usd_override,
        ),
    )
