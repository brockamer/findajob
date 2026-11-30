"""Read / write FINDAJOB_AUTH_USER + FINDAJOB_AUTH_PASS in ``data/.env``.

Writes go through :func:`findajob.env_file.set_vars` (atomic; a new file is
0600, an existing one keeps its group and mode up to 0640), then mirror into
``os.environ`` so in-process code sees the change immediately.

Separated from :mod:`findajob.web.auth` because auth.py is middleware
(imported early, minimal deps); this module handles file I/O for the
onboarding and settings layers.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from findajob.env_file import set_vars

_ENV_FILE = "data/.env"
_AUTH_KEYS = ("FINDAJOB_AUTH_USER", "FINDAJOB_AUTH_PASS")


class AuthEnvUnreadableError(Exception):
    """``data/.env`` exists but cannot be read, so the pair it may hold is unknown."""


@dataclass(frozen=True)
class AuthPair:
    """The sign-in pair the web gate enforces, and where it came from.

    ``source`` is ``"data/.env"``, ``"environment"`` or ``""`` (no complete pair).
    ``env_file_unreadable`` is True when ``data/.env`` exists but could not be read.
    """

    user: str
    password: str
    source: str
    env_file_unreadable: bool = False

    @property
    def complete(self) -> bool:
        return bool(self.user) and bool(self.password)


def read_env_file_pair(base_root: Path) -> tuple[str, str]:
    """Return ``(user, password)`` as ``data/.env`` defines them; ``("", "")`` if the file is absent.

    Lines are parsed as :func:`findajob.paths.load_env` parses them (universal
    newlines, ``#`` comments, surrounding quotes stripped, the last definition wins), then
    stripped of whitespace as the gate strips environment values, so
    every reader of the file sees the same pair. Raises :class:`AuthEnvUnreadableError`
    when the file exists but cannot be opened or decoded.
    """
    env_path = base_root / _ENV_FILE
    found: dict[str, str] = {}
    try:
        with env_path.open(encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                key = key.strip()
                if key in _AUTH_KEYS:
                    found[key] = val.strip().strip("'\"").strip()
    except FileNotFoundError:
        return "", ""
    except (OSError, UnicodeDecodeError) as exc:
        raise AuthEnvUnreadableError(str(env_path)) from exc
    return found.get("FINDAJOB_AUTH_USER", ""), found.get("FINDAJOB_AUTH_PASS", "")


def resolve_auth_pair(base_root: Path | None) -> AuthPair:
    """The pair the web process enforces at start-up. One rule for every reader.

    A complete pair in ``data/.env`` wins: it is the file ``/onboarding/`` writes.
    Otherwise a complete pair in the environment is used. Each
    source is taken whole; a user from one is never paired with a password from the other.
    With no complete pair, ``user`` and ``password`` carry the environment's values as they
    are, so callers can report a half-set pair.
    """
    env_user = os.environ.get("FINDAJOB_AUTH_USER", "").strip()
    env_pw = os.environ.get("FINDAJOB_AUTH_PASS", "").strip()
    unreadable = False
    if base_root is not None:
        try:
            file_user, file_pw = read_env_file_pair(base_root)
        except AuthEnvUnreadableError:
            unreadable = True
        else:
            if file_user and file_pw:
                return AuthPair(file_user, file_pw, "data/.env")
    if env_user and env_pw:
        return AuthPair(env_user, env_pw, "environment", env_file_unreadable=unreadable)
    return AuthPair(env_user, env_pw, "", env_file_unreadable=unreadable)


def is_auth_configured(base_root: Path) -> bool:
    """True when a complete pair is present (``data/.env`` or the environment).

    Also True when ``data/.env`` cannot be read: the pair it may hold is unknown, and the
    web gate refuses requests in that state anyway.
    """
    pair = resolve_auth_pair(base_root)
    return pair.complete or pair.env_file_unreadable


def write_auth_credentials(base_root: Path, username: str, password: str) -> None:
    """Persist auth credentials to ``data/.env`` and ``os.environ``.

    Raises ValueError, before anything is written, if either value contains a
    line break (see :func:`findajob.env_file.set_vars`).
    """
    set_vars(base_root / _ENV_FILE, {"FINDAJOB_AUTH_USER": username, "FINDAJOB_AUTH_PASS": password})

    os.environ["FINDAJOB_AUTH_USER"] = username
    os.environ["FINDAJOB_AUTH_PASS"] = password
