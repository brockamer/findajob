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

import hashlib
import json
import os
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

from findajob import openrouter_credits, paths
from findajob.audit import log_event
from findajob.env_file import write_private
from findajob.llm.model_resolver import (
    FREE_MODE_REQUIRED_ROLES,
    ModelConfigError,
    default_config_dir,
    free_mode_enabled,
    parse_model_id,
    resolve,
)
from findajob.llm.openrouter import FreeModelsPaused, OpenRouterError
from findajob.timeutil import local_zoneinfo

PAUSE_RELPATH = "data/free_mode_pause.json"

REASONS = ("daily_cap", "model_unavailable", "busy", "no_credit")

# Without an answer from /api/v1/key, a 429 is the daily cap only when its reset
# is further away than this: the per-minute window resets within 60 s.
CAP_MIN_RESET_S = 120

# A daily-cap pause never lasts longer than a day (plus slack). A reset header or a
# stored ``resume_at`` further out than this is not trusted: the header is remote
# input and a stuck pause refuses all free work until the user switches back.
MAX_PAUSE_S = 25 * 3600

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
    "CAP_MIN_RESET_S",
    "D6_SENTENCE",
    "DAILY_CAP_SENTENCE",
    "FREE_MODE_REQUIRED_ROLES",
    "KIND_ROLES",
    "MAX_PAUSE_S",
    "MODEL_UNAVAILABLE_SENTENCE",
    "PAUSE_RELPATH",
    "REASONS",
    "FreeModelsPaused",
    "Pause",
    "active_pause",
    "check_call_gate",
    "classify_free_429",
    "clear_pause",
    "click_costs_money",
    "credit_used_up",
    "launch_is_free",
    "launch_refusal",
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
    unreadable one logs ``free_mode_pause_unreadable`` once per path. A
    ``resume_at`` more than :data:`MAX_PAUSE_S` ahead is treated the same way.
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
    moment = _aware_utc(now) if now is not None else datetime.now(UTC)
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("pause file is not an object")
        resume_at = _aware_utc(datetime.fromisoformat(str(data["resume_at"])))
        role = data.get("role")
        if not isinstance(role, str):
            raise ValueError("pause file has no role")
        if (resume_at - moment).total_seconds() > MAX_PAUSE_S:
            raise ValueError("pause file resumes too far ahead")
    except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
        _report_unreadable(key)
        return None
    _reported_unreadable.discard(key)
    if resume_at <= moment:
        return None
    return Pause(resume_at=resume_at, role=role)


def check_call_gate(role: str, api_id: str, *, now: datetime | None = None) -> None:
    """Raise ``FreeModelsPaused("daily_cap")`` for a ``:free`` call while a pause is on.

    Only a ``:free`` id reads the pause file, so a paid call costs nothing here.
    """
    parsed = parse_model_id(api_id)
    if parsed is None or not parsed.free:
        return
    pause = active_pause(now)
    if pause is not None:
        raise FreeModelsPaused(reason="daily_cap", role=role, resume_at=pause.resume_at)


def _reset_moment(raw: str | None) -> datetime | None:
    """``X-RateLimit-Reset`` (epoch milliseconds) as an aware UTC datetime, or None when unusable."""
    if raw is None:
        return None
    try:
        return datetime.fromtimestamp(int(raw.strip()) / 1000, UTC)
    except (ValueError, OverflowError, OSError):
        return None


def classify_free_429(
    err: OpenRouterError, api_key: str, role: str, *, now: datetime | None = None
) -> FreeModelsPaused:
    """The pause for a ``:free`` call still rate-limited after the retry: the daily cap or busy.

    Cap when ``/api/v1/key`` reports ``free_model_daily_requests.remaining == 0``.
    When ``/key`` gives no remaining count, cap when the 429 says
    ``X-RateLimit-Remaining: 0`` and its reset is more than
    :data:`CAP_MIN_RESET_S` away. Anything else is busy. A cap records the
    pause, to last until the header's reset when that is more than
    :data:`CAP_MIN_RESET_S` away (a nearer one is the per-minute window) and no
    more than :data:`MAX_PAUSE_S` away, else the next 00:00 UTC. Busy records
    nothing. Never raises.
    """
    moment = _aware_utc(now) if now is not None else datetime.now(UTC)
    reset = _reset_moment(err.rate_limit_reset)
    # A reset this close is the per-minute window, not the daily one.
    daily_reset = reset if reset is not None and (reset - moment).total_seconds() > CAP_MIN_RESET_S else None
    if daily_reset is not None and (daily_reset - moment).total_seconds() > MAX_PAUSE_S:
        # Not a believable daily reset (a wrong unit, say): the cap still resets at 00:00 UTC.
        daily_reset = next_utc_midnight(moment)
    check = openrouter_credits.check_key(api_key)
    remaining = check.info.free_daily_remaining if check.status == "ok" and check.info is not None else None
    if remaining is not None:
        cap = remaining == 0
    else:
        cap = (err.rate_limit_remaining or "").strip() == "0" and daily_reset is not None
    if not cap:
        return FreeModelsPaused(reason="busy", role=role)
    resume_at = daily_reset if daily_reset is not None else next_utc_midnight(moment)
    try:
        record_pause(resume_at, role)
    except OSError as exc:
        # The work still pauses; the launch gate just cannot see it. A full or
        # read-only volume fails the log append too, and that must not turn the
        # pause into a failure.
        try:
            log_event("free_mode_pause_write_failed", role=role, error=type(exc).__name__)
        except Exception:  # noqa: BLE001
            pass
    return FreeModelsPaused(reason="daily_cap", role=role, resume_at=resume_at)


def _report_unreadable(key: str) -> None:
    if key not in _reported_unreadable:
        _reported_unreadable.add(key)
        # No file content in the event: the file holds only a time and a role,
        # but a corrupt one can hold anything. A log failure never reaches the caller.
        try:
            log_event("free_mode_pause_unreadable", path=os.path.basename(key))
        except Exception:  # noqa: BLE001
            pass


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


# ── the launch gate (#1355) ──────────────────────────────────────────────

# The roles each kind of launch calls, read off the real call sites. Phase A of
# prep is ``research_company`` in ``prep/orchestrator.py`` (the company researcher,
# the briefing writer, the fit analyst); Phase B is ``_run_prep_phase_b`` (tailor,
# change reviewer, cover letter, critic) plus ``outreach_drafter``, which its
# ``find_contacts`` subprocess calls at the end.
_PREP_PHASE_A = frozenset({"company_researcher", "briefing_writer", "fit_analyst"})
_PREP_PHASE_B = frozenset(
    {"resume_tailor", "resume_change_reviewer", "cover_letter_writer", "recruiter_critic", "outreach_drafter"}
)
# ``interview/orchestrator.py``: the interview prep subprocess runs the notes, then the
# study guide, the flashcards and, when a voice is configured, the podcast script.
_INTERVIEW_PREP = frozenset({"interview_prep", "study_guide_generator", "flashcard_generator", "podcast_scriptwriter"})

KIND_ROLES: dict[str, frozenset[str]] = {
    # A launch that starts prep is refused for the whole chain, so a prep never stops
    # halfway: /prep runs Phase A and continues into B, regenerate and
    # reactivate-and-prep run both phases in one process.
    "prep": _PREP_PHASE_A | _PREP_PHASE_B,
    "prep_phase_b": _PREP_PHASE_B,
    "interview_prep": _INTERVIEW_PREP,
    # The same subprocess with ``--research``: the company research first (#1585). A launch key
    # only, not a task kind. It is refused for both halves, so the run never stops half-way.
    "interview_research": _PREP_PHASE_A | _INTERVIEW_PREP,
    "study_guide": frozenset({"study_guide_generator"}),
    "flashcards": frozenset({"flashcard_generator"}),
    "podcast": frozenset({"podcast_scriptwriter"}),
    # ``speculative/runner.py`` lines 29-30.
    "speculative_research": frozenset({"candidate_led_briefing", "speculative_roles_synth"}),
    # ``scoring.py`` line 221 (``role="job_scorer"``).
    "triage": frozenset({"job_scorer"}),
    # ``discoverer/runner.py`` line 155.
    "discover": frozenset({"company_discoverer"}),
    # ``onboarding/interview_runner.py`` line 184, ``web/routes/onboarding_interview.py`` line 587.
    "onboarding_interview": frozenset({"onboarding_interviewer"}),
}

# One credit lookup per key per five minutes, as ``openrouter_credits`` caches its
# own lookup: (expires_at_monotonic, sha256 of the key, answer). The key itself
# is never held here.
_CREDIT_TTL_S = openrouter_credits._CACHE_TTL_S


class _CreditAnswer(NamedTuple):
    no_credit: bool | None
    """The account has no credit; None when unknown."""
    limit_reached: bool
    """The key's own spending limit is used up. False when unknown or when it has none."""


_credit_cache: tuple[float, str, _CreditAnswer] | None = None


def _reset_credit_cache_for_tests() -> None:
    """Forget the cached credit verdict (test seam)."""
    global _credit_cache
    _credit_cache = None


def _credit_answer() -> _CreditAnswer:
    """What OpenRouter says about the current key's credit and limit. Cached, never raises."""
    global _credit_cache
    key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not key:
        return _CreditAnswer(None, False)
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    now = time.monotonic()
    cached = _credit_cache
    if cached is not None and cached[1] == digest and now < cached[0]:
        return cached[2]
    try:
        check = openrouter_credits.check_key(key)
        info = check.info if check.status == "ok" else None
        left = info.limit_remaining if info is not None else None
        answer = _CreditAnswer(openrouter_credits.has_no_credit(key, info), left is not None and left <= 0)
    except Exception:  # noqa: BLE001 - a failed lookup must never block a launch
        return _CreditAnswer(None, False)
    _credit_cache = (now + _CREDIT_TTL_S, digest, answer)
    return answer


def _key_has_no_credit() -> bool | None:
    """Does the current key have no credit? None when unknown. Cached, never raises."""
    return _credit_answer().no_credit


def _split_roles(kind: str, cfg: Path) -> tuple[list[str], list[str]]:
    """``(free, paid)``: the roles of ``kind`` by what they resolve to. A role with no readable file is in neither."""
    try:
        roles = KIND_ROLES[kind]
    except KeyError:
        raise ValueError(f"unknown launch kind: {kind!r}") from None
    free_roles: list[str] = []
    paid_roles: list[str] = []
    for role in sorted(roles):
        try:
            api_id = resolve(role, config_dir=cfg).api_id
        except ModelConfigError:
            continue
        parsed = parse_model_id(api_id)
        (free_roles if parsed is not None and parsed.free else paid_roles).append(role)
    return free_roles, paid_roles


def credit_used_up(kinds: Iterable[str], *, config_dir: Path | None = None) -> bool:
    """True when work of one of ``kinds`` needs a paid model that OpenRouter would refuse to bill (#1523).

    That is: the account has no credit, or the key's own spending limit is used up. The limit counts
    here only, because a refusal for it need not be a 402 and the limit can reset by itself.

    In free and in paid mode: a free-mode prep still pays for the roles with no free model. An
    unknown answer is False. Can make a web request (:func:`_credit_answer`, cached), so
    never call it while holding the database's write lock.
    """
    cfg = config_dir if config_dir is not None else default_config_dir()
    if not any(_split_roles(kind, cfg)[1] for kind in sorted(set(kinds))):
        return False
    answer = _credit_answer()
    return answer.no_credit is True or answer.limit_reached


def click_costs_money(kind: str, *, podcast: bool) -> bool:
    """False only when a click that starts ``kind`` is known to cost nothing (#1585).

    That is: no podcast would be made (``podcast``: its voice is always paid), and every other role of
    the kind resolves to a free model. A role whose model cannot be told counts as paid.
    Never raises and makes no web request.
    """
    if podcast:
        return True
    try:
        free_roles, _paid = _split_roles(kind, default_config_dir())
        return not KIND_ROLES[kind] - {"podcast_scriptwriter"} <= set(free_roles)
    except Exception:  # noqa: BLE001 - "cannot tell" must read as paid
        return True


def launch_is_free(kind: str, *, config_dir: Path | None = None) -> bool:
    """True only when free mode is on and every role of ``kind`` resolves to a free model (#1430).

    For text that says a launch costs nothing, so "cannot tell" is False. Never raises.
    """
    cfg = config_dir if config_dir is not None else default_config_dir()
    try:
        return free_mode_enabled(cfg) and set(_split_roles(kind, cfg)[0]) == KIND_ROLES[kind]
    except Exception:  # noqa: BLE001 - "cannot tell" must read as paid
        return False


def launch_refusal(
    kind: str,
    *,
    config_dir: Path | None = None,
    now: datetime | None = None,
    tz: str | None = None,
) -> str | None:
    """The sentence that refuses a launch of ``kind``, or None when it may start.

    Run before anything is claimed, written or spawned.

    * A daily-cap pause is on and any role of the kind resolves to a ``:free``
      id: the cap sentence, with the resume time. Mixed work is refused whole.
    * Free mode is on, a role of the kind has no free id (it is paid-only or
      not vetted) and the account has no credit: the D6 sentence.
    * Otherwise None.

    A role with no readable role file is skipped: it cannot run either way.
    """
    cfg = config_dir if config_dir is not None else default_config_dir()
    free_roles, paid_roles = _split_roles(kind, cfg)
    if free_roles:
        pause = active_pause(now)
        if pause is not None:
            return message_for(pause, now=now, tz=tz)
    # In free mode a vetted role resolves free, so a role still resolving paid has no free model.
    if paid_roles and free_mode_enabled(cfg) and _key_has_no_credit() is True:
        return D6_SENTENCE
    return None
