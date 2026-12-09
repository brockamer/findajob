"""RapidAPI request quota guard (#1094): the rules and the gate.

Decides whether one more RapidAPI request fits under the monthly plan before overage billing
starts, and holds the period and reset arithmetic and the two approved user strings. The rules are
pure functions. ``rapidapi_get`` is the one gate every RapidAPI request goes through (the adapters,
the LinkedIn get, the key check, the feed page test and both backfill scripts;
``tests/test_rapidapi_gate_inventory.py`` fails for a request that skips it). It reserves the
request in one write transaction, sends it, then records the response headers.
``findajob.fetchers.rapidapi_quota_store`` keeps the rows.

A request fits when the guard is off or the plan does not bill overage (always), when fresh
``x-ratelimit-requests-remaining`` leaves the floor (``remaining - need >= floor``), or, with no
fresh headers, when this instance's own count does (``count + need <= limit - floor``). ``need`` is
``1 + page_rows + owed``. The count resets only when the period ends. The gate fails closed for
RapidAPI alone: a fault refuses that one request with ``RapidAPIQuotaPaused(reopens_on=None)`` and
every other source goes on. Event logging never raises, so a log failure cannot lose a billed
response or a refusal. No event carries the key or its fingerprint. Events:
``rapidapi_quota_guard_tripped``, ``rapidapi_quota_refused`` (the per-run summary),
``rapidapi_quota_usage``, ``rapidapi_quota_warning``, ``rapidapi_quota_guard_fault`` and
``rapidapi_quota_setting_invalid``.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import threading
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal
from urllib.parse import urlsplit

import requests

from findajob.audit import log_event
from findajob.fetchers.rapidapi_quota_store import (
    QuotaRow,
    begin_write,
    load_row,
    open_quota_db,
    rows_for_key,
    save_row,
)
from findajob.paths import BASE
from findajob.timeutil import local_zoneinfo, today_local

JOBS_API14_HOST: Final = "jobs-api14.p.rapidapi.com"
LINKEDIN_GET_URL: Final = "https://jobs-api14.p.rapidapi.com/v2/linkedin/get"
BUILTIN_MONTHLY_LIMIT: Final = 150
WARNING_PERCENT: Final = 80
MAX_RESET_SECONDS: Final = 40 * 86400

Purpose = Literal[
    "linkedin_search",
    "indeed_search",
    "bing_search",
    "bing_get",
    "linkedin_get",
    "live_test",
    "key_check",
]

# Rows one search page can return, which the gate reserves on top of the request itself.
PAGE_ROWS: Final[Mapping[str, int]] = {"linkedin_search": 10, "bing_search": 18, "indeed_search": 0}

NOTICE_TITLE: Final = "A job search service is paused"

_HEADER_LIMIT: Final = "x-ratelimit-requests-limit"
_HEADER_REMAINING: Final = "x-ratelimit-requests-remaining"
_HEADER_RESET: Final = "x-ratelimit-requests-reset"

# A header count longer than this cannot be a real quota and would overflow SQLite's integer.
_MAX_HEADER_DIGITS: Final = 18

_ENV_GUARD: Final = "FINDAJOB_RAPIDAPI_GUARD"
_ENV_PLAN: Final = "FINDAJOB_RAPIDAPI_PLAN_BILLS_OVERAGE"
_ENV_FLOOR: Final = "FINDAJOB_RAPIDAPI_FLOOR_PERCENT"
_ENV_LIMIT: Final = "FINDAJOB_RAPIDAPI_MONTHLY_LIMIT"

_DEFAULT_FLOOR_PERCENT: Final = 5

# (setting, value) pairs already logged as invalid, so a bad value logs once per process.
_INVALID_LOGGED: set[tuple[str, str]] = set()


class RapidAPIQuotaPaused(Exception):
    """Raised for a request the guard refuses; ``reopens_on`` is None only on a gate fault."""

    def __init__(self, *, host: str, purpose: str, reopens_on: date | None, success_this_period: bool) -> None:
        super().__init__(f"RapidAPI request paused: host={host} purpose={purpose}")
        self.host = host
        self.purpose = purpose
        self.reopens_on = reopens_on
        self.success_this_period = success_this_period


@dataclass(frozen=True)
class GuardSettings:
    guard_on: bool
    plan_bills_overage: bool
    floor_percent: int
    monthly_limit: int | None


Rule = Literal["off", "no_overage", "headers", "counter"]


@dataclass(frozen=True)
class Decision:
    fits: bool
    rule: Rule
    limit: int
    floor: int
    remaining: int | None
    count: int


def _invalid(setting: str, value: str) -> None:
    key = (setting, value)
    if key in _INVALID_LOGGED:
        return
    _INVALID_LOGGED.add(key)
    with contextlib.suppress(Exception):
        log_event("rapidapi_quota_setting_invalid", setting=setting, value=value[:100])


def load_settings() -> GuardSettings:
    """Read the four guard settings from the environment; an unreadable value gets its safe default."""
    guard_on = True
    raw = os.environ.get(_ENV_GUARD)
    if raw is not None and raw.strip():
        word = raw.strip().lower()
        if word == "off":
            guard_on = False
        elif word != "on":
            _invalid(_ENV_GUARD, raw)

    plan_bills_overage = True
    raw = os.environ.get(_ENV_PLAN)
    if raw is not None and raw.strip():
        word = raw.strip().lower()
        if word == "no":
            plan_bills_overage = False
        elif word != "yes":
            _invalid(_ENV_PLAN, raw)

    floor_percent = _DEFAULT_FLOOR_PERCENT
    raw = os.environ.get(_ENV_FLOOR)
    if raw is not None and raw.strip():
        text = raw.strip()
        if text.isascii() and text.isdigit() and len(text) <= 3 and int(text) <= 100:
            floor_percent = int(text)
        else:
            _invalid(_ENV_FLOOR, raw)

    monthly_limit: int | None = None
    raw = os.environ.get(_ENV_LIMIT)
    if raw is not None and raw.strip():
        text = raw.strip()
        if text.isascii() and text.isdigit() and len(text) <= _MAX_HEADER_DIGITS and int(text) > 0:
            monthly_limit = int(text)
        else:
            _invalid(_ENV_LIMIT, raw)

    return GuardSettings(
        guard_on=guard_on,
        plan_bills_overage=plan_bills_overage,
        floor_percent=floor_percent,
        monthly_limit=monthly_limit,
    )


def key_fingerprint(api_key: str) -> str:
    """Short, non-reversible tag for a key; the key itself is never stored or logged."""
    return hashlib.sha256(api_key.encode()).hexdigest()[:16]


def need_for(purpose: Purpose, owed: int) -> int:
    if purpose in PAGE_ROWS:
        return 1 + PAGE_ROWS[purpose] + max(owed, 0)
    return 1


def floor_for(limit: int, floor_percent: int) -> int:
    return (limit * floor_percent + 99) // 100


def known_limit(row: QuotaRow, settings: GuardSettings) -> int:
    if row.hdr_limit is not None:
        return row.hdr_limit
    if settings.monthly_limit is not None:
        return settings.monthly_limit
    return BUILTIN_MONTHLY_LIMIT


def next_local_month_start(now: datetime, tz: str | None = None) -> datetime:
    zi = local_zoneinfo(tz)
    local = now.astimezone(zi)
    year, month = (local.year + 1, 1) if local.month == 12 else (local.year, local.month + 1)
    return datetime(year, month, 1, tzinfo=zi).astimezone(UTC)


def headers_fresh(row: QuotaRow, now: datetime, tz: str | None = None) -> bool:
    if row.hdr_remaining is None or row.hdr_seen_at is None:
        return False
    if row.hdr_reset_at is not None:
        return now < row.hdr_reset_at
    zi = local_zoneinfo(tz)
    seen = row.hdr_seen_at.astimezone(zi)
    current = now.astimezone(zi)
    return (seen.year, seen.month) == (current.year, current.month)


def roll_period(row: QuotaRow, now: datetime, tz: str | None = None) -> QuotaRow:
    if row.period_end is not None and now < row.period_end:
        return row
    if row.hdr_reset_at is not None and row.hdr_reset_at > now:
        period_end = row.hdr_reset_at
    else:
        period_end = next_local_month_start(now, tz)
    return replace(
        row,
        period_started_at=now,
        period_end=period_end,
        period_count=0,
        period_refused=0,
        period_unfilled=0,
        paused_announced_at=None,
        warned_at=None,
    )


def decide(row: QuotaRow, settings: GuardSettings, need: int, now: datetime, tz: str | None = None) -> Decision:
    limit = known_limit(row, settings)
    floor = floor_for(limit, settings.floor_percent)
    remaining = row.hdr_remaining
    count = row.period_count
    if not settings.guard_on:
        return Decision(True, "off", limit, floor, remaining, count)
    if not settings.plan_bills_overage:
        return Decision(True, "no_overage", limit, floor, remaining, count)
    if remaining is not None and headers_fresh(row, now, tz):
        return Decision(remaining - need >= floor, "headers", limit, floor, remaining, count)
    return Decision(count + need <= limit - floor, "counter", limit, floor, remaining, count)


def used_this_period(row: QuotaRow, settings: GuardSettings, now: datetime, tz: str | None = None) -> tuple[int, int]:
    """Requests used this period and the limit they count against, as ``(used, limit)``."""
    limit = known_limit(row, settings)
    if row.hdr_remaining is not None and headers_fresh(row, now, tz):
        return limit - row.hdr_remaining, limit
    return row.period_count, limit


def _header_number(value: object) -> int | None:
    # bool is an int subclass; a True header is not a count.
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 <= value < 10**_MAX_HEADER_DIGITS else None
    if isinstance(value, str):
        text = value.strip()
        if text.isascii() and text.isdigit() and len(text) <= _MAX_HEADER_DIGITS:
            return int(text)
    return None


def apply_response(row: QuotaRow, headers: object, status: object, now: datetime) -> QuotaRow:
    """Fold one response's quota headers and status into the row; junk changes nothing."""
    vals: dict[str, int] = {}
    if isinstance(headers, Mapping):
        wanted = {
            _HEADER_LIMIT: "limit",
            _HEADER_REMAINING: "remaining",
            _HEADER_RESET: "reset",
        }
        for key, raw in headers.items():
            name = wanted.get(key.lower()) if isinstance(key, str) else None
            if name is None:
                continue
            number = _header_number(raw)
            if number is None:
                continue
            if name == "reset" and number > MAX_RESET_SECONDS:
                continue
            vals[name] = number

    changes: dict[str, object] = {}
    if "limit" in vals or "remaining" in vals:
        changes["hdr_limit"] = vals.get("limit", row.hdr_limit)
        changes["hdr_remaining"] = vals.get("remaining", row.hdr_remaining)
        changes["hdr_seen_at"] = now
        if "reset" in vals:
            reset_at = now + timedelta(seconds=vals["reset"])
            changes["hdr_reset_at"] = reset_at
            changes["period_end"] = reset_at
        else:
            changes["hdr_reset_at"] = None
    if isinstance(status, int) and not isinstance(status, bool) and 200 <= status < 300:
        changes["last_success_at"] = now
    return replace(row, **changes) if changes else row  # type: ignore[arg-type]


def reopens_on(row: QuotaRow, now: datetime, tz: str | None = None) -> date:
    zi = local_zoneinfo(tz)
    end = row.period_end if row.period_end is not None and row.period_end > now else next_local_month_start(now, tz)
    return end.astimezone(zi).date()


def success_this_period(row: QuotaRow) -> bool:
    return (
        row.last_success_at is not None
        and row.period_started_at is not None
        and row.last_success_at >= row.period_started_at
    )


def format_day(d: date) -> str:
    return f"{d:%B} {d.day}"


def notice_body(d: date) -> str:
    return (
        f"findajob has paused one of its job search services until {format_day(d)} "
        "so it isn't charged extra. Nothing for you to do."
    )


def paused_search_test_message(d: date) -> str:
    return (
        f"One of the job search services is paused until {format_day(d)} "
        "so it isn't charged extra. Nothing for you to do."
    )


def pause_notice_kwargs(d: date) -> dict[str, object]:
    return {
        "title": NOTICE_TITLE,
        "body": notice_body(d),
        "priority": "default",
        "tags": None,
        "kind": "rapidapi_quota_paused",
        "cta_url": None,
    }


# --- the gate -----------------------------------------------------------------------------------

_DB_TIMEOUT_S: float = 10.0

# Run state: how many search rows still lack a description, what was refused, what faulted. It
# lives in this process and resets per run (``reset_run_state``). One lock guards all of it.
_state_lock = threading.Lock()
_owed: int = 0
_refusals: dict[str, int] = {}
_faults: int = 0
_last_reopens: date | None = None
_last_unfilled: int = 0
_fault_phases_logged: set[str] = set()


def _db_path() -> Path:
    return Path(BASE) / "data" / "pipeline.db"


def _now() -> datetime:
    return datetime.now(UTC)


def _send_pause_notice(reopens: date) -> None:
    from findajob.notifications import ntfy

    ntfy.send(**pause_notice_kwargs(reopens))


def add_owed_descriptions(count: int) -> None:
    """Note search rows that still need a description fetch; a negative count is ignored."""
    global _owed
    if count <= 0:
        return
    with _state_lock:
        _owed += count


def owed_descriptions() -> int:
    with _state_lock:
        return _owed


def reset_run_state() -> None:
    global _owed, _faults, _last_reopens, _last_unfilled
    with _state_lock:
        _owed = 0
        _faults = 0
        _last_reopens = None
        _last_unfilled = 0
        _refusals.clear()
        _fault_phases_logged.clear()


def _log_fault(phase: str, exc: BaseException, host: str | None, purpose: str | None) -> None:
    """Count a gate fault; log it the first time its phase fails in this process."""
    global _faults
    with _state_lock:
        _faults += 1
        first = phase not in _fault_phases_logged
        _fault_phases_logged.add(phase)
    if first:
        # Called from except handlers on paths that must still return or refuse; a log failure must not escape.
        with contextlib.suppress(Exception):
            log_event("rapidapi_quota_guard_fault", phase=phase, reason=type(exc).__name__, host=host, purpose=purpose)


@contextlib.contextmanager
def _write_txn() -> Iterator[Any]:
    """One write transaction on the pipeline database: commit on success, roll back on any failure."""
    conn = open_quota_db(_db_path(), _DB_TIMEOUT_S)
    try:
        begin_write(conn)
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            # The transaction may not be open (a lock timeout fails before it starts).
            with contextlib.suppress(Exception):
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


@dataclass(frozen=True)
class _Reservation:
    decision: Decision
    row: QuotaRow
    first_trip: bool
    warned: bool


def _reserve(
    host: str, fp: str, settings: GuardSettings, purpose: str, need: int, retry: bool, now: datetime
) -> _Reservation:
    with _write_txn() as conn:
        row = roll_period(load_row(conn, host, fp), now)
        decision = decide(row, settings, need, now)
        first_trip = False
        warned = False
        if decision.fits:
            remaining = None if row.hdr_remaining is None else max(row.hdr_remaining - 1, 0)
            row = replace(row, period_count=row.period_count + 1, hdr_remaining=remaining)
            used, limit = used_this_period(row, settings, now)
            if settings.plan_bills_overage and row.warned_at is None and used * 100 >= limit * WARNING_PERCENT:
                row = replace(row, warned_at=now)
                warned = True
        else:
            unfilled = row.period_unfilled + (1 if purpose == "linkedin_get" and not retry else 0)
            first_trip = row.paused_announced_at is None
            row = replace(
                row,
                period_refused=row.period_refused + 1,
                period_unfilled=unfilled,
                paused_announced_at=now if first_trip else row.paused_announced_at,
            )
        save_row(conn, row)
    return _Reservation(decision, row, first_trip, warned)


def _count_refusal(purpose: str, reopens: date | None, unfilled: int | None) -> None:
    global _last_reopens, _last_unfilled
    with _state_lock:
        _refusals[purpose] = _refusals.get(purpose, 0) + 1
        if reopens is not None:
            _last_reopens = reopens
        if unfilled is not None:
            _last_unfilled = unfilled


def _pay_off_owed() -> None:
    global _owed
    with _state_lock:
        _owed = max(_owed - 1, 0)


def rapidapi_get(
    url: str,
    *,
    api_key: str,
    params: Mapping[str, str],
    timeout: float,
    purpose: Purpose,
    retry: bool = False,
) -> requests.Response:
    """Send one RapidAPI GET through the quota guard.

    Reserves the request in one write transaction first, so a retry or a parallel caller cannot
    pass the cap, then sends, then folds the response headers into the stored row. Raises
    ``RapidAPIQuotaPaused`` for a refused request; ``requests`` exceptions propagate unchanged.
    """
    host = urlsplit(url).hostname or ""
    fp = key_fingerprint(api_key)
    settings = load_settings()
    need = need_for(purpose, owed_descriptions())
    now = _now()

    reservation: _Reservation | None = None
    try:
        reservation = _reserve(host, fp, settings, purpose, need, retry, now)
    except Exception as exc:
        _log_fault("reserve", exc, host, purpose)
        if settings.guard_on and settings.plan_bills_overage:
            # Fail closed for this one request; a guard that cannot count must not guess.
            _count_refusal(purpose, None, None)
            raise RapidAPIQuotaPaused(host=host, purpose=purpose, reopens_on=None, success_this_period=False) from exc

    if reservation is not None and not reservation.decision.fits:
        decision, row = reservation.decision, reservation.row
        reopens = reopens_on(row, now)
        _count_refusal(purpose, reopens, row.period_unfilled)
        if reservation.first_trip:
            fields: dict[str, Any] = {
                "host": host,
                "purpose": purpose,
                "rule": decision.rule,
                "limit": decision.limit,
                "reopens_on": reopens.isoformat(),
                "linkedin_rows_without_description": row.period_unfilled,
            }
            if decision.rule == "headers":
                fields["remaining"] = decision.remaining
            else:
                fields["count"] = decision.count
            # Best-effort: a log write failure must not turn the refusal into an OSError or skip the notice.
            with contextlib.suppress(Exception):
                log_event("rapidapi_quota_guard_tripped", **fields)
            try:
                _send_pause_notice(reopens)
            except Exception as exc:
                _log_fault("notice", exc, host, purpose)
        raise RapidAPIQuotaPaused(
            host=host, purpose=purpose, reopens_on=reopens, success_this_period=success_this_period(row)
        )

    if reservation is not None and reservation.warned:
        # Best-effort: a log write failure must not lose a response the request already paid for.
        with contextlib.suppress(Exception):
            log_event("rapidapi_quota_warning", **_usage_fields(reservation.row, settings, now))
    if purpose == "linkedin_get" and not retry:
        _pay_off_owed()

    headers = {"x-rapidapi-host": host, "x-rapidapi-key": api_key, "Content-Type": "application/json"}
    response = requests.get(url, headers=headers, params=dict(params), timeout=timeout)

    try:
        with _write_txn() as conn:
            row = load_row(conn, host, fp)
            save_row(conn, apply_response(row, response.headers, response.status_code, _now()))
    except Exception as exc:
        _log_fault("record", exc, host, purpose)
    return response


# --- the per-run summary ------------------------------------------------------------------------


def emit_run_summary() -> None:
    """Log what the guard refused this run and, once per local day, each row's usage. Never raises."""
    try:
        _log_refused()
        _log_usage()
    except Exception as exc:
        with contextlib.suppress(Exception):
            _log_fault("summary", exc, None, None)


def _log_refused() -> None:
    with _state_lock:
        by_purpose = dict(_refusals)
        faults = _faults
        reopens = _last_reopens
        unfilled = _last_unfilled
    if not by_purpose:
        return
    log_event(
        "rapidapi_quota_refused",
        count=sum(by_purpose.values()),
        by_purpose=by_purpose,
        faults=faults,
        reopens_on=reopens.isoformat() if reopens is not None else None,
        linkedin_rows_without_description=unfilled,
    )


def _usage_fields(row: QuotaRow, settings: GuardSettings, now: datetime) -> dict[str, Any]:
    """Fields of the usage and warning events: this instance's count, plus what the last headers say."""
    fields: dict[str, Any] = {
        "host": row.host,
        "period": reopens_on(row, now).isoformat(),
        "count": row.period_count,
        "plan_bills_overage": settings.plan_bills_overage,
    }
    if row.hdr_limit is not None:
        fields["limit"] = row.hdr_limit
    if row.hdr_remaining is not None and headers_fresh(row, now):
        fields["remaining"] = row.hdr_remaining
    if row.hdr_reset_at is not None:
        fields["reset_at"] = row.hdr_reset_at.isoformat()
    return fields


def _log_usage() -> None:
    from findajob.fetchers.adapters._keys import resolve_rapidapi_key

    key = resolve_rapidapi_key("RAPIDAPI_KEY", "JOBS_API14_KEY")
    if not key:
        return
    fp = key_fingerprint(key)
    settings = load_settings()
    now = _now()
    today = today_local(now=now).isoformat()
    pending: list[dict[str, Any]] = []
    with _write_txn() as conn:
        for stored in rows_for_key(conn, fp):
            if stored.usage_logged_on == today:
                continue
            row = roll_period(stored, now)
            pending.append(_usage_fields(row, settings, now))
            save_row(conn, replace(stored, usage_logged_on=today))
    for fields in pending:
        log_event("rapidapi_quota_usage", **fields)
