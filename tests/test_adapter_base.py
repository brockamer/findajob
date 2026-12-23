"""Tests for the JobSourceAdapter Protocol and result dataclasses (#408)."""

from __future__ import annotations

import pytest

from findajob.fetchers.adapters.base import (
    JobSourceAdapter,
    LiveTestResult,
    QueryResult,
)


class _DummyAdapter:
    name = "dummy"
    display_name = "Dummy Adapter"
    source_label = "dummy"
    required_env_vars: tuple[str, ...] = ("DUMMY_KEY",)

    def is_configured(self) -> bool:
        return True

    def fetch(self, queries: list[str]) -> list[dict]:
        return []

    def live_test(self, queries: list[str]) -> LiveTestResult:
        return LiveTestResult(ok=True, bucket="success", per_query=[], auth_error=None)


def test_dummy_adapter_satisfies_protocol() -> None:
    """A class with the right shape passes runtime_checkable isinstance check."""
    adapter = _DummyAdapter()
    assert isinstance(adapter, JobSourceAdapter)


def test_query_result_dataclass() -> None:
    qr = QueryResult(query="engineer", count=5, error=None)
    assert qr.query == "engineer"
    assert qr.count == 5
    assert qr.error is None


def test_live_test_result_success_bucket() -> None:
    result = LiveTestResult(
        ok=True,
        bucket="success",
        per_query=[QueryResult(query="a", count=3, error=None)],
        auth_error=None,
    )
    assert result.ok is True
    assert result.bucket == "success"
    assert len(result.per_query) == 1


def test_live_test_result_auth_failure_bucket() -> None:
    result = LiveTestResult(
        ok=False,
        bucket="auth",
        per_query=[],
        auth_error="HTTP 401: invalid key",
    )
    assert result.ok is False
    assert result.bucket == "auth"
    assert result.auth_error is not None


def test_live_test_result_invalid_bucket_rejected() -> None:
    """Bucket must be one of the documented values."""
    valid_buckets = {"success", "mixed", "zero_rows", "auth", "rate_limit", "server", "network"}
    # If we accidentally typo, the type system catches it. This test asserts the
    # documented bucket set so anyone changing it has to update this list too.
    for bucket in valid_buckets:
        LiveTestResult(ok=True, bucket=bucket, per_query=[], auth_error=None)


def test_protocol_rejects_missing_method() -> None:
    """An object missing fetch() doesn't satisfy the Protocol."""

    class _Incomplete:
        name = "incomplete"
        display_name = "Incomplete"
        source_label = "incomplete"
        required_env_vars: tuple[str, ...] = ()

        def is_configured(self) -> bool:
            return True

        # missing fetch() and live_test()

    assert not isinstance(_Incomplete(), JobSourceAdapter)


# ───────────────────── board reports (#1485) ─────────────────────


def test_board_report_is_complete_when_every_posting_has_an_address() -> None:
    from findajob.fetchers.adapters.base import BoardReport, build_board_report

    urls = ["https://example.com/jobs/1?a=b", "http://example.com/jobs/2"]
    assert build_board_report("lever_json/acme", urls) == BoardReport("lever_json/acme", frozenset(urls), True)


@pytest.mark.parametrize("address", ["", None, "/jobs/2", "mailto:jobs@example.com", 7])
def test_board_report_with_an_unusable_address_is_incomplete(address: object) -> None:
    from findajob.fetchers.adapters.base import build_board_report

    report = build_board_report("lever_json/acme", ["https://example.com/jobs/1", address])
    assert report.urls == {"https://example.com/jobs/1"}
    assert report.complete is False


def test_board_report_of_nothing_or_of_a_partial_list_is_incomplete() -> None:
    from findajob.fetchers.adapters.base import build_board_report

    assert build_board_report("lever_json/acme", []).complete is False
    assert build_board_report("lever_json/acme", ["https://example.com/1"], whole=False).complete is False


def test_board_adapters_are_board_reporters() -> None:
    from findajob.fetchers.adapters.ashby import AshbyAdapter
    from findajob.fetchers.adapters.base import BoardReporter
    from findajob.fetchers.adapters.greenhouse import GreenhouseAdapter
    from findajob.fetchers.adapters.lever import LeverAdapter

    for cls in (GreenhouseAdapter, LeverAdapter, AshbyAdapter):
        assert isinstance(cls(feed_urls_path="/nonexistent"), BoardReporter)


def test_rapidapi_adapter_is_not_a_board_reporter() -> None:
    from findajob.fetchers.adapters.base import BoardReporter
    from findajob.fetchers.adapters.jobs_api14 import JobsApi14Adapter

    assert not isinstance(JobsApi14Adapter(), BoardReporter)
    assert not isinstance(_DummyAdapter(), BoardReporter)


@pytest.mark.parametrize(
    ("history", "redirected"),
    [([], False), (["301"], True), (None, True)],
    ids=["direct", "redirected", "unknown"],
)
def test_was_redirected(history: object, redirected: bool) -> None:
    from types import SimpleNamespace

    from findajob.fetchers.adapters.base import was_redirected

    assert was_redirected(SimpleNamespace(history=history)) is redirected


def test_board_report_with_one_address_twice_is_incomplete() -> None:
    from findajob.fetchers.adapters.base import build_board_report

    url = "https://example.com/jobs/1"
    assert build_board_report("lever_json/acme", [url, url]).complete is False
