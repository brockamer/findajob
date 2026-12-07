"""One reader for a job's stored posting text (#1512)."""

from __future__ import annotations

import pytest

from findajob.classification import is_fetch_placeholder
from findajob.web import job_story

PLACEHOLDERS = [
    "[No description available]",
    "[No URL available]",
    "[ERROR fetching JD: URL not allowed]",
    "[ERROR fetching JD: HTTPSConnectionPool(host='x', port=443): Read timed out.]",
    "[LinkedIn JD unavailable — no api_id or get request failed]",
]


@pytest.mark.parametrize("text", PLACEHOLDERS)
def test_placeholder_is_detected_and_read_as_empty(text: str) -> None:
    assert is_fetch_placeholder(text)
    assert is_fetch_placeholder(f"  {text}\n")
    assert job_story.posting_text(text) == ""


@pytest.mark.parametrize("raw", [None, "", "   \n\t "])
def test_blank_reads_as_empty(raw: str | None) -> None:
    assert job_story.posting_text(raw) == ""
    assert not is_fetch_placeholder(raw)


def test_real_text_is_returned_stripped() -> None:
    assert job_story.posting_text("\n  We build things.\n\nYou will own reports.  \n") == (
        "We build things.\n\nYou will own reports."
    )


def test_text_that_only_starts_with_a_bracket_is_kept() -> None:
    text = "[Remote] Senior Planner\nYou will plan the work.\n[No description available]"
    assert not is_fetch_placeholder(text)
    assert job_story.posting_text(text) == text


def test_an_error_line_with_a_newline_in_its_message_is_a_placeholder() -> None:
    """The fetch stores the exception text as-is, and some messages span lines (#1512)."""
    raw = "[ERROR fetching JD: connection reset\nwhile reading the response]"
    assert is_fetch_placeholder(raw)
    assert job_story.posting_text(raw) == ""
