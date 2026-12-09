"""Tests for JobsApi14IndeedAdapter — restored Indeed coverage (#414)."""

from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock, patch

import pytest

from findajob.fetchers import rapidapi_quota
from findajob.fetchers.adapters.jobs_api14_indeed import JobsApi14IndeedAdapter
from findajob.fetchers.rapidapi_quota import RapidAPIQuotaPaused


@pytest.fixture(autouse=True)
def _scrub_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("RAPIDAPI_KEY", "JOBS_API14_KEY", "JSEARCH_API_KEY"):
        monkeypatch.delenv(var, raising=False)


def test_class_attributes() -> None:
    adapter = JobsApi14IndeedAdapter()
    assert adapter.name == "jobs-api14-indeed"
    assert adapter.display_name == "Jobs API — Indeed (jobs-api14)"
    assert adapter.source_label == "jobsapi_indeed"  # matches retired-but-not-purged DB rows
    assert adapter.required_env_vars == ("RAPIDAPI_KEY", "JOBS_API14_KEY")


def test_is_configured_with_canonical_rapidapi_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAPIDAPI_KEY", "shared-1234")
    assert JobsApi14IndeedAdapter().is_configured() is True


def test_is_configured_with_dedicated_jobs_api14_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JOBS_API14_KEY", "legacy-1234")
    assert JobsApi14IndeedAdapter().is_configured() is True


def test_is_configured_false_when_unset() -> None:
    assert JobsApi14IndeedAdapter().is_configured() is False


def test_fetch_returns_empty_when_unconfigured() -> None:
    assert JobsApi14IndeedAdapter().fetch(["data center engineer"]) == []


def test_fetch_hits_indeed_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JOBS_API14_KEY", "test-key")
    fake_response = MagicMock()
    fake_response.status_code = 200
    fake_response.json.return_value = {"hasError": False, "data": []}
    fake_response.raise_for_status.return_value = None

    with patch("findajob.fetchers.adapters.jobs_api14_indeed.requests.get", return_value=fake_response) as mock_get:
        JobsApi14IndeedAdapter().fetch(["data center engineer"])

    args, kwargs = mock_get.call_args
    assert args[0] == "https://jobs-api14.p.rapidapi.com/v2/indeed/search"
    assert kwargs["headers"]["x-rapidapi-host"] == "jobs-api14.p.rapidapi.com"
    assert kwargs["headers"]["x-rapidapi-key"] == "test-key"
    assert kwargs["params"]["query"] == "data center engineer"
    assert kwargs["params"]["sortType"] == "date"
    assert kwargs["params"]["countryCode"] == "us"
    assert kwargs["params"]["location"] == "United States"


def test_fetch_parses_indeed_response_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JOBS_API14_KEY", "test-key")
    fake_response = MagicMock()
    fake_response.status_code = 200
    fake_response.raise_for_status.return_value = None
    fake_response.json.return_value = {
        "hasError": False,
        "data": [
            {
                "id": "abc123",
                "title": "Data Center Engineer",
                "company": {"name": "Acme Corp", "addresses": [], "image": ""},
                "location": {"country": "United States", "countryCode": "US", "location": "Reston, VA"},
                "applyUrl": "https://example.com/apply/abc123",
                "description": "Job description body...",
            },
        ],
        "meta": {"count": 1, "nextToken": "tok456", "position": 0},
    }

    with patch("findajob.fetchers.adapters.jobs_api14_indeed.requests.get", return_value=fake_response):
        rows = JobsApi14IndeedAdapter().fetch(["data center"])

    assert len(rows) == 1
    row = rows[0]
    assert row["title"] == "Data Center Engineer"
    assert row["company"] == "Acme Corp"
    assert row["location"] == "Reston, VA"
    assert row["url"] == "https://example.com/apply/abc123"
    assert row["api_id"] == "abc123"
    assert row["source"] == "jobsapi_indeed"
    assert row["query"] == "data center"
    assert row["description"] == "Job description body..."  # inline JD


def test_fetch_drops_rows_with_no_title_or_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JOBS_API14_KEY", "test-key")
    fake_response = MagicMock()
    fake_response.status_code = 200
    fake_response.raise_for_status.return_value = None
    fake_response.json.return_value = {
        "hasError": False,
        "data": [
            {
                "id": "x",
                "title": "",
                "company": {"name": "A"},
                "location": {"location": "X"},
                "applyUrl": "u",
                "description": "d",
            },
            {
                "id": "y",
                "title": "Engineer",
                "company": {"name": "A"},
                "location": {"location": "X"},
                "applyUrl": "",
                "description": "d",
            },
            {
                "id": "z",
                "title": "Engineer",
                "company": {"name": "A"},
                "location": {"location": "X"},
                "applyUrl": "u",
                "description": "d",
            },
        ],
        "meta": {"count": 3},
    }

    with patch("findajob.fetchers.adapters.jobs_api14_indeed.requests.get", return_value=fake_response):
        rows = JobsApi14IndeedAdapter().fetch(["q"])

    # Only the third row should survive (has both title and url)
    assert len(rows) == 1
    assert rows[0]["api_id"] == "z"


def test_fetch_handles_429_with_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JOBS_API14_KEY", "test-key")
    rate_limited = MagicMock(status_code=429, headers={"Retry-After": "1"})
    rate_limited.json.return_value = {"hasError": False, "data": []}
    success = MagicMock(status_code=200, headers={})
    success.json.return_value = {"hasError": False, "data": []}
    success.raise_for_status.return_value = None

    _mod = "findajob.fetchers.adapters.jobs_api14_indeed"
    with (
        patch(f"{_mod}.requests.get", side_effect=[rate_limited, success]) as mock_get,
        patch(f"{_mod}.time.sleep") as mock_sleep,
    ):
        JobsApi14IndeedAdapter().fetch(["engineer"])

    assert mock_get.call_count == 2
    assert mock_sleep.called


def test_fetch_handles_haserror_response(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JOBS_API14_KEY", "test-key")
    fake_response = MagicMock()
    fake_response.status_code = 200
    fake_response.raise_for_status.return_value = None
    fake_response.json.return_value = {"hasError": True, "errors": [{"message": "boom"}], "data": []}

    with patch("findajob.fetchers.adapters.jobs_api14_indeed.requests.get", return_value=fake_response):
        rows = JobsApi14IndeedAdapter().fetch(["engineer"])

    assert rows == []


def test_live_test_auth_failure_with_no_key() -> None:
    result = JobsApi14IndeedAdapter().live_test(["engineer"])
    assert result.ok is False
    assert result.bucket == "auth"


def test_live_test_success_returns_per_query_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JOBS_API14_KEY", "test-key")
    fake_response = MagicMock()
    fake_response.status_code = 200
    fake_response.json.return_value = {
        "hasError": False,
        "data": [
            {
                "id": "1",
                "title": "Engineer",
                "company": {"name": "A"},
                "location": {"location": "X"},
                "applyUrl": "u",
                "description": "d",
            },
        ],
    }

    with patch("findajob.fetchers.adapters.jobs_api14_indeed.requests.get", return_value=fake_response):
        result = JobsApi14IndeedAdapter().live_test(["engineer"])

    assert result.ok is True
    assert result.bucket == "success"
    assert len(result.per_query) == 1
    assert result.per_query[0].count == 1


def test_params_default_exact() -> None:
    """Pins the request parameters sent with no config/search_settings.yaml (#1168)."""
    assert JobsApi14IndeedAdapter()._params("q", "Anytown, ST") == {
        "query": "q",
        "location": "Anytown, ST",
        "countryCode": "us",
        "sortType": "date",
    }


def test_params_country_from_settings(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from findajob import search_settings

    path = tmp_path / "search_settings.yaml"
    path.write_text("search:\n  country: CA\n")
    monkeypatch.setattr(search_settings, "_SETTINGS_PATH", path)
    search_settings._reset_cache()
    params = JobsApi14IndeedAdapter()._params("q", "Anytown, ST")
    assert params["countryCode"] == "ca"
    assert params["sortType"] == "date"


# --- the quota gate (#1094) ---------------------------------------------------------------------

_GATE = "findajob.fetchers.rapidapi_quota.rapidapi_get"


def _ok(data: list[dict] | None = None) -> MagicMock:
    response = MagicMock(status_code=200, headers={})
    response.json.return_value = {"hasError": False, "data": data or []}
    response.raise_for_status.return_value = None
    return response


def _job(n: int) -> dict:
    return {
        "id": f"ind-{n}",
        "title": f"Data Center Engineer {n}",
        "company": {"name": "Acme Corp"},
        "location": "Seattle, WA",
        "applyUrl": f"https://example.com/apply/{n}",
        "description": "JD body",
    }


def _paused(reopens_on: date | None = date(2027, 1, 3)) -> RapidAPIQuotaPaused:
    return RapidAPIQuotaPaused(
        host="jobs-api14.p.rapidapi.com", purpose="indeed_search", reopens_on=reopens_on, success_this_period=True
    )


def test_fetch_goes_through_gate_with_purpose(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JOBS_API14_KEY", "test-key")
    rate_limited = MagicMock(status_code=429, headers={"Retry-After": "1"})

    with (
        patch(_GATE, side_effect=[rate_limited, _ok([_job(1)])]) as gate,
        patch("findajob.fetchers.adapters.jobs_api14_indeed.time.sleep"),
    ):
        rows = JobsApi14IndeedAdapter().fetch(["engineer"])

    assert len(rows) == 1
    seen = [(c.kwargs["purpose"], c.kwargs.get("retry", False)) for c in gate.call_args_list]
    assert seen == [("indeed_search", False), ("indeed_search", True)]
    # Indeed rows carry their description inline, so nothing is owed.
    assert rapidapi_quota.owed_descriptions() == 0


def test_fetch_returns_rows_so_far_when_paused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JOBS_API14_KEY", "test-key")

    with (
        patch(_GATE, side_effect=[_ok([_job(1)]), _paused()]) as gate,
        patch("findajob.fetchers.adapters.jobs_api14_indeed.time.sleep"),
    ):
        rows = JobsApi14IndeedAdapter().fetch(["one", "two", "three"])

    assert [r["api_id"] for r in rows] == ["ind-1"]
    assert gate.call_count == 2


def test_live_test_paused_returns_paused_bucket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JOBS_API14_KEY", "test-key")

    with patch(_GATE, side_effect=_paused()) as gate:
        result = JobsApi14IndeedAdapter().live_test(["engineer"])

    assert result.bucket == "paused"
    assert result.ok is True
    assert result.paused_until == date(2027, 1, 3)
    assert gate.call_args.kwargs["purpose"] == "live_test"


def test_live_test_gate_fault_is_server_bucket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JOBS_API14_KEY", "test-key")

    with patch(_GATE, side_effect=_paused(None)):
        result = JobsApi14IndeedAdapter().live_test(["engineer"])

    assert result.ok is False
    assert result.bucket == "server"
    assert result.per_query == []
    assert result.auth_error is None
    assert result.paused_until is None
