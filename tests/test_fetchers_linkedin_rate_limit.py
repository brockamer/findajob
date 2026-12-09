"""Tests for RapidAPI /v2/linkedin/get 429 handling (issue #223)."""

from unittest.mock import MagicMock

import pytest

from findajob import fetchers
from findajob.fetchers import (
    fetch_linkedin_job_data,
    get_linkedin_rate_limit_stats,
    reset_linkedin_rate_limit_stats,
)


@pytest.fixture(autouse=True)
def _fast_throttle(monkeypatch):
    """Zero out the inter-call sleep so the suite stays fast."""
    monkeypatch.setattr(fetchers, "_LINKEDIN_GET_THROTTLE_SEC", 0)


@pytest.fixture(autouse=True)
def _reset_stats():
    reset_linkedin_rate_limit_stats()
    yield
    reset_linkedin_rate_limit_stats()


@pytest.fixture(autouse=True)
def _api_key(monkeypatch):
    monkeypatch.setenv("RAPIDAPI_KEY", "test-key")


def _mock_ok(description="A real job description, long enough.", company="Acme"):
    r = MagicMock()
    r.status_code = 200
    r.json.return_value = {"data": {"description": description, "companyName": company}}
    r.raise_for_status.return_value = None
    return r


def _mock_429(retry_after="1"):
    r = MagicMock()
    r.status_code = 429
    r.headers = {"Retry-After": retry_after}
    r.json.return_value = {}
    return r


def test_200_success_no_rate_limit(monkeypatch):
    mock_get = MagicMock(return_value=_mock_ok())
    monkeypatch.setattr(fetchers, "time", MagicMock())  # silence any sleeps
    import requests as req

    monkeypatch.setattr(req, "get", mock_get)

    result = fetch_linkedin_job_data("abc123")

    assert result["description"]
    assert result["company"] == "Acme"
    assert mock_get.call_count == 1
    assert get_linkedin_rate_limit_stats() == {"count": 0, "total_wait": 0}


def test_429_then_success_increments_counter_and_retries(monkeypatch):
    sleeps: list[int] = []
    mock_time = MagicMock()
    mock_time.sleep = lambda s: sleeps.append(s)
    monkeypatch.setattr(fetchers, "time", mock_time)

    import requests as req

    mock_get = MagicMock(side_effect=[_mock_429(retry_after="3"), _mock_ok()])
    monkeypatch.setattr(req, "get", mock_get)

    result = fetch_linkedin_job_data("abc123")

    assert result["description"]
    assert mock_get.call_count == 2
    stats = get_linkedin_rate_limit_stats()
    assert stats["count"] == 1
    assert stats["total_wait"] == 3
    assert 3 in sleeps


def test_429_retry_after_clamped_to_60(monkeypatch):
    sleeps: list[int] = []
    mock_time = MagicMock()
    mock_time.sleep = lambda s: sleeps.append(s)
    monkeypatch.setattr(fetchers, "time", mock_time)

    import requests as req

    mock_get = MagicMock(side_effect=[_mock_429(retry_after="9999"), _mock_ok()])
    monkeypatch.setattr(req, "get", mock_get)

    fetch_linkedin_job_data("abc123")

    stats = get_linkedin_rate_limit_stats()
    assert stats["total_wait"] == 60
    assert 60 in sleeps


def test_429_twice_returns_no_description(monkeypatch):
    """Second 429 falls through raise_for_status → logged as linkedin_get_error."""
    mock_time = MagicMock()
    monkeypatch.setattr(fetchers, "time", mock_time)

    import requests as req

    second = _mock_429()
    second.raise_for_status.side_effect = Exception("429")
    mock_get = MagicMock(side_effect=[_mock_429(), second])
    monkeypatch.setattr(req, "get", mock_get)

    result = fetch_linkedin_job_data("abc123")

    assert result == {"description": None, "company": None, "title": None}
    stats = get_linkedin_rate_limit_stats()
    # First 429 incremented the counter; second one bubbles into except.
    assert stats["count"] == 1


def test_counter_reset(monkeypatch):
    mock_time = MagicMock()
    monkeypatch.setattr(fetchers, "time", mock_time)

    import requests as req

    mock_get = MagicMock(side_effect=[_mock_429(), _mock_ok()])
    monkeypatch.setattr(req, "get", mock_get)

    fetch_linkedin_job_data("abc123")
    assert get_linkedin_rate_limit_stats()["count"] == 1

    reset_linkedin_rate_limit_stats()
    assert get_linkedin_rate_limit_stats() == {"count": 0, "total_wait": 0}


def test_stats_snapshot_is_a_copy(monkeypatch):
    """Mutating the returned dict must not corrupt module state."""
    snapshot = get_linkedin_rate_limit_stats()
    snapshot["count"] = 999
    assert get_linkedin_rate_limit_stats()["count"] == 0


def _spy_gate(monkeypatch):
    """Record (purpose, retry) of every call that reaches the quota gate; the call itself still runs."""
    from findajob.fetchers import rapidapi_quota

    calls: list[tuple[str, bool]] = []
    real = rapidapi_quota.rapidapi_get

    def spy(url, **kwargs):
        calls.append((kwargs["purpose"], kwargs.get("retry", False)))
        return real(url, **kwargs)

    monkeypatch.setattr(rapidapi_quota, "rapidapi_get", spy)
    return calls


def _pause_the_gate(monkeypatch):
    from datetime import date

    from findajob.fetchers import rapidapi_quota

    def paused(url, **kwargs):
        raise rapidapi_quota.RapidAPIQuotaPaused(
            host="example.com", purpose=kwargs["purpose"], reopens_on=date(2027, 1, 3), success_this_period=True
        )

    monkeypatch.setattr(rapidapi_quota, "rapidapi_get", paused)


def _capture_events(monkeypatch) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(fetchers, "log_event", lambda name, **kw: events.append((name, kw)))
    return events


def test_linkedin_get_retry_is_a_second_gate_call(monkeypatch):
    monkeypatch.setattr(fetchers, "time", MagicMock())
    import requests as req

    monkeypatch.setattr(req, "get", MagicMock(side_effect=[_mock_429(), _mock_ok()]))
    calls = _spy_gate(monkeypatch)

    result = fetch_linkedin_job_data("abc123")

    assert result["description"]
    assert calls == [("linkedin_get", False), ("linkedin_get", True)]


def test_paused_get_returns_none_fields_and_logs_nothing(monkeypatch):
    monkeypatch.setattr(fetchers, "time", MagicMock())
    _pause_the_gate(monkeypatch)
    events = _capture_events(monkeypatch)

    result = fetch_linkedin_job_data("abc123")

    assert result == {"description": None, "company": None, "title": None, "quota_paused": True}
    assert "linkedin_get_error" not in [name for name, _ in events]


def test_fetch_jd_paused_keeps_placeholder_without_per_row_event(monkeypatch):
    monkeypatch.setattr(fetchers, "time", MagicMock())
    _pause_the_gate(monkeypatch)
    events = _capture_events(monkeypatch)

    jd = fetchers.fetch_jd({"source": "gmail_linkedin", "api_id": "abc123", "title": "T"})

    assert jd == "[LinkedIn JD unavailable — no api_id or get request failed]"
    assert "linkedin_jd_missing" not in [name for name, _ in events]
