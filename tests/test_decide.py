"""The decide deck's model: progress, next-search words, check reasons and the card (#1402, D4 to D8)."""

from __future__ import annotations

import ast
import inspect
import sqlite3
from datetime import date, datetime
from pathlib import Path

import pytest

from findajob.web import decide, job_actions
from tests.job_page_seed import add_stage, make_base, seed_job
from tests.plain_copy import plain_copy_problems


@pytest.fixture(autouse=True)
def _utc(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the stack's zone: ``local_zoneinfo`` reads ``TZ`` from the environment on each call."""
    monkeypatch.setenv("TZ", "UTC")


# ── progress ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("passed", "unskipped", "want"),
    [
        (0, 6, (1, 6)),  # a fresh visit
        (1, 5, (2, 6)),  # one choice
        (2, 4, (3, 6)),  # one choice and one skip
        (2, 5, (3, 7)),  # an arrival mid-session raises only the total
        (0, 7, (1, 7)),
        (6, 0, (6, 6)),  # nothing left to show: the position never passes the total
        (0, 0, (1, 1)),
    ],
)
def test_progress(passed, unskipped, want):
    assert decide.progress(passed, unskipped) == want


def test_progress_none_is_a_fresh_visit():
    assert decide.progress(None, 6) == (1, 6)


def test_an_arrival_never_lowers_the_position_and_raises_only_the_total():
    for passed in range(12):
        for unskipped in range(1, 12):
            before_pos, before_total = decide.progress(passed, unskipped)
            after_pos, after_total = decide.progress(passed, unskipped + 1)
            assert after_pos >= before_pos, (passed, unskipped)
            assert after_total == before_total + 1, (passed, unskipped)


@pytest.mark.parametrize("unskipped", range(1, 8))
def test_each_card_passed_moves_the_position_on_by_one(unskipped):
    # A choice or a skip takes one card out of the unskipped queue and adds one to the count passed.
    pos, total = decide.progress(0, unskipped)
    for step in range(1, unskipped):
        new_pos, new_total = decide.progress(step, unskipped - step)
        assert new_pos == pos + step
        assert new_total == total


def test_progress_text_is_plain():
    assert decide.progress_text(2, 6) == "2 of 6"


# ── when the next search runs ──────────────────────────────────────────────────

_THURSDAY_10AM = datetime(2026, 3, 12, 10, 0)  # a Thursday


@pytest.mark.parametrize(
    ("cron", "now", "want"),
    [
        ("0 21 * * *", _THURSDAY_10AM, "tonight at 9:00 PM"),
        ("0 15 * * *", _THURSDAY_10AM, "today at 3:00 PM"),
        ("0 2 * * *", _THURSDAY_10AM, "tonight at 2:00 AM"),  # after midnight reads as tonight (Q8)
        ("0 0 * * *", _THURSDAY_10AM, "tonight at midnight"),  # 00:00 reads "midnight", never "12:00 AM"
        ("0 0 * * 2", _THURSDAY_10AM, "on Tuesday at midnight"),
        ("30 0 * * *", _THURSDAY_10AM, "tonight at 12:30 AM"),  # control: only exactly 00:00 is "midnight"
        # A 00:00 run a day away, and on a named date: the two branches that build the words from the date.
        ("0 0 * * 3", datetime(2026, 3, 10, 1, 0), "tomorrow at midnight"),  # Tuesday 01:00, run Wednesday 00:00
        ("0 0 5 1 *", datetime(2026, 12, 1, 10, 0), "on Jan 5 at midnight"),
        ("0 8 * * *", _THURSDAY_10AM, "tomorrow at 8:00 AM"),
        ("0 2 * * 2", _THURSDAY_10AM, "on Tuesday at 2:00 AM"),
        ("30 4 * * *", datetime(2026, 3, 12, 1, 0), "tonight at 4:30 AM"),  # before 5 AM, the same day
        ("0 6 * * *", datetime(2026, 3, 12, 1, 0), "today at 6:00 AM"),
        ("0 2 12 4 *", _THURSDAY_10AM, "on Apr 12 at 2:00 AM"),
        # Before 5 AM it is still last night: a 2:00 AM run the next day is about 25 hours away.
        ("0 2 * * 3", datetime(2026, 3, 10, 1, 0), "tomorrow at 2:00 AM"),  # Tuesday 01:00, run Wednesday 02:00
        ("0 2 * * 3", datetime(2026, 3, 10, 5, 0), "tonight at 2:00 AM"),  # from 5 AM, the coming night
        ("0 2 * * *", datetime(2026, 3, 12, 1, 0), "tonight at 2:00 AM"),  # the same day, 01:00 to 02:00
        ("0 2 * * *", datetime(2026, 3, 12, 23, 0), "tonight at 2:00 AM"),
        # "Tonight" at 01:00 means the night in progress, so a 9 PM run that day is "today".
        ("0 21 * * *", datetime(2026, 3, 12, 1, 0), "today at 9:00 PM"),
        # The year is left out of a date unless the run is more than 300 days away, even in one calendar year.
        ("0 2 1 1 *", datetime(2026, 12, 1, 10, 0), "on Jan 1 at 2:00 AM"),
        ("0 2 11 3 *", datetime(2026, 3, 12, 10, 0), "on Mar 11, 2027 at 2:00 AM"),  # 364 days away
        ("0 2 20 12 *", datetime(2026, 1, 2, 10, 0), "on Dec 20, 2026 at 2:00 AM"),  # 352 days, the same year
        ("0 2 29 10 *", datetime(2026, 1, 2, 10, 0), "on Oct 29 at 2:00 AM"),  # exactly 300 days
        ("0 2 30 10 *", datetime(2026, 1, 2, 10, 0), "on Oct 30, 2026 at 2:00 AM"),  # 301 days
    ],
)
def test_next_search_words(monkeypatch, cron, now, want):
    monkeypatch.setenv("FINDAJOB_TRIAGE_SCHEDULE", cron)
    monkeypatch.delenv("FINDAJOB_TRIAGE_ENABLED", raising=False)
    out = decide.next_search_words(now)
    assert out == want
    assert "UTC" not in out
    assert "/" not in out


def test_next_search_words_none_when_disabled_or_unparsed(monkeypatch):
    monkeypatch.setenv("FINDAJOB_TRIAGE_SCHEDULE", "0 21 * * *")
    monkeypatch.setenv("FINDAJOB_TRIAGE_ENABLED", "false")
    assert decide.next_search_words(_THURSDAY_10AM) is None
    monkeypatch.setenv("FINDAJOB_TRIAGE_ENABLED", "true")
    monkeypatch.setenv("FINDAJOB_TRIAGE_SCHEDULE", "*/30 * * * *")
    assert decide.next_search_words(_THURSDAY_10AM) is None


def test_end_and_first_run_sentences(monkeypatch):
    assert (
        decide.end_text("tonight at 9:00 PM") == "That's everything for now. The next search runs tonight at 9:00 PM."
    )
    assert decide.end_text(None) == "That's everything for now."
    assert decide.first_run_text("tomorrow at 8:00 AM") == (
        "Your first search hasn't run yet. It runs tomorrow at 8:00 AM."
    )
    assert decide.first_run_text(None) == "Your first search hasn't run yet."
    assert decide.skipped_text(1) == "You skipped 1 job."
    assert decide.skipped_text(3) == "You skipped 3 jobs."


# ── why a job needs a check ────────────────────────────────────────────────────

_LONG_POSTING = "Coordinate weekly deliveries across two warehouses. " * 20


@pytest.mark.parametrize(
    ("flag", "jd", "score", "want"),
    [
        ("Scorer timeout", "x" * 10, None, job_actions.LINE_TOO_SHORT),
        ("Scorer timeout", _LONG_POSTING, None, decide.CHECK_FAILED),
        ("Scorer failed: timeout (n/a)", _LONG_POSTING, None, decide.CHECK_FAILED),
        ("Validation: missing field", _LONG_POSTING, None, decide.CHECK_FAILED),
        (None, _LONG_POSTING, None, decide.CHECK_FAILED),
        ("", _LONG_POSTING, None, decide.CHECK_FAILED),
        ("Ambiguous title, JD absent", _LONG_POSTING, 5, decide.CHECK_UNSURE),
        ("Ambiguous title, JD absent", _LONG_POSTING, None, decide.CHECK_UNSURE),
        (None, _LONG_POSTING, 6, decide.CHECK_UNSURE),
    ],
)
def test_check_reason(flag, jd, score, want):
    out = decide.check_reason(flag, jd, score)
    assert out == want
    assert "Scorer" not in out
    assert "Validation" not in out
    assert "JD" not in out
    assert "manual" not in out.lower()
    assert plain_copy_problems(out) == []


def test_the_new_check_sentences_are_the_approved_ones():
    assert decide.CHECK_FAILED == "findajob couldn't finish judging this one. Have a look yourself."
    assert decide.CHECK_UNSURE == "findajob wasn't sure about this one. Have a look yourself."


# ── the card's facts ───────────────────────────────────────────────────────────


@pytest.fixture
def base(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return make_base(tmp_path, monkeypatch)


def _db(base: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(base / "pipeline.db")
    conn.row_factory = sqlite3.Row
    return conn


def _row(conn: sqlite3.Connection, fp: str) -> sqlite3.Row:
    return conn.execute("SELECT * FROM jobs WHERE fingerprint = ?", (fp,)).fetchone()


def test_applied_before_line_with_a_date(base: Path):
    seed_job(base, fingerprint="new", relevance_score=8)
    old = seed_job(base, fingerprint="old", stage="applied", title="Dock Supervisor")
    add_stage(base, old, "applied", at="2026-03-01 12:00:00")
    conn = _db(base)
    try:
        line = decide.applied_before_line(conn, _row(conn, "new"), today=date(2026, 3, 13))
    finally:
        conn.close()
    assert line == "You applied here before: Dock Supervisor, 12 days ago."
    assert "applied_before" not in line


def test_applied_before_line_with_the_history_given_is_the_same_and_does_not_fetch_it(
    base: Path, monkeypatch: pytest.MonkeyPatch
):
    seed_job(base, fingerprint="new", relevance_score=8)
    old = seed_job(base, fingerprint="old", stage="applied", title="Dock Supervisor")
    add_stage(base, old, "applied", at="2026-03-01 12:00:00")
    seed_job(base, fingerprint="solo", company="Harbor Freight Co-op", title="Yard Lead")
    conn = _db(base)
    try:
        plain = {
            fp: decide.applied_before_line(conn, _row(conn, fp), today=date(2026, 3, 13)) for fp in ("new", "solo")
        }
        history = decide.fetch_company_history(conn)

        def boom(db):
            raise AssertionError("fetch_company_history was called")

        monkeypatch.setattr(decide, "fetch_company_history", boom)
        given = {
            fp: decide.applied_before_line(conn, _row(conn, fp), today=date(2026, 3, 13), company_history=history)
            for fp in ("new", "solo")
        }
    finally:
        conn.close()
    assert plain["new"] == "You applied here before: Dock Supervisor, 12 days ago."
    assert plain["solo"] == ""
    assert given == plain


def test_applied_before_line_today_yesterday_and_future(base: Path):
    seed_job(base, fingerprint="new")
    old = seed_job(base, fingerprint="old", stage="applied", title="Dock Supervisor")
    add_stage(base, old, "applied", at="2026-03-13 12:00:00")
    conn = _db(base)
    try:
        row = _row(conn, "new")
        assert decide.applied_before_line(conn, row, today=date(2026, 3, 13)) == (
            "You applied here before: Dock Supervisor, today."
        )
        assert decide.applied_before_line(conn, row, today=date(2026, 3, 14)) == (
            "You applied here before: Dock Supervisor, yesterday."
        )
        assert decide.applied_before_line(conn, row, today=date(2026, 3, 12)) == (
            "You applied here before: Dock Supervisor, today."
        )
    finally:
        conn.close()


def test_applied_before_line_counts_the_day_in_the_stacks_zone(base: Path):
    seed_job(base, fingerprint="new")
    old = seed_job(base, fingerprint="old", stage="applied", title="Dock Supervisor")
    # 00:30 UTC on the 13th is 17:30 on the 12th in Los Angeles (daylight time began on the 8th).
    add_stage(base, old, "applied", at="2026-03-13 00:30:00")
    conn = _db(base)
    try:
        row = _row(conn, "new")
        same_day = decide.applied_before_line(conn, row, today=date(2026, 3, 12), tz="America/Los_Angeles")
        next_day = decide.applied_before_line(conn, row, today=date(2026, 3, 13), tz="America/Los_Angeles")
        in_utc = decide.applied_before_line(conn, row, today=date(2026, 3, 13), tz="UTC")
    finally:
        conn.close()
    assert same_day == "You applied here before: Dock Supervisor, today."
    assert next_day == "You applied here before: Dock Supervisor, yesterday."
    assert in_utc == "You applied here before: Dock Supervisor, today."  # the UTC day is the 13th


def test_applied_before_line_without_a_date_or_a_sibling(base: Path):
    seed_job(base, fingerprint="new", company="Harbor Freight Co-op")
    seed_job(base, fingerprint="elsewhere", company="Lakeside Supply", stage="applied", title="Other")
    conn = _db(base)
    try:
        assert decide.applied_before_line(conn, _row(conn, "new"), today=date(2026, 3, 13)) == ""
    finally:
        conn.close()
    seed_job(base, fingerprint="old", company="Harbor Freight Co-op", stage="applied", title="Dock Supervisor")
    conn = _db(base)
    try:
        line = decide.applied_before_line(conn, _row(conn, "new"), today=date(2026, 3, 13))
    finally:
        conn.close()
    assert line == "You applied here before: Dock Supervisor."
    assert "ago" not in line


def test_applied_before_line_names_the_newest(base: Path):
    seed_job(base, fingerprint="new")
    a = seed_job(base, fingerprint="a", stage="applied", title="Older Role")
    b = seed_job(base, fingerprint="b", stage="applied", title="Newer Role")
    add_stage(base, a, "applied", at="2026-02-01 12:00:00")
    add_stage(base, b, "applied", at="2026-03-05 12:00:00")
    conn = _db(base)
    try:
        line = decide.applied_before_line(conn, _row(conn, "new"), today=date(2026, 3, 13))
    finally:
        conn.close()
    assert line == "You applied here before: Newer Role, 8 days ago."


def test_card_facts(base: Path):
    seed_job(
        base,
        fingerprint="c",
        location="Springfield",
        remote_status="Hybrid",
        created_at="2026-03-12T14:00:00+00:00",
        comp_estimate="$50k to $60k",
        known_contacts="Pat Example (Dock Lead)",
        strengths_alignment="Ran shipping for two sites.",
    )
    conn = _db(base)
    try:
        facts = decide.card_facts(conn, _row(conn, "c"), group="match", today=date(2026, 3, 13))
    finally:
        conn.close()
    assert facts.place == "Springfield"
    assert facts.work_mode == "Hybrid"
    assert facts.found == "Found yesterday"
    assert facts.pay == "$50k to $60k"
    assert facts.people == decide.PEOPLE_YOU_KNOW == "People you know"
    assert facts.why == "Ran shipping for two sites."
    assert facts.applied_before == ""


def test_card_facts_of_a_check_card_have_no_why(base: Path):
    seed_job(
        base,
        fingerprint="c",
        created_at="2026-03-12T14:00:00+00:00",
        strengths_alignment="Ran shipping for two sites.",
    )
    conn = _db(base)
    try:
        facts = decide.card_facts(conn, _row(conn, "c"), group="check", today=date(2026, 3, 13))
    finally:
        conn.close()
    assert facts.why == ""
    assert facts.found == "Found yesterday"


def test_card_facts_leave_out_what_is_empty_and_never_show_a_number(base: Path):
    seed_job(
        base,
        fingerprint="c",
        location="Remote",
        remote_status="Remote",
        comp_estimate="",
        known_contacts=None,
        strengths_alignment="Hard reject: title",
        relevance_score=8,
    )
    conn = _db(base)
    try:
        facts = decide.card_facts(conn, _row(conn, "c"), group="match", today=date(2026, 3, 13))
    finally:
        conn.close()
    assert facts.work_mode == ""
    assert facts.pay == ""
    assert facts.people == ""
    assert facts.why == ""
    assert "8" not in " ".join([facts.place, facts.work_mode, facts.pay, facts.people, facts.why])


# ── the card's buttons ─────────────────────────────────────────────────────────

_REASONS = ("Skills Mismatch", "Not relevant", "Geography", "Not a good fit", "Other")


def _panel(stage: str, **kw: object) -> job_actions.ActionPanel:
    args: dict[str, object] = {
        "stage": stage,
        "synthetic": False,
        "dupe": False,
        "has_briefing": False,
        "interrupted": None,
        "set_aside": False,
        "weak_match": False,
        "prep_running": False,
        "reasons": _REASONS,
    }
    args.update(kw)
    return job_actions.build_panel(**args)  # type: ignore[arg-type]


_CARD_SHOWN = [
    ("Research it", "research", "findajob writes a briefing"),
    ("Later", "later", "keep it for another day"),
    ("Pass", "pass", "tell findajob why"),
]


def _shown(panel: job_actions.ActionPanel) -> list[tuple[str, str, str]]:
    return [(b.label, b.route, b.subtitle) for b in decide.card_buttons(panel)]


def test_card_buttons_for_a_scored_job():
    assert _shown(_panel("scored")) == _CARD_SHOWN


def test_card_buttons_for_a_check_this_one_job_never_offer_keep():
    panel = _panel("manual_review")
    # The job page does offer keep here; the deck must not (Open question 3).
    assert "keep" in [b.route for b in panel.buttons]
    routes = [b.route for b in decide.card_buttons(panel)]
    assert routes == ["research", "later", "pass"]
    assert "keep" not in routes
    assert _shown(panel) == _CARD_SHOWN


def test_card_buttons_for_a_weak_scored_job_never_offer_keep():
    panel = _panel("scored", weak_match=True)
    assert "keep" in [b.route for b in panel.buttons]
    routes = [b.route for b in decide.card_buttons(panel)]
    assert routes == ["research", "later", "pass"]
    assert "keep" not in routes


@pytest.mark.parametrize("stage", ["scored", "manual_review"])
@pytest.mark.parametrize("weak_match", [False, True])
@pytest.mark.parametrize("short_posting", [False, True])
def test_card_buttons_are_always_the_same_three_in_order(stage: str, weak_match: bool, short_posting: bool):
    panel = _panel(stage, weak_match=weak_match, short_posting=short_posting)
    assert [b.route for b in decide.card_buttons(panel)] == ["research", "later", "pass"]


def test_card_buttons_use_the_decide_words_and_stay_plain_copy():
    for b in decide.card_buttons(_panel("scored")):
        assert plain_copy_problems(b.label) == [] and plain_copy_problems(b.subtitle) == []
        assert b.label in {decide.RESEARCH, decide.LATER, decide.PASS}
        assert b.subtitle in {decide.RESEARCH_SUB, decide.LATER_SUB, decide.PASS_SUB}
        assert b.label not in {"Looks fine, keep it", "Write my application", "Bring back"}


def test_card_buttons_for_an_interrupted_research_are_the_same_three():
    # A stopped research adds a line to the panel, not a button; the deck still offers the three.
    panel = _panel("scored", interrupted="research")
    assert panel.line == job_actions.LINE_RESEARCH_STOPPED
    assert _shown(panel) == _CARD_SHOWN
    assert "write" not in [b.route for b in decide.card_buttons(panel)]


@pytest.mark.parametrize("stage", ["scored", "manual_review"])
def test_card_buttons_for_a_synthetic_job_are_the_same_three(stage: str):
    # A synthetic (cold-outreach) job differs only in its "applied" button, which the deck never shows.
    panel = _panel(stage, synthetic=True)
    assert _shown(panel) == _CARD_SHOWN
    assert "applied" not in [b.route for b in decide.card_buttons(panel)]


def test_card_buttons_offer_nothing_the_panel_does_not():
    # A job outside the queue (here a rejected one) has none of the three routes on its panel.
    assert decide.card_buttons(_panel("rejected")) == ()


# ── labels ─────────────────────────────────────────────────────────────────────

_LABELS = {name: value for name, value in vars(decide).items() if name.isupper() and isinstance(value, str)}


def test_the_label_constants_are_the_approved_strings():
    assert decide.PAGE_TITLE == "New matches - findajob"
    assert decide.DONE_FOR_NOW == "← Done for now"
    assert decide.RESEARCH == "Research it"
    assert decide.RESEARCH_SUB == "findajob writes a briefing"
    assert decide.LATER == "Later"
    assert decide.LATER_SUB == "keep it for another day"
    assert decide.PASS == "Pass"
    assert decide.PASS_SUB == "tell findajob why"
    assert decide.WHY_PASS == "Why pass?"
    assert decide.KEYS_LINE == "r research · l later · p pass · → skip"
    assert decide.SKIP == "Skip"
    assert decide.READ_POSTING == "Read the posting"
    assert decide.HIDE_POSTING == "Hide the posting"
    assert decide.OPEN_JOB_PAGE == "Open the job page"
    assert decide.NO_POSTING == "No description saved for this job."
    assert decide.SEE_ALL == "See all as a list"
    assert decide.SEARCH_NOW == "Search now"
    assert decide.GO_BACK == "Go back to them"
    assert decide.MOVED == "That job had changed, so findajob moved on to the next one."
    assert decide.SEARCH_FAILED == "findajob couldn't start a search. Try again in a few minutes."
    assert decide.SEARCHING == "findajob is searching now. New matches show up here when it finishes."
    assert decide.HEADING_CHECK == job_actions.HEADING_CHECK == "Check this one"
    assert decide.NEXT_PREFIX == "Next: "


def test_every_label_is_plain_copy():
    assert _LABELS
    for name, text in _LABELS.items():
        assert plain_copy_problems(text) == [], name


# ── no route module ────────────────────────────────────────────────────────────


def test_decide_does_not_import_a_route_module():
    tree = ast.parse(inspect.getsource(decide))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            imported.append(node.module or "")
            imported.extend(f"{node.module}.{a.name}" for a in node.names)
        elif isinstance(node, ast.Import):
            imported.extend(a.name for a in node.names)
    assert imported
    assert not [m for m in imported if ".routes" in m or m.endswith("routes")], imported
