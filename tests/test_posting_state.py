"""The words a page shows about a posting's state (#1485): one case per row of the rules."""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest

from findajob.posting_checks import PostingCheck
from findajob.web import posting_state
from tests.plain_copy import plain_copy_problems

TODAY = date(2026, 3, 20)
NOT_APPLIED = (
    "discovered",
    "enriched",
    "scored",
    "manual_review",
    "waitlisted",
    "prep_in_progress",
    "briefing_ready",
    "materials_drafted",
)
APPLIED_ONWARD = (
    "applied",
    "response_received",
    "interview",
    "offer",
    "not_selected",
    "withdrawn",
    "withdrawn_fallback",
)

CLOSED = "This posting has closed."
SINCE = "The posting has closed since you applied."


def _check(seen: str = "2026-03-20 08:00:00", missed: str | None = None, closed: str | None = None) -> PostingCheck:
    return PostingCheck("id-fp", "greenhouse/lakeside", seen, missed, closed)


def _closed() -> PostingCheck:
    return _check("2026-03-10 08:00:00", "2026-03-11 08:00:00", "2026-03-12 08:00:00")


def _line(stage: str = "scored", check: PostingCheck | None = None, **kw: object) -> str:
    return posting_state.job_line(stage, check=check, today=TODAY, tz="UTC", **kw)  # type: ignore[arg-type]


@pytest.mark.parametrize("stage", NOT_APPLIED)
def test_a_closed_job_not_yet_applied_gets_the_pill_and_the_line(stage: str) -> None:
    assert posting_state.row_pill(stage, closed_at="2026-03-12 08:00:00") == "Closed"
    assert _line(stage, _closed()) == CLOSED


@pytest.mark.parametrize("stage", APPLIED_ONWARD)
def test_an_applied_job_never_gets_the_pill(stage: str) -> None:
    assert posting_state.row_pill(stage, closed_at="2026-03-12 08:00:00") == ""
    assert _line(stage, _closed(), applied_at="2026-03-05 09:00:00") == SINCE
    assert _line(stage, _check()) == ""  # no "Still open" after applying


@pytest.mark.parametrize(
    ("applied_at", "expected"),
    [
        ("2026-03-05 09:00:00", SINCE),
        ("2026-03-11T07:59:59+00:00", SINCE),  # mixed stamp styles compare as times
        ("2026-03-11T08:00:00+00:00", ""),  # the first miss is not after it
        ("2026-03-11 09:00:00", ""),  # closed before applied
        (None, ""),
        ("not a time", ""),
    ],
)
def test_the_since_you_applied_line_needs_the_first_miss_after_applying(applied_at: str | None, expected: str) -> None:
    assert _line("applied", _closed(), applied_at=applied_at) == expected


@pytest.mark.parametrize("stage", ("scored", "applied"))
@pytest.mark.parametrize(
    "flags", ({"synthetic": True}, {"dupe": True}, {"archived": True}), ids=("synthetic", "duplicate", "archived")
)
def test_hidden_kinds_show_nothing(stage: str, flags: dict[str, bool]) -> None:
    assert posting_state.row_pill(stage, closed_at="2026-03-12 08:00:00", **flags) == ""
    assert _line(stage, _closed(), applied_at="2026-03-05 09:00:00", **flags) == ""
    assert _line(stage, _check(), **flags) == ""


def test_a_passed_on_job_shows_nothing() -> None:
    assert posting_state.row_pill("rejected", closed_at="2026-03-12 08:00:00") == ""
    assert _line("rejected", _closed()) == ""
    assert _line("rejected", _check()) == ""


@pytest.mark.parametrize(
    ("seen", "expected"),
    [
        ("2026-03-20 08:00:00", "Still open. Checked today."),
        ("2026-03-19 08:00:00", "Still open. Checked yesterday."),
        ("2026-03-18 08:00:00", "Still open. Checked 2 days ago."),
        ("2026-03-17 08:00:00", ""),
    ],
)
def test_still_open_lasts_two_local_days(seen: str, expected: str) -> None:
    assert _line("scored", _check(seen)) == expected


def test_the_day_is_counted_in_the_local_zone() -> None:
    # 03:00 UTC on the 18th is still the 17th in Los Angeles: three days, so nothing.
    check = _check("2026-03-18 03:00:00")
    assert posting_state.job_line("scored", check=check, today=TODAY, tz="America/Los_Angeles") == ""
    assert _line("scored", check) == "Still open. Checked 2 days ago."


def test_no_record_and_one_miss_show_nothing() -> None:
    assert _line("scored", None) == ""
    assert _line("scored", _check(missed="2026-03-20 09:00:00")) == ""
    assert posting_state.row_pill("scored", closed_at=None) == ""


def test_the_words_are_plain() -> None:
    words = [
        posting_state.row_pill("scored", closed_at="2026-03-12 08:00:00"),
        _line("scored", _closed()),
        _line("applied", _closed(), applied_at="2026-03-05 09:00:00"),
        _line("scored", _check()),
        _line("scored", _check("2026-03-19 08:00:00")),
        _line("scored", _check("2026-03-18 08:00:00")),
    ]
    assert all(words)
    for text in words:
        assert plain_copy_problems(text) == []
        assert "listing" not in text.lower()
        assert "may be" not in text.lower()


# ── posted again ──────────────────────────────────────────────────────────────

PILL = "Posted again on Mar 19"
LINE = "Posted again on Mar 19."
DRAFTS = "Posted again on Mar 19. Your drafts were written for the earlier posting."
OLD_TEXT = "Posted again on Mar 19. The job description here is from the earlier posting."


def _back(*, older: bool = False, **kw: str | None) -> PostingCheck:
    return replace(_check(**kw), posted_again_at="2026-03-19 08:00:00", text_is_older=older)


def _pill(stage: str = "scored", **kw: object) -> str:
    kw = {"posted_again_at": "2026-03-19 08:00:00", "today": TODAY, "tz": "UTC", **kw}
    return posting_state.row_pill(stage, **kw)  # type: ignore[arg-type]


@pytest.mark.parametrize("stage", NOT_APPLIED)
def test_a_job_that_came_back_says_when(stage: str) -> None:
    assert _pill(stage) == PILL
    assert _line(stage, _back()) == LINE


@pytest.mark.parametrize(
    ("older", "has_drafts", "expected"),
    [(False, False, LINE), (False, True, LINE), (True, True, DRAFTS), (True, False, OLD_TEXT)],
)
def test_the_line_says_what_is_from_the_earlier_posting(older: bool, has_drafts: bool, expected: str) -> None:
    assert _line("scored", _back(older=older), has_drafts=has_drafts) == expected


def test_with_no_stored_text_the_line_does_not_speak_of_one() -> None:
    assert _line("scored", _back(older=True), has_text=False) == LINE
    assert _line("scored", _back(older=True), has_text=False, has_drafts=True) == DRAFTS


def test_the_mark_outlasts_one_miss_and_old_sightings() -> None:
    assert _line("scored", _back(missed="2026-03-20 09:00:00")) == LINE
    assert _line("scored", _back(seen="2026-03-01 08:00:00")) == LINE


def test_closed_wins_over_posted_again() -> None:
    assert _pill(closed_at="2026-03-20 08:00:00") == "Closed"
    assert _line("scored", _back(missed="2026-03-19 09:00:00", closed="2026-03-20 08:00:00")) == CLOSED


@pytest.mark.parametrize("stage", (*APPLIED_ONWARD, "rejected"))
def test_an_applied_or_passed_job_shows_no_mark(stage: str) -> None:
    assert _pill(stage) == ""
    assert _line(stage, _back()) == ""


@pytest.mark.parametrize(
    "flags", ({"synthetic": True}, {"dupe": True}, {"archived": True}), ids=("synthetic", "duplicate", "archived")
)
def test_hidden_kinds_show_no_mark(flags: dict[str, bool]) -> None:
    assert _pill(**flags) == ""
    assert _line("scored", _back(), **flags) == ""


def test_the_posted_day_is_the_local_one() -> None:
    assert _pill(posted_again_at="2026-03-18 03:00:00", tz="America/Los_Angeles") == "Posted again on Mar 17"


def test_the_posted_again_words_are_plain() -> None:
    for text in (PILL, LINE, DRAFTS, OLD_TEXT):
        assert plain_copy_problems(text) == []
