"""Tidy a job posting once, with a small model, the first time someone opens it (#1512).

``jobs.jd_clean_md`` holds the Markdown a model laid out from ``jobs.raw_jd_text`` and
``jobs.jd_clean_key`` the :func:`findajob.posting_format.cache_key` of the text it was made from.
A row whose key is current and whose copy is NULL means a tidy was tried and gave no usable
result: it is never tried again for that text. The key is checked when the copy is read, so no
writer of ``raw_jd_text`` has to change.

"At most once" is one conditional UPDATE, :func:`claim`, committed before the model is called.
Only the caller whose UPDATE changed a row makes the call, so two tabs cannot both pay.

No event or log line in this module carries posting text.
"""

from __future__ import annotations

import os
import sqlite3
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from findajob import posting_format
from findajob.audit import log_event
from findajob.classification import jd_is_usable
from findajob.cost_tracking import billed_error_model, log_call
from findajob.llm.model_resolver import ModelConfigError, free_mode_enabled, resolve
from findajob.llm.openrouter import (
    CompletionResult,
    FreeModelsPaused,
    LLMSpendCeilingExceeded,
    OpenRouterError,
    complete,
)

ROLE = "posting_formatter"
# A posting shorter than this is not worth a call: it has little to lay out.
MIN_TIDY_CHARS = 400
# A longer posting is not tidied: a model's reply for it is long, slow and likely to be cut off.
MAX_TIDY_CHARS = 16000
_TIMEOUT_S = 60


def _field(row: sqlite3.Row | Mapping[str, object], name: str) -> object:
    return row[name]


def cached_md(row: sqlite3.Row | Mapping[str, object]) -> str | None:
    """The tidied Markdown for this row's current text, or ``None`` (no copy, or the text changed)."""
    md = _field(row, "jd_clean_md")
    if not isinstance(md, str) or not md.strip():
        return None
    raw = _field(row, "raw_jd_text")
    if _field(row, "jd_clean_key") != posting_format.cache_key(raw if isinstance(raw, str) else None):
        return None
    return md


def has_attempt(row: sqlite3.Row | Mapping[str, object]) -> bool:
    """True when a tidy was claimed for this row's current text, whether or not it gave a copy."""
    raw = _field(row, "raw_jd_text")
    return _field(row, "jd_clean_key") == posting_format.cache_key(raw if isinstance(raw, str) else None)


def claim(conn: sqlite3.Connection, job_id: str, key: str) -> bool:
    """Take the one attempt for ``key``. True for exactly one caller; committed before it returns."""
    cur = conn.execute(
        "UPDATE jobs SET jd_clean_key = ?, jd_clean_md = NULL"
        " WHERE id = ? AND (jd_clean_key IS NULL OR jd_clean_key != ?)",
        (key, job_id, key),
    )
    conn.commit()
    return cur.rowcount == 1


def store(conn: sqlite3.Connection, job_id: str, key: str, md: str) -> bool:
    """Save the tidied copy, only while ``key`` is still the row's claim and no copy is stored."""
    cur = conn.execute(
        "UPDATE jobs SET jd_clean_md = ? WHERE id = ? AND jd_clean_key = ? AND jd_clean_md IS NULL",
        (md, job_id, key),
    )
    conn.commit()
    return cur.rowcount == 1


def release(conn: sqlite3.Connection, job_id: str, key: str) -> bool:
    """Give the attempt back so a later open tries again. Frees only an unfinished claim with this key."""
    cur = conn.execute(
        "UPDATE jobs SET jd_clean_key = NULL WHERE id = ? AND jd_clean_key = ? AND jd_clean_md IS NULL",
        (job_id, key),
    )
    conn.commit()
    return cur.rowcount == 1


# --------------------------------------------------------------------------- the call


def available() -> bool:
    """Whether a tidy may be offered at all: a key is set and free mode is not about to pick a paid model.

    While free mode is on, the role is tidied only if it resolves to a vetted free model
    (``source == "free_mode"``). The role is in no ``free_models.yaml``, so in practice free mode
    means the plain layout only, never a surprise paid call. The spend ceiling is not checked here:
    :func:`findajob.llm.openrouter.complete` checks it, and the caller answers "no tidy".
    """
    if not os.environ.get("OPENROUTER_API_KEY", "").strip():
        return False
    try:
        resolved = resolve(ROLE)
    except ModelConfigError:
        return False
    if free_mode_enabled():
        return resolved.source == "free_mode"
    return True


def posting_eligible(raw: str | None, synthetic: bool, *, source: str | None = None) -> bool:
    """Whether this posting text is worth tidying: real, neither too short nor too long, not a synthetic job's.

    ``source`` is ``source_text(raw)`` when the caller already has it.
    """
    if synthetic or not raw or not jd_is_usable(raw):  # jd_is_usable refuses a fetch stand-in
        return False
    if source is None:
        source = posting_format.source_text(raw)
    return MIN_TIDY_CHARS <= len(source) <= MAX_TIDY_CHARS


def build_prompt(source: str) -> str:
    """The user message for the role: the posting between fences. The rules live in the role file."""
    return f"POSTING:\n<<<\n{source}\n>>>"


@dataclass(frozen=True)
class TidyOutcome:
    """What :func:`tidy_posting` did.

    ``status`` is ``tidied`` (a copy was just stored, ``md`` set), ``cached`` (a copy was already
    stored, ``md`` set), ``rejected`` (a call was made and its output not used; the claim is kept),
    ``released`` (no usable call; the claim was given back so a later open tries again) or
    ``skipped`` (nothing was done: unavailable, ineligible, an unknown job or an attempt already made).
    ``reason`` is a short code and never holds posting text.
    """

    status: Literal["tidied", "cached", "rejected", "released", "skipped"]
    md: str | None = None
    reason: str = ""


_SKIPPED = TidyOutcome("skipped")


def _log_cost(
    conn: sqlite3.Connection,
    job_id: str,
    *,
    model: str,
    cost_usd: float,
    prompt_tokens: int,
    completion_tokens: int,
    latency_ms: int,
    success: bool,
    error_kind: str | None = None,
) -> None:
    try:
        log_call(
            conn,
            job_id=job_id,
            operation=ROLE,
            model=model,
            cost_usd_override=cost_usd,
            input_tokens_override=prompt_tokens,
            output_tokens_override=completion_tokens,
            latency_ms=latency_ms,
            success=success,
            error_message=error_kind,
        )
        conn.commit()
    except sqlite3.Error as e:
        log_event("cost_log_failed", operation=ROLE, error=type(e).__name__)


# Unbilled error kinds where the request may have reached the provider: a timeout or a dropped
# connection (``network``), or an unexpected transport error such as the connection closing while
# the answer was read (``unknown``). ``upstream``, ``rate_limit`` and the rest are answers from
# OpenRouter that billed nothing.
_MAYBE_REACHED_KINDS = frozenset({"network", "unknown"})


def _release(conn: sqlite3.Connection, job_id: str, key: str, reason: str) -> TidyOutcome:
    release(conn, job_id, key)
    log_event("posting_tidy_released", job_id=job_id, reason=reason)
    return TidyOutcome("released", reason=reason)


def _reject(job_id: str, reason: str, kept_share: float = 0.0) -> TidyOutcome:
    log_event("posting_tidy_rejected", job_id=job_id, reason=reason, kept_share=round(kept_share, 3))
    return TidyOutcome("rejected", reason=reason)


def _judge(conn: sqlite3.Connection, job_id: str, key: str, source: str, result: CompletionResult) -> TidyOutcome:
    md = (result.text or "").strip()
    if result.finish_reason == "length":
        return _reject(job_id, "truncated")
    if not md:
        return _reject(job_id, "empty")
    verdict = posting_format.check_tidy(source, md)
    if not verdict.ok:
        return _reject(job_id, verdict.reason, verdict.kept_share)
    if not store(conn, job_id, key, md):
        # The posting changed under the call: the copy no longer belongs to this key.
        return _reject(job_id, "superseded", verdict.kept_share)
    log_event("posting_tidy_done", job_id=job_id, cost_usd=result.cost_usd, kept_share=round(verdict.kept_share, 3))
    return TidyOutcome("tidied", md=md)


def tidy_posting(conn: sqlite3.Connection, job_id: str) -> TidyOutcome:
    """Tidy one job's posting with the small model, once per posting text.

    The attempt is claimed (and committed) before the call, so a second caller makes none. A call
    that was made and gave nothing usable (cut off, empty, a guard reject, a billed error) keeps the
    claim and is never retried for that text; so is a timeout or dropped connection, which may have
    reached the provider. A pause, the spend ceiling, a connection that never left this machine (a name
    that did not resolve, a refused connection), any other unbilled error or an unexpected exception
    gives the claim back. Nothing here is a failure of the page: the plain layout stays whatever the outcome.
    """
    row = conn.execute(
        "SELECT raw_jd_text, jd_clean_md, jd_clean_key, synthetic FROM jobs WHERE id = ?", (job_id,)
    ).fetchone()
    if row is None:
        return _SKIPPED
    cached = cached_md(row)
    if cached is not None:
        return TidyOutcome("cached", md=cached)
    raw = row["raw_jd_text"] if isinstance(row, sqlite3.Row) else row[0]
    synthetic = bool(row["synthetic"] if isinstance(row, sqlite3.Row) else row[3])
    source = posting_format.source_text(raw)
    if not available() or not posting_eligible(raw, synthetic, source=source):
        return _SKIPPED
    key = posting_format.cache_key(raw)
    if not claim(conn, job_id, key):
        return _SKIPPED

    started = time.monotonic()
    try:
        result = complete(role=ROLE, prompt=build_prompt(source), timeout_s=_TIMEOUT_S, job_id=job_id)
    except FreeModelsPaused:
        return _release(conn, job_id, key, "free_paused")
    except LLMSpendCeilingExceeded:
        return _release(conn, job_id, key, "spend_ceiling")
    except OpenRouterError as e:
        if e.cost_usd is None:
            if e.kind in _MAYBE_REACHED_KINDS and e.request_sent:
                # A timeout or a dropped connection may still have been billed and may happen again:
                # keep the claim, so reopening the page cannot start the call over and over. A
                # connection dropped while the answer was read reaches us as ``unknown``. A name
                # that did not resolve or a refused connection sent nothing: give the claim back.
                log_event("posting_tidy_failed", job_id=job_id, kind=e.kind)
                return TidyOutcome("rejected", reason=e.kind)
            return _release(conn, job_id, key, "unbilled_error")
        _log_cost(
            conn,
            job_id,
            model=billed_error_model(e, ROLE),
            cost_usd=e.cost_usd,
            prompt_tokens=e.prompt_tokens or 0,
            completion_tokens=e.completion_tokens or 0,
            latency_ms=int((time.monotonic() - started) * 1000),
            success=False,
            error_kind=e.kind,
        )
        log_event("posting_tidy_failed", job_id=job_id, kind=e.kind)
        return TidyOutcome("rejected", reason=e.kind)
    except BaseException:
        # Anything else (an unexpected error, a shutdown) must not strand the claim as a finished attempt.
        release(conn, job_id, key)
        raise

    _log_cost(
        conn,
        job_id,
        model=result.model,
        cost_usd=result.cost_usd,
        prompt_tokens=result.prompt_tokens,
        completion_tokens=result.completion_tokens,
        latency_ms=int((time.monotonic() - started) * 1000),
        success=True,
    )
    return _judge(conn, job_id, key, source, result)
