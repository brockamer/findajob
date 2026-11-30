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

The sign-in link (:func:`auth_url`) and the code-for-key exchange
(:func:`exchange`) are at the end of the module. :func:`exchange` never puts the
code, the verifier or the key in an error: :class:`ExchangeFailed` carries only a
fixed ``kind``, and it is raised with the cause cut, because the text of a
``urllib`` error can echo the request.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import math
import secrets
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlencode

from findajob.env_file import write_private
from findajob.onboarding.key_validation import validate_openrouter_format

STORE_RELPATH = "data/openrouter_connect.json"
TTL_S = 600
MAX_PENDING = 16

# The origin the sign-in sends the browser to. The app's Content-Security-Policy
# ``form-action`` names it too (``findajob.web.middleware.security_headers``), so
# the Connect button's redirect is not blocked.
OPENROUTER_ORIGIN = "https://openrouter.ai"
AUTH_URL = f"{OPENROUTER_ORIGIN}/auth"
EXCHANGE_URL = f"{OPENROUTER_ORIGIN}/api/v1/auth/keys"
KEY_LABEL = "findajob"
EXCHANGE_TIMEOUT_S = 15
MAX_CODE_LEN = 512
_MAX_RESPONSE_BYTES = 65536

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
    created = rec["created_at"]
    # A clock that stepped back, or a time that is not a number, cannot be trusted.
    return not math.isfinite(created) or now < created or now - created >= TTL_S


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
        # The tombstone needs only ``used_at`` (to say "replayed"), so the verifier
        # is blanked: a used record never holds a secret on disk.
        verifier = str(rec["verifier"])
        rec["used_at"] = t
        rec["verifier"] = ""
        _save(path, records, t)
        if rec["mode"] != mode or (mode == "callback" and rec["callback_url"] != callback_url):
            return ClaimRefused("mismatched")
        return verifier


def auth_url(pending: Pending, callback_url: str | None) -> str:
    """The OpenRouter sign-in link for ``pending``.

    It asks for a key labelled ``findajob`` and prefills no spending limit and no
    expiry (D2): the person sets those on OpenRouter's own page. ``callback_url``
    ``None`` is paste mode: the link has no ``callback_url``, so OpenRouter shows
    the code for the person to copy.
    """
    params: list[tuple[str, str]] = []
    if callback_url is not None:
        params.append(("callback_url", callback_url))
    params += [
        ("code_challenge", pending.challenge),
        ("code_challenge_method", "S256"),
        ("state", pending.state),
        ("key_label", KEY_LABEL),
    ]
    return f"{AUTH_URL}?{urlencode(params)}"


ExchangeKind = Literal["refused", "unreachable", "malformed"]


class ExchangeFailed(Exception):
    """The code exchange gave no usable key. Only the ``kind`` is carried.

    ``refused``: OpenRouter said no (a 4xx, or an empty code). ``unreachable``:
    no answer, or a server error. ``malformed``: an answer that is not a key.
    The message is the kind and nothing else, so it is safe to log or show.
    """

    def __init__(self, kind: ExchangeKind) -> None:
        super().__init__(kind)
        self.kind: ExchangeKind = kind


def exchange(code: str, verifier: str) -> str:
    """Trade the sign-in ``code`` and its PKCE ``verifier`` for an API key.

    Returns the key. Raises :exc:`ExchangeFailed` otherwise, and nothing else.
    The code, the verifier and the key are never put in an error or a log: the
    exception text of ``urllib`` / ``http.client`` is dropped, not copied, and the
    cause is cut (``from None``).
    """
    clean = code.strip()[:MAX_CODE_LEN] if isinstance(code, str) else ""
    if not clean:
        raise ExchangeFailed("refused")

    try:
        body = {"code": clean, "code_verifier": verifier, "code_challenge_method": "S256"}
        payload = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(  # noqa: S310 - POSTing to a fixed https URL
            EXCHANGE_URL,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "HTTP-Referer": "https://github.com/brockamer/findajob",
                "X-Title": "findajob onboarding",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=EXCHANGE_TIMEOUT_S) as resp:  # noqa: S310
            raw = resp.read(_MAX_RESPONSE_BYTES)
    except urllib.error.HTTPError as e:
        # HTTPError is an OSError, so it is caught first. Its body is not read:
        # nothing in it is needed, and it may repeat what was sent.
        status = e.code
        e.close()
        raise ExchangeFailed("refused" if 400 <= status < 500 else "unreachable") from None
    except (OSError, ValueError, http.client.HTTPException):
        # Network failure, timeout, a bad header (ValueError carries the header
        # value), an encoding error, a short read. None of their text is kept.
        raise ExchangeFailed("unreachable") from None

    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:  # includes UnicodeDecodeError and JSONDecodeError
        raise ExchangeFailed("malformed") from None
    key = data.get("key") if isinstance(data, dict) else None
    if not isinstance(key, str):
        raise ExchangeFailed("malformed")
    key = key.strip()
    if not validate_openrouter_format(key)[0]:
        raise ExchangeFailed("malformed")
    # A key is one token of printable ASCII. Anything else (an inner space or
    # tab, a control character, a non-ASCII character) is not one, and could not
    # be stored as one env line.
    if any(not ("!" <= ch <= "~") for ch in key):
        raise ExchangeFailed("malformed")
    return key
