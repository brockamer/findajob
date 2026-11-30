"""Free-mode pause state and the sentences shown for it (#1355).

``FreeModelsPaused`` (defined in :mod:`findajob.llm.openrouter`) is raised when
free-mode work must stop without failing. This module keeps the daily-cap pause
in ``data/free_mode_pause.json`` and turns a pause reason into the sentence the
user reads.

Import direction: this module imports ``openrouter`` at module level.
``openrouter`` must NOT import this module at module level; it imports it
inside functions, the same deferred pattern as ``_check_call_gate``.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from findajob import paths
from findajob.audit import log_event
from findajob.env_file import write_private
from findajob.llm.openrouter import FreeModelsPaused
from findajob.timeutil import local_zoneinfo

PAUSE_RELPATH = "data/free_mode_pause.json"

REASONS = ("daily_cap", "model_unavailable", "busy", "no_credit")

# User-facing sentences, verbatim from the spec. Callers import these constants
# instead of repeating the text.
DAILY_CAP_SENTENCE = (
    "findajob has used today's free requests and will continue {when}, or you can switch back to paid models now."
)
MODEL_UNAVAILABLE_SENTENCE = (
    "A free model findajob uses isn't available right now. Switch back to paid models, or try again later."
)
BUSY_SENTENCE = "Free models are busy right now, so nothing was lost. Try again in a few minutes."
D6_SENTENCE = "This step needs paid models. Add credit on OpenRouter to use it."

__all__ = [
    "BUSY_SENTENCE",
    "D6_SENTENCE",
    "DAILY_CAP_SENTENCE",
    "MODEL_UNAVAILABLE_SENTENCE",
    "PAUSE_RELPATH",
    "REASONS",
    "FreeModelsPaused",
    "Pause",
    "active_pause",
    "clear_pause",
    "message_for",
    "next_utc_midnight",
    "record_pause",
]


@dataclass(frozen=True)
class Pause:
    """An active daily-cap pause read from the pause file."""

    resume_at: datetime
    role: str
    reason: str = "daily_cap"


# Paths whose unreadable file has already been reported. Reset when the file
# reads fine again or goes away, so a later corruption is reported once more.
_reported_unreadable: set[str] = set()


def _reset_unreadable_state() -> None:
    """Forget which unreadable pause files were reported (test seam)."""
    _reported_unreadable.clear()


def _pause_path(base: Path | str | None) -> Path:
    return Path(base if base is not None else paths.BASE) / PAUSE_RELPATH


def _aware_utc(moment: datetime) -> datetime:
    """``moment`` as an aware UTC datetime; a naive value is read as UTC."""
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def next_utc_midnight(now: datetime) -> datetime:
    """The next 00:00 UTC strictly after ``now`` (the free daily cap resets then)."""
    utc = _aware_utc(now)
    return datetime(utc.year, utc.month, utc.day, tzinfo=UTC) + timedelta(days=1)


def record_pause(resume_at: datetime, role: str, *, base: Path | str | None = None) -> None:
    """Write the daily-cap pause, to last until ``resume_at``."""
    payload = {"resume_at": _aware_utc(resume_at).isoformat(), "role": role}
    write_private(_pause_path(base), json.dumps(payload) + "\n")


def clear_pause(*, base: Path | str | None = None) -> None:
    """Remove the pause file. A missing file is fine."""
    path = _pause_path(base)
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    _reported_unreadable.discard(str(path))


def active_pause(now: datetime | None = None, *, base: Path | str | None = None) -> Pause | None:
    """The pause in force at ``now``, or None.

    A ``resume_at`` at or before ``now`` reads as no pause, so the pause clears
    itself. A missing, unreadable or malformed file also reads as no pause; an
    unreadable one logs ``free_mode_pause_unreadable`` once per path.
    """
    path = _pause_path(base)
    key = str(path)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        _reported_unreadable.discard(key)
        return None
    except (OSError, UnicodeDecodeError):
        _report_unreadable(key)
        return None
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("pause file is not an object")
        resume_at = _aware_utc(datetime.fromisoformat(str(data["resume_at"])))
        role = data.get("role")
        if not isinstance(role, str):
            raise ValueError("pause file has no role")
    except (ValueError, KeyError, TypeError, OverflowError):
        _report_unreadable(key)
        return None
    _reported_unreadable.discard(key)
    moment = _aware_utc(now) if now is not None else datetime.now(UTC)
    if resume_at <= moment:
        return None
    return Pause(resume_at=resume_at, role=role)


def _report_unreadable(key: str) -> None:
    if key not in _reported_unreadable:
        _reported_unreadable.add(key)
        # No file content in the event: the file holds only a time and a role,
        # but a corrupt one can hold anything.
        log_event("free_mode_pause_unreadable", path=os.path.basename(key))


def _format_time(moment: datetime) -> str:
    hour12 = moment.hour % 12 or 12
    return f"{hour12}:{moment.minute:02d} {'AM' if moment.hour < 12 else 'PM'}"


def _daily_cap_text(resume_at: datetime | None, now: datetime | None, tz: str | None) -> str:
    zone = local_zoneinfo(tz)
    moment = _aware_utc(now) if now is not None else datetime.now(UTC)
    resume = _aware_utc(resume_at) if resume_at is not None else next_utc_midnight(moment)
    local_resume = resume.astimezone(zone)
    later_day = local_resume.date() > moment.astimezone(zone).date()
    when = ("tomorrow at " if later_day else "at ") + _format_time(local_resume)
    return DAILY_CAP_SENTENCE.format(when=when)


def message_for(
    exc_or_pause: FreeModelsPaused | Pause | str,
    *,
    now: datetime | None = None,
    tz: str | None = None,
) -> str:
    """The sentence the user reads for a pause.

    Accepts a ``FreeModelsPaused``, an active :class:`Pause` (a daily-cap
    pause), or the string ``"d6"`` for the paid-models-only refusal.
    """
    if isinstance(exc_or_pause, str):
        if exc_or_pause == "d6":
            return D6_SENTENCE
        raise ValueError(f"unknown free-mode message key: {exc_or_pause!r}")
    reason = exc_or_pause.reason
    if reason == "daily_cap":
        return _daily_cap_text(exc_or_pause.resume_at, now, tz)
    if reason == "model_unavailable":
        return MODEL_UNAVAILABLE_SENTENCE
    if reason == "busy":
        return BUSY_SENTENCE
    if reason == "no_credit":
        return D6_SENTENCE
    raise ValueError(f"unknown free-mode pause reason: {reason!r}")
