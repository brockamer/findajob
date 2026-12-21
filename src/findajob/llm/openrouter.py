"""Canonical OpenRouter HTTP wrapper for findajob (#470, parent epic #469).

Stdlib-only HTTP client. Promotes the pattern from
``findajob.onboarding.interview_runner`` into a general-purpose
``complete()`` function. Reads role frontmatter, takes the model from
:func:`findajob.llm.model_resolver.resolve` (the operator's override, else the
role default), supports Anthropic
``cache_control`` breakpoints, surfaces ``response.usage.cost`` directly,
and raises a typed :class:`OpenRouterError` on every non-success path.
Every result, stream finish and post-resolution error reports the model the
request was sent to (``.model``), so a cost row logs the model actually called.

Cache_control plumbing exposes two axes:

- ``cached_prefix``: stable shared content placed as a cache_control-marked
  block at the start of the user message. Cache hits when the prefix
  matches between calls (Anthropic minimum cache size: 1024 tokens).
- ``cache_system``: wrap the system message itself. Useful when the role
  file is large enough to be cacheable on its own.

Anthropic-only billing benefit: ``cache_control`` is honored only by
Anthropic providers (Claude Opus, Sonnet and Haiku models). The parameter is
correct for the OpenRouter API on any provider; non-Anthropic providers
silently ignore it.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import random
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, NoReturn, NotRequired, TypedDict

from findajob.audit import log_event
from findajob.llm.model_resolver import (
    ModelConfigError,
    ResolvedModel,
    default_config_dir,
    free_mode_enabled,
    load_free_fallbacks,
    load_reasoning_off,
    parse_model_id,
    resolve,
    role_label,
    roles_dir_for,
)
from findajob.secret_header import is_sendable_secret


# Deferred import to break the import cycle:
# spend_ceiling → cost_rollups → (no LLM dep)
# spend_ceiling → config_loader → (no LLM dep)
# spend_ceiling → openrouter (this module, for LLMSpendCeilingExceeded)
# Importing spend_ceiling at module-load time would work because
# LLMSpendCeilingExceeded is defined before the import, but a function-
# level import is cleaner and avoids any future ordering fragility.
def _check_call_gate() -> None:
    from findajob.spend_ceiling import check_call_gate  # noqa: PLC0415

    check_call_gate()


# Free mode (#1355) is imported inside functions too: ``free_mode`` imports this
# module at load time for ``FreeModelsPaused``.
def _check_free_pause_gate(role: str, api_id: str) -> None:
    """Raise ``FreeModelsPaused("daily_cap")`` before any request when a ``:free`` call meets a pause."""
    from findajob.llm.free_mode import check_call_gate  # noqa: PLC0415

    check_call_gate(role, api_id)


OPENROUTER_API_URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_TIMEOUT_S = 120
DEFAULT_MAX_TOKENS = 4096
DEFAULT_MAX_ATTEMPTS = 3
RETRY_KINDS = frozenset({"rate_limit", "upstream", "network"})
RETRY_BASE_DELAY_S = 0.5
RETRY_MAX_DELAY_S = 8.0


@dataclass(frozen=True)
class CompletionResult:
    """Return shape of :func:`complete`.

    ``cost_usd`` is from ``response.usage.cost`` — same number that hits
    ``/api/v1/credits`` (1 credit = 1 USD). ``cached_tokens`` is the
    Anthropic prompt-cache hit count; 0 means no cache (cold call,
    cache-miss, or non-Anthropic provider). ``finish_reason`` is the
    OpenAI/OpenRouter completion-reason flag — typically ``"stop"`` on a
    clean completion, ``"length"`` when ``max_tokens`` capped the output
    mid-stream (#632), or ``None`` for providers that omit it.

    ``model`` is the model the request was sent to, in the ``openrouter:<id>``
    form that ``cost_log.model`` and :func:`findajob.cost_tracking.role_model`
    use. It is what the transport sent, not a re-read of the role file, so a
    cost row that logs it names the model that was actually called (#1169).
    """

    text: str
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int
    cost_usd: float
    generation_id: str | None
    model: str
    finish_reason: str | None = None


class OpenRouterError(Exception):
    """Raised by :func:`complete` on every non-success path.

    ``kind`` classifies the failure for callers that need a UX/retry
    decision without re-parsing the message string. Values:
    ``auth | payment | rate_limit | upstream | network | malformed | config``.

    ``finish_reason`` is set when the malformed-response shape is "content
    is null because the model hit max_tokens" — i.e. ``finish_reason="length"``
    in the OpenRouter response. Callers can detect a budget-exhausted truncation
    via ``e.finish_reason == "length"`` instead of grepping ``str(e)`` for the
    same substring (which is brittle to message-format drift). #678.

    ``completion_tokens`` is parsed from ``response.usage.completion_tokens``
    before the not-isinstance-check that raises this error, so the wrapper-
    level :func:`complete` can emit a consistent ``openrouter_truncated``
    event payload regardless of which branch (partial truncation vs
    null-content + length) fires. ``None`` means usage was unavailable on
    the response (e.g. parse failed before reaching the usage extract). #737.

    ``prompt_tokens`` and ``cost_usd`` are likewise parsed from
    ``response.usage`` at the null-content raise site so the caller
    (:func:`findajob.llm.role_runner.run_role`) can write a fully
    API-authoritative ``cost_log`` row for a billed-but-failed response —
    OpenRouter charges for consumed tokens even when the content is unusable.
    ``None`` means no usage was returned (a pre-response failure that never
    billed — network, auth, malformed shape); the caller writes no cost row
    in that case so spend totals aren't inflated by free failures. #955.

    ``model`` is the ``openrouter:<id>`` the request was sent to. It is set on
    every error raised after the model is resolved, so a billed failure can
    log the model it actually called. It is ``None`` for the config errors
    raised before resolution (missing key, role without a model). #1169.

    ``model_unavailable`` is True when OpenRouter refused the call because the
    model (or any endpoint that satisfies the request's data policy) is not
    available. The transport emits ``model_unavailable`` and sends a once-a-day
    ntfy when the final attempt fails this way. ``kind`` stays ``upstream``.
    ``data_policy`` is True when that refusal is the data-policy filter (no
    provider that keeps requests private serves the model); it is read from the
    response body where the error is built, so the notifier never re-parses.

    ``rate_limit_remaining`` and ``rate_limit_reset`` are a 429's
    ``X-RateLimit-Remaining`` and ``X-RateLimit-Reset`` headers as sent (the
    reset is epoch milliseconds), or ``None``. The free-mode cap check reads
    them (#1355).

    ``request_sent`` is False only when :func:`complete` failed on every attempt
    before the request could leave this machine: the name did not resolve, the
    connection was refused, or no route led to the host. Every other error,
    including a timeout and any error built outside that path, counts as sent,
    because the provider may have received the request and billed it (#1519).
    """

    def __init__(
        self,
        message: str,
        *,
        kind: str = "unknown",
        status_code: int | None = None,
        finish_reason: str | None = None,
        completion_tokens: int | None = None,
        prompt_tokens: int | None = None,
        cost_usd: float | None = None,
        model: str | None = None,
        model_unavailable: bool = False,
        data_policy: bool = False,
        rate_limit_remaining: str | None = None,
        rate_limit_reset: str | None = None,
        request_sent: bool = True,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.status_code = status_code
        self.finish_reason = finish_reason
        self.completion_tokens = completion_tokens
        self.prompt_tokens = prompt_tokens
        self.cost_usd = cost_usd
        self.model = model
        self.model_unavailable = model_unavailable
        self.data_policy = data_policy
        self.rate_limit_remaining = rate_limit_remaining
        self.rate_limit_reset = rate_limit_reset
        self.request_sent = request_sent


class LLMSpendCeilingExceeded(Exception):
    """Raised by :func:`complete` when the monthly LLM spend ceiling is exceeded.

    Intentionally NOT a subclass of :class:`OpenRouterError` — callers that
    catch ``OpenRouterError`` and return ``""`` (e.g. ``role_runner.run_role``)
    must NOT swallow this; it signals an operator-configured hard stop.
    """

    def __init__(self, *, ceiling_usd: float, current_sum_usd: float) -> None:
        super().__init__(f"Monthly LLM spend ceiling exceeded: ${current_sum_usd:.2f} / ${ceiling_usd:.2f}")
        self.ceiling_usd = ceiling_usd
        self.current_sum_usd = current_sum_usd


class FreeModelsPaused(Exception):
    """Raised when free-mode work must stop without failing (#1355).

    NOT a subclass of :class:`OpenRouterError` (same reasoning as
    :class:`LLMSpendCeilingExceeded`): a caller that swallows normal LLM errors
    must not swallow this. ``reason`` is one of ``"daily_cap"``,
    ``"model_unavailable"``, ``"busy"`` or ``"no_credit"``. ``resume_at`` is an
    aware datetime, set for ``"daily_cap"``. The user-facing sentence for each
    reason is :func:`findajob.llm.free_mode.message_for`.
    """

    def __init__(self, *, reason: str, role: str, resume_at: datetime | None = None) -> None:
        super().__init__(f"Free models paused ({reason}) for role {role}")
        self.reason = reason
        self.role = role
        self.resume_at = resume_at


def complete(
    role: str,
    prompt: str,
    *,
    cached_prefix: str | None = None,
    cache_system: bool = False,
    pin_provider: str | None = None,
    history: list[dict] | None = None,
    roles_dir: Path | None = None,
    api_key: str | None = None,
    timeout_s: int = DEFAULT_TIMEOUT_S,
    job_id: str | None = None,
    **overrides: object,
) -> CompletionResult:
    """Submit a chat-completion request to OpenRouter and return the result.

    Args:
        role: Name of the role file in ``config/roles/<role>.md``. Frontmatter
            ``temperature:`` and ``max_tokens:`` are read from it. The model is
            :func:`findajob.llm.model_resolver.resolve`'s: the operator's
            override in ``config/model_overrides.yaml``, else the file's
            ``model:`` (required). Both are read from one config directory,
            looked up at call time.
        prompt: Role-specific user-message tail. Comes AFTER ``cached_prefix``
            in the assembled user message when caching is on.
        cached_prefix: Stable shared content placed as a cache_control-marked
            block at the start of the user message. None means "no cached
            prefix" — user message is just ``prompt`` as a plain string.
            **For cross-call cache hits on Anthropic models, also pass
            pin_provider="anthropic"** — sticky routing isn't auto-triggered
            by cache writes alone (verified empirically 2026-05-06 against
            an Anthropic model: without pinning, second call routes to a different
            edge with cold cache, hit rate falls to 0%).
        cache_system: When True, wrap the system message in a cache_control-
            marked block.
        pin_provider: When set (e.g. ``"anthropic"`` — lowercase slug) and the
            model's vendor matches, payload includes
            ``provider: {"only": [pin_provider]}``. Required companion to
            ``cached_prefix`` for Anthropic cache hits. When the vendor does
            not match (an override to another vendor's model), the pin is
            dropped and ``openrouter_pin_dropped`` is emitted. Every call,
            pinned or not, also carries ``data_collection: "deny"``, except
            an explicit ``:free`` id from an operator override or from free
            mode (see :func:`_provider_block`).
        history: Prior ``[{"role":..., "content":...}, ...]`` turns.
        roles_dir: Override for tests; production callers omit. Overrides are
            read from its parent, and only when it is named ``roles``.
        api_key: Override; default reads ``OPENROUTER_API_KEY`` env.
        timeout_s: Per-attempt HTTP timeout. Default 120s.
        job_id: Optional job-scoped context for the ``openrouter_truncated``
            event payload (#737). Job-scoped callers (prep, interview_prep,
            fit_analyst) pass the canonical job fingerprint; direct callers
            without job context (e.g. discoverer) pass ``None``.
        **overrides: ``model``, ``temperature``, ``max_tokens`` overrides
            (frontmatter values used otherwise).

    Returns:
        :class:`CompletionResult` with text, token counts, cost_usd from
        ``response.usage.cost``, the generation id, and ``model``: the
        ``openrouter:<id>`` the request was sent to. Cost rows log that value.

    Retries:
        Transient failures (``kind`` in ``{rate_limit, upstream, network}``)
        retry up to 3 attempts with exponential backoff (~0.5s → 8s cap),
        so a flapping upstream can stretch a single call to ~10–20s wall
        time before the final ``OpenRouterError`` bubbles. Other ``kind``s
        raise on the first failure with no retry. Synchronous callers
        whose UX depends on quick failure (loading spinners, chat turns)
        should account for this added perceived latency. A read timeout
        (no response within ``timeout_s``) counts as a ``network`` failure
        and so is retried; each timed-out attempt emits
        ``openrouter_read_timeout`` (#1143), because a timed-out request can
        still be billed upstream but writes no ``cost_log`` row.

    Emits ``openrouter_truncated`` (#737):
        On any ``finish_reason == "length"`` outcome — both the partial-
        truncation success path (where ``CompletionResult`` returns with
        text content) and the null-content + length failure path (where
        :class:`OpenRouterError` is raised). Event schema is consistent
        across both branches: ``role``, ``job_id``, ``completion_tokens``
        (always ``int``), ``content_chars`` (``int``; ``0`` on the null-
        content branch). Operators distinguish the two states via
        ``content_chars > 0`` (partial) vs ``content_chars == 0``
        (hard truncation). Previously this emission lived in
        ``role_runner.run_role`` and ``discoverer.runner.run``; centralizing
        it here means every direct ``complete()`` caller (current and
        future) inherits the diagnostic uniformly. #639 #666 #678 had
        identical fix shapes pre-centralization.

    Free mode (#1355):
        A ``:free`` call raises ``FreeModelsPaused("daily_cap")`` before any
        request while a daily-cap pause is on. A ``:free`` call still
        rate-limited after the retries raises ``FreeModelsPaused`` with
        ``daily_cap`` (the pause is recorded) or ``busy``
        (:func:`findajob.llm.free_mode.classify_free_429`). A 402 while free
        mode is on raises ``no_credit``. A free-mode id refused as unavailable
        (or by the data-policy filter) tries the role's one fallback id, then
        raises ``model_unavailable``. A free-mode role listed in
        ``reasoning_off`` sends ``reasoning: {enabled: false}``.

    Raises:
        OpenRouterError: every non-success path not listed under free mode.
            ``.kind`` classifies, and ``.model`` names the model the request
            was sent to (``None`` for the config errors raised before a model
            is resolved).
        FreeModelsPaused: free-mode work must stop without failing (above).
            Not an OpenRouterError, so a caller that swallows those cannot
            swallow it.
    """
    key = api_key if api_key is not None else os.environ.get("OPENROUTER_API_KEY", "")
    if not key or not key.strip():
        raise OpenRouterError(
            "OPENROUTER_API_KEY not set. Add a key in /onboarding/ Step 1 or in data/.env.",
            kind="config",
        )
    _require_sendable_key(key)

    # Raises LLMSpendCeilingExceeded if the monthly ceiling is met. No-op when
    # the ceiling is disabled (load_spend_ceiling() returns None). DB errors
    # propagate by design — the gate is a fail-closed safety mechanism, not
    # best-effort; the authoritative contract is spend_ceiling.check_call_gate.
    # The prep orchestrator catches the propagated error and recovers (resets
    # stage + notifies) rather than stranding the job. #956.
    _check_call_gate()

    front, system_prompt, resolved, source = _load_role(role, roles_dir, overrides.get("model"))
    # Free mode (#1355): a :free call stops here, before any request, while a
    # daily-cap pause is on. A paid id reads no pause file.
    _check_free_pause_gate(role, resolved.api_id)
    raw_max = overrides.get("max_tokens", front.get("max_tokens", DEFAULT_MAX_TOKENS))
    max_tokens = int(raw_max)  # type: ignore[call-overload]
    temperature = overrides.get("temperature", front.get("temperature"))

    if cache_system:
        system_message: dict = {
            "role": "system",
            "content": [
                {
                    "type": "text",
                    "text": system_prompt,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
        }
    else:
        system_message = {"role": "system", "content": system_prompt}
    messages: list[dict] = [system_message]
    if history:
        messages.extend(history)
    if cached_prefix is not None:
        messages.append(
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": cached_prefix,
                        "cache_control": {"type": "ephemeral"},
                    },
                    {"type": "text", "text": prompt},
                ],
            }
        )
    else:
        messages.append({"role": "user", "content": prompt})

    cfg = _config_dir_for(roles_dir)
    reasoning_off = _reasoning_off(role, source, cfg)

    def _request(api_id: str) -> urllib.request.Request:
        payload: dict[str, object] = {
            "model": api_id,
            "messages": messages,
            "max_tokens": max_tokens,
        }
        if temperature is not None:
            payload["temperature"] = float(temperature)  # type: ignore[arg-type]
        provider = _provider_block(role, api_id, pin_provider, deny_optional=source in ("override", "free_mode"))
        if provider is not None:
            payload["provider"] = provider
        if reasoning_off:
            payload["reasoning"] = {"enabled": False}
        return _build_request(payload, key)

    # One free->free fallback at most (#1355): only a free-mode id whose final
    # failure is "unavailable" moves on to the role's fallback id.
    current = resolved
    allow_fallback = True
    while True:
        try:
            return _complete_attempts(
                _request(current.api_id),
                role=role,
                model_log_id=current.log_id,
                job_id=job_id,
                roles_dir=roles_dir,
                timeout_s=timeout_s,
            )
        except OpenRouterError as err:
            fallback = _after_final_failure(
                err,
                role=role,
                api_id=current.api_id,
                source=source,
                api_key=key.strip(),
                cfg=cfg,
                allow_fallback=allow_fallback,
            )
            if fallback is None:
                raise
            current = ResolvedModel(role=role, api_id=fallback, source="free_mode")
            allow_fallback = False


def _require_sendable_key(key: str) -> None:
    """Refuse, before any request, a key that cannot go in the Authorization header.

    Sending it would make http.client raise with the whole header in the message.
    """
    if not is_sendable_secret(key.strip()):
        raise OpenRouterError(
            "The OpenRouter key in settings has a space, a line break or a curly quote in it. Paste it again.",
            kind="config",
        )


# Connect failures that mean the request never left this machine. A connect *timeout* is not here:
# urllib reports it the same way as a timeout while sending, so it may have gone out.
_UNSENT_ERRNOS = frozenset({errno.ECONNREFUSED, errno.EHOSTUNREACH, errno.ENETUNREACH})


def _never_sent(e: urllib.error.URLError) -> bool:
    """Whether a ``URLError`` from ``urlopen`` failed before any byte of the request went out."""
    reason = e.reason
    if isinstance(reason, (socket.gaierror, ConnectionRefusedError)):
        return True
    return isinstance(reason, OSError) and not isinstance(reason, TimeoutError) and reason.errno in _UNSENT_ERRNOS


def _transport_error(e: Exception, *, model: str | None) -> OpenRouterError:
    """An ``unknown`` error for an unexpected transport exception: its type name only, never its text.

    A ValueError or http.client.HTTPException message can hold the request's headers.
    """
    return OpenRouterError(f"Unexpected error: {type(e).__name__}.", kind="unknown", model=model)


def _build_request(payload: dict[str, object], key: str) -> urllib.request.Request:
    """The chat-completions POST for ``payload``, shared by :func:`complete` and :func:`complete_stream`."""
    return urllib.request.Request(  # noqa: S310 — fixed https URL
        OPENROUTER_API_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {key.strip()}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/brockamer/findajob",
            "X-Title": "findajob LLM wrapper",
        },
        method="POST",
    )


def _complete_attempts(
    req: urllib.request.Request,
    *,
    role: str,
    model_log_id: str,
    job_id: str | None,
    roles_dir: Path | None,
    timeout_s: int,
) -> CompletionResult:
    """Send ``req`` with :func:`complete`'s retries; return the result or raise the final OpenRouterError."""
    last_err: OpenRouterError | None = None
    sent = False  # whether any attempt may have reached the provider (#1519)
    for attempt in range(DEFAULT_MAX_ATTEMPTS):
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310
                raw = resp.read().decode("utf-8")
            result = _parse_response(raw, model=model_log_id)
            # #737: partial-truncation success path — content present but
            # finish_reason=length. Emit BEFORE returning so a downstream
            # consumer that fails on the truncated text still leaves the
            # diagnostic in pipeline.jsonl.
            if result.finish_reason == "length":
                log_event(
                    "openrouter_truncated",
                    role=role,
                    job_id=job_id,
                    completion_tokens=result.completion_tokens,
                    content_chars=len(result.text),
                )
            return result
        except urllib.error.HTTPError as e:
            try:
                _raise_for_http_error(e, model=model_log_id)
            except OpenRouterError as oe:
                last_err = oe
        except urllib.error.URLError as e:
            last_err = OpenRouterError(
                f"Could not reach OpenRouter ({e.reason}).",
                kind="network",
                model=model_log_id,
                request_sent=not _never_sent(e),
            )
        except OpenRouterError as oe:
            # _parse_response can raise OpenRouterError directly (malformed/etc).
            # #737: null-content + length failure path — content was null but
            # finish_reason=length on the response. _parse_response stashes
            # completion_tokens on the exception so the emission schema
            # matches the success path. Emit BEFORE re-raising so the
            # diagnostic survives the caller's catch.
            if oe.finish_reason == "length":
                log_event(
                    "openrouter_truncated",
                    role=role,
                    job_id=job_id,
                    completion_tokens=oe.completion_tokens or 0,
                    content_chars=0,
                )
            raise
        except TimeoutError:
            # #1143: a read timeout (server accepted the connection but sent
            # no response in time) surfaces as a bare TimeoutError, not a
            # URLError. It is a transient network failure, so retry it.
            _log_read_timeout(call="complete", role=role, job_id=job_id, attempt=attempt, timeout_s=timeout_s)
            last_err = OpenRouterError(
                f"OpenRouter did not finish responding within {timeout_s}s (read timed out).",
                kind="network",
                model=model_log_id,
            )
        except Exception as e:  # noqa: BLE001
            # from None: a chained cause would print its text in any traceback.
            raise _transport_error(e, model=model_log_id) from None

        assert last_err is not None  # set in every except branch above
        sent = sent or last_err.request_sent
        last_err.request_sent = sent
        if last_err.kind not in RETRY_KINDS:
            _note_model_unavailable(role, last_err, roles_dir=roles_dir)
            raise last_err
        if attempt < DEFAULT_MAX_ATTEMPTS - 1:
            delay = _compute_backoff_delay(attempt)
            time.sleep(delay)
    assert last_err is not None
    _note_model_unavailable(role, last_err, roles_dir=roles_dir)
    raise last_err


# ---------------------------------------------------------------------------
# Streaming chunk types for complete_stream()
# ---------------------------------------------------------------------------


class StreamCaptured(TypedDict):
    """Emitted when a <<<END FILE: name.md>>> close marker arrives."""

    type: Literal["captured"]
    name: str  # e.g. "voice_samples_a.md"
    # #1127: the assistant text from the start of the response through this
    # close marker, so the consumer can save the completed blocks before the
    # stream ends. Absent only on hand-built chunks in older tests.
    text: NotRequired[str]
    generation_id: NotRequired[str | None]


class StreamUsage(TypedDict):
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int
    cost_usd: float


class StreamFinish(TypedDict):
    """Emitted exactly once at end-of-stream."""

    type: Literal["finish"]
    text: str  # accumulated assistant text across the entire stream
    finish_reason: str | None  # "stop", "length", etc.
    usage: StreamUsage
    generation_id: str | None
    # The ``openrouter:<id>`` the request was sent to (#1169). A cost row
    # logs this, not a re-read of the role file.
    model: str


class StreamError(TypedDict):
    """Emitted on failure; always the final chunk when yielded.

    Carries no ``model``: no consumer writes a cost row for a failed stream
    (a failure before or during the stream has no billed usage to record).
    """

    type: Literal["error"]
    kind: str  # OpenRouterError.kind values
    message: str


StreamChunk = StreamCaptured | StreamFinish | StreamError

# Regex for FILE block close markers in accumulated text.
_END_FILE_RE = re.compile(r"<<<END FILE:\s*([^>\s]+)\s*>>>")


def complete_stream(
    *,
    role: str,
    prompt: str,
    history: list[dict] | None = None,
    cache_system: bool = False,
    cached_prefix: str | None = None,
    pin_provider: str | None = None,
    api_key: str | None = None,
    max_tokens: int | None = None,
    timeout_s: int = DEFAULT_TIMEOUT_S,
    roles_dir: Path | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> Iterator[StreamChunk]:
    """Streaming variant of :func:`complete`.

    Yields :data:`StreamChunk` typed dicts progressively as OpenRouter emits
    SSE events. Use this for long-running onboarding turns where the user
    needs intermediate progress (file-capture badges) before the full response
    arrives.

    Chunk sequence:

    - Zero or more :class:`StreamCaptured` chunks — one per
      ``<<<END FILE: name.md>>>`` close marker seen in the accumulated buffer.
    - Exactly one :class:`StreamFinish` chunk at end-of-stream (on success).
    - OR exactly one :class:`StreamError` chunk (on failure). If the error
      occurs before the first yield, it is the only chunk. If it occurs after
      a ``captured`` event, it is the final chunk; the generator then closes.

    Spend ceiling:
        :func:`_check_call_gate` runs before any HTTP work. If
        :class:`LLMSpendCeilingExceeded` is raised it propagates immediately
        (not yielded as an error chunk). The route layer returns 402 before
        opening the SSE response — same contract as :func:`complete`.
        :class:`FreeModelsPaused` is raised the same way, never yielded:
        before any request while a pause is on, and after the
        pre-first-yield retries for every free-mode case :func:`complete`
        raises it for (the fallback included).

    Retry boundary:
        Before the first yield: up to ``DEFAULT_MAX_ATTEMPTS`` retries on
        transient failures (rate_limit, upstream, network) with exponential
        backoff — same as :func:`complete`. A read timeout while opening the
        connection (before the response headers arrive) is a ``network``
        failure, retried, and emits ``openrouter_read_timeout`` per attempt
        (#1143). A timeout while reading the body is not retried, even before
        the first yield: it takes the streaming-read path below. After the first yield:
        no retries; any failure yields an :class:`StreamError` and closes.

    Cleanup:
        The underlying HTTP response is closed in a ``try/finally`` block.
        ``GeneratorExit`` (e.g. client disconnect) triggers the ``finally``
        without needing an explicit close call on the caller's side.

    Emits ``openrouter_truncated`` (#798):
        When the terminal chunk carries ``finish_reason='length'``, emits a
        ``openrouter_truncated`` event to pipeline.jsonl BEFORE yielding the
        terminal ``StreamFinish``. Mirrors the wrapper-level emission for
        :func:`complete` (#737) so a single ``grep openrouter_truncated``
        surfaces length-finishes from both paths. ``job_id`` is always
        ``None`` today — no streaming consumer has job context.

    TODO(#740 route): SSE route handler POST /onboarding/interview/turn-stream
    TODO(#740 frontend): vanilla JS EventSource consumer
    """
    key = api_key if api_key is not None else os.environ.get("OPENROUTER_API_KEY", "")
    if not key or not key.strip():
        raise OpenRouterError(
            "OPENROUTER_API_KEY not set. Add a key in /onboarding/ Step 1 or in data/.env.",
            kind="config",
        )
    _require_sendable_key(key)

    # Raises LLMSpendCeilingExceeded if monthly ceiling is met — caller catches
    # this BEFORE opening the SSE response (route returns 402).
    _check_call_gate()

    front, system_prompt, resolved, source = _load_role(role, roles_dir, None)
    # Free mode (#1355): a :free call stops before any request while a pause is
    # on. Raised, not yielded, like LLMSpendCeilingExceeded.
    _check_free_pause_gate(role, resolved.api_id)
    raw_max = max_tokens if max_tokens is not None else front.get("max_tokens", DEFAULT_MAX_TOKENS)
    effective_max_tokens = int(raw_max)
    temperature = front.get("temperature")

    if cache_system:
        system_message: dict = {
            "role": "system",
            "content": [
                {
                    "type": "text",
                    "text": system_prompt,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
        }
    else:
        system_message = {"role": "system", "content": system_prompt}
    messages: list[dict] = [system_message]
    if history:
        messages.extend(history)
    if cached_prefix is not None:
        messages.append(
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": cached_prefix,
                        "cache_control": {"type": "ephemeral"},
                    },
                    {"type": "text", "text": prompt},
                ],
            }
        )
    else:
        messages.append({"role": "user", "content": prompt})

    cfg = _config_dir_for(roles_dir)
    reasoning_off = _reasoning_off(role, source, cfg)

    def _request(api_id: str) -> urllib.request.Request:
        payload: dict[str, object] = {
            "model": api_id,
            "messages": messages,
            "max_tokens": effective_max_tokens,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if temperature is not None:
            payload["temperature"] = float(temperature)
        provider = _provider_block(role, api_id, pin_provider, deny_optional=source in ("override", "free_mode"))
        if provider is not None:
            payload["provider"] = provider
        if reasoning_off:
            payload["reasoning"] = {"enabled": False}
        return _build_request(payload, key)

    # Open the connection with complete()'s retries. A free-mode pause is
    # raised from the generator (never yielded as a StreamError), and a
    # free-mode id that is unavailable gets one fallback, as in complete().
    current = resolved
    allow_fallback = True
    while True:
        resp, open_err = _open_stream_attempts(
            _request(current.api_id),
            role=role,
            model_log_id=current.log_id,
            roles_dir=roles_dir,
            timeout_s=timeout_s,
        )
        if open_err is None:
            break
        fallback = _after_final_failure(
            open_err,
            role=role,
            api_id=current.api_id,
            source=source,
            api_key=key.strip(),
            cfg=cfg,
            allow_fallback=allow_fallback,
        )
        if fallback is None:
            yield StreamError(type="error", kind=open_err.kind, message=str(open_err))
            return
        current = ResolvedModel(role=role, api_id=fallback, source="free_mode")
        allow_fallback = False
    model_log_id = current.log_id

    if resp is None:
        # Defensive: not reachable, _open_stream_attempts returns a response or an error.
        yield StreamError(type="error", kind="unknown", message="Failed to open connection.")
        return

    # --- Streaming read — no retries after this point ---
    accumulated: list[str] = []
    last_capture_pos = 0
    last_finish_reason: str | None = None
    last_usage: StreamUsage = StreamUsage(prompt_tokens=0, completion_tokens=0, cached_tokens=0, cost_usd=0.0)
    generation_id: str | None = None

    try:
        for raw_line_bytes in resp:
            # #743: cooperative cancellation. The callback typically reads the
            # client-disconnect flag set by DisconnectStateMiddleware. On True,
            # close the upstream socket and return WITHOUT yielding StreamFinish.
            # The route has already saved each completed FILE block as its
            # captured chunk arrived (#1127); nothing else is saved.
            #
            # Polling cadence is gated by OpenRouter chunk arrival — if the
            # upstream goes quiet, the flag may be set but unpolled until the
            # next chunk. Acceptable: that's still ≪ the 50-90s the bug costs
            # today (whole-response runtime).
            if is_cancelled is not None and is_cancelled():
                try:
                    resp.close()
                except Exception:  # noqa: BLE001
                    pass
                return

            raw_line = raw_line_bytes.decode("utf-8", errors="replace").rstrip("\r\n")

            # SSE comment lines (e.g. ": OPENROUTER PROCESSING") — skip.
            if raw_line.startswith(":"):
                continue
            # Blank line = event boundary in SSE; nothing to parse.
            if not raw_line:
                continue
            # Only parse data: lines.
            if not raw_line.startswith("data: "):
                continue

            payload_str = raw_line[len("data: ") :]

            # Terminal sentinel — stop reading.
            if payload_str.strip() == "[DONE]":
                break

            try:
                chunk = json.loads(payload_str)
            except json.JSONDecodeError:
                continue

            # Extract generation id from any data chunk.
            if generation_id is None:
                generation_id = chunk.get("id")

            # Extract delta content.
            try:
                delta_content = chunk["choices"][0]["delta"].get("content") or ""
            except (KeyError, IndexError, TypeError):
                delta_content = ""

            if delta_content:
                accumulated.append(delta_content)

            # Extract finish_reason (accumulate — terminal chunk has it).
            try:
                fr = chunk["choices"][0].get("finish_reason")
                if fr is not None:
                    last_finish_reason = fr
            except (KeyError, IndexError, TypeError):
                pass

            # Extract usage (accumulate — terminal chunk has it).
            usage_raw = chunk.get("usage")
            if usage_raw:
                ptd = usage_raw.get("prompt_tokens_details") or {}
                last_usage = StreamUsage(
                    prompt_tokens=int(usage_raw.get("prompt_tokens", 0)),
                    completion_tokens=int(usage_raw.get("completion_tokens", 0)),
                    cached_tokens=int(ptd.get("cached_tokens", 0)),
                    cost_usd=float(usage_raw.get("cost", 0.0)),
                )

            # Scan accumulated text for new END FILE markers.
            if delta_content:
                full_so_far = "".join(accumulated)
                for m in _END_FILE_RE.finditer(full_so_far, last_capture_pos):
                    last_capture_pos = m.end()
                    yield StreamCaptured(
                        type="captured",
                        name=m.group(1),
                        text=full_so_far[: m.end()],
                        generation_id=generation_id,
                    )

    except Exception as e:  # noqa: BLE001
        # Mid-stream failure — no retries.
        if isinstance(e, (ConnectionResetError, OSError)):
            err_kind = "network"
        elif isinstance(e, urllib.error.URLError):
            err_kind = "network"
        elif isinstance(e, urllib.error.HTTPError):
            err_kind = "upstream"
        else:
            err_kind = "unknown"
        try:
            resp.close()
        except Exception:  # noqa: BLE001
            pass
        yield StreamError(type="error", kind=err_kind, message=f"{type(e).__name__}.")
        return
    finally:
        try:
            resp.close()
        except Exception:  # noqa: BLE001
            pass

    # #798: partial-truncation observability — mirrors complete()'s wrapper-level
    # emission (#737) so a single `pipeline.jsonl | grep openrouter_truncated`
    # surfaces length-finishes from both the direct and streaming paths.
    # job_id=None: complete_stream() has no job-scoped consumer today
    # (onboarding turns aren't job-scoped); a future streaming consumer with
    # job context can add a kwarg without changing the event shape.
    if last_finish_reason == "length":
        log_event(
            "openrouter_truncated",
            role=role,
            job_id=None,
            completion_tokens=last_usage["completion_tokens"],
            content_chars=len("".join(accumulated)),
        )

    # Emit the finish event.
    yield StreamFinish(
        type="finish",
        text="".join(accumulated),
        finish_reason=last_finish_reason,
        usage=last_usage,
        generation_id=generation_id,
        model=model_log_id,
    )


def _open_stream_attempts(
    req: urllib.request.Request,
    *,
    role: str,
    model_log_id: str,
    roles_dir: Path | None,
    timeout_s: int,
) -> tuple[Any, OpenRouterError | None]:
    """Open :func:`complete_stream`'s connection with the pre-first-yield retries.

    Returns ``(response, None)``, or ``(None, final error)`` after
    ``_note_model_unavailable`` has run for it.
    """
    last_err: OpenRouterError | None = None
    resp = None
    for attempt in range(DEFAULT_MAX_ATTEMPTS):
        last_err = None
        try:
            resp = urllib.request.urlopen(req, timeout=timeout_s)  # noqa: S310
            return resp, None  # success: the caller proceeds to the streaming read
        except urllib.error.HTTPError as e:
            try:
                _raise_for_http_error(e, model=model_log_id)
            except OpenRouterError as oe:
                last_err = oe
        except urllib.error.URLError as e:
            last_err = OpenRouterError(
                f"Could not reach OpenRouter ({e.reason}).",
                kind="network",
                model=model_log_id,
            )
        except TimeoutError:
            # #1143: same read-timeout gap as complete(); covers urlopen() only
            # (until the headers arrive). A body stall takes the streaming-read path.
            _log_read_timeout(call="complete_stream", role=role, job_id=None, attempt=attempt, timeout_s=timeout_s)
            last_err = OpenRouterError(
                f"OpenRouter did not finish responding within {timeout_s}s (read timed out).",
                kind="network",
                model=model_log_id,
            )
        except Exception as e:  # noqa: BLE001
            last_err = _transport_error(e, model=model_log_id)

        assert last_err is not None
        if last_err.kind not in RETRY_KINDS:
            _note_model_unavailable(role, last_err, roles_dir=roles_dir)
            return None, last_err
        if attempt < DEFAULT_MAX_ATTEMPTS - 1:
            import logging  # noqa: PLC0415

            logging.getLogger(__name__).warning(
                "complete_stream: transient error (attempt %d/%d): %s",
                attempt + 1,
                DEFAULT_MAX_ATTEMPTS,
                last_err,
            )
            time.sleep(_compute_backoff_delay(attempt))
        else:
            # Final attempt failed
            assert last_err is not None
            _note_model_unavailable(role, last_err, roles_dir=roles_dir)
            return None, last_err

    # Defensive: not reachable, the loop above returns on every path.
    return None, OpenRouterError("Failed to open connection.", kind="unknown", model=model_log_id)


def _compute_backoff_delay(attempt: int) -> float:
    """Exponential backoff delay for retry attempt (0-indexed).

    Returns a value in ``[RETRY_BASE_DELAY_S, RETRY_MAX_DELAY_S]`` with
    ±0.5s jitter. Shared by :func:`complete` and :func:`complete_stream`.
    """
    return min(
        RETRY_MAX_DELAY_S,
        RETRY_BASE_DELAY_S * (2**attempt) + random.random() * 0.5,
    )


def _log_read_timeout(*, call: str, role: str, job_id: str | None, attempt: int, timeout_s: int) -> None:
    """Emit ``openrouter_read_timeout`` for one timed-out attempt (#1143).

    A read-timed-out request can still be billed upstream while writing no
    ``cost_log`` row (no response, no usage), so each timeout leaves a trace
    in ``pipeline.jsonl``. ``attempt`` is the 0-indexed loop variable; the
    event's ``attempt`` is 1-indexed. A log-write failure is swallowed so it
    can never turn a retryable timeout into a crash.
    """
    try:
        log_event(
            "openrouter_read_timeout",
            call=call,
            role=role,
            job_id=job_id,
            attempt=attempt + 1,
            max_attempts=DEFAULT_MAX_ATTEMPTS,
            timeout_s=timeout_s,
            will_retry=attempt < DEFAULT_MAX_ATTEMPTS - 1,
        )
    except Exception:  # noqa: BLE001
        pass


ModelSource = Literal["free_mode", "override", "default", "keyword"]


def _load_role(role: str, roles_dir: Path | None, model_kwarg: object) -> tuple[dict, str, ResolvedModel, ModelSource]:
    """Read the role file and decide the model, both from one call-time config dir.

    ``roles_dir`` (tests) names the roles directory. Without it the directory is
    ``$BASE/config/roles``, looked up now, and the override file beside it is
    read from the same ``config/``. An explicit ``model=`` keyword wins over both.

    The last item says where the model came from: the resolver's
    ``free_mode``, ``override`` or ``default``, or ``keyword`` for a ``model=``
    keyword. A ``model=`` keyword is neither an override nor free mode, so a
    ``:free`` id there keeps the deny and gets no free-mode handling.
    """
    front, system_prompt = _read_role_file(roles_dir_for(roles_dir=roles_dir) / f"{role}.md")
    if model_kwarg is not None:
        api_id = str(model_kwarg)
        if api_id.startswith("openrouter:"):
            api_id = api_id[len("openrouter:") :]
        if api_id:
            return front, system_prompt, ResolvedModel(role=role, api_id=api_id, source="override"), "keyword"
    try:
        resolved = resolve(role, roles_dir=roles_dir)
        return front, system_prompt, resolved, resolved.source
    except ModelConfigError as exc:
        raise OpenRouterError(str(exc), kind="config") from exc


def _provider_block(
    role: str, api_id: str, pin_provider: str | None, *, deny_optional: bool = False
) -> dict[str, object] | None:
    """The request's ``provider`` block: a role's vendor pin, and the data-collection deny.

    Deny (``data_collection: deny``) goes on every call, so a role carrying a
    resume or job text cannot route to a provider that trains on inputs. The
    exceptions are an explicit ``vendor/model:free`` id that the operator chose:
    an override, or a vetted id while free mode is on (``deny_optional`` True
    for both). Those hosts may log inputs by design, and the Models page and the
    free-mode label tell the operator so. A ``model=`` keyword is neither
    (``deny_optional`` False), so a ``:free`` id there still sends the deny.
    Every shipped default was checked to route under the deny on 2026-11-29 (#1354).

    The pin: when the model's vendor matches, ``only`` that vendor plus the
    deny. When it does not (the model came from another vendor), ``only`` is
    dropped and ``openrouter_pin_dropped`` is emitted. If no deny-compatible
    provider serves the model, the call fails (``model_unavailable``).
    """
    parsed = parse_model_id(api_id)
    free_chosen = deny_optional and parsed is not None and parsed.free
    deny_wanted = not free_chosen
    if pin_provider:
        if parsed is not None and parsed.vendor == pin_provider.lower():
            block: dict[str, object] = {"only": [pin_provider]}
            if deny_wanted:
                block["data_collection"] = "deny"
            return block
        log_event("openrouter_pin_dropped", role=role, model=api_id, pin=pin_provider)
        return None if free_chosen else {"data_collection": "deny"}
    return {"data_collection": "deny"} if deny_wanted else None


def _config_dir_for(roles_dir: Path | None) -> Path | None:
    """The config dir the resolver reads free mode from, or None when it reads none (see ``resolve``)."""
    if roles_dir is None:
        return default_config_dir()
    return roles_dir.parent if roles_dir.name == "roles" else None


def _reasoning_off(role: str, source: ModelSource, cfg: Path | None) -> bool:
    """True when a free-mode call for ``role`` must send ``reasoning: {enabled: false}``.

    The free list is read only for a free-mode id.
    """
    return source == "free_mode" and cfg is not None and role in load_reasoning_off(config_dir=cfg)


def _raise_paused(exc: FreeModelsPaused) -> NoReturn:
    """Log ``free_mode_busy`` or ``free_mode_paused``, then raise ``exc``. A log failure never masks it."""
    try:
        if exc.reason == "busy":
            log_event("free_mode_busy", role=exc.role)
        else:
            log_event(
                "free_mode_paused",
                reason=exc.reason,
                role=exc.role,
                resume_at=exc.resume_at.isoformat() if exc.resume_at is not None else None,
            )
    except Exception:  # noqa: BLE001
        pass
    raise exc


def _after_final_failure(
    err: OpenRouterError,
    *,
    role: str,
    api_id: str,
    source: ModelSource,
    api_key: str,
    cfg: Path | None,
    allow_fallback: bool,
) -> str | None:
    """Free-mode handling of a call's final error (#1355): raise a pause, name a fallback, or return None.

    None means "raise ``err`` as today". In order:

    - a 402 while free mode is on: ``FreeModelsPaused("no_credit")`` (R1), for any id;
    - a 429 on any ``:free`` id: the daily cap (pause recorded) or busy, by
      :func:`findajob.llm.free_mode.classify_free_429`;
    - a refusal of a free-mode id as unavailable, or by the data-policy filter
      (D7): the role's fallback id when ``allow_fallback`` and it has one, else
      ``FreeModelsPaused("model_unavailable")``. ``_note_model_unavailable`` has
      already run for this id.

    A paid call reads no free-mode file here unless it got a 402.
    """
    if err.status_code == 402 and cfg is not None and free_mode_enabled(cfg):
        _raise_paused(FreeModelsPaused(reason="no_credit", role=role))
    parsed = parse_model_id(api_id)
    if parsed is None or not parsed.free:
        return None
    if err.kind == "rate_limit":
        from findajob.llm.free_mode import classify_free_429  # noqa: PLC0415

        _raise_paused(classify_free_429(err, api_key, role))
    if source == "free_mode" and (err.model_unavailable or err.data_policy):
        if allow_fallback and cfg is not None:
            fallback = load_free_fallbacks(config_dir=cfg).get(role)
            if fallback is not None and fallback != api_id:
                return fallback
        _raise_paused(FreeModelsPaused(reason="model_unavailable", role=role))
    return None


_ACCOUNT_PAIR_RE = re.compile(
    r"""["']?(?<![A-Za-z0-9_-])(?:[A-Za-z0-9]+[_-])*(?:user|account|org|organization)[_-]?id["']?"""
    r"""\s*[:=]\s*(?:"[^"]*"|'[^']*'|[^\s,;}\]]+)""",
    re.IGNORECASE,
)
_ACCOUNT_TOKEN_RES = (
    re.compile(r"sk-or-[A-Za-z0-9_\-]+"),  # an OpenRouter key
    re.compile(r"\buser_[A-Za-z0-9]{6,}"),  # an account id as OpenRouter writes them
)
_EXCERPT_LIMIT = 200
_NO_ERROR_MESSAGE = "the response had no error message"


def _redact_account_data(text: str) -> str:
    text = _ACCOUNT_PAIR_RE.sub("[redacted]", text)
    for rx in _ACCOUNT_TOKEN_RES:
        text = rx.sub("[redacted]", text)
    return text


def error_excerpt(body: str, limit: int = _EXCERPT_LIMIT) -> str:
    """A short, account-free excerpt of an OpenRouter response body for an error message.

    A JSON error body gives ``error.message`` (plus ``error.code``): the top-level
    fields beside ``error`` carry the account's ``user_id``. A JSON body with no
    error message gives a fixed phrase, never its own text, since its other fields
    may hold account data under any key. A non-JSON body is used as text. Either way
    account-shaped pairs (including prefixed keys such as ``end_user_id``) and
    key-shaped tokens are redacted BEFORE the cut to ``limit``, so a cut can never
    leave half of one behind.
    """
    try:
        data = json.loads(body)
    except ValueError:
        return _redact_account_data(body)[:limit]
    text = _NO_ERROR_MESSAGE
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict) and isinstance(err.get("message"), str):
            text = err["message"]
            if isinstance(err.get("code"), int):
                text += f" (code {err['code']})"
        elif isinstance(err, str):
            text = err
    return _redact_account_data(text)[:limit]


_UNAVAILABLE_PHRASES = (
    "no endpoints found",
    "no allowed providers",
    "not a valid model",
    "model not found",
    "no such model",
)


def _body_says_model_unavailable(body: str) -> bool:
    low = body.lower()
    return any(p in low for p in _UNAVAILABLE_PHRASES)


def _body_says_data_policy(body: str) -> bool:
    """The refusal is OpenRouter's data-policy filter: its routing step, else the message phrase."""
    try:
        data = json.loads(body)
    except ValueError:
        data = None
    if isinstance(data, dict) and isinstance(data.get("error"), dict):
        meta = data["error"].get("metadata")
        if isinstance(meta, dict) and meta.get("failed_routing_step") == "Filter by Data Policy":
            return True
    return "matching your data policy" in body.lower()


# Roles already notified today in this process, keyed "<role>:<UTC date>". The
# notifications table is the cross-process memory (the same two-layer dedup as
# spend_ceiling._maybe_fire_threshold_alerts).
_unavailable_notified: set[str] = set()
_unavailable_lock = threading.Lock()


def _reset_unavailable_memory() -> None:
    """For tests: forget which roles this process has notified about."""
    with _unavailable_lock:
        _unavailable_notified.clear()


def _note_model_unavailable(role: str, err: OpenRouterError, *, roles_dir: Path | None = None) -> None:
    """After a call's final failure: when the model was unavailable, say so once.

    Emits ``model_unavailable`` (role, model) and sends at most one ntfy per
    role per UTC day. The notice names the role as the Models page does and
    never the model id (the event keeps it). Dedupe is by title, which is the
    role's label: stable per role, so one notice per role per day holds.
    Observability, never safety: a failure here is logged and swallowed so it
    cannot mask the API error the caller is about to see.
    """
    if not err.model_unavailable:
        return
    model = err.model or "unknown"
    log_event("model_unavailable", role=role, model=model)
    try:
        today = datetime.now(UTC).strftime("%Y-%m-%d")
        key = f"{role}:{today}"
        with _unavailable_lock:
            if key in _unavailable_notified:
                return
        from findajob.notifications.ntfy import db_connect, send  # noqa: PLC0415

        words = role_label(role, roles_dir=roles_dir)
        title = f"Model unavailable: {words}"
        conn = db_connect()
        try:
            already = conn.execute(
                "SELECT 1 FROM notifications WHERE kind = 'model_unavailable' AND title = ? AND sent_at >= ? LIMIT 1",
                (title, f"{today} 00:00:00"),
            ).fetchone()
        finally:
            conn.close()
        if already is not None:
            with _unavailable_lock:
                _unavailable_notified.add(key)
            return
        send(
            title=title,
            body=(
                f"findajob can't use the model for {words} right now: "
                "none of its providers keeps what you send private. "
                if err.data_policy
                else f"The model chosen for {words} can't be used right now. "
            )
            + "Pick another in Settings › Models.",
            priority="high",
            tags="warning",
            kind="model_unavailable",
            cta_url=None,
        )
        # Only after the send: a failed first attempt must not mute the rest of the day.
        with _unavailable_lock:
            _unavailable_notified.add(key)
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("model_unavailable notification failed (non-fatal)")


def _read_role_file(path: Path) -> tuple[dict, str]:
    """Return ``(frontmatter_dict, system_prompt_body)``.

    Tiny ``key: value`` parser — no full YAML; matches the role-file
    frontmatter shape used across ``config/roles/``. Returns empty dict +
    empty body if the file is missing. Limitation: only flat ``key: value``
    lines; nested mappings or lists aren't parsed (no role file currently
    uses them).
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):  # an unreadable role file reads like a missing one
        return {}, ""

    front: dict[str, str] = {}
    body_lines: list[str] = []
    in_front = False
    front_done = False
    for line in text.splitlines():
        if line.strip() == "---":
            if not in_front and not front_done:
                in_front = True
                continue
            if in_front:
                in_front = False
                front_done = True
                continue
        if in_front:
            if ":" in line:
                k, v = line.split(":", 1)
                front[k.strip()] = v.strip()
        elif front_done:
            body_lines.append(line)
        else:
            body_lines.append(line)
    return front, "\n".join(body_lines).lstrip("\n")


def _header(e: urllib.error.HTTPError, name: str) -> str | None:
    """One response header as text, or None. A hand-built HTTPError may carry no headers at all."""
    try:
        headers = e.headers
        value = headers.get(name) if headers is not None else None
    except Exception:  # noqa: BLE001 - a header read must never mask the HTTP error
        return None
    return str(value) if value is not None else None


def _raise_for_http_error(e: urllib.error.HTTPError, *, model: str | None = None) -> None:
    """Map HTTPError to typed OpenRouterError.kind; ``model`` is the id the request was sent to."""
    try:
        body = e.read().decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        body = ""
    if e.code == 401:
        raise OpenRouterError(
            "OpenRouter rejected the API key (401).",
            kind="auth",
            status_code=401,
            model=model,
        ) from e
    if e.code == 402:
        raise OpenRouterError(
            "OpenRouter account out of credit (402). Add credit at https://openrouter.ai/credits.",
            kind="payment",
            status_code=402,
            model=model,
        ) from e
    if e.code == 429:
        raise OpenRouterError(
            "OpenRouter rate-limited (429).",
            kind="rate_limit",
            status_code=429,
            model=model,
            rate_limit_remaining=_header(e, "X-RateLimit-Remaining"),
            rate_limit_reset=_header(e, "X-RateLimit-Reset"),
        ) from e
    if 500 <= e.code < 600:
        raise OpenRouterError(
            f"OpenRouter/upstream server error ({e.code}).",
            kind="upstream",
            status_code=e.code,
            model=model,
        ) from e
    unavailable = e.code in (400, 404) and _body_says_model_unavailable(body)
    raise OpenRouterError(
        f"OpenRouter returned HTTP {e.code}: {error_excerpt(body)}",
        kind="upstream",
        status_code=e.code,
        model=model,
        model_unavailable=unavailable,
        data_policy=unavailable and _body_says_data_policy(body),
    ) from e


def _parse_response(raw: str, *, model: str) -> CompletionResult:
    """Parse a successful chat-completions response into CompletionResult.

    ``model`` is the ``openrouter:<id>`` the request was sent to; it lands on the
    result and on every :class:`OpenRouterError` raised here.
    """
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise OpenRouterError(
            f"Non-JSON response: {error_excerpt(raw)}",
            kind="malformed",
            model=model,
        ) from e
    if not isinstance(data, dict) or not data.get("choices"):
        raise OpenRouterError(
            f"Unexpected shape: {error_excerpt(raw)}",
            kind="malformed",
            model=model,
        )
    try:
        text = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as e:
        raise OpenRouterError(
            f"Could not parse content: {error_excerpt(raw)}",
            kind="malformed",
            model=model,
        ) from e
    # #737: extract usage BEFORE the not-isinstance check so the null-content
    # branch can pass completion_tokens through to the OpenRouterError. The
    # wrapper-level openrouter_truncated emitter reads it back off the
    # exception to keep the event schema consistent across paths.
    usage = data.get("usage") or {}
    # OpenRouter nests cached_tokens under usage.prompt_tokens_details.cached_tokens
    # (matches Anthropic's native shape). A top-level usage.cached_tokens does not
    # exist in real responses — only the nested form returns from production.
    ptd = usage.get("prompt_tokens_details") or {}
    completion_tokens = int(usage.get("completion_tokens", 0))
    if not isinstance(text, str):
        # Surface finish_reason in the error so pipeline.jsonl shows what
        # actually went wrong. "Content not a string: NoneType;
        # finish_reason=length" tells the operator immediately that
        # max_tokens was exhausted (reasoning model ate the budget) —
        # the fix is raising max_tokens, not retrying with the same cap.
        # Also exposed as a structured attribute (#678) so callers can
        # branch on it without grepping the message.
        try:
            finish_reason_for_err = data["choices"][0].get("finish_reason")
        except (KeyError, IndexError, TypeError):
            finish_reason_for_err = None
        raise OpenRouterError(
            f"Content not a string: {type(text).__name__}; finish_reason={finish_reason_for_err}",
            kind="malformed",
            finish_reason=finish_reason_for_err,
            completion_tokens=completion_tokens,
            # #955: usage was parsed above — carry the billed cost + prompt
            # tokens so run_role can write an API-authoritative cost_log row
            # for this billed-but-unusable response.
            prompt_tokens=int(usage.get("prompt_tokens", 0)),
            cost_usd=float(usage.get("cost", 0.0)),
            model=model,
        )
    # #632: finish_reason lives at choices[0].finish_reason in the OpenAI/
    # OpenRouter shape. ``"length"`` signals the response was capped by
    # max_tokens — the caller decides how to handle (interview_runner
    # surfaces it as a typed error so the user can trim and retry).
    finish_reason = data["choices"][0].get("finish_reason") if data.get("choices") else None
    return CompletionResult(
        text=text,
        prompt_tokens=int(usage.get("prompt_tokens", 0)),
        completion_tokens=completion_tokens,
        cached_tokens=int(ptd.get("cached_tokens", 0)),
        cost_usd=float(usage.get("cost", 0.0)),
        generation_id=data.get("id"),
        model=model,
        finish_reason=finish_reason,
    )
