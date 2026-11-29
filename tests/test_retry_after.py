"""The shared Retry-After parser (#1140).

RFC 9110 §10.2.3 allows ``Retry-After`` to carry either delay-seconds or an
HTTP-date. Every adapter used to call ``int()`` on the header, which raises
``ValueError`` on the date form and, uncaught, aborted the nightly triage.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path

import pytest

from findajob.fetchers.retry_after import retry_after_seconds


def test_integer_seconds() -> None:
    assert retry_after_seconds({"Retry-After": "7"}) == 7


def test_missing_header_uses_default() -> None:
    assert retry_after_seconds({}) == 10
    assert retry_after_seconds({}, default=3) == 3


def test_value_is_capped() -> None:
    assert retry_after_seconds({"Retry-After": "9999"}) == 60
    assert retry_after_seconds({"Retry-After": "9999"}, cap=5) == 5


def test_huge_digit_string_is_capped_not_raised() -> None:
    assert retry_after_seconds({"Retry-After": "9" * 5000}) == 60


def test_http_date_gives_a_sane_wait() -> None:
    when = datetime.now(UTC) + timedelta(seconds=30)
    wait = retry_after_seconds({"Retry-After": format_datetime(when, usegmt=True)})
    assert 25 <= wait <= 31


def test_http_date_far_in_future_is_capped() -> None:
    when = datetime.now(UTC) + timedelta(hours=2)
    assert retry_after_seconds({"Retry-After": format_datetime(when, usegmt=True)}) == 60


def test_http_date_in_the_past_is_zero() -> None:
    assert retry_after_seconds({"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}) == 0


@pytest.mark.parametrize("raw", ["soon", "", "  ", "-5", "1.5e3", "nan"])
def test_unparseable_values_use_default(raw: str) -> None:
    assert retry_after_seconds({"Retry-After": raw}) == 10


def test_no_adapter_parses_retry_after_with_int() -> None:
    """Every fetcher goes through the helper; none calls int() on the header."""
    root = Path(__file__).resolve().parents[1] / "src" / "findajob" / "fetchers"
    offenders = [
        f"{path.relative_to(root)}:{n}"
        for path in sorted(root.rglob("*.py"))
        for n, line in enumerate(path.read_text().splitlines(), 1)
        if re.search(r"int\([^)]*Retry-After", line)
    ]
    assert offenders == []
