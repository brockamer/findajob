"""Unit tests for GemAdapter (#249)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from findajob.fetchers.adapters.base import BoardReport, BoardReporter
from findajob.fetchers.adapters.gem import GemAdapter


@pytest.fixture
def feed_urls(tmp_path: Path):
    def _write(urls: list[str]) -> str:
        p = tmp_path / "feed_urls.txt"
        p.write_text("\n".join(urls) + "\n")
        return str(p)

    return _write


def _batch_response(data: dict) -> MagicMock:
    resp = MagicMock(status_code=200, history=[])
    resp.json.return_value = [{"data": data}]
    return resp


def _error_response() -> MagicMock:
    resp = MagicMock(status_code=200, history=[])
    resp.json.return_value = [{"errors": [{"message": "Something went wrong."}]}]
    return resp


# ───────────────────── is_configured ─────────────────────


def test_is_configured_true_when_gem_url_present(feed_urls) -> None:
    adapter = GemAdapter(feed_urls_path=feed_urls(["https://jobs.gem.com/groq"]))
    assert adapter.is_configured() is True


def test_is_configured_false_when_no_gem_url(feed_urls) -> None:
    adapter = GemAdapter(feed_urls_path=feed_urls(["https://boards.greenhouse.io/anthropic"]))
    assert adapter.is_configured() is False


def test_is_configured_false_when_file_missing(tmp_path: Path) -> None:
    assert GemAdapter(feed_urls_path=str(tmp_path / "nope.txt")).is_configured() is False


# ───────────────────── fetch() ─────────────────────


def test_fetch_returns_normalized_rows(feed_urls) -> None:
    list_data = {
        "oatsExternalJobPostings": {
            "jobPostings": [
                {
                    "extId": "abc123",
                    "title": "Software Engineer",
                    "locations": [
                        {"name": "San Francisco, CA", "city": "San Francisco", "isoCountry": "US", "isRemote": False},
                    ],
                    "job": {"locationType": "IN_PERSON", "employmentType": "FULL_TIME"},
                }
            ]
        },
        "jobBoardExternal": {"teamDisplayName": "Groq"},
    }
    detail_data = {
        "oatsExternalJobPosting": {
            "title": "Software Engineer",
            "descriptionHtml": "<p>Join us.</p>",
            "extId": "abc123",
            "locations": [
                {"name": "San Francisco, CA", "city": "San Francisco", "isoCountry": "US", "isRemote": False},
            ],
            "job": {"locationType": "IN_PERSON", "employmentType": "FULL_TIME", "teamDisplayName": "Groq"},
        }
    }

    responses = [_batch_response(list_data), _batch_response(detail_data)]
    with patch("findajob.fetchers.adapters.gem.requests.post", side_effect=responses):
        rows = GemAdapter(feed_urls_path=feed_urls(["https://jobs.gem.com/groq  # Groq"])).fetch([])

    assert len(rows) == 1
    assert rows[0]["source"] == "gem_graphql"
    assert rows[0]["title"] == "Software Engineer"
    assert rows[0]["company"] == "Groq"
    assert rows[0]["url"] == "https://jobs.gem.com/groq/abc123"
    assert rows[0]["location"] == "San Francisco"
    assert "<p>" in rows[0]["description"]


def test_fetch_uses_api_company_when_no_inline_comment(feed_urls) -> None:
    list_data = {
        "oatsExternalJobPostings": {
            "jobPostings": [
                {
                    "extId": "xyz",
                    "title": "Engineer",
                    "locations": [],
                    "job": {"locationType": "REMOTE", "employmentType": "FULL_TIME"},
                }
            ]
        },
        "jobBoardExternal": {"teamDisplayName": "Groq"},
    }
    detail_data = {
        "oatsExternalJobPosting": {
            "title": "Engineer",
            "descriptionHtml": "",
            "extId": "xyz",
            "locations": [],
            "job": {"locationType": "REMOTE", "employmentType": "FULL_TIME", "teamDisplayName": "Groq"},
        }
    }

    responses = [_batch_response(list_data), _batch_response(detail_data)]
    with patch("findajob.fetchers.adapters.gem.requests.post", side_effect=responses):
        rows = GemAdapter(feed_urls_path=feed_urls(["https://jobs.gem.com/groq"])).fetch([])

    assert rows[0]["company"] == "Groq"


def test_fetch_inline_comment_overrides_api_company(feed_urls) -> None:
    list_data = {
        "oatsExternalJobPostings": {
            "jobPostings": [
                {
                    "extId": "xyz",
                    "title": "Engineer",
                    "locations": [],
                    "job": {"locationType": "REMOTE", "employmentType": "FULL_TIME"},
                }
            ]
        },
        "jobBoardExternal": {"teamDisplayName": "Groq Inc"},
    }
    detail_data = {
        "oatsExternalJobPosting": {
            "title": "Engineer",
            "descriptionHtml": "",
            "extId": "xyz",
            "locations": [],
            "job": {"locationType": "REMOTE", "employmentType": "FULL_TIME", "teamDisplayName": "Groq Inc"},
        }
    }

    responses = [_batch_response(list_data), _batch_response(detail_data)]
    with patch("findajob.fetchers.adapters.gem.requests.post", side_effect=responses):
        rows = GemAdapter(feed_urls_path=feed_urls(["https://jobs.gem.com/groq-ai  # Groq"])).fetch([])

    assert rows[0]["company"] == "Groq"


def test_fetch_remote_location(feed_urls) -> None:
    list_data = {
        "oatsExternalJobPostings": {
            "jobPostings": [
                {
                    "extId": "r1",
                    "title": "Engineer",
                    "locations": [{"name": "United States", "city": "", "isoCountry": None, "isRemote": True}],
                    "job": {"locationType": "REMOTE", "employmentType": "FULL_TIME"},
                }
            ]
        },
        "jobBoardExternal": {"teamDisplayName": "Acme"},
    }
    detail_data = {
        "oatsExternalJobPosting": {
            "title": "Engineer",
            "descriptionHtml": "<p>Remote role.</p>",
            "extId": "r1",
            "locations": [{"name": "United States", "city": "", "isoCountry": None, "isRemote": True}],
            "job": {"locationType": "REMOTE", "employmentType": "FULL_TIME", "teamDisplayName": "Acme"},
        }
    }

    responses = [_batch_response(list_data), _batch_response(detail_data)]
    with patch("findajob.fetchers.adapters.gem.requests.post", side_effect=responses):
        rows = GemAdapter(feed_urls_path=feed_urls(["https://jobs.gem.com/acme  # Acme"])).fetch([])

    assert rows[0]["location"] == "Remote"


def test_fetch_skips_posting_without_ext_id(feed_urls) -> None:
    list_data = {
        "oatsExternalJobPostings": {
            "jobPostings": [
                {
                    "extId": "",
                    "title": "Ghost Posting",
                    "locations": [],
                    "job": {"locationType": "IN_PERSON", "employmentType": "FULL_TIME"},
                }
            ]
        },
        "jobBoardExternal": {"teamDisplayName": "Acme"},
    }

    with patch("findajob.fetchers.adapters.gem.requests.post", return_value=_batch_response(list_data)):
        rows = GemAdapter(feed_urls_path=feed_urls(["https://jobs.gem.com/acme"])).fetch([])

    assert rows == []


def test_fetch_survives_detail_failure(feed_urls) -> None:
    list_data = {
        "oatsExternalJobPostings": {
            "jobPostings": [
                {
                    "extId": "abc",
                    "title": "Engineer",
                    "locations": [{"name": "NYC", "city": "New York", "isoCountry": "US", "isRemote": False}],
                    "job": {"locationType": "IN_PERSON", "employmentType": "FULL_TIME"},
                }
            ]
        },
        "jobBoardExternal": {"teamDisplayName": "Acme"},
    }

    responses = [_batch_response(list_data), _error_response()]
    with patch("findajob.fetchers.adapters.gem.requests.post", side_effect=responses):
        rows = GemAdapter(feed_urls_path=feed_urls(["https://jobs.gem.com/acme  # Acme"])).fetch([])

    assert len(rows) == 1
    assert rows[0]["title"] == "Engineer"
    assert rows[0]["description"] == ""
    assert rows[0]["location"] == "New York"


def test_fetch_list_graphql_error_returns_empty(feed_urls) -> None:
    with patch("findajob.fetchers.adapters.gem.requests.post", return_value=_error_response()):
        rows = GemAdapter(feed_urls_path=feed_urls(["https://jobs.gem.com/acme"])).fetch([])

    assert rows == []


# ───────────────────── live_test() buckets ─────────────────────


def test_live_test_success_bucket(feed_urls) -> None:
    data = {
        "oatsExternalJobPostings": {"jobPostings": [{"extId": "1"}, {"extId": "2"}]},
        "jobBoardExternal": {"teamDisplayName": "Acme"},
    }
    with patch("findajob.fetchers.adapters.gem.requests.post", return_value=_batch_response(data)):
        result = GemAdapter(feed_urls_path=feed_urls(["https://jobs.gem.com/acme"])).live_test([])

    assert result.ok is True
    assert result.bucket == "success"
    assert result.per_query[0].count == 2


def test_live_test_zero_rows_bucket(feed_urls) -> None:
    data = {
        "oatsExternalJobPostings": {"jobPostings": []},
        "jobBoardExternal": {"teamDisplayName": "Acme"},
    }
    with patch("findajob.fetchers.adapters.gem.requests.post", return_value=_batch_response(data)):
        result = GemAdapter(feed_urls_path=feed_urls(["https://jobs.gem.com/acme"])).live_test([])

    assert result.ok is True
    assert result.bucket == "zero_rows"


def test_live_test_missing_board_is_a_failure_not_zero_rows(feed_urls) -> None:
    """Gem answers 200 for a missing board; live_test must not call that success (#1506).

    The body is the one Gem returned for a board that does not exist (recorded 2026-12-08).
    """
    import json

    recorded = json.loads((Path(__file__).parent / "fixtures" / "feed_probe" / "gem_board_missing.json").read_text())
    resp = MagicMock(status_code=200, history=[])
    resp.json.return_value = recorded
    with patch("findajob.fetchers.adapters.gem.requests.post", return_value=resp):
        result = GemAdapter(feed_urls_path=feed_urls(["https://jobs.gem.com/acme"])).live_test([])

    assert result.ok is False
    assert result.bucket == "auth"
    assert "acme" in (result.auth_error or "")


def test_live_test_server_bucket_on_graphql_error(feed_urls) -> None:
    with patch("findajob.fetchers.adapters.gem.requests.post", return_value=_error_response()):
        result = GemAdapter(feed_urls_path=feed_urls(["https://jobs.gem.com/acme"])).live_test([])

    assert result.ok is False
    assert result.bucket == "server"


def test_live_test_network_bucket(feed_urls) -> None:
    import requests as req

    with patch(
        "findajob.fetchers.adapters.gem.requests.post",
        side_effect=req.RequestException("dns fail"),
    ):
        result = GemAdapter(feed_urls_path=feed_urls(["https://jobs.gem.com/acme"])).live_test([])

    assert result.ok is False
    assert result.bucket == "network"


def test_live_test_auth_bucket_when_no_slugs_configured(tmp_path: Path) -> None:
    result = GemAdapter(feed_urls_path=str(tmp_path / "nope.txt")).live_test([])
    assert result.ok is False
    assert result.bucket == "auth"
    assert "No Gem URLs" in (result.auth_error or "")


def test_fetch_logs_board_not_found_for_missing_board(feed_urls) -> None:
    """A missing board answers 200 with ``jobBoardExternal: null`` and no postings (#1458)."""
    list_data = {"oatsExternalJobPostings": {"jobPostings": []}, "jobBoardExternal": None}
    with (
        patch("findajob.fetchers.adapters.gem.requests.post", return_value=_batch_response(list_data)) as post,
        patch("findajob.fetchers.adapters.gem.log_event") as log,
    ):
        rows = GemAdapter(feed_urls_path=feed_urls(["https://jobs.gem.com/acme"])).fetch([])

    assert rows == []
    assert post.call_count == 1
    log.assert_called_once_with("gem_board_not_found", slug="acme")


def test_fetch_live_board_with_zero_postings_is_not_reported_missing(feed_urls) -> None:
    list_data = {
        "oatsExternalJobPostings": {"jobPostings": []},
        "jobBoardExternal": {"teamDisplayName": "Acme"},
    }
    with (
        patch("findajob.fetchers.adapters.gem.requests.post", return_value=_batch_response(list_data)),
        patch("findajob.fetchers.adapters.gem.log_event") as log,
    ):
        rows = GemAdapter(feed_urls_path=feed_urls(["https://jobs.gem.com/acme"])).fetch([])

    assert rows == []
    assert "gem_board_not_found" not in [c.args[0] for c in log.call_args_list]


# ───────────────────── board reports (#1485) ─────────────────────


def _list_data(*ext_ids: object) -> dict:
    postings = [{"extId": i, "title": "Planner", "locations": []} for i in ext_ids]
    return {"oatsExternalJobPostings": {"jobPostings": postings}, "jobBoardExternal": {"teamDisplayName": "Northwind"}}


def _fake_post(lists: dict[str, MagicMock]):
    """Answer each list call by slug, and every detail call with an empty posting."""

    def _post(_url, *, json, **_kwargs):
        if json[0]["operationName"] == "JobBoardList":
            return lists[json[0]["variables"]["boardId"]]
        return _batch_response({"oatsExternalJobPosting": {}})

    return _post


def _reports(adapter: GemAdapter, lists: dict[str, MagicMock]) -> list:
    with (
        patch("findajob.fetchers.adapters.gem.requests.post", side_effect=_fake_post(lists)),
        patch("findajob.fetchers.adapters.gem.time.sleep"),
    ):
        adapter.fetch([])
    return adapter.board_reports


def _northwind(feed_urls) -> GemAdapter:
    return GemAdapter(feed_urls_path=feed_urls(["https://jobs.gem.com/northwind"]))


def test_adapter_is_a_board_reporter(feed_urls) -> None:
    assert isinstance(_northwind(feed_urls), BoardReporter)


def test_board_report_of_a_normal_board_is_complete(feed_urls) -> None:
    reports = _reports(_northwind(feed_urls), {"northwind": _batch_response(_list_data("a1", "b2"))})

    assert reports == [
        BoardReport(
            "gem_graphql/northwind",
            frozenset({"https://jobs.gem.com/northwind/a1", "https://jobs.gem.com/northwind/b2"}),
            True,
        )
    ]


def test_board_report_over_the_cap_is_incomplete_and_holds_every_url(feed_urls, monkeypatch) -> None:
    monkeypatch.setattr(GemAdapter, "_PER_BOARD_CAP", 2)

    (report,) = _reports(_northwind(feed_urls), {"northwind": _batch_response(_list_data("a1", "b2", "c3"))})

    assert report.complete is False
    assert report.urls == {f"https://jobs.gem.com/northwind/{i}" for i in ("a1", "b2", "c3")}


def test_board_report_with_errors_beside_data_is_incomplete(feed_urls) -> None:
    resp = MagicMock(status_code=200, history=[])
    resp.json.return_value = [{"data": _list_data("a1"), "errors": [{"message": "Partial."}]}]

    (report,) = _reports(_northwind(feed_urls), {"northwind": resp})

    assert report.complete is False
    assert report.urls == {"https://jobs.gem.com/northwind/a1"}


def test_board_report_with_a_posting_without_address_is_incomplete(feed_urls) -> None:
    (report,) = _reports(_northwind(feed_urls), {"northwind": _batch_response(_list_data("a1", ""))})

    assert report.complete is False
    assert report.urls == {"https://jobs.gem.com/northwind/a1"}


@pytest.mark.parametrize("bad", ["  ", True, 7, {"id": "a"}, ["a"]], ids=("blank", "bool", "int", "dict", "list"))
def test_a_posting_with_an_unusable_id_makes_the_report_incomplete_and_no_row(feed_urls, bad: object) -> None:
    adapter = _northwind(feed_urls)
    with (
        patch(
            "findajob.fetchers.adapters.gem.requests.post",
            side_effect=_fake_post({"northwind": _batch_response(_list_data("a1", bad))}),
        ),
        patch("findajob.fetchers.adapters.gem.time.sleep"),
    ):
        rows = adapter.fetch([])

    (report,) = adapter.board_reports
    assert report.complete is False
    assert report.urls == {"https://jobs.gem.com/northwind/a1"}
    assert [row["url"] for row in rows] == ["https://jobs.gem.com/northwind/a1"]


def test_board_report_of_an_empty_board_is_incomplete(feed_urls) -> None:
    (report,) = _reports(_northwind(feed_urls), {"northwind": _batch_response(_list_data())})

    assert report.complete is False
    assert report.urls == frozenset()


@pytest.mark.parametrize(
    "answer",
    [
        _batch_response({"oatsExternalJobPostings": {"jobPostings": []}, "jobBoardExternal": None}),
        _error_response(),
        MagicMock(status_code=404),
        MagicMock(status_code=500),
        MagicMock(status_code=200, json=MagicMock(side_effect=ValueError("bad json"))),
    ],
    ids=["missing-board", "errors-without-data", "404", "500", "bad-json"],
)
def test_no_board_report_when_the_list_call_fails(feed_urls, answer) -> None:
    assert _reports(_northwind(feed_urls), {"northwind": answer}) == []


def test_no_board_report_on_timeout(feed_urls) -> None:
    import requests as req

    adapter = _northwind(feed_urls)
    with patch("findajob.fetchers.adapters.gem.requests.post", side_effect=req.Timeout("slow")):
        adapter.fetch([])

    assert adapter.board_reports == []


def test_one_failed_board_does_not_affect_the_next(feed_urls) -> None:
    adapter = GemAdapter(
        feed_urls_path=feed_urls(["https://jobs.gem.com/contoso", "https://jobs.gem.com/northwind"]),
    )

    reports = _reports(
        adapter,
        {"contoso": MagicMock(status_code=500), "northwind": _batch_response(_list_data("a1"))},
    )

    assert [(r.board, r.complete) for r in reports] == [("gem_graphql/northwind", True)]


def test_second_fetch_starts_with_no_board_reports(feed_urls) -> None:
    adapter = _northwind(feed_urls)
    _reports(adapter, {"northwind": _batch_response(_list_data("a1"))})

    assert _reports(adapter, {"northwind": MagicMock(status_code=500)}) == []


def test_a_redirected_list_call_is_incomplete(feed_urls) -> None:
    answer = _batch_response(_list_data("a1"))
    answer.history = [MagicMock(status_code=307)]

    (report,) = _reports(_northwind(feed_urls), {"northwind": answer})

    assert report.complete is False
    assert report.urls == {"https://jobs.gem.com/northwind/a1"}


def test_a_list_with_one_address_twice_is_incomplete(feed_urls) -> None:
    (report,) = _reports(_northwind(feed_urls), {"northwind": _batch_response(_list_data("a1", "a1"))})

    assert report.complete is False
