"""The settings findajob takes from ``data/.env``.

``findajob.env_exec`` and :func:`findajob.paths.load_env` set only the names listed
here, and a restore keeps only these from a backup's ``data/.env``. Any other variable
the container needs (a proxy, for example) belongs in the ``environment:`` block of
``compose.yaml``.

A few settings also have a fixed shape: a schedule, an on/off switch for a job, a
timeout, a port, a time zone, an address. A value with another shape is skipped, so the
default applies.

**A new setting that people put in ``data/.env`` must be added here.**
``tests/test_env_settings.py`` fails when a documented one is missing.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from zoneinfo import ZoneInfo

# The jobs in ops/scheduled-jobs.yaml, as they appear in FINDAJOB_<JOB>_SCHEDULE / _ENABLED.
SCHEDULED_JOBS = (
    "TRIAGE",
    "WATCHDOG",
    "NOTIFY_APPLY",
    "NOTIFY_STATS",
    "NOTIFY_HEALTH",
    "NOTIFY_FEEDBACK",
    "DISCOVER",
    "DETECT_REJECTIONS",
)
# The timeouts that scheduled commands read when they run.
TIMEOUT_SETTINGS = ("FINDAJOB_TRIAGE_TIMEOUT", "FINDAJOB_DETECT_REJECTIONS_TIMEOUT")

# Settings about this instance, not about the person's search. A restore keeps this
# instance's own and never takes a backup's.
INSTANCE_SETTINGS = (
    "FINDAJOB_WEB_URL",
    "FINDAJOB_MATERIALS_BASE_URL",
    "FINDAJOB_WATCHTOWER_HTTP_URL",
    "FINDAJOB_WATCHTOWER_HTTP_TOKEN",
    "FINDAJOB_INTERNAL_PORT",
    "FINDAJOB_GMAIL_LINK_ALLOW_HTTP",
)

_CRON_WORDS = frozenset({"@yearly", "@annually", "@monthly", "@weekly", "@daily", "@hourly"})
_MONTHS = {m: i for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), start=1)}
_DAYS = {d: i for i, d in enumerate("sun mon tue wed thu fri sat".split())}
# Lowest and highest value, and the names allowed, for minute, hour, day, month, weekday.
# The limits are supercronic's: it loads no job at all when one line does not parse.
_CRON_FIELDS: tuple[tuple[int, int, dict[str, int]], ...] = (
    (0, 59, {}),
    (0, 23, {}),
    (1, 31, {}),
    (1, 12, _MONTHS),
    (0, 6, _DAYS),
)
SIGN_IN = ("FINDAJOB_AUTH_USER", "FINDAJOB_AUTH_PASS")
QUOTES = "'\""
ON_WORDS = frozenset({"true", "1", "yes"})
OFF_WORDS = frozenset({"false", "0", "no"})
_DURATION = re.compile(r"[0-9]{1,9}[smhd]?")
_PORT = re.compile(r"[0-9]{1,5}")
_ZONE = re.compile(r"[A-Za-z0-9_+\-]+(?:/[A-Za-z0-9_+\-]+)*")
_HTTP_URL = re.compile(r"https?://[^\s/?#@]+(?:/[^\s?#]*)?", re.IGNORECASE)
_PRINTABLE_NAME = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+")
_PROXY_NAMES = frozenset({"http_proxy", "https_proxy", "no_proxy", "all_proxy"})


def _cron_value(text: str, low: int, high: int, names: Mapping[str, int]) -> int | None:
    number = names.get(text.lower())
    if number is None and re.fullmatch(r"[0-9]{1,2}", text):
        number = int(text)
    return number if number is not None and low <= number <= high else None


def _is_cron_field(field: str, low: int, high: int, names: Mapping[str, int]) -> bool:
    for item in field.split(","):
        span, slash, step = item.partition("/")
        if slash and not (re.fullmatch(r"[1-9][0-9]?", step) and int(step) <= high):
            return False
        if span == "*":
            continue
        if names is _DAYS:
            if re.search(r"[0-9]{2}", span):
                return False
            if span == "7":  # Sunday, on its own but not as the end of a range
                continue
        first, dash, last = span.partition("-")
        start = _cron_value(first, low, high, names)
        end = _cron_value(last, low, high, names) if dash else start
        if start is None or end is None or end < start:
            return False
    return True


def is_schedule(value: str) -> bool:
    """Five cron fields (numbers, names, ranges, lists, steps), or a word such as ``@daily``."""
    if value in _CRON_WORDS:
        return True
    fields = re.split(r"[ \t]+", value)
    return len(fields) == len(_CRON_FIELDS) and all(
        _is_cron_field(field, *limits) for field, limits in zip(fields, _CRON_FIELDS, strict=True)
    )


def is_on_or_off(value: str) -> bool:
    """A word that turns a scheduled job on or off."""
    return value.strip().lower() in ON_WORDS | OFF_WORDS


def is_duration(value: str) -> bool:
    """What ``timeout`` takes: a whole number with an optional ``s``, ``m``, ``h`` or ``d``."""
    return _DURATION.fullmatch(value) is not None


def _is_port(value: str) -> bool:
    return _PORT.fullmatch(value) is not None and 1 <= int(value) <= 65535


def _is_zone(value: str) -> bool:
    if _ZONE.fullmatch(value) is None:
        return False
    try:
        ZoneInfo(value)
    except (OSError, ValueError, KeyError):  # ZoneInfoNotFoundError is a KeyError
        return False
    return True


def _is_http_url(value: str) -> bool:
    return _HTTP_URL.fullmatch(value) is not None


# Every accepted name, with its shape check or None.
SETTINGS: Mapping[str, Callable[[str], bool] | None] = {
    # Keys
    "OPENROUTER_API_KEY": None,
    "RAPIDAPI_KEY": None,
    "JOBS_API14_KEY": None,
    "JSEARCH_API_KEY": None,
    "GEMINI_API_KEY": None,
    # Sign-in
    "FINDAJOB_AUTH_USER": None,
    "FINDAJOB_AUTH_PASS": None,
    # Job sources
    "JOBS_API14_MAX_PAGES": None,
    "JSEARCH_NUM_PAGES": None,
    "FINDAJOB_RAPIDAPI_GUARD": None,
    "FINDAJOB_RAPIDAPI_PLAN_BILLS_OVERAGE": None,
    "FINDAJOB_RAPIDAPI_FLOOR_PERCENT": None,
    "FINDAJOB_RAPIDAPI_MONTHLY_LIMIT": None,
    # Notifications and spending
    "NTFY_TOPIC": None,
    "DISCOVERY_COST_THRESHOLD_USD": None,
    "OPENROUTER_CREDIT_AMBER_USD": None,
    "OPENROUTER_CREDIT_RED_USD": None,
    # Behaviour
    "FINDAJOB_BRIEFING_READY_WINDOW_DAYS": None,
    "FINDAJOB_LOCATION_GATE": None,
    "FINDAJOB_LEARNED_ADJUSTMENT": None,
    "FINDAJOB_GMAIL_LINK_ALLOW_HTTP": None,
    "FINDAJOB_CLASSIC_PAGES": None,
    # Addresses
    "FINDAJOB_WEB_URL": None,
    "FINDAJOB_MATERIALS_BASE_URL": None,
    "FINDAJOB_WATCHTOWER_HTTP_URL": _is_http_url,
    "FINDAJOB_WATCHTOWER_HTTP_TOKEN": None,
    "FINDAJOB_INTERNAL_PORT": _is_port,
    # Schedule
    "TZ": _is_zone,
    **{name: is_duration for name in TIMEOUT_SETTINGS},
    **{f"FINDAJOB_{job}_SCHEDULE": is_schedule for job in SCHEDULED_JOBS},
    **{f"FINDAJOB_{job}_ENABLED": is_on_or_off for job in SCHEDULED_JOBS},
}


def problem(name: str, value: str) -> str | None:
    """Why ``name=value`` is not taken from ``data/.env``, or ``None`` when it is.

    An empty value always passes: it means "use the default".
    """
    if name not in SETTINGS:
        return "is not a findajob setting"
    check = SETTINGS[name]
    if check is not None and value and not check(value):
        return "has a value findajob cannot use"
    return None


def accepted(values: Mapping[str, str]) -> tuple[dict[str, str], list[str]]:
    """Split parsed ``data/.env`` pairs into the settings to use and a note per skipped one."""
    keep: dict[str, str] = {}
    notes: list[str] = []
    for name, value in values.items():
        reason = problem(name, value)
        if reason is None:
            keep[name] = value
        else:
            notes.append(f"{_shown(name)} {reason}")
    return keep, notes


def _shown(name: str) -> str:
    """The name for a log line. A key pasted on a line of its own can parse as a "name", so
    text that does not look like a variable name is not repeated."""
    return (
        name
        if name in SETTINGS or name in _PROXY_NAMES or _PRINTABLE_NAME.fullmatch(name)
        else "a line whose name is not shown"
    )


def settings_for_restore(backup: str, own: Mapping[str, str]) -> str:
    """The ``data/.env`` a restore writes: the backup's text with only comments, blank lines
    and accepted settings left, and this instance's own :data:`INSTANCE_SETTINGS`. When the
    backup holds no complete sign-in pair, its sign-in lines are left out and this instance's stay."""
    out: list[str] = []
    # Some readers split on every line break str.splitlines() knows, others on \n only.
    # Splitting on all of them here leaves one setting per line for both.
    for line in backup.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            name, sep, value = stripped.partition("=")
            if not sep or "\0" in value or problem(name.strip(), value.strip().strip(QUOTES)) is not None:
                continue
            if name.strip() in INSTANCE_SETTINGS:
                continue
            # One plain form, so every reader of the file sees the same setting.
            line = f"{name.strip()}={value.strip().strip(QUOTES)}"
        out.append(line)
    keep = list(INSTANCE_SETTINGS)
    # The restored file must hold the pair itself: the next start reads it from there.
    restored = {name: value.strip().strip(QUOTES).strip() for name, _, value in (line.partition("=") for line in out)}
    if not all(restored.get(name) for name in SIGN_IN):
        out = [line for line in out if line.partition("=")[0] not in SIGN_IN]
        keep += SIGN_IN
    out += [f"{name}={own[name]}" for name in keep if own.get(name)]
    return "".join(line + "\n" for line in out)
