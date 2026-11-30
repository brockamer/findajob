"""Connect OpenRouter: the single-use sign-in state (OAuth PKCE).

findajob has no user sessions, so the PKCE code verifier and the ``state`` of a
sign-in in progress live in ``data/openrouter_connect.json`` (mode 0600, atomic
writes). The file is safe to lose: a lost record only means the person starts
the sign-in again.

Rules this store enforces (it is a security gate):

- **Single use.** :func:`claim` marks the record used before it returns, so a
  failed code exchange still uses up the state. A used record stays as a
  tombstone until it expires, so ``"replayed"`` differs from ``"unknown"``.
- **Ten minutes.** A record older than :data:`TTL_S` is refused as ``"expired"``
  and is pruned by the next write.
- **Bound to its flow.** A record is claimed in the mode (``callback`` or
  ``paste``) and, for ``callback``, with the exact callback URL it was issued
  for. Anything else is ``"mismatched"`` and uses up the state.
- **No raw state on disk.** Records are keyed by ``sha256(state)``.
- **Fails closed.** A store file that is missing, unreadable or not the expected
  shape reads as empty, so every claim is ``"unknown"``.
- **Secrets stay out of logs.** The verifier and state are excluded from the
  ``repr`` of :class:`Pending`, and this module logs nothing.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from findajob.env_file import write_private

STORE_RELPATH = "data/openrouter_connect.json"
TTL_S = 600
MAX_PENDING = 16

Mode = Literal["callback", "paste"]
_MODES = ("callback", "paste")

# One uvicorn worker serves the app, so one process-wide lock covers every
# read-modify-write of the store file.
_LOCK = threading.Lock()


@dataclass(frozen=True)
class Pending:
    """A sign-in just begun: the ``state`` to send, and the PKCE pair."""

    state: str = field(repr=False)
    verifier: str = field(repr=False)
    challenge: str


@dataclass(frozen=True)
class ClaimRefused:
    """Why :func:`claim` refused. Returned, never raised."""

    reason: Literal["unknown", "replayed", "expired", "mismatched"]


def _store_path(base_root: Path) -> Path:
    return Path(base_root) / STORE_RELPATH


def _key(state: str) -> str:
    return hashlib.sha256(state.encode("utf-8")).hexdigest()


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _valid_record(rec: Any) -> bool:
    return (
        isinstance(rec, dict)
        and isinstance(rec.get("verifier"), str)
        and rec.get("mode") in _MODES
        and (rec.get("callback_url") is None or isinstance(rec.get("callback_url"), str))
        and _is_number(rec.get("created_at"))
        and (rec.get("used_at") is None or _is_number(rec.get("used_at")))
    )


def _load(path: Path) -> dict[str, dict[str, Any]]:
    """The stored records; empty when the file is missing, corrupt or the wrong shape."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and _valid_record(v)}


def _expired(rec: dict[str, Any], now: float) -> bool:
    return now - rec["created_at"] >= TTL_S


def _save(path: Path, records: dict[str, dict[str, Any]], now: float) -> None:
    """Prune expired records and tombstones, bound the live ones, write atomically."""
    kept = {k: r for k, r in records.items() if not _expired(r, now)}
    live = sorted((k for k, r in kept.items() if r["used_at"] is None), key=lambda k: kept[k]["created_at"])
    for k in live[: max(0, len(live) - MAX_PENDING)]:
        del kept[k]
    write_private(path, json.dumps(kept, sort_keys=True))


def begin(
    base_root: Path,
    *,
    mode: Mode = "callback",
    callback_url: str | None = None,
    now: Callable[[], float] = time.time,
) -> Pending:
    """Start a sign-in: store a fresh verifier under a fresh state and return both.

    ``callback`` mode needs the ``callback_url`` the sign-in returns to;
    ``paste`` mode has none. Raises :exc:`ValueError` otherwise.
    """
    if mode not in _MODES:
        raise ValueError(f"unknown sign-in mode: {mode!r}")
    if mode == "callback" and not callback_url:
        raise ValueError("callback mode needs a callback_url")
    stored_url = callback_url if mode == "callback" else None

    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")

    path = _store_path(base_root)
    with _LOCK:
        t = now()
        records = _load(path)
        records[_key(state)] = {
            "verifier": verifier,
            "mode": mode,
            "callback_url": stored_url,
            "created_at": t,
            "used_at": None,
        }
        _save(path, records, t)
    return Pending(state=state, verifier=verifier, challenge=challenge)


def claim(
    base_root: Path,
    state: str,
    *,
    mode: Mode = "callback",
    callback_url: str | None = None,
    now: Callable[[], float] = time.time,
) -> str | ClaimRefused:
    """Use up ``state`` and return its verifier, or a :class:`ClaimRefused`.

    The record is marked used before this returns. A refusal for a record that
    exists and is not expired (``replayed``, ``mismatched``) leaves it used;
    ``unknown`` and ``expired`` write nothing. In ``callback`` mode the
    ``callback_url`` must equal the one the sign-in began with, exactly.
    """
    if not isinstance(state, str) or not state:
        return ClaimRefused("unknown")
    path = _store_path(base_root)
    key = _key(state)
    with _LOCK:
        t = now()
        records = _load(path)
        rec = records.get(key)
        if rec is None:
            return ClaimRefused("unknown")
        if _expired(rec, t):
            return ClaimRefused("expired")
        if rec["used_at"] is not None:
            return ClaimRefused("replayed")
        # Single use: mark the record used before anything else can happen to it.
        rec["used_at"] = t
        _save(path, records, t)
        if rec["mode"] != mode or (mode == "callback" and rec["callback_url"] != callback_url):
            return ClaimRefused("mismatched")
        return str(rec["verifier"])
