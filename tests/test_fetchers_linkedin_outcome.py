"""The LinkedIn get reports whether LinkedIn answered about the row (#1529)."""

from datetime import date
from unittest.mock import MagicMock

import pytest
import requests

from findajob import fetchers
from findajob.fetchers import (
    LinkedInJobResult,
    fetch_jd,
    fetch_linkedin_job_data,
    fetch_linkedin_job_result,
    rapidapi_quota,
)
from findajob.fetchers.rapidapi_quota import RapidAPIQuotaPaused

_DESC = "A real job description, long enough."


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    monkeypatch.setenv("RAPIDAPI_KEY", "test-key")
    monkeypatch.setattr(fetchers, "_LINKEDIN_GET_THROTTLE_SEC", 0)
    monkeypatch.setattr(fetchers, "time", MagicMock())  # skip the Retry-After sleep


@pytest.fixture
def events(monkeypatch):
    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr(fetchers, "log_event", lambda name, **kw: seen.append((name, kw)))
    return seen


def _resp(status=200, body=None, *, raises=False):
    r = MagicMock()
    r.status_code = status
    r.headers = {"Retry-After": "1"}
    r.json.return_value = body if body is not None else {}
    if raises:
        r.raise_for_status.side_effect = requests.HTTPError(f"HTTP {status}")
    else:
        r.raise_for_status.return_value = None
    return r


def _ok_body(company="Example Corp"):
    payload = {"description": _DESC, "title": "Senior Widget Engineer"}
    if company:
        payload["companyName"] = company
    return {"data": payload}


def _patch_get(monkeypatch, *responses, side_effect=None):
    mock_get = MagicMock(side_effect=side_effect) if side_effect else MagicMock(side_effect=list(responses))
    monkeypatch.setattr(requests, "get", mock_get)
    return mock_get


def _errors(events):
    return [e for e in events if e[0] == "linkedin_get_error"]


def test_ok_with_company(monkeypatch):
    _patch_get(monkeypatch, _resp(200, _ok_body()))
    result = fetch_linkedin_job_result("4000000001")
    assert isinstance(result, LinkedInJobResult)
    assert result.outcome == "ok"
    assert result.company == "Example Corp"
    assert result.description


def test_no_company(monkeypatch):
    _patch_get(monkeypatch, _resp(200, _ok_body(company=None)))
    result = fetch_linkedin_job_result("4000000001")
    assert result.outcome == "no_company"
    assert result.company is None


def test_has_error_is_row_error(monkeypatch):
    _patch_get(monkeypatch, _resp(200, {"hasError": True, "errors": ["x"]}))
    assert fetch_linkedin_job_result("4000000001").outcome == "row_error"


@pytest.mark.parametrize("status", [401, 403, 500])
def test_non_2xx_is_account_error(monkeypatch, status):
    _patch_get(monkeypatch, _resp(status, raises=True))
    assert fetch_linkedin_job_result("4000000001").outcome == "account_error"


def test_404_is_row_error(monkeypatch, events):
    _patch_get(monkeypatch, _resp(404, raises=True))
    result = fetch_linkedin_job_result("4000000001")
    assert result.outcome == "row_error"
    errs = _errors(events)
    assert len(errs) == 1
    assert errs[0][1]["error"] == "HTTPError"
    _patch_get(monkeypatch, _resp(404, raises=True))
    assert fetch_linkedin_job_data("4000000001") == {"description": None, "company": None, "title": None}


def test_429_after_its_retry_is_account_error(monkeypatch):
    mock_get = _patch_get(monkeypatch, _resp(429), _resp(429, raises=True))
    assert fetch_linkedin_job_result("4000000001").outcome == "account_error"
    assert mock_get.call_count == 2


def test_timeout_is_account_error(monkeypatch):
    _patch_get(monkeypatch, side_effect=requests.Timeout())
    assert fetch_linkedin_job_result("4000000001").outcome == "account_error"


def test_no_key_is_account_error_without_a_request(monkeypatch):
    monkeypatch.delenv("RAPIDAPI_KEY")
    monkeypatch.delenv("JOBS_API14_KEY", raising=False)
    mock_get = _patch_get(monkeypatch, _resp(200, _ok_body()))
    result = fetch_linkedin_job_result("4000000001")
    assert result == LinkedInJobResult(None, None, None, "account_error")
    assert mock_get.call_count == 0
    fetchers.time.sleep.assert_not_called()


def test_json_decode_error_is_account_error(monkeypatch, events):
    bad = _resp(200)
    bad.json.side_effect = ValueError("bad json")
    _patch_get(monkeypatch, bad)
    assert fetch_linkedin_job_result("4000000001").outcome == "account_error"
    errs = _errors(events)
    assert len(errs) == 1
    assert errs[0][1]["error"] == "ValueError"


def _refuse(monkeypatch):
    def _raise(*a, **kw):
        raise RapidAPIQuotaPaused(
            host="example.com", purpose="linkedin_get", reopens_on=date(2027, 1, 3), success_this_period=True
        )

    monkeypatch.setattr(rapidapi_quota, "rapidapi_get", _raise)


def test_refused_by_gate(monkeypatch, events):
    _refuse(monkeypatch)
    assert fetch_linkedin_job_result("4000000001").outcome == "refused"
    assert _errors(events) == []


_SCENARIOS = [
    "ok",
    "no_company",
    "has_error",
    "http_401",
    "http_404",
    "http_429_retry",
    "timeout",
    "no_key",
    "refused",
]


@pytest.mark.parametrize("scenario", _SCENARIOS)
def test_legacy_dict_shape_per_outcome(monkeypatch, scenario):
    if scenario == "ok":
        _patch_get(monkeypatch, _resp(200, _ok_body()))
    elif scenario == "no_company":
        _patch_get(monkeypatch, _resp(200, _ok_body(company=None)))
    elif scenario == "has_error":
        _patch_get(monkeypatch, _resp(200, {"hasError": True, "errors": ["x"]}))
    elif scenario == "http_401":
        _patch_get(monkeypatch, _resp(401, raises=True))
    elif scenario == "http_404":
        _patch_get(monkeypatch, _resp(404, raises=True))
    elif scenario == "http_429_retry":
        _patch_get(monkeypatch, _resp(429), _resp(429, raises=True))
    elif scenario == "timeout":
        _patch_get(monkeypatch, side_effect=requests.Timeout())
    elif scenario == "no_key":
        monkeypatch.delenv("RAPIDAPI_KEY")
        monkeypatch.delenv("JOBS_API14_KEY", raising=False)
    else:
        _refuse(monkeypatch)
    expected = {"description", "company", "title"}
    if scenario == "refused":
        expected = expected | {"quota_paused"}
    assert set(fetch_linkedin_job_data("4000000001")) == expected


def test_fetch_jd_caches_outcome_for_gmail_linkedin(monkeypatch):
    _patch_get(monkeypatch, _resp(200, _ok_body(company=None)))
    job = {"source": "gmail_linkedin", "api_id": "4000000001", "title": "t"}
    assert fetch_jd(job) == _DESC
    assert job["_linkedin_outcome"] == "no_company"
    assert "_linkedin_company" not in job


def test_fetch_jd_caches_refused_outcome(monkeypatch, events):
    _refuse(monkeypatch)
    job = {"source": "gmail_linkedin", "api_id": "4000000001", "title": "t"}
    assert fetch_jd(job) == fetchers._LINKEDIN_JD_PLACEHOLDER
    assert job["_linkedin_outcome"] == "refused"
    assert "linkedin_jd_missing" not in [name for name, _ in events]


def test_fetch_jd_caches_ok_with_company(monkeypatch):
    _patch_get(monkeypatch, _resp(200, _ok_body()))
    job = {"source": "gmail_linkedin", "api_id": "4000000001", "title": "t"}
    fetch_jd(job)
    assert job["_linkedin_outcome"] == "ok"
    assert job["_linkedin_company"] == "Example Corp"


def test_fetch_jd_no_outcome_for_jobsapi_linkedin(monkeypatch):
    _patch_get(monkeypatch, _resp(200, _ok_body()))
    job = {"source": "jobsapi_linkedin", "api_id": "4000000001", "title": "t"}
    fetch_jd(job)
    assert "_linkedin_outcome" not in job
    assert "_linkedin_company" not in job


def test_fetch_jd_no_outcome_without_api_id(monkeypatch):
    mock_get = _patch_get(monkeypatch, _resp(200, _ok_body()))
    job = {"source": "gmail_linkedin", "api_id": "", "title": "t"}
    assert fetch_jd(job) == fetchers._LINKEDIN_JD_PLACEHOLDER
    assert "_linkedin_outcome" not in job
    assert mock_get.call_count == 0
