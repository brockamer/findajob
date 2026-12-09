"""The RapidAPI quota gate (#1094): reserve before sending, record after, owed count, notice, events."""

from __future__ import annotations

import contextlib
import threading
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest
import requests

from findajob.fetchers import rapidapi_quota
from findajob.fetchers.rapidapi_quota import (
    JOBS_API14_HOST,
    RapidAPIQuotaPaused,
    add_owed_descriptions,
    emit_run_summary,
    key_fingerprint,
    owed_descriptions,
    rapidapi_get,
    reset_run_state,
)
from findajob.fetchers.rapidapi_quota_store import QuotaRow, begin_write, load_row, open_quota_db, save_row
from findajob.timeutil import local_zoneinfo

URL = "https://jobs-api14.p.rapidapi.com/v2/linkedin/search"
_REAL_SEND_PAUSE_NOTICE = rapidapi_quota._send_pause_notice  # captured before conftest patches it per test
NOW = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)

_SETTING_ENV = (
    "FINDAJOB_RAPIDAPI_GUARD",
    "FINDAJOB_RAPIDAPI_PLAN_BILLS_OVERAGE",
    "FINDAJOB_RAPIDAPI_FLOOR_PERCENT",
    "FINDAJOB_RAPIDAPI_MONTHLY_LIMIT",
)


def _response(status: int = 200, headers: dict[str, str] | None = None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status
    resp.headers = {} if headers is None else headers
    return resp


@pytest.fixture(autouse=True)
def _defaults(monkeypatch):
    for name in _SETTING_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TZ", "America/New_York")
    rapidapi_quota._INVALID_LOGGED.clear()


@pytest.fixture
def clock(monkeypatch) -> dict[str, datetime]:
    state = {"now": NOW}
    monkeypatch.setattr(rapidapi_quota, "_now", lambda: state["now"])
    return state


@pytest.fixture
def events(monkeypatch) -> list[tuple[str, dict[str, Any]]]:
    captured: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(rapidapi_quota, "log_event", lambda name, **fields: captured.append((name, fields)))
    return captured


@pytest.fixture
def get_mock(monkeypatch, clock) -> MagicMock:
    mock = MagicMock(return_value=_response())
    monkeypatch.setattr("findajob.fetchers.rapidapi_quota.requests.get", mock)
    return mock


@pytest.fixture
def seed(clock):
    def _seed(key: str = "test-key", **fields: Any) -> QuotaRow:
        fields.setdefault("period_started_at", NOW - timedelta(days=9))
        fields.setdefault("period_end", rapidapi_quota.next_local_month_start(NOW))
        row = QuotaRow(JOBS_API14_HOST, key_fingerprint(key), **fields)
        conn = open_quota_db(rapidapi_quota._db_path(), 5.0)
        try:
            save_row(conn, row)
        finally:
            conn.close()
        return row

    return _seed


def stored(key: str = "test-key") -> QuotaRow:
    conn = open_quota_db(rapidapi_quota._db_path(), 5.0)
    try:
        return load_row(conn, JOBS_API14_HOST, key_fingerprint(key))
    finally:
        conn.close()


def go(purpose: str = "live_test", *, key: str = "test-key", retry: bool = False):
    return rapidapi_get(URL, api_key=key, params={"q": "x"}, timeout=5, purpose=purpose, retry=retry)  # type: ignore[arg-type]


def names(events: list[tuple[str, dict[str, Any]]], name: str) -> list[dict[str, Any]]:
    return [f for e, f in events if e == name]


# --- reserve before send ------------------------------------------------------------------------


def test_refusal_sends_nothing_and_raises_paused(seed, get_mock, events):
    seed(period_count=142)  # cap 142 under defaults
    with pytest.raises(RapidAPIQuotaPaused) as exc:
        rapidapi_get(URL, api_key="test-key", params={}, timeout=5, purpose="live_test")
    assert get_mock.call_count == 0
    assert exc.value.reopens_on is not None and exc.value.success_this_period is False
    assert stored().period_refused == 1


def test_two_connections_cannot_both_pass_cap(seed, get_mock, events):
    seed(period_count=140)  # exactly 2 slots
    sent: list[int] = []
    get_mock.side_effect = lambda *a, **k: (sent.append(1), _response())[1]

    def worker():
        for _ in range(3):
            with contextlib.suppress(RapidAPIQuotaPaused):
                rapidapi_get(URL, api_key="test-key", params={}, timeout=5, purpose="live_test")

    threads = [threading.Thread(target=worker) for _ in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(sent) == 2
    assert stored().period_count == 142
    # A loser that was refused by a fault, not by the cap, would also leave two sends.
    assert names(events, "rapidapi_quota_guard_fault") == []


def test_locked_db_fails_closed(seed, get_mock, events, monkeypatch):
    seed()
    monkeypatch.setattr(rapidapi_quota, "_DB_TIMEOUT_S", 0.05)
    holder = open_quota_db(rapidapi_quota._db_path(), 1.0)
    begin_write(holder)
    with pytest.raises(RapidAPIQuotaPaused) as exc:
        rapidapi_get(URL, api_key="test-key", params={}, timeout=5, purpose="linkedin_get")
    holder.rollback()
    holder.close()
    assert exc.value.reopens_on is None and get_mock.call_count == 0
    fault = [f for e, f in events if e == "rapidapi_quota_guard_fault"]
    assert fault and fault[0]["phase"] == "reserve" and not {"error", "exception", "failed"} & set(fault[0])


def test_fit_counts_and_records_headers(seed, get_mock):
    seed()
    get_mock.return_value = _response(
        200,
        {
            "x-ratelimit-requests-limit": "150",
            "x-ratelimit-requests-remaining": "40",
            "x-ratelimit-requests-reset": "86400",
        },
    )
    rapidapi_get(URL, api_key="test-key", params={"q": "x"}, timeout=5, purpose="live_test")
    row = stored()
    assert row.period_count == 1
    assert row.hdr_limit == 150 and row.hdr_remaining == 40
    assert row.hdr_reset_at is not None and row.period_end == row.hdr_reset_at
    assert row.last_success_at == NOW
    args, kwargs = get_mock.call_args
    assert args == (URL,)
    assert kwargs["headers"]["x-rapidapi-key"] == "test-key"
    assert kwargs["headers"]["x-rapidapi-host"] == JOBS_API14_HOST
    assert kwargs["headers"]["Content-Type"] == "application/json"
    assert kwargs["params"] == {"q": "x"} and kwargs["timeout"] == 5


def test_reservation_lowers_remaining_until_next_response(seed, get_mock):
    seed(
        hdr_limit=150,
        hdr_remaining=40,
        hdr_seen_at=NOW - timedelta(hours=1),
        hdr_reset_at=NOW + timedelta(days=3),
        period_end=NOW + timedelta(days=3),
    )
    get_mock.side_effect = requests.ConnectionError("boom")
    with pytest.raises(requests.ConnectionError):
        go()
    row = stored()
    assert row.hdr_remaining == 39 and row.period_count == 1


def test_retry_is_a_second_reservation(seed, get_mock):
    seed()
    go("linkedin_get")
    go("linkedin_get", retry=True)
    assert stored().period_count == 2 and get_mock.call_count == 2


def test_401_without_headers_keeps_good_snapshot(seed, get_mock):
    ok = NOW - timedelta(hours=2)
    reset = NOW + timedelta(days=3)
    seed(
        hdr_limit=150,
        hdr_remaining=40,
        hdr_seen_at=NOW - timedelta(hours=1),
        hdr_reset_at=reset,
        period_end=reset,
        last_success_at=ok,
    )
    get_mock.return_value = _response(401, {})
    assert go().status_code == 401
    row = stored()
    # The reservation took one off the remaining count; the headerless 401 changed nothing else.
    assert (row.hdr_limit, row.hdr_remaining, row.hdr_reset_at, row.last_success_at) == (150, 39, reset, ok)


def test_missing_db_file_fails_closed_without_creating_it(monkeypatch, tmp_path, get_mock, events):
    missing = tmp_path / "nope.db"
    monkeypatch.setattr(rapidapi_quota, "_db_path", lambda: missing)
    with pytest.raises(RapidAPIQuotaPaused) as exc:
        go()
    assert exc.value.reopens_on is None
    assert get_mock.call_count == 0
    assert not missing.exists()


@pytest.mark.parametrize(
    "env",
    [("FINDAJOB_RAPIDAPI_GUARD", "off"), ("FINDAJOB_RAPIDAPI_PLAN_BILLS_OVERAGE", "no")],
)
def test_guard_off_still_sends_on_fault(env, monkeypatch, tmp_path, get_mock, events):
    monkeypatch.setenv(*env)
    monkeypatch.setattr(rapidapi_quota, "_db_path", lambda: tmp_path / "nope.db")
    resp = go()
    assert resp is get_mock.return_value and get_mock.call_count == 1
    assert {f["phase"] for f in names(events, "rapidapi_quota_guard_fault")} >= {"reserve"}


def test_record_failure_returns_response(seed, get_mock, events, monkeypatch):
    seed()
    real = rapidapi_quota.save_row
    calls: list[int] = []

    def flaky(conn, row):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("disk")
        real(conn, row)

    monkeypatch.setattr(rapidapi_quota, "save_row", flaky)
    assert go() is get_mock.return_value
    faults = names(events, "rapidapi_quota_guard_fault")
    assert [f["phase"] for f in faults] == ["record"]
    assert faults[0]["reason"] == "RuntimeError"
    assert stored().period_count == 1  # the reservation stood


def test_new_key_is_not_paused_by_old_key(seed, get_mock):
    seed("old-key", period_count=142)
    with pytest.raises(RapidAPIQuotaPaused):
        go(key="old-key")
    go(key="new-key")
    assert get_mock.call_count == 1
    assert stored("new-key").period_count == 1


# --- owed descriptions --------------------------------------------------------------------------


def test_owed_count_rules(seed, get_mock):
    seed()
    add_owed_descriptions(10)
    go("linkedin_get")
    assert owed_descriptions() == 9
    go("linkedin_get", retry=True)
    assert owed_descriptions() == 9
    seed(period_count=142)
    with pytest.raises(RapidAPIQuotaPaused):
        go("linkedin_get")
    assert owed_descriptions() == 9
    add_owed_descriptions(-5)
    assert owed_descriptions() == 9
    seed()
    for _ in range(10):
        go("linkedin_get")
    assert owed_descriptions() == 0
    reset_run_state()
    assert owed_descriptions() == 0
    add_owed_descriptions(3)
    reset_run_state()
    assert owed_descriptions() == 0


def test_search_refused_when_owed_leaves_no_room(seed, get_mock):
    seed(period_count=120)
    add_owed_descriptions(11)  # need 1 + 10 + 11 = 22
    go("linkedin_search")  # 120 + 22 == 142 fits
    assert get_mock.call_count == 1
    seed(period_count=120)
    add_owed_descriptions(1)  # owed 12 now, need 23
    with pytest.raises(RapidAPIQuotaPaused):
        go("linkedin_search")
    assert get_mock.call_count == 1


# --- trip, notice, success flag -----------------------------------------------------------------


def test_first_refusal_trips_once_and_sends_one_notice(seed, get_mock, events, rapidapi_quota_notices):
    seed(period_count=142)
    for _ in range(2):
        with pytest.raises(RapidAPIQuotaPaused):
            go("linkedin_get")
    tripped = names(events, "rapidapi_quota_guard_tripped")
    reopen = rapidapi_quota.next_local_month_start(NOW).astimezone(local_zoneinfo()).date()
    assert len(tripped) == 1
    assert rapidapi_quota_notices == [reopen]
    assert set(tripped[0]) == {
        "host",
        "purpose",
        "rule",
        "count",
        "limit",
        "reopens_on",
        "linkedin_rows_without_description",
    }
    assert tripped[0]["reopens_on"] == reopen.isoformat()
    assert tripped[0]["rule"] == "counter" and tripped[0]["linkedin_rows_without_description"] == 1
    assert stored().period_unfilled == 2


def test_header_rule_trip_carries_remaining(seed, get_mock, events):
    seed(
        hdr_limit=150,
        hdr_remaining=5,
        hdr_seen_at=NOW - timedelta(hours=1),
        hdr_reset_at=NOW + timedelta(days=3),
        period_end=NOW + timedelta(days=3),
    )
    with pytest.raises(RapidAPIQuotaPaused):
        go()
    fields = names(events, "rapidapi_quota_guard_tripped")[0]
    assert fields["rule"] == "headers" and fields["remaining"] == 5 and "count" not in fields


def test_notice_failure_logs_fault_and_still_refuses(seed, get_mock, events, monkeypatch):
    def boom(reopens: date) -> None:
        raise OSError("down")

    monkeypatch.setattr(rapidapi_quota, "_send_pause_notice", boom)
    seed(period_count=142)
    with pytest.raises(RapidAPIQuotaPaused):
        go()
    assert [f["phase"] for f in names(events, "rapidapi_quota_guard_fault")] == ["notice"]


def test_first_refusal_delivers_the_real_notice_once(seed, get_mock, monkeypatch):
    """The conftest patch hides the delivery path; this one test runs it through ntfy.send."""
    from findajob.notifications import ntfy

    monkeypatch.setattr(rapidapi_quota, "_send_pause_notice", _REAL_SEND_PAUSE_NOTICE)
    monkeypatch.setenv("NTFY_TOPIC", "test-topic")
    monkeypatch.setattr(ntfy, "load_env", lambda: {})
    ntfy._runtime.cache_clear()
    posts: list[tuple[str, dict[str, bytes], bytes]] = []
    stored_rows: list[dict[str, Any]] = []

    def _post(url, *, body, headers):
        posts.append((url, headers, body))
        return MagicMock(status_code=200)

    monkeypatch.setattr(ntfy, "_post", _post)
    monkeypatch.setattr(ntfy, "_persist_notification", lambda **kw: stored_rows.append(kw))
    try:
        seed(period_count=142, period_end=datetime(2027, 1, 3, 15, 0, tzinfo=UTC))
        for _ in range(2):
            with pytest.raises(RapidAPIQuotaPaused):
                go("linkedin_get")
    finally:
        ntfy._runtime.cache_clear()

    assert len(posts) == 1
    _, headers, body = posts[0]
    assert headers["Title"] == b"A job search service is paused"
    assert (
        body.decode()
        == "findajob has paused one of its job search services until January 3 so it isn't charged extra. "
        "Nothing for you to do."
    )
    assert [r["kind"] for r in stored_rows] == ["rapidapi_quota_paused"]
    assert get_mock.call_count == 0


def test_trip_log_failure_still_refuses_and_sends_notice(seed, get_mock, monkeypatch, rapidapi_quota_notices):
    def boom(name: str, **fields: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(rapidapi_quota, "log_event", boom)
    seed(period_count=142)
    with pytest.raises(RapidAPIQuotaPaused) as exc:
        go()
    assert exc.value.reopens_on is not None
    assert get_mock.call_count == 0
    assert len(rapidapi_quota_notices) == 1


def test_notice_again_next_period(seed, get_mock, clock, rapidapi_quota_notices):
    seed()
    add_owed_descriptions(200)  # a search needs 211, which never fits
    with pytest.raises(RapidAPIQuotaPaused):
        go("linkedin_search")
    first_end = stored().period_end
    assert first_end is not None
    clock["now"] = first_end + timedelta(days=1)
    with pytest.raises(RapidAPIQuotaPaused):
        go("linkedin_search")
    assert len(rapidapi_quota_notices) == 2
    assert rapidapi_quota_notices[1] > rapidapi_quota_notices[0]


def test_paused_reports_success_this_period(seed, get_mock):
    seed(period_count=141)
    go()  # fits, 200
    with pytest.raises(RapidAPIQuotaPaused) as exc:
        go()
    assert exc.value.success_this_period is True


# --- warning ------------------------------------------------------------------------------------


def test_warning_once_per_period_only_when_overage_billed(seed, get_mock, events, monkeypatch):
    seed(period_count=118)
    for _ in range(4):  # 119, 120 (80% of 150), 121, 122
        go()
    warned = names(events, "rapidapi_quota_warning")
    assert len(warned) == 1 and warned[0]["count"] == 120
    assert stored().warned_at is not None

    events.clear()
    monkeypatch.setenv("FINDAJOB_RAPIDAPI_PLAN_BILLS_OVERAGE", "no")
    seed(period_count=118)
    for _ in range(4):
        go()
    assert names(events, "rapidapi_quota_warning") == []


def test_warning_log_failure_still_returns_response(seed, get_mock, monkeypatch):
    def boom(name: str, **fields: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(rapidapi_quota, "log_event", boom)
    seed(period_count=119)
    response = go()  # count 120 crosses 80% of 150
    assert response.status_code == 200
    assert get_mock.call_count == 1
    assert stored().warned_at is not None


# --- run summary --------------------------------------------------------------------------------


def test_emit_run_summary(seed, get_mock, events, clock, monkeypatch):
    monkeypatch.setenv("RAPIDAPI_KEY", "test-key")
    monkeypatch.delenv("JOBS_API14_KEY", raising=False)
    seed(period_count=3)
    emit_run_summary()
    usage = names(events, "rapidapi_quota_usage")
    assert len(usage) == 1
    assert usage[0]["host"] == JOBS_API14_HOST and usage[0]["count"] == 3
    assert usage[0]["plan_bills_overage"] is True
    assert "remaining" not in usage[0] and "limit" not in usage[0] and "reset_at" not in usage[0]
    period_end = rapidapi_quota.next_local_month_start(NOW)
    assert usage[0]["period"] == period_end.astimezone(local_zoneinfo()).date().isoformat()
    assert names(events, "rapidapi_quota_refused") == []

    emit_run_summary()  # same local day: nothing more
    assert len(names(events, "rapidapi_quota_usage")) == 1

    clock["now"] = NOW + timedelta(days=1)
    emit_run_summary()
    assert len(names(events, "rapidapi_quota_usage")) == 2


def test_emit_run_summary_reports_known_limit_and_remaining(seed, events, monkeypatch):
    monkeypatch.setenv("RAPIDAPI_KEY", "test-key")
    reset = NOW + timedelta(days=3)
    seed(hdr_limit=150, hdr_remaining=40, hdr_seen_at=NOW, hdr_reset_at=reset, period_end=reset)
    emit_run_summary()
    usage = names(events, "rapidapi_quota_usage")[0]
    assert usage["limit"] == 150 and usage["remaining"] == 40 and usage["count"] == 0
    assert usage["reset_at"] == reset.isoformat()


def test_warning_and_usage_events_share_one_field_set(seed, get_mock, events, monkeypatch):
    monkeypatch.setenv("RAPIDAPI_KEY", "test-key")
    seed(period_count=119)
    get_mock.return_value = _response(
        200,
        {
            "x-ratelimit-requests-limit": "150",
            "x-ratelimit-requests-remaining": "40",
            "x-ratelimit-requests-reset": "86400",
        },
    )
    go()  # count 120 crosses 80%; no snapshot yet, so the warning has no remaining
    go()  # second call now sees fresh headers, no second warning
    emit_run_summary()
    warned = names(events, "rapidapi_quota_warning")
    usage = names(events, "rapidapi_quota_usage")
    assert len(warned) == 1 and len(usage) == 1
    assert warned[0]["count"] == 120
    assert set(warned[0]) <= set(usage[0]) and {"host", "period", "count", "plan_bills_overage"} <= set(warned[0])

    # Same row state, same key set.
    events.clear()
    reset_run_state()
    seed(
        period_count=125,
        hdr_limit=150,
        hdr_remaining=25,
        hdr_seen_at=NOW,
        hdr_reset_at=NOW + timedelta(days=3),
        period_end=NOW + timedelta(days=3),
    )
    go()  # 126; warned_at was cleared by the reseed, so this warns
    row = stored()
    seed(**{f: getattr(row, f) for f in row.__dataclass_fields__ if f not in ("host", "key_fp", "usage_logged_on")})
    emit_run_summary()
    assert set(names(events, "rapidapi_quota_warning")[0]) == set(names(events, "rapidapi_quota_usage")[0])


def test_emit_run_summary_reports_refusals(seed, get_mock, events, monkeypatch):
    monkeypatch.setenv("RAPIDAPI_KEY", "test-key")
    seed(period_count=142)
    for purpose in ("linkedin_get", "linkedin_get", "bing_get"):
        with pytest.raises(RapidAPIQuotaPaused):
            go(purpose)
    emit_run_summary()
    refused = names(events, "rapidapi_quota_refused")
    assert len(refused) == 1
    assert refused[0]["count"] == 3 and refused[0]["by_purpose"] == {"linkedin_get": 2, "bing_get": 1}
    assert refused[0]["faults"] == 0 and refused[0]["linkedin_rows_without_description"] == 2
    reset_run_state()
    events.clear()
    emit_run_summary()
    assert names(events, "rapidapi_quota_refused") == []


def test_emit_run_summary_never_raises(monkeypatch, tmp_path, events):
    monkeypatch.setenv("RAPIDAPI_KEY", "test-key")
    monkeypatch.setattr(rapidapi_quota, "_db_path", lambda: tmp_path / "nope.db")
    emit_run_summary()
    assert [f["phase"] for f in names(events, "rapidapi_quota_guard_fault")] == ["summary"]


# --- log hygiene --------------------------------------------------------------------------------


def test_fault_logged_once_per_phase_until_reset(monkeypatch, tmp_path, get_mock, events):
    monkeypatch.setenv("FINDAJOB_RAPIDAPI_GUARD", "off")
    monkeypatch.setattr(rapidapi_quota, "_db_path", lambda: tmp_path / "nope.db")
    go()
    go()
    assert [f["phase"] for f in names(events, "rapidapi_quota_guard_fault")] == ["reserve", "record"]
    reset_run_state()
    go()
    assert len(names(events, "rapidapi_quota_guard_fault")) == 4


def test_no_guard_event_looks_like_an_error_or_leaks_the_key(seed, get_mock, events, monkeypatch, tmp_path):
    monkeypatch.setenv("RAPIDAPI_KEY", "test-key")
    seed(period_count=118)
    for _ in range(4):
        go("linkedin_get")  # crosses the 80% warning
    seed(period_count=142)
    with pytest.raises(RapidAPIQuotaPaused):
        go("linkedin_get")  # trips
    emit_run_summary()  # usage + refused
    real = rapidapi_quota._db_path
    monkeypatch.setattr(rapidapi_quota, "_db_path", lambda: tmp_path / "nope.db")
    with pytest.raises(RapidAPIQuotaPaused):
        go()  # reserve fault
    monkeypatch.setattr(rapidapi_quota, "_db_path", real)
    assert {e for e, _ in events} >= {
        "rapidapi_quota_guard_tripped",
        "rapidapi_quota_warning",
        "rapidapi_quota_usage",
        "rapidapi_quota_refused",
        "rapidapi_quota_guard_fault",
    }
    for name, fields in events:
        assert "error" not in name
        assert not {"error", "exception", "failed"} & set(fields)
    logged = repr(events)
    assert "test-key" not in logged and key_fingerprint("test-key") not in logged


def test_record_path_survives_a_failing_log(seed, get_mock, monkeypatch):
    seed()
    real = rapidapi_quota.save_row
    calls: list[int] = []

    def flaky(conn, row):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("disk")
        real(conn, row)

    def broken_log(name, **fields):
        raise OSError("disk full")

    monkeypatch.setattr(rapidapi_quota, "save_row", flaky)
    monkeypatch.setattr(rapidapi_quota, "log_event", broken_log)
    assert go() is get_mock.return_value
