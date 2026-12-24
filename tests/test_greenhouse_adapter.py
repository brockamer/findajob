"""Unit tests for GreenhouseAdapter (#410.1)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

from findajob.fetchers.adapters.greenhouse import GreenhouseAdapter


@pytest.fixture
def feed_urls(tmp_path: Path):
    def _write(urls: list[str]) -> str:
        p = tmp_path / "feed_urls.txt"
        p.write_text("\n".join(urls) + "\n")
        return str(p)

    return _write


# ───────────────────── is_configured ─────────────────────


def test_is_configured_true_when_greenhouse_url_present(feed_urls) -> None:
    adapter = GreenhouseAdapter(feed_urls_path=feed_urls(["https://boards.greenhouse.io/anthropic"]))
    assert adapter.is_configured() is True


def test_is_configured_false_when_no_greenhouse_url(feed_urls) -> None:
    adapter = GreenhouseAdapter(feed_urls_path=feed_urls(["https://jobs.lever.co/zoox"]))
    assert adapter.is_configured() is False


def test_is_configured_false_when_file_missing(tmp_path: Path) -> None:
    assert GreenhouseAdapter(feed_urls_path=str(tmp_path / "nope.txt")).is_configured() is False


# ───────────────────── slug extraction (7 canonical cases) ─────────────────────


class TestSlugExtraction:
    """Ported verbatim from the now-deleted tests/test_fetchers_greenhouse_slug.py
    so AC #4 (no test loss) is satisfied. These exercise the adapter's private
    _parse_slugs() directly rather than the function-style fetcher."""

    def test_classic_boards_subdomain_with_rss_suffix(self, feed_urls) -> None:
        slugs = GreenhouseAdapter(
            feed_urls_path=feed_urls(["https://boards.greenhouse.io/anthropic/jobs.rss"])
        )._parse_slugs()
        assert slugs == ["anthropic"]

    def test_eu_boards_subdomain(self, feed_urls) -> None:
        slugs = GreenhouseAdapter(
            feed_urls_path=feed_urls(["https://boards.eu.greenhouse.io/somecorp/jobs.rss"])
        )._parse_slugs()
        assert slugs == ["somecorp"]

    def test_job_boards_subdomain_bare_slug(self, feed_urls) -> None:
        slugs = GreenhouseAdapter(feed_urls_path=feed_urls(["https://job-boards.greenhouse.io/xai"]))._parse_slugs()
        assert slugs == ["xai"]

    def test_job_boards_eu_subdomain_bare_slug(self, feed_urls) -> None:
        slugs = GreenhouseAdapter(
            feed_urls_path=feed_urls(["https://job-boards.eu.greenhouse.io/nscaleoperationsukltd"])
        )._parse_slugs()
        assert slugs == ["nscaleoperationsukltd"]

    def test_classic_boards_subdomain_bare_slug(self, feed_urls) -> None:
        slugs = GreenhouseAdapter(feed_urls_path=feed_urls(["https://boards.greenhouse.io/asteralabs"]))._parse_slugs()
        assert slugs == ["asteralabs"]

    def test_dedupes_same_slug_across_url_shapes(self, feed_urls) -> None:
        slugs = GreenhouseAdapter(
            feed_urls_path=feed_urls(
                [
                    "https://job-boards.greenhouse.io/xai",
                    "https://boards.greenhouse.io/xai/jobs.rss",
                ]
            )
        )._parse_slugs()
        assert slugs == ["xai"]

    def test_mixed_feed_file_parses_all_shapes(self, feed_urls) -> None:
        slugs = GreenhouseAdapter(
            feed_urls_path=feed_urls(
                [
                    "# Tier 1",
                    "https://boards.greenhouse.io/anthropic/jobs.rss",
                    "https://job-boards.greenhouse.io/xai",
                    "https://job-boards.eu.greenhouse.io/nscaleoperationsukltd",
                    "https://boards.greenhouse.io/asteralabs",
                    "# non-Greenhouse URL is ignored",
                    "https://jobs.ashbyhq.com/openai",
                ]
            )
        )._parse_slugs()
        assert set(slugs) == {"anthropic", "xai", "nscaleoperationsukltd", "asteralabs"}


# ───────────────────── fetch() happy path ─────────────────────


def test_fetch_returns_normalized_rows(feed_urls) -> None:
    fake_response = MagicMock(status_code=200)
    fake_response.json.return_value = {
        "jobs": [
            {
                "title": "Software Engineer",
                "company_name": "Anthropic",
                "absolute_url": "https://boards.greenhouse.io/anthropic/jobs/123",
                "location": {"name": "San Francisco, CA"},
                "content": "<p>Join us.</p>",
            }
        ]
    }
    with patch("findajob.fetchers.adapters.greenhouse.requests.get", return_value=fake_response):
        rows = GreenhouseAdapter(feed_urls_path=feed_urls(["https://boards.greenhouse.io/anthropic"])).fetch([])
    assert len(rows) == 1
    assert rows[0]["source"] == "greenhouse_json"
    assert rows[0]["title"] == "Software Engineer"
    assert rows[0]["company"] == "Anthropic"
    assert rows[0]["url"] == "https://boards.greenhouse.io/anthropic/jobs/123"
    # Raw HTML preserved at fetch time; pandoc conversion happens later in fetch_jd().
    assert "<p>" in rows[0]["description"]


def test_fetch_company_falls_back_to_slug_when_company_name_missing(feed_urls) -> None:
    """When the API omits company_name (some boards don't populate it), the
    adapter should fall back to the slug — matches the legacy
    fetch_greenhouse_jobs behavior at __init__.py:213."""
    fake_response = MagicMock(status_code=200)
    fake_response.json.return_value = {
        "jobs": [
            {
                "title": "Engineer",
                "company_name": "",
                "absolute_url": "https://boards.greenhouse.io/asteralabs/jobs/9",
                "location": None,
                "content": "",
            }
        ]
    }
    with patch("findajob.fetchers.adapters.greenhouse.requests.get", return_value=fake_response):
        rows = GreenhouseAdapter(feed_urls_path=feed_urls(["https://boards.greenhouse.io/asteralabs"])).fetch([])
    assert rows[0]["company"] == "asteralabs"


def test_fetch_skips_non_200(feed_urls) -> None:
    """403/500 responses log and skip rather than raise — matches legacy
    behavior. fetch() returns [] for the only configured slug."""
    fake_response = MagicMock(status_code=403)
    with patch("findajob.fetchers.adapters.greenhouse.requests.get", return_value=fake_response):
        rows = GreenhouseAdapter(feed_urls_path=feed_urls(["https://boards.greenhouse.io/anthropic"])).fetch([])
    assert rows == []


# ───────────────────── live_test() buckets ─────────────────────


def test_live_test_success_bucket(feed_urls) -> None:
    fake_response = MagicMock(status_code=200)
    fake_response.json.return_value = {"jobs": [{"id": 1}, {"id": 2}]}
    with patch("findajob.fetchers.adapters.greenhouse.requests.get", return_value=fake_response):
        result = GreenhouseAdapter(feed_urls_path=feed_urls(["https://boards.greenhouse.io/anthropic"])).live_test([])
    assert result.ok is True
    assert result.bucket == "success"
    assert result.per_query[0].count == 2


def test_live_test_zero_rows_bucket(feed_urls) -> None:
    fake_response = MagicMock(status_code=200)
    fake_response.json.return_value = {"jobs": []}
    with patch("findajob.fetchers.adapters.greenhouse.requests.get", return_value=fake_response):
        result = GreenhouseAdapter(feed_urls_path=feed_urls(["https://boards.greenhouse.io/anthropic"])).live_test([])
    assert result.ok is True
    assert result.bucket == "zero_rows"


def test_live_test_auth_bucket_on_404(feed_urls) -> None:
    """Greenhouse is public — no real auth bucket. We surface invalid slugs as
    'auth' so the form renders the same error card it does for RapidAPI 401/403."""
    fake_response = MagicMock(status_code=404)
    with patch("findajob.fetchers.adapters.greenhouse.requests.get", return_value=fake_response):
        result = GreenhouseAdapter(feed_urls_path=feed_urls(["https://boards.greenhouse.io/typo-slug"])).live_test([])
    assert result.ok is False
    assert result.bucket == "auth"


def test_live_test_network_bucket(feed_urls) -> None:
    import requests as req

    with patch("findajob.fetchers.adapters.greenhouse.requests.get", side_effect=req.RequestException("dns fail")):
        result = GreenhouseAdapter(feed_urls_path=feed_urls(["https://boards.greenhouse.io/anthropic"])).live_test([])
    assert result.ok is False
    assert result.bucket == "network"


def test_live_test_auth_bucket_when_no_slugs_configured(tmp_path: Path) -> None:
    """is_configured() being False is upstream of live_test, but live_test should
    still return a structured failure rather than raising if called against an
    unconfigured adapter."""
    result = GreenhouseAdapter(feed_urls_path=str(tmp_path / "nope.txt")).live_test([])
    assert result.ok is False
    assert result.bucket == "auth"
    assert "No Greenhouse URLs" in (result.auth_error or "")


# ───────────────────── board reports (#1485) ─────────────────────


def _posting(n: int) -> dict:
    return {"title": f"Role {n}", "absolute_url": f"https://boards.greenhouse.io/acme/jobs/{n}?src=feed"}


def _answer(postings: list, status: int = 200) -> MagicMock:
    response = MagicMock(status_code=status, headers={}, history=[])
    response.json.return_value = {"jobs": postings}
    return response


def _fetch(adapter: GreenhouseAdapter, *answers: object) -> tuple[list[dict], MagicMock]:
    """One ``fetch()`` with the network, the sleeps and the event log replaced."""
    with (
        patch("findajob.fetchers.adapters.greenhouse.requests.get", side_effect=list(answers)),
        patch("findajob.fetchers.adapters.greenhouse.time.sleep"),
        patch("findajob.fetchers.adapters.greenhouse.log_event") as events,
    ):
        return adapter.fetch([]), events


def _boards(feed_urls, *slugs: str) -> GreenhouseAdapter:
    return GreenhouseAdapter(feed_urls_path=feed_urls([f"https://boards.greenhouse.io/{slug}" for slug in slugs]))


def test_good_board_gives_one_complete_report_with_raw_urls(feed_urls) -> None:
    adapter = _boards(feed_urls, "acme")
    rows, _ = _fetch(adapter, _answer([_posting(1), _posting(2)]))
    [report] = adapter.board_reports
    assert report.board == "greenhouse_json/acme"
    assert report.urls == {
        "https://boards.greenhouse.io/acme/jobs/1?src=feed",
        "https://boards.greenhouse.io/acme/jobs/2?src=feed",
    }
    assert report.complete is True
    assert len(rows) == 2


@pytest.mark.parametrize("status", [404, 500])
def test_error_status_gives_no_report(feed_urls, status: int) -> None:
    adapter = _boards(feed_urls, "acme")
    _fetch(adapter, _answer([], status=status))
    assert adapter.board_reports == []


def test_timeout_gives_no_report(feed_urls) -> None:
    adapter = _boards(feed_urls, "acme")
    _fetch(adapter, requests.exceptions.Timeout("slow"), requests.exceptions.Timeout("slow"))
    assert adapter.board_reports == []


def test_bad_json_gives_no_report(feed_urls) -> None:
    adapter = _boards(feed_urls, "acme")
    response = _answer([])
    response.json.side_effect = ValueError("not json")
    _fetch(adapter, response)
    assert adapter.board_reports == []


def test_empty_board_is_incomplete(feed_urls) -> None:
    adapter = _boards(feed_urls, "acme")
    _fetch(adapter, _answer([]))
    [report] = adapter.board_reports
    assert report.urls == frozenset()
    assert report.complete is False


@pytest.mark.parametrize("address", ["", None])
def test_posting_without_url_makes_the_list_incomplete(feed_urls, address: str | None) -> None:
    adapter = _boards(feed_urls, "acme")
    _fetch(adapter, _answer([_posting(1), {"title": "No address", "absolute_url": address}, _posting(3)]))
    [report] = adapter.board_reports
    assert report.urls == {
        "https://boards.greenhouse.io/acme/jobs/1?src=feed",
        "https://boards.greenhouse.io/acme/jobs/3?src=feed",
    }
    assert report.complete is False


def test_malformed_posting_midway_gives_no_report(feed_urls) -> None:
    adapter = _boards(feed_urls, "acme")
    rows, _ = _fetch(adapter, _answer([_posting(1), "not a posting", _posting(3)]))
    assert adapter.board_reports == []
    assert len(rows) == 1


def test_failed_board_does_not_affect_the_next(feed_urls) -> None:
    adapter = _boards(feed_urls, "acme", "globex")
    _fetch(adapter, _answer([], status=404), _answer([_posting(1)]))
    [report] = adapter.board_reports
    assert report.board == "greenhouse_json/globex"
    assert report.complete is True


def test_second_fetch_starts_clean(feed_urls) -> None:
    adapter = _boards(feed_urls, "acme")
    assert adapter.board_reports == []
    _fetch(adapter, _answer([_posting(1)]))
    _fetch(adapter, _answer([], status=404))
    assert adapter.board_reports == []


@pytest.mark.parametrize(
    ("total", "complete"), [(3, False), (1, False), (2, True), (None, False), ("2", False), ("3", False), (2.0, False)]
)
def test_meta_total_that_differs_from_the_count_is_incomplete(feed_urls, total: object, complete: bool) -> None:
    adapter = _boards(feed_urls, "acme")
    response = _answer([_posting(1), _posting(2)])
    response.json.return_value = {**response.json.return_value, "meta": {"total": total}}
    _fetch(adapter, response)
    [report] = adapter.board_reports
    assert report.complete is complete


@pytest.mark.parametrize("meta", [["total"], None, "2"])
def test_a_meta_that_is_not_an_object_is_incomplete_without_an_error(feed_urls, meta: object) -> None:
    adapter = _boards(feed_urls, "acme")
    response = _answer([_posting(1)])
    response.json.return_value = {**response.json.return_value, "meta": meta}
    _, events = _fetch(adapter, response)
    assert [c.args[0] for c in events.call_args_list] == ["greenhouse_fetch"]
    assert adapter.board_reports[0].complete is False


@pytest.mark.parametrize("extra", [{}, {"meta": {}}], ids=["no-meta", "no-total"])
def test_an_absent_meta_or_total_can_be_complete(feed_urls, extra: dict) -> None:
    adapter = _boards(feed_urls, "acme")
    response = _answer([_posting(1)])
    response.json.return_value = {**response.json.return_value, **extra}
    _fetch(adapter, response)
    assert adapter.board_reports[0].complete is True


def test_a_boolean_total_is_not_a_count(feed_urls) -> None:
    adapter = _boards(feed_urls, "acme")
    response = _answer([_posting(1)])
    response.json.return_value = {**response.json.return_value, "meta": {"total": True}}
    _fetch(adapter, response)
    assert adapter.board_reports[0].complete is False


def test_a_redirected_list_is_incomplete(feed_urls) -> None:
    adapter = _boards(feed_urls, "acme")
    response = _answer([_posting(1)])
    response.history = [MagicMock(status_code=301)]
    rows, _ = _fetch(adapter, response)
    assert adapter.board_reports[0].complete is False
    assert len(rows) == 1


def test_a_list_with_one_address_twice_is_incomplete(feed_urls) -> None:
    adapter = _boards(feed_urls, "acme")
    _fetch(adapter, _answer([_posting(1), _posting(1)]))
    assert adapter.board_reports[0].complete is False
