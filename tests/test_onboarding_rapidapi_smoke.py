"""Tests for findajob.onboarding.rapidapi_smoke (#689, #1094).

verify_rapidapi_key returns user-friendly error strings for every failure
mode, never raises, and sends through the RapidAPI quota gate. Tests stub
``requests.get`` at the gate so no real network calls happen.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest
import requests

from findajob.fetchers import rapidapi_quota
from findajob.fetchers.rapidapi_quota import JOBS_API14_HOST, key_fingerprint
from findajob.fetchers.rapidapi_quota_store import QuotaRow, open_quota_db, save_row
from findajob.onboarding.rapidapi_smoke import MSG_CHECK_FAILED, verify_rapidapi_key

GET = "findajob.fetchers.rapidapi_quota.requests.get"
NOW = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)

_SETTING_ENV = (
    "FINDAJOB_RAPIDAPI_GUARD",
    "FINDAJOB_RAPIDAPI_PLAN_BILLS_OVERAGE",
    "FINDAJOB_RAPIDAPI_FLOOR_PERCENT",
    "FINDAJOB_RAPIDAPI_MONTHLY_LIMIT",
)


@pytest.fixture(autouse=True)
def _gate_defaults(monkeypatch):
    for name in _SETTING_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TZ", "America/New_York")
    monkeypatch.setattr(rapidapi_quota, "_now", lambda: NOW)


def _response(status: int = 200, *, body: Any = None, text: str = "", json_error: bool = False) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status
    resp.headers = {}
    resp.text = text
    if json_error:
        resp.json.side_effect = ValueError("not json")
    else:
        resp.json.return_value = {"data": [], "meta": {}} if body is None else body
    return resp


def _seed(key: str, **fields: Any) -> None:
    fields.setdefault("period_started_at", NOW - timedelta(days=9))
    fields.setdefault("period_end", rapidapi_quota.next_local_month_start(NOW))
    conn = open_quota_db(rapidapi_quota._db_path(), 5.0)
    try:
        save_row(conn, QuotaRow(JOBS_API14_HOST, key_fingerprint(key), **fields))
    finally:
        conn.close()


def test_empty_key_returns_false_with_friendly_message() -> None:
    ok, err = verify_rapidapi_key("")
    assert ok is False
    assert err is not None
    assert "empty" in err.lower()


def test_whitespace_only_key_returns_false() -> None:
    ok, err = verify_rapidapi_key("   \t\n  ")
    assert ok is False
    assert err is not None


def test_successful_call_returns_true_none(monkeypatch) -> None:
    monkeypatch.setattr(GET, MagicMock(return_value=_response(200)))
    ok, err = verify_rapidapi_key("fake-rapidapi-key-good")
    assert ok is True
    assert err is None


def test_401_returns_user_friendly_unauthorized_message(monkeypatch) -> None:
    monkeypatch.setattr(GET, MagicMock(return_value=_response(401, text='{"error": "bad key"}')))
    ok, err = verify_rapidapi_key("fake-rapidapi-key-bad")
    assert ok is False
    assert err is not None
    assert "401" in err
    assert "developer/security" in err  # AC #2 — point user at key dashboard


def test_403_disambiguates_invalid_key_subscription_and_ip_block(monkeypatch) -> None:
    """#689 + #679: 403 from jobs-api14 has three causes (invalid key, no
    subscription, region/IP-block on Fly egress IPs). Message must surface
    all three so testers don't burn time chasing the wrong cause."""
    monkeypatch.setattr(GET, MagicMock(return_value=_response(403, text='{"message":"Forbidden"}')))
    ok, err = verify_rapidapi_key("fake-rapidapi-key-403")
    assert ok is False
    assert err is not None
    assert "403" in err
    # All three failure modes named:
    assert "developer/security" in err  # invalid-key path
    assert "jobs-api14" in err  # subscription path
    assert "Fly" in err or "egress" in err or "region" in err  # IP-block path (#679)
    # Body excerpt surfaced (parity with adapter's jobsapi_403 log event):
    assert "Forbidden" in err


def test_429_returns_rate_limit_message(monkeypatch) -> None:
    monkeypatch.setattr(GET, MagicMock(return_value=_response(429)))
    ok, err = verify_rapidapi_key("fake-rapidapi-key-throttled")
    assert ok is False
    assert err is not None
    assert "rate" in err.lower() or "429" in err


def test_500_returns_server_error_message(monkeypatch) -> None:
    monkeypatch.setattr(GET, MagicMock(return_value=_response(500, text="upstream down")))
    ok, err = verify_rapidapi_key("fake-rapidapi-key-good")
    assert ok is False
    assert err is not None
    assert "500" in err or "server" in err.lower()


def test_other_non_2xx_names_the_status(monkeypatch) -> None:
    monkeypatch.setattr(GET, MagicMock(return_value=_response(404, text="nope")))
    ok, err = verify_rapidapi_key("fake-rapidapi-key-good")
    assert ok is False
    assert err is not None
    assert "HTTP 404" in err
    assert "developer/security" in err


@pytest.mark.parametrize("error", [requests.ConnectionError("dns"), requests.Timeout("slow")])
def test_network_error_returns_network_message(monkeypatch, error) -> None:
    monkeypatch.setattr(GET, MagicMock(side_effect=error))
    ok, err = verify_rapidapi_key("fake-rapidapi-key-good")
    assert ok is False
    assert err is not None
    assert "RapidAPI" in err  # message references the service
    assert f"({type(error).__name__})" in err
    assert "dns" not in err and "slow" not in err  # the error's own text is never shown


def test_unexpected_exception_is_a_plain_check_failed(monkeypatch) -> None:
    monkeypatch.setattr(GET, MagicMock(side_effect=RuntimeError("secret-bits")))
    ok, err = verify_rapidapi_key("fake-rapidapi-key-good")
    assert ok is False
    assert err == MSG_CHECK_FAILED


def test_has_error_in_200_body_returns_false(monkeypatch) -> None:
    """jobs-api14 sometimes returns 200 with hasError=true for subscription
    problems — mirror the live_test branch."""
    monkeypatch.setattr(
        GET, MagicMock(return_value=_response(200, body={"hasError": True, "errors": ["not subscribed"]}))
    )
    ok, err = verify_rapidapi_key("fake-rapidapi-key-no-sub")
    assert ok is False
    assert err is not None
    assert "subscribe" in err.lower() or "error" in err.lower()


def test_non_json_response_returns_false(monkeypatch) -> None:
    """Server returned 200 but body is HTML or garbage."""
    monkeypatch.setattr(
        GET, MagicMock(return_value=_response(200, text="<html>upstream proxy error</html>", json_error=True))
    )
    ok, err = verify_rapidapi_key("fake-rapidapi-key-good")
    assert ok is False
    assert err is not None
    assert "non-JSON" in err or "JSON" in err


# --- the quota gate (#1094) ---------------------------------------------------------------------


def test_key_check_goes_through_gate_as_key_check(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []

    def spy(url: str, **kwargs: Any) -> MagicMock:
        seen.append({"url": url, **kwargs})
        return _response(200)

    monkeypatch.setattr(rapidapi_quota, "rapidapi_get", spy)
    assert verify_rapidapi_key("  fake-rapidapi-key-good  ") == (True, None)
    assert len(seen) == 1
    assert seen[0]["purpose"] == "key_check"
    assert seen[0]["api_key"] == "fake-rapidapi-key-good"
    assert seen[0]["timeout"] == 30


def test_paused_key_with_success_this_period_works(monkeypatch) -> None:
    key = "fake-rapidapi-key-good"
    _seed(key, period_count=149, last_success_at=NOW - timedelta(days=1))
    get = MagicMock(return_value=_response(200))
    monkeypatch.setattr(GET, get)
    assert verify_rapidapi_key(key) == (True, None)
    get.assert_not_called()


def test_paused_key_without_success_is_unchecked(monkeypatch) -> None:
    key = "fake-rapidapi-key-good"
    _seed(key, period_count=149)
    get = MagicMock(return_value=_response(200))
    monkeypatch.setattr(GET, get)
    assert verify_rapidapi_key(key) == (None, None)
    get.assert_not_called()


def test_gate_fault_is_unchecked(monkeypatch) -> None:
    def broken(*_a: Any, **_k: Any):
        raise OSError("db locked")

    monkeypatch.setattr(rapidapi_quota, "_reserve", broken)
    get = MagicMock(return_value=_response(200))
    monkeypatch.setattr(GET, get)
    assert verify_rapidapi_key("fake-rapidapi-key-good") == (None, None)
    get.assert_not_called()


def test_has_error_200_counts_as_success_for_a_later_pause(monkeypatch) -> None:
    """F3: a 200 that reports hasError fails the check but is still a success for the quota."""
    key = "fake-rapidapi-key-no-sub"
    _seed(key, period_count=141)
    get = MagicMock(return_value=_response(200, body={"hasError": True, "errors": ["not subscribed"]}))
    monkeypatch.setattr(GET, get)
    ok, err = verify_rapidapi_key(key)
    assert ok is False and err is not None
    assert get.call_count == 1

    # The 200 filled the period (141 -> 142), so the next check pauses; that 200 counts as this period's success.
    assert verify_rapidapi_key(key) == (True, None)
    assert get.call_count == 1
