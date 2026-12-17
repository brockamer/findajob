"""A refused RapidAPI key (HTTP 401) is reported once per source per run, plainly (#1528)."""

from __future__ import annotations

import sqlite3
from unittest.mock import patch

import pytest
import requests

from findajob import fetchers
from findajob.fetchers import fetch_linkedin_job_result, rapidapi_refusal
from findajob.fetchers.adapters.jobs_api14 import JobsApi14Adapter
from findajob.fetchers.adapters.jobs_api14_bing import JobsApi14BingAdapter
from findajob.fetchers.adapters.jobs_api14_indeed import JobsApi14IndeedAdapter
from findajob.notifications import health_check
from findajob.notifications.health_check import _key_refused_line, _source_issues

_BODY_401 = '{"message":"Invalid API key. Go to https://docs.rapidapi.com/docs/keys for more info."}'


def _response(status: int, text: str = "") -> requests.Response:
    r = requests.Response()
    r.status_code = status
    r._content = text.encode()
    r.url = "https://example.com/v2/search"
    return r


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setenv("RAPIDAPI_KEY", "test-key")
    monkeypatch.setattr(fetchers, "_LINKEDIN_GET_THROTTLE_SEC", 0)
    rapidapi_refusal.reset()
    yield
    rapidapi_refusal.reset()


@pytest.fixture
def events(monkeypatch):
    """Every event the fetch paths and the refusal helper log, in order."""
    seen: list[tuple[str, dict]] = []

    def capture(name, **kw):
        seen.append((name, kw))

    from findajob.fetchers.adapters import jobs_api14, jobs_api14_bing, jobs_api14_indeed

    for module in (fetchers, rapidapi_refusal, jobs_api14, jobs_api14_indeed, jobs_api14_bing):
        monkeypatch.setattr(module, "log_event", capture)
    return seen


def _call(adapter, purpose: str):
    if isinstance(adapter, JobsApi14BingAdapter):
        return adapter._call_with_retry(adapter._GET_ENDPOINT, "test-key", purpose, {"id": "1"}, "q")
    return adapter._call_with_retry("test-key", purpose, {"query": "q"}, "q")


_SEARCHES = [
    (JobsApi14Adapter, "linkedin_search", "jobsapi_error"),
    (JobsApi14IndeedAdapter, "indeed_search", "jobsapi_indeed_error"),
    (JobsApi14BingAdapter, "bing_get", "jobsapi_bing_error"),
]


# ── searches ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("cls", "purpose", "error_event"), _SEARCHES)
def test_a_401_on_a_search_logs_once_per_source_and_no_error(events, cls, purpose, error_event) -> None:
    adapter = cls()
    with patch.object(requests, "get", return_value=_response(401, _BODY_401)):
        assert _call(adapter, purpose) is None
        assert _call(adapter, purpose) is None
        assert _call(adapter, purpose) is None
    assert events == [
        (
            "rapidapi_key_refused",
            {"source": cls.name, "status": 401, "body_excerpt": _BODY_401[:300]},
        )
    ]
    assert error_event not in [name for name, _ in events]


@pytest.mark.parametrize(("cls", "purpose", "error_event"), _SEARCHES)
def test_other_http_errors_carry_the_status(events, cls, purpose, error_event) -> None:
    with patch.object(requests, "get", return_value=_response(500, "boom")):
        assert _call(cls(), purpose) is None
    assert [(name, kw.get("status"), kw.get("error")) for name, kw in events] == [(error_event, 500, "HTTPError")]


@pytest.mark.parametrize(("cls", "purpose", "error_event"), _SEARCHES)
def test_a_timeout_has_no_status(events, cls, purpose, error_event) -> None:
    with patch.object(requests, "get", side_effect=requests.Timeout("slow")):
        assert _call(cls(), purpose) is None
    assert [(name, kw.get("status"), kw.get("error")) for name, kw in events] == [(error_event, None, "Timeout")]


def test_a_403_on_jobs_api_is_unchanged(events) -> None:
    resp = _response(403, '{"message":"You are not subscribed to this API."}')
    with patch.object(requests, "get", return_value=resp):
        assert _call(JobsApi14Adapter(), "linkedin_search") is None
        assert _call(JobsApi14Adapter(), "linkedin_search") is None
    assert [name for name, _ in events] == ["jobsapi_403", "jobsapi_403"]
    assert events[0][1]["status"] == 403


def test_the_run_reset_reports_again(events) -> None:
    with patch.object(requests, "get", return_value=_response(401, _BODY_401)):
        _call(JobsApi14Adapter(), "linkedin_search")
        rapidapi_refusal.reset()
        _call(JobsApi14Adapter(), "linkedin_search")
    assert [name for name, _ in events] == ["rapidapi_key_refused", "rapidapi_key_refused"]


# ── LinkedIn get ──────────────────────────────────────────────────────────


def test_a_401_on_the_linkedin_get_logs_once_not_per_row(events) -> None:
    with patch.object(requests, "get", return_value=_response(401, _BODY_401)):
        results = [fetch_linkedin_job_result(str(4000000000 + i)) for i in range(5)]
    # #1529: a refused key says nothing about the row.
    assert {r.outcome for r in results} == {"account_error"}
    assert events == [
        (
            "rapidapi_key_refused",
            {"source": "linkedin-get", "status": 401, "body_excerpt": _BODY_401[:300]},
        )
    ]


def test_the_linkedin_get_error_carries_the_status(events) -> None:
    with patch.object(requests, "get", return_value=_response(403, "forbidden")):
        assert fetch_linkedin_job_result("4000000001").outcome == "account_error"
    assert events == [("linkedin_get_error", {"job_id": "4000000001", "error": "HTTPError", "status": 403})]


def test_the_linkedin_get_404_carries_the_status(events) -> None:
    with patch.object(requests, "get", return_value=_response(404, "gone")):
        assert fetch_linkedin_job_result("4000000001").outcome == "row_error"
    assert events == [("linkedin_get_error", {"job_id": "4000000001", "error": "HTTPError", "status": 404})]


# ── health check ──────────────────────────────────────────────────────────


def _yes(_name: str) -> bool:
    return True


def test_health_check_names_a_refused_key_once() -> None:
    events = [
        {"event": "rapidapi_key_refused", "source": "jobs-api14", "status": 401},
        {"event": "rapidapi_key_refused", "source": "linkedin-get", "status": 401},
        {"event": "rapidapi_key_refused", "source": "jobs-api14", "status": 401},
    ]
    assert _key_refused_line(events) == (
        "WARN: RapidAPI did not accept RAPIDAPI_KEY in the last 25h, so Jobs API searches found nothing "
        "and LinkedIn job descriptions could not be read. "
        "Check that RAPIDAPI_KEY in data/.env is your current key from RapidAPI."
    )


def test_health_check_get_only() -> None:
    events = [{"event": "rapidapi_key_refused", "source": "linkedin-get", "status": 401}]
    assert _key_refused_line(events) == (
        "WARN: RapidAPI did not accept RAPIDAPI_KEY in the last 25h, so LinkedIn job descriptions could not "
        "be read. Check that RAPIDAPI_KEY in data/.env is your current key from RapidAPI."
    )
    assert _key_refused_line([{"event": "jobsapi_403"}]) is None


def test_health_check_403_and_401_lines_are_separate() -> None:
    events = [
        {"event": "jobsapi_403", "status": 403},
        {"event": "rapidapi_key_refused", "source": "jobs-api14-indeed", "status": 401},
    ]
    lines = _source_issues(events, [], ["jobs-api14", "jobs-api14-indeed"], configured=_yes)
    assert len(lines) == 1
    assert lines[0].startswith("WARN: RapidAPI refused 1 Jobs API search(es)")
    assert _key_refused_line(events) == (
        "WARN: RapidAPI did not accept RAPIDAPI_KEY in the last 25h, so Jobs API searches found nothing. "
        "Check that RAPIDAPI_KEY in data/.env is your current key from RapidAPI."
    )


def test_cmd_health_check_leaves_the_401_out_of_the_error_count(monkeypatch, tmp_path) -> None:
    """The real error-count predicate in cmd_health_check: the 401 event is not an error event."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE jobs (id INTEGER PRIMARY KEY, title TEXT, company TEXT, stage TEXT, "
        "relevance_score INTEGER, created_at TEXT, stage_updated TEXT, prep_folder_path TEXT, dupe_of TEXT, "
        "speculative_briefing_folder TEXT, archived_at TEXT, scored_by TEXT, llm_relevance_score INTEGER)"
    )
    conn.execute("CREATE TABLE speculative_requests (briefing_folder TEXT, status TEXT)")
    (tmp_path / "companies").mkdir()
    events = [
        {"event": "pipeline_complete"},
        {"event": "watchdog_run"},
        {"event": "rapidapi_key_refused", "source": "linkedin-get", "status": 401, "body_excerpt": "x"},
    ]
    sent: list[str] = []
    monkeypatch.setattr(health_check, "recent_log_events", lambda hours=25: events)
    monkeypatch.setattr(health_check, "db_connect", lambda: conn)
    monkeypatch.setattr(health_check, "BASE", str(tmp_path))
    monkeypatch.setattr(health_check, "send", lambda title, body, **kw: sent.append(body))
    health_check.cmd_health_check()
    assert sent
    assert "RapidAPI did not accept RAPIDAPI_KEY" in sent[0]
    assert "error events in log" not in sent[0]


def test_status_helper() -> None:
    assert rapidapi_refusal.http_status(requests.HTTPError(response=_response(502))) == 502
    assert rapidapi_refusal.http_status(requests.Timeout()) is None
    assert rapidapi_refusal.http_status(ValueError()) is None


def test_fetch_jd_logs_no_missing_event_per_row_after_a_refused_key(events) -> None:
    jobs = [{"source": "jobsapi_linkedin", "api_id": str(4000000000 + i), "title": "T"} for i in range(3)]
    with patch.object(requests, "get", return_value=_response(401, _BODY_401)):
        texts = [fetchers.fetch_jd(job) for job in jobs]
    assert texts == [fetchers._LINKEDIN_JD_PLACEHOLDER] * 3
    assert [name for name, _ in events] == ["rapidapi_key_refused"]


def test_fetch_jd_still_logs_missing_for_other_account_errors(events) -> None:
    with patch.object(requests, "get", side_effect=requests.Timeout("slow")):
        fetchers.fetch_jd({"source": "jobsapi_linkedin", "api_id": "4000000001", "title": "T"})
    assert [name for name, _ in events] == ["linkedin_get_error", "linkedin_jd_missing"]


def test_fetch_jd_still_logs_missing_for_a_timeout_after_a_refused_key(events) -> None:
    """Codex finding: only the refused request skips the per-row event, not every later failure."""
    with patch.object(requests, "get", side_effect=[_response(401, _BODY_401), requests.Timeout("slow")]):
        fetchers.fetch_jd({"source": "jobsapi_linkedin", "api_id": "4000000001", "title": "T"})
        fetchers.fetch_jd({"source": "jobsapi_linkedin", "api_id": "4000000002", "title": "T"})
    assert [name for name, _ in events] == ["rapidapi_key_refused", "linkedin_get_error", "linkedin_jd_missing"]


def test_cmd_health_check_keeps_the_401_line_when_sources_file_is_unreadable(monkeypatch, tmp_path) -> None:
    """Codex finding: the 401 line is read from the log, not from active_sources.txt."""
    from findajob.fetchers.adapters import registry

    def boom(*_a, **_k):
        raise PermissionError("denied")

    monkeypatch.setattr(registry, "skipped_sources", boom)
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE jobs (id INTEGER PRIMARY KEY, title TEXT, company TEXT, stage TEXT, "
        "relevance_score INTEGER, created_at TEXT, stage_updated TEXT, prep_folder_path TEXT, dupe_of TEXT, "
        "speculative_briefing_folder TEXT, archived_at TEXT, scored_by TEXT, llm_relevance_score INTEGER)"
    )
    conn.execute("CREATE TABLE speculative_requests (briefing_folder TEXT, status TEXT)")
    (tmp_path / "companies").mkdir()
    events = [{"event": "rapidapi_key_refused", "source": "jobs-api14", "status": 401}]
    sent: list[str] = []
    monkeypatch.setattr(health_check, "recent_log_events", lambda hours=25: events)
    monkeypatch.setattr(health_check, "db_connect", lambda: conn)
    monkeypatch.setattr(health_check, "BASE", str(tmp_path))
    monkeypatch.setattr(health_check, "send", lambda title, body, **kw: sent.append(body))
    health_check.cmd_health_check()
    assert sent
    assert "findajob couldn't read your list of active sources" in sent[0]
    assert "RapidAPI did not accept RAPIDAPI_KEY" in sent[0]
