"""Pure rules of the RapidAPI quota guard (#1094): settings, fits rule, period math, strings."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest

from findajob.fetchers import rapidapi_quota
from findajob.fetchers.rapidapi_quota import (
    NOTICE_TITLE,
    GuardSettings,
    apply_response,
    decide,
    floor_for,
    format_day,
    headers_fresh,
    key_fingerprint,
    known_limit,
    load_settings,
    need_for,
    next_local_month_start,
    notice_body,
    pause_notice_kwargs,
    paused_search_test_message,
    reopens_on,
    roll_period,
    success_this_period,
    used_this_period,
)
from findajob.fetchers.rapidapi_quota_store import QuotaRow

DEFAULT = GuardSettings(guard_on=True, plan_bills_overage=True, floor_percent=5, monthly_limit=None)
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
EMPTY = QuotaRow("jobs-api14.p.rapidapi.com", "fp")

_SETTING_ENV = (
    "FINDAJOB_RAPIDAPI_GUARD",
    "FINDAJOB_RAPIDAPI_PLAN_BILLS_OVERAGE",
    "FINDAJOB_RAPIDAPI_FLOOR_PERCENT",
    "FINDAJOB_RAPIDAPI_MONTHLY_LIMIT",
)


def _good_row() -> QuotaRow:
    return replace(
        EMPTY,
        hdr_limit=150,
        hdr_remaining=40,
        hdr_seen_at=NOW - timedelta(hours=1),
        hdr_reset_at=NOW + timedelta(days=3),
        period_end=NOW + timedelta(days=3),
    )


def test_floor_rounds_up():
    assert [floor_for(150, 5), floor_for(100, 5), floor_for(10, 5), floor_for(150, 0)] == [8, 5, 1, 0]


def test_counter_rule_boundary():
    ok = decide(replace(EMPTY, period_count=141), DEFAULT, 1, NOW, "UTC")
    no = decide(replace(EMPTY, period_count=142), DEFAULT, 1, NOW, "UTC")
    assert (ok.fits, ok.rule, ok.limit, ok.floor) == (True, "counter", 150, 8)
    assert no.fits is False


def test_header_rule_boundary():
    fresh = replace(EMPTY, hdr_limit=150, hdr_remaining=9, hdr_seen_at=NOW, hdr_reset_at=NOW + timedelta(days=5))
    assert decide(fresh, DEFAULT, 1, NOW, "UTC").fits is True
    assert decide(replace(fresh, hdr_remaining=8), DEFAULT, 1, NOW, "UTC").fits is False


def test_header_rule_decision_fields():
    fresh = replace(EMPTY, hdr_limit=150, hdr_remaining=9, hdr_seen_at=NOW, hdr_reset_at=NOW + timedelta(days=5))
    d = decide(replace(fresh, period_count=7), DEFAULT, 1, NOW, "UTC")
    assert (d.rule, d.limit, d.floor, d.remaining, d.count) == ("headers", 150, 8, 9, 7)


def test_need_for_searches_includes_page_rows_and_owed():
    assert [
        need_for("linkedin_search", 3),
        need_for("bing_search", 0),
        need_for("indeed_search", 5),
        need_for("linkedin_get", 5),
        need_for("live_test", 5),
        need_for("key_check", 5),
        need_for("bing_get", 9),
    ] == [14, 19, 6, 1, 1, 1, 1]


def test_need_for_ignores_negative_owed():
    assert need_for("linkedin_search", -4) == 11


def test_reopen_date_uses_stack_tz():
    row = replace(EMPTY, period_end=datetime(2027, 1, 1, 3, 0, tzinfo=UTC))
    assert reopens_on(row, NOW, "America/Los_Angeles") == date(2026, 12, 31)


def test_reopen_date_falls_back_to_next_month_when_period_end_passed():
    row = replace(EMPTY, period_end=NOW - timedelta(days=1))
    assert reopens_on(row, NOW, "UTC") == date(2027, 1, 1)
    assert reopens_on(EMPTY, NOW, "UTC") == date(2027, 1, 1)


def test_calendar_period_follows_stack_tz_not_utc():
    seen = datetime(2027, 1, 1, 4, 0, tzinfo=UTC)  # Dec 31 20:00 in LA
    row = replace(EMPTY, hdr_limit=150, hdr_remaining=50, hdr_seen_at=seen)
    assert headers_fresh(row, datetime(2027, 1, 1, 7, 30, tzinfo=UTC), "America/Los_Angeles") is True
    assert headers_fresh(row, datetime(2027, 1, 1, 8, 30, tzinfo=UTC), "America/Los_Angeles") is False


def test_approved_strings_verbatim():
    d = date(2027, 1, 3)
    assert NOTICE_TITLE == "A job search service is paused"
    assert notice_body(d) == (
        "findajob has paused one of its job search services until January 3 "
        "so it isn't charged extra. Nothing for you to do."
    )
    assert paused_search_test_message(d) == (
        "One of the job search services is paused until January 3 so it isn't charged extra. Nothing for you to do."
    )


def test_counter_uses_monthly_limit_setting():
    settings = replace(DEFAULT, monthly_limit=1000)
    ok = decide(replace(EMPTY, period_count=949), settings, 1, NOW, "UTC")
    no = decide(replace(EMPTY, period_count=950), settings, 1, NOW, "UTC")
    assert (ok.fits, ok.limit, ok.floor) == (True, 1000, 50)
    assert no.fits is False


def test_counter_prefers_last_header_limit_when_stale():
    stale = replace(EMPTY, hdr_limit=500, hdr_remaining=10, hdr_seen_at=NOW - timedelta(days=40))
    assert known_limit(stale, replace(DEFAULT, monthly_limit=1000)) == 500
    ok = decide(replace(stale, period_count=474), DEFAULT, 1, NOW, "UTC")
    no = decide(replace(stale, period_count=475), DEFAULT, 1, NOW, "UTC")
    assert (ok.rule, ok.fits, ok.limit, ok.floor) == ("counter", True, 500, 25)
    assert no.fits is False


def test_known_limit_order():
    assert known_limit(EMPTY, DEFAULT) == 150
    assert known_limit(EMPTY, replace(DEFAULT, monthly_limit=300)) == 300
    assert known_limit(replace(EMPTY, hdr_limit=10), replace(DEFAULT, monthly_limit=300)) == 10


def test_guard_off_always_fits():
    d = decide(replace(EMPTY, period_count=10_000), replace(DEFAULT, guard_on=False), 1, NOW, "UTC")
    assert (d.fits, d.rule) == (True, "off")


def test_no_overage_always_fits():
    d = decide(replace(EMPTY, period_count=10_000), replace(DEFAULT, plan_bills_overage=False), 1, NOW, "UTC")
    assert (d.fits, d.rule) == (True, "no_overage")


def test_headers_stale_after_reset_at():
    row = replace(EMPTY, hdr_limit=150, hdr_remaining=50, hdr_seen_at=NOW - timedelta(days=1), hdr_reset_at=NOW)
    assert headers_fresh(row, NOW - timedelta(seconds=1), "UTC") is True
    assert headers_fresh(row, NOW, "UTC") is False
    assert headers_fresh(replace(row, hdr_remaining=None), NOW - timedelta(seconds=1), "UTC") is False
    assert headers_fresh(replace(row, hdr_seen_at=None), NOW - timedelta(seconds=1), "UTC") is False


def test_roll_period_zeroes_count_only_at_period_end():
    end = NOW + timedelta(days=2)
    row = replace(
        EMPTY,
        period_started_at=NOW - timedelta(days=28),
        period_end=end,
        period_count=120,
        period_refused=3,
        period_unfilled=9,
        paused_announced_at=NOW - timedelta(days=1),
        warned_at=NOW - timedelta(days=2),
    )
    assert roll_period(row, NOW, "UTC") == row

    later = end + timedelta(minutes=1)
    rolled = roll_period(row, later, "UTC")
    assert rolled.period_started_at == later
    assert (rolled.period_count, rolled.period_refused, rolled.period_unfilled) == (0, 0, 0)
    assert rolled.paused_announced_at is None and rolled.warned_at is None
    assert rolled.period_end == datetime(2027, 1, 1, tzinfo=UTC)

    at_end = roll_period(row, end, "UTC")
    assert at_end.period_started_at == end and at_end.period_count == 0

    with_reset = replace(row, hdr_reset_at=later + timedelta(days=4))
    assert roll_period(with_reset, later, "UTC").period_end == later + timedelta(days=4)
    past_reset = replace(row, hdr_reset_at=later - timedelta(days=1))
    assert roll_period(past_reset, later, "UTC").period_end == datetime(2027, 1, 1, tzinfo=UTC)


def test_roll_period_starts_a_row_with_no_period():
    rolled = roll_period(EMPTY, NOW, "UTC")
    assert rolled.period_started_at == NOW
    assert rolled.period_end == datetime(2027, 1, 1, tzinfo=UTC)


def test_next_local_month_start_rolls_the_year():
    now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    assert next_local_month_start(now, "America/Los_Angeles") == datetime(2027, 1, 1, 8, 0, tzinfo=UTC)


def test_used_this_period():
    fresh = replace(EMPTY, hdr_limit=150, hdr_remaining=40, hdr_seen_at=NOW, hdr_reset_at=NOW + timedelta(days=5))
    assert used_this_period(replace(fresh, period_count=7), DEFAULT, NOW, "UTC") == (110, 150)
    assert used_this_period(replace(EMPTY, period_count=7), DEFAULT, NOW, "UTC") == (7, 150)


def test_apply_response_overwrites_snapshot():
    headers = {
        "X-RateLimit-Requests-Limit": "150",
        "x-ratelimit-requests-remaining": "40",
        "x-ratelimit-requests-reset": "86400",
    }
    row = apply_response(replace(EMPTY, hdr_limit=99, hdr_remaining=99), headers, 200, NOW)
    assert row.hdr_limit == 150
    assert row.hdr_remaining == 40
    assert row.hdr_reset_at == NOW + timedelta(days=1)
    assert row.period_end == row.hdr_reset_at
    assert row.hdr_seen_at == NOW


def test_apply_response_partial_headers_keep_previous_and_clear_reset():
    prev = replace(_good_row(), period_end=NOW + timedelta(days=9))
    row = apply_response(prev, {"x-ratelimit-requests-remaining": "12"}, None, NOW)
    assert (row.hdr_limit, row.hdr_remaining) == (150, 12)
    assert row.hdr_reset_at is None
    assert row.hdr_seen_at == NOW
    assert row.period_end == prev.period_end


def test_apply_response_accepts_int_values_but_not_bool():
    row = apply_response(EMPTY, {"x-ratelimit-requests-limit": 150, "x-ratelimit-requests-remaining": True}, None, NOW)
    assert (row.hdr_limit, row.hdr_remaining) == (150, None)


@pytest.mark.parametrize(
    "headers",
    [
        MagicMock(),
        {"x-ratelimit-requests-limit": "abc", "x-ratelimit-requests-remaining": "abc"},
        {"x-ratelimit-requests-limit": "-1", "x-ratelimit-requests-remaining": "-1"},
        {"x-ratelimit-requests-limit": "1.5", "x-ratelimit-requests-remaining": "1.5"},
        {"x-ratelimit-requests-limit": "١٢", "x-ratelimit-requests-remaining": "9" * 5000},
        {"x-ratelimit-requests-reset": "1767225600"},
        {"x-ratelimit-requests-reset": "86400"},  # reset alone, with no limit or remaining
        None,
        "x-ratelimit-requests-limit: 150",
    ],
)
def test_apply_response_ignores_junk(headers: Any):
    good = _good_row()
    assert apply_response(good, headers, None, NOW) == good


def test_junk_reset_does_not_block_valid_limit():
    row = apply_response(
        EMPTY,
        {
            "x-ratelimit-requests-limit": "150",
            "x-ratelimit-requests-remaining": "10",
            "x-ratelimit-requests-reset": "1767225600",
        },
        None,
        NOW,
    )
    assert (row.hdr_limit, row.hdr_remaining, row.hdr_reset_at) == (150, 10, None)


def test_401_without_headers_keeps_snapshot():
    good = _good_row()
    assert apply_response(good, {}, 401, NOW) == good


def test_2xx_sets_last_success_and_429_does_not():
    assert apply_response(EMPTY, {}, 200, NOW).last_success_at == NOW
    assert apply_response(EMPTY, {}, 299, NOW).last_success_at == NOW
    assert apply_response(EMPTY, {}, 429, NOW).last_success_at is None
    assert apply_response(EMPTY, {}, 300, NOW).last_success_at is None
    assert apply_response(EMPTY, {}, True, NOW).last_success_at is None
    assert apply_response(EMPTY, {}, MagicMock(), NOW) == EMPTY


def test_success_this_period():
    start = NOW - timedelta(days=3)
    row = replace(EMPTY, period_started_at=start, last_success_at=start)
    assert success_this_period(row) is True
    assert success_this_period(replace(row, last_success_at=start - timedelta(seconds=1))) is False
    assert success_this_period(replace(row, last_success_at=None)) is False
    assert success_this_period(replace(row, period_started_at=None)) is False


def test_format_day_has_no_zero_padding():
    assert format_day(date(2027, 1, 3)) == "January 3"
    assert format_day(date(2026, 12, 31)) == "December 31"


def test_pause_notice_kwargs():
    d = date(2027, 1, 3)
    assert pause_notice_kwargs(d) == {
        "title": NOTICE_TITLE,
        "body": notice_body(d),
        "priority": "default",
        "tags": None,
        "kind": "rapidapi_quota_paused",
        "cta_url": None,
    }


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, object]]]:
    for name in _SETTING_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(rapidapi_quota, "_INVALID_LOGGED", set())
    captured: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(rapidapi_quota, "log_event", lambda name, **kw: captured.append((name, kw)))
    return captured


def test_settings_defaults(events):
    assert load_settings() == DEFAULT
    assert events == []


def test_settings_valid_values(events, monkeypatch):
    monkeypatch.setenv("FINDAJOB_RAPIDAPI_GUARD", " OFF ")
    monkeypatch.setenv("FINDAJOB_RAPIDAPI_PLAN_BILLS_OVERAGE", "No")
    monkeypatch.setenv("FINDAJOB_RAPIDAPI_FLOOR_PERCENT", "0")
    monkeypatch.setenv("FINDAJOB_RAPIDAPI_MONTHLY_LIMIT", "1000")
    assert load_settings() == GuardSettings(
        guard_on=False, plan_bills_overage=False, floor_percent=0, monthly_limit=1000
    )
    assert events == []


def test_settings_unreadable_values_fall_back_and_log(events, monkeypatch):
    monkeypatch.setenv("FINDAJOB_RAPIDAPI_GUARD", "maybe")
    monkeypatch.setenv("FINDAJOB_RAPIDAPI_PLAN_BILLS_OVERAGE", "sometimes")
    monkeypatch.setenv("FINDAJOB_RAPIDAPI_FLOOR_PERCENT", "five")
    monkeypatch.setenv("FINDAJOB_RAPIDAPI_MONTHLY_LIMIT", "-3")
    assert load_settings() == DEFAULT
    assert sorted(kw["setting"] for name, kw in events if name == "rapidapi_quota_setting_invalid") == sorted(
        _SETTING_ENV
    )
    assert {name for name, _ in events} == {"rapidapi_quota_setting_invalid"}
    assert all(set(kw) == {"setting", "value"} for _, kw in events)

    # logged once per (setting, value), not once per call
    load_settings()
    assert len(events) == 4

    monkeypatch.setenv("FINDAJOB_RAPIDAPI_FLOOR_PERCENT", "101")
    assert load_settings().floor_percent == 5
    assert len(events) == 5

    monkeypatch.setenv("FINDAJOB_RAPIDAPI_MONTHLY_LIMIT", "0")
    assert load_settings().monthly_limit is None


def test_settings_invalid_logging_never_raises(monkeypatch):
    for name in _SETTING_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(rapidapi_quota, "_INVALID_LOGGED", set())

    def _boom(name, **kw):
        raise OSError("log write failed")

    monkeypatch.setattr(rapidapi_quota, "log_event", _boom)
    monkeypatch.setenv("FINDAJOB_RAPIDAPI_GUARD", "maybe")
    monkeypatch.setenv("FINDAJOB_RAPIDAPI_FLOOR_PERCENT", "five")
    assert load_settings() == DEFAULT


@pytest.mark.parametrize("value", ["0", "no", "false", "disabled", "of", "", "1"])
def test_only_off_turns_the_guard_off(events, monkeypatch, value):
    monkeypatch.setenv("FINDAJOB_RAPIDAPI_GUARD", value)
    assert load_settings().guard_on is True


def test_key_fingerprint_is_short_sha256_prefix():
    assert key_fingerprint("k") == hashlib.sha256(b"k").hexdigest()[:16]
    assert key_fingerprint("k") != "k"
