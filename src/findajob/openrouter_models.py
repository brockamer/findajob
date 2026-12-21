"""OpenRouter's public model list: id validation and prices for the Models page (#1169).

Fetches ``GET /api/v1/models`` (no key needed) and returns the models a role
could call, with per-million-token prices. Nothing on the spend-gate path
reads this list: the gates sum ``cost_log``. The Models settings page uses it,
to check a chosen id and to show prices, prep Phase A reads it to project the
cost of the roles' models (non-blocking), and the cut-off retry reads a model's
completion limit (``role_runner.retry_max_tokens``, #1502), only after an
answer was cut off.

**Fail-closed contract.** :func:`fetch_models` returns ``None`` ("the list is
unavailable") on every failure: network or DNS error, HTTP error, timeout, a
body over 8 MB, a non-JSON body, or a top level without a ``data`` list. The
caller must then refuse to save a model choice rather than guess. It never
raises and never writes to disk (a stale copy on disk would be a guess).

**Parsing is defensive.** An entry is kept only when ``id`` is a non-empty
string, ``pricing.prompt`` and ``pricing.completion`` parse as finite floats
>= 0 (per-token USD strings; routers publish ``"-1"``), and, when
``architecture.output_modalities`` is present, it contains ``"text"``. Other
entries are dropped without failing the list.

The cache is in-process: a success for one hour, a failure for 60 seconds.
``fresh=True`` skips it (the save path uses that).
"""

from __future__ import annotations

import http.client
import json
import math
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

_MODELS_URL = "https://openrouter.ai/api/v1/models"
_HTTP_TIMEOUT_S = 10.0
_MAX_BYTES = 8 * 1024 * 1024
_CHUNK = 64 * 1024
_SUCCESS_TTL_S = 3600.0
_FAILURE_TTL_S = 60.0
_PER_MTOK = 1e6


@dataclass(frozen=True)
class ModelInfo:
    id: str
    name: str  # as the list gives it, e.g. "Vendor: Model"; the page strips the prefix
    input_per_mtok: float  # USD per million prompt tokens
    output_per_mtok: float  # USD per million completion tokens
    context_length: int | None
    max_completion_tokens: int | None  # top_provider.max_completion_tokens
    # The model searches the web itself: "web_search_options" is in supported_parameters.
    # pricing.web_search is NOT this signal: it is the per-search plugin price any model can use.
    has_web_search: bool
    web_search_price_per_request: float | None  # USD per search; None when absent or unusable


ModelList = dict[str, ModelInfo]  # id -> info, in the list's order

# Single-process cache: (expires_at on the monotonic clock, value).
_cache: tuple[float, ModelList | None] | None = None


def _now() -> float:
    return time.monotonic()


def _price(value: object) -> float | None:
    """A per-token price string as a finite float, or ``None``."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        f = float(value)
    except (ValueError, OverflowError):
        return None
    return f if math.isfinite(f) else None


def _int_or_none(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _parse_entry(raw: object) -> ModelInfo | None:
    if not isinstance(raw, dict):
        return None
    model_id = raw.get("id")
    if not isinstance(model_id, str) or not model_id:
        return None
    pricing = raw.get("pricing")
    if not isinstance(pricing, dict):
        return None
    prompt = _price(pricing.get("prompt"))
    completion = _price(pricing.get("completion"))
    if prompt is None or completion is None or prompt < 0 or completion < 0:
        return None
    arch = raw.get("architecture")
    if isinstance(arch, dict) and "output_modalities" in arch:
        modalities = arch["output_modalities"]
        if not isinstance(modalities, list) or "text" not in modalities:
            return None
    top = raw.get("top_provider")
    max_completion = _int_or_none(top.get("max_completion_tokens")) if isinstance(top, dict) else None
    input_per_mtok = prompt * _PER_MTOK
    output_per_mtok = completion * _PER_MTOK
    if not (math.isfinite(input_per_mtok) and math.isfinite(output_per_mtok)):
        return None  # e.g. "1e305" per token overflows once scaled to per-million
    web = _price(pricing.get("web_search"))
    params = raw.get("supported_parameters")
    name = raw.get("name")
    return ModelInfo(
        id=model_id,
        name=name if isinstance(name, str) else model_id,
        input_per_mtok=input_per_mtok,
        output_per_mtok=output_per_mtok,
        context_length=_int_or_none(raw.get("context_length")),
        max_completion_tokens=max_completion,
        has_web_search=isinstance(params, list) and "web_search_options" in params,
        web_search_price_per_request=web if web is not None and web >= 0 else None,
    )


def _read_bounded(resp: Any) -> bytes | None:
    """Read the body, or ``None`` when it runs past ``_MAX_BYTES``."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = resp.read(min(_CHUNK, _MAX_BYTES + 1 - total))
        if not chunk:
            return b"".join(chunks)
        total += len(chunk)
        if total > _MAX_BYTES:
            return None
        chunks.append(chunk)


def _fetch() -> ModelList | None:
    """One live call to OpenRouter. Returns ``None`` on every failure path."""
    req = urllib.request.Request(_MODELS_URL)  # noqa: S310 — fixed https URL
    try:
        with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT_S) as resp:  # noqa: S310
            payload = _read_bounded(resp)
    except (urllib.error.HTTPError, urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError):
        return None
    if payload is None:
        return None
    try:
        body = json.loads(payload)
    except (
        ValueError,
        RecursionError,
    ):  # JSONDecodeError and UnicodeDecodeError are ValueErrors; so is an int over 4300 digits
        return None
    if not isinstance(body, dict):
        return None
    data = body.get("data")
    if not isinstance(data, list):
        return None
    models: ModelList = {}
    for raw in data:
        info = _parse_entry(raw)
        if info is not None and info.id not in models:
            models[info.id] = info
    return models


def fetch_models(*, fresh: bool = False) -> ModelList | None:
    """OpenRouter's model list keyed by id, or ``None`` when it is unavailable.

    Cached in-process: a success for one hour, a failure for 60 seconds.
    ``fresh=True`` skips the cache and refills it with the new result.
    """
    global _cache
    now = _now()
    if not fresh and _cache is not None:
        expires_at, value = _cache
        if now < expires_at:
            return value
    value = _fetch()
    _cache = (now + (_SUCCESS_TTL_S if value is not None else _FAILURE_TTL_S), value)
    return value


def reset_cache_for_tests() -> None:
    """Clear the in-process cache. Test-only — not for production code."""
    global _cache
    _cache = None
