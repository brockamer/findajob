"""Live OpenRouter credit-remaining lookup for the nav chip (#665).

Fetches ``GET /api/v1/auth/key`` and surfaces ``limit_remaining`` (USD) so
the nav bar can answer "when will I run out of credit?". Cached in-process
with a short TTL to avoid hammering OpenRouter on every page render.

Lives outside ``findajob.cost_rollups`` because that module's docstring
constrains it to "pure functions over a sqlite3.Connection, no HTTP, no
env reads, no side effects beyond SELECTs". This module does HTTP + env.

**Failure-open contract.** Any of the following return ``None``; callers
(specifically the nav template) hide the chip silently — never raise,
never 500:

- ``OPENROUTER_API_KEY`` env var missing or blank.
- HTTP 4xx / 5xx / timeout / DNS failure / TLS error.
- Non-JSON response body.
- ``data.limit_remaining`` null or missing (free-tier or no-limit keys).
- Any unexpected schema shape.

**Telling "no limit" from a failure (#1405).** :func:`credit_lookup` returns the
same answer with a status: ``ok`` (a figure), ``no_limit`` (a valid body whose
``data.limit_remaining`` is null: the key works and has no cap) and ``unknown``
(everything else). :func:`credit_remaining` wraps it and keeps its ``None``
contract for both of the last two. One cache serves both.

**Use the dedicated ``limit_remaining`` field, not ``limit - usage``.**
The issue body's formula assumed a single lifetime cap, but OpenRouter
supports periodic resets (weekly/monthly): in that case ``usage`` is
lifetime cumulative while ``limit`` is per-period, so subtracting them
gives a meaningless negative number. ``limit_remaining`` is what the API
itself computes per-period — exactly what the operator wants to see.

**Key-info client (#1355).** The sign-in flow checks a freshly issued key
without spending a paid completion:

- ``GET /api/v1/key`` (:func:`check_key`) answers "does OpenRouter accept
  this key, is it a free-tier key, how many free-model requests are left
  today". A 401 means the key is rejected; anything else that goes wrong
  is "unknown".
- ``GET /api/v1/credits`` (:func:`fetch_credit_balance`) returns the
  account balance (``total_credits - total_usage``). OpenRouter answers it
  **only for management keys**; an ordinary inference key gets a 403, which
  counts as "no answer", never as "no credit".
- :func:`has_no_credit` combines the two into True / False / None.

Same fail-open contract: none of these functions raises. Failures are
logged as ``openrouter_key_*`` events carrying an HTTP status or a reason
word, never the key.
"""

from __future__ import annotations

import http.client
import json
import math
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Literal, NamedTuple

from findajob.audit import log_event
from findajob.secret_header import is_sendable_secret

_OPENROUTER_AUTH_KEY_URL = "https://openrouter.ai/api/v1/auth/key"
_CACHE_TTL_S = 300  # 5 minutes — within the 5–10 min AC band
_HTTP_TIMEOUT_S = 5.0

KEY_URL = "https://openrouter.ai/api/v1/key"
CREDITS_URL = "https://openrouter.ai/api/v1/credits"
# Field names in the two responses, one constant each so a live shape
# change is a one-line fix.
_FREE_TIER_FIELD = "is_free_tier"
_LIMIT_REMAINING_FIELD = "limit_remaining"
_FREE_DAILY_FIELD = "free_model_daily_requests"
_FREE_DAILY_REMAINING_FIELD = "remaining"
_FREE_DAILY_LIMIT_FIELD = "limit"
_TOTAL_CREDITS_FIELD = "total_credits"
_TOTAL_USAGE_FIELD = "total_usage"

CreditState = Literal["normal", "amber", "red"]


@dataclass(frozen=True)
class CreditInfo:
    remaining_usd: float
    state: CreditState


class CreditLookup(NamedTuple):
    """Result of :func:`credit_lookup`.

    ``ok`` — ``info`` is the figure and its state.
    ``no_limit`` — OpenRouter answered, and the key has no limit (``info`` is None).
    ``unknown`` — no key, or no usable answer (network, HTTP error, bad body); ``info`` is None.
    """

    status: Literal["ok", "no_limit", "unknown"]
    info: CreditInfo | None


_UNKNOWN = CreditLookup(status="unknown", info=None)

# Single-process in-memory cache: (expires_at_monotonic, value).
# Restart resets. findajob runs single-worker uvicorn so per-worker cache
# is the whole cache; multi-worker would mean each worker fetches once
# per TTL — still acceptable load on OpenRouter.
_cache: tuple[float, CreditLookup] | None = None


def _threshold(env_var: str, default: float) -> float:
    raw = os.environ.get(env_var, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _classify(remaining: float) -> CreditState:
    red = _threshold("OPENROUTER_CREDIT_RED_USD", 1.0)
    amber = _threshold("OPENROUTER_CREDIT_AMBER_USD", 5.0)
    if remaining < red:
        return "red"
    if remaining < amber:
        return "amber"
    return "normal"


def _fetch() -> CreditLookup:
    """One live call to OpenRouter. Never raises or logs the key: ``unknown`` on every failure path.

    A key that cannot be sent (see :func:`_is_sendable_key`) makes no call at all.
    """
    api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        return _UNKNOWN
    if not _is_sendable_key(api_key):
        # Refuse, never send: a newline or smart quote in the key makes
        # http.client raise with the whole key in the message.
        return _UNKNOWN
    req = urllib.request.Request(  # noqa: S310 — fixed https URL
        _OPENROUTER_AUTH_KEY_URL,
        headers={"Authorization": f"Bearer {api_key}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT_S) as resp:  # noqa: S310
            payload = resp.read()
    # No str(exc) anywhere: ValueError / HTTPException messages can embed the
    # Authorization header. (UnicodeEncodeError is a ValueError.)
    except (
        urllib.error.HTTPError,
        urllib.error.URLError,
        TimeoutError,
        OSError,
        http.client.HTTPException,
        ValueError,
    ):
        return _UNKNOWN
    try:
        body = json.loads(payload)
    # ValueError covers JSONDecodeError, UnicodeDecodeError and the int digit limit;
    # RecursionError is a body nested deeper than the parser allows.
    except (ValueError, RecursionError):
        return _UNKNOWN
    if not isinstance(body, dict):
        return _UNKNOWN
    data = body.get("data")
    if not isinstance(data, dict) or "limit_remaining" not in data:
        return _UNKNOWN
    remaining = data["limit_remaining"]
    if remaining is None:
        return CreditLookup(status="no_limit", info=None)
    if isinstance(remaining, bool):
        return _UNKNOWN
    try:
        remaining_f = float(remaining)
    except (TypeError, ValueError, OverflowError):
        return _UNKNOWN
    if not math.isfinite(remaining_f):
        return _UNKNOWN
    info = CreditInfo(remaining_usd=remaining_f, state=_classify(remaining_f))
    return CreditLookup(status="ok", info=info)


def credit_lookup() -> CreditLookup:
    """Cached lookup of OpenRouter remaining credit, with the reason when there is no figure.

    Never raises. Every result, ``unknown`` included, is cached for the TTL so a
    bad or missing key doesn't trigger a retry storm.
    """
    global _cache
    now = time.monotonic()
    if _cache is not None:
        expires_at, value = _cache
        if now < expires_at:
            return value
    value = _fetch()
    _cache = (now + _CACHE_TTL_S, value)
    return value


def credit_remaining() -> CreditInfo | None:
    """Cached lookup of OpenRouter remaining credit.

    Returns ``None`` on any failure mode, and for a key with no limit —
    callers must treat ``None`` as "hide the chip", not as an error condition.
    Use :func:`credit_lookup` to tell the two apart.
    """
    return credit_lookup().info


def reset_cache_for_tests() -> None:
    """Clear the in-process cache. Test-only — not for production code."""
    global _cache
    _cache = None


# --- Key-info client (#1355) ------------------------------------------------


@dataclass(frozen=True)
class KeyInfo:
    """What ``GET /api/v1/key`` says about a key. ``None`` = field absent."""

    is_free_tier: bool | None
    free_daily_remaining: int | None
    free_daily_limit: int | None
    limit_remaining: float | None = None
    """USD left under the key's own spending limit. ``None`` also when the key has no limit."""


class KeyCheck(NamedTuple):
    """Result of :func:`check_key`.

    ``ok`` — OpenRouter accepted the key (``info`` is set).
    ``rejected`` — OpenRouter answered 401.
    ``unknown`` — no usable answer (network, 5xx, bad body); ``info`` is None.
    """

    status: Literal["ok", "rejected", "unknown"]
    info: KeyInfo | None


def _log_failure(event: str, **fields: object) -> None:
    """Log without ever raising and without the key (callers pass only status/reason)."""
    try:
        log_event(event, **fields)
    except Exception:  # noqa: BLE001 — a log failure must not break the sign-in
        pass


def _is_sendable_key(api_key: str) -> bool:
    """True for a non-empty key of printable ASCII only (no space, CR, LF, non-Latin-1)."""
    return is_sendable_secret(api_key)


def _get_data(
    url: str, api_key: str, event: str, *, quiet_statuses: tuple[int, ...] = ()
) -> tuple[dict[str, object] | None, int | None]:
    """GET ``url`` with the key; return ``(data dict, None)`` or ``(None, http_status_or_None)``.

    Every failure is logged under ``event`` with a ``reason`` (and ``status``
    for an HTTP error), except an HTTP status in ``quiet_statuses``. The key is
    never logged.
    """
    if not _is_sendable_key(api_key):
        # Refuse, never strip: a pasted newline or smart quote would otherwise
        # make http.client raise with the whole key in the message.
        _log_failure(event, reason="invalid_key_chars")
        return None, None
    req = urllib.request.Request(  # noqa: S310 — fixed https URL
        url,
        headers={"Authorization": f"Bearer {api_key}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT_S) as resp:  # noqa: S310
            payload = resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code not in quiet_statuses:
            _log_failure(event, reason="http_error", status=exc.code)
        return None, exc.code
    # Log the reason word only, never str(exc): ValueError / HTTPException
    # messages can embed the Authorization header.
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException, ValueError):
        _log_failure(event, reason="network")
        return None, None
    try:
        body = json.loads(payload)
    except (json.JSONDecodeError, UnicodeDecodeError):
        _log_failure(event, reason="bad_body")
        return None, None
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict):
        _log_failure(event, reason="bad_shape")
        return None, None
    return data, None


def _as_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _as_usd(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        dollars = float(value)
    except OverflowError:
        return None
    return dollars if math.isfinite(dollars) else None


def check_key(api_key: str) -> KeyCheck:
    """Ask ``GET /api/v1/key`` about ``api_key``. Never raises."""
    data, http_status = _get_data(KEY_URL, api_key, "openrouter_key_check_failed")
    if http_status == 401:
        return KeyCheck(status="rejected", info=None)
    if data is None:
        return KeyCheck(status="unknown", info=None)
    free_tier = data.get(_FREE_TIER_FIELD)
    daily = data.get(_FREE_DAILY_FIELD)
    daily = daily if isinstance(daily, dict) else {}
    info = KeyInfo(
        is_free_tier=free_tier if isinstance(free_tier, bool) else None,
        free_daily_remaining=_as_int(daily.get(_FREE_DAILY_REMAINING_FIELD)),
        free_daily_limit=_as_int(daily.get(_FREE_DAILY_LIMIT_FIELD)),
        limit_remaining=_as_usd(data.get(_LIMIT_REMAINING_FIELD)),
    )
    return KeyCheck(status="ok", info=info)


def fetch_credit_balance(api_key: str) -> float | None:
    """Account balance in USD from ``GET /api/v1/credits``, or None.

    None for every failure, including the 403 an ordinary (non-management)
    key gets. Never raises.
    """
    # 403 is the normal answer to a non-management key: not worth a log line.
    data, _ = _get_data(CREDITS_URL, api_key, "openrouter_credits_fetch_failed", quiet_statuses=(403,))
    if data is None:
        return None
    credits = data.get(_TOTAL_CREDITS_FIELD)
    usage = data.get(_TOTAL_USAGE_FIELD)
    if isinstance(credits, bool) or isinstance(usage, bool):
        return None
    if not isinstance(credits, (int, float)) or not isinstance(usage, (int, float)):
        return None
    balance = float(credits) - float(usage)
    if not math.isfinite(balance):
        return None
    return balance


def has_no_credit(api_key: str, info: KeyInfo | None) -> bool | None:
    """True / False / None: does this key have no credit to spend?

    True when ``info.is_free_tier`` is True or the account balance is at or
    below 0. False when a check answered with no sign of "no credit"
    (``is_free_tier`` False, or unknown with a balance above 0). None only
    when neither check answered. Looks up the balance itself; never raises.
    """
    free_tier = info.is_free_tier if info is not None else None
    if free_tier is True:
        return True
    balance = fetch_credit_balance(api_key)
    if balance is not None and balance <= 0:
        return True
    if free_tier is False or balance is not None:
        return False
    return None
